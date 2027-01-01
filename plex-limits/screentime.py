#!/usr/bin/env python3
"""Per-user daily screen time limits for Plex, enforced through Tautulli.

Only users with a limit that is switched on are ever stopped; everyone else
streams freely, and their watch time is only counted for the web page (web.py).
Watch time is accumulated in a small local SQLite ledger (wall-clock time the
user is actually playing, counted once even with several streams), and is
reconciled against Tautulli's history so a restart or downtime can't erase it.
When a user is over their limit (or outside their allowed hours), their
streams are terminated via Tautulli's terminate_session.
"""
import argparse
import logging
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime
from datetime import time as dtime
from zoneinfo import ZoneInfo

import requests
import yaml

log = logging.getLogger("plex-limits")

DEFAULT_MESSAGE = "Screen time is up for today. Come back tomorrow!"
CURFEW_MESSAGE = "Plex is closed right now. Come back during your allowed hours."
HISTORY_SYNC_SECONDS = 300  # how often every user's time is reconciled with the history
NEW_CONFIG = """\
# Limits set on the web page are saved here. All options are explained in
# https://github.com/paulio23/unraid_templates/blob/main/plex-limits/config/config.example.yml
users: {}
"""
COUNTED_STATES = {"playing", "buffering"}  # paused time does not count


class Tautulli:
    def __init__(self, url, apikey):
        self.url = url.rstrip("/") + "/api/v2"
        self.apikey = apikey
        self.http = requests.Session()

    def call(self, cmd, **params):
        params.update(apikey=self.apikey, cmd=cmd)
        r = self.http.get(self.url, params=params, timeout=15)
        r.raise_for_status()
        resp = r.json()["response"]
        if resp.get("result") != "success":
            raise RuntimeError(f"Tautulli {cmd} failed: {resp.get('message')}")
        return resp.get("data")


class Ledger:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS usage("
            "day TEXT, user_id TEXT, seconds REAL NOT NULL DEFAULT 0,"
            "PRIMARY KEY(day, user_id))"
        )
        self.db.commit()

    def get(self, day, uid):
        row = self.db.execute(
            "SELECT seconds FROM usage WHERE day=? AND user_id=?", (day, uid)
        ).fetchone()
        return row[0] if row else 0.0

    def add(self, day, uid, secs):
        self.db.execute(
            "INSERT INTO usage VALUES(?,?,?) ON CONFLICT(day,user_id) "
            "DO UPDATE SET seconds = seconds + excluded.seconds",
            (day, uid, secs),
        )
        self.db.commit()

    def raise_to(self, day, uid, secs):
        self.db.execute(
            "INSERT INTO usage VALUES(?,?,?) ON CONFLICT(day,user_id) "
            "DO UPDATE SET seconds = MAX(seconds, excluded.seconds)",
            (day, uid, secs),
        )
        self.db.commit()

    def today(self, day):
        return self.db.execute(
            "SELECT user_id, seconds FROM usage WHERE day=?", (day,)
        ).fetchall()


def create_config(path):
    """Start with a file without limits if there is none yet."""
    if os.path.exists(path):
        return
    with open(path, "w") as f:
        f.write(NEW_CONFIG)
    if os.geteuid() == 0:  # same owner as the folder, so it can be edited over the network share
        folder = os.stat(os.path.dirname(os.path.abspath(path)))
        os.chown(path, folder.st_uid, folder.st_gid)
    log.warning("%s did not exist, created it without any limits", path)


