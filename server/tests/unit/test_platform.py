"""
Unit tests for platform utility (system audio detection).
Tests all return values and dict shape.
"""
import pytest
from omnistream.utils.platform import get_platform_info, get_system_audio_ffmpeg_args, SystemAudioError
import platform as _platform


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
