"""gdb as a child process, driven through its machine interface (GDB/MI).

Expressions and program files come from outside, and gdb can run programs: through `$_shell`
in an expression, and through scripts embedded in the program file. The options here, the clean
environment and `check_expression` close those doors.
"""

import asyncio
import itertools
import logging
import os
import re
import resource
import shutil
import time

from .gdbstub import MAX_WATCHPOINTS, NARROW, WIDE
from .ps4debug import DebugError

log = logging.getLogger(__name__)

GONE = "gdb ended. If it ran out of memory, file:line needs less than a name found in many places"
COMMAND_TIMEOUT = 30.0
MAX_LINE = 16 * 1024 * 1024
# A small program file may unpack into gigabytes, and the daemon shares its memory limit.
MAX_MEMORY = 750 * 1024 * 1024
MAX_EXPRESSION = 300
REGISTERS = "|".join([*WIDE, *NARROW, "pc", "sp", "fp"])
OTHER_VARIABLE = re.compile(rf"\$(?!(?:{REGISTERS})\b)")
ENVIRONMENT = {"LC_ALL": "C.UTF-8", "SHELL": "/bin/false", "HOME": "/nonexistent"}
SETTINGS = (
    "mi-async on",
    "architecture i386:x86-64",
    "charset UTF-8",
    "may-call-functions off",
    "may-write-memory off",
    "may-write-registers off",
    f"remote hardware-watchpoint-limit {MAX_WATCHPOINTS}",
    "remotetimeout 30",
    "breakpoint pending off",
    "backtrace limit 100",
    "max-value-size 65536",
    "print elements 200",
    "print max-depth 4",
    "print entry-values no",
    "debug-file-directory /nonexistent",
)


def check_text(text: object, what: str) -> str:
    if not isinstance(text, str) or not 0 < len(text.strip()) <= MAX_EXPRESSION:
        raise ValueError(f"{what} must have 1 to {MAX_EXPRESSION} characters")
    if not text.isprintable():
        raise ValueError(f"{what} must be a single line of plain text")
    return text.strip()


def check_expression(text: object) -> str:
    text = check_text(text, "expression")
    if OTHER_VARIABLE.search(text):
        raise ValueError("$ is only accepted before a register name, like $rip")
    return text


