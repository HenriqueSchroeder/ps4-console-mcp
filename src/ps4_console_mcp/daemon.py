"""The one process per user that owns the Remote Play session and the klog reader.

Commands arrive on a private unix socket. The console allows one session at a time, so every
agent goes through here and a lock serializes them. The session opens on the first command and
closes after `idle` seconds: a session kept open, or reopened in a loop, takes the user's
profile away from the real controller, which then disconnects.
"""

import asyncio
import base64
import contextlib
import json
import logging
import os
import signal
import time

import regex

from . import __version__, config
from .console import STILL_BELOW, Console
from .debugger import Debugger
from .klog import KlogBuffer, KlogReader, find_crashes
from .protocol import MAX_REQUEST
from .screen import check_region, difference
from .steps import parse_steps

log = logging.getLogger(__name__)

IDLE_DEFAULT = 120.0
EXIT_AFTER_DEFAULT = 6 * 3600.0
MAX_GREP = 200
CHANGE_FROM = 5.0  # % of the screen
MAX_CRASHES = 5
MAX_KLOG_LINES = 2000
# Lets the goodbye packets leave before the process does.
TEARDOWN_GRACE = 0.5
# Below the client's timeout, so no call outlives its caller.
MAX_CALL_SECONDS = 90.0


def _number(request: dict, name: str, default: float | None, low: float, high: float):
    value = request.get(name, default)
    if value is None and default is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not low <= value <= high:
        raise ValueError(f"{name} must be a number from {low:g} to {high:g}")
    return value


def _flag(request: dict, name: str) -> bool:
    if not isinstance(value := request.get(name, False), bool):
        raise ValueError(f"{name} must be true or false")
    return value


def _frame(request: dict) -> tuple[int | None, int]:
    thread = _number(request, "thread", None, 1, 100_000)
    return thread and int(thread), int(_number(request, "frame", 0, 0, 99))


def _pattern(request: dict, name: str, required: bool = False) -> str | None:
    text = request.get(name)
    if text is None and not required:
        return None
    if not isinstance(text, str) or not 0 < len(text) <= MAX_GREP:
        raise ValueError(f"{name} must be a regex of 1 to {MAX_GREP} chars")
    try:
        regex.compile(text)
    except regex.error as error:
        raise ValueError(f"bad {name} regex: {error}") from None
    return text


def _version(text: object) -> tuple[int, ...]:
    parts = str(text).split(".")
    return tuple(map(int, parts)) if all(part.isdecimal() for part in parts) else ()


