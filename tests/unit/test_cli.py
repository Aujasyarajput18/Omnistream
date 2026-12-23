"""Unit tests for the omnistream command: options, messages, and the first thing people see."""

from __future__ import annotations

import os
import shutil
import socket
import subprocess
import sys
from collections.abc import Iterator

import pytest

from omnistream import __version__
from omnistream.__main__ import StartupError, _banner, _listen, parse_args
from omnistream.config import settings


@pytest.fixture(autouse=True)
def _fixed_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same computer for every test."""
    monkeypatch.setattr(settings, "host", "0.0.0.0")
    monkeypatch.setattr(settings, "port", 8000)
    monkeypatch.setattr(settings, "local_ip", "192.168.1.42")
    monkeypatch.setattr(settings, "public_url", None)
    monkeypatch.setattr(settings, "anyone_can_host", False)
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


class TestOptions:
    def test_nothing_is_public_by_default(self) -> None:
        args = parse_args([])
        assert args.tunnel is False
        assert args.anyone_can_host is False

    @pytest.mark.parametrize(
        ("argv", "message"),
        [
            (["--port", "99999"], "--port must be between 1 and 65535"),
            (["--play", "nope.mp3"], "no such file: nope.mp3"),
        ],
    )
    def test_mistakes_are_explained(
        self, capsys: pytest.CaptureFixture[str], argv: list[str], message: str
    ) -> None:
        with pytest.raises(SystemExit):
            parse_args(argv)
        assert message in capsys.readouterr().err

    @pytest.mark.parametrize("source", ["system", "https://example.com/radio.mp3"])
    def test_play_takes_more_than_files(self, source: str) -> None:
        assert parse_args(["--play", source]).play == source

    def test_settings_that_make_no_sense(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "omnistream", "--version"],
            env={**os.environ, "OMNI_PORT": "abc", "OMNI_CHANNELS": "6"},
            capture_output=True, text=True,
        )
        assert result.returncode == 1
        assert "OMNI_PORT:" in result.stderr
        assert "OMNI_CHANNELS:" in result.stderr
        assert "Traceback" not in result.stderr


class TestPort:
    @pytest.fixture
    def busy_port(self) -> Iterator[int]:
        """A port that another program uses, on localhost only."""
        with socket.socket() as other:
            other.bind(("127.0.0.1", 0))
            other.listen()
            yield other.getsockname()[1]

    @pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
    def test_busy_port_is_explained(self, busy_port: int, host: str) -> None:
        """macOS would let us have the port on 0.0.0.0, and the host would open the wrong page."""
        with pytest.raises(StartupError, match=f"--port {busy_port + 1}"):
            _listen(host, busy_port)

    def test_address_of_another_computer(self) -> None:
        with pytest.raises(StartupError, match="Can't listen on 192.0.2.1"):
            _listen("192.0.2.1", 8000)


class TestBanner:
    def test_says_where_to_go(self) -> None:
        assert _banner().splitlines() == [
            "",
            f"  OmniStream {__version__}",
            "",
            "  On this computer:  http://localhost:8000  (host a room here)",
            "  Everyone else:     http://192.168.1.42:8000",
            "",
            "  Press Ctrl+C to stop.",
        ]

    def test_ipv6_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "local_ip", "2001:db8::5")
        assert "http://[2001:db8::5]:8000" in _banner()

    def test_local_only(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "host", "127.0.0.1")
        assert "Everyone else:     can't connect" in _banner()

    def test_warns_about_a_public_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "public_url", "https://some-words.trycloudflare.com")
        assert "Everyone else:     https://some-words.trycloudflare.com" in _banner()
        assert "works from anywhere, for anyone who has it" in _banner()

    def test_warns_when_anyone_can_host(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(settings, "anyone_can_host", True)
        assert "Any device on this network can host" in _banner()

    def test_missing_ffmpeg(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(shutil, "which", lambda name: None)
        assert "brew install ffmpeg" in _banner()
