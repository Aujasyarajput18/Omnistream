"""Shared helpers: a real OmniStream, started the way people start it."""

from __future__ import annotations

import json
import math
import os
import shutil
import socket
import struct
import subprocess
import sys
import time
import wave
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import ClientConnection, connect

from omnistream.core.packet import HEADER_SIZE

# Every connection in these tests comes from this computer, and OmniStream trusts
# those. This header makes it treat one as coming from somebody's phone.
PHONE = {"X-Forwarded-For": "192.168.1.50"}

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs FFmpeg")


_connections: list[Any] = []


@pytest.fixture(autouse=True)
def _hang_up() -> Iterator[None]:
    """Close the connections a test opened."""
    yield
    while _connections:
        _connections.pop().__exit__(None, None, None)


class Listener:
    """A connection like the one a phone's page makes."""

    def __init__(self, url: str, **options: Any) -> None:
        connection = connect(url, **options)
        self.ws: ClientConnection = connection.__enter__()
        _connections.append(connection)
        self.closed = False
        self.audio: list[bytes] = []
        self.events: list[dict[str, Any]] = []
        self.order: list[str] = []  # event types and "audio", as they arrived

    def listen(self, seconds: float = 0.5, until: str | None = None) -> Listener:
        """Collect what the server sends for a while, or until an event (or "audio")."""
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0:
            try:
                message = self.ws.recv(timeout=left)
            except TimeoutError:
                break
            except ConnectionClosed:
                self.closed = True
                break
            if isinstance(message, bytes):
                self.audio.append(message)
                kind = "audio"
            else:
                event = json.loads(message)
                self.events.append(event)
                kind = event["type"]
            self.order.append(kind)
            if kind == until:
                return self
        assert until is None, f"no {until!r} within {seconds} s, only {set(self.order)}"
        return self

    def event(self, kind: str) -> dict[str, Any]:
        return next(e for e in reversed(self.events) if e["type"] == kind)

    def timestamps_ms(self) -> list[float]:
        """When each audio packet should be heard."""
        return [struct.unpack(">Q", packet[4:12])[0] / 1000 for packet in self.audio]

    def pitch_hz(self) -> float:
        """The pitch of what arrived, if it's a plain beep."""
        sound = b"".join(packet[HEADER_SIZE:] for packet in self.audio)
        left = [sample for sample, _ in struct.iter_unpack("<hh", sound)]
        crossings = sum((a < 0) != (b < 0) for a, b in zip(left, left[1:], strict=False))
        return crossings / 2 / (len(left) / 48000)

    def forget(self) -> Listener:
        self.audio, self.events, self.order = [], [], []
        return self


class Server:
    """A running ``omnistream`` command."""

    def __init__(self, home: Path, *args: str, **env: str) -> None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port: int = s.getsockname()[1]
        self.home = home
        self.log = home / "omnistream.log"
        # Files it creates go into the test's own folder.
        own_home = {name: str(home) for name in ("HOME", "XDG_CACHE_HOME", "LOCALAPPDATA")}
        with self.log.open("w") as log:
            self.process = subprocess.Popen(
                [sys.executable, "-m", "omnistream",
                 "--host", "127.0.0.1", "--port", str(self.port), *args],
                env={**os.environ, **own_home, "PYTHONUTF8": "1", **env},
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=home,
            )
        self.http = httpx.Client(base_url=f"http://127.0.0.1:{self.port}", timeout=20)
        for _ in range(200):
            assert self.process.poll() is None, self.log.read_text(encoding="utf-8")
            try:
                self.http.get("/api/health")
                return
            except httpx.TransportError:
                time.sleep(0.1)
        raise AssertionError("OmniStream didn't start")

    def get(
        self, path: str, headers: dict[str, str] | None = None, **params: Any
    ) -> httpx.Response:
        return self.http.get(path, params=params, headers=headers)

    def post(
        self, path: str, headers: dict[str, str] | None = None, **params: Any
    ) -> httpx.Response:
        return self.http.post(path, params=params, headers=headers)

    def create_room(self, visibility: str) -> dict[str, Any]:
        response = self.post("/api/rooms/create", host_name="Maya", visibility=visibility)
        assert response.status_code == 200, response.text
        room: dict[str, Any] = response.json()
        return room

    def join(self, room: dict[str, Any], name: str = "Sam", **params: Any) -> dict[str, Any]:
        response = self.post(
            "/api/rooms/join", PHONE, room_code=room["room_code"], display_name=name, **params
        )
        assert response.status_code == 200, response.text
        joined: dict[str, Any] = response.json()
        return joined

    def approve(self, room: dict[str, Any], user_id: str) -> None:
        response = self.post(
            "/api/rooms/approve", room_code=room["room_code"], user_id=user_id,
            host_secret=room["host_secret"],
        )
        assert response.status_code == 200, response.text

    def close_room(self, room: dict[str, Any]) -> None:
        response = self.post(
            "/api/rooms/close", room_code=room["room_code"], host_secret=room["host_secret"]
        )
        assert response.status_code == 200, response.text

    def connect(self, user_id: str | None = None, origin: str | None = None) -> Listener:
        query = f"?user_id={user_id}" if user_id else ""
        return Listener(
            f"ws://127.0.0.1:{self.port}/ws/audio{query}",
            origin=origin, additional_headers=PHONE, close_timeout=1,
        )

    def close(self) -> None:
        self.http.close()
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()


@pytest.fixture(scope="module")
def start_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Callable[..., Server]]:
    """Start as many servers as a test needs. They stop by themselves."""
    servers: list[Server] = []

    def start(*args: str, **env: str) -> Server:
        servers.append(Server(tmp_path_factory.mktemp("home"), *args, **env))
        return servers[-1]

    yield start
    for server in servers:
        server.close()


@pytest.fixture(scope="module")
def server(start_server: Callable[..., Server]) -> Server:
    """One server for all tests in a file."""
    return start_server()


@pytest.fixture(scope="session")
def tone(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A 30-second song (well, a 440 Hz beep)."""
    path = tmp_path_factory.mktemp("music") / "Night Drive.wav"
    rate = 8000
    samples = (int(8000 * math.sin(2 * math.pi * 440 * i / rate)) for i in range(30 * rate))
    with wave.open(str(path), "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(b"".join(struct.pack("<h", s) for s in samples))
    return path
