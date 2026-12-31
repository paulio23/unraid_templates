import os
import sys
import threading
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
import yaml

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)

import screentime
import web

USERS = [
    {"user_id": 1, "username": "owner", "friendly_name": "Owner", "is_active": 1},
    {"user_id": 2, "username": "kid1", "friendly_name": "Kid One", "is_active": 1},
    {"user_id": 3, "username": "kid3", "friendly_name": "Twin", "is_active": 1},
    {"user_id": 4, "username": "kid4", "friendly_name": "Twin", "is_active": 1},
    {"user_id": 5, "username": "gone", "friendly_name": "Gone", "is_active": 0},
]
CONFIG = """\
# my notes
tautulli:
  url: http://tautulli:8181   # the server
  apikey: secret-key
timezone: UTC
users:
  kid1:
    daily_minutes: 90   # school days
    allowed_hours: "00:00-23:59"
    message: "Done for today!"

  twin:   # both of them
    daily_minutes: 30
"""
WEDNESDAY = datetime(2026, 1, 7, 12, tzinfo=ZoneInfo("UTC"))
SATURDAY = WEDNESDAY + timedelta(days=3)


class FakeTautulli:
    def __init__(self, *_):
        self.sessions, self.history, self.stopped = [], [], []

    def call(self, cmd, **params):
        if cmd == "get_users":
            return USERS
        if cmd == "get_activity":
            return {"sessions": self.sessions}
        if cmd == "get_history":
            uid = params.get("user_id")
            return {"data": [r for r in self.history if uid is None or str(r["user_id"]) == str(uid)]}
        if cmd == "terminate_session":
            self.stopped.append((params["session_id"], params["message"]))
            return None
        raise AssertionError(cmd)


def stream(uid, state="playing"):
    user = next(u for u in USERS if u["user_id"] == uid)
    return {**user, "session_id": f"s{uid}", "state": state, "full_title": "Bluey"}


