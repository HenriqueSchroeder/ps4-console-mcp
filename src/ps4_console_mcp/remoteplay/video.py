"""From stream units to decoded frames. Decoding runs in its own thread."""

import logging
import queue
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

import av

from .takion import VideoUnit

log = logging.getLogger(__name__)

QUEUE_FRAMES = 90  # 3 s of video; past that the machine is not keeping up


def _ahead(a: int, b: int) -> int:
    """How far frame index `a` is ahead of `b`, on 16-bit wrapping counters."""
    return (a - b + 0x8000) % 0x10000 - 0x8000


def has_keyframe(data: bytes) -> bool:
    pos = data.find(b"\0\0\1")
    while pos != -1 and pos + 3 < len(data):
        if data[pos + 3] & 0x1F == 5:
            return True
        pos = data.find(b"\0\0\1", pos + 3)
    return False


class FrameAssembler:
    """Joins the units of each frame, in whatever order they arrive.

    Parity units are ignored: on a home network loss is rare, and asking the console for a
    clean frame costs less than a native erasure-coding dependency.
    """

    def __init__(self, on_loss: Callable[[int, int], None]):
        self._on_loss = on_loss
        self._frame: int | None = None
        self._units: dict[int, bytes] = {}
        self._last_complete: int | None = None

    def missing(self) -> tuple[int, int]:
        start = ((self._last_complete or 0) + 1) % 0x10000
        end = start if self._frame is None else self._frame
        return start, end if _ahead(end, start) > 0 else start

    def add(self, unit: VideoUnit) -> bytes | None:
        """The whole frame once its last missing unit arrives."""
        if self._frame is not None and _ahead(unit.frame, self._frame) < 0:
            return None  # leftover of a frame already given up
        if unit.frame != self._frame:
            if self._last_complete is not None:
                expected = (self._last_complete + 1) % 0x10000
                if _ahead(unit.frame, expected) > 0:
                    self._on_loss(expected, (unit.frame - 1) % 0x10000)
            self._frame = unit.frame
            self._units = {}
        if unit.index >= unit.sources or self._last_complete == unit.frame:
            return None
        # Two bytes of padding length lead every unit.
        self._units[unit.index] = unit.data[2:]
        if len(self._units) < unit.sources:
            return None
        self._last_complete = unit.frame
        return b"".join(self._units[i] for i in range(unit.sources))


@dataclass(frozen=True)
class Frame:
    image: av.VideoFrame
    number: int
    at: float  # time.monotonic() of arrival


class Decoder:
    """H.264 decoder thread. `latest` is replaced, never mutated."""

    def __init__(self, on_frame: Callable[[Frame], None]):
        self._on_frame = on_frame
        self._queue: queue.Queue[bytes | None] = queue.Queue(QUEUE_FRAMES)
        self._thread = threading.Thread(target=self._run, name="ps4-video", daemon=True)
        self.latest: Frame | None = None
        self._thread.start()

    def feed(self, data: bytes) -> bool:
        """False when the frame was dropped because decoding lags behind."""
        try:
            self._queue.put_nowait(data)
        except queue.Full:
            return False
        return True

    def close(self) -> None:
        while True:
            try:
                self._queue.put_nowait(None)
                return
            except queue.Full:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    pass

    def _run(self) -> None:
        context = av.CodecContext.create("h264", "r")
        # Frame threading would hold pictures back; the newest one is the one that matters.
        context.thread_type = "SLICE"
        context.flags |= av.codec.context.Flags.low_delay
        number = 0
        while (data := self._queue.get()) is not None:
            try:
                images = context.decode(av.Packet(data))
            except av.FFmpegError as error:
                log.debug("undecodable frame: %s", error)
                continue
            for image in images:
                number += 1
                self.latest = Frame(image, number, time.monotonic())
                self._on_frame(self.latest)
