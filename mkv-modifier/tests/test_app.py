import json
import os
import subprocess
import sys
import time
import wave

import pytest

APP = os.path.join(os.path.dirname(__file__), "..", "app")
sys.path.insert(0, APP)

import mkv
import server


def run(*args):
    subprocess.run([str(a) for a in args], check=True, capture_output=True)


@pytest.fixture
def media(tmp_path, monkeypatch):
    """A media folder with Films/Film.mkv: subtitle, three audio, subtitle, one chapter, one attachment."""
    parts, root = tmp_path / "parts", tmp_path / "media"
    parts.mkdir()
    (root / "Films").mkdir(parents=True)
    with wave.open(str(parts / "a.wav"), "wb") as wav:
        wav.setparams((1, 2, 8000, 0, "NONE", ""))
        wav.writeframes(b"\0\0" * 8000 * 2)
    (parts / "s.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    (parts / "c.txt").write_text("CHAPTER01=00:00:00.000\nCHAPTER01NAME=Start\n")
    (parts / "note.txt").write_text("hi")
    wav, srt = parts / "a.wav", parts / "s.srt"
    run("mkvmerge", "-o", root / "Films/Film.mkv", "--chapters", parts / "c.txt",
        "--attach-file", parts / "note.txt", "--track-order", "0:0,1:0,2:0,3:0,4:0",
        "--language", "0:eng", "--track-name", "0:First", srt,
        "--language", "0:eng", "--track-name", "0:Main", wav,
        "--language", "0:fre", "--track-name", "0:Dub", wav,
        "--language", "0:ger", "--track-name", "0:Talk", wav,
        "--language", "0:eng", "--track-name", "0:Last", srt)
    monkeypatch.setattr(server, "MEDIA", str(root))
    server.jobs.clear()
    return root


@pytest.fixture
def client(media):
    return server.app.test_client()


FILM = "Films/Film.mkv"


def info(client, path=FILM):
    return client.get("/api/file", query_string={"path": path}).get_json()


def save(client, edits=None, remove=(), path=FILM, **extra):
    body = {"path": path, "version": info(client, path)["version"], "edits": edits or {}, "remove": list(remove), **extra}
    response = client.post("/api/save", json=body)
    job = response.get_json()
    while job.get("state") in ("queued", "running"):
        time.sleep(0.05)
        job = next(j for j in client.get("/api/jobs").get_json() if j["id"] == job["id"])
    return job


def names(client):
    return [t["name"] for t in info(client)["tracks"]]


def test_browse(client, media):
    (media / "notes.txt").write_text("x")
    (media / ".hidden").mkdir()
    top = client.get("/api/browse").get_json()
    assert (top["folders"], top["files"]) == (["Films"], [])
    assert [f["name"] for f in client.get("/api/browse?path=Films").get_json()["files"]] == ["Film.mkv"]


def test_edit_every_field(client):
    job = save(client, {
        "0": {"language": "pt-BR", "name": "Legendas -x \"é\"", "default": False, "forced": True, "commentary": True,
              "original": True, "hearing_impaired": True},
        "1": {"language": "ja", "name": "", "original": True, "commentary": True},
    })
    assert job["state"] == "done", job
    sub, audio, *others = info(client)["tracks"]
    assert (sub["language"], sub["name"], sub["default"], sub["forced"], sub["commentary"]) == \
        ("pt-BR", 'Legendas -x "é"', False, True, True)
    assert (sub["original"], sub["hearing_impaired"]) == (True, True)
    assert (audio["language"], audio["name"], audio["original"], audio["commentary"]) == ("ja", "", True, True)
    assert [t["name"] for t in others] == ["Dub", "Talk", "Last"]

    assert save(client, {"0": {"forced": False, "commentary": False, "original": False, "hearing_impaired": False}, "1": {"original": False}})["state"] == "done"
    sub, audio, *_ = info(client)["tracks"]
    assert (sub["original"], sub["hearing_impaired"]) == (False, False)
    assert (sub["forced"], sub["commentary"], audio["original"]) == (False, False, False)


def test_remove_audio_with_edits(client, media):
    film = media / FILM
    os.chmod(film, 0o640)
    before = mkv._identify(str(film))
    job = save(client, {"3": {"commentary": True}, "4": {"name": "Renamed"}}, remove=[2])
    assert job["state"] == "done", job
    tracks = info(client)["tracks"]
    assert [(t["type"], t["name"]) for t in tracks] == \
        [("subtitles", "First"), ("audio", "Main"), ("audio", "Talk"), ("subtitles", "Renamed")]
    assert tracks[2]["commentary"] and tracks[2]["language"] == "de"
    after = mkv._identify(str(film))
    assert after["chapters"] == before["chapters"] and len(after["attachments"]) == 1
    assert film.stat().st_mode & 0o777 == 0o640
    assert os.listdir(media / "Films") == ["Film.mkv"]


def test_remove_all_audio(client):
    assert save(client, remove=[1, 2, 3])["state"] == "done"
    assert names(client) == ["First", "Last"]


@pytest.mark.parametrize("script", [
    "import sys; print('#GUI#error Disk full.'); sys.exit(2)",
    "import os, signal; os.kill(os.getpid(), signal.SIGKILL)",
    "import sys; print('#GUI#warning Something was skipped.'); sys.exit(1)",
])
def test_failed_rewrite_keeps_original(client, media, monkeypatch, script):
    original = (media / FILM).read_bytes()
    popen = subprocess.Popen

    def broken(args, **kwargs):
        if "--gui-mode" in args:
            with open(args[args.index("-o") + 1], "w") as partial:
                partial.write("partial")
            args = [sys.executable, "-c", script]
        return popen(args, **kwargs)

    monkeypatch.setattr(mkv.subprocess, "Popen", broken)
    job = save(client, {"1": {"name": "New"}}, remove=[2])
    assert job["state"] == ("warnings" if "warning" in script else "error"), job
    assert (media / FILM).read_bytes() == original
    assert os.listdir(media / "Films") == ["Film.mkv"]


def test_dropped_track_is_noticed(client, media, monkeypatch):
    """mkvmerge skips tracks it does not support; that must not cost the user a track."""
    original = (media / FILM).read_bytes()
    popen = subprocess.Popen

    def skipping(args, **kwargs):
        if "--gui-mode" in args:
            args = [*args[:-1], "--no-subtitles", args[-1]]
        return popen(args, **kwargs)

    monkeypatch.setattr(mkv.subprocess, "Popen", skipping)
    assert save(client, remove=[2], accept_warnings=True)["state"] == "error"
    assert (media / FILM).read_bytes() == original


def test_no_space(client, media, monkeypatch):
    monkeypatch.setattr(mkv.shutil, "disk_usage", lambda _: type("Usage", (), {"free": 10}))
    job = save(client, remove=[1])
    assert job["state"] == "error" and "space" in job["message"]


def test_cancel(client, media, monkeypatch):
    original = (media / FILM).read_bytes()
    popen = subprocess.Popen
    monkeypatch.setattr(mkv.subprocess, "Popen", lambda args, **kwargs: popen(
        ["sleep", "30"] if "--gui-mode" in args else args, **kwargs))
    body = {"path": FILM, "version": info(client)["version"], "remove": [1]}
    job = client.post("/api/save", json=body).get_json()
    assert "already being saved" in client.post("/api/save", json=body).get_json()["error"]
    client.post(f"/api/jobs/{job['id']}/cancel", json={})
    deadline = time.time() + 5
    while client.get("/api/jobs").get_json()[0]["state"] != "cancelled":
        assert time.time() < deadline
        time.sleep(0.05)
    assert (media / FILM).read_bytes() == original


def test_changed_file_is_refused(client, media):
    old = info(client)["version"]
    os.utime(media / FILM)
    response = client.post("/api/save", json={"path": FILM, "version": old, "edits": {"0": {"name": "x"}}})
    assert response.status_code == 400 and "changed" in response.get_json()["error"]
    assert names(client)[0] == "First"


@pytest.mark.parametrize("edits, remove", [
    ({"0": {"enabled": True}}, []),        # not a subtitle setting here
    ({"1": {"forced": True}}, []),         # not an audio setting here
    ({"0": {"forced": 1}}, []),
    ({"9": {"name": "x"}}, []),
    ({"0": {"name": "a\nb"}}, []),
    ({"0": {"language": "nonsense"}}, []),
    ({}, [0]),                             # a subtitle track
    ({}, [True]),
    ({}, []),
])
def test_invalid_requests_change_nothing(client, media, edits, remove):
    original = (media / FILM).read_bytes()
    job = save(client, edits, remove)
    assert job.get("error") or job["state"] == "error"
    assert (media / FILM).read_bytes() == original


def test_paths_stay_inside_media(client, media):
    outside = media.parent / "outside"
    outside.mkdir()
    (media / FILM).rename(outside / "Secret.mkv")
    (media / "link").symlink_to(outside)
    for path in ("../outside/Secret.mkv", "link/Secret.mkv", "/../outside/Secret.mkv", "missing.mkv"):
        assert client.get("/api/file", query_string={"path": path}).status_code == 400
    assert client.get("/api/browse?path=..").status_code == 400
    assert client.get("/api/browse?path=link").status_code == 400


def test_save_needs_json_content_type(client):
    """Other web sites can only send plain forms without the browser asking first."""
    response = client.post("/api/save", data=json.dumps({"path": FILM}), content_type="text/plain")
    assert response.status_code == 415


def test_not_a_real_mkv(client, media):
    (media / "fake.mkv").write_text("not a film")
    assert client.get("/api/file?path=fake.mkv").status_code == 400


def test_languages(client):
    data = client.get("/api/languages").get_json()
    known = dict(data["languages"])
    assert known["en"] == "English" and known[data["aliases"]["fre"]] == "French"


@pytest.fixture
def login(monkeypatch):
    monkeypatch.setattr(server, "USERNAME", "paul")
    monkeypatch.setattr(server, "PASSWORD", "pä:ss $1")
    monkeypatch.setattr(server, "FAILED_LOGIN_DELAY", 0)
    server.sessions.clear()


def sign_in(client, username="paul", password="pä:ss $1", **kwargs):
    return client.post("/login", data={"username": username, "password": password}, **kwargs)


def test_login_protects_everything_but_the_sign_in_page(client, login):
    public = {"/healthz", "/login", "/static/<path:filename>"}
    routes = [rule for rule in server.app.url_map.iter_rules() if rule.rule not in public]
    assert len(routes) >= 7
    for rule in routes:
        method = "POST" if "POST" in rule.methods else "GET"
        response = client.open(rule.rule.replace("<job_id>", "x"), method=method, json={} if method == "POST" else None)
        if rule.rule == "/":
            assert (response.status_code, response.headers["Location"]) == (302, "login")
        else:
            assert response.status_code == 401, rule.rule
    assert client.get("/missing").status_code == 401
    for address in ("/healthz", "/login", "/static/style.css"):
        assert client.get(address).status_code == 200


def test_sign_in_and_out(client, login):
    response = sign_in(client, headers={"Origin": "https://mkv.example"})
    assert (response.status_code, response.headers["Location"]) == (303, "./")
    cookie = response.headers["Set-Cookie"]
    assert "Secure" in cookie and "HttpOnly" in cookie and "SameSite=Lax" in cookie
    client = server.app.test_client()
    assert "Secure" not in sign_in(client, headers={"Origin": "http://tower:8480"}).headers["Set-Cookie"]
    assert client.get("/api/browse").status_code == 200
    assert b'id="signout" method' in client.get("/").data
    assert client.get("/login").status_code == 302

    stolen = client.get_cookie(server.COOKIE).value
    assert client.post("/logout").headers["Location"] == "login"
    assert client.get("/api/browse").status_code == 401
    client.set_cookie(server.COOKIE, stolen)
    assert client.get("/api/browse").status_code == 401


def test_sign_in_expires(client, login, monkeypatch):
    monkeypatch.setattr(server, "SESSION_SECONDS", -1)
    sign_in(client)
    client.set_cookie(server.COOKIE, list(server.sessions)[-1])
    assert client.get("/api/browse").status_code == 401


@pytest.mark.parametrize("username, password", [
    ("paul", "wrong"), ("other", "pä:ss $1"), ("paul", ""), ("", ""),
])
def test_wrong_credentials(client, login, username, password):
    response = sign_in(client, username, password)
    assert response.status_code == 401 and "Set-Cookie" not in response.headers
    assert b'id="failed" role' in response.data
    assert client.get("/api/browse").status_code == 401


def test_no_login_configured(client):
    assert client.get("/login").headers["Location"] == "./"
    assert b'id="signout" hidden' in client.get("/").data


@pytest.mark.parametrize("name, password, ok", [
    ("", "", True), ("paul", "x", True), ("paul", "", False), ("", "x", False), ("pa:ul", "x", True),
])
def test_incomplete_login_settings_are_refused(monkeypatch, name, password, ok):
    monkeypatch.setattr(server, "USERNAME", name)
    monkeypatch.setattr(server, "PASSWORD", password)
    assert (server.login_problem() is None) == ok


def ffmpeg(target, *options, streams=("testsrc2=s=160x120:r=25:d=4", "sine=d=4")):
    inputs = [arg for stream in streams for arg in ("-f", "lavfi", "-i", stream)]
    maps = [arg for number in range(len(streams)) for arg in ("-map", number)]
    run("ffmpeg", "-y", *inputs, *maps, *options, target)


def fingerprint(path, stored_audio=False):
    """Checksums of the decoded video and audio, or of the audio as stored in the file.

    MP4 tells players to skip the padding at the start of AAC audio. MKV keeps the padding and
    starts the video that much later instead, so there the decoded audio differs by the padding.
    """
    audio = ["-c:a", "copy"] if stored_audio else []
    done = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v", "-map", "0:a", *audio,
                           "-f", "streamhash", "-"], check=True, capture_output=True, text=True)
    return done.stdout


