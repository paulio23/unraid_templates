import json
import os
import re
import subprocess
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
sys.path.insert(0, os.path.dirname(__file__))

import fake_hdhomerun
import names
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
def client(device, tmp_path, tmp_path_factory, monkeypatch):
    player = tv.Tv(tv.Encoder(), str(tmp_path))
    monkeypatch.setattr(server, "player", player)
    empty = tmp_path_factory.mktemp("config") / "channels.conf"
    empty.touch()
    monkeypatch.setattr(server, "NAMES_FILE", str(empty))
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
        reply = client.get(f"/api/state/{viewer}?start=3").json  # enough to look at a whole piece
        return reply if reply["state"] != "starting" else None
    return wait_for(check)


def test_channel_list_leaves_out_what_cannot_be_played(client):
    reply = client.get("/api/channels").json
    assert [c["number"] for c in reply["channels"]] == ["2.1", "4.1", "5.1", "7.1"]
    assert reply["channels"][0] == {"number": "2.1", "name": "Interlaced", "hd": True,
                                    "signal": {"quality": 92, "strength": 100}}
    assert reply["channels"][2]["signal"] is None  # not saved by the scan


@pytest.mark.parametrize("quality, strength, expected", [
    (76.4, 88, {"quality": 76, "strength": 88}), ("76", None, {"quality": 76, "strength": None}),
    (0, 0, {"quality": 0, "strength": 0}), (None, 88, None), ("none", 88, None),
])
def test_signal_readings(quality, strength, expected):
    assert tv.signal(quality, strength) == expected


def test_live_signal(client, monkeypatch):
    live = lambda number: client.get(f"/api/signal/{number}").json["signal"]
    assert live("5.1") is None
    watch(client, ANNA, "5.1")
    assert settled(client, ANNA)["state"] == "ready"
    assert live("5.1") == {"quality": 76, "strength": 88}
    assert live("4.1") is None
    monkeypatch.setattr(server, "HOST", "127.0.0.1:1")
    assert live("5.1") is None


def test_names_file_can_be_edited_without_a_restart(client, caplog):
    listed = lambda: [c["name"] for c in client.get("/api/channels").json["channels"]]
    # As Windows Notepad saves it, with a byte order mark.
    lines = ["# 5.1 = No", "", "2.1 = CBS (WFSB)", " 4.1=UniMás = #1 ", "5.1 =", "7.1 Fox", "99.1 = Not received"]
    with open(server.NAMES_FILE, "w", encoding="utf-8-sig", newline="\r\n") as file:
        file.write("\n".join(lines))
    assert listed() == ["CBS (WFSB)", "UniMás = #1", "Another", "Weak"]
    assert "line 6" in caplog.text and "line 5" not in caplog.text
    with open(server.NAMES_FILE, "w") as file:
        file.write("5.1 = Fox")
    assert listed() == ["Interlaced", "Progressive", "Fox", "Weak"]


def test_prefilled_names_file(tmp_path, caplog):
    path = tmp_path / "channels.conf"
    names.create(str(path))
    assert names.read(str(path))["3.1"] == "CBS (WFSB)"
    path.write_text("3.1 = Mine")
    names.create(str(path))
    assert names.read(str(path)) == {"3.1": "Mine"}
    assert not caplog.records  # every prefilled line can be read


def test_names_without_a_mapped_folder(tmp_path):
    path = tmp_path / "missing" / "channels.conf"
    names.create(str(path))
    assert not path.parent.exists()
    assert names.read(str(path))["35.10"] == "WEST (WHCT)"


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
    monkeypatch.setattr(server.player.encoder, "video", lambda settings: [
        "-pix_fmt", "yuv420p", "-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error"])
    watch(client, ANNA, "5.1", codec="h265")
    assert settled(client, ANNA)["state"] == "ready"
    playlist = client.get(f"/stream/{ANNA}/index.m3u8").text
    assert '#EXT-X-MAP:URI="init.mp4"' in playlist
    video, audio = streams_in_segment(client, playlist, tmp_path)
    assert (video["codec_name"], video["codec_tag_string"], audio["codec_name"]) == ("hevc", "hvc1", "aac")


@pytest.mark.parametrize("quality", [{"codec": "h265"}, {"codec": "x"}, {"bitrate": 3}, {"bitrate": "8"},
                                     {"check": 0}, {"height": "720"}, {"effort": "slow"}])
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
    assert ("scale_vaapi" in " ".join(encoder.video(tv.Settings(bitrate=2)))) == shrinks
    assert "scale_vaapi" not in " ".join(encoder.video(tv.Settings()))


@pytest.mark.parametrize("channel, settings, size, frames", [
    ("2.1", {"height": 480, "fps": 30, "effort": "fast", "audio": 128, "piece": 2}, (854, 480), 60),
    ("4.1", {"height": "full", "bitrate": 2, "effort": "best", "audio": 320, "piece": 0.5, "check": 0.5}, (1280, 720), 30),
])
def test_advanced_settings(client, tmp_path, channel, settings, size, frames):
    watch(client, ANNA, channel, **settings)
    wait_for(lambda: client.get(f"/api/state/{ANNA}?start=3").json["state"] == "ready")
    video, audio = streams_in_segment(client, client.get(f"/stream/{ANNA}/index.m3u8").text, tmp_path)
    assert (video["width"], video["height"], audio["codec_name"]) == (*size, "aac")
    assert abs(int(video["nb_read_frames"]) - frames) <= 1


