import asyncio
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

from wyoming_vban import vision_crop
from wyoming_vban.ha_ws import HaUnavailable
from wyoming_vban.vision_crop import (
    VisionCropper, crop_region, ffmpeg_crop_args, person_box,
)

NOW = 1_796_922_585.0
# Frigate event of 10/12 18:09, Bureau (in progress)
EVENT = {
    "id": "1796921677.080903-qf1kxt", "camera": "bureau", "label": "person",
    "start_time": 1796921677.08, "end_time": None, "false_positive": None,
    "data": {"box": [0.61015625, 0.25277, 0.18046875, 0.43333]},
}


class FakeWatcher:
    def __init__(self, result=None, error=None):
        self.result = [EVENT] if result is None else result
        self.error = error
        self.calls = []
        self.fired = []

    async def call(self, command, timeout=10.0):
        self.calls.append(command)
        if self.error:
            raise self.error
        return self.result

    async def fire_event(self, event_type, data):
        self.fired.append((event_type, data))
        return True


class PersonBoxTest(unittest.TestCase):
    def test_in_progress(self):
        self.assertEqual(person_box([EVENT], NOW)[0], 0.61015625)

    def test_old_event_ignored(self):
        old = {**EVENT, "end_time": NOW - 60}
        self.assertIsNone(person_box([old], NOW))

    def test_just_ended_kept(self):
        recent = {**EVENT, "end_time": NOW - 3}
        self.assertIsNotNone(person_box([recent], NOW))

    def test_largest_person(self):
        small = {**EVENT, "data": {"box": [0.1, 0.1, 0.05, 0.1]}}
        self.assertEqual(person_box([small, EVENT], NOW)[2], 0.18046875)

    def test_moved_since_the_snapshot(self):
        # 10/12 18:24, Salon: snapshot when Pierre came in on the right,
        # path_data shows him further left
        event = {**EVENT, "data": {
            "box": [0.703125, 0.3389, 0.1828125, 0.6583], "snapshot_frame_time": 464.48,
            "path_data": [[[0.7945, 0.9972], 464.48], [[0.3375, 0.8542], 467.95]],
        }}
        x, y, w, h = person_box([event], NOW)
        self.assertAlmostEqual(x + w / 2, 0.3375)
        self.assertAlmostEqual(y + h, 0.8542)
        self.assertAlmostEqual(w, 0.1828125)

    def test_path_before_the_snapshot_ignored(self):
        event = {**EVENT, "data": {**EVENT["data"], "snapshot_frame_time": 500.0,
                                   "path_data": [[[0.1, 0.9], 400.0]]}}
        self.assertEqual(person_box([event], NOW)[0], 0.61015625)

    def test_bad_boxes(self):
        events = [{**EVENT, "data": {}}, {**EVENT, "data": {"box": [1, 2]}},
                  {**EVENT, "data": {"box": ["a", 0, 0, 0]}},
                  {**EVENT, "false_positive": True}, {**EVENT, "label": "dog"}]
        self.assertIsNone(person_box(events, NOW))


class CropRegionTest(unittest.TestCase):
    def test_margins(self):
        x, y, w, h = crop_region((0.4, 0.3, 0.2, 0.4))
        self.assertAlmostEqual(x, 0.4 - 0.09)
        self.assertAlmostEqual(y, 0.3 - 0.14)
        self.assertAlmostEqual(w, 0.2 * 1.9)
        self.assertAlmostEqual(h, 0.4 * 1.5)

    def test_inside_the_frame(self):
        for box in [(0.0, 0.0, 0.3, 0.9), (0.8, 0.1, 0.2, 0.9), (0.5, 0.5, 0.01, 0.01)]:
            x, y, w, h = crop_region(box)
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)
            self.assertLessEqual(x + w, 1 + 1e-9)
            self.assertLessEqual(y + h, 1 + 1e-9)
            self.assertGreaterEqual(w, vision_crop.MIN_SIZE - 1e-9)
            self.assertGreaterEqual(h, vision_crop.MIN_SIZE - 1e-9)


def run(coro):
    return asyncio.run(coro)


class CropperTest(unittest.TestCase):
    DATA = {"source": "/media/alarme/a.jpg", "destination": "/media/alarme/b.jpg",
            "camera": "bureau", "jeton": "42"}

    def cropper(self, watcher, ok=True):
        self.args = []

        async def runner(args):
            self.args.append(args)
            return ok
        return VisionCropper(lambda: watcher, runner, lambda: NOW)

    def test_crop_and_answer(self):
        watcher = FakeWatcher(result=json.dumps([EVENT]))  # the integration's JSON text
        cropper = self.cropper(watcher)
        with mock.patch.object(vision_crop.os, "replace") as replace:
            run(cropper.handle(self.DATA))
        replace.assert_called_once_with("/media/alarme/b.jpg.tmp.jpg", "/media/alarme/b.jpg")
        self.assertEqual(watcher.calls[0]["type"], "frigate/events/get")
        self.assertEqual(watcher.calls[0]["cameras"], ["bureau"])
        self.assertEqual(self.args[0][self.args[0].index("-i") + 1], "/media/alarme/a.jpg")
        event, data = watcher.fired[0]
        self.assertEqual(event, "jarvis_vision_recadree")
        self.assertEqual(data["jeton"], "42")
        self.assertTrue(data["ok"])

    def test_nobody(self):
        watcher = FakeWatcher(result=[])
        run(self.cropper(watcher).handle(self.DATA))
        self.assertEqual(self.args, [])
        self.assertEqual(watcher.fired, [("jarvis_vision_recadree", {"jeton": "42", "ok": False})])

    def test_frigate_unavailable(self):
        watcher = FakeWatcher(error=HaUnavailable("no answer"))
        run(self.cropper(watcher).handle(self.DATA))
        self.assertFalse(watcher.fired[0][1]["ok"])

    def test_ffmpeg_failure(self):
        watcher = FakeWatcher()
        run(self.cropper(watcher, ok=False).handle(self.DATA))
        self.assertFalse(watcher.fired[0][1]["ok"])

    def test_paths_outside_media_refused(self):
        for source, destination in [("/config/secrets.jpg", "/media/b.jpg"),
                                    ("/media/a.jpg", "/media/../config/b.jpg"),
                                    ("/media/a.txt", "/media/b.jpg"),
                                    ("/media/a.jpg", "/media/a.jpg")]:
            watcher = FakeWatcher()
            data = {**self.DATA, "source": source, "destination": destination}
            run(self.cropper(watcher).handle(data))
            self.assertEqual(watcher.calls, [])
            self.assertFalse(watcher.fired[0][1]["ok"])


@unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg not installed")
class FfmpegTest(unittest.TestCase):
    def test_real_crop(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = os.path.join(tmp, "a.jpg")
            subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                            "testsrc=size=2304x1296", "-frames:v", "1", source], check=True)
            destination = os.path.join(tmp, "b.jpg")
            region = crop_region(tuple(EVENT["data"]["box"]))
            self.assertTrue(asyncio.run(vision_crop.run_ffmpeg(
                ffmpeg_crop_args(source, destination, region))))
            probe = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "stream=width,height",
                 "-of", "csv=p=0", destination], capture_output=True, text=True, check=True)
            width, height = (int(v) for v in probe.stdout.strip().split(","))
            self.assertAlmostEqual(width, 2304 * region[2], delta=3)
            self.assertAlmostEqual(height, 1296 * region[3], delta=3)


if __name__ == "__main__":
    unittest.main()
