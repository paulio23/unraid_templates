"""Web page for Plex Limits: today's usage of every user, and their limits.

The limits live in config.yml only. Saving here edits that file (comments are
kept), and the enforcement loop picks the change up right away.
"""
import hmac
import io
import logging
import os
import secrets
import tempfile
import threading
import time
from datetime import datetime

import yaml
from flask import Flask, jsonify, redirect, request
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from screentime import (
    Ledger,
    Tautulli,
    in_allowed_hours,
    is_on,
    limit_minutes,
    load_config,
    rule_key,
    timezone,
)

COOKIE = "plex_limits_session"
SESSION_SECONDS = 30 * 24 * 3600
FAILED_LOGIN_DELAY = 1   # seconds; slows down guessing
USERS_CACHE_SECONDS = 60
MAX_MINUTES = 24 * 60
MAX_REQUEST_BYTES = 10_000

log = logging.getLogger("plex-limits.web")


class Problem(Exception):
    """An error whose text is meant for the person using the page."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def edit_config(path, change):
    """Apply change(users) to the `users` section of config.yml, keeping comments and layout."""
    path = os.path.realpath(path)
    editor = YAML()
    editor.preserve_quotes = True
    editor.width = 100_000  # do not fold long messages
    with open(path, encoding="utf-8") as file:
        config = editor.load(file) or CommentedMap()
    if not config.get("users"):
        config["users"] = CommentedMap()
    change(config["users"])
    out = io.StringIO()
    editor.dump(config, out)
    yaml.safe_load(out.getvalue())  # never replace a working file with a broken one

    # Write a new file and swap it in, so a crash can't leave half a config.
    old = os.stat(path)
    handle, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".config-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as file:
            file.write(out.getvalue())
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, old.st_mode & 0o7777)
        if os.geteuid() == 0:
            os.chown(temporary, old.st_uid, old.st_gid)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def set_rule(users, user, everyone, values):
    """Store one user's limits in the `users` section. A value of None removes that setting."""
    keys = {str(key).lower(): key for key in users}
    found = rule_key(keys, user)
    old = users[keys[found]] if found else None
    shared = found and any(
        other["user_id"] != user["user_id"] and rule_key(keys, other) == found for other in everyone
    )
    if not found or shared or old is None:
        # A name can match several users. Then this one gets an entry of its own, by user_id.
        key = keys[found] if found and not shared else int(user["user_id"])
        rule = users[key] = CommentedMap(old or {})
        if key == user["user_id"] and not users.fa.flow_style():
            users.yaml_add_eol_comment(" ".join(display_name(user).split()), key, column=0)
    else:
        rule = old
    for name, value in reversed(values.items()):
        if value is None:
            rule.pop(name, None)
        elif name in rule:
            rule[name] = value
        else:
            rule.insert(0, name, value)  # first, so comments after the last setting stay there


def display_name(user):
    return str(user.get("friendly_name") or user.get("username") or user["user_id"])


def minutes(body, name):
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= MAX_MINUTES:
        raise Problem(f"Enter a number of minutes from 0 to {MAX_MINUTES}.")
    return value


