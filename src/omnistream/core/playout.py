"""Shared playout timing: when every listener should hear each audio frame.

The rule all clients follow is simple:

    a frame stamped with server time ``ts`` is heard at server time ``ts + delay``

``delay`` is one value for the whole room, so every phone plays the same
moment together. It has to be long enough for the slowest listener: the one
with the worst Wi-Fi, the biggest audio buffer, or Bluetooth earbuds (which add
their own 150-300 ms). Each client measures what it needs and reports it; the
room delay is the largest report, never below a floor.

This module holds two small pieces:

* :class:`MediaClock` gives each outgoing frame a smooth timestamp, so the
  clients' schedule is not disturbed by asyncio wake-up jitter on the server.
* :class:`PlayoutDelay` tracks client reports and decides the room delay.
"""

from __future__ import annotations

import math
import time
from typing import Any


class MediaClock:
    """Assigns smooth server timestamps (microseconds) to consecutive frames.

    Each frame nominally starts ``frame_us`` after the previous one. Real send
    times wobble by a few ms (event-loop scheduling) and, for live capture,
    slowly drift from the sound card's clock. A light phase-locked loop follows
    the drift while ignoring the wobble. A large jump (a new stream, or the
    capture stalling) re-anchors to the real time.
    """

    def __init__(self, frame_us: int, gain: float = 0.02, reanchor_us: int = 60_000) -> None:
        self.frame_us = frame_us
        self.gain = gain
        self.reanchor_us = reanchor_us
        self._last_us: float | None = None

    def reset(self) -> None:
        self._last_us = None

    def stamp(self, now_us: int) -> int:
        """Return the timestamp for a frame due at ``now_us``, give or take some wobble."""
        if self._last_us is None:
            self._last_us = float(now_us)
            return now_us
        predicted = self._last_us + self.frame_us
        error = now_us - predicted
        if abs(error) > self.reanchor_us:
            self._last_us = float(now_us)
        else:
            self._last_us = predicted + error * self.gain
        return int(self._last_us)


class PlayoutDelay:
    """Decides the room-wide playout delay from what each client reports.

    Increases apply at once (a listener who can't keep up hears gaps until
    the delay grows), plus a little headroom: every increase makes every
    listener insert a short silence to fall back, so the room shouldn't climb
    again for each small wobble in someone's network. Decreases are gradual and
    stop a little above the need, so connected clients follow by imperceptibly
    speeding up instead of skipping audio.
    """

    def __init__(
        self,
        floor_ms: int = 120,
        max_ms: int = 1000,
        step_ms: int = 10,
        decrease_per_s: float = 4.0,
        report_ttl_s: float = 15.0,
        headroom_ms: int = 20,
        hold_ms: int = 10,
    ) -> None:
        self.floor_ms = floor_ms
        self.max_ms = max_ms
        self.step_ms = step_ms
        self.decrease_per_s = decrease_per_s
        self.report_ttl_s = report_ttl_s
        self.headroom_ms = headroom_ms
        self.hold_ms = hold_ms
        self._reports: dict[str, tuple[float, float]] = {}  # client -> (need_ms, when)
        # client -> last report's breakdown (diagnostics)
        self.details: dict[str, dict[str, Any]] = {}
        self._current = float(floor_ms)
        self._last_update: float | None = None

    @property
    def current_ms(self) -> int:
        return int(round(self._current))

    def report(
        self, client_id: str, need_ms: float, now: float | None = None,
        detail: dict[str, Any] | None = None,
    ) -> float | None:
        """Record how much delay ``client_id`` needs to play without gaps.

        Returns the previous need for this client (None if new), so callers
        can log big changes.
        """
        if isinstance(need_ms, bool) or not isinstance(need_ms, (int, float)):
            return None
        if not math.isfinite(need_ms):
            return None
        need = max(0.0, min(float(need_ms), float(self.max_ms)))
        previous = self._reports.get(client_id)
        self._reports[client_id] = (need, time.monotonic() if now is None else now)
        if detail is not None:
            self.details[client_id] = {"need_ms": round(need), **detail}
        return previous[0] if previous else None

    def remove(self, client_id: str) -> None:
        self._reports.pop(client_id, None)
        self.details.pop(client_id, None)

    def target_ms(self, now: float | None = None) -> int:
        """The delay the room should move towards right now."""
        now = time.monotonic() if now is None else now
        live = [need for need, when in self._reports.values() if now - when <= self.report_ttl_s]
        need = max([float(self.floor_ms), *live])
        # Round up to a step so tiny fluctuations in reports don't move the room.
        stepped = math.ceil(need / self.step_ms) * self.step_ms
        return int(min(stepped, self.max_ms))

    def update(self, now: float | None = None) -> int:
        """Move the current delay towards the target. Call periodically."""
        now = time.monotonic() if now is None else now
        elapsed = 0.0 if self._last_update is None else max(0.0, now - self._last_update)
        self._last_update = now

        # Forget clients that stopped reporting (closed tab, lost Wi-Fi).
        stale = [cid for cid, (_, when) in self._reports.items() if now - when > self.report_ttl_s]
        for cid in stale:
            del self._reports[cid]
            self.details.pop(cid, None)

        target = self.target_ms(now)
        if target > self._current:
            self._current = float(min(target + self.headroom_ms, self.max_ms))
        else:
            # Settle a little above the need (none above the floor itself).
            rest = float(target)
            if target > self.floor_ms:
                rest = min(rest + self.hold_ms, float(self.max_ms))
            if self._current > rest:
                self._current = max(rest, self._current - self.decrease_per_s * elapsed)
        return self.current_ms