def quote(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


class _Parser:
    """`name=value` lists, where a value is a string, a {tuple} or a [list]."""

    ESCAPE = re.compile(rb"\\([0-7]{3}|.)", re.S)
    STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')
    NAME = re.compile(r"([\w-]+)=")
    LETTERS = {b"n": b"\n", b"t": b"\t", b"r": b"\r", b"e": b"\x1b", b"a": b"\a", b"b": b"\b"}

    def __init__(self, text: str):
        self.text, self.at = text, 0

    def results(self, end: str = "") -> dict:
        found: dict = {}
        while self.at < len(self.text) and self.text[self.at] != end:
            if self.text[self.at] == ",":
                self.at += 1
            name = self._match(self.NAME)[1]
            found[name] = self._value()
        self.at += 1
        return found

    def _match(self, pattern: re.Pattern) -> re.Match:
        if not (match := pattern.match(self.text, self.at)):
            raise DebugError(f"unexpected answer from gdb: {self.text[self.at : self.at + 40]!r}")
        self.at = match.end()
        return match

    def _value(self):
        opening = self.text[self.at : self.at + 1]
        if opening == "{":
            self.at += 1
            return self.results("}")
        if opening == "[":
            self.at += 1
            return self._list()
        return unescape(self._match(self.STRING)[1])

    def _list(self) -> list:
        """Of values, or of results that all have the same name, which is dropped."""
        found = []
        while self.text[self.at : self.at + 1] != "]":
            if self.text[self.at : self.at + 1] == ",":
                self.at += 1
            if name := self.NAME.match(self.text, self.at):
                self.at = name.end()
            found.append(self._value())
        self.at += 1
        return found


def unescape(text: str) -> str:
    def plain(match: re.Match) -> bytes:
        code = match[1]
        return bytes([int(code, 8) & 0xFF]) if len(code) == 3 else _Parser.LETTERS.get(code, code)

    return _Parser.ESCAPE.sub(plain, text.encode()).decode("utf-8", "replace")


RECORD = re.compile(r"(\d*)([\^*])([\w-]+),?(.*)", re.S)


class Gdb:
    def __init__(self, process: asyncio.subprocess.Process):
        self._process = process
        self._tokens = itertools.count(1)
        self._waiting: dict[str, asyncio.Future] = {}
        self._messages: list[str] = []
        self._output: list[str] = []
        self.stopped = asyncio.Event()
        self.stop: dict = {}  # the last *stopped
        self.stopped_at = 0.0
        self.thread = "1"  # the one that stopped, in gdb's numbering
        self._reader = asyncio.create_task(self._read())

    @classmethod
    async def start(cls) -> "Gdb":
        if not (program := shutil.which("gdb")):
            raise DebugError("gdb is not installed: ask the user to install it")
        process = await asyncio.create_subprocess_exec(
            *(program, "-nx", "-q", "-iex", "set auto-load off", "--interpreter=mi3"),
            env={**ENVIRONMENT, "PATH": os.defpath},
            cwd="/",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=MAX_LINE,
        )
        if hasattr(resource, "prlimit"):
            resource.prlimit(process.pid, resource.RLIMIT_DATA, (MAX_MEMORY, MAX_MEMORY))
        gdb = cls(process)
        try:
            for setting in SETTINGS:
                await gdb.command(f"-gdb-set {setting}")
            # Signals cannot be passed on to the app, so none may go by unseen.
            await gdb.console("handle all stop print")
        except BaseException:
            await gdb.close()
            raise
        return gdb

    async def close(self) -> None:
        if self._process.returncode is None:
            self._process.kill()
        await self._process.wait()
        await asyncio.wait([self._reader])

    async def console(self, command: str, where: str = "") -> str:
        await self.command(f"-interpreter-exec {where} console {quote(command)}")
        return "".join(self._output)

    async def command(self, text: str) -> dict:
        if self._reader.done():
            raise DebugError(GONE)
        token = str(next(self._tokens))
        answer = self._waiting[token] = asyncio.get_running_loop().create_future()
        self._messages.clear()
        self._output.clear()
        self._process.stdin.write(f"{token}{text}\n".encode())
        try:
            return await asyncio.wait_for(answer, COMMAND_TIMEOUT)
        except TimeoutError:
            # Its answer could come at any time, so nothing else can be asked.
            self._process.kill()
            raise DebugError("gdb stopped answering") from None
        finally:
            del self._waiting[token]

    async def run(self, command: str) -> None:
        """Something that lets the app run. `stopped` is set at the next stop, whose record may
        have an "error" if it did not even start."""
        self.stopped.clear()
        try:
            await self.command(command)
        except BaseException:
            self.stopped.set()
            raise

    async def _read(self) -> None:
        try:
            while line := await self._process.stdout.readline():
                self._on_line(line.decode("utf-8", "replace").rstrip("\n"))
        except Exception:
            log.exception("gdb output")
            self._process.kill()
        finally:
            for answer in self._waiting.values():
                if not answer.done():
                    answer.set_exception(DebugError(GONE))

    def _on_line(self, line: str) -> None:
        if line[:1] in ("&", "~"):
            (self._messages if line[0] == "&" else self._output).append(unescape(line[2:-1]))
            return
        if not (record := RECORD.fullmatch(line)):
            return
        token, kind, name, rest = record.groups()
        if kind == "*":
            if name == "stopped":
                self._on_stop(_Parser(rest).results())
            return
        failed = DebugError(self._explain(_Parser(rest).results())) if name == "error" else None
        answer = self._waiting.get(token)
        if answer and not answer.done():
            if failed:
                answer.set_exception(failed)
            else:
                answer.set_result(_Parser(rest).results())
        elif failed:  # it said that the app was running, and then could not run it
            self._on_stop({"error": str(failed)})

    def _on_stop(self, stop: dict) -> None:
        self.stop, self.stopped_at = stop, time.monotonic()
        self.thread = stop.get("thread-id", self.thread)
        self.stopped.set()

    def _explain(self, error: dict) -> str:
        message = error.get("msg", "")
        if message == "Command aborted.":  # the reason went to the log
            message = " ".join("".join(self._messages).removeprefix("Warning:").split())
        return message or "gdb refused the command"
