"""Reads channels from an HDHomeRun and converts them to HLS with FFmpeg."""
import glob
import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request

log = logging.getLogger("hdhomerun-player")

SEGMENT_SECONDS = 1
SEGMENTS_KEPT = 40
SEGMENTS_TO_START = 3
VIEWER_TIMEOUT = 30  # seconds without a request before a viewer counts as gone
START_TIMEOUT = 40
DEVICE_TIMEOUT = 15

# https://info.hdhomerun.com/info/http_api
DEVICE_ERRORS = {
    "801": "The HDHomeRun does not know this channel. Scan for channels again on the HDHomeRun.",
    "803": "The HDHomeRun is busy, probably with a channel scan. Try again later.",
    "804": "This tuner is in use.",
    "805": "All tuners are in use. Stop watching or recording another channel first.",
    "806": "The HDHomeRun could not tune to this channel.",
    "807": "The HDHomeRun gets no video for this channel. The signal may be too weak.",
    "811": "This channel is copy protected, so it cannot be played in a browser.",
}


class TvError(Exception):
    """A problem with a message for the person watching."""


def read_lineup(host):
    """The channels that can be played, in the order the HDHomeRun gives them."""
    if not host:
        raise TvError("Set the address of your HDHomeRun in the container settings.")
    try:
        with urllib.request.urlopen(f"http://{host}/lineup.json", timeout=5) as reply:
            lineup = json.load(reply)
        return [
            {"number": c["GuideNumber"], "name": c.get("GuideName", ""), "hd": bool(c.get("HD")), "url": c["URL"]}
            for c in lineup if playable(c)
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        log.warning("Reading the channels from %s failed: %r", host, err)
        raise TvError(f"No channel list from the HDHomeRun at {host}. Check its address and that it is on.")


def playable(channel):
    """Leave out copy protected channels and ATSC 3.0, whose AC-4 sound FFmpeg cannot decode."""
    protected = channel.get("DRM") or "drm" in str(channel.get("Tags", "")).lower()
    return not protected and channel.get("AudioCodec") != "AC4" and channel.get("VideoCodec") != "HEVC"


class Encoder:
    """The FFmpeg options for converting on the Intel graphics (device set) or on the CPU."""

    def __init__(self, device=None, bitrate=8):
        self.device = device
        self.rate = ["-b:v", f"{bitrate}M", "-maxrate", f"{bitrate * 3 // 2}M", "-bufsize", f"{bitrate * 2}M"]

    @property
    def before_input(self):
        return ["-init_hw_device", f"vaapi=gpu:{self.device}", "-filter_hw_device", "gpu"] if self.device else []

    @property
    def video(self):
        # Interlaced channels become 60 frames a second, so that motion stays smooth.
        if self.device:
            return ["-vf", "format=nv12,hwupload=extra_hw_frames=16,deinterlace_vaapi=rate=field:auto=1,fps=60000/1001",
                    "-c:v", "h264_vaapi", "-rc_mode", "VBR", "-profile:v", "high", "-bf", "0",
                    "-sei", "identifier+timing+recovery_point", *self.rate]
        return ["-vf", "bwdif=mode=send_field:deint=interlaced,fps=60000/1001,format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high", "-sc_threshold", "0",
                "-a53cc", "0", *self.rate]


def find_encoder(bitrate, use_gpu=True):
    """Try every graphics device with a short conversion. An Nvidia card can come before the Intel one."""
    for device in sorted(glob.glob("/dev/dri/renderD*")) if use_gpu else []:
        encoder = Encoder(device, bitrate)
        command = ["ffmpeg", "-hide_banner", "-loglevel", "error", *encoder.before_input,
                   "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30000/1001,setfield=tff",
                   "-t", "0.5", *encoder.video, "-f", "null", "-"]
        try:
            result = subprocess.run(command, capture_output=True, text=True, timeout=20)
        except subprocess.TimeoutExpired:
            log.warning("%s did not respond", device)
            continue
        if result.returncode == 0:
            log.info("Converting video on the graphics device %s", device)
            return encoder
        log.warning("%s cannot convert video: %s", device, result.stderr.strip()[-600:])
    log.warning("Converting video on the CPU")
    return Encoder(None, bitrate)


class Stream:
    """One channel being converted, shared by everyone who watches it."""

    def __init__(self, channel, encoder, work_dir):
        self.channel = channel
        self.error = None
        self.stopped = False
        self.process = None
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.viewers = {}  # viewer id -> time of the last request
        self.folder = tempfile.mkdtemp(dir=work_dir)
        self.command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", *encoder.before_input,
            "-fflags", "+genpts+discardcorrupt", "-probesize", "4M", "-analyzeduration", "2M",
            "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            *encoder.video, "-g", str(60 * SEGMENT_SECONDS),
            "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-ar", "48000", "-af", "aresample=async=1000",
            "-f", "hls", "-hls_time", str(SEGMENT_SECONDS), "-hls_list_size", str(SEGMENTS_KEPT),
            "-hls_delete_threshold", "5", "-hls_flags", "delete_segments+independent_segments",
            "-hls_segment_filename", os.path.join(self.folder, "%06d.ts"), os.path.join(self.folder, "index.m3u8"),
        ]
        threading.Thread(target=self.run, daemon=True).start()

    @property
    def ready(self):
        try:
            with open(os.path.join(self.folder, "index.m3u8")) as playlist:
                return playlist.read().count("#EXTINF") >= SEGMENTS_TO_START
        except OSError:
            return False

    @property
    def state(self):
        if self.error:
            return "error"
        return "ready" if self.ready else "starting"

    def run(self):
        try:
            with self.open_channel() as source:
                self.convert(source)
        except TvError as err:
            self.error = str(err)
        except OSError as err:
            log.warning("Channel %s: %r", self.channel["number"], err)
            self.error = "The connection to the HDHomeRun was lost."
        except Exception:
            log.exception("Channel %s failed", self.channel["number"])
            self.error = "Unexpected error. See the container log."
        finally:
            self.stop()
            if self.process:
                self.process.wait()
            shutil.rmtree(self.folder, ignore_errors=True)
            log.info("Channel %s stopped", self.channel["number"])

    def open_channel(self):
        for attempt in range(3):
            try:
                return urllib.request.urlopen(self.channel["url"], timeout=DEVICE_TIMEOUT)
            except urllib.error.HTTPError as err:
                code = (err.headers.get("X-HDHomeRun-Error") or "").split(" ")[0]
                err.close()
                # A tuner takes a moment to become free after changing the channel.
                if code == "805" and attempt < 2 and not self.stopped:
                    time.sleep(1)
                    continue
                log.warning("Channel %s: HTTP %s, HDHomeRun error %s", self.channel["number"], err.code, code or "none")
                raise TvError(DEVICE_ERRORS.get(code, "The HDHomeRun could not open this channel."))

    def convert(self, source):
        with self.lock:
            if self.stopped:
                return
            log.info("Channel %s started", self.channel["number"])
            self.process = subprocess.Popen(self.command, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self.log_errors, daemon=True).start()
        try:
            while not self.stopped:
                data = source.read1(256 * 1024)
                if not data:
                    raise TvError("The HDHomeRun stopped sending this channel.")
                self.process.stdin.write(data)
        except BrokenPipeError:
            if not self.stopped:
                raise TvError("Converting this channel failed. See the container log.")
        finally:
            try:
                self.process.stdin.close()
            except BrokenPipeError:
                pass

    def log_errors(self):
        # Reception errors can produce many lines a second, so only log some of them.
        next_log = 0
        for line in self.process.stderr:
            if time.monotonic() >= next_log:
                log.warning("Channel %s: %s", self.channel["number"], line.decode(errors="replace").strip())
                next_log = time.monotonic() + 1

    def stop(self):
        with self.lock:
            self.stopped = True
            if self.process and self.process.poll() is None:
                self.process.kill()


