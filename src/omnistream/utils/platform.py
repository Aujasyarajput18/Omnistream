"""Platform-specific system audio capture utilities.

System audio capture (loopback) is how OmniStream grabs whatever audio
the host device is currently playing — Spotify, YouTube, movies, anything.

Each OS handles this differently:
    macOS:   A virtual audio driver (BlackHole) + Multi-Output Device. Only used
             where native_capture can't run (before macOS 13, or no permission).
    Linux:   PulseAudio/PipeWire monitor source (works out of the box)
    Windows: A "Stereo Mix" recording device, which has to be turned on first
"""

from __future__ import annotations

import logging
import platform
import shutil
import subprocess
from typing import Any

logger = logging.getLogger(__name__)

SYSTEM = platform.system()  # "Darwin", "Linux", "Windows"


def get_platform_info() -> dict[str, Any]:
    """Get info about the current platform's audio capture capabilities."""
    info = {
        "os": SYSTEM,
        "system_audio_supported": False,
        "setup_required": False,
        "instructions": "",
        "capture_method": "none",   # Always present; updated per-platform
        "ffmpeg_input_args": [],
    }

    if SYSTEM == "Darwin":
        info.update(_macos_info())
    elif SYSTEM == "Linux":
        info.update(_linux_info())
    elif SYSTEM == "Windows":
        info.update(_windows_info())
    else:
        info["instructions"] = f"Unsupported OS: {SYSTEM}"

    return info


def get_system_audio_ffmpeg_args() -> list[str]:
    """Get the FFmpeg input arguments for capturing system audio on this platform.

    Returns a list like ["-f", "avfoundation", "-i", ":BlackHole 2ch"]
    that should be used INSTEAD of ["-i", "somefile.mp3"].

    Raises:
        SystemAudioError: If system audio capture is not available.
    """
    if SYSTEM == "Darwin":
        return _macos_ffmpeg_args()
    elif SYSTEM == "Linux":
        return _linux_ffmpeg_args()
    elif SYSTEM == "Windows":
        return _windows_ffmpeg_args()
    else:
        raise SystemAudioError(f"Unsupported OS: {SYSTEM}")


class SystemAudioError(Exception):
    """Raised when system audio capture is not available or misconfigured."""


# ============================================================
# macOS
# ============================================================

def _macos_info() -> dict[str, Any]:
    """Check macOS system audio capture readiness."""
    has_blackhole = _check_blackhole()
    has_screencapture = _check_screencapturekit()

    if has_blackhole:
        ffmpeg_args = _macos_ffmpeg_args()
        return {
            "system_audio_supported": True,
            "setup_required": False,
            "capture_method": "blackhole",
            "instructions": "BlackHole detected. System audio capture ready.",
            "ffmpeg_input_args": ffmpeg_args,
        }
    elif has_screencapture:
        # macOS 13+ has ScreenCaptureKit but needs BlackHole or another
        # loopback to actually capture desktop audio via FFmpeg.
        # Without BlackHole, guide the user to install it.
        return {
            "system_audio_supported": False,
            "setup_required": True,
            "capture_method": "screencapturekit_needs_blackhole",
            "instructions": (
                "You're on macOS 13+ (ScreenCaptureKit available) but FFmpeg still "
                "needs a loopback audio driver to capture desktop audio.\n"
                "\n"
                "Setup (one-time, ~2 minutes):\n"
                "  1. Install BlackHole (free virtual audio driver):\n"
                "     brew install blackhole-2ch\n"
                "\n"
                "  2. Open Audio MIDI Setup (search in Spotlight)\n"
                "\n"
                "  3. Click '+' → 'Create Multi-Output Device'\n"
                "\n"
                "  4. Check BOTH:\n"
                "     ✓ Your speakers/headphones (e.g. 'MacBook Pro Speakers')\n"
                "     ✓ BlackHole 2ch\n"
                "\n"
                "  5. Right-click the Multi-Output Device → 'Use This Device For Sound Output'\n"
                "\n"
                "After that, restart OmniStream and 'Capture System Audio' will work.\n"
                "Your movie/music will stream to all connected headphones over WiFi.\n"
            ),
        }
    else:
        return {
            "system_audio_supported": False,
            "setup_required": True,
            "instructions": (
                "macOS requires BlackHole (free virtual audio driver) for system audio capture.\n"
                "\n"
                "Setup (one-time, 2 minutes):\n"
                "  1. Install BlackHole:\n"
                "     brew install blackhole-2ch\n"
                "\n"
                "  2. Open Audio MIDI Setup (search in Spotlight)\n"
                "\n"
                "  3. Click '+' at bottom-left → 'Create Multi-Output Device'\n"
                "\n"
                "  4. Check BOTH:\n"
                "     ✓ Your speakers/headphones (e.g., 'MacBook Pro Speakers')\n"
                "     ✓ BlackHole 2ch\n"
                "\n"
                "  5. Right-click the Multi-Output Device → 'Use This Device For Sound Output'\n"
                "\n"
                "Now audio goes to BOTH your speakers AND BlackHole.\n"
                "OmniStream reads from BlackHole and streams to all clients.\n"
            ),
        }


def _check_blackhole() -> bool:
    """Check if BlackHole virtual audio driver is installed."""
    try:
        # List available audio devices via FFmpeg
        result = subprocess.run(
            ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True, text=True, timeout=5,
        )
        # FFmpeg prints device list to stderr
        output = result.stderr.lower()
        return "blackhole" in output
    except Exception:
        return False


