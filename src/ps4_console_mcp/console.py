"""The Remote Play session on demand, with the operations the daemon offers."""

import asyncio
import json
import logging
import time

from PIL.Image import Image

from . import config, screen
from .remoteplay.errors import Refused, RemotePlayError
from .remoteplay.register import Registration
from .remoteplay.session import Session
from .remoteplay.stream import Stream
from .steps import Step

log = logging.getLogger(__name__)

CONNECT_TIMEOUT = 40.0
RETRY_EVERY = 3.0
# The console drops the first input right after the session gets ready.
SETTLE_AFTER_CONNECT = 1.5
FRAME_TIMEOUT = 5.0
# Waiting for the picture to settle after an input.
SETTLE_FIRST = 0.4
SETTLE_EVERY = 0.25
SETTLE_MAX = 3.0
STILL_BELOW = 0.5  # % of the screen
AMBIENT_MARGIN = 2  # measured on an animated theme: 0.8 to 1.7 at rest, 16 for a menu move
CLEAN_FRAME_TIMEOUT = 2.0
CENTER = (0.0, 0.0)
STICK_EVERY = 0.1


def load_registration() -> Registration:
    path = config.registration_path()
    try:
        return Registration.load(path)
    except FileNotFoundError:
        raise Refused(
            f"not paired with the console: run `{config.NAME} setup` in a terminal"
        ) from None
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        raise RemotePlayError(f"{path} is damaged: run `{config.NAME} setup` again") from None


class Console:
    """Not safe for concurrent use: the daemon serializes the calls."""

    def __init__(self, host: str, ports: tuple[int, ...] = ()):
        self.host = host
        self._ports = ports
        self._session: Session | None = None

    @property
    def ready(self) -> bool:
        return self._session is not None and self._session.ready

    async def ensure(self) -> None:
        if self.ready:
            return
        self.release()
        registration = load_registration()
        deadline = time.monotonic() + CONNECT_TIMEOUT
        while True:
            session = Session(self.host, registration, *self._ports)
            try:
                await session.open()
                await session.next_frame(FRAME_TIMEOUT * 2)
                break
            except Refused:
                session.close()
                raise
            except (RemotePlayError, OSError) as error:
                # Right after a session closes the console restarts its listener: the port
                # refuses for ~10 s and the old session may still count as connected.
                session.close()
                if time.monotonic() + RETRY_EVERY > deadline:
                    detail = str(error) or "no answer"
                    raise RemotePlayError(
                        f"no Remote Play on {self.host}: {detail}. Is the console on, on this "
                        "network, with Remote Play enabled in its settings?"
                    ) from None
                log.info("connect: %s, trying again", error or type(error).__name__)
                await asyncio.sleep(RETRY_EVERY)
            except BaseException:
                session.close()
                raise
        self._session = session
        await asyncio.sleep(SETTLE_AFTER_CONNECT)
        log.info("session ready")

    def release(self) -> bool:
        session, self._session = self._session, None
        if session is None:
            return False
        had = session.ready
        session.close()
        return had

    async def run(self, steps: list[Step], gap: float) -> None:
        for step in steps:
            stream = self._session.stream  # raises if the session ended meanwhile
            if step.stick:
                await self._push_stick(stream, step)
            else:
                try:
                    for button in step.buttons:
                        stream.button(button, True)
                    await asyncio.sleep(step.seconds)
                finally:  # a cancelled call must not leave anything pressed
                    for button in reversed(step.buttons):
                        stream.button(button, False)
            if step.stick or step.buttons:
                await asyncio.sleep(gap)

    @staticmethod
    async def _push_stick(stream: Stream, step: Step) -> None:
        """Stick packets carry the whole state and may get lost, so they are repeated."""
        left, right = (step.point, CENTER) if step.stick == "left" else (CENTER, step.point)
        end = time.monotonic() + step.seconds
        try:
            while (remaining := end - time.monotonic()) > 0:
                stream.sticks(left, right)
                await asyncio.sleep(min(STICK_EVERY, remaining))
        finally:
            for _ in range(3):
                stream.sticks(CENTER, CENTER)

    async def thumb(self):
        return screen.thumb((await self._session.next_frame(FRAME_TIMEOUT)).image)

    async def ambient(self) -> tuple[Image, float]:
        """The picture, and how much of it moves with nobody touching it: animated themes and
        games never stop."""
        before = await self.thumb()
        await asyncio.sleep(SETTLE_EVERY)
        after = await self.thumb()
        return after, screen.difference(before, after)

    async def settle(self, seconds: float | None, ambient: float = 0) -> None:
        """Wait a fixed time or, with None, until only the ambient motion is left."""
        if seconds is not None:
            await asyncio.sleep(seconds)
            return
        await asyncio.sleep(SETTLE_FIRST)
        await self.wait_still(SETTLE_MAX, max(STILL_BELOW, AMBIENT_MARGIN * ambient))

    async def wait_still(self, timeout: float, percent: float = STILL_BELOW) -> bool:
        deadline = time.monotonic() + timeout
        before = await self.thumb()
        while time.monotonic() < deadline:
            await asyncio.sleep(SETTLE_EVERY)
            after = await self.thumb()
            if screen.difference(before, after) < percent:
                return True
            before = after
        return False

    async def wait_change(self, timeout: float, percent: float) -> bool:
        deadline = time.monotonic() + timeout
        before = await self.thumb()
        while time.monotonic() < deadline:
            await asyncio.sleep(SETTLE_EVERY)
            if screen.difference(before, await self.thumb()) >= percent:
                return True
        return False

    async def screenshot(self, region: tuple[int, int, int, int] | None) -> bytes:
        deadline = time.monotonic() + CLEAN_FRAME_TIMEOUT
        frame = await self._session.next_frame(FRAME_TIMEOUT)
        while self._session.degraded and time.monotonic() < deadline:
            frame = await self._session.next_frame(FRAME_TIMEOUT)
        return await asyncio.to_thread(screen.jpeg, frame.image, region)

    async def standby(self) -> bool:
        ok = await self._session.standby()
        self.release()
        return ok