class Tv:
    """Keeps track of who watches what, and stops channels that nobody watches."""

    def __init__(self, encoder, work_dir):
        self.encoder = encoder
        self.work_dir = work_dir
        self.streams = {}  # channel number -> Stream
        self.lock = threading.Lock()

    def watch(self, viewer, channel):
        with self.lock:
            number = channel["number"]
            self._remove(viewer, keep=number)
            stream = self.streams.get(number)
            if not stream or stream.error or stream.stopped:
                stream = self.streams[number] = Stream(channel, self.encoder, self.work_dir)
            stream.viewers[viewer] = time.monotonic()

    def leave(self, viewer):
        with self.lock:
            self._remove(viewer)

    def _remove(self, viewer, keep=None):
        for number, stream in list(self.streams.items()):
            if number != keep and stream.viewers.pop(viewer, None) is not None and not stream.viewers:
                del self.streams[number]
                stream.stop()

    def find(self, viewer):
        """The stream of this viewer, noting that they are still there."""
        with self.lock:
            for stream in self.streams.values():
                if viewer in stream.viewers:
                    stream.viewers[viewer] = time.monotonic()
                    return stream
        return None

    def clean_up(self):
        now = time.monotonic()
        with self.lock:
            gone = [v for s in self.streams.values() for v, seen in s.viewers.items() if now - seen > VIEWER_TIMEOUT]
            for viewer in gone:
                self._remove(viewer)
            for stream in self.streams.values():
                if not stream.error and now - stream.started > START_TIMEOUT and not stream.ready:
                    stream.error = "No picture from this channel. The signal may be too weak."
                    stream.stop()

    def stop_all(self):
        with self.lock:
            for stream in self.streams.values():
                stream.stop()
            self.streams.clear()