def load_config(path):
    """Read config.yml. TAUTULLI_URL and TAUTULLI_APIKEY from the environment win over the file."""
    with open(path) as f:
        cfg = yaml.safe_load(f) or {}
    tautulli = cfg.get("tautulli") or {}
    url = (os.environ.get("TAUTULLI_URL") or "").strip() or tautulli.get("url") or ""
    if url and "://" not in url:
        url = "http://" + url
    apikey = (os.environ.get("TAUTULLI_APIKEY") or "").strip() or tautulli.get("apikey") or ""
    cfg["tautulli"] = {"url": url, "apikey": apikey}
    cfg["db_path"] = cfg.get("db_path") or os.environ.get("DB_PATH") or "usage.db"
    cfg["_users"] = {str(k).lower(): (v or {}) for k, v in (cfg.get("users") or {}).items()}
    return cfg


def timezone(cfg):
    return ZoneInfo(cfg.get("timezone") or os.environ.get("TZ") or "UTC")


def rule_key(users, user):
    """The key under which a Tautulli user or session is configured, or None."""
    for key in (user.get("user_id"), user.get("username"), user.get("friendly_name")):
        if key is not None and str(key).lower() in users:
            return str(key).lower()
    return None


def is_on(rule):
    return rule is not None and rule.get("enabled") is not False


def find_rule(cfg, session):
    """The limits to enforce for a session, or None if it has none or they are switched off."""
    rule = cfg["_users"].get(rule_key(cfg["_users"], session))
    return rule if is_on(rule) else None


def limit_minutes(rule, now):
    if now.weekday() >= 5 and rule.get("weekend_minutes") is not None:
        return rule["weekend_minutes"]
    return rule.get("daily_minutes")  # None = no daily cap (curfew only)


def in_allowed_hours(rule, now):
    window = rule.get("allowed_hours")
    if not window:
        return True
    start_s, end_s = window.split("-")
    start = dtime.fromisoformat(start_s.strip())
    end = dtime.fromisoformat(end_s.strip())
    t = now.time().replace(second=0, microsecond=0)
    return start <= t < end if start < end else (t >= start or t < end)


def history_seconds(tautulli, day_start, uid=None):
    """Seconds each user (or only `uid`) watched since day_start, by user_id."""
    params = {} if uid is None else {"user_id": uid}
    data = tautulli.call(
        "get_history",
        start_date=day_start.strftime("%Y-%m-%d"),
        grouping=0,
        include_activity=0,
        length=1000,
        **params,
    )
    cutoff = day_start.timestamp()
    totals = {}
    for row in (data or {}).get("data", []):
        if (row.get("started") or 0) >= cutoff:
            user = str(row.get("user_id", uid))
            totals[user] = totals.get(user, 0) + (row.get("duration") or 0)
    return totals


