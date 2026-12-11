"""Video on the Wignet TV, with GStreamer (video1).

/pic answers a still page with `X-Wignet-Video-Url` and `-Format` headers
while a video should play (DEVICE_API.md).  The client draws the page as
usual, and a `gst-launch-1.0` process plays the stream over it: the Pi's
hardware H.264 decoder straight to the HDMI plane (kmssink), sound to ALSA.
When the headers go, the process is stopped and the page shows again.

A stream that ends starts again (a file loops); one that fails is retried,
less and less often.  Playback steps aside while a sound rings, and does not
run on battery with the TV off.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlsplit

LOG = logging.getLogger("wignet_tv.video")

FORMATS = ("mp4", "hls", "rtsp")
URL_MAX = 2000
# The address becomes a gst-launch argument, where these separate or quote
# elements.  The server refuses them too; a screen does not rely on that.
FORBIDDEN = set(" \"'\\!<>`{}|^")
TICK = 1            # seconds between two looks at the player
HEALTHY = 20        # a run this long was no failure: restart at once
RETRY_MAX = 60      # seconds between two tries of a stream that fails

QUEUE = "queue max-size-time=5000000000 max-size-buffers=0 max-size-bytes=0".split()
# Zero copy from the decoder to the HDMI plane (dmabuf) halves the CPU load;
# skip-vsync drops far fewer frames.  Both measured on a Pi Zero W.
VIDEO = ["h264parse", "!", "v4l2h264dec", "capture-io-mode=dmabuf", "!",
         "kmssink", "driver-name=vc4", "skip-vsync=true"]
# async=false: a stream without sound must not wait for this branch.
SPEAKER = ["audioconvert", "!", "audioresample", "!", "alsasink", "async=false"]


def parse(url, fmt):
    """(url, format) from the headers, or None when absent or not to be played."""
    if not url or fmt not in FORMATS or len(url) > URL_MAX:
        return None
    if any(c in FORBIDDEN or not 32 < ord(c) < 127 for c in url):
        return None
    try:
        scheme = urlsplit(url).scheme.lower()
    except ValueError:
        return None
    if scheme not in (("rtsp",) if fmt == "rtsp" else ("http", "https")):
        return None
    return url, fmt


def pipeline(url, fmt, device="default"):
    """The gst-launch-1.0 arguments that play `url`."""
    q = [*QUEUE, "!"]
    speaker = [*SPEAKER, f"device={device}"]
    audio = ["aacparse", "!", "avdec_aac", "!", *speaker]
    if fmt == "rtsp":
        return ["rtspsrc", f"location={url}", "latency=500", "name=d",
                "d.", "!", "application/x-rtp,media=video", "!", "rtph264depay", "!", *q, *VIDEO,
                "d.", "!", "application/x-rtp,media=audio", "!", "decodebin", "!", *q, *speaker]
    source = ["souphttpsrc", f"location={url}", "!"]
    if fmt == "hls":
        # connection-speed (kbit/s) picks a variant the Pi and its Wi-Fi keep up with.
        return [*source, "hlsdemux", "connection-speed=2500", "!", "tsdemux", "name=d",
                "d.", "!", *q, *VIDEO, "d.", "!", *q, *audio]
    return [*source, "queue2", "use-buffering=true", "max-size-bytes=8000000",
            "max-size-time=0", "max-size-buffers=0", "!", "qtdemux", "name=d",
            "d.video_0", "!", *q, *VIDEO, "d.audio_0", "!", *q, *audio]


def environment():
    env = dict(os.environ)
    # GLib's TLS must be told where the certificates are, or every https
    # address is refused as "Unacceptable TLS certificate".
    env.setdefault("GIO_USE_TLS", "openssl")
    env.setdefault("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")
    env.setdefault("GST_REGISTRY", "/tmp/gst-registry.bin")
    return env


def available(runner=subprocess.run, which=shutil.which):
    """True when this system can play: GStreamer with the two hardware parts."""
    if os.environ.get("WIGNET_VIDEO", "on").strip().lower() in ("0", "off", "false", "no"):
        return False
    if not which("gst-launch-1.0") or not which("gst-inspect-1.0"):
        return False
    try:
        # The decoder's driver is a module nothing else loads.
        runner(["modprobe", "bcm2835-codec"], check=False, capture_output=True, timeout=30)
        return all(runner(["gst-inspect-1.0", "--exists", element], check=False,
                          env=environment(), capture_output=True, timeout=120).returncode == 0
                   for element in ("v4l2h264dec", "kmssink"))
    except (OSError, subprocess.TimeoutExpired) as exc:
        LOG.warning("video disabled (%s)", exc)
        return False


class VideoPlayer:
    """Keeps one gst-launch process in step with what /pic last asked for."""

    def __init__(self, device="default", popen=subprocess.Popen, clock=time.monotonic,
                 allowed=lambda: True):
        self.device = device
        self.popen = popen
        self.clock = clock
        self.allowed = allowed      # False: on battery with the TV off
        self.lock = threading.RLock()
        self.wanted = None          # (url, format)
        self.playing = None         # what the running process plays
        self.process = None
        self.output = None
        self.started = 0.0
        self.retry_at = 0.0
        self.failures = 0
        self.held = 0
        self.stop_event = threading.Event()

    def update(self, wanted):
        """What this poll asked for: (url, format), or None for no video."""
        with self.lock:
            if wanted != self.wanted:
                self.wanted, self.failures, self.retry_at = wanted, 0, 0.0
                LOG.info("video: %s", f"play ({wanted[1]})" if wanted else "stop")
            self.tick()

    @contextmanager
    def hold(self):
        """Silence and free the sound output while something else rings."""
        with self.lock:
            self.held += 1
            self._stop()
        try:
            yield
        finally:
            with self.lock:
                self.held -= 1
                self.retry_at = 0.0

    def tick(self):
        with self.lock:
            should = self.wanted is not None and not self.held and self.allowed()
            if self.process is not None and (not should or self.playing != self.wanted):
                self._stop()
            if self.process is not None and self.process.poll() is not None:
                self._ended()
            if should and self.process is None and self.clock() >= self.retry_at:
                self._start()

    def _start(self):
        url, fmt = self.wanted
        self.output = tempfile.TemporaryFile()
        try:
            self.process = self.popen(["gst-launch-1.0", "-q", *pipeline(url, fmt, self.device)],
                                      env=environment(), stdin=subprocess.DEVNULL,
                                      stdout=self.output, stderr=subprocess.STDOUT)
        except OSError as exc:
            LOG.warning("video: cannot start the player (%s)", exc)
            self._failed()
            return
        self.playing, self.started = self.wanted, self.clock()

    def _ended(self):
        code, ran = self.process.returncode, self.clock() - self.started
        url = self.playing[0]
        self.output.seek(0)
        lines = self.output.read(8192).decode("utf-8", "replace").splitlines()
        # The address may carry a password or a token: never log it.
        reason = next((line for line in lines if line.startswith("ERROR")), "").replace(url, "<url>")
        self._forget()
        if code == 0:
            self.retry_at, self.failures = self.clock() + 1, 0      # a file's end: again
        elif ran >= HEALTHY:
            LOG.warning("video: stopped after %d s (%s); again", ran, reason[:200] or code)
            self.retry_at, self.failures = self.clock() + 1, 0
        else:
            LOG.warning("video: cannot play (%s)", reason[:200] or f"status {code}")
            self._failed()

    def _failed(self):
        self.failures += 1
        self.retry_at = self.clock() + min(RETRY_MAX, 2 ** self.failures)

    def _forget(self):
        self.process = self.playing = None
        if self.output is not None:
            self.output.close()
            self.output = None

    def _stop(self):
        if self.process is None:
            return
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self._forget()

    def close(self):
        self.stop_event.set()
        with self.lock:
            self.wanted = None
            self._stop()

    def run(self):
        while not self.stop_event.wait(TICK):
            try:
                self.tick()
            except Exception:       # never let a video stop the display
                LOG.exception("video tick failed")

    def start(self):
        threading.Thread(target=self.run, name="wignet-video", daemon=True).start()
        return self


def open_player(device="default", allowed=lambda: True, runner=subprocess.run):
    """The started player, or None on a system that cannot play video."""
    if not available(runner):
        return None
    # A player left behind by a client that was killed would hold the screen.
    try:
        runner(["killall", "gst-launch-1.0"], check=False, capture_output=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return VideoPlayer(device, allowed=allowed).start()
