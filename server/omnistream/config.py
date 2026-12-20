"""Pydantic settings for OmniStream server configuration."""

from __future__ import annotations

import socket
from pathlib import Path
from pydantic_settings import BaseSettings
from pydantic import Field


def _get_local_ip() -> str:
    """Detect the best local network IP address of this machine.

    On macOS with Jio/mobile hotspot, the system assigns a CLAT IPv4 address
    (192.0.0.2) that is not routable by other devices. We need to find the
    real global IPv6 address or the real WiFi IPv4 address.

    Priority order:
      1. macOS: parse ifconfig for global IPv6 (autoconf secured) on active interfaces
      2. IPv4 outbound connect (non-CLAT)
      3. IPv6 outbound connect
      4. Hostname resolution fallback
      5. Last resort: whatever socket says (may be CLAT)
    """
    import platform
    import subprocess

    system = platform.system()

    # ── macOS: use ifconfig to find the real address ─────────────────────────
    if system == "Darwin":
        try:
            result = subprocess.run(
                ["ifconfig"],
                capture_output=True, text=True, timeout=3,
            )
            if result.returncode == 0:
                lines = result.stdout.split("\n")
                current_iface = ""
                iface_active = False
                ipv6_candidates: list[str] = []
                ipv4_candidates: list[str] = []

                for line in lines:
                    stripped = line.strip()
                    # Track current interface
                    if not line.startswith(" ") and not line.startswith("\t"):
                        current_iface = stripped.split(":")[0]
                        iface_active = "status: active" in result.stdout[
                            result.stdout.find(current_iface):
                            result.stdout.find(current_iface) + 500
                        ]

                    # IPv6 addresses — want global (not fe80/link-local, not clat46, not ::1)
                    if stripped.startswith("inet6 ") and "clat46" not in stripped:
                        parts = stripped.split()
                        if len(parts) >= 2:
                            addr = parts[1].split("%")[0]
                            if (addr != "::1"
                                    and not addr.lower().startswith("fe80")
                                    and ":" in addr):
                                # Prefer "autoconf secured" over "autoconf temporary"
                                priority = 0 if "secured" in stripped else 1
                                ipv6_candidates.append((priority, addr))

                    # IPv4 addresses — exclude loopback and CLAT
                    if stripped.startswith("inet ") and "inet6" not in stripped:
                        parts = stripped.split()
                        if len(parts) >= 2:
                            addr = parts[1]
                            if (not addr.startswith("127.")
                                    and addr != "192.0.0.2"
                                    and "." in addr):
                                ipv4_candidates.append(addr)

                # Return the best global IPv6 first (sorted: secured before temporary)
                if ipv6_candidates:
                    ipv6_candidates.sort(key=lambda x: x[0])
                    return ipv6_candidates[0][1]

                # Then try a real IPv4
                if ipv4_candidates:
                    return ipv4_candidates[0]
        except Exception:
            pass

    # ── Generic: IPv4 outbound connect (non-CLAT) ───────────────────────────
    ipv4_targets = [("8.8.8.8", 80), ("192.168.1.1", 80), ("192.168.0.1", 80), ("10.0.0.1", 80)]
    for host, port in ipv4_targets:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.settimeout(0.1)
                s.connect((host, port))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127.") and ip != "192.0.0.2":
                    return ip
        except Exception:
            continue

    # ── Generic: IPv6 outbound connect (Jio-style networks) ─────────────────
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(("2001:4860:4860::8888", 53))
            ip = s.getsockname()[0].split("%")[0]
            if ip and ip != "::1" and not ip.lower().startswith("fe80"):
                return ip
    except Exception:
        pass

    # ── Fallback: hostname resolution ────────────────────────────────────────
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None):
            ip = info[4][0].split("%")[0]
            if not ip.startswith("127.") and ip != "::1" and ip != "192.0.0.2":
                if ":" not in ip:  # prefer IPv4 here
                    return ip
    except Exception:
        pass

    # ── Last resort: accept CLAT if that's all we have ───────────────────────
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.1)
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except Exception:
        pass

    return "127.0.0.1"



