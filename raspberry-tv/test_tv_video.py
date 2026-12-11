import io
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import tv_video

URL = "https://example.org/a.mp4?token=secret"


class FakeProcess:
    def __init__(self, command, **kwargs):
        self.command, self.output = command, kwargs["stdout"]
        self.returncode, self.terminated = None, False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated, self.returncode = True, -15

    def wait(self, timeout=None):
        return self.returncode


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


class ParseTest(unittest.TestCase):
    def test_takes_a_plain_address_of_a_known_format(self):
        self.assertEqual(tv_video.parse(URL, "mp4"), (URL, "mp4"))
        self.assertEqual(tv_video.parse("rtsp://cam/1", "rtsp"), ("rtsp://cam/1", "rtsp"))

    def test_refuses_anything_else(self):
        for url, fmt in ((None, None), ("", "mp4"), (URL, "avi"), (URL, "rtsp"),
                         ("file:///etc/passwd", "mp4"), ("rtsp://cam/1", "hls"),
                         ("https://x/a ! filesink location=/data/x", "mp4"),
                         ('https://x/a"', "mp4"), ("https://x/" + "a" * 2000, "mp4")):
            self.assertIsNone(tv_video.parse(url, fmt), (url, fmt))


class PipelineTest(unittest.TestCase):
    def test_each_format_decodes_in_hardware_to_the_hdmi_plane(self):
        for fmt, source in (("mp4", "qtdemux"), ("hls", "hlsdemux"), ("rtsp", "rtspsrc")):
            args = tv_video.pipeline("x://y", fmt, "hw:0")
            self.assertIn(source, args)
            self.assertIn("v4l2h264dec", args)
            self.assertIn("kmssink", args)
            self.assertIn("device=hw:0", args)
            self.assertIn("location=x://y", args)


class PlayerTest(unittest.TestCase):
    def make(self, allowed=lambda: True):
        self.clock, self.started = Clock(), []

        def popen(command, **kwargs):
            self.started.append(FakeProcess(command, **kwargs))
            return self.started[-1]
        return tv_video.VideoPlayer(popen=popen, clock=self.clock, allowed=allowed)

    def test_plays_once_while_asked_and_stops_when_no_longer(self):
        player = self.make()
        with self.assertLogs("wignet_tv.video", "INFO"):
            player.update((URL, "mp4"))
            player.update((URL, "mp4"))             # the next poll
            self.assertEqual(len(self.started), 1)
            player.update(None)
        self.assertTrue(self.started[0].terminated)
        self.assertEqual(len(self.started), 1)

    def test_another_video_replaces_the_one_playing(self):
        player = self.make()
        with self.assertLogs("wignet_tv.video", "INFO"):
            player.update((URL, "mp4"))
            player.update(("https://example.org/b.m3u8", "hls"))
        self.assertTrue(self.started[0].terminated)
        self.assertIn("hlsdemux", self.started[1].command)

    def test_a_file_that_ends_plays_again(self):
        player = self.make()
        with self.assertLogs("wignet_tv.video", "INFO"):
            player.update((URL, "mp4"))
        self.started[0].returncode = 0
        player.tick()
        self.assertEqual(len(self.started), 1)
        self.clock.now += 1
        player.tick()
        self.assertEqual(len(self.started), 2)

    def test_a_stream_that_fails_is_retried_less_often_and_its_address_not_logged(self):
        player = self.make()
        with self.assertLogs("wignet_tv.video", "INFO"):
            player.update((URL, "mp4"))
        for wait in (2, 4, 8):
            process = self.started[-1]
            process.output.write(f"ERROR: cannot open {URL}\n".encode())
            process.returncode = 1
            with self.assertLogs("wignet_tv.video", "WARNING") as logs:
                player.tick()
            self.assertNotIn("secret", logs.output[0])
            count = len(self.started)
            self.clock.now += wait - 1
            player.tick()
            self.assertEqual(len(self.started), count)
            self.clock.now += 1
            player.tick()
            self.assertEqual(len(self.started), count + 1)

    def test_steps_aside_for_a_sound_and_comes_back(self):
        player = self.make()
        with self.assertLogs("wignet_tv.video", "INFO"):
            player.update((URL, "mp4"))
        with player.hold():
            self.assertTrue(self.started[0].terminated)
            player.tick()
            self.assertEqual(len(self.started), 1)
        player.tick()
        self.assertEqual(len(self.started), 2)

    def test_nothing_plays_on_battery_with_the_tv_off(self):
        awake = [True]
        player = self.make(allowed=lambda: awake[0])
        with self.assertLogs("wignet_tv.video", "INFO"):
            player.update((URL, "mp4"))
        awake[0] = False
        player.tick()
        self.assertTrue(self.started[0].terminated)
        awake[0] = True
        player.tick()
        self.assertEqual(len(self.started), 2)


class AvailableTest(unittest.TestCase):
    def runner(self, code):
        return lambda command, **kwargs: SimpleNamespace(returncode=code)

    def test_needs_gstreamer_and_its_hardware_parts(self):
        found = lambda name: "/usr/bin/" + name
        self.assertTrue(tv_video.available(self.runner(0), found))
        self.assertFalse(tv_video.available(self.runner(1), found))
        self.assertFalse(tv_video.available(self.runner(0), lambda name: None))
        with patch.dict(tv_video.os.environ, {"WIGNET_VIDEO": "off"}):
            self.assertFalse(tv_video.available(self.runner(0), found))


if __name__ == "__main__":
    unittest.main()
