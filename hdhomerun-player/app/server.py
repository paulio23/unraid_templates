"""Web page and HTTP API for HDHomeRun Player."""
import logging
import os
import re
import shutil
import signal
import sys
import threading
import time

from flask import Flask, abort, jsonify, request, send_from_directory

import names
import tv

HOST = re.sub(r"^https?://|/+$", "", os.environ.get("HDHOMERUN_HOST", "").strip())
PORT = int(os.environ.get("PORT", "8080"))
WORK_DIR = os.environ.get("WORK_DIR", "/dev/shm/streams")
NAMES_FILE = os.path.join(os.environ.get("CONFIG_DIR", "/config"), "channels.conf")
VIEWER = re.compile(r"[0-9a-f]{32}")
BITRATES = [1, 2, 4, 8, 12, 20]  # megabits per second
KINDS = {".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t", ".m4s": "video/iso.segment", ".mp4": "video/mp4"}

log = logging.getLogger("hdhomerun-player")
app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 10_000
default_bitrate = 8
player = tv.Tv(tv.Encoder(), WORK_DIR)


@app.errorhandler(tv.TvError)
def on_tv_error(err):
    return jsonify(error=str(err)), 502


@app.after_request
def no_cache(response):
    if not request.path.endswith((".ts", ".m4s")):
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/")
def page():
    return app.send_static_file("index.html")


@app.get("/healthz")
def health():
    return "ok"


@app.get("/api/channels")
def channels():
    chosen = names.read(NAMES_FILE)
    listed = [{"number": c["number"], "name": chosen.get(c["number"]) or c["name"], "hd": c["hd"],
               "signal": c["signal"]}
              for c in tv.read_lineup(HOST)]
    return jsonify(channels=listed, gpu=bool(player.encoder.device), codecs=player.encoder.codecs,
                   bitrates=sorted({*BITRATES, default_bitrate}), bitrate=default_bitrate)


@app.get("/api/signal/<number>")
def live_signal(number):
    return jsonify(signal=tv.read_signal(HOST, number))


@app.post("/api/watch")
def watch():
    body = request.get_json()
    viewer, number = str(body.get("viewer")), body.get("channel")
    choices = {"codec": player.encoder.codecs, "bitrate": (*BITRATES, default_bitrate), **tv.CHOICES}
    chosen = {"bitrate": default_bitrate, **{k: body[k] for k in choices if k in body}}
    if not VIEWER.fullmatch(viewer) or any(value not in choices[name] for name, value in chosen.items()):
        abort(400)
    lineup = tv.read_lineup(HOST)
    place = next((i for i, c in enumerate(lineup) if c["number"] == number), None)
    if place is None:
        raise tv.TvError(f"Channel {number} is not in the channel list.")
    neighbors = []
    if body.get("ahead") is True:
        neighbors = [lineup[i] for i in (place + 1, place - 1) if 0 <= i < len(lineup)]
    player.watch(viewer, lineup[place], tv.Settings(**chosen), body.get("keep") is True, neighbors)
    return jsonify(state="starting")


@app.get("/api/state/<viewer>")
def state(viewer):
    stream = player.find(viewer)
    if not stream:
        return jsonify(state="gone")
    return jsonify(state=stream.state(request.args.get("start", 1, float)), error=stream.error)


@app.post("/api/leave/<viewer>")
def leave(viewer):
    player.leave(viewer)
    return "", 204


@app.get("/stream/<viewer>/<name>")
def stream_file(viewer, name):
    stream = player.find(viewer)
    if not stream or stream.error:
        abort(404)
    return send_from_directory(stream.folder, name, mimetype=KINDS.get(os.path.splitext(name)[1]))


def clean_up_forever():
    while True:
        time.sleep(5)
        player.clean_up()


def shut_down(*_):
    # From a thread, because the signal can arrive while the main thread holds the lock.
    threading.Thread(target=lambda: (player.stop_all(), os._exit(0))).start()


def main():
    global default_bitrate
    from waitress import serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        default_bitrate = int(os.environ.get("VIDEO_BITRATE") or 8)
        if not 1 <= default_bitrate <= 50:
            raise ValueError
    except ValueError:
        sys.exit("VIDEO_BITRATE must be a whole number from 1 to 50.")
    names.create(NAMES_FILE)
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    os.makedirs(WORK_DIR, exist_ok=True)
    player.encoder = tv.find_encoder(os.environ.get("USE_GPU", "yes").lower() not in ("no", "false", "0"))
    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)
    threading.Thread(target=clean_up_forever, daemon=True).start()
    log.info("HDHomeRun: %s, web page on port %s", HOST or "not set", PORT)
    serve(app, host="0.0.0.0", port=PORT, threads=16)


if __name__ == "__main__":
    main()