def _check_screencapturekit() -> bool:
    """Check if ScreenCaptureKit is available (macOS 13+)."""
    try:
        import platform as p
        version = p.mac_ver()[0]
        if version:
            major = int(version.split(".")[0])
            return major >= 13
    except Exception:
        pass
    return False


def _macos_ffmpeg_args() -> list[str]:
    """FFmpeg args for macOS system audio capture via BlackHole."""
    # Find the BlackHole device index
    device_name = _find_blackhole_device()
    return [
        "-f", "avfoundation",
        "-i", f":{device_name}",
    ]


def _find_blackhole_device() -> str:
    """Find the BlackHole audio device name/index in FFmpeg's device list."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-f", "avfoundation", "-list_devices", "true", "-i", ""],
            capture_output=True, text=True, timeout=5,
        )
        lines = result.stderr.split("\n")
        # Look for BlackHole in audio devices section
        in_audio = False
        for line in lines:
            if "audio devices" in line.lower():
                in_audio = True
                continue
            if "video devices" in line.lower():
                in_audio = False
                continue
            if in_audio and "blackhole" in line.lower():
                # Extract device index: "[AVFoundation ...] [0] BlackHole 2ch"
                # or extract the name between brackets
                if "blackhole 2ch" in line.lower():
                    return "BlackHole 2ch"
                elif "blackhole 16ch" in line.lower():
                    return "BlackHole 16ch"
                elif "blackhole" in line.lower():
                    return "BlackHole 2ch"  # default fallback
    except Exception as e:
        logger.warning("Could not enumerate audio devices: %s", e)

    return "BlackHole 2ch"  # default


# ============================================================
# Linux
# ============================================================

def _linux_info() -> dict[str, Any]:
    """Check Linux system audio capture readiness."""
    has_pulse = shutil.which("pactl") is not None
    has_pipewire = shutil.which("pw-cli") is not None

    if has_pulse or has_pipewire:
        monitor = _find_pulse_monitor()
        return {
            "system_audio_supported": True,
            "setup_required": False,
            "capture_method": "pipewire" if has_pipewire else "pulseaudio",
            "instructions": "PulseAudio/PipeWire detected. System audio capture ready.",
            "monitor_source": monitor,
        }
    else:
        return {
            "system_audio_supported": False,
            "setup_required": True,
            "instructions": (
                "Linux requires PulseAudio or PipeWire for system audio capture.\n"
                "Most desktop Linux distributions have one of these pre-installed.\n"
                "\n"
                "Install PulseAudio:\n"
                "  sudo apt install pulseaudio\n"
            ),
        }


def _find_pulse_monitor() -> str:
    """Find the PulseAudio source that carries what the speakers play."""
    try:
        result = subprocess.run(
            ["pactl", "get-default-sink"],
            capture_output=True, text=True, timeout=5,
        )
        default_sink = result.stdout.strip()
        if default_sink:
            return f"{default_sink}.monitor"
    except Exception:
        pass
    # PulseAudio before version 15 can't answer that, and PipeWire systems may not
    # have pactl. Never fall back to "default": that's usually the microphone.
    return "@DEFAULT_MONITOR@"


def _linux_ffmpeg_args() -> list[str]:
    """FFmpeg args for Linux system audio capture via PulseAudio."""
    monitor = _find_pulse_monitor()
    return [
        "-f", "pulse",
        "-i", monitor,
    ]


# ============================================================
# Windows
# ============================================================

_WINDOWS_SETUP = (
    'Windows can only send out its own sound through a recording device called "Stereo Mix", '
    "and it's turned off or missing.\n"
    "\n"
    "To turn it on:\n"
    "  1. Open Settings → System → Sound → More sound settings\n"
    "  2. On the Recording tab, right-click the list and choose Show Disabled Devices\n"
    "  3. Right-click Stereo Mix and choose Enable\n"
    "\n"
    "Then reload this page. If it isn't in the list, your sound card doesn't have it. "
    "Playing a file works without it.\n"
)


def _windows_info() -> dict[str, Any]:
    """Check Windows system audio capture readiness."""
    device = _find_windows_loopback()
    if device is None:
        return {
            "system_audio_supported": False,
            "setup_required": True,
            "capture_method": "dshow",
            "instructions": _WINDOWS_SETUP,
        }
    return {
        "system_audio_supported": True,
        "setup_required": False,
        "capture_method": "dshow",
        "instructions": f"{device} detected. System audio capture ready.",
    }


def _windows_ffmpeg_args() -> list[str]:
    """FFmpeg args for Windows system audio capture via DirectShow."""
    device = _find_windows_loopback()
    if device is None:
        raise SystemAudioError(_WINDOWS_SETUP)
    return [
        "-f", "dshow",
        "-i", f"audio={device}",
    ]


def _find_windows_loopback() -> str | None:
    """Find a recording device that carries what the speakers play."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-hide_banner", "-f", "dshow", "-list_devices", "true", "-i", "dummy"],
            capture_output=True, encoding="utf-8", errors="replace", timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("Could not list audio devices: %s", e)
        return None
    # FFmpeg lists devices as: [dshow @ 000001] "Stereo Mix (Realtek(R) Audio)" (audio)
    for keyword in ("stereo mix", "loopback", "what u hear"):
        for line in result.stderr.splitlines():
            if keyword in line.lower() and '"' in line:
                return line.split('"')[1]
    return None
