"""
Unit tests for Config/Settings.
Validates defaults match implementation plan requirements.
"""
from omnistream.config import settings
from omnistream.core.discovery import BEACON_PORT


class TestConfigDefaults:
    def test_host_is_ipv4_wildcard(self):
        """Host must bind to all interfaces, not just IPv6."""
        assert settings.host == "0.0.0.0"

    def test_port_is_8000(self):
        assert settings.port == 8000

    def test_udp_discovery_port_not_5353(self):
        """5353 is mDNS — using it causes EADDRINUSE. Must be 45353."""
        assert BEACON_PORT != 5353
        assert BEACON_PORT == 45353

    def test_sample_rate_is_48000(self):
        """Standard audio sample rate for Opus encoding."""
        assert settings.sample_rate == 48000

    def test_channels_is_2(self):
        """Stereo output."""
        assert settings.channels == 2

    def test_bit_depth_is_16(self):
        assert settings.bit_depth == 16

    def test_frame_duration_20ms(self):
        """Opus standard frame size."""
        assert settings.frame_duration_ms == 20

    def test_pcm_frame_size_correct(self):
        """frame_size = sample_rate * channels * (bit_depth/8) * (frame_ms/1000)"""
        bytes_per_second = settings.sample_rate * settings.channels * (settings.bit_depth // 8)
        expected = int(bytes_per_second * settings.frame_duration_ms / 1000)
        assert settings.pcm_frame_size == expected, \
            f"pcm_frame_size={settings.pcm_frame_size} but expected {expected}"

    def test_media_dir_is_pathlib(self):
        from pathlib import Path
        assert isinstance(settings.media_dir, Path)

    def test_web_client_dir_is_pathlib(self):
        from pathlib import Path
        assert isinstance(settings.web_client_dir, Path)

    def test_sync_heartbeat_interval_positive(self):
        assert settings.sync_heartbeat_interval_ms > 0

    def test_clock_sync_interval_positive(self):
        assert settings.clock_sync_interval_s > 0

    def test_max_drift_before_hard_resync_positive(self):
        assert settings.max_drift_before_hard_resync_ms > 0
