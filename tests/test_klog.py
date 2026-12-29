import asyncio
import socket
import time

import pytest
from conftest import until

from ps4_console_mcp import klog as klog_mod
from ps4_console_mcp.klog import MAX_LINE, KlogBuffer, KlogReader


def test_since_filters_and_reports_gaps():
    buf = KlogBuffer(capacity=3)
    for text in ["a1", "b2", "a3", "a4"]:
        buf.add(text)
    out = buf.since(1, None, 10)
    assert out["lines"] == ["2 b2", "3 a3", "4 a4"]
    assert out["gap"] is True and out["next"] == 5
    assert buf.since(3, "^a", 10)["lines"] == ["3 a3", "4 a4"]
    assert buf.since(5, None, 10) == {"lines": [], "next": 5, "gap": False, "truncated": False}


def test_a_runaway_regex_is_cut(monkeypatch):
    monkeypatch.setattr(klog_mod, "GREP_BUDGET", 0.2)
    buf = KlogBuffer()
    buf.add("a" * 40 + "!")
    started = time.monotonic()
    with pytest.raises(ValueError, match="too slow"):
        buf.since(0, "(a|a)+$", 10)
    assert time.monotonic() - started < 2


def test_an_empty_buffer_has_no_gap():
    assert KlogBuffer().since(0, None, 10)["gap"] is False


def test_max_lines_keeps_the_newest():
    buf = KlogBuffer()
    for i in range(10):
        buf.add(f"l{i}")
    out = buf.since(0, None, 3)
    assert out["lines"] == ["8 l7", "9 l8", "10 l9"] and out["truncated"] is True


def test_long_lines_are_cut():
    buf = KlogBuffer()
    buf.add("x" * (MAX_LINE * 2))
    assert len(buf.lines[0].text) == MAX_LINE


async def test_reader_collects_lines_and_reconnects(monkeypatch):
    sessions = []
    keepalive = []
    monkeypatch.setattr(klog_mod, "enable_keepalive", keepalive.append)

    async def serve(reader, writer):
        sessions.append(writer)
        writer.write(f"hello {len(sessions)}\r\n".encode() + b"\xff bad utf8\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    buf = KlogBuffer()
    stopping = asyncio.Event()
    reader = KlogReader("127.0.0.1", buf, port=port, retry=0.05)
    task = asyncio.create_task(reader.run(stopping))
    for _ in range(100):
        if len(sessions) >= 2:
            break
        await asyncio.sleep(0.02)
    stopping.set()
    await asyncio.wait_for(task, 5)
    server.close()
    texts = [line.text for line in buf.lines]
    assert texts[:3] == ["hello 1", "\ufffd bad utf8", "hello 2"]
    assert len(keepalive) >= 2 and all(hasattr(s, "setsockopt") for s in keepalive)


async def test_reader_stops_while_waiting_for_lines():
    async def serve(reader, writer):
        await asyncio.sleep(10)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    stopping = asyncio.Event()
    reader = KlogReader("127.0.0.1", KlogBuffer(), port=port)
    task = asyncio.create_task(reader.run(stopping))
    for _ in range(100):
        if reader.connected:
            break
        await asyncio.sleep(0.02)
    assert reader.connected
    stopping.set()
    await asyncio.wait_for(task, 2)
    assert not reader.connected
    server.close()


def test_keepalive_detects_a_dead_console():
    """A console that crashes or loses power sends no FIN: only keepalive notices."""
    server = socket.create_server(("127.0.0.1", 0))
    client = socket.create_connection(server.getsockname())
    try:
        klog_mod.enable_keepalive(client)
        assert client.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) == 1
        assert client.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE) == 10
        assert client.getsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT) == 3
    finally:
        client.close()
        server.close()


async def test_a_console_that_fell_asleep_is_not_connected():
    async def silent(reader, _writer):
        await reader.read()

    listener = await asyncio.start_server(silent, "127.0.0.1", 0)
    port = listener.sockets[0].getsockname()[1]
    reader = KlogReader("127.0.0.1", KlogBuffer(), port, retry=60)
    stopping = asyncio.Event()
    task = asyncio.create_task(reader.run(stopping))
    await until(lambda: reader.connected)
    reader.drop()
    assert not reader.connected
    await until(lambda: reader._writer is None)
    reader.drop()
    stopping.set()
    await asyncio.wait_for(task, 2)
    listener.close()
