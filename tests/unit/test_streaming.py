"""Unit tests for passing sound on to the listeners."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator

import pytest

from omnistream.api import app
from omnistream.config import settings
from omnistream.core.audio_capture import CaptureMode


class FakeCapture:
    """A second of live sound that arrives all at once."""

    capture_mode = CaptureMode.SYSTEM

    async def read_frames(self) -> AsyncIterator[bytes]:
        for _ in range(1000 // settings.frame_duration_ms):
            yield b"\x01\x02" * (settings.pcm_frame_size // 2)


async def test_live_sound_is_passed_on_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Holding it to our own pace would build up a delay if the sound card runs fast."""
    monkeypatch.setattr(app, "audio_capture", FakeCapture())
    started = time.perf_counter()
    await app._stream_audio_loop()
    assert time.perf_counter() - started < 0.5