def create_app(config_path, db_path, limiter, wake, password=""):
    app = Flask(__name__, static_folder="static", static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
    app.json.sort_keys = False
    sessions = {}  # token -> time it expires; a restart signs everyone out
    save_lock = threading.Lock()
    cache = {"users": [], "time": None}

    def all_users(cfg):
        """Tautulli's users, and whether that list is current."""
        if cache["time"] is not None and time.monotonic() - cache["time"] < USERS_CACHE_SECONDS:
            return cache["users"], True
        try:
            tautulli = Tautulli(cfg["tautulli"]["url"], cfg["tautulli"]["apikey"])
            users = [u for u in tautulli.call("get_users") if u.get("user_id") is not None]
        except Exception as err:  # noqa: BLE001
            log.warning("could not list Tautulli users: %s", err)
            return cache["users"], False
        cache.update(users=users, time=time.monotonic())
        return users, True

    def overview():
        cfg = load_config(config_path)
        now = datetime.now(timezone(cfg))
        ledger = Ledger(db_path)
        try:
            used = dict(ledger.today(now.strftime("%Y-%m-%d")))
        finally:
            ledger.db.close()
        users, current = all_users(cfg)
        watching = limiter.watching
        rows = []
        for user in users:
            uid = str(user["user_id"])
            rule = cfg["_users"].get(rule_key(cfg["_users"], user))
            if rule is None and str(user.get("is_active", 1)) == "0" and uid not in used:
                continue  # no longer has access to the server
            on = is_on(rule)
            rule = rule or {}
            rows.append({
                "id": uid,
                "name": display_name(user),
                "used": used.get(uid, 0) / 60,
                "watching": watching.get(uid, []),
                "enabled": on,
                "daily_minutes": rule.get("daily_minutes"),
                "weekend_minutes": rule.get("weekend_minutes"),
                "limit": limit_minutes(rule, now) if on else None,
                "allowed_hours": rule.get("allowed_hours"),
                "closed": on and not in_allowed_hours(rule, now),
            })
        rows.sort(key=lambda row: row["name"].lower())
        return {
            "users": rows,
            "connected": current and not limiter.failing,
            "last_poll": limiter.last_poll,
            "dry_run": limiter.dry_run,
            "timezone": str(now.tzinfo),
        }

    def signed_in():
        return not password or sessions.get(request.cookies.get(COOKIE), 0) > time.time()

    @app.errorhandler(Problem)
    def on_problem(err):
        return jsonify(error=str(err)), err.status

    @app.errorhandler(Exception)
    def on_error(err):
        if getattr(err, "code", None):  # an ordinary HTTP error such as 404
            return jsonify(error=err.description), err.code
        # The text may hold the API key, so it goes to the log only.
        log.error("%s failed", request.path, exc_info=err)
        return jsonify(error="Something went wrong. Check config.yml and the container log."), 500

    @app.before_request
    def require_login():
        # "static" is only the page's own script, style and icon, which the sign-in page needs too.
        if request.endpoint in ("healthz", "static", "login", "login_page") or signed_in():
            return None
        if request.endpoint == "index":
            return redirect("login")
        return jsonify(error="Sign in to continue."), 401

    @app.after_request
    def headers(response):
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; form-action 'self'; frame-ancestors 'self'"
        )
        return response

    def page(name, show=None):
        """An HTML page, with the element whose id is `show` made visible."""
        with open(os.path.join(app.static_folder, name), encoding="utf-8") as file:
            html = file.read()
        return html.replace(f'id="{show}" hidden', f'id="{show}"') if show else html

    # Redirects are relative, so they also work under a sub-path of a reverse proxy.
    @app.get("/")
    def index():
        return page("index.html", show="signout" if password else "open")

    @app.get("/login")
    def login_page():
        return redirect("./") if signed_in() else page("login.html")

    @app.post("/login")
    def login():
        if password and not hmac.compare_digest(
            request.form.get("password", "").encode(), password.encode()
        ):
            log.warning("failed sign-in from %s", request.remote_addr)
            time.sleep(FAILED_LOGIN_DELAY)
            return page("login.html", show="failed"), 401
        now = time.time()
        for token in [token for token, expires in list(sessions.items()) if expires <= now]:
            sessions.pop(token, None)
        token = secrets.token_urlsafe(32)
        sessions[token] = now + SESSION_SECONDS
        # A proxy speaks plain HTTP to us; the Origin header tells whether the page itself is HTTPS.
        https = request.headers.get("Origin", "").startswith("https://")
        response = redirect("./", 303)
        response.set_cookie(
            COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="Lax", secure=https
        )
        return response

    @app.post("/logout")
    def logout():
        sessions.pop(request.cookies.get(COOKIE), None)
        response = redirect("login", 303)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/healthz")
    def healthz():
        return "ok"

    @app.get("/api/users")
    def list_users():
        return jsonify(overview())

    @app.post("/api/users/<uid>")
    def save_user(uid):
        # get_json() insists on a JSON content type, which other web sites cannot send here unasked.
        body = request.get_json()
        if not isinstance(body, dict) or not isinstance(body.get("enabled"), bool):
            raise Problem("Malformed request.")
        values = {
            "enabled": body["enabled"],
            "daily_minutes": minutes(body, "daily_minutes"),
            "weekend_minutes": minutes(body, "weekend_minutes"),
        }
        with save_lock:
            cfg = load_config(config_path)
            users, _ = all_users(cfg)
            user = next((u for u in users if str(u["user_id"]) == uid), None)
            if user is None:
                raise Problem("Tautulli does not list this user.", 404)
            rule = cfg["_users"].get(rule_key(cfg["_users"], user)) or {}
            if values["enabled"] and values["daily_minutes"] is None and not rule.get("allowed_hours"):
                raise Problem("Enter a daily limit first.")
            try:
                edit_config(config_path, lambda section: set_rule(section, user, users, values))
            except OSError as err:
                log.error("could not write %s: %s", config_path, err)
                raise Problem(f"config.yml could not be written: {err.strerror}.", 500) from err
        log.info("limits of %s changed: %s", display_name(user), values)
        wake.set()
        return jsonify(overview())

    return app


def start(config_path, db_path, limiter, wake):
    """Serve the page in the background. If that fails, limits are still enforced."""
    from waitress import serve

    port = int(os.environ.get("PORT") or 8680)
    password = os.environ.get("WEB_PASSWORD", "")
    app = create_app(config_path, db_path, limiter, wake, password)

    def work():
        try:
            serve(app, host="0.0.0.0", port=port, threads=8, ident=None)
        except Exception as err:  # noqa: BLE001
            log.error("web page stopped, limits are still enforced: %s", err)

    if not password:
        log.warning("WEB_PASSWORD is not set: anyone who can open the web page can change limits")
    log.info("web page on port %d", port)
    threading.Thread(target=work, name="web", daemon=True).start()
