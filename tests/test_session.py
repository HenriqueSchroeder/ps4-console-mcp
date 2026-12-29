import asyncio
import threading

import pytest
from conftest import until
from fake_console import PIN, REGIST_KEY, RP_KEY

from ps4_console_mcp.remoteplay import takion
from ps4_console_mcp.remoteplay.errors import Refused, RemotePlayError
from ps4_console_mcp.remoteplay.register import Registration, register
from ps4_console_mcp.remoteplay.session import Session

KEYS = Registration(REGIST_KEY, RP_KEY)


def session_for(console, keys=KEYS) -> Session:
    return Session("127.0.0.1", keys, console.port, console.stream_port, console.probe_port)


@pytest.fixture
async def session(console):
    session = session_for(console)
    await session.open()
    yield session
    session.close()


async def test_pairing_returns_the_keys(console):
    assert await register("127.0.0.1", PIN, port=console.port) == KEYS


async def test_wrong_pin_is_explained(console):
    with pytest.raises(RemotePlayError, match="PIN"):
        await register("127.0.0.1", "11112222", port=console.port)


async def test_pairing_screen_closed(console):
    console.pairing = False
    with pytest.raises(RemotePlayError, match="Add Device"):
        await register("127.0.0.1", PIN, port=console.port)


async def test_the_screen_arrives(session):
    frame = await session.next_frame(5)
    red, green, blue = frame.image.to_image().getpixel((1000, 600))
    assert red < 20 and 25 < green < 55 and 140 < blue < 180


async def test_buttons_and_sticks_arrive_in_order(console, session):
    for name in takion.BUTTONS:
        session.stream.button(name, True)
        session.stream.button(name, False)
    session.stream.sticks((0.5, -1.0), (0.0, 1.0))
    await until(lambda: console.sticks)
    assert console.pressed == [x for name in takion.BUTTONS for x in (name, f"-{name}")]
    assert console.sticks == [(16383, -32767, 0, 32767)]


async def test_heartbeats_are_answered(console, session):
    console.ping()
    console.ping()
    await until(lambda: console.heartbeats == 2)


async def test_control_messages_split_by_tcp(console):
    console.split_control = True
    session = session_for(console)
    await session.open()
    await until(lambda: console.heartbeats == 1)
    session.close()


@pytest.mark.parametrize("chunk", [takion.INIT, takion.COOKIE, takion.DATA])
async def test_a_lost_handshake_packet_is_sent_again(console, chunk, monkeypatch):
    monkeypatch.setattr("ps4_console_mcp.remoteplay.session.PROBE_TIMEOUT", 0.1)
    console.probe_answers = False
    console.drop_first = {chunk}
    session = session_for(console)
    await session.open()
    assert (await session.next_frame(5)).number
    session.close()


async def test_a_lost_frame_is_asked_again_and_recovers(console):
    console.drop_frames = {10}
    session = session_for(console)
    await session.open()
    await until(lambda: console.corrupt)
    assert console.corrupt[0] == (10, 10)
    await until(lambda: not session.degraded)
    assert session.stream.lost_frames == 1
    session.close()


async def test_a_loss_in_the_first_frame_is_asked_again(console):
    console.drop_frames = {1}
    session = session_for(console)
    await session.open()
    assert (await session.next_frame(3)).number == 1
    session.close()


async def test_losses_close_together_all_recover(console):
    console.drop_frames = {10, 12}
    session = session_for(console)
    await session.open()
    await until(lambda: session.stream.lost_frames == 2)
    await until(lambda: not session.degraded, timeout=2)
    session.close()


async def test_a_crashed_console_ends_the_session(console, monkeypatch):
    monkeypatch.setattr("ps4_console_mcp.remoteplay.session.SILENCE_TIMEOUT", 0.6)
    session = session_for(console)
    await session.open()
    await asyncio.sleep(1)
    assert session.ready
    console.frozen = True
    await until(lambda: not session.ready, timeout=3)
    assert "went silent" in session.end_reason


async def test_hanging_up_while_opening_leaves_nothing_behind(console):
    console.hang_up_on_probe = True
    before = threading.active_count()
    session = session_for(console)
    with pytest.raises(RemotePlayError, match="closed the session"):
        await session.open()
    assert session._stream is None and session._decoder is None
    assert threading.active_count() == before


async def test_video_survives_the_wrap_of_the_keystream_position(console):
    console.start_position = 2**32 - 30_000
    session = session_for(console)
    await session.open()
    first = await session.next_frame(3)
    assert console.position < 2**32
    for shade in range(100):  # new pictures make bigger frames
        console.color = (shade * 2, 255 - shade * 2, 90)
        await asyncio.sleep(0.02)
        if console.position > 2**32 + 5000:
            break
    assert console.position > 2**32 + 5000
    console.color = (250, 0, 0)
    await asyncio.sleep(0.4)
    assert session.frame.number > first.number
    red, green, _ = session.frame.image.to_image().getpixel((1000, 600))
    assert red > 200 and green < 60
    session.close()


async def test_probe_measures_the_network(console, session):
    assert console.spec["network"]["mtu"] == console.mtu
    assert console.spec["network"]["rtt"] >= 1


async def test_console_in_use(console):
    console.in_use = 1
    with pytest.raises(RemotePlayError, match="another Remote Play client"):
        await session_for(console).open()


async def test_unknown_keys(console):
    with pytest.raises(Refused, match="account id"):
        await session_for(console, Registration("ff" * 8, RP_KEY)).open()
    with pytest.raises(RemotePlayError, match="refused"):
        await session_for(console, Registration(REGIST_KEY, "ff" * 16)).open()


async def test_user_with_passcode(console):
    console.passcode = True
    with pytest.raises(Refused, match="passcode"):
        await session_for(console).open()


async def test_console_hanging_up_ends_the_session(console, session):
    await session.next_frame(5)
    console.hang_up()
    await until(lambda: not session.ready)
    with pytest.raises(RemotePlayError, match="closed the session"):
        await session.next_frame(1)
    with pytest.raises(RemotePlayError):
        session.stream  # noqa: B018


async def test_standby_waits_for_the_console(console, session):
    assert await session.standby() is True
    assert console.standby and not session.ready


async def test_close_says_goodbye_once(console, session):
    session.close()
    session.close()
    await until(lambda: console.disconnects)
    await asyncio.sleep(0.05)
    assert console.disconnects == 1
