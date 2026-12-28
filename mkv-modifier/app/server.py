"""HTTP API and web page for MKV Modifier."""
import hmac
import logging
import os
import secrets
import signal
import sys
import threading
import time
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor

from flask import Flask, jsonify, redirect, request

import mkv

MEDIA = os.path.realpath(os.environ.get("MEDIA_DIR", "/media"))
PORT = int(os.environ.get("PORT", "8080"))
USERNAME = os.environ.get("WEB_USERNAME", "")
PASSWORD = os.environ.get("WEB_PASSWORD", "")
KEEP_JOBS = 50
FAILED_LOGIN_DELAY = 1  # seconds; slows down guessing
COOKIE = "mkv_modifier_session"
SESSION_SECONDS = 30 * 24 * 3600
MAX_REQUEST_BYTES = 1_000_000

log = logging.getLogger("mkv-modifier")
app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
sessions = {}  # token -> time it expires; a restart signs everyone out


class Job:
    """One save or conversion. Header edits finish at once; everything else runs in the background."""

    def __init__(self, path, target=None):
        self.target = target  # the MKV that a conversion makes
        self.id = uuid.uuid4().hex
        self.path = path
        self.state = "queued"  # queued, running, done, error, warnings, cancelled
        self.progress = 0
        self.message = ""
        self.warnings = []
        self.process = None
        self.stop = False

    @property
    def active(self):
        return self.state in ("queued", "running")

    def as_dict(self):
        keys = ("id", "state", "progress", "message", "warnings")
        return {
            **{k: getattr(self, k) for k in keys},
            "path": os.path.relpath(self.path, MEDIA),
            "target": os.path.relpath(self.target, MEDIA) if self.target else None,
        }


jobs = OrderedDict()
jobs_lock = threading.Lock()
# One rewrite at a time: two at once on the same array disk are slower than one after the other.
remuxer = ThreadPoolExecutor(max_workers=1)


def start_job(path, target=None):
    with jobs_lock:
        if any(job.active and job.path == path for job in jobs.values()):
            raise mkv.MkvError("This file is already being saved. Wait for that to finish.")
        job = Job(path, target)
        jobs[job.id] = job
        for old in [j.id for j in jobs.values() if not j.active][:-KEEP_JOBS]:
            del jobs[old]
        return job


def run_job(job, work):
    if job.stop:
        job.state = "cancelled"
        return
    job.state = "running"
    try:
        job.warnings = work()
        job.progress = 100
        job.state = "done"
        log.info("Saved %s", job.path)
    except mkv.Cancelled:
        job.state = "cancelled"
    except mkv.MkvWarnings as err:
        job.message, job.warnings, job.state = str(err), err.warnings, "warnings"
    except mkv.MkvError as err:
        job.message, job.state = str(err), "error"
    except OSError as err:
        job.message, job.state = err.strerror or str(err), "error"
    except Exception:
        log.exception("Saving %s failed", job.path)
        job.message, job.state = "Unexpected error. See the container log.", "error"
    finally:
        job.process = None


def stop_job(job):
    job.stop = True
    if job.state == "queued":
        job.state = "cancelled"
    process = job.process
    if process:
        process.terminate()


def submit(job, work):
    """Run work(on_progress=, on_process=, cancelled=) in the background, one job at a time."""
    def on_process(process):
        job.process = process
        if job.stop:
            process.terminate()

    remuxer.submit(run_job, job, lambda: work(
        on_progress=lambda percent: setattr(job, "progress", percent),
        on_process=on_process,
        cancelled=lambda: job.stop,
    ))


def resolve(relative, extensions=None):
    """Turn a path from the browser into a real path, refusing anything outside the media folder."""
    if not isinstance(relative, str) or "\0" in relative:
        raise mkv.MkvError("Invalid path.")
    path = os.path.realpath(os.path.join(MEDIA, relative.lstrip("/")))
    if path != MEDIA and not path.startswith(MEDIA.rstrip("/") + "/"):
        raise mkv.MkvError("That path is outside the media folder.")
    if extensions and not (path.lower().endswith(extensions) and os.path.isfile(path)):
        raise mkv.MkvError("That video file does not exist.")
    return path


@app.errorhandler(mkv.MkvError)
def on_mkv_error(err):
    return jsonify(error=str(err)), 400


@app.errorhandler(OSError)
def on_os_error(err):
    return jsonify(error=err.strerror or str(err)), 400


def login_problem():
    """Why the configured username and password cannot work, or None."""
    if bool(USERNAME) != bool(PASSWORD):
        return "Set both WEB_USERNAME and WEB_PASSWORD, or neither."
    return None


def signed_in():
    return not PASSWORD or sessions.get(request.cookies.get(COOKIE), 0) > time.time()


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
    response.headers["Content-Security-Policy"] = "default-src 'self'; form-action 'self'; frame-ancestors 'self'"
    return response


def page(name, show=None):
    """An HTML page, with the element whose id is `show` made visible."""
    with open(os.path.join(app.static_folder, name), encoding="utf-8") as file:
        html = file.read()
    return html.replace(f'id="{show}" hidden', f'id="{show}"') if show else html


# Redirects are relative, so they also work under a sub-path of a reverse proxy.
@app.get("/")
def index():
    return page("index.html", show="signout" if PASSWORD else None)


