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

import tv

HOST = re.sub(r"^https?://|/+$", "", os.environ.get("HDHOMERUN_HOST", "").strip())
PORT = int(os.environ.get("PORT", "8080"))
WORK_DIR = os.environ.get("WORK_DIR", "/dev/shm/streams")
VIEWER = re.compile(r"[0-9a-f]{32}")

log = logging.getLogger("hdhomerun-player")
app = Flask(__name__, static_folder="static", static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 10_000
player = tv.Tv(tv.Encoder(), WORK_DIR)


@app.errorhandler(tv.TvError)
def on_tv_error(err):
    return jsonify(error=str(err)), 502


@app.after_request
def no_cache(response):
    if not request.path.endswith(".ts"):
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
    listed = [{k: c[k] for k in ("number", "name", "hd")} for c in tv.read_lineup(HOST)]
    return jsonify(channels=listed, gpu=bool(player.encoder.device))


@app.post("/api/watch")
def watch():
    body = request.get_json()
    viewer, number = str(body.get("viewer")), body.get("channel")
    if not VIEWER.fullmatch(viewer):
        abort(400)
    channel = next((c for c in tv.read_lineup(HOST) if c["number"] == number), None)
    if not channel:
        raise tv.TvError(f"Channel {number} is not in the channel list.")
    player.watch(viewer, channel)
    return jsonify(state="starting")


@app.get("/api/state/<viewer>")
def state(viewer):
    stream = player.find(viewer)
    if not stream:
        return jsonify(state="gone")
    return jsonify(state=stream.state, error=stream.error)


@app.post("/api/leave/<viewer>")
def leave(viewer):
    player.leave(viewer)
    return "", 204


@app.get("/stream/<viewer>/<name>")
def stream_file(viewer, name):
    stream = player.find(viewer)
    if not stream or stream.error:
        abort(404)
    kind = "application/vnd.apple.mpegurl" if name.endswith(".m3u8") else "video/mp2t"
    return send_from_directory(stream.folder, name, mimetype=kind)


def clean_up_forever():
    while True:
        time.sleep(5)
        player.clean_up()


def shut_down(*_):
    # From a thread, because the signal can arrive while the main thread holds the lock.
    threading.Thread(target=lambda: (player.stop_all(), os._exit(0))).start()


def main():
    from waitress import serve

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        bitrate = int(os.environ.get("VIDEO_BITRATE") or 8)
        if not 1 <= bitrate <= 50:
            raise ValueError
    except ValueError:
        sys.exit("VIDEO_BITRATE must be a whole number from 1 to 50.")
    shutil.rmtree(WORK_DIR, ignore_errors=True)
    os.makedirs(WORK_DIR, exist_ok=True)
    player.encoder = tv.find_encoder(bitrate, os.environ.get("USE_GPU", "yes").lower() not in ("no", "false", "0"))
    signal.signal(signal.SIGTERM, shut_down)
    signal.signal(signal.SIGINT, shut_down)
    threading.Thread(target=clean_up_forever, daemon=True).start()
    log.info("HDHomeRun: %s, web page on port %s", HOST or "not set", PORT)
    serve(app, host="0.0.0.0", port=PORT, threads=16)


if __name__ == "__main__":
    main()
