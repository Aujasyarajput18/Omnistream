"""Playing files: timing, stopping, bad files, uploads, and quitting."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.conftest import PHONE, Server, needs_ffmpeg

pytestmark = needs_ffmpeg
posix_only = pytest.mark.skipif(os.name != "posix", reason="Windows has no such signals")


def play(server: Server, source: Path) -> None:
    response = server.post("/api/media/play", source=str(source))
    assert response.status_code == 200, response.text


def wait_until_stuck(server: Server) -> None:
    """Wait until every buffer on the way to a phone that doesn't read is full."""
    sent = 0
    for _ in range(50):
        time.sleep(0.5)
        before = sent
        sent = server.get("/api/health").json()["distributor"]["total_packets_sent"]
        if sent and sent == before:
            return
    raise AssertionError("the phone still takes data")


class TestTiming:
    def test_packets_are_evenly_spaced_and_early(self, server: Server, tone: Path) -> None:
        phone = server.connect()
        play(server, tone)
        phone.listen(10, until="audio").forget()
        before = time.time() * 1000
        phone.listen(1)
        after = time.time() * 1000
        server.post("/api/media/stop")

        times = phone.timestamps_ms()
        gaps = [b - a for a, b in zip(times, times[1:], strict=False)]
        assert len(gaps) > 30
        assert max(abs(gap - 20) for gap in gaps) < 1
        # Sent ahead, so phones have something left to play when the Wi-Fi stalls.
        assert times[-1] - before > 1000 + 100
        assert times[-1] - after < 250

    def test_sounds_right(self, server: Server, tone: Path) -> None:
        phone = server.connect()
        play(server, tone)
        phone.listen(10, until="audio").listen(1)
        server.post("/api/media/stop")
        assert phone.pitch_hz() == pytest.approx(440, abs=3)

    def test_stop_is_immediate_and_everyone_knows(self, server: Server, tone: Path) -> None:
        """It used to hang for good on Python 3.11 to 3.13."""
        phone = server.connect()
        play(server, tone)
        phone.listen(10, until="audio")
        started = time.monotonic()
        assert server.post("/api/media/stop").status_code == 200
        assert time.monotonic() - started < 1.5
        phone.listen(10, until="play_stop")
        assert not phone.forget().listen(0.5).audio
        assert server.get("/api/media/state").json()["is_playing"] is False

    def test_everyone_knows_when_a_song_is_over(self, server: Server, tone: Path) -> None:
        short = tone.with_name("Short.wav")
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-t", "0.6", "-i", str(tone), str(short)], check=True
        )
        phone = server.connect()
        play(server, short)
        phone.listen(10, until="play_stop")
        assert len(phone.audio) in (29, 30, 31)  # 0.6 s in 20 ms packets

    def test_one_song_replaces_another(self, server: Server, tone: Path) -> None:
        second = tone.with_name("Second.wav")
        second.write_bytes(tone.read_bytes())
        phone = server.connect()
        play(server, tone)
        phone.listen(10, until="audio")
        play(server, second)
        phone.forget().listen(10, until="play_start")
        assert phone.event("play_start")["source"] == "Second.wav"
        phone.forget().listen(10, until="audio")
        server.post("/api/media/stop")


@pytest.mark.skipif(os.name == "nt", reason="Windows doesn't allow such names")
@pytest.mark.parametrize("name", ["Live: Part 1.wav", "50% [mix] %03d.wav", "-loud.wav"])
def test_unusual_file_names(server: Server, tone: Path, name: str) -> None:
    """Without the folder in front, as people type them after --play."""
    (server.home / name).write_bytes(tone.read_bytes())
    play(server, Path(name))
    phone = server.connect().listen(10, until="audio")
    server.post("/api/media/stop")
    assert phone.event("play_start")["source"] == name


class TestBadFiles:
    def test_says_why_it_cannot_play(self, server: Server, tmp_path: Path) -> None:
        broken = tmp_path / "broken.mp3"
        broken.write_text("this is not music\n" * 50)
        response = server.post("/api/media/play", source=str(broken))
        assert response.status_code == 400
        assert "broken.mp3" in response.json()["error"]
        assert server.get("/api/media/state").json()["is_playing"] is False

    def test_missing_file(self, server: Server, tmp_path: Path) -> None:
        response = server.post("/api/media/play", source=str(tmp_path / "gone.mp3"))
        assert response.status_code == 400
        assert "gone.mp3" in response.json()["error"]


class TestUploads:
    def upload(self, server: Server, name: str, content: bytes = b"music") -> Path:
        response = server.http.post("/api/media/upload", files={"file": (name, content)})
        assert response.status_code == 200, response.text
        return Path(response.json()["path"])

    @pytest.mark.parametrize("name", ["../../../evil.mp3", "/etc/evil.mp3", "a/b/evil.mp3"])
    def test_stay_in_their_folder(self, server: Server, name: str) -> None:
        path = self.upload(server, name)
        assert path.name == "evil.mp3"
        assert path.resolve().is_relative_to(server.home.resolve())

    def test_same_name_twice(self, server: Server) -> None:
        first, second = self.upload(server, "a.mp3", b"1"), self.upload(server, "a.mp3", b"2")
        assert (first.read_bytes(), second.read_bytes()) == (b"1", b"2")

    def test_phones_only_see_the_file_name(self, server: Server, tone: Path) -> None:
        play(server, self.upload(server, "Night Drive.wav", tone.read_bytes()))
        phone = server.connect().listen(1)
        server.post("/api/media/stop")
        assert phone.event("connected")["source"] == "Night Drive.wav"
        assert str(server.home) not in str(phone.events)

    @posix_only
    def test_are_deleted_on_exit(self, start_server: Callable[..., Server]) -> None:
        server = start_server()
        path = self.upload(server, "a.mp3")
        assert path.exists()
        server.process.send_signal(signal.SIGINT)
        server.process.wait(5)
        assert not path.exists()


@posix_only
class TestQuitting:
    @pytest.mark.parametrize("how", ["SIGINT", "SIGTERM", "SIGHUP"])
    def test_while_playing(self, start_server: Callable[..., Server], tone: Path, how: str) -> None:
        """Ctrl+C, a service manager, and closing the terminal window."""
        server = start_server("--play", str(tone))
        server.connect().listen(10, until="audio")
        server.process.send_signal(getattr(signal, how))
        server.process.wait(5)
        assert "Traceback" not in server.log.read_text(encoding="utf-8")

    def test_with_a_phone_that_has_gone_out_of_range(
        self, start_server: Callable[..., Server], tone: Path
    ) -> None:
        server = start_server("--play", str(tone), OMNI_SAMPLE_RATE="96000")
        with socket.socket() as phone:
            phone.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            phone.connect(("127.0.0.1", server.port))
            phone.sendall(
                f"GET /ws/audio HTTP/1.1\r\nHost: 127.0.0.1:{server.port}\r\n"
                "Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
                "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\r\n".encode()
            )
            wait_until_stuck(server)
            server.process.send_signal(signal.SIGINT)
            server.process.wait(8)


def test_health_check_works_while_playing(server: Server, tone: Path) -> None:
    play(server, tone)
    assert server.get("/api/health", PHONE).json()["status"] == "ok"
    server.post("/api/media/stop")
