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

    def test_rises_immediately_to_largest_need_plus_headroom(self):
        p = PlayoutDelay(floor_ms=80, headroom_ms=20)
        p.report("phone", 143, now=0)
        p.report("bluetooth", 312, now=0)
        # Rounded up to the 10 ms step, plus headroom.
        assert p.update(now=0) == 340

    def test_small_wobble_does_not_raise_again(self):
        p = PlayoutDelay(floor_ms=80, headroom_ms=20)
        p.report("phone", 200, now=0)
        assert p.update(now=0) == 220
        p.report("phone", 214, now=1)   # need wobbles up a little
        assert p.update(now=1) == 220   # still covered by the headroom

    def test_settles_just_above_need(self):
        p = PlayoutDelay(floor_ms=80, headroom_ms=20, hold_ms=10, decrease_per_s=4.0)
        p.report("phone", 200, now=0)
        p.update(now=0)
        for t in range(1, 30):
            p.report("phone", 200, now=t)
            p.update(now=t)
        assert p.current_ms == 210

    def test_falls_gradually_when_need_drops(self):
        p = PlayoutDelay(floor_ms=80, decrease_per_s=4.0, headroom_ms=20)
        p.report("bluetooth", 300, now=0)
        assert p.update(now=0) == 320
        p.remove("bluetooth")
        assert p.update(now=1.0) == 316
        assert p.update(now=11.0) == 276

    def test_never_below_floor(self):
        p = PlayoutDelay(floor_ms=80)
        p.report("wired", 10, now=0)
        assert p.update(now=0) == 80

    def test_capped_at_max(self):
        p = PlayoutDelay(floor_ms=80, max_ms=500)
        p.report("bad", 5000, now=0)
        assert p.update(now=0) == 500

    def test_stale_reports_expire(self):
        p = PlayoutDelay(floor_ms=80, report_ttl_s=15, decrease_per_s=1000, headroom_ms=20)
        p.report("gone", 400, now=0)
        assert p.update(now=0) == 420
        assert p.update(now=20) == 80

    def test_ignores_garbage(self):
        p = PlayoutDelay(floor_ms=80)
        p.report("x", float("nan"), now=0)
        p.report("y", "lots", now=0)  # type: ignore[arg-type]
        p.report("z", None, now=0)  # type: ignore[arg-type]
        p.report("b", True, now=0)
        assert p.update(now=0) == 80

    def test_keeps_report_details_for_diagnostics(self):
        p = PlayoutDelay(floor_ms=80)
        assert p.report("phone", 150, now=0, detail={"transit_ms": 40}) is None
        assert p.report("phone", 180, now=1, detail={"transit_ms": 70}) == 150
        assert p.details["phone"] == {"need_ms": 180, "transit_ms": 70}
        p.remove("phone")
        assert "phone" not in p.details
