"""A stand-in for an HDHomeRun with two tuners. Run it by hand to try the page without a real one."""
import json
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHANNELS = [
    {"GuideNumber": "2.1", "GuideName": "Interlaced", "HD": 1, "SignalStrength": 100, "SignalQuality": 92,
     "VideoCodec": "MPEG2", "AudioCodec": "AC3"},
    {"GuideNumber": "4.1", "GuideName": "Progressive", "HD": 1, "SignalStrength": 81, "SignalQuality": 67,
     "VideoCodec": "MPEG2", "AudioCodec": "AC3"},
    {"GuideNumber": "5.1", "GuideName": "Another", "VideoCodec": "MPEG2", "AudioCodec": "AC3"},
    {"GuideNumber": "7.1", "GuideName": "Weak", "SignalStrength": 45, "SignalQuality": 31,
     "VideoCodec": "MPEG2", "AudioCodec": "AC3"},
    {"GuideNumber": "104.1", "GuideName": "Protected", "DRM": 1, "VideoCodec": "HEVC", "AudioCodec": "AC4"},
    {"GuideNumber": "105.1", "GuideName": "NextGen", "VideoCodec": "HEVC", "AudioCodec": "AC4"},
]
SOURCES = {
    "2.1": ["-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=60000/1001,interlace"],
    "4.1": ["-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=60000/1001"],
    "5.1": ["-f", "lavfi", "-i", "smptebars=size=704x480:rate=30000/1001"],
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == "/lineup.json":
            base = "http://%s:%d/auto/v" % self.server.server_address
            body = json.dumps([{**c, "URL": base + c["GuideNumber"]} for c in CHANNELS]).encode()
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/status.json":
            tuned = [{"Resource": f"tuner{i}", "VctNumber": n, "SignalStrengthPercent": 88,
                      "SignalQualityPercent": 76.4, "SymbolQualityPercent": 100} for i, n in enumerate(self.server.tuned)]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps([*tuned, {"Resource": "tuner9"}]).encode())
            return
        number = self.path.removeprefix("/auto/v")
        if number not in SOURCES:
            return self.fail("807 No Video Data")
        if not self.server.tuners.acquire(blocking=False):
            return self.fail("805 All Tuners In Use")
        self.server.tuned.append(number)
        flags = ["-flags", "+ildct+ilme"] if number == "2.1" else []
        with tempfile.TemporaryFile() as errors:
            source = subprocess.Popen(
                ["ffmpeg", "-loglevel", "error", "-re", *SOURCES[number], "-re", "-f", "lavfi", "-i", "sine=440",
                 "-c:v", "mpeg2video", "-b:v", "12M", "-g", "15", *flags,
                 "-c:a", "ac3", "-ac", "6", "-f", "mpegts", "-"], stdout=subprocess.PIPE, stderr=errors)
            try:
                self.send_response(200)
                self.end_headers()
                while data := source.stdout.read1(65536):
                    self.wfile.write(data)
            except OSError:
                pass  # the player hung up
            finally:
                source.kill()
                source.wait()
                self.server.tuned.remove(number)
                self.server.tuners.release()

    def fail(self, code):
        self.send_response(503)
        self.send_header("X-HDHomeRun-Error", code)
        self.end_headers()


def start(port=0):
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    server.tuners = threading.Semaphore(2)
    server.tuned = []  # channel numbers
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


if __name__ == "__main__":
    print("http://%s:%d" % start(int(sys.argv[1])).server_address)
    threading.Event().wait()
