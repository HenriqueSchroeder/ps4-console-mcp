import os

import pytest

from ps4_console_mcp import ftp

PKG = b"\x7fCNT" + b"\0" * 4096
HOST = "127.0.0.1"


def test_tail_of_a_file(ftp_console):
    root, port = ftp_console
    (root / "data/app.log").write_text("".join(f"line {i}\n" for i in range(10)))
    assert ftp.read_file(HOST, "/data/app.log", 3, port) == "line 7\nline 8\nline 9"


def test_huge_file_keeps_its_end(ftp_console, monkeypatch):
    monkeypatch.setattr(ftp, "MAX_TAIL_BYTES", 1000)
    root, port = ftp_console
    (root / "data/app.log").write_text("x" * 200_000 + "\nend")
    assert ftp.read_file(HOST, "/data/app.log", 1, port) == "end"


def test_binary_and_missing_files(ftp_console):
    root, port = ftp_console
    (root / "data/app.bin").write_bytes(b"\0\1\2")
    with pytest.raises(ValueError, match="not a text file"):
        ftp.read_file(HOST, "/data/app.bin", 1, port)
    with pytest.raises(ftp.FtpError, match="550"):
        ftp.read_file(HOST, "/data/none", 1, port)


def test_listing(ftp_console):
    root, port = ftp_console
    (root / "data/pkg").mkdir()
    (root / "data/pkg/a.pkg").touch()
    assert [line.split()[-1] for line in ftp.list_files(HOST, "/data/pkg", port)] == ["a.pkg"]


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/user/home",
        "/data/../user/home/config.dat",
        "//data/../../user",
        "/database",
        "data/app.log",
        "/data/a\r\nDELE /data/b",
        "",
    ],
)
def test_nothing_outside_data_is_read(path):
    with pytest.raises(ValueError):
        ftp.check_remote(path)


def test_allowed_paths_are_normalized():
    assert ftp.check_remote("/data") == "/data"
    assert ftp.check_remote("//data//app/../b.log") == "/data/b.log"


def test_no_server():
    with pytest.raises(ftp.FtpError, match="GoldHEN"):
        ftp.read_file(HOST, "/data/x", 10, port=9)


def test_push_uploads_and_replaces(ftp_console, tmp_path):
    root, port = ftp_console
    pkg = tmp_path / "game.pkg"
    for content in (PKG, PKG + b"v2"):
        pkg.write_bytes(content)
        assert ftp.push_pkg(HOST, str(pkg), port) == {
            "remote": "/data/pkg/game.pkg",
            "size": len(content),
        }
        assert (root / "data/pkg/game.pkg").read_bytes() == content
    assert os.listdir(root / "data/pkg") == ["game.pkg"]


def test_push_refuses_what_is_not_a_pkg(tmp_path):
    script = tmp_path / "evil.pkg"
    script.write_bytes(b"#!/bin/sh\n")
    with pytest.raises(ValueError, match="not a PS4 pkg"):
        ftp.check_pkg(str(script))
    with pytest.raises(ValueError, match="not a file"):
        ftp.check_pkg(str(tmp_path))
    secret = tmp_path / "id_rsa"
    secret.write_text("key")
    link = tmp_path / "game.pkg"
    link.symlink_to(secret)
    with pytest.raises(ValueError, match="rename the pkg"):
        ftp.check_pkg(str(link))


@pytest.mark.parametrize("name", ["a b.pkg", ".hidden.pkg", "x.pkg.exe", "x.pkg\n", "x;rm.pkg"])
def test_push_refuses_unsafe_names(tmp_path, name):
    (tmp_path / name).write_bytes(PKG)
    with pytest.raises(ValueError, match="rename the pkg"):
        ftp.check_pkg(str(tmp_path / name))
