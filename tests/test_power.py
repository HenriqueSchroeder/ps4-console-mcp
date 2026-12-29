import asyncio

import pytest
from conftest import KEYS

from ps4_console_mcp import config, server
from ps4_console_mcp.remoteplay import power
from ps4_console_mcp.remoteplay.errors import RemotePlayError
from ps4_console_mcp.remoteplay.register import Registration

WAKEABLE = Registration(b"1a2b3c4d".hex(), KEYS.rp_key)


class Sleeper(asyncio.DatagramProtocol):
    """Port 987 of a console in rest mode, which wakes at the second request."""

    def __init__(self):
        self.wakes = []
        self.mute = False

    def connection_made(self, transport):
        self.transport = transport

    @property
    def awake(self):
        return len(self.wakes) >= 2

    def datagram_received(self, data, addr):
        if data.startswith(b"WAKEUP"):
            self.wakes.append(data)
        elif not self.mute:
            state = b"200 Ok" if self.awake else b"620 Server Standby"
            self.transport.sendto(b"HTTP/1.1 " + state + b"\nhost-type:PS4\n", addr)


@pytest.fixture
async def sleeper(monkeypatch):
    loop = asyncio.get_running_loop()
    transport, fake = await loop.create_datagram_endpoint(Sleeper, local_addr=("127.0.0.1", 0))
    port = transport.get_extra_info("sockname")[1]
    state, wake = power.power_state, power.send_wake
    monkeypatch.setattr(power, "power_state", lambda host: state(host, port))
    monkeypatch.setattr(power, "send_wake", lambda host, keys: wake(host, keys, port))
    monkeypatch.setattr(server, "WAKE_EVERY", 0.01)
    config.save_host("127.0.0.1")
    WAKEABLE.save(config.registration_path())
    yield fake
    transport.close()


def ports(monkeypatch, is_open):
    async def port_open(_host, _port):
        return is_open()

    monkeypatch.setattr(server, "port_open", port_open)


def test_the_credential_is_the_key_as_a_number():
    lines = power.wake_message(WAKEABLE).decode().splitlines()
    assert lines[0] == "WAKEUP * HTTP/1.1"
    assert f"user-credential:{0x1A2B3C4D}" in lines
    with pytest.raises(RemotePlayError, match="pair again"):
        power.wake_message(Registration("ff", KEYS.rp_key))


async def test_wake_insists_until_the_console_is_on(sleeper, monkeypatch):
    ports(monkeypatch, lambda: True)  # an open port alone does not mean awake
    assert await server.wake() == "the console is on"
    assert len(sleeper.wakes) == 2


async def test_wake_works_when_discovery_is_silent(sleeper, monkeypatch):
    sleeper.mute = True
    monkeypatch.setattr(power, "power_state", lambda host: asyncio.sleep(0))
    ports(monkeypatch, lambda: sleeper.awake)
    assert await server.wake() == "the console is on"


async def test_wake_leaves_a_console_that_is_on_alone(sleeper, monkeypatch):
    sleeper.wakes = [b"", b""]
    ports(monkeypatch, lambda: True)
    assert "already on" in await server.wake()
    assert len(sleeper.wakes) == 2


async def test_wake_gives_up_and_checks_its_input(sleeper, monkeypatch):
    ports(monkeypatch, lambda: False)
    with pytest.raises(server.ToolError, match=r"5\.\.90"):
        await server.wake(timeout=0)
    with pytest.raises(server.ToolError, match="did not wake"):
        await server.wake(timeout=5)


async def test_find_searches_only_the_private_network(monkeypatch):
    asked = []

    async def port_open(host, port):
        asked.append((host, port))
        return host == "10.1.2.9"

    monkeypatch.setattr(server, "port_open", port_open)
    assert await server.find_consoles("10.1.2.3") == ["10.1.2.9"]
    assert len(asked) == 254 and {port for _, port in asked} == {9295}
    for bad in ("8.8.8.8", "ps4.local", "::1"):
        with pytest.raises(ValueError):
            await server.find_consoles(bad)
    assert len(asked) == 254
