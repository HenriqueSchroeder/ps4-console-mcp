"""Command line: `setup` once, then the MCP client runs `mcp`."""

import argparse
import asyncio
import base64
import json
import logging
import sys
from pathlib import Path

from . import __version__, config, protocol, server
from .console import Console
from .daemon import EXIT_AFTER_DEFAULT, IDLE_DEFAULT, Daemon
from .remoteplay.errors import RemotePlayError
from .remoteplay.register import LOCAL_ACCOUNT_ID, Registration, check_account_id, register


def _say(ok: bool, text: str) -> None:
    print(("  ok    " if ok else "  FAIL  ") + text)


async def _daemon(request: dict, autostart: bool = True) -> dict:
    response = await protocol.call(request, autostart=autostart)
    if not response.get("ok"):
        raise RemotePlayError(response.get("error", "the daemon refused the command"))
    return response


async def _save_screen(path: Path) -> None:
    shot = await _daemon({"cmd": "do", "shot": True})
    await asyncio.to_thread(path.write_bytes, base64.b64decode(shot["jpeg"]))
    print(f"Screen saved to {path}")


async def cmd_setup(args) -> None:
    host = args.host or await asyncio.to_thread(
        input, "PS4 address (Settings > Network > View Connection Status): "
    )
    host = config.check_host(host.strip())
    account_id = check_account_id(args.account_id)
    if not await server.port_open(host, 9295):
        sys.exit(
            f"Nothing answers on {host}:9295. Turn the PS4 on and enable Settings > Remote Play "
            "Connection Settings > Enable Remote Play."
        )
    pin = args.pin or await asyncio.to_thread(
        input,
        "PIN (Settings > Remote Play Connection Settings > Add Device; keep it on the screen): ",
    )
    registration = await register(host, pin, account_id)
    registration.save(config.registration_path())
    config.save_host(host)
    print("Paired.")
    await _stop_daemon()
    await _save_screen(Path("ps4-screen.jpg"))
    await _daemon({"cmd": "release"})
    print(f"\nAdd it to Claude Code:\n\n  claude mcp add --scope user ps4 -- {config.NAME} mcp")


async def cmd_doctor(_args) -> None:
    host = config.load_host()
    paired = config.registration_path().exists()
    _say(paired, "paired" if paired else f"not paired: run `{config.NAME} setup`")
    reach = await server.reachability(host)
    _say(reach["remote_play"], "Remote Play (9295)")
    if not any(reach.values()):
        print(f"        off, resting (`{config.NAME} wake`) or moved (`{config.NAME} address`)")
    _say(reach["ftp"], "GoldHEN FTP (2121), for files and pkgs")
    status = await _daemon({"cmd": "status"})
    if not status["klog_connected"]:
        await asyncio.sleep(3)
        status = await _daemon({"cmd": "status"})
    _say(status["klog_connected"], "GoldHEN klog (3232)")
    print(f"\nDaemon logs: {protocol.where_logs_are()}")


async def cmd_address(args) -> None:
    """Routers hand out new addresses; the pairing stays valid."""
    host = args.host
    if not host:
        old = config.load_host()
        try:
            found = await server.find_consoles(old)
        except ValueError:
            sys.exit(f"Cannot search around {old!r}: run `{config.NAME} address <address>`.")
        if len(found) != 1:
            sys.exit(
                "Remote Play answers at: " + ", ".join(found) + ". Choose one: "
                f"`{config.NAME} address <address>`."
                if found
                else "No console found: it is off, resting or on another network."
            )
        host = found[0]
    config.save_host(host)
    await _stop_daemon()
    print(f"The console is now at {host}.")


async def cmd_wake(_args) -> None:
    try:
        print(await server.wake())
    except server.ToolError as error:
        sys.exit(f"error: {error}")


async def cmd_shot(args) -> None:
    await _save_screen(args.file)


async def _stop_daemon() -> bool:
    try:
        await _daemon({"cmd": "stop"}, autostart=False)
    except protocol.DaemonError:
        return False
    for _ in range(50):
        if not config.socket_path().exists():
            break
        await asyncio.sleep(0.1)
    return True


async def cmd_stop(_args) -> None:
    print("Daemon stopped." if await _stop_daemon() else "The daemon was not running.")


async def cmd_import(args) -> None:
    """Keys from a pyremoteplay profile file, so that the console needs no new PIN."""
    users = json.loads(args.file.read_text())
    hosts = [host for user in users.values() for host in user.get("hosts", {}).values()]
    if len(hosts) != 1:
        sys.exit(f"expected one paired console in {args.file}, found {len(hosts)}")
    keys = hosts[0]["data"]
    host = config.check_host(args.host)
    Registration(keys["RegistKey"], keys["RP-Key"]).save(config.registration_path())
    config.save_host(host)
    print("Imported.")


async def cmd_daemon(args) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    await Daemon(Console(config.load_host()), args.idle, args.exit_after).serve()


def main() -> None:
    parser = argparse.ArgumentParser(prog=config.NAME, description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    setup = commands.add_parser("setup", help="pair with the console (once)")
    setup.add_argument("host", nargs="?", help="address of the PS4")
    setup.add_argument("--pin", help="8 digits shown by the PS4")
    setup.add_argument(
        "--account-id",
        default=LOCAL_ACCOUNT_ID,
        help="PSN account id in base64; the default fits GoldHEN's offline accounts",
    )
    setup.set_defaults(run=cmd_setup)

    commands.add_parser("mcp", help="run the MCP server on stdio")
    commands.add_parser("doctor", help="check the connection").set_defaults(run=cmd_doctor)
    shot = commands.add_parser("shot", help="save a screenshot")
    shot.add_argument("file", type=Path, help="JPEG to write")
    shot.set_defaults(run=cmd_shot)
    address = commands.add_parser("address", help="find the console after its address changed")
    address.add_argument("host", nargs="?", help="new address; without it, search the network")
    address.set_defaults(run=cmd_address)
    commands.add_parser("wake", help="wake from rest mode").set_defaults(run=cmd_wake)
    commands.add_parser("stop", help="stop the daemon").set_defaults(run=cmd_stop)
    load = commands.add_parser("import", help="reuse the pairing of a pyremoteplay profile file")
    load.add_argument("host", help="address of the PS4")
    load.add_argument("file", type=Path)
    load.set_defaults(run=cmd_import)
    daemon = commands.add_parser("daemon", help="run the daemon (starts by itself when needed)")
    daemon.add_argument("--idle", type=float, default=IDLE_DEFAULT, metavar="SECONDS")
    daemon.add_argument("--exit-after", type=float, default=EXIT_AFTER_DEFAULT, metavar="SECONDS")
    daemon.set_defaults(run=cmd_daemon)

    args = parser.parse_args()
    if args.command == "mcp":
        server.run()
        return
    try:
        asyncio.run(args.run(args))
    except KeyboardInterrupt:
        sys.exit(130)
    except (
        config.ConfigError,
        protocol.DaemonError,
        RemotePlayError,
        OSError,
        ValueError,
        KeyError,
    ) as error:
        sys.exit(f"error: {error or type(error).__name__}")


if __name__ == "__main__":
    main()