@app.get("/login")
def login_page():
    return redirect("./") if signed_in() else page("login.html")


@app.post("/login")
def login():
    if not PASSWORD:
        return redirect("./", 303)
    # Compare both every time, so the response time does not tell which one was wrong.
    name_ok = hmac.compare_digest(request.form.get("username", "").encode(), USERNAME.encode())
    password_ok = hmac.compare_digest(request.form.get("password", "").encode(), PASSWORD.encode())
    if not (name_ok and password_ok):
        log.warning("Failed sign-in from %s", request.remote_addr)
        time.sleep(FAILED_LOGIN_DELAY)
        return page("login.html", show="failed"), 401
    now = time.time()
    for token in [token for token, expires in list(sessions.items()) if expires <= now]:
        sessions.pop(token, None)
    token = secrets.token_urlsafe(32)
    sessions[token] = now + SESSION_SECONDS
    # The proxy speaks plain HTTP to us; the browser's Origin header tells whether the page itself is HTTPS.
    https = request.headers.get("Origin", "").startswith("https://")
    response = redirect("./", 303)
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True, samesite="Lax", secure=https)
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


@app.get("/api/browse")
def browse():
    folder = resolve(request.args.get("path", ""))
    folders, files = [], []
    with os.scandir(folder) as entries:
        for entry in entries:
            try:
                entry.name.encode()
                if entry.name.startswith("."):
                    continue
                if entry.is_dir():
                    folders.append(entry.name)
                elif entry.name.lower().endswith((".mkv", *mkv.CONVERTIBLE)) and entry.is_file():
                    files.append({"name": entry.name, "size": entry.stat().st_size})
            except (OSError, UnicodeEncodeError):
                continue  # unreadable, or a name that cannot be sent to a browser and back
    path = os.path.relpath(folder, MEDIA)
    return jsonify(
        path="" if path == "." else path,
        folders=sorted(folders, key=str.lower),
        files=sorted(files, key=lambda f: f["name"].lower()),
    )


@app.get("/api/file")
def file_info():
    path = resolve(request.args.get("path", ""), (".mkv", *mkv.CONVERTIBLE))
    return jsonify(mkv.read(path, matroska=path.lower().endswith(".mkv")))


@app.get("/api/languages")
def language_list():
    return jsonify(mkv.languages())


@app.post("/api/save")
def save():
    # get_json() insists on a JSON content type, which other web sites cannot send here unasked.
    body = request.get_json()
    if not isinstance(body, dict):
        raise mkv.MkvError("Malformed request.")
    path = resolve(body.get("path"), (".mkv",))
    remove = body.get("remove", [])
    accept_warnings = body.get("accept_warnings") is True
    job = start_job(path)
    try:
        info = mkv.read(path)
        if info["version"] != body.get("version"):
            raise mkv.MkvError("The file has changed since you opened it. Reload it and try again.")
        edits = mkv.validate(info, body.get("edits", {}), remove)
        if not edits and not remove:
            raise mkv.MkvError("There is nothing to save.")
        mkv.check_writable(path, whole_folder=bool(remove))
    except BaseException:
        with jobs_lock:
            del jobs[job.id]
        raise

    if not remove:
        run_job(job, lambda: mkv.apply_edits(path, edits))
        return jsonify(job.as_dict())

    submit(job, lambda **hooks: mkv.remux(path, edits, remove, accept_warnings, **hooks))
    return jsonify(job.as_dict()), 202


@app.post("/api/convert")
def convert():
    body = request.get_json()
    if not isinstance(body, dict):
        raise mkv.MkvError("Malformed request.")
    path = resolve(body.get("path"), mkv.CONVERTIBLE)
    delete_original = body.get("delete_original") is True
    target = mkv.converted_path(path)
    if os.path.lexists(target):
        raise mkv.MkvError(f"{os.path.basename(target)} already exists in this folder.")
    if not os.access(os.path.dirname(path), os.W_OK):
        raise mkv.MkvError("No permission to write in this folder. Check PUID, PGID and the folder's owner.")
    job = start_job(path, target)
    submit(job, lambda **hooks: mkv.convert(path, delete_original, **hooks))
    return jsonify(job.as_dict()), 202


@app.get("/api/jobs")
def job_list():
    with jobs_lock:
        return jsonify([job.as_dict() for job in jobs.values()])


@app.post("/api/jobs/<job_id>/cancel")
def job_cancel(job_id):
    request.get_json()
    job = jobs.get(job_id)
    if job and job.active:
        stop_job(job)
    return jsonify(ok=True)


def shut_down(*_):
    """Stop a running rewrite and let it delete its temporary file before the container goes away."""
    with jobs_lock:
        active = [job for job in jobs.values() if job.active]
    for job in active:
        stop_job(job)
    remuxer.shutdown(wait=True)
    sys.exit(0)


if __name__ == "__main__":
    from waitress import serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if login_problem():
        sys.exit(f"Not starting: {login_problem()}")
    if not PASSWORD:
        log.warning("No WEB_USERNAME and WEB_PASSWORD set: anyone who can reach this page can use it")
    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)
    log.info("Serving %s on port %d", MEDIA, PORT)
    serve(app, host="0.0.0.0", port=PORT, threads=8, ident=None, max_request_body_size=MAX_REQUEST_BYTES)
