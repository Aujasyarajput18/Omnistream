"""Native macOS system-audio capture (ScreenCaptureKit), built on demand.

ffmpeg's avfoundation input drops roughly 10% of audio samples on current
macOS, which listeners hear as regular breaks, and it needs BlackHole plus a
Multi-Output Device. The small Swift helper in ``omnistream/native`` captures
the Mac's sound directly and writes s16le/48 kHz/stereo to stdout with ~10 ms
buffers instead.

The helper is compiled with ``swiftc`` (Xcode Command Line Tools) the first
time it's needed, and again whenever its source changes. Capturing needs the
"Screen & System Audio Recording" permission for the app that runs the server
(Terminal, iTerm, ...). Everything here fails soft so callers can fall back
to BlackHole + ffmpeg.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import platform
import subprocess
import sys
from pathlib import Path

from omnistream.config import cache_dir, settings

logger = logging.getLogger(__name__)

SOURCE = Path(__file__).resolve().parent.parent / "native" / "capture_mac.swift"
CACHE_DIR = cache_dir()

# Exit codes from the helper (see capture_mac.swift).
EXIT_NO_PERMISSION = 2

PERMISSION_HELP = (
    "macOS hasn't allowed OmniStream to record the Mac's sound. Open System Settings → "
    "Privacy & Security → Screen & System Audio Recording, turn on the app that runs "
    "OmniStream (Terminal, iTerm, …), then restart OmniStream."
)

_build_lock = asyncio.Lock()


def supported() -> bool:
    """ScreenCaptureKit audio needs macOS 13 or newer."""
    if sys.platform != "darwin":
        return False
    if (settings.sample_rate, settings.channels) != (48_000, 2):
        return False  # the helper always records 48 kHz stereo
    try:
        return int(platform.mac_ver()[0].split(".")[0]) >= 13
    except (ValueError, IndexError):
        return False


def has_compiler() -> bool:
    """True if Xcode Command Line Tools are installed.

    Every Mac has /usr/bin/xcrun. Without the tools, running it only opens a
    dialog offering to install them, so ask xcode-select, which never does.
    """
    try:
        found = subprocess.run(
            ["xcode-select", "-p"], capture_output=True, text=True, timeout=5
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return found.returncode == 0 and Path(found.stdout.strip()).is_dir()


def binary_path() -> Path:
    digest = hashlib.sha256(SOURCE.read_bytes()).hexdigest()[:12]
    return CACHE_DIR / f"omnistream-capture-{digest}"


def can_build() -> bool:
    return supported() and SOURCE.exists() and (binary_path().exists() or has_compiler())


async def ensure_built() -> Path | None:
    """Return the helper's path, compiling it first if needed (~30 s once)."""
    if not supported() or not SOURCE.exists():
        return None
    target = binary_path()
    async with _build_lock:
        if target.exists():
            return target
        if not has_compiler():
            logger.info("Native capture unavailable: Xcode Command Line Tools not installed")
            return None
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        for old in CACHE_DIR.glob("omnistream-capture-*"):
            old.unlink(missing_ok=True)
        tmp = target.with_suffix(".tmp")
        logger.info("Building native audio capture helper (one-time, ~30 s)...")
        proc = await asyncio.create_subprocess_exec(
            "xcrun", "swiftc", "-O", "-swift-version", "5", str(SOURCE), "-o", str(tmp),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode != 0 or not tmp.exists():
            logger.warning("Native capture helper failed to build: %s",
                           err.decode(errors="replace")[-500:])
            tmp.unlink(missing_ok=True)
            return None
        tmp.rename(target)
        logger.info("Native audio capture helper ready")
        return target


async def check_permission(binary: Path, timeout: float = 5.0) -> bool:
    """True if macOS lets the helper capture (asks the user the first time)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            str(binary), "--check",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (OSError, TimeoutError):
        return False
    if proc.returncode != 0:
        logger.info("Native capture not allowed: %s", err.decode(errors="replace").strip())
    return proc.returncode == 0