class Settings(BaseSettings):
    """Server configuration. Can be set via environment variables prefixed with OMNI_."""

    # --- Network ---
    host: str = Field(default="0.0.0.0", description="Bind address for the API server")
    port: int = Field(default=8000, description="HTTP/WebSocket port")
    udp_audio_port: int = Field(default=5354, description="UDP port for audio packet distribution")
    udp_sync_port: int = Field(default=5355, description="UDP port for clock sync protocol")
    udp_discovery_port: int = Field(default=45353, description="UDP port for room discovery beacons (avoids mDNS conflict)")
    local_ip: str = Field(default_factory=_get_local_ip, description="Auto-detected LAN IP")

    # --- Audio ---
    sample_rate: int = Field(default=48000, description="Audio sample rate in Hz")
    channels: int = Field(default=2, description="Audio channels (1=mono, 2=stereo)")
    bit_depth: int = Field(default=16, description="Bits per sample")
    frame_duration_ms: int = Field(default=20, description="Duration of each audio frame in ms")
    opus_bitrate: int = Field(default=128000, description="Opus encoder target bitrate in bps")

    # --- Room Defaults ---
    max_users_per_room: int = Field(default=50, description="Maximum users per room")
    room_expiry_hours: int = Field(default=24, description="Room auto-expiry after inactivity")
    join_request_timeout_s: int = Field(default=60, description="Timeout for pending join requests")

    # --- Sync ---
    sync_heartbeat_interval_ms: int = Field(default=200, description="Sync heartbeat interval")
    clock_sync_interval_s: int = Field(default=2, description="How often clients sync clocks")
    max_drift_before_hard_resync_ms: int = Field(default=500, description="Drift threshold for hard resync")
    playout_floor_ms: int = Field(
        default=120,
        description="Lowest room-wide playout delay. Rises automatically when a listener needs more.",
    )
    playout_max_ms: int = Field(default=1000, description="Highest room-wide playout delay")

    # --- Paths ---
    media_dir: Path = Field(default=Path("./media"), description="Default media directory")
    web_client_dir: Path = Field(default=Path("../web-client"), description="Web client static files")

    # --- Discovery ---
    discovery_beacon_interval_s: int = Field(default=3, description="Discovery beacon broadcast interval")
    hostname: str = Field(default_factory=socket.gethostname, description="Host device name")

    # --- Tunnel (Cloudflare) ---
    enable_tunnel: bool = Field(default=True, description="Auto-start Cloudflare Tunnel for internet sharing")
    public_url: str | None = Field(default=None, description="Public HTTPS URL from Cloudflare Tunnel (set at runtime)")

    @property
    def pcm_frame_size(self) -> int:
        """Size of one audio frame in bytes (PCM)."""
        samples_per_frame = self.sample_rate * self.frame_duration_ms // 1000
        bytes_per_sample = self.bit_depth // 8
        return samples_per_frame * self.channels * bytes_per_sample

    @property
    def samples_per_frame(self) -> int:
        """Number of samples per frame per channel."""
        return self.sample_rate * self.frame_duration_ms // 1000

    @property
    def local_ip_formatted(self) -> str:
        """Return local IP formatted for URLs (enclosed in square brackets if IPv6)."""
        if ":" in self.local_ip:
            return f"[{self.local_ip}]"
        return self.local_ip

    @property
    def bonjour_hostname(self) -> str:
        """Return a valid Bonjour hostname for LAN links.

        ``socket.gethostname()`` normally omits the ``.local`` suffix.  That
        short hostname is not reliably resolvable from phones and other
        devices, while the Bonjour name is.
        """
        return self.hostname if self.hostname.endswith(".local") else f"{self.hostname}.local"

    model_config = {"env_prefix": "OMNI_"}


# Global singleton
settings = Settings()
