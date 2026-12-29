import asyncio
import base64
import io
import json
import os
import time

import pytest
from conftest import running, until
from PIL import Image

from ps4_console_mcp import config, protocol
from ps4_console_mcp.console import Console
from ps4_console_mcp.daemon import Daemon
from ps4_console_mcp.protocol import MAX_REQUEST


def mode(path) -> int:
    return os.stat(path).st_mode & 0o777


async def call(cmd: str, **fields) -> dict:
    return await protocol.call({"cmd": cmd, **fields}, autostart=False)


async def raw(sock, payload: bytes) -> dict:
    reader, writer = await asyncio.open_unix_connection(str(sock))
    writer.write(payload)
    line = await reader.readline()
    writer.close()
    return json.loads(line)


def image(response) -> Image.Image:
    return Image.open(io.BytesIO(base64.b64decode(response["jpeg"])))


async def test_session_opens_only_on_demand_and_is_reused(daemon, console):
    async with running(daemon):
        assert (await call("status"))["session"] == "closed"
        assert console.sessions == 0
        shot = await call("do", steps=["RIGHT", "L1+R1"], shot=True, gap=0)
        assert image(shot).size == (1280, 720)
        assert console.pressed == ["RIGHT", "-RIGHT", "L1", "R1", "-R1", "-L1"]
        await call("do", steps=["DOWN*2"], gap=0)
        assert (await call("status"))["session"] == "open"
        assert console.sessions == 1


async def test_screenshot_shows_the_effect_of_the_input(daemon, console):
    async with running(daemon):
        response = await call("do", steps=["CROSS*2"], shot=True, gap=0)
        assert response["changed"] > 90
        assert image(response).getpixel((1000, 600))[0] > 90
        console.color = (120, 40, 160)
        response = await call("do", steps=["wait0"], shot=True, gap=0)
        assert response["changed"] < 1


async def test_region_is_cropped_and_enlarged(daemon):
    async with running(daemon):
        assert image(await call("do", shot=True, region=[60, 60, 160, 90])).size == (640, 360)


async def test_watch_sees_a_change_and_gives_up_without_one(daemon, console):
    async with running(daemon):
        await call("do")
        watching = asyncio.create_task(call("watch", until="change", timeout=10))
        await asyncio.sleep(0.6)
        console.color = (250, 250, 250)
        assert (await watching)["happened"] is True
        assert (await call("watch", until="change", timeout=1))["happened"] is False
        assert (await call("watch", until="still", timeout=5))["happened"] is True


async def test_sticks_return_to_the_center(daemon, console):
    async with running(daemon):
        await call("do", steps=["stick:left:0:-1:0.15"], gap=0)
        await until(lambda: console.sticks[-1:] == [(0, 0, 0, 0)])
        assert console.sticks[0] == (0, -32767, 0, 0)


async def test_busy_console_is_tried_again(daemon, console):
    console.in_use = 2
    async with running(daemon):
        assert (await call("do"))["ok"]


async def test_an_animated_theme_does_not_hold_the_answer(daemon, console, monkeypatch):
    async def animate():
        # Never the same picture twice in a row, however late a sample comes: three shades, and
        # the next one is chosen each time the client looks.
        while True:
            for shade in (0, 120, 240):
                console.color = (shade, shade, shade)
                looks = len(samples)
                while len(samples) == looks:  # noqa: ASYNC110
                    await asyncio.sleep(0.005)

    samples = []
    thumb = Console.thumb

    async def counted(self):
        picture = await thumb(self)
        samples.append(picture)
        return picture

    monkeypatch.setattr(Console, "thumb", counted)
    monkeypatch.setattr("ps4_console_mcp.console.SETTLE_MAX", 3.0)
    async with running(daemon):
        await call("do")
        # The whole picture moves, so nothing the press does can stand out.
        moving = asyncio.create_task(animate())
        started = time.monotonic()
        response = await call("do", steps=["UP"], shot=True)
        assert response["ambient"] > 50
        assert time.monotonic() - started < 2.5
        assert (await call("watch", until="still", timeout=1))["happened"] is False
        moving.cancel()


async def test_what_retrying_cannot_fix_fails_at_once(daemon, console):
    console.passcode = True
    async with running(daemon):
        assert "passcode" in (await call("do"))["error"]
        assert console.sessions == 1


async def test_a_failed_login_is_explained_and_not_retried(daemon, console, monkeypatch):
    monkeypatch.setattr("ps4_console_mcp.remoteplay.session.LOGIN_FAILED_GRACE", 0.1)
    console.login_state = 2
    async with running(daemon):
        assert "choose the user" in (await call("do"))["error"]
        assert console.sessions == 1


async def test_a_passing_failure_is_tried_again(daemon, console, monkeypatch):
    monkeypatch.setattr("ps4_console_mcp.remoteplay.stream.HANDSHAKE_TIMEOUT", 0.3)
    console.mute_streams = 1
    async with running(daemon):
        assert (await call("do"))["ok"]
        assert console.sessions == 2


async def test_reconnects_after_the_console_hangs_up(daemon, console):
    async with running(daemon):
        await call("do")
        console.hang_up()
        await until(lambda: not daemon.console.ready)
        assert (await call("do", steps=["UP"]))["ok"]
        assert console.sessions == 2


async def test_idle_session_is_closed(daemon, console):
    daemon.idle = 0.2
    async with running(daemon):
        await call("do")
        await until(lambda: console.disconnects == 1)
        assert (await call("status"))["session"] == "closed"


