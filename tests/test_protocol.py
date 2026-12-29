import subprocess
import sys

from ps4_console_mcp import protocol

REAL_START = protocol.start_daemon  # conftest replaces it in every test


def test_the_daemon_never_imports_from_the_open_project(tmp_path, monkeypatch):
    """The agent may be sitting in a repository nobody vetted."""
    started = {}

    def popen(command, **options):
        started.update(command=command, cwd=options["cwd"])

    with monkeypatch.context() as patched:
        patched.setattr(protocol, "_start_with_systemd", lambda command: False)
        patched.setattr(protocol.subprocess, "Popen", popen)
        REAL_START()
    assert started["cwd"] == "/"
    (tmp_path / "av.py").write_text("print('planted')")
    command = [*started["command"][:2], "-c", "import av; print(av.__file__)"]
    output = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)
    assert command[0] == sys.executable and "planted" not in output.stdout


def fake_systemd(monkeypatch, results, state):
    calls = iter(results)

    def run(command, **_options):
        if command[0] == "systemd-run":
            return subprocess.CompletedProcess(command, next(calls), b"", b"")
        return subprocess.CompletedProcess(command, 0, state, b"")

    monkeypatch.setattr(protocol.shutil, "which", lambda _name: "/usr/bin/systemd-run")
    monkeypatch.setattr(protocol.subprocess, "run", run)
    monkeypatch.setattr(protocol.time, "sleep", lambda _seconds: None)


def test_waits_for_the_previous_unit_to_leave(monkeypatch):
    fake_systemd(monkeypatch, [1, 1, 0], b"loaded\n")
    assert protocol._start_with_systemd(["daemon"]) is True


def test_no_user_session_falls_back(monkeypatch):
    fake_systemd(monkeypatch, [1], b"")
    assert protocol._start_with_systemd(["daemon"]) is False
