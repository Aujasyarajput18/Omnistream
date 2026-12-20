"""Audio capture via FFmpeg subprocess.

Spawns FFmpeg as a child process that decodes audio from various sources
(files, URLs, system audio) and pipes raw PCM to stdout. The PCM stream
is then chunked into fixed-size frames (default 20ms at 48kHz stereo)
for encoding and distribution.

Supported sources:
    - Local files:  "/path/to/song.mp3"
    - URLs:         "https://example.com/stream.mp3"
    - System audio: "system" (captures whatever the device is playing)
"""

from __future__ import annotations

import asyncio
import logging
import time
import shutil
import subprocess
from enum import Enum
from pathlib import Path
from typing import AsyncIterator

from omnistream.config import settings
from omnistream.utils import native_capture
from omnistream.utils.platform import get_system_audio_ffmpeg_args, get_platform_info, SystemAudioError

logger = logging.getLogger(__name__)


class CaptureMode(str, Enum):
    """Audio source type."""
    FILE = "file"          # Local file or URL
    SYSTEM = "system"      # System audio output (loopback)


class AudioCaptureError(Exception):
    """Raised when audio capture fails."""


def _check_ffmpeg() -> str:
    """Verify FFmpeg is installed and return its path."""
    path = shutil.which("ffmpeg")
    if path is None:
        raise AudioCaptureError(
            "FFmpeg not found. Install it:\n"
            "  macOS:   brew install ffmpeg\n"
            "  Ubuntu:  sudo apt install ffmpeg\n"
            "  Windows: choco install ffmpeg"
        )
    return path


def _get_ffprobe_duration(source: str) -> int:
    """Get audio duration in milliseconds using ffprobe."""
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        return 0
    try:
        result = subprocess.run(
            [
                ffprobe, "-v", "quiet",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                source,
            ],
            capture_output=True, text=True, timeout=10,
        )
        duration_s = float(result.stdout.strip())
        return int(duration_s * 1000)
    except Exception:
        return 0


def _build_ffmpeg_command(source: str, mode: CaptureMode = CaptureMode.FILE) -> list[str]:
    """Build the FFmpeg command for a given audio source.

    Outputs raw PCM (s16le) to stdout at the configured sample rate and channels.
    """
    ffmpeg_path = _check_ffmpeg()

    # Common output args
    output_args = [
        "-vn",                          # Discard video
        "-acodec", "pcm_s16le",         # Raw PCM, 16-bit little-endian
        "-f", "s16le",                  # Output format
        "-ar", str(settings.sample_rate),  # Sample rate (48000)
        "-ac", str(settings.channels),     # Channels (2 = stereo)
        "pipe:1",                       # Output to stdout
    ]

    if mode == CaptureMode.SYSTEM:
        # System audio capture — platform-specific input args
        try:
            input_args = get_system_audio_ffmpeg_args()
        except SystemAudioError as e:
            raise AudioCaptureError(str(e)) from e

        return [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel", "warning",
            *input_args,
            *output_args,
        ]
    else:
        # File or URL input
        return [
            ffmpeg_path,
            "-hide_banner",
            "-loglevel", "warning",
            "-i", source,
            *output_args,
        ]


