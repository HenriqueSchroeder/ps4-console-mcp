import pytest
from conftest import running
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError

from ps4_console_mcp import ftp, server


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
    }
    assert {name for name, hints in tools.items() if hints.destructive_hint} == {
        "press",
        "rest_mode",
        "push_pkg",
    }
    assert tools.keys() - reading == {"press", "rest_mode", "wake", "push_pkg", "release"}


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


async def test_unconfigured():
    with pytest.raises(ToolError, match="setup"):
        await server.status()