class Limiter:
    def __init__(self, tautulli, ledger, dry_run=False):
        self.tautulli = tautulli
        self.ledger = ledger
        self.dry_run = dry_run
        self.names = {}          # user_id -> display name, learned from sessions
        self.uids = {}           # config key -> user_id, learned from sessions
        self.active = set()      # user_ids with a session on the last poll
        self.last_status = None  # monotonic time of the last summary line
        self.last_sync = None    # monotonic time of the last reconcile of all users
        # Read by the web page. Replaced as a whole, never changed in place.
        self.watching = {}       # user_id -> [{"title", "state"}]
        self.last_poll = None    # time.time() of the last successful poll
        self.failing = False     # whether the latest poll failed

    def status(self, cfg, now, active_states):
        """Log one line per configured user: time used today vs. their limit."""
        day = now.strftime("%Y-%m-%d")
        used = {str(uid): secs for uid, secs in self.ledger.today(day)}
        for key, rule in cfg["_users"].items():
            if not is_on(rule):
                continue
            # Resolve a config key (id, username or friendly name) to a user_id.
            uid = self.uids.get(key, key)
            name = self.names.get(uid, key)
            mins = used.get(uid, 0.0) / 60
            cap = limit_minutes(rule, now)
            if cap is None:
                usage = f"{mins:.0f} min used (no daily cap)"
            else:
                usage = f"{mins:.0f}/{cap:g} min used, {max(cap - mins, 0):.0f} left"
            extras = []
            if rule.get("allowed_hours"):
                extras.append(
                    f"allowed {rule['allowed_hours']}"
                    + ("" if in_allowed_hours(rule, now) else " (closed now)")
                )
            state = active_states.get(uid, "idle")
            log.info("STATUS %s: %s [%s]%s", name, usage, state,
                     (" " + ", ".join(extras)) if extras else "")

    def sync_history(self, day, day_start):
        """Reconcile everyone's time, so the web page is right after downtime too."""
        nowm = time.monotonic()
        if self.last_sync is not None and nowm - self.last_sync < HISTORY_SYNC_SECONDS:
            return
        try:
            for uid, secs in history_seconds(self.tautulli, day_start).items():
                self.ledger.raise_to(day, uid, secs)
            self.last_sync = nowm
        except Exception as e:  # noqa: BLE001
            log.warning("history reconcile failed: %s", e)

    def tick(self, cfg, now, dt):
        sessions = self.tautulli.call("get_activity").get("sessions", [])
        day = now.strftime("%Y-%m-%d")
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

        self.sync_history(day, day_start)

        by_user = {}  # only users with limits
        watching = {}
        for s in sessions:
            watching.setdefault(str(s["user_id"]), []).append(
                {"title": s.get("full_title") or "?", "state": s.get("state")}
            )
            rule = find_rule(cfg, s)
            if rule is not None:
                entry = by_user.setdefault(str(s["user_id"]), {"rule": rule, "sessions": []})
                entry["sessions"].append(s)

        for uid, streams in watching.items():
            if any(s["state"] in COUNTED_STATES for s in streams):
                self.ledger.add(day, uid, dt)
        self.watching = watching

        for uid, entry in by_user.items():
            rule, user_sessions = entry["rule"], entry["sessions"]
            name = user_sessions[0].get("friendly_name") or user_sessions[0].get("username")
            self.names[uid] = name
            self.uids[rule_key(cfg["_users"], user_sessions[0])] = uid
            if uid not in self.active:
                titles = ", ".join(s.get("full_title") or "?" for s in user_sessions)
                log.info("%s started watching: %s", name, titles)

            try:
                history = history_seconds(self.tautulli, day_start, uid)
                self.ledger.raise_to(day, uid, history.get(uid, 0))
            except Exception as e:  # noqa: BLE001 - reconcile is best-effort
                log.warning("history reconcile failed for %s: %s", name, e)
            used = self.ledger.get(day, uid)

            reason = None
            if not in_allowed_hours(rule, now):
                reason = rule.get("curfew_message", CURFEW_MESSAGE)
            else:
                cap = limit_minutes(rule, now)
                if cap is not None and used >= cap * 60:
                    reason = rule.get("message", DEFAULT_MESSAGE)

            if reason:
                for s in user_sessions:
                    log.info("stopping %s (used %.0f min): %s", name, used / 60, s.get("full_title"))
                    if not self.dry_run:
                        self.tautulli.call(
                            "terminate_session", session_id=s["session_id"], message=reason
                        )

        # Log users whose sessions ended since the last poll.
        for uid in self.active - set(by_user):
            log.info("%s stopped watching (%.0f min used today)",
                     self.names.get(uid, uid), self.ledger.get(day, uid) / 60)
        self.active = set(by_user)

        # Periodic summary of every configured user.
        interval = cfg.get("status_interval_seconds", 300)
        nowm = time.monotonic()
        if interval and (self.last_status is None or nowm - self.last_status >= interval):
            self.last_status = nowm
            states = {
                uid: ("/".join(sorted({s.get("state") or "?" for s in e["sessions"]})))
                for uid, e in by_user.items()
            }
            self.status(cfg, now, states)