class AudioCapture:
    """Manages an FFmpeg subprocess that captures/decodes audio to raw PCM.

    Usage:
        capture = AudioCapture()

        # Stream a file:
        await capture.start("path/to/song.mp3")

        # Or capture system audio (whatever the device is playing):
        await capture.start_system_capture()

        async for pcm_chunk in capture.read_frames():
            # pcm_chunk is exactly pcm_frame_size bytes (20ms of audio)
            distribute(pcm_chunk)
        await capture.stop()
    """

    def __init__(self) -> None:
        self._process: asyncio.subprocess.Process | None = None
        self._source: str | None = None
        self._mode: CaptureMode = CaptureMode.FILE
        # How system audio is captured: "native" (macOS ScreenCaptureKit
        # helper) or "ffmpeg" (BlackHole / PulseAudio / DirectShow).
        self._backend: str = ""
        self._cmd: list[str] = []
        # Why the native helper couldn't be used (shown to the host).
        self.native_problem: str | None = None
        self._running = False
        self._duration_ms: int = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def source(self) -> str | None:
        return self._source

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def capture_mode(self) -> CaptureMode:
        return self._mode

    @property
    def duration_ms(self) -> int:
        return self._duration_ms

    async def start_system_capture(self) -> None:
        """Start capturing system audio output (whatever the device is playing).

        This captures the loopback/monitor of the system's audio output,
        so anything playing on the host (Spotify, YouTube, movies, etc.)
        gets streamed to all connected clients.

        Platform requirements:
            macOS:   BlackHole virtual audio driver (brew install blackhole-2ch)
            Linux:   PulseAudio or PipeWire (usually pre-installed)
            Windows: DirectShow with Stereo Mix enabled
        """
        await self.start("system")

    async def start(self, source: str) -> None:
        """Start capturing audio from the given source.

        Args:
            source: File path, URL, or "system" for system audio capture.
        """
        if self._running:
            await self.stop()

        # Determine capture mode
        if source.lower() == "system":
            self._mode = CaptureMode.SYSTEM
            self._duration_ms = 0  # System audio is infinite/live
            self._source = "System Audio Output"

            cmd: list[str] = []
            self.native_problem = None
            # macOS: capture the Mac's sound directly. Lower latency than
            # ffmpeg (which also drops samples) and no BlackHole needed.
            if native_capture.supported():
                binary = await native_capture.ensure_built()
                if binary is None:
                    self.native_problem = (
                        "Install Xcode Command Line Tools (xcode-select --install) "
                        "to capture without BlackHole."
                    )
                elif await native_capture.check_permission(binary):
                    cmd = [str(binary)]
                    self._backend = "native"
                else:
                    self.native_problem = native_capture.PERMISSION_HELP

            if not cmd:
                info = get_platform_info()
                if not info["system_audio_supported"]:
                    detail = self.native_problem or info["instructions"]
                    raise AudioCaptureError(f"System audio capture not available.\n\n{detail}")
                cmd = _build_ffmpeg_command(source, CaptureMode.SYSTEM)
                self._backend = "ffmpeg"
        else:
            self._mode = CaptureMode.FILE
            self._backend = "ffmpeg"

            # Validate source exists if it's a local file
            if not source.startswith(("http://", "https://", "rtsp://")):
                path = Path(source)
                if not path.exists():
                    raise AudioCaptureError(f"Source file not found: {source}")

            # Get duration for file sources
            self._duration_ms = _get_ffprobe_duration(source)
            self._source = source
            cmd = _build_ffmpeg_command(source, CaptureMode.FILE)

        logger.info("Starting audio capture [%s]: %s", self._mode.value, " ".join(cmd))

        self._cmd = cmd
        self._process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._running = True
        logger.info(
            "Audio capture started: mode=%s, source=%s, duration=%dms, frame_size=%d bytes",
            self._mode.value, self._source, self._duration_ms, settings.pcm_frame_size,
        )

    async def read_frames(self) -> AsyncIterator[bytes]:
        """Yield fixed-size PCM frames from the FFmpeg output.

        Each frame is exactly `settings.pcm_frame_size` bytes,
        representing `settings.frame_duration_ms` milliseconds of audio.
        """
        if self._process is None or self._process.stdout is None:
            raise AudioCaptureError("Audio capture not started")

        frame_size = settings.pcm_frame_size
        buffer = bytearray()

        restarts: list[float] = []
        try:
            while self._running:
                # Read from the capture process's stdout in chunks
                chunk = await self._process.stdout.read(frame_size * 4)
                if not chunk:
                    # Live native capture can end on a macOS hiccup; bring it
                    # back (at most 3 times a minute) instead of going silent.
                    if self._running and self._backend == "native":
                        now = time.monotonic()
                        restarts = [t for t in restarts if now - t < 60] + [now]
                        if len(restarts) <= 3:
                            await self._log_exit()
                            logger.warning("Restarting native capture")
                            self._process = await asyncio.create_subprocess_exec(
                                *self._cmd,
                                stdout=asyncio.subprocess.PIPE,
                                stderr=asyncio.subprocess.PIPE,
                            )
                            continue
                    # File finished, or the capture process failed
                    break

                buffer.extend(chunk)

                # Yield complete frames
                while len(buffer) >= frame_size:
                    yield bytes(buffer[:frame_size])
                    del buffer[:frame_size]

        except asyncio.CancelledError:
            logger.info("Audio capture read cancelled")
            raise
        finally:
            ended_on_its_own = self._running
            self._running = False
            logger.info("Audio capture stream ended")
            if ended_on_its_own and self._process is not None:
                await self._log_exit()

    async def _log_exit(self) -> None:
        """Log why the capture process ended (exit code and its last words)."""
        proc = self._process
        if proc is None:
            return
        try:
            code = await asyncio.wait_for(proc.wait(), timeout=1.0)
        except asyncio.TimeoutError:
            return
        err = ""
        if proc.stderr is not None:
            try:
                err = (await asyncio.wait_for(proc.stderr.read(), timeout=0.5)).decode(
                    errors="replace").strip()[-400:]
            except asyncio.TimeoutError:
                pass
        logger.log(logging.INFO if code == 0 else logging.WARNING,
                   "Capture process exited with code %s%s", code, f": {err}" if err else "")

    async def stop(self) -> None:
        """Stop the FFmpeg process."""
        self._running = False
        if self._process is not None:
            try:
                self._process.terminate()
                # Give FFmpeg 2 seconds to exit gracefully
                try:
                    await asyncio.wait_for(self._process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    self._process.kill()
                    await self._process.wait()
            except ProcessLookupError:
                pass  # Already exited
            finally:
                self._process = None
                self._source = None
                logger.info("Audio capture stopped")

    async def get_stderr_output(self) -> str:
        """Get FFmpeg stderr output (for error diagnostics)."""
        if self._process is not None and self._process.stderr is not None:
            try:
                data = await asyncio.wait_for(self._process.stderr.read(), timeout=1.0)
                return data.decode("utf-8", errors="replace")
            except (asyncio.TimeoutError, Exception):
                pass
        return ""
