import asyncio
import contextlib
import os
import shutil
import tempfile
import threading

import pytest
from fake_console import REGIST_KEY, RP_KEY, FakeConsole
from pyftpdlib.authorizers import DummyAuthorizer
from pyftpdlib.handlers import FTPHandler
from pyftpdlib.servers import FTPServer

from ps4_console_mcp import config
from ps4_console_mcp.console import Console
from ps4_console_mcp.daemon import Daemon
from ps4_console_mcp.remoteplay.register import Registration

KEYS = Registration(REGIST_KEY, RP_KEY)
CLOSED_PORT = 9  # discard: refused on localhost


async def until(condition, timeout=5.0):
    async with asyncio.timeout(timeout):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    """Config and socket in private dirs, never the user's real ones. The socket dir is short
    because unix socket paths are limited to 108 bytes."""
    run = tempfile.mkdtemp(prefix="ps4c-")
    monkeypatch.setenv("PS4_CONSOLE_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("PS4_CONSOLE_RUNTIME_DIR", os.path.join(run, "run"))
    monkeypatch.delenv("PS4_HOST", raising=False)

    def no_real_daemon():
        raise AssertionError("tests must not start a real daemon")

    monkeypatch.setattr("ps4_console_mcp.protocol.start_daemon", no_real_daemon)
    monkeypatch.setattr("ps4_console_mcp.console.SETTLE_AFTER_CONNECT", 0)
    monkeypatch.setattr("ps4_console_mcp.console.RETRY_EVERY", 0.05)
    monkeypatch.setattr("ps4_console_mcp.daemon.TEARDOWN_GRACE", 0.05)
    yield
    shutil.rmtree(run, ignore_errors=True)


@pytest.fixture
async def console():
    fake = await FakeConsole().start()
    yield fake
    fake.stop()


@pytest.fixture
def paired():
    config.save_host("127.0.0.1")
    KEYS.save(config.registration_path())


@pytest.fixture
def daemon(console, paired):
    ports = (console.port, console.stream_port, console.probe_port)
    return Daemon(Console("127.0.0.1", ports), klog_port=CLOSED_PORT)


@contextlib.asynccontextmanager
async def running(daemon):
    task = asyncio.create_task(daemon.serve())
    await until(lambda: config.socket_path().exists() or task.done())
    try:
        yield config.socket_path()
    finally:
        daemon.stopping.set()
        await asyncio.wait_for(task, 10)


@pytest.fixture
def ftp_console(tmp_path):
    """Anonymous writable FTP like GoldHEN's, rooted at a fake console disk."""
    root = tmp_path / "console"
    (root / "data").mkdir(parents=True)
    (root / "user").mkdir()
    authorizer = DummyAuthorizer()
    authorizer.add_anonymous(str(root), perm="elradfmw")
    handler = type("Handler", (FTPHandler,), {"authorizer": authorizer})
    server = FTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"timeout": 0.05}, daemon=True)
    thread.start()
    yield root, server.address[1]
    server.close_all()
    thread.join(2)