def audio_offset(path):
    """Seconds between the first video and the first audio packet."""
    first = []
    for kind in "va":
        done = subprocess.run(["ffprobe", "-v", "error", "-select_streams", kind, "-show_entries", "packet=pts_time",
                               "-of", "csv=p=0", str(path)], check=True, capture_output=True, text=True)
        first.append(min(float(line.strip(",")) for line in done.stdout.split() if "N/A" not in line))
    return first[0] - first[1]


def convert(client, path, **options):
    job = client.post("/api/convert", json={"path": path, **options}).get_json()
    while job.get("state") in ("queued", "running"):
        time.sleep(0.05)
        job = next(j for j in client.get("/api/jobs").get_json() if j["id"] == job["id"])
    return job


@pytest.mark.parametrize("delete", [False, True])
@pytest.mark.parametrize("name, options", [
    ("a.mp4", ["-c:v", "libx264", "-bf", "2", "-c:a", "aac"]),
    ("a.MOV", ["-c:v", "libx264", "-c:a", "pcm_s16be"]),
    ("a.avi", ["-c:v", "mpeg4", "-vtag", "XVID", "-bf", "2", "-c:a", "libmp3lame"]),
    ("a.ts", ["-c:v", "libx264", "-c:a", "ac3"]),
    ("a.mpg", ["-c:v", "mpeg2video", "-c:a", "mp2"]),
    ("a.webm", ["-c:v", "libvpx", "-c:a", "libvorbis"]),
])
def test_convert_is_lossless(client, media, name, options, delete):
    source = media / name
    ffmpeg(source, *options)
    stored_audio = name == "a.mp4"
    before, offset = fingerprint(source, stored_audio), audio_offset(source)
    job = convert(client, name, delete_original=delete)
    assert (job["state"], job["warnings"], job["target"]) == ("done", [], "a.mkv"), job
    assert fingerprint(media / "a.mkv", stored_audio) == before
    assert audio_offset(media / "a.mkv") == pytest.approx(offset, abs=0.005)
    assert source.exists() != delete
    assert sorted(os.listdir(media)) == sorted(["Films", "a.mkv"] + ([] if delete else [name]))


