"""Reads channels from an HDHomeRun and converts them to HLS with FFmpeg."""
import glob
import json
import logging
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import NamedTuple

log = logging.getLogger("hdhomerun-player")

SECONDS_KEPT = 30
VIEWER_TIMEOUT = 30  # seconds without a request before a viewer counts as gone
START_TIMEOUT = 40
KEEP_LAST = 30  # seconds that the previous channel keeps running, for viewers who want that
AHEAD_DELAY = 2  # seconds before neighboring channels are tuned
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


class Settings(NamedTuple):
    """How to convert a channel. People with the same settings share one conversion."""
    codec: str = "h264"
    bitrate: int = 8  # megabits per second
    check: float = 1  # most seconds of a channel to examine before converting it
    piece: float = 1  # seconds of video in each file that the browser loads
    height: int | str = "auto"
    fps: int = 60
    effort: str = "balanced"
    audio: int = 192  # kilobits per second


# What the page may choose, besides codec and bitrate. The page has the same lists in index.html.
CHOICES = {
    "check": (0.5, 1, 2),
    "piece": (0.5, 1, 2),
    "height": ("auto", "full", 720, 480),
    "fps": (60, 30),
    "effort": ("fast", "balanced", "best"),
    "audio": (128, 192, 320),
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
            {"number": c["GuideNumber"], "name": c.get("GuideName", ""), "hd": bool(c.get("HD")), "url": c["URL"],
             "signal": signal(c.get("SignalQuality"), c.get("SignalStrength"))}
            for c in lineup if playable(c)
        ]
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        log.warning("Reading the channels from %s failed: %r", host, err)
        raise TvError(f"No channel list from the HDHomeRun at {host}. Check its address and that it is on.")


def signal(quality, strength):
    """Percentages, or None without a quality: older firmware and cable scans do not save one."""
    try:
        return {"quality": round(float(quality)), "strength": None if strength is None else round(float(strength))}
    except (TypeError, ValueError, OverflowError):
        return None


def read_signal(host, number):
    """The signal of a channel right now, or None if no tuner reports it."""
    try:
        with urllib.request.urlopen(f"http://{host}/status.json", timeout=3) as reply:
            tuners = json.load(reply)
        # With several tuners on one channel any will do, because they share the antenna.
        found = [signal(t.get("SignalQualityPercent"), t.get("SignalStrengthPercent"))
                 for t in tuners if t.get("VctNumber") == number]
    except (OSError, ValueError, TypeError, AttributeError) as err:
        log.debug("Reading the signal from %s failed: %r", host, err)
        return None
    return next(filter(None, found), None)


def playable(channel):
    """Leave out copy protected channels and ATSC 3.0, whose AC-4 sound FFmpeg cannot decode."""
    protected = channel.get("DRM") or "drm" in str(channel.get("Tags", "")).lower()
    return not protected and channel.get("AudioCodec") != "AC4" and channel.get("VideoCodec") != "HEVC"


class Encoder:
    """The FFmpeg options for converting on the Intel graphics (device set) or on the CPU."""

    def __init__(self, device=None, codecs=("h264",)):
        self.device = device
        self.codecs = codecs  # H.265 only with graphics that can do it: most CPUs are too slow for it
        self.shrinks = True  # whether the picture can be made smaller

    @property
    def before_input(self):
        return ["-init_hw_device", f"vaapi=gpu:{self.device}", "-filter_hw_device", "gpu"] if self.device else []

    def video(self, settings):
        bitrate = settings.bitrate
        rate = ["-b:v", f"{bitrate}M", "-maxrate", f"{bitrate * 3 // 2}M", "-bufsize", f"{bitrate * 2}M"]
        height = largest_height(settings) if self.shrinks else None
        smooth = settings.fps == 60  # interlaced channels hold 60 half pictures a second
        fps = f"fps={settings.fps}000/1001"
        if self.device:
            scale = f",scale_vaapi=w=-2:h='min({height},ih)'" if height else ""
            quality = {"h264": ["-c:v", "h264_vaapi", "-profile:v", "high"],
                       "h265": ["-c:v", "hevc_vaapi", "-profile:v", "main"]}[settings.codec]
            effort = {"fast": ["-compression_level", "7"], "balanced": [], "best": ["-compression_level", "1"]}
            sei = {"h264": "identifier+timing+recovery_point", "h265": "0"}[settings.codec]  # leaves out captions
            return ["-vf", "format=nv12,hwupload=extra_hw_frames=16,"
                           f"deinterlace_vaapi=rate={'field' if smooth else 'frame'}:auto=1,{fps}{scale}",
                    *quality, *effort[settings.effort], "-rc_mode", "VBR", "-bf", "0", "-sei", sei, *rate]
        scale = f",scale=w=-2:h='min({height},ih)'" if height else ""
        preset = {"fast": "ultrafast", "balanced": "veryfast", "best": "faster"}[settings.effort]
        return ["-vf", f"bwdif=mode={'send_field' if smooth else 'send_frame'}:deint=interlaced,{fps}{scale},format=yuv420p",
                "-c:v", "libx264", "-preset", preset, "-profile:v", "high", "-sc_threshold", "0",
                "-a53cc", "0", *rate]


