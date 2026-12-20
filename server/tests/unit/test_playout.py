"""Tests for shared playout timing (MediaClock, PlayoutDelay)."""

from omnistream.core.playout import MediaClock, PlayoutDelay

FRAME_US = 20_000


class TestMediaClock:
    def test_first_frame_uses_now(self):
        clock = MediaClock(FRAME_US)
        assert clock.stamp(1_000_000) == 1_000_000

    def test_send_jitter_is_smoothed_out(self):
        clock = MediaClock(FRAME_US)
        clock.stamp(0)
        # Frames sent with ±3 ms of scheduling wobble around a perfect 20 ms grid.
        wobble = [3000, -3000, 2000, -1000, 3000, -2000, 0, 1000]
        stamps = [clock.stamp((i + 1) * FRAME_US + w) for i, w in enumerate(wobble)]
        gaps = [b - a for a, b in zip([0, *stamps], stamps, strict=False)]
        # Every gap stays within 0.1 ms of the nominal frame length.
        assert all(abs(g - FRAME_US) <= 100 for g in gaps), gaps

    def test_follows_slow_clock_drift(self):
        clock = MediaClock(FRAME_US)
        clock.stamp(0)
        # Capture runs 0.1% slow: each frame really arrives 20.02 ms after the last.
        t = 0.0
        stamp = 0
        for _ in range(3000):  # one minute
            t += FRAME_US * 1.001
            stamp = clock.stamp(int(t))
        # The stamp tracks real time instead of drifting 60 ms behind it.
        assert abs(stamp - t) < 2_000

    def test_large_gap_reanchors(self):
        clock = MediaClock(FRAME_US)
        clock.stamp(0)
        clock.stamp(FRAME_US)
        # Capture stalled for a second.
        assert clock.stamp(1_000_000 + 2 * FRAME_US) == 1_000_000 + 2 * FRAME_US

    def test_reset_starts_fresh(self):
        clock = MediaClock(FRAME_US)
        clock.stamp(0)
        clock.reset()
        assert clock.stamp(5_000_000) == 5_000_000


class TestPlayoutDelay:
    def test_starts_at_floor(self):
        assert PlayoutDelay(floor_ms=80).current_ms == 80

    def test_rises_immediately_to_largest_need(self):
        p = PlayoutDelay(floor_ms=80)
        p.report("phone", 143, now=0)
        p.report("bluetooth", 312, now=0)
        # Rounded up to the 10 ms step.
        assert p.update(now=0) == 320

    def test_falls_gradually_when_need_drops(self):
        p = PlayoutDelay(floor_ms=80, decrease_per_s=4.0)
        p.report("bluetooth", 300, now=0)
        p.update(now=0)
        p.remove("bluetooth")
        assert p.update(now=1.0) == 296
        assert p.update(now=11.0) == 256

    def test_never_below_floor(self):
        p = PlayoutDelay(floor_ms=80)
        p.report("wired", 10, now=0)
        assert p.update(now=0) == 80

    def test_capped_at_max(self):
        p = PlayoutDelay(floor_ms=80, max_ms=500)
        p.report("bad", 5000, now=0)
        assert p.update(now=0) == 500

    def test_stale_reports_expire(self):
        p = PlayoutDelay(floor_ms=80, report_ttl_s=15, decrease_per_s=1000)
        p.report("gone", 400, now=0)
        assert p.update(now=0) == 400
        assert p.update(now=20) == 80

    def test_ignores_garbage(self):
        p = PlayoutDelay(floor_ms=80)
        p.report("x", float("nan"), now=0)
        p.report("y", "lots", now=0)  # type: ignore[arg-type]
        p.report("z", None, now=0)  # type: ignore[arg-type]
        assert p.update(now=0) == 80
