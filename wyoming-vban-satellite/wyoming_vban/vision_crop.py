"""Cropping the camera photo around the person before the vision analysis.

A 2K photo of a whole room leaves a hand a few dozen pixels wide: the vision
model then guesses (five fingers for four). The regarder_la_camera script
fires the HA event jarvis_vision_recadrer (data: source, destination, both
JPEG files under /media; camera, the Frigate camera name; jeton). The app
asks the Frigate integration for the person seen now on that camera
(WebSocket command frigate/events/get), crops the photo around them with a
margin (more above the head for a raised hand, and on the sides for the
arms) with ffmpeg, and answers with the event jarvis_vision_recadree
(data: jeton, ok, and box when ok). No person, no Frigate, an error: ok is
false and the script sends the whole photo.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from typing import Any, Awaitable, Callable, Optional, Sequence

from .ha_ws import HaCommandError, HaStateWatcher, HaUnavailable

_LOGGER = logging.getLogger(__name__)

EVENT_TYPE = "jarvis_vision_recadrer"
DONE_EVENT_TYPE = "jarvis_vision_recadree"
MEDIA_ROOT = "/media/"
FRIGATE_INSTANCE = "frigate"
# A person event ended this recently still gives the place (Frigate ends
# an event a few seconds after losing the person, who rarely moved)
RECENT_S = 15.0
# Margins, in fractions of the person box: a raised hand goes above the
# head, arms reach out to the sides
MARGIN_TOP = 0.35
MARGIN_SIDE = 0.45
MARGIN_BOTTOM = 0.15
MIN_SIZE = 0.2  # never crop under this fraction of the frame (each side)
FFMPEG_TIMEOUT_S = 8.0

Box = tuple[float, float, float, float]  # x, y, width, height (0 to 1)


def _media_path(value: Any) -> Optional[str]:
    """A JPEG file path under /media, or None."""
    if not isinstance(value, str) or not value.lower().endswith((".jpg", ".jpeg")):
        return None
    path = os.path.normpath(value)
    if not path.startswith(MEDIA_ROOT) or ".." in path.split("/"):
        return None
    return path


def person_box(events: Sequence[dict[str, Any]], now: float) -> Optional[Box]:
    """The box of the person seen now: an event in progress (or just
    ended), the largest if several. None if nobody is there."""
    best: Optional[Box] = None
    for event in events:
        if event.get("label") != "person" or event.get("false_positive"):
            continue
        end = event.get("end_time")
        if end is not None and now - float(end) > RECENT_S:
            continue
        box = (event.get("data") or {}).get("box")
        if not isinstance(box, (list, tuple)) or len(box) != 4:
            continue
        try:
            x, y, w, h = (float(v) for v in box)
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        x, y = _moved(event.get("data") or {}, x, y, w, h)
        if best is None or w * h > best[2] * best[3]:
            best = (x, y, w, h)
    return best


def _moved(data: dict[str, Any], x: float, y: float, w: float, h: float
           ) -> tuple[float, float]:
    """The box of an event is the one of its best snapshot, not where the
    person is now (10/12 18:24, Salon: the box was where Pierre came in,
    he had sat down at the other side of the room). Frigate's path_data
    gives the later positions (bottom centre of the box): move the box
    there, keeping its size."""
    path = data.get("path_data")
    if not isinstance(path, list) or not path:
        return x, y
    try:
        (px, py), when = path[-1]
        px, py, when = float(px), float(py), float(when)
    except (TypeError, ValueError):
        return x, y
    snapshot = data.get("snapshot_frame_time")
    if isinstance(snapshot, (int, float)) and when <= float(snapshot):
        return x, y
    return px - w / 2, py - h


def crop_region(box: Box) -> Box:
    """The region to keep around a person box (fractions of the frame)."""
    x, y, w, h = box
    left = x - MARGIN_SIDE * w
    right = x + w + MARGIN_SIDE * w
    top = y - MARGIN_TOP * h
    bottom = y + h + MARGIN_BOTTOM * h

    def span(start: float, end: float) -> tuple[float, float]:
        size = end - start
        if size < MIN_SIZE:  # widen around the centre
            start -= (MIN_SIZE - size) / 2
            end = start + MIN_SIZE
        if start < 0:
            end -= start
            start = 0.0
        if end > 1:
            start = max(0.0, start - (end - 1))
            end = 1.0
        return start, end

    left, right = span(left, right)
    top, bottom = span(top, bottom)
    return left, top, right - left, bottom - top


def ffmpeg_crop_args(source: str, destination: str, region: Box) -> list[str]:
    x, y, w, h = region
    # Even sizes: some JPEG encoders refuse odd ones with chroma subsampling
    crop = (
        f"crop=trunc(iw*{w:.4f}/2)*2:trunc(ih*{h:.4f}/2)*2:"
        f"trunc(iw*{x:.4f}):trunc(ih*{y:.4f})"
    )
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", source, "-vf", crop, "-frames:v", "1", "-q:v", "2", destination,
    ]


async def run_ffmpeg(args: list[str]) -> bool:
    try:
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as err:
        _LOGGER.warning("Vision crop: cannot start ffmpeg: %s", err)
        return False
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), FFMPEG_TIMEOUT_S)
    except asyncio.TimeoutError:
        process.kill()
        await process.wait()
        _LOGGER.warning("Vision crop: ffmpeg took too long")
        return False
    if process.returncode != 0:
        _LOGGER.warning("Vision crop: ffmpeg failed: %s",
                        stderr.decode(errors="replace").strip()[-300:])
        return False
    return True


class VisionCropper:
    def __init__(
        self, watcher: Callable[[], Optional[HaStateWatcher]],
        runner: Callable[[list[str]], Awaitable[bool]] = run_ffmpeg,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._watcher = watcher
        self._run = runner
        self._clock = clock
        self._tasks: set[asyncio.Task] = set()

    def on_event(self, data: dict[str, Any]) -> None:
        task = asyncio.ensure_future(self.handle(data))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _events(self, watcher: HaStateWatcher, camera: str) -> list[dict]:
        result = await watcher.call({
            "type": "frigate/events/get",
            "instance_id": FRIGATE_INSTANCE,
            "cameras": [camera],
            "labels": ["person"],
            "limit": 5,
        })
        if isinstance(result, str):
            result = json.loads(result)
        return result if isinstance(result, list) else []

    async def crop(self, data: dict[str, Any]) -> Optional[Box]:
        """Crop as asked; the person box, or None (whole photo)."""
        source = _media_path(data.get("source"))
        destination = _media_path(data.get("destination"))
        camera = data.get("camera")
        if not source or not destination or source == destination:
            _LOGGER.warning("Vision crop: source and destination must be "
                            "different JPEG files under /media")
            return None
        if not isinstance(camera, str) or not camera:
            _LOGGER.warning("Vision crop: no camera")
            return None
        watcher = self._watcher()
        if watcher is None:
            return None
        try:
            events = await self._events(watcher, camera)
        except (HaUnavailable, HaCommandError, ValueError) as err:
            _LOGGER.warning("Vision crop: Frigate events of %s: %s", camera, err)
            return None
        box = person_box(events, self._clock())
        if box is None:
            _LOGGER.info("Vision crop: nobody seen on %s, whole photo", camera)
            return None
        region = crop_region(box)
        temporary = destination + ".tmp.jpg"
        if not await self._run(ffmpeg_crop_args(source, temporary, region)):
            return None
        try:
            os.replace(temporary, destination)
        except OSError as err:
            _LOGGER.warning("Vision crop: %s", err)
            return None
        _LOGGER.info("Vision crop: %s around the person (%.0f %% × %.0f %% of the frame)",
                     camera, region[2] * 100, region[3] * 100)
        return box

    async def handle(self, data: dict[str, Any]) -> None:
        try:
            box = await self.crop(data)
        except Exception:  # noqa: BLE001 - always answer the script
            _LOGGER.exception("Vision crop failed")
            box = None
        watcher = self._watcher()
        if watcher is None:
            return
        answer: dict[str, Any] = {"jeton": data.get("jeton"), "ok": box is not None}
        if box is not None:
            answer["box"] = [round(v, 4) for v in box]
        await watcher.fire_event(DONE_EVENT_TYPE, answer)