def largest_height(settings):
    if settings.height != "auto":
        return None if settings.height == "full" else settings.height
    # With little bandwidth, a smaller picture looks better than a full size one full of blocks.
    worth = settings.bitrate * 1.5 if settings.codec == "h265" else settings.bitrate
    return 480 if worth < 2 else 720 if worth < 5 else None


def container_options(codec, folder):
    """H.265 needs MP4 segments, because Safari does not play it from MPEG-TS."""
    if codec == "h265":
        return ["-tag:v", "hvc1", "-hls_segment_type", "fmp4", "-hls_fmp4_init_filename", "init.mp4",
                "-hls_segment_filename", os.path.join(folder, "%06d.m4s")]
    return ["-hls_segment_filename", os.path.join(folder, "%06d.ts")]


def works(encoder, codec, bitrate):
    settings = Settings(codec, bitrate)
    command = ["ffmpeg", "-hide_banner", "-loglevel", "error", *encoder.before_input,
               "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=30000/1001,setfield=tff",
               "-t", "0.5", *encoder.video(settings), "-f", "null", "-"]
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        log.warning("%s did not respond", encoder.device)
        return False
    if result.returncode:
        log.warning("%s cannot convert to %s at %s Mbps: %s", encoder.device, codec, bitrate, result.stderr.strip()[-600:])
    return result.returncode == 0


def find_encoder(use_gpu=True):
    """Try every graphics device with a short conversion. An Nvidia card can come before the Intel one."""
    for device in sorted(glob.glob("/dev/dri/renderD*")) if use_gpu else []:
        encoder = Encoder(device)
        if works(encoder, "h264", 8):
            encoder.shrinks = works(encoder, "h264", 2)
            if works(encoder, "h265", 2):
                encoder.codecs = ("h264", "h265")
            log.info("Converting video on the graphics device %s to %s", device, " or ".join(encoder.codecs))
            return encoder
    log.warning("Converting video on the CPU")
    return Encoder()


