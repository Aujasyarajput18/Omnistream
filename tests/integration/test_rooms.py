"""Rooms, seen from the phones: who hears what, and what they're told."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.conftest import Listener, Server, needs_ffmpeg


@pytest.fixture
def playing(server: Server, tone: Path) -> Iterator[Server]:
    """A server with a song on."""
    assert server.post("/api/media/play", source=str(tone)).status_code == 200
    yield server
    server.post("/api/media/stop")


@needs_ffmpeg
class TestPrivateRoom:
    def test_only_people_let_in_hear_it(self, playing: Server) -> None:
        room = playing.create_room("private")
        try:
            stranger = playing.connect().listen(2)
            assert not stranger.audio
            assert stranger.closed
            assert "room code" in stranger.event("room_rejected")["message"]

            made_up = playing.connect(user_id="user_made_up").listen(2)
            assert not made_up.audio
            assert made_up.closed
            assert made_up.event("room_closed")

            sam = playing.join(room)
            assert sam["status"] == "pending"
            phone = playing.connect(sam["user_id"]).listen(0.7)
            assert not phone.audio

            playing.approve(room, sam["user_id"])
            phone.listen(10, until="audio")
            # The page needs to know it's in, and what's playing, before the sound starts.
            expected = ["room_approved", "play_start", "audio"]
            assert [kind for kind in phone.order if kind in expected] == expected
            assert phone.event("play_start")["source"] == "Night Drive.wav"
        finally:
            playing.close_room(room)

    def test_silences_people_who_were_listening_without_a_room(self, playing: Server) -> None:
        early = playing.connect().listen(10, until="audio")
        room = playing.create_room("private")
        try:
            early.listen(0.3)  # packets that were already on their way
            assert not early.forget().listen(0.7).audio
        finally:
            playing.close_room(room)


class TestWaitingRoom:
    def test_closing_the_room_tells_people_still_waiting(self, server: Server) -> None:
        room = server.create_room("private")
        phone = server.connect(server.join(room)["user_id"]).listen(10, until="connected")
        server.close_room(room)
        assert "closed" in phone.listen(10, until="room_closed").event("room_closed")["message"]

    def test_waiting_people_cannot_slow_everyone_down(self, server: Server) -> None:
        """The room waits for its slowest listener, so only listeners get a say."""
        room = server.create_room("private")
        host = server.connect(room["host_id"])
        waiting = server.connect(server.join(room)["user_id"])

        def delay_after_report_from(phone: Listener, need_ms: int) -> float:
            phone.ws.send(json.dumps({"type": "latency_report", "need_ms": need_ms}))
            host.listen(0.5)  # time for the report to arrive
            heartbeat = host.listen(10, until="sync_heartbeat").event("sync_heartbeat")
            return float(heartbeat["playout_delay_ms"])

        assert delay_after_report_from(waiting, 900) < 300
        assert delay_after_report_from(host, 300) >= 300
        server.close_room(room)


class TestInviteRoom:
    def test_needs_the_link_not_just_the_code(self, server: Server) -> None:
        room = server.create_room("invite")
        assert server.join(room)["status"] == "rejected"
        invite = server.post(
            "/api/rooms/invite", room_code=room["room_code"], host_secret=room["host_secret"],
            max_uses=room["max_users"],
        ).json()
        assert server.join(room, invite_token=invite["token"])["status"] == "approved"
        qr = server.get("/api/qr", room_code=room["room_code"], invite=invite["token"]).json()
        assert qr["url"].endswith(f"/?room={room['room_code']}&invite={invite['token']}")
        server.close_room(room)


def test_room_limit_can_be_changed(start_server: Callable[..., Server]) -> None:
    server = start_server(OMNI_MAX_USERS_PER_ROOM="2")
    room = server.create_room("public")
    assert server.join(room, "Sam")["status"] == "approved"
    full = server.post(
        "/api/rooms/join", room_code=room["room_code"], display_name="Priya"
    )
    assert (full.status_code, full.json()["error"]) == (400, "Room is full")