def run(args):
    create_config(args.config)
    mtime = os.path.getmtime(args.config)
    cfg = load_config(args.config)
    if not all(cfg["tautulli"].values()):
        sys.exit("Not starting: set TAUTULLI_URL and TAUTULLI_APIKEY in the container settings.")
    tautulli = Tautulli(cfg["tautulli"]["url"], cfg["tautulli"]["apikey"])
    db_path = cfg["db_path"]
    limiter = Limiter(tautulli, Ledger(db_path), dry_run=args.dry_run)
    wake = threading.Event()  # set by the web page, so a change applies at once
    import web  # here, because the command line options work without it
    web.start(args.config, db_path, limiter, wake)
    last = time.monotonic()
    users_logged = False
    while True:
        if not users_logged:  # retried each poll until Tautulli answers
            try:
                log_users(tautulli, cfg)
                users_logged = True
            except Exception as e:  # noqa: BLE001
                log.warning("could not list Tautulli users yet: %s", e)
        poll = cfg.get("poll_seconds", 15)
        elapsed = time.monotonic() - last
        last = time.monotonic()
        try:
            limiter.tick(cfg, datetime.now(timezone(cfg)), min(elapsed, poll * 3))
            limiter.last_poll, limiter.failing = time.time(), False
        except Exception as e:  # noqa: BLE001
            limiter.failing = True
            log.warning("poll failed: %s", e)
        wake.wait(poll)
        wake.clear()
        try:
            changed = os.path.getmtime(args.config)
            if changed != mtime:  # hot-reload edits
                cfg, mtime = load_config(args.config), changed
                log.info("config reloaded")
        except Exception as e:  # noqa: BLE001
            log.error("config reload failed, keeping old config: %s", e)


def user_table(users, cfg=None):
    """Format Tautulli users as table lines; mark the ones that have a limit."""
    def col(u, key):
        v = u.get(key)
        return "" if v is None else str(v)

    lines = [f"{'user_id':<12}{'username':<24}{'home':<6}{'restricted':<11}{'admin':<6}{'limit'}"]
    matched = set()
    for u in users:
        mark = ""
        if cfg is not None:
            for key in (col(u, "user_id"), col(u, "username"), col(u, "friendly_name")):
                if key and key.lower() in cfg["_users"]:
                    matched.add(key.lower())
            if find_rule(cfg, u) is not None:
                mark = "<- limited"
        lines.append(
            f"{col(u, 'user_id'):<12}{col(u, 'username'):<24}{col(u, 'is_home_user'):<6}"
            f"{col(u, 'is_restricted'):<11}{col(u, 'is_admin'):<6}{mark}"
        )
    return lines, matched


def log_users(tautulli, cfg):
    """Log every Tautulli user once at startup and flag unmatched config entries."""
    users = tautulli.call("get_users")
    lines, matched = user_table(users, cfg)
    log.info("Found %d Tautulli user(s):", len(users))
    for line in lines:
        log.info("  %s", line)
    for key in cfg["_users"]:
        if key not in matched:
            log.warning("config user %r matches no Tautulli user id or username", key)


def list_users(args):
    cfg = load_config(args.config)
    t = Tautulli(cfg["tautulli"]["url"], cfg["tautulli"]["apikey"])
    lines, _ = user_table(t.call("get_users"), cfg)
    print("\n".join(lines))


def show_usage(args):
    cfg = load_config(args.config)
    day = datetime.now(timezone(cfg)).strftime("%Y-%m-%d")
    for uid, secs in Ledger(cfg["db_path"]).today(day):
        print(f"{uid}: {secs / 60:.1f} min today")


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--config", default="config.yml")
    p.add_argument("--dry-run", action="store_true", help="log what would be stopped, stop nothing")
    p.add_argument("--list-users", action="store_true", help="print Tautulli users and ids, then exit")
    p.add_argument("--usage", action="store_true", help="print today's tracked minutes, then exit")
    args = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.list_users:
        return list_users(args)
    if args.usage:
        return show_usage(args)
    run(args)


if __name__ == "__main__":
    sys.exit(main())