class Setup:
    def __init__(self, folder, monkeypatch, password="", config=CONFIG):
        for name in ("TAUTULLI_URL", "TAUTULLI_APIKEY", "DB_PATH"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(web, "Tautulli", FakeTautulli)
        monkeypatch.setattr(web, "FAILED_LOGIN_DELAY", 0)
        self.path = folder / "config.yml"
        self.path.write_text(config)
        self.db = str(folder / "usage.db")
        self.tautulli = FakeTautulli()
        self.ledger = screentime.Ledger(self.db)
        self.limiter = screentime.Limiter(self.tautulli, self.ledger)
        self.wake = threading.Event()
        self.client = web.create_app(
            str(self.path), self.db, self.limiter, self.wake, password).test_client()

    def tick(self, now=WEDNESDAY, dt=15):
        self.limiter.tick(screentime.load_config(self.path), now, dt)

    def save(self, uid, enabled=True, daily=None, weekend=None):
        return self.client.post(f"/api/users/{uid}", json={
            "enabled": enabled, "daily_minutes": daily, "weekend_minutes": weekend})

    def user(self, uid):
        users = self.client.get("/api/users").get_json()["users"]
        return next((u for u in users if u["id"] == str(uid)), None)

    def rules(self):
        return yaml.safe_load(self.path.read_text())["users"]


@pytest.fixture
def app(tmp_path, monkeypatch):
    return Setup(tmp_path, monkeypatch)


def test_counts_everyone_but_stops_only_limited_users(app):
    app.tautulli.sessions = [stream(1), stream(2)]
    app.tick(dt=91 * 60)
    assert app.tautulli.stopped == [("s2", "Done for today!")]
    assert dict(app.ledger.today("2026-01-07")) == {"1": 5460, "2": 5460}
    assert app.limiter.watching["1"] == [{"title": "Bluey", "state": "playing"}]


def test_paused_time_does_not_count(app):
    app.tautulli.sessions = [stream(1, "paused")]
    app.tick()
    assert app.ledger.today("2026-01-07") == []


def test_history_fills_in_users_who_are_not_watching(app):
    noon = WEDNESDAY.timestamp()
    app.tautulli.history = [
        {"user_id": 1, "started": noon, "duration": 600},
        {"user_id": 1, "started": noon, "duration": 60},
        {"user_id": 2, "started": noon - 86400, "duration": 600},
    ]
    app.tick()
    assert app.ledger.today("2026-01-07") == [("1", 660)]


def test_disabled_limit_is_not_enforced(app):
    assert app.save(2, enabled=False, daily=90).status_code == 200
    app.tautulli.sessions = [stream(2)]
    app.tick(dt=91 * 60)
    assert app.tautulli.stopped == []
    assert app.rules()["kid1"]["daily_minutes"] == 90  # remembered for next time
    app.save(2, daily=90)
    app.tick()
    assert len(app.tautulli.stopped) == 1


def test_weekend_minutes(app):
    app.save(2, daily=10, weekend=60)
    app.tautulli.sessions = [stream(2)]
    app.tick(SATURDAY, dt=30 * 60)
    assert app.tautulli.stopped == []
    app.save(2, daily=10)
    app.tick(SATURDAY, dt=0)
    assert len(app.tautulli.stopped) == 1


def test_lists_users_with_usage(app):
    today = datetime.now(ZoneInfo("UTC")).strftime("%Y-%m-%d")
    app.ledger.add(today, "1", 120)
    app.ledger.add(today, "2", 600)
    assert app.user(1)["used"] == 2 and app.user(1)["limit"] is None and not app.user(1)["enabled"]
    assert app.user(2)["used"] == 10 and app.user(2)["limit"] == 90 and app.user(2)["enabled"]
    assert app.user(5) is None


def test_saving_keeps_the_rest_of_the_file(app):
    assert app.save(2, daily=45).get_json()["users"][0]["daily_minutes"] == 45
    assert app.wake.is_set()
    expected = CONFIG.replace("daily_minutes: 90 ", "daily_minutes: 45 ").replace(
        "  kid1:\n", "  kid1:\n    enabled: true\n")
    assert app.path.read_text() == expected


def test_new_user_is_added_by_id(app):
    assert app.save(1, daily=60).status_code == 200
    assert app.rules()[1] == {"enabled": True, "daily_minutes": 60}
    assert "# Owner" in app.path.read_text()
    assert app.user(1)["enabled"]


def test_a_name_shared_by_two_users_is_split(app):
    app.save(3, daily=99)
    assert app.user(3)["daily_minutes"] == 99
    assert app.user(4)["daily_minutes"] == 30


@pytest.mark.parametrize("users", ["", "users:", "users: {}", "users: {kid9: {daily_minutes: 5}}", "users:\n  kid1:"])
def test_other_shapes_of_the_users_section(tmp_path, monkeypatch, users):
    app = Setup(tmp_path, monkeypatch, config=CONFIG.split("users:")[0] + users + "\n")
    for uid in (1, 2):
        assert app.save(uid, daily=60).status_code == 200
        assert app.user(uid)["daily_minutes"] == 60


@pytest.mark.parametrize("daily", [-1, 1441, "60", True, [1]])
def test_rejects_bad_minutes(app, daily):
    assert app.save(2, daily=daily).status_code == 400
    assert app.path.read_text() == CONFIG


def test_turning_on_needs_a_limit(app):
    assert app.save(1).status_code == 400
    assert app.save(2).status_code == 200  # has allowed_hours
    assert app.save(99, daily=5).status_code == 404


def test_password(tmp_path, monkeypatch):
    app = Setup(tmp_path, monkeypatch, password="hunter2")
    assert app.client.get("/").headers["Location"] == "login"
    assert app.client.get("/api/users").status_code == 401
    assert app.save(2, daily=500).status_code == 401
    assert app.client.post("/login", data={"password": "nope"}).status_code == 401
    assert app.client.post("/login", data={"password": "hunter2"}).status_code == 303
    assert app.client.get("/api/users").status_code == 200
    app.client.post("/logout")
    assert app.client.get("/api/users").status_code == 401


def test_errors_do_not_reveal_the_api_key(app, monkeypatch):
    def fail(*_, **__):
        raise RuntimeError("http://tautulli?apikey=secret-key")
    monkeypatch.setattr(FakeTautulli, "call", fail)
    response = app.client.get("/api/users")
    assert response.get_json()["connected"] is False
    app.path.write_text("users: [secret-key")
    broken = app.client.get("/api/users")
    assert broken.status_code == 500
    assert "secret-key" not in response.text + broken.text


def test_form_posts_from_other_sites_are_refused(app):
    response = app.client.post("/api/users/2", data='{"enabled": false}', content_type="text/plain")
    assert response.status_code == 415


def test_example_config_loads():
    cfg = screentime.load_config(os.path.join(ROOT, "config", "config.example.yml"))
    assert screentime.find_rule(cfg, {"username": "kid1"})


def test_status_log_finds_users_configured_by_username(app, caplog):
    app.tautulli.sessions = [stream(2)]
    with caplog.at_level("INFO"):
        app.tick(dt=600)
    assert "STATUS Kid One: 10/90 min used, 80 left [playing]" in caplog.text


def test_environment_wins_over_the_file(app, monkeypatch):
    def tautulli():
        return screentime.load_config(app.path)["tautulli"]
    assert tautulli() == {"url": "http://tautulli:8181", "apikey": "secret-key"}
    monkeypatch.setenv("TAUTULLI_URL", "")  # how Unraid passes an empty field
    monkeypatch.setenv("TAUTULLI_APIKEY", " from-env ")
    assert tautulli() == {"url": "http://tautulli:8181", "apikey": "from-env"}
    monkeypatch.setenv("TAUTULLI_URL", "10.0.0.5:8181")
    assert tautulli()["url"] == "http://10.0.0.5:8181"
    app.save(2, daily=45)
    assert "from-env" not in app.path.read_text()


def test_missing_config_is_created_and_usable(app):
    app.path.unlink()
    screentime.create_config(str(app.path))
    assert app.save(2, daily=45).status_code == 200
    assert app.rules() == {2: {"enabled": True, "daily_minutes": 45}}
    before = app.path.read_text()
    assert before.startswith("# Limits set on the web page")
    screentime.create_config(str(app.path))
    assert app.path.read_text() == before
