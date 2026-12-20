"""Tests for choosing/switching the Mac's sound output for system capture."""

import array

from omnistream.api.app import _is_silent
from omnistream.utils import macos_audio
from omnistream.utils.macos_audio import OutputDevice, OutputRouter, align_rates, pick_route

SPEAKERS = OutputDevice(93, "MacBook Pro Speakers", "BuiltInSpeakerDevice")
HEADPHONES = OutputDevice(94, "AirPods", "AirPods_UID")
BLACKHOLE = OutputDevice(62, "BlackHole 2ch", "BlackHole2ch_UID")
MULTI = OutputDevice(49, "Multi-Output Device", "~:AMS2_StackedOutput:0",
                     ["BuiltInSpeakerDevice", "BlackHole2ch_UID"])
MULTI_AIRPODS = OutputDevice(50, "AirPods + BlackHole", "multi2",
                             ["AirPods_UID", "BlackHole2ch_UID"])


class TestPickRoute:
    def test_picks_multi_output_with_blackhole(self):
        assert pick_route(SPEAKERS, [BLACKHOLE, SPEAKERS, MULTI]) is MULTI

    def test_prefers_one_containing_current_output(self):
        devices = [MULTI, MULTI_AIRPODS, SPEAKERS, HEADPHONES]
        assert pick_route(HEADPHONES, devices) is MULTI_AIRPODS
        assert pick_route(SPEAKERS, devices) is MULTI

    def test_never_picks_blackhole_alone(self):
        # That would silence the Mac; better to ask the user.
        assert pick_route(SPEAKERS, [BLACKHOLE, SPEAKERS]) is None

    def test_multi_output_without_blackhole_does_not_count(self):
        plain = OutputDevice(
            51, "Speakers + AirPods", "m3", ["BuiltInSpeakerDevice", "AirPods_UID"]
        )
        assert pick_route(SPEAKERS, [plain, SPEAKERS]) is None


class FakeCoreAudio:
    def __init__(self, default, devices):
        self.default = default
        self.devices = devices

    def install(self, monkeypatch):
        monkeypatch.setattr(macos_audio, "default_output", lambda: self.default)
        monkeypatch.setattr(macos_audio, "list_output_devices", lambda: self.devices)

        def set_default(dev_id):
            self.default = next(d for d in self.devices if d.id == dev_id)
            return True

        monkeypatch.setattr(macos_audio, "set_default_output", set_default)


class TestOutputRouter:
    def test_switches_and_restores(self, monkeypatch):
        fake = FakeCoreAudio(SPEAKERS, [SPEAKERS, BLACKHOLE, MULTI])
        fake.install(monkeypatch)
        router = OutputRouter()
        result = router.ensure_routed()
        assert result.ok and result.changed and fake.default is MULTI
        router.restore()
        assert fake.default is SPEAKERS

    def test_leaves_alone_when_already_routed(self, monkeypatch):
        fake = FakeCoreAudio(MULTI, [SPEAKERS, BLACKHOLE, MULTI])
        fake.install(monkeypatch)
        router = OutputRouter()
        result = router.ensure_routed()
        assert result.ok and not result.changed
        router.restore()
        assert fake.default is MULTI

    def test_explains_when_no_multi_output_exists(self, monkeypatch):
        fake = FakeCoreAudio(SPEAKERS, [SPEAKERS, BLACKHOLE])
        fake.install(monkeypatch)
        result = OutputRouter().ensure_routed()
        assert not result.ok and not result.changed
        assert "Multi-Output Device" in result.message
        assert fake.default is SPEAKERS

    def test_does_not_undo_users_own_change(self, monkeypatch):
        fake = FakeCoreAudio(SPEAKERS, [SPEAKERS, HEADPHONES, BLACKHOLE, MULTI])
        fake.install(monkeypatch)
        router = OutputRouter()
        router.ensure_routed()
        fake.default = HEADPHONES  # user picked AirPods while capturing
        router.restore()
        assert fake.default is HEADPHONES


class TestIsSilent:
    def test_zeros_are_silent(self):
        assert _is_silent(bytes(3840))

    def test_tiny_noise_is_silent(self):
        assert _is_silent(array.array("h", [3, -5, 8, -8] * 480).tobytes())

    def test_music_is_not_silent(self):
        assert not _is_silent(array.array("h", [0, 1200, -900, 30] * 480).tobytes())

    def test_negative_peak_counts(self):
        assert not _is_silent(array.array("h", [0] * 1919 + [-4000]).tobytes())


class FakeRates:
    """Nominal sample rates, as Audio MIDI Setup's "Format" shows them."""

    def __init__(self, monkeypatch, rates, supported=(44100.0, 48000.0)):
        self.rates = dict(rates)
        monkeypatch.setattr(macos_audio, "nominal_rate", lambda i: self.rates.get(i))
        monkeypatch.setattr(macos_audio, "supports_rate", lambda i, r: r in supported)

        def set_rate(i, r):
            self.rates[i] = r
            return True

        monkeypatch.setattr(macos_audio, "set_nominal_rate", set_rate)


class TestAlignRates:
    def test_matches_speakers_to_multi_output(self, monkeypatch):
        # The real case: speakers at 44.1 kHz made capture run at 89% speed.
        fake = FakeRates(monkeypatch, {MULTI.id: 48000.0, SPEAKERS.id: 44100.0,
                                       BLACKHOLE.id: 48000.0})
        changed = align_rates(MULTI, [SPEAKERS, BLACKHOLE, MULTI])
        assert changed == [(SPEAKERS.id, 44100.0)]
        assert fake.rates[SPEAKERS.id] == 48000.0

    def test_leaves_matching_rates_alone(self, monkeypatch):
        FakeRates(monkeypatch, {MULTI.id: 48000.0, SPEAKERS.id: 48000.0, BLACKHOLE.id: 48000.0})
        assert align_rates(MULTI, [SPEAKERS, BLACKHOLE, MULTI]) == []

    def test_skips_unsupported_rate(self, monkeypatch):
        fake = FakeRates(monkeypatch, {MULTI.id: 48000.0, SPEAKERS.id: 44100.0},
                         supported=(44100.0,))
        assert align_rates(MULTI, [SPEAKERS, BLACKHOLE, MULTI]) == []
        assert fake.rates[SPEAKERS.id] == 44100.0

    def test_router_restores_rates_on_stop(self, monkeypatch):
        FakeCoreAudio(SPEAKERS, [SPEAKERS, BLACKHOLE, MULTI]).install(monkeypatch)
        fake = FakeRates(monkeypatch, {MULTI.id: 48000.0, SPEAKERS.id: 44100.0,
                                       BLACKHOLE.id: 48000.0})
        router = OutputRouter()
        router.ensure_routed()
        assert fake.rates[SPEAKERS.id] == 48000.0
        router.restore()
        assert fake.rates[SPEAKERS.id] == 44100.0