class Daemon:
    def __init__(
        self,
        console: Console,
        idle: float = IDLE_DEFAULT,
        exit_after: float = EXIT_AFTER_DEFAULT,
        klog_port: int | None = None,
    ):
        self.console = console
        self.idle = idle
        self.exit_after = exit_after
        self.lock = asyncio.Lock()
        self.stopping = asyncio.Event()
        self.last_session_use = self.last_request = time.monotonic()
        self.klog = KlogBuffer()
        port = {"port": klog_port} if klog_port else {}
        self.klog_reader = KlogReader(console.host, self.klog, **port)
        self.debugger = Debugger(console.host)
        self._commands = {
            "status": self._status,
            "do": self._do,
            "watch": self._watch,
            "release": self._release,
            "rest_mode": self._rest_mode,
            "klog": self._klog,
            "klog_mark": self._klog_mark,
            "crashes": self._crashes,
            "asleep": self._asleep,
            "klog_wait": self._klog_wait,
            "stop": self._stop,
            "debug_load": self._debug_load,
            "debug_attach": self._debug_attach,
            "debug_break": self._debug_break,
            "debug_watch": self._debug_watch,
            "debug_continue": self._debug_continue,
            "debug_step": self._debug_step,
            "debug_wait": self._debug_wait,
            "debug_pause": self._debug_pause,
            "debug_state": self._debug_state,
            "debug_print": self._debug_print,
            "debug_detach": self._debug_detach,
        }

    async def handle(self, request: object) -> dict:
        if not isinstance(request, dict):
            raise ValueError("request must be a JSON object")
        command = self._commands.get(request.get("cmd"))
        if command is None:
            raise ValueError(f"unknown cmd: {request.get('cmd')!r}")
        self.last_request = time.monotonic()
        return {"ok": True, **await command(request)}

    # Session commands

    async def _connect(self) -> None:
        """Open the session even if the caller leaves meanwhile: a connect cut halfway leaves
        an orphan session on the console that holds its only slot. Callers queued behind
        reuse it; the idle watcher closes it otherwise."""
        connect = asyncio.ensure_future(self.console.ensure())
        try:
            await asyncio.shield(connect)
        except asyncio.CancelledError:
            await asyncio.gather(connect, return_exceptions=True)
            raise
        finally:
            self.last_session_use = time.monotonic()

    async def _do(self, request: dict) -> dict:
        steps = parse_steps(request.get("steps") or [])
        gap = _number(request, "gap", 0.3, 0, 10)
        settle = _number(request, "settle", None, 0, 30)
        region = check_region(request.get("region"))
        total = sum(step.seconds + gap for step in steps) + (settle or 0)
        if total > MAX_CALL_SECONDS:
            raise ValueError(
                f"call too long: {total:.0f} s of holds and waits (max {MAX_CALL_SECONDS:.0f} s); "
                "split it into several calls"
            )
        async with self.lock:
            await self._connect()
            try:
                result: dict = {"steps": len(steps)}
                shot = bool(request.get("shot"))
                before, ambient = None, 0.0
                if steps and shot:
                    before, ambient = await self.console.ambient()
                await self.console.run(steps, gap)
                if shot:
                    if steps or settle:
                        await self.console.settle(settle, ambient)
                    if before is not None:
                        result["changed"] = difference(before, await self.console.thumb())
                        result["ambient"] = ambient
                    result["jpeg"] = await self._jpeg(region)
                return result
            finally:
                self.last_session_use = time.monotonic()

    async def _watch(self, request: dict) -> dict:
        timeout = _number(request, "timeout", 30, 1, MAX_CALL_SECONDS)
        percent = _number(request, "percent", None, 0.5, 100)
        region = check_region(request.get("region"))
        until = request.get("until")
        if until not in ("change", "still"):
            raise ValueError("until must be 'change' or 'still'")
        async with self.lock:
            await self._connect()
            try:
                if until == "still":
                    happened = await self.console.wait_still(timeout, percent or STILL_BELOW)
                elif happened := await self.console.wait_change(timeout, percent or CHANGE_FROM):
                    await self.console.settle(None)
                return {"happened": happened, "jpeg": await self._jpeg(region)}
            finally:
                self.last_session_use = time.monotonic()

    async def _jpeg(self, region) -> str:
        return base64.b64encode(await self.console.screenshot(region)).decode()

    async def _release(self, _request: dict) -> dict:
        async with self.lock:
            return {"was_open": self.console.release()}

    async def _rest_mode(self, _request: dict) -> dict:
        async with self.lock:
            await self._connect()
            await self.debugger.detach("the console went to rest")
            return {"confirmed": await self.console.standby()}

    # Commands that do not touch the session

    async def _status(self, _request: dict) -> dict:
        # A daemon that has just started does not know about klog yet.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.klog_reader.tried.wait(), 4)
        return {
            "session": "open" if self.console.ready else "closed",
            "klog_connected": self.klog_reader.connected,
            "klog_next": self.klog.next_seq,
            "debugging": self.debugger.session is not None,
        }

    async def _klog(self, request: dict) -> dict:
        since = int(_number(request, "since", 0, 0, 2**53))
        max_lines = int(_number(request, "max_lines", 200, 1, MAX_KLOG_LINES))
        lines = self.klog.since(since, _pattern(request, "grep"), max_lines)
        return {"connected": self.klog_reader.connected, **lines}

    async def _crashes(self, request: dict) -> dict:
        since = int(_number(request, "since", 0, 0, 2**53))
        lines = [line for line in self.klog.lines if line.seq >= since]
        return {
            "connected": self.klog_reader.connected,
            "crashes": find_crashes(lines)[-MAX_CRASHES:],
            "next": self.klog.next_seq,
        }

    async def _asleep(self, _request: dict) -> dict:
        self.klog_reader.drop()
        return {}

    async def _klog_mark(self, _request: dict) -> dict:
        return {"next": self.klog.next_seq}

    async def _klog_wait(self, request: dict) -> dict:
        pattern = _pattern(request, "grep", required=True)
        timeout = _number(request, "timeout", 30, 1, MAX_CALL_SECONDS)
        since = int(_number(request, "since", self.klog.next_seq, 0, 2**53))
        deadline = time.monotonic() + timeout
        while True:
            found = self.klog.since(since, pattern, 20)
            if found["lines"] or time.monotonic() >= deadline:
                return {
                    "found": bool(found["lines"]),
                    "connected": self.klog_reader.connected,
                    **found,
                }
            since = max(since, found["next"])
            await asyncio.sleep(0.1)

    async def _stop(self, _request: dict) -> dict:
        return {"stopping": True}  # _on_client stops once the answer is out

    # Debugger: has its own lock, so that a button can be pressed while a breakpoint is awaited

    async def _debug_load(self, _request: dict) -> dict:
        return {"loaded_now": await self.debugger.load()}

    async def _debug_attach(self, request: dict) -> dict:
        timeout = _number(request, "timeout", 10, 1, 60)
        return await self.debugger.attach(request.get("elf"), request.get("stop_at"), timeout)

    async def _debug_break(self, request: dict) -> dict:
        return await self.debugger.break_at(request.get("location"), _flag(request, "remove"))

    async def _debug_watch(self, request: dict) -> dict:
        remove = _flag(request, "remove")
        return await self.debugger.watch(request.get("expression"), *_frame(request), remove)

    async def _debug_continue(self, request: dict) -> dict:
        return await self.debugger.resume(_number(request, "timeout", 30, 1, MAX_CALL_SECONDS))

    async def _debug_step(self, request: dict) -> dict:
        timeout = _number(request, "timeout", 30, 1, MAX_CALL_SECONDS)
        return await self.debugger.step(request.get("kind"), timeout)

    async def _debug_wait(self, request: dict) -> dict:
        return await self.debugger.wait(_number(request, "timeout", 30, 1, MAX_CALL_SECONDS))

    async def _debug_pause(self, request: dict) -> dict:
        return await self.debugger.pause(_number(request, "timeout", 10, 1, MAX_CALL_SECONDS))

    async def _debug_state(self, request: dict) -> dict:
        return await self.debugger.state(*_frame(request))

    async def _debug_print(self, request: dict) -> dict:
        return await self.debugger.print(request.get("expression"), *_frame(request))

    async def _debug_detach(self, _request: dict) -> dict:
        return {"ended": await self.debugger.detach()}

    # Serving

    async def _watch_idle(self) -> None:
        while not self.stopping.is_set():
            try:
                await asyncio.wait_for(self.stopping.wait(), min(2, self.idle))
            except TimeoutError:
                pass
            now = time.monotonic()
            if self.lock.locked():
                continue
            if self.console.ready and now - self.last_session_use > self.idle:
                self.console.release()
                log.info("session closed after %.0f s idle", self.idle)
            if now - self.last_request > self.exit_after:
                log.info("nobody called for %.0f s, leaving", self.exit_after)
                self.stopping.set()

    def _should_give_way(self, request: object) -> bool:
        """After an upgrade, let the caller start the new code. Never to an older caller, or two
        agents on different versions would keep stopping each other."""
        if not isinstance(request, dict) or self.lock.locked() or self.debugger.active:
            return False
        return _version(request.get("version")) > _version(__version__)

    async def _while_connected(self, request, reader: asyncio.StreamReader) -> dict | None:
        """Run the command, but cancel it if the caller goes away (timeout, Esc in the client):
        a queued request must not press buttons later on a screen nobody is looking at."""
        work = asyncio.ensure_future(self.handle(request))
        gone = asyncio.ensure_future(reader.read(1))
        try:
            await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            gone.cancel()
            await asyncio.gather(gone, return_exceptions=True)
        if not work.done():
            work.cancel()
            # Waits for the cancellation to unwind (locks released, held buttons let go).
            await asyncio.gather(work, return_exceptions=True)
            return None
        return work.result()

    async def _on_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = json.loads(await reader.readline())
            if self._should_give_way(request):
                response = {"ok": False, "outdated": True, "stopping": True}
            else:
                response = await self._while_connected(request, reader)
        except Exception as error:
            if not isinstance(error, ValueError):
                log.warning("%s: %s", type(error).__name__, error)
            response = {"ok": False, "error": str(error) or type(error).__name__}
        if response is not None:
            try:
                writer.write(json.dumps(response).encode() + b"\n")
                await writer.drain()
            except OSError:
                pass
        writer.close()
        if response and response.get("stopping"):
            self.stopping.set()

    async def serve(self) -> None:
        sock = config.socket_path()
        sock.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(sock.parent, 0o700)
        if sock.exists():
            try:
                _, probe = await asyncio.open_unix_connection(str(sock))
            except OSError:
                sock.unlink()  # left over by a daemon that died
            else:
                probe.close()
                raise RuntimeError(f"daemon already running on {sock}")
        old_umask = os.umask(0o177)
        try:
            server = await asyncio.start_unix_server(self._on_client, str(sock), limit=MAX_REQUEST)
        finally:
            os.umask(old_umask)
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self.stopping.set)
        log.info("ready")
        klog_task = asyncio.create_task(self.klog_reader.run(self.stopping))
        debug_task = asyncio.create_task(self.debugger.run(self.stopping))
        try:
            await self._watch_idle()
        finally:
            self.stopping.set()
            server.close()
            sock.unlink(missing_ok=True)
            released = self.console.release()
            await asyncio.gather(klog_task, debug_task, return_exceptions=True)
        if released:
            await asyncio.sleep(TEARDOWN_GRACE)
        log.info("stopped")
