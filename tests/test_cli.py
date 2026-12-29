import asyncio
import json
import sys

import pytest
from conftest import KEYS, until
from fake_console import PIN

from ps4_console_mcp import cli, config
from ps4_console_mcp.remoteplay.register import Registration, check_account_id, check_pin, register


async def run(monkeypatch, *argv):
    monkeypatch.setattr(sys, "argv", ["ps4-console-mcp", *map(str, argv)])
    await asyncio.to_thread(cli.main)


async def test_setup_pairs_and_shows_the_screen(console, monkeypatch, capsys):
    ports = iter([True])

    async def port_open(host, port):
        return next(ports)

    async def pair(host, pin, account_id):
        return await register(host, pin, account_id, port=console.port)

    async def save_screen(path):
        assert Registration.load(config.registration_path()) == KEYS

    async def daemon_call(request, autostart=True):
        return {"ok": True}

    monkeypatch.setattr(cli.server, "port_open", port_open)
    monkeypatch.setattr(cli, "register", pair)
    monkeypatch.setattr(cli, "_save_screen", save_screen)
    monkeypatch.setattr(cli, "_daemon", daemon_call)
    await run(monkeypatch, "setup", "127.0.0.1", "--pin", PIN)
    assert config.load_host() == "127.0.0.1"
    assert config.registration_path().stat().st_mode & 0o777 == 0o600
    out = capsys.readouterr().out
    assert "claude mcp add --scope user ps4 -- ps4-console-mcp mcp" in out
    assert KEYS.rp_key not in out and KEYS.regist_key not in out


async def test_import_from_pyremoteplay(tmp_path, monkeypatch):
    host = {"type": "PS4", "data": {"RegistKey": KEYS.regist_key, "RP-Key": KEYS.rp_key}}
    file = tmp_path / "profiles.json"
    file.write_text(json.dumps({"someone": {"id": "x", "hosts": {"001122334455": host}}}))
    await run(monkeypatch, "import", "192.0.2.10", file)
    assert Registration.load(config.registration_path()) == KEYS
    assert config.load_host() == "192.0.2.10"


async def test_stop_tells_whether_it_stopped_something(daemon, monkeypatch, capsys):
    task = asyncio.create_task(daemon.serve())
    await until(lambda: config.socket_path().exists())
    await run(monkeypatch, "stop")
    await asyncio.wait_for(task, 5)
    await run(monkeypatch, "stop")
    assert capsys.readouterr().out == "Daemon stopped.\nThe daemon was not running.\n"


async def test_errors_are_one_line(monkeypatch):
    with pytest.raises(SystemExit, match="error: no console configured"):
        await run(monkeypatch, "doctor")
    with pytest.raises(SystemExit, match="error: not an address"):
        await run(monkeypatch, "setup", "-x; rm".replace("-x", "x"), "--pin", PIN)


def test_input_checks():
    assert check_pin("1234 5678") == 12345678
    for pin in ("1234567", "abcdefgh", "١٢٣٤٥٦٧٨"):
        with pytest.raises(ValueError):
            check_pin(pin)
    for account in ("", "abc", "x\r\nHeader: y"):
        with pytest.raises(ValueError):
            check_account_id(account)


def test_keys_do_not_show_up_in_logs():
    assert KEYS.rp_key not in repr(KEYS) and KEYS.regist_key not in f"{KEYS}"


@pytest.mark.parametrize("host", ["", "-oProxy", "a b", "1.2.3.4; rm", "a/b", None, 5])
def test_bad_hosts(host):
    with pytest.raises(config.ConfigError):
        config.check_host(host)


async def test_address_finds_the_console_that_moved(paired, monkeypatch, capsys):
    found = ["10.0.0.7"]

    async def find(_near):
        return found

    monkeypatch.setattr(cli.server, "find_consoles", find)
    await run(monkeypatch, "address")
    assert config.load_host() == "10.0.0.7"
    for found[:], message in (([], "No console"), (["10.0.0.8", "10.0.0.9"], "Choose one")):
        with pytest.raises(SystemExit, match=message):
            await run(monkeypatch, "address")
        assert config.load_host() == "10.0.0.7"