def test_convert_keeps_original_when_a_track_is_lost(client, media):
    """mkvmerge leaves this kind of audio out without any warning."""
    ffmpeg(media / "a.ts", "-c:v", "libx264", "-c:a", "s302m", "-strict", "-2", "-ar", "48000", "-ac", "2")
    job = convert(client, "a.ts", delete_original=True)
    assert job["state"] == "done" and "lacks 1 audio track" in job["warnings"][0]
    assert (media / "a.ts").exists() and (media / "a.mkv").exists()


@pytest.mark.parametrize("degrees", [90, 180, 270])
def test_convert_keeps_rotation(client, media, tmp_path, degrees):
    ffmpeg(tmp_path / "flat.mp4", "-c:v", "libx264", "-c:a", "aac")
    run("ffmpeg", "-y", "-display_rotation", degrees, "-i", tmp_path / "flat.mp4", "-c", "copy", media / "a.mp4")

    def rotation(path):
        done = subprocess.run(["ffprobe", "-v", "error", "-show_streams", str(path)],
                              capture_output=True, text=True, check=False)
        return next(int(line.split("=")[1]) % 360 for line in done.stdout.splitlines() if line.startswith("rotation="))

    assert "rotated" in convert(client, "a.mp4", delete_original=True)["warnings"][0]
    assert rotation(media / "a.mkv") == degrees and not (media / "a.mp4").exists()


