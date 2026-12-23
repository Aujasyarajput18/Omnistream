"""Unit tests for sending audio to many phones at once."""

from __future__ import annotations

import asyncio
from typing import Any

from starlette.websockets import WebSocketState

from omnistream.core.distributor import MAX_BACKLOG, Distributor


class FakeSocket:
    """Stands in for a phone's connection. ``online = False`` leaves it hanging."""

    client_state = WebSocketState.CONNECTED

    def __init__(self) -> None:
        self.received: list[Any] = []
        self._online = asyncio.Event()
        self._online.set()

    def lose_connection(self) -> None:
        self._online.clear()

    def reconnect(self) -> None:
        self._online.set()

    async def _receive(self, message: Any) -> None:
        await self._online.wait()
        self.received.append(message)

    send_bytes = send_json = _receive

    def events(self) -> list[str]:
        return [m["type"] for m in self.received if isinstance(m, dict)]

    def audio(self) -> list[bytes]:
        return [m for m in self.received if isinstance(m, bytes)]


async def _connect(distributor: Distributor, name: str, anonymous: bool = False) -> FakeSocket:
    socket = FakeSocket()
    await distributor.add_client(name, socket, anonymous=anonymous)  # type: ignore[arg-type]
    return socket


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_one_stuck_phone_does_not_hold_up_the_others() -> None:
    distributor = Distributor()
    stuck, fine = await _connect(distributor, "stuck"), await _connect(distributor, "fine")
    stuck.lose_connection()
    for _ in range(300):
        await asyncio.wait_for(distributor.distribute_pcm(b"sound"), 1)
        await _settle()
    assert len(fine.audio()) == 300
    assert not stuck.received


async def test_a_phone_that_comes_back_gets_events_but_no_old_audio() -> None:
    distributor = Distributor()
    phone = await _connect(distributor, "phone")
    phone.lose_connection()
    await distributor.broadcast_json({"type": "play_start"})
    for _ in range(MAX_BACKLOG * 5):
        await distributor.distribute_pcm(b"sound")
        await distributor.broadcast_json({"type": "sync_heartbeat"})
    await distributor.broadcast_json({"type": "play_stop"})
    phone.reconnect()
    for _ in range(MAX_BACKLOG):
        await _settle()
    assert len(phone.received) <= MAX_BACKLOG + 1
    assert [e for e in phone.events() if e != "sync_heartbeat"] == ["play_start", "play_stop"]


async def test_members_only_audio_skips_people_without_a_room() -> None:
    distributor = Distributor()
    member = await _connect(distributor, "member")
    stranger = await _connect(distributor, "stranger", anonymous=True)
    await distributor.distribute_pcm(b"private", members_only=True)
    await distributor.distribute_pcm(b"public")
    await _settle()
    assert len(member.audio()) == 2
    assert len(stranger.audio()) == 1


async def test_a_removed_phone_gets_nothing_more() -> None:
    distributor = Distributor()
    phone = await _connect(distributor, "phone")
    assert distributor.has_client("phone")
    await distributor.remove_client("phone")
    await distributor.distribute_pcm(b"sound")
    await _settle()
    assert not distributor.has_client("phone")
    assert not phone.received