async def test_unused_daemon_leaves(daemon):
    daemon.idle, daemon.exit_after = 0.05, 0.1
    await asyncio.wait_for(daemon.serve(), 5)
    assert not config.socket_path().exists()


async def test_release_and_rest_mode(daemon, console):
    async with running(daemon):
        assert (await call("release"))["was_open"] is False
        await call("do")
        assert (await call("release"))["was_open"] is True
        assert (await call("rest_mode"))["confirmed"] is True
        assert console.standby


async def test_abandoned_request_never_presses(daemon, console):
    """A caller that gave up while queued must not get its buttons pressed later, blind."""
    async with running(daemon) as sock:
        first = asyncio.create_task(call("do", steps=["UP", "wait0.6"]))
        await until(lambda: console.pressed)
        with pytest.raises(protocol.DaemonError, match="no answer"):
            await protocol._exchange(sock, {"cmd": "do", "steps": ["CROSS"]}, 0.1)
        assert (await first)["ok"]
        await asyncio.sleep(0.3)
        assert console.pressed == ["UP", "-UP"]


async def test_cancelled_hold_lets_the_button_go(daemon, console):
    async with running(daemon) as sock:
        await call("do")
        with pytest.raises(protocol.DaemonError):
            await protocol._exchange(sock, {"cmd": "do", "steps": ["hold:PS:20"]}, 0.2)
        await until(lambda: console.pressed == ["PS", "-PS"])


@pytest.mark.parametrize(
    "request_,error",
    [
        (b"not json", "Expecting value"),
        (b"[1,2]", "JSON object"),
        (b'{"cmd":"rm"}', "unknown cmd"),
        (b'{"cmd":["do"]}', ""),
        (b'{"cmd":"do","steps":["JUMP"]}', "unknown step"),
        (b'{"cmd":"do","steps":["wait60","wait40"]}', "too long"),
        (b'{"cmd":"do","gap":99}', "gap"),
        (b'{"cmd":"do","settle":"1"}', "settle"),
        (b'{"cmd":"do","region":[0,0,5,5]}', "region"),
        (b'{"cmd":"watch","until":"never"}', "until"),
        (b'{"cmd":"klog","since":"0"}', "since"),
        (b'{"cmd":"klog","max_lines":0}', "max_lines"),
        (b'{"cmd":"klog","grep":"("}', "bad grep"),
        (b'{"cmd":"klog_wait"}', "grep"),
        (b'{"cmd":"klog","grep":"' + b"a" * 201 + b'"}', "regex of 1 to"),
        (b'{"cmd":"do","steps":"' + b"a" * MAX_REQUEST + b'"}', ""),
    ],
)
async def test_bad_requests_are_refused(daemon, console, request_, error):
    async with running(daemon) as sock:
        response = await raw(sock, request_ + b"\n")
        assert response["ok"] is False and error in response["error"]
        assert (await call("status"))["ok"]
    assert console.sessions == 0


async def test_socket_is_private_even_in_a_loose_dir(daemon):
    sock = config.socket_path()
    sock.parent.mkdir(parents=True)
    sock.parent.chmod(0o777)
    async with running(daemon):
        assert (mode(sock), mode(sock.parent)) == (0o600, 0o700)


async def test_second_daemon_does_not_steal_the_socket(daemon):
    async with running(daemon):
        with pytest.raises(RuntimeError, match="already running"):
            await Daemon(daemon.console).serve()
        assert (await call("status"))["ok"]


async def test_dead_socket_is_replaced(daemon):
    sock = config.socket_path()
    sock.parent.mkdir(parents=True)
    sock.touch()
    task = asyncio.create_task(daemon.serve())
    await asyncio.sleep(0.2)
    assert (await call("status"))["ok"]
    await call("stop")
    await asyncio.wait_for(task, 5)


async def test_outdated_daemon_makes_room_for_the_new_one(daemon):
    async with running(daemon) as sock:
        response = await raw(sock, b'{"cmd":"status","version":"999.0"}\n')
        assert response["outdated"] is True
        await until(lambda: not sock.exists())


async def test_daemon_stays_for_older_and_odd_callers(daemon):
    async with running(daemon) as sock:
        for version in (b'"0.0.1"', b'"x"', b"null", b"[]"):
            assert (await raw(sock, b'{"cmd":"status","version":' + version + b"}\n"))["ok"]


async def test_busy_daemon_finishes_before_giving_way(daemon, console):
    async with running(daemon) as sock:
        working = asyncio.create_task(call("do", steps=["UP", "wait0.4"]))
        await until(lambda: console.pressed)
        assert (await raw(sock, b'{"cmd":"status","version":"999.0"}\n'))["ok"]
        assert (await working)["ok"]


async def test_klog_is_served_and_waited_for(daemon):
    async with running(daemon):
        daemon.klog.add("before")
        mark = (await call("klog_mark"))["next"]
        waiting = asyncio.create_task(call("klog_wait", grep="ready$", timeout=5))
        await asyncio.sleep(0.2)
        daemon.klog.add("[app] ready")
        assert (await waiting)["lines"] == [f"{mark} [app] ready"]
        assert (await call("klog", since=mark, grep="app"))["next"] == mark + 1
        assert (await call("klog_wait", grep="never", timeout=1))["found"] is False


async def test_unpaired_console_says_what_to_do(daemon):
    config.registration_path().unlink()
    async with running(daemon):
        assert "setup" in (await call("do"))["error"]


async def test_no_daemon_and_no_autostart():
    with pytest.raises(protocol.DaemonError, match="not running"):
        await call("status")