def test_each_viewer_decides_when_to_start(client):
    watch(client, ANNA, "5.1", piece=0.5)
    states = lambda: [client.get(f"/api/state/{ANNA}?start={s}").json["state"] for s in (0.5, 3)]
    assert wait_for(lambda: (now := states()) != ["starting", "starting"] and now) == ["ready", "starting"]


def test_page_offers_what_the_server_accepts():
    page = open(os.path.join(os.path.dirname(tv.__file__), "static", "index.html")).read()
    for name, choices in tv.CHOICES.items():
        menu = re.search(rf'<select name="{name}">(.*?)</select>', page, re.S)[1]
        assert set(re.findall(r'value="(.*?)"', menu)) == {str(c) for c in choices}
        assert re.search(r'value="(.*?)" selected', menu)[1] == str(tv.Settings._field_defaults[name])


@pytest.mark.parametrize("settings, options", [
    ({}, "deinterlace_vaapi=rate=field:auto=1,fps=60000/1001 -c:v h264_vaapi"),
    ({"fps": 30, "height": 480}, "rate=frame:auto=1,fps=30000/1001,scale_vaapi=w=-2:h='min(480,ih)' -c:v"),
    ({"codec": "h265", "effort": "best"}, "-c:v hevc_vaapi -profile:v main -compression_level 1"),
])
def test_graphics_options(settings, options):
    assert options in " ".join(tv.Encoder("/dev/dri/renderD128").video(tv.Settings(**settings)))


def running():
    return sorted(number for number, _ in server.player.streams)


def test_last_channel_keeps_running_if_wanted(client, device, monkeypatch):
    watch(client, ANNA, "5.1", keep=True)
    assert settled(client, ANNA)["state"] == "ready"
    watch(client, ANNA, "4.1", keep=True)
    assert settled(client, ANNA)["state"] == "ready"
    assert running() == ["4.1", "5.1"] and device.tuners._value == 0
    watch(client, ANNA, "5.1", keep=True)
    assert client.get(f"/api/state/{ANNA}").json["state"] == "ready"  # at once
    real = time.monotonic
    monkeypatch.setattr(tv.time, "monotonic", lambda: real() + tv.KEEP_LAST + 1)
    client.get(f"/api/state/{ANNA}")
    server.player.clean_up()
    assert running() == ["5.1"]


def test_neighbors_are_tuned_ahead_if_wanted(client, device, monkeypatch):
    monkeypatch.setattr(tv, "AHEAD_DELAY", 0.1)
    watch(client, ANNA, "2.1", ahead=True)
    wait_for(lambda: running() == ["2.1", "4.1"])
    wait_for(lambda: server.player.streams["4.1", tv.Settings()].seconds >= 3)
    watch(client, ANNA, "4.1", ahead=False)
    assert client.get(f"/api/state/{ANNA}").json["state"] == "ready"  # at once
    assert running() == ["4.1"]
    client.post(f"/api/leave/{ANNA}")
    wait_for(lambda: device.tuners._value == 2)


def test_chosen_channel_takes_the_tuner_of_a_spare_one(client):
    watch(client, ANNA, "4.1", keep=True)
    assert settled(client, ANNA)["state"] == "ready"
    watch(client, ANNA, "2.1", keep=True)
    assert settled(client, ANNA)["state"] == "ready"
    watch(client, BEN, "5.1")
    assert settled(client, BEN)["state"] == "ready"
    assert running() == ["2.1", "5.1"]


def test_leaving_stops_spare_channels(client, device):
    watch(client, ANNA, "5.1", keep=True)
    watch(client, ANNA, "4.1", keep=True)
    client.post(f"/api/leave/{ANNA}")
    assert running() == []
    wait_for(lambda: device.tuners._value == 2)


def test_spare_channel_does_not_push_out_a_watched_one(client, monkeypatch):
    monkeypatch.setattr(tv, "AHEAD_DELAY", 0.1)
    watch(client, BEN, "5.1")
    watch(client, ANNA, "2.1", ahead=True)
    assert settled(client, ANNA)["state"] == settled(client, BEN)["state"] == "ready"
    time.sleep(1)
    server.player.clean_up()
    assert running() == ["2.1", "5.1"]


def test_viewer_is_known_before_tuning(client, monkeypatch):
    """Otherwise a quick "all tuners in use" is taken for a spare channel's, and no tuner is freed."""
    known = []
    run = tv.Stream.run
    monkeypatch.setattr(tv.Stream, "run", lambda self: (known.append(bool(self.viewers)), run(self)))
    for channel in ("5.1", "4.1", "5.1"):
        watch(client, ANNA, channel)
    wait_for(lambda: len(known) == 3)
    assert known == [True] * 3
