import pytest
from conftest import running
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError

from ps4_console_mcp import ftp, ps4debug, server


async def test_tools_and_their_hints():
    tools = {tool.name: tool.annotations for tool in await server.mcp.list_tools()}
    reading = {name for name, hints in tools.items() if hints.read_only_hint}
    assert reading == {
        "status",
        "wait_console",
        "crash_report",
        "list_apps",
        "screenshot",
        "wait_screen",
        "klog",
        "klog_mark",
        "klog_wait",
        "list_files",
        "read_file",
        "debug_wait",
        "debug_state",
        "debug_print",
    }
    assert {name for name, hints in tools.items() if hints.destructive_hint} == {
        "press",
        "rest_mode",
        "push_pkg",
        "debug_load",
        "debug_attach",
        "debug_break",
        "debug_watch",
        "debug_continue",
        "debug_step",
        "debug_pause",
    }
    assert {name for name, hints in tools.items() if hints.idempotent_hint} == {
        "wake",
        "release",
        "debug_detach",
    }
    assert set(server.DEBUG_TOOLS) == {n for n in tools if n.startswith("debug_")} - {"debug_load"}


async def test_prompts():
    assert {prompt.name for prompt in await server.mcp.list_prompts()} == {
        "diagnose",
        "install_pkg",
        "test_app",
    }


async def test_a_visit_to_the_console(daemon, console):
    async with running(daemon):
        assert isinstance(await server.screenshot(), Image)
        text, picture = await server.press(["CROSS"], gap=0)
        assert text.startswith("sent 1 input(s); changed ") and picture.data[:2] == b"\xff\xd8"
        assert await server.press(["UP"], screenshot=False) == ["sent 1 input(s)"]
        text, _ = await server.wait_screen("change", timeout=1)
        assert text == "change: did not happen in 1 s"
        assert await server.release() == "session closed"
        assert await server.release() == "no session was open"


async def test_errors_reach_the_model(daemon):
    async with running(daemon):
        with pytest.raises(ToolError, match="unknown step"):
            await server.press(["JUMP"])
    with pytest.raises(ToolError, match="only /data"):
        await server.read_file("/user/home/config.dat")


async def test_status_tells_what_to_do(daemon, monkeypatch):
    monkeypatch.setattr(ftp, "PORT", 9)

    async def closed(host, port):
        return False

    monkeypatch.setattr(server, "port_open", closed)
    monkeypatch.setattr(server, "port_refused", closed)
    async with running(daemon):
        result = await server.status()
    assert result["paired"] and result["console"] == "unreachable"
    (hint,) = result["hints"]
    assert all(word in hint for word in ("`wake`", "address`", "turn it on"))


async def test_status_warns_about_the_open_debugger(daemon, monkeypatch):
    loaded = False

    async def port_open(host, port):
        return port == ftp.PORT or port == ps4debug.PORT and loaded

    monkeypatch.setattr(server, "port_open", port_open)
    async with running(daemon):
        found = await server.status()
        assert "debug_load" in found["available"] and "debug_attach" not in found["available"]
        loaded = True
        found = await server.status()
    assert "debug_load" not in found["available"] and "debug_attach" in found["available"]
    assert any("no password" in hint for hint in found["hints"])


async def test_status_sees_the_debugger_without_ftp_and_klog(daemon, monkeypatch):
    async def port_open(host, port):
        return port in (9295, ps4debug.PORT)

    monkeypatch.setattr(server, "port_open", port_open)
    async with running(daemon):
        found = await server.status()
    assert found["jailbreak"] == "not detected" and "debug_attach" in found["available"]
    assert any("no password" in hint for hint in found["hints"])


async def test_unconfigured():
    with pytest.raises(ToolError, match="setup"):
        await server.status()
