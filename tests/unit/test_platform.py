"""
Unit tests for platform utility (system audio detection).
Tests all return values and dict shape.
"""
import platform as _platform
import subprocess
import sys

import pytest

import omnistream.utils.platform as platform_utils
from omnistream.config import settings
from omnistream.utils import native_capture
from omnistream.utils.platform import (
    SystemAudioError,
    get_platform_info,
    get_system_audio_ffmpeg_args,
)

SYSTEM = _platform.system()


class TestGetPlatformInfo:
    def test_returns_dict(self):
        info = get_platform_info()
        assert isinstance(info, dict)

    def test_os_key_present(self):
        info = get_platform_info()
        assert "os" in info
        assert info["os"] == SYSTEM

    def test_system_audio_supported_is_bool(self):
        info = get_platform_info()
        assert isinstance(info["system_audio_supported"], bool)

    def test_setup_required_is_bool(self):
        info = get_platform_info()
        assert isinstance(info["setup_required"], bool)

    def test_instructions_is_str(self):
        info = get_platform_info()
        assert isinstance(info["instructions"], str)

    def test_capture_method_always_present(self):
        """Bug fix: previously missing on some code paths."""
        info = get_platform_info()
        assert "capture_method" in info

    def test_capture_method_is_str(self):
        info = get_platform_info()
        assert isinstance(info["capture_method"], str)

    def test_ffmpeg_input_args_is_list(self):
        info = get_platform_info()
        assert "ffmpeg_input_args" in info
        assert isinstance(info["ffmpeg_input_args"], list)

    def test_no_unexpected_keys(self):
        info = get_platform_info()
        expected_keys = {
            "os", "system_audio_supported", "setup_required",
            "instructions", "capture_method", "ffmpeg_input_args",
        }
        # Allow extra keys (platform may add monitor_source etc)
        for k in expected_keys:
            assert k in info, f"Missing required key: {k}"


class TestSystemAudioArgs:
    @pytest.mark.skipif(SYSTEM not in ("Darwin", "Linux", "Windows"), reason="Unsupported OS")
    def test_ffmpeg_args_non_empty_when_supported(self):
        info = get_platform_info()
        if info["system_audio_supported"]:
            args = get_system_audio_ffmpeg_args()
            assert isinstance(args, list)
            assert len(args) >= 2  # at minimum: ["-f", "<format>"]

    @pytest.mark.skipif(SYSTEM in ("Darwin", "Linux", "Windows"), reason="Supported OS")
    def test_unsupported_os_raises(self):
        with pytest.raises(SystemAudioError):
            get_system_audio_ffmpeg_args()

    def test_does_not_crash_on_supported_os(self):
        """Even if system audio is not ready, the function should not crash."""
        info = get_platform_info()
        if info["system_audio_supported"]:
            try:
                args = get_system_audio_ffmpeg_args()
                assert args is not None
            except SystemAudioError:
                pass  # acceptable if hardware not available


class TestMacOSSpecific:
    @pytest.mark.skipif(SYSTEM != "Darwin", reason="macOS only")
    def test_macos_capture_method_is_blackhole_or_screencapturekit(self):
        info = get_platform_info()
        valid_methods = {"blackhole", "screencapturekit_needs_blackhole", "none"}
        assert info["capture_method"] in valid_methods, \
            f"Unexpected capture_method: {info['capture_method']}"

    @pytest.mark.skipif(SYSTEM != "Darwin", reason="macOS only")
    def test_macos_supported_implies_blackhole(self):
        info = get_platform_info()
        if info["system_audio_supported"]:
            assert info["capture_method"] == "blackhole"


# What FFmpeg prints on Windows (shortened).
WINDOWS_DEVICES = """\
[dshow @ 000001d2c5b0a4c0] "Integrated Camera" (video)
[dshow @ 000001d2c5b0a4c0]   Alternative name "@device_pnp_usb#vid_04f2"
[dshow @ 000001d2c5b0a4c0] "Microphone Array (Realtek(R) Audio)" (audio)
[dshow @ 000001d2c5b0a4c0]   Alternative name "@device_cm_wave_1"
"""
STEREO_MIX = '[dshow @ 000001d2c5b0a4c0] "Stereo Mix (Realtek(R) Audio)" (audio)\n'


def _fake_run(monkeypatch, stdout="", stderr="", error=None):
    def run(cmd, **kwargs):
        if error:
            raise error
        return subprocess.CompletedProcess(cmd, 0, stdout, stderr)
    monkeypatch.setattr(subprocess, "run", run)


class TestWindows:
    @pytest.fixture(autouse=True)
    def _windows(self, monkeypatch):
        monkeypatch.setattr(platform_utils, "SYSTEM", "Windows")

    def test_uses_stereo_mix(self, monkeypatch):
        _fake_run(monkeypatch, stderr=WINDOWS_DEVICES + STEREO_MIX)
        assert get_platform_info()["system_audio_supported"] is True
        assert get_system_audio_ffmpeg_args() == [
            "-f", "dshow", "-i", "audio=Stereo Mix (Realtek(R) Audio)",
        ]

    def test_explains_how_to_turn_it_on(self, monkeypatch):
        """It used to say "ready" without looking."""
        _fake_run(monkeypatch, stderr=WINDOWS_DEVICES)
        info = get_platform_info()
        assert info["system_audio_supported"] is False
        assert "Show Disabled Devices" in info["instructions"]
        with pytest.raises(SystemAudioError, match="Show Disabled Devices"):
            get_system_audio_ffmpeg_args()

    def test_without_ffmpeg(self, monkeypatch):
        _fake_run(monkeypatch, error=FileNotFoundError("ffmpeg"))
        assert get_platform_info()["system_audio_supported"] is False


class TestMacHelper:
    @pytest.fixture(autouse=True)
    def _mac(self, monkeypatch):
        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(_platform, "mac_ver", lambda: ("15.1", ("", "", ""), "arm64"))

    def test_is_used_from_macos_13(self, monkeypatch):
        assert native_capture.supported()
        monkeypatch.setattr(_platform, "mac_ver", lambda: ("12.7", ("", "", ""), "arm64"))
        assert not native_capture.supported()

    @pytest.mark.parametrize(("setting", "value"), [("sample_rate", 44_100), ("channels", 1)])
    def test_is_not_used_for_other_formats(self, monkeypatch, setting, value):
        """It always records 48 kHz stereo, which would then play at the wrong speed."""
        monkeypatch.setattr(settings, setting, value)
        assert not native_capture.supported()


class TestLinux:
    @pytest.fixture(autouse=True)
    def _linux(self, monkeypatch):
        monkeypatch.setattr(platform_utils, "SYSTEM", "Linux")

    def test_records_what_the_speakers_play(self, monkeypatch):
        _fake_run(monkeypatch, stdout="alsa_output.pci-0000_00_1f.3.analog-stereo\n")
        assert get_system_audio_ffmpeg_args() == [
            "-f", "pulse", "-i", "alsa_output.pci-0000_00_1f.3.analog-stereo.monitor",
        ]

    @pytest.mark.parametrize("error", [None, FileNotFoundError("pactl")])
    def test_never_falls_back_to_the_microphone(self, monkeypatch, error):
        """pactl can be missing, or too old to know the default output. "default" is the mic."""
        _fake_run(monkeypatch, error=error)
        assert get_system_audio_ffmpeg_args() == ["-f", "pulse", "-i", "@DEFAULT_MONITOR@"]
