import json
import os
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
sys.path.insert(0, os.path.dirname(__file__))

import fake_hdhomerun
import server
import tv

ANNA, BEN, CARA = "a" * 32, "b" * 32, "c" * 32


@pytest.fixture
def device(monkeypatch):
    fake = fake_hdhomerun.start()
    monkeypatch.setattr(server, "HOST", "%s:%d" % fake.server_address)
    yield fake
    fake.shutdown()


@pytest.fixture
def client(device, tmp_path, monkeypatch):
    player = tv.Tv(tv.Encoder(bitrate=4), str(tmp_path))
    monkeypatch.setattr(server, "player", player)
    yield server.app.test_client()
    player.stop_all()


def wait_for(check, seconds=30):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(0.2)
    raise AssertionError("Timed out")


def watch(client, viewer, channel):
    assert client.post("/api/watch", json={"viewer": viewer, "channel": channel}).status_code == 200


def settled(client, viewer):
    def check():
        reply = client.get(f"/api/state/{viewer}").json
        return reply if reply["state"] != "starting" else None
    return wait_for(check)


def test_channel_list_leaves_out_what_cannot_be_played(client):
    reply = client.get("/api/channels").json
    assert [c["number"] for c in reply["channels"]] == ["2.1", "4.1", "5.1", "7.1"]
    assert reply["channels"][0] == {"number": "2.1", "name": "Interlaced", "hd": True}


@pytest.mark.parametrize("host", ["", "127.0.0.1:1"])
def test_unreachable_device_is_explained(client, monkeypatch, host):
    monkeypatch.setattr(server, "HOST", host)
    reply = client.get("/api/channels")
    assert reply.status_code == 502 and "HDHomeRun" in reply.json["error"]


@pytest.mark.parametrize("channel, size", [("2.1", (1920, 1080)), ("4.1", (1280, 720)), ("5.1", (704, 480))])
def test_channel_becomes_browser_video(client, tmp_path, channel, size):
    watch(client, ANNA, channel)
    assert settled(client, ANNA)["state"] == "ready"
    playlist = client.get(f"/stream/{ANNA}/index.m3u8")
    assert playlist.mimetype == "application/vnd.apple.mpegurl"
    names = [line for line in playlist.text.splitlines() if line.endswith(".ts")]
    segment = tmp_path / "segment.ts"
    segment.write_bytes(client.get(f"/stream/{ANNA}/{names[1]}").data)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(segment)],
        check=True, capture_output=True).stdout)["streams"]
    video = next(s for s in probe if s["codec_type"] == "video")
    audio = next(s for s in probe if s["codec_type"] == "audio")
    assert (video["codec_name"], video["width"], video["height"]) == ("h264", *size)
    assert video["field_order"] == "progressive" and 58 <= int(video["nb_read_frames"]) <= 62
    assert (audio["codec_name"], audio["channels"]) == ("aac", 2)


def test_same_channel_uses_one_tuner_and_is_released(client, device):
    watch(client, ANNA, "5.1")
    watch(client, BEN, "5.1")
    assert settled(client, BEN)["state"] == "ready"
    assert device.tuners._value == 1
    client.post(f"/api/leave/{ANNA}")
    assert client.get(f"/stream/{BEN}/index.m3u8").status_code == 200
    client.post(f"/api/leave/{BEN}")
    wait_for(lambda: device.tuners._value == 2)
    wait_for(lambda: not os.listdir(server.player.work_dir))


def test_changing_channel_releases_the_old_one(client, device):
    watch(client, ANNA, "5.1")
    assert settled(client, ANNA)["state"] == "ready"
    watch(client, ANNA, "4.1")
    assert settled(client, ANNA)["state"] == "ready"
    wait_for(lambda: device.tuners._value == 1)


def test_all_tuners_in_use(client):
    for viewer, channel in ((ANNA, "2.1"), (BEN, "4.1")):
        watch(client, viewer, channel)
        assert settled(client, viewer)["state"] == "ready"
    watch(client, CARA, "5.1")
    assert "All tuners are in use" in settled(client, CARA)["error"]


def test_no_signal(client):
    watch(client, ANNA, "7.1")
    assert "signal may be too weak" in settled(client, ANNA)["error"]


def test_silent_viewer_is_dropped(client, device, monkeypatch):
    watch(client, ANNA, "5.1")
    assert settled(client, ANNA)["state"] == "ready"
    monkeypatch.setattr(tv, "VIEWER_TIMEOUT", 0)
    time.sleep(0.1)
    server.player.clean_up()
    assert client.get(f"/api/state/{ANNA}").json["state"] == "gone"
    wait_for(lambda: device.tuners._value == 2)


def test_bad_requests(client):
    assert client.post("/api/watch", json={"viewer": "../x", "channel": "5.1"}).status_code == 400
    assert client.post("/api/watch", json={"viewer": ANNA, "channel": "99.1"}).status_code == 502
    watch(client, ANNA, "5.1")
    assert client.get(f"/stream/{ANNA}/..%2f..%2fetc%2fpasswd").status_code == 404


def test_falls_back_to_cpu(monkeypatch):
    monkeypatch.setattr(tv.glob, "glob", lambda _: ["/dev/null"])
    assert tv.find_encoder(8).device is None