def test_convert_never_overwrites(client, media):
    (media / "Films/Film.mp4").write_text("x")
    original = (media / FILM).read_bytes()
    assert "already exists" in convert(client, "Films/Film.mp4", delete_original=True)["error"]
    assert (media / FILM).read_bytes() == original and (media / "Films/Film.mp4").exists()


def test_convert_failure_leaves_everything(client, media):
    ffmpeg(media / "a.avi", "-c:v", "mpeg4", "-c:a", "adpcm_ms")  # audio that mkvmerge refuses
    (media / "b.mp4").write_text("not a video")
    for name in ("a.avi", "b.mp4"):
        assert convert(client, name, delete_original=True)["state"] == "error"
    assert sorted(os.listdir(media)) == ["Films", "a.avi", "b.mp4"]


def test_convert_takes_one_dvd_file_at_a_time(client, media):
    for number in (1, 2):
        ffmpeg(media / f"VTS_01_{number}.VOB", "-c:v", "mpeg2video", "-c:a", "ac3", "-f", "vob")
    convert(client, "VTS_01_1.VOB", delete_original=True)
    assert mkv._media_info(str(media / "VTS_01_1.mkv"))["duration"] < 5
    assert sorted(os.listdir(media)) == ["Films", "VTS_01_1.mkv", "VTS_01_2.VOB"]


def test_convert_only_takes_other_videos(client, media):
    (media / "notes.txt").write_text("x")
    for path in (FILM, "notes.txt", "../a.mp4", None):
        assert client.post("/api/convert", json={"path": path}).status_code == 400