class Stream:
    """One channel being converted, shared by everyone who watches it with the same settings."""

    def __init__(self, channel, settings, encoder, work_dir, free_a_tuner):
        self.channel = channel
        self.settings = settings
        self.free_a_tuner = free_a_tuner
        self.error = None
        self.stopped = False
        self.process = None
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self.viewers = {}  # viewer id -> time of the last request
        self.spare_for = {}  # viewer id -> until when to keep this running in case they choose it
        self.folder = tempfile.mkdtemp(dir=work_dir)
        self.command = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostats", *encoder.before_input,
            "-fflags", "+genpts+discardcorrupt", "-probesize", "4M",
            "-analyzeduration", str(int(settings.check * 1_000_000)),
            "-f", "mpegts", "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0?", "-sn", "-dn",
            *encoder.video(settings), "-g", str(int(settings.fps * settings.piece)),
            "-c:a", "aac", "-b:a", f"{settings.audio}k", "-ac", "2", "-ar", "48000", "-af", "aresample=async=1000",
            "-f", "hls", "-hls_time", str(settings.piece),
            "-hls_list_size", str(int(SECONDS_KEPT / settings.piece)),
            "-hls_delete_threshold", "5", "-hls_flags", "delete_segments+independent_segments",
            *container_options(settings.codec, self.folder), os.path.join(self.folder, "index.m3u8"),
        ]

    def start(self):
        """Call this once the viewers are filled in, because they decide what happens if no tuner is free."""
        threading.Thread(target=self.run, daemon=True).start()

    @property
    def seconds(self):
        """How much video is there to play."""
        try:
            with open(os.path.join(self.folder, "index.m3u8")) as playlist:
                return playlist.read().count("#EXTINF") * self.settings.piece
        except OSError:
            return 0

    def state(self, start):
        """start: the seconds of video that this viewer wants before playing."""
        if self.error:
            return "error"
        return "ready" if self.seconds >= start else "starting"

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
        for attempt in range(10):
            try:
                return urllib.request.urlopen(self.channel["url"], timeout=DEVICE_TIMEOUT)
            except urllib.error.HTTPError as err:
                code = (err.headers.get("X-HDHomeRun-Error") or "").split(" ")[0]
                err.close()
                # A tuner takes a moment to become free after changing the channel.
                if code == "805" and self.viewers and attempt < 9 and not self.stopped:
                    if attempt in (0, 5):
                        self.free_a_tuner()
                    time.sleep(0.25)
                    continue
                log.warning("Channel %s: HTTP %s, HDHomeRun error %s", self.channel["number"], err.code, code or "none")
                raise TvError(DEVICE_ERRORS.get(code, "The HDHomeRun could not open this channel."))

    def convert(self, source):
        with self.lock:
            if self.stopped:
                return
            log.info("Channel %s started (%s)", self.channel["number"],
                     ", ".join(f"{k} {v}" for k, v in self.settings._asdict().items()))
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
    """Keeps track of who watches what, and stops channels that nobody needs."""

    def __init__(self, encoder, work_dir):
        self.encoder = encoder
        self.work_dir = work_dir
        self.streams = {}  # (channel number, settings) -> Stream
        self.lock = threading.Lock()

    def watch(self, viewer, channel, settings, keep_last=False, neighbors=()):
        """keep_last: leave the previous channel running for a while. neighbors: channels to tune ahead."""
        key = (channel["number"], settings)
        ahead = [(c["number"], settings) for c in neighbors]
        now = time.monotonic()
        with self.lock:
            for other, stream in self.streams.items():
                watched = stream.viewers.pop(viewer, None) is not None
                stream.spare_for.pop(viewer, None)
                if other in ahead:
                    stream.spare_for[viewer] = math.inf
                elif watched and keep_last and other[0] != channel["number"]:
                    stream.spare_for[viewer] = now + KEEP_LAST
            stream = self.streams.get(key)
            new = not stream or stream.error or stream.stopped
            if new:
                stream = self._add(channel, settings)
            stream.viewers[viewer] = now
            stream.spare_for.pop(viewer, None)
            if new:
                stream.start()
            self._stop_unneeded()
        if neighbors:
            # Later, so that the chosen channel comes first and quick changes do not tune everything.
            timer = threading.Timer(AHEAD_DELAY, self._tune_ahead, (viewer, key, neighbors))
            timer.daemon = True
            timer.start()

    def _add(self, channel, settings):
        stream = Stream(channel, settings, self.encoder, self.work_dir, self.free_a_tuner)
        self.streams[channel["number"], settings] = stream
        return stream

    def _tune_ahead(self, viewer, key, neighbors):
        with self.lock:
            if key not in self.streams or viewer not in self.streams[key].viewers:
                return
            for channel in neighbors:
                stream = self.streams.get((channel["number"], key[1]))
                if stream:
                    stream.spare_for[viewer] = math.inf
                else:
                    stream = self._add(channel, key[1])
                    stream.spare_for[viewer] = math.inf
                    stream.start()

    def free_a_tuner(self):
        """Give up a channel that nobody watches, for one that somebody chose."""
        with self.lock:
            spare = [key for key, stream in self.streams.items() if not stream.viewers]
            if spare:
                self.streams.pop(spare[0]).stop()

    def leave(self, viewer):
        with self.lock:
            self._forget(viewer)
            self._stop_unneeded()

    def _forget(self, viewer):
        for stream in self.streams.values():
            stream.viewers.pop(viewer, None)
            stream.spare_for.pop(viewer, None)

    def _stop_unneeded(self):
        for key, stream in list(self.streams.items()):
            if not stream.viewers and (stream.error or not stream.spare_for):
                del self.streams[key]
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
                self._forget(viewer)
            for stream in self.streams.values():
                stream.spare_for = {v: until for v, until in stream.spare_for.items() if until > now}
                if not stream.error and now - stream.started > START_TIMEOUT and not stream.seconds:
                    stream.error = "No picture from this channel. The signal may be too weak."
                    stream.stop()
            self._stop_unneeded()

    def stop_all(self):
        with self.lock:
            for stream in self.streams.values():
                stream.stop()
            self.streams.clear()
