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
    player = tv.Tv(tv.Encoder(), str(tmp_path))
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


def watch(client, viewer, channel, **quality):
    assert client.post("/api/watch", json={"viewer": viewer, "channel": channel, **quality}).status_code == 200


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


def streams_in_segment(client, playlist, tmp_path):
    names = [line for line in playlist.splitlines() if line.endswith((".ts", ".m4s"))]
    start = client.get(f"/stream/{ANNA}/init.mp4").data if names[1].endswith(".m4s") else b""
    segment = tmp_path / "segment"
    segment.write_bytes(start + client.get(f"/stream/{ANNA}/{names[1]}").data)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_streams", "-of", "json", str(segment)],
        check=True, capture_output=True).stdout)["streams"]
    return [next(s for s in probe if s["codec_type"] == kind) for kind in ("video", "audio")]


@pytest.mark.parametrize("channel, size", [("2.1", (1920, 1080)), ("4.1", (1280, 720)), ("5.1", (704, 480))])
def test_channel_becomes_browser_video(client, tmp_path, channel, size):
    watch(client, ANNA, channel)
    assert settled(client, ANNA)["state"] == "ready"
    playlist = client.get(f"/stream/{ANNA}/index.m3u8")
    assert playlist.mimetype == "application/vnd.apple.mpegurl"
    video, audio = streams_in_segment(client, playlist.text, tmp_path)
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
    assert tv.find_encoder().device is None


@pytest.mark.parametrize("channel, bitrate, height", [("2.1", 2, 720), ("4.1", 1, 480), ("5.1", 2, 480)])
def test_low_bandwidth_makes_the_picture_smaller(client, tmp_path, channel, bitrate, height):
    watch(client, ANNA, channel, bitrate=bitrate)
    assert settled(client, ANNA)["state"] == "ready"
    video, _ = streams_in_segment(client, client.get(f"/stream/{ANNA}/index.m3u8").text, tmp_path)
    assert video["height"] == height


def test_changing_quality_while_watching(client, device):
    watch(client, ANNA, "5.1", bitrate=8)
    watch(client, BEN, "5.1", bitrate=8)
    assert settled(client, ANNA)["state"] == "ready"
    watch(client, ANNA, "5.1", bitrate=2)
    assert settled(client, ANNA)["state"] == "ready"
    assert client.get(f"/api/state/{BEN}").json["state"] == "ready"
    client.post(f"/api/leave/{BEN}")
    wait_for(lambda: device.tuners._value == 1)


def test_h265_is_packaged_for_browsers(client, tmp_path, monkeypatch):
    """Encodes on the CPU, because tests have no graphics. Only the packaging is the real one."""
    monkeypatch.setattr(server.player.encoder, "codecs", ("h264", "h265"))
    monkeypatch.setattr(server.player.encoder, "video", lambda codec, bitrate: [
        "-pix_fmt", "yuv420p", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error"])
    watch(client, ANNA, "5.1", codec="h265")
    assert settled(client, ANNA)["state"] == "ready"
    playlist = client.get(f"/stream/{ANNA}/index.m3u8").text
    assert '#EXT-X-MAP:URI="init.mp4"' in playlist
    video, audio = streams_in_segment(client, playlist, tmp_path)
    assert (video["codec_name"], video["codec_tag_string"], audio["codec_name"]) == ("hevc", "hvc1", "aac")


@pytest.mark.parametrize("quality", [{"codec": "h265"}, {"codec": "x"}, {"bitrate": 3}, {"bitrate": "8"}])
def test_unavailable_quality_is_refused(client, quality):
    assert client.post("/api/watch", json={"viewer": ANNA, "channel": "5.1", **quality}).status_code == 400


@pytest.mark.parametrize("failing, codecs, shrinks", [
    ([], ("h264", "h265"), True),
    ([("h265", 2)], ("h264",), True),
    ([("h264", 2)], ("h264", "h265"), False),
])
def test_uses_what_the_graphics_can_do(monkeypatch, failing, codecs, shrinks):
    monkeypatch.setattr(tv.glob, "glob", lambda _: ["/dev/dri/renderD128"])
    monkeypatch.setattr(tv, "works", lambda encoder, codec, bitrate: (codec, bitrate) not in failing)
    encoder = tv.find_encoder()
    assert (encoder.device, encoder.codecs, encoder.shrinks) == ("/dev/dri/renderD128", codecs, shrinks)
    assert ("scale_vaapi" in " ".join(encoder.video("h264", 2))) == shrinks
    assert "scale_vaapi" not in " ".join(encoder.video("h264", 8))
