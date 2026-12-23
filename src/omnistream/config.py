"""Pydantic settings for OmniStream server configuration."""

from __future__ import annotations

import os
import platform
import re
import socket
import subprocess
import sys
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings

# Mobile hotspots (e.g. Jio) that are IPv6-only give the Mac this made-up IPv4
# address. It only works on the Mac itself; other devices can't reach it.
CLAT_IPV4 = "192.0.0.2"


def cache_dir() -> Path:
    """Folder for files OmniStream can recreate: uploads and the macOS capture helper."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Caches" / "omnistream"
    if sys.platform == "win32":
        local = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
        return Path(local) / "omnistream" / "Cache"
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "omnistream"


def _is_usable_ipv4(ip: str) -> bool:
    return bool(ip) and ip != CLAT_IPV4 and not ip.startswith(("127.", "169.254."))


def _outgoing_ip(family: socket.AddressFamily, target: str, port: int) -> str:
    """Address this machine would use to reach ``target`` ("" if unreachable).

    Connecting a UDP socket only looks up the route; nothing is sent.
    """
    try:
        with socket.socket(family, socket.SOCK_DGRAM) as s:
            s.settimeout(0.1)
            s.connect((target, port))
            return str(s.getsockname()[0]).split("%")[0]
    except OSError:
        return ""


def _mac_lan_address(ifconfig: str, routed_ipv4: str) -> str:
    """Pick this Mac's address on its Wi-Fi or Ethernet network ("" if none).

    Only real network ports (en0, en1, ...) count. Addresses on bridge100, utun0
    and similar belong to virtual machines and VPNs, and phones can't reach them.
    IPv4 comes first because it's short enough to type. On IPv6-only hotspots
    there is no usable one, so the Mac's global IPv6 address is used.
    """
    ipv4: list[str] = []
    ipv6: list[tuple[int, str]] = []
    # Each interface starts at the left margin: "en0: flags=...", then indented lines.
    for block in re.split(r"\n(?=\S)", ifconfig):
        if not re.match(r"en\d+:", block) or "status: inactive" in block:
            continue
        for line in block.splitlines()[1:]:
            words = line.split()
            if len(words) < 2:
                continue
            address = words[1].split("%")[0]
            if words[0] == "inet" and _is_usable_ipv4(address):
                ipv4.append(address)
            elif (
                words[0] == "inet6"
                and "clat46" not in words
                and not address.lower().startswith("fe80")
            ):
                # "secured" addresses stay the same; "temporary" ones expire.
                ipv6.append((0 if "secured" in words else 1, address))
    if routed_ipv4 in ipv4:
        return routed_ipv4
    if ipv4:
        return ipv4[0]
    return min(ipv6, key=lambda candidate: candidate[0])[1] if ipv6 else ""


def _get_local_ip() -> str:
    """Find the address other devices on the network can use to reach this machine."""
    # The first target needs a default route. The rest cover networks without
    # internet, where only the local subnet is reachable.
    routed_ipv4 = ""
    for target in ("8.8.8.8", "192.168.1.1", "192.168.0.1", "10.0.0.1"):
        ip = _outgoing_ip(socket.AF_INET, target, 80)
        if _is_usable_ipv4(ip):
            routed_ipv4 = ip
            break

    if platform.system() == "Darwin":
        try:
            ifconfig = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            pass
        else:
            found = _mac_lan_address(ifconfig.stdout, routed_ipv4)
            if found:
                return found

    if routed_ipv4:
        return routed_ipv4

    # IPv6-only networks (Jio-style hotspots).
    ipv6 = _outgoing_ip(socket.AF_INET6, "2001:4860:4860::8888", 53)
    if ipv6 and ipv6 != "::1" and not ipv6.lower().startswith("fe80"):
        return ipv6

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            if _is_usable_ipv4(str(info[4][0])):
                return str(info[4][0])
    except OSError:
        pass

    # Last resort: the CLAT address, if that's all there is.
    return _outgoing_ip(socket.AF_INET, "8.8.8.8", 80) or "127.0.0.1"


class Settings(BaseSettings):
    """Server configuration. Can be set via environment variables prefixed with OMNI_."""

    # --- Network ---
    host: str = Field(default="0.0.0.0", description="Bind address for the API server")
    port: int = Field(default=8000, ge=1, le=65535, description="HTTP/WebSocket port")
    local_ip: str = Field(default_factory=_get_local_ip, description="Auto-detected LAN IP")

    # --- Access ---
    anyone_can_host: bool = Field(
        default=False,
        description="Let any device on the network host, not just this computer",
    )
    allowed_hosts: str = Field(
        default="",
        description="Extra names this server may be opened under, separated by commas",
    )

    # --- Audio ---
    sample_rate: int = Field(
        default=48000, ge=8000, le=96000, description="Audio sample rate in Hz"
    )
    channels: int = Field(default=2, ge=1, le=2, description="Audio channels (1=mono, 2=stereo)")
    bit_depth: int = Field(default=16, ge=16, le=16, description="Bits per sample")
    frame_duration_ms: int = Field(
        default=20, ge=5, le=100, description="Duration of each audio frame in ms"
    )

    # --- Room Defaults ---
    max_users_per_room: int = Field(
        default=50, ge=1, description="Most people in one room, counting the host"
    )

    # --- Sync ---
    sync_heartbeat_interval_ms: int = Field(default=200, description="Sync heartbeat interval")
    clock_sync_interval_s: int = Field(default=2, description="How often clients sync clocks")
    max_drift_before_hard_resync_ms: int = Field(
        default=500, description="Drift threshold for hard resync"
    )
    playout_floor_ms: int = Field(
        default=80,
        description="Lowest room-wide playout delay. Rises when a listener needs more.",
    )
    playout_max_ms: int = Field(default=1000, description="Highest room-wide playout delay")

    # --- Paths ---
    media_dir: Path = Field(
        default_factory=lambda: cache_dir() / "media",
        description="Where uploaded files are kept until the server stops",
    )
    web_client_dir: Path = Field(
        default=Path(__file__).parent / "web", description="Web client static files"
    )

    # --- Discovery ---
    hostname: str = Field(default_factory=socket.gethostname, description="Host device name")

    # --- Tunnel (Cloudflare) ---
    enable_tunnel: bool = Field(
        default=False, description="Share over the internet through a Cloudflare Tunnel"
    )
    public_url: str | None = Field(
        default=None, description="Public HTTPS URL from Cloudflare Tunnel (set at runtime)"
    )

    @property
    def local_only(self) -> bool:
        """True if only this computer can connect."""
        return self.host in ("127.0.0.1", "localhost", "::1")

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
    def share_url(self) -> str:
        """Address listeners open: the public one if there is a tunnel, else the LAN one."""
        return self.public_url or f"http://{self.local_ip_formatted}:{self.port}"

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
