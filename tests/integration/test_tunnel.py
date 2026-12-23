"""Sharing over the internet, with a stand-in for cloudflared."""

from __future__ import annotations

import os
import signal
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.conftest import Server

pytestmark = pytest.mark.skipif(os.name != "posix", reason="the stand-in is a shell script")

URL = "https://some-words.trycloudflare.com"


@pytest.fixture
def cloudflared(tmp_path: Path) -> dict[str, str]:
    """Settings that make OmniStream find the stand-in first. It leaves its process id."""
    program = tmp_path / "cloudflared"
    program.write_text(
        f'#!/bin/sh\necho $$ > "{tmp_path}/pid"\necho "INF |  {URL}  |" >&2\nexec sleep 60\n'
    )
    program.chmod(0o755)
    return {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}


def is_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_nothing_is_public_unless_asked(
    start_server: Callable[..., Server], cloudflared: dict[str, str], tmp_path: Path
) -> None:
    server = start_server(**cloudflared)
    assert server.get("/api/client-info").json()["share_url"].startswith("http://")
    assert not (tmp_path / "pid").exists()


def test_the_public_address_goes_away_with_omnistream(
    start_server: Callable[..., Server], cloudflared: dict[str, str], tmp_path: Path
) -> None:
    server = start_server("--tunnel", **cloudflared)
    assert server.get("/api/client-info").json()["share_url"] == URL
    assert URL in server.log.read_text(encoding="utf-8")
    pid = int((tmp_path / "pid").read_text())
    assert is_running(pid)

    server.process.send_signal(signal.SIGINT)
    server.process.wait(5)
    for _ in range(20):
        if not is_running(pid):
            return
        time.sleep(0.1)
    raise AssertionError("cloudflared is still running, so the address still works")
