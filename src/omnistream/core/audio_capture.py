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
import contextlib
import logging
import shutil
import subprocess
import sys
import time
from collections.abc import AsyncGenerator
from enum import StrEnum
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit

from omnistream.config import settings
from omnistream.utils import native_capture
from omnistream.utils.platform import (
    SystemAudioError,
    get_platform_info,
    get_system_audio_ffmpeg_args,
)

logger = logging.getLogger(__name__)

URL_SCHEMES = ("http://", "https://", "rtsp://")

# How long to wait for the first audio before assuming the source is just slow.
FIRST_AUDIO_TIMEOUT_S = 3.0

FFMPEG_HELP = (
    "FFmpeg not found. Install it, then restart OmniStream:\n"
    "  macOS:   brew install ffmpeg\n"
    "  Ubuntu:  sudo apt install ffmpeg\n"
    "  Windows: winget install ffmpeg"
)

WINDOWS_CAPTURE_HELP = (
    "Windows can only capture its own sound through a recording device called Stereo Mix. "
    "Turn it on in Sound settings → More sound settings → Recording (right-click the list and "
    "choose Show Disabled Devices). If it isn't there, play a file instead."
)


class CaptureMode(StrEnum):
    """Audio source type."""
    FILE = "file"          # Local file or URL
    SYSTEM = "system"      # System audio output (loopback)


class AudioCaptureError(Exception):
    """Raised when audio capture fails."""


def _check_ffmpeg() -> str:
    """Verify FFmpeg is installed and return its path."""
    path = shutil.which("ffmpeg")
    if path is None:
        raise AudioCaptureError(FFMPEG_HELP)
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
        self._first_chunk = b""
        # Only one coroutine may read the pipe at a time.
        self._read_lock = asyncio.Lock()
        self._stderr_tail = ""
        self._stderr_task: asyncio.Task[None] | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def source(self) -> str | None:
        return self._source

    @property
    def title(self) -> str | None:
        """Name of what's playing, for listeners: never the full path on this computer."""
        if self._source is None or self._mode == CaptureMode.SYSTEM:
            return self._source
        if self._source.startswith(URL_SCHEMES):
            url = urlsplit(self._source)
            return PurePosixPath(url.path).name or url.hostname
        return Path(self._source).name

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
                # These ask FFmpeg for its device list, which takes a few hundred
                # ms: long enough to interrupt the audio if run on the event loop.
                info = await asyncio.to_thread(get_platform_info)
                if not info["system_audio_supported"]:
                    detail = self.native_problem or info["instructions"]
                    raise AudioCaptureError(f"System audio capture not available.\n\n{detail}")
                cmd = await asyncio.to_thread(_build_ffmpeg_command, source, CaptureMode.SYSTEM)
                self._backend = "ffmpeg"
            self._source = "System Audio Output"
        else:
            self._mode = CaptureMode.FILE
            self._backend = "ffmpeg"

            location = source
            if not source.startswith(URL_SCHEMES):
                if not Path(source).exists():
                    raise AudioCaptureError(f"Source file not found: {source}")
                # Otherwise FFmpeg takes "Live: Part 1.mp3" for a protocol called "Live".
                location = f"file:{source}"

            # Get duration for file sources
            self._duration_ms = await asyncio.to_thread(_get_ffprobe_duration, location)
            self._source = source
            cmd = _build_ffmpeg_command(location, CaptureMode.FILE)

        logger.info("Starting audio capture [%s]: %s", self._mode.value, " ".join(cmd))

        self._cmd = cmd
        self._process = await self._spawn()
        self._running = True
        await self._wait_for_first_audio(self._process)
        logger.info(
            "Audio capture started: mode=%s, source=%s, duration=%dms, frame_size=%d bytes",
            self._mode.value, self._source, self._duration_ms, settings.pcm_frame_size,
        )

    async def _spawn(self) -> asyncio.subprocess.Process:
        proc = await asyncio.create_subprocess_exec(
            *self._cmd,
            # Otherwise FFmpeg reads the terminal, and pressing "q" there stops the music.
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        self._stderr_tail = ""
        self._stderr_task = asyncio.create_task(self._collect_stderr(proc))
        return proc

    async def _collect_stderr(self, proc: asyncio.subprocess.Process) -> None:
        """Keep the last thing the process printed, to explain a failure.

        It has to be read either way: once the pipe is full, FFmpeg stops.
        """
        assert proc.stderr is not None
        while chunk := await proc.stderr.read(4096):
            self._stderr_tail = (self._stderr_tail + chunk.decode(errors="replace"))[-2000:]

    async def _read(self, proc: asyncio.subprocess.Process, size: int) -> bytes:
        assert proc.stdout is not None
        async with self._read_lock:
            return await proc.stdout.read(size)

    async def _wait_for_first_audio(self, proc: asyncio.subprocess.Process) -> None:
        """Turn an immediate failure (not an audio file, no such device) into an error.

        FFmpeg reports those by exiting, which would otherwise look like a
        stream that started and then stayed silent.
        """
        self._first_chunk = b""
        try:
            self._first_chunk = await asyncio.wait_for(
                self._read(proc, settings.pcm_frame_size * 4), FIRST_AUDIO_TIMEOUT_S
            )
        except TimeoutError:
            return  # a slow URL, or live capture with nothing playing yet
        if self._first_chunk:
            return
        title, mode = self.title, self._mode
        _, reason = await self._exit_status(proc)
        await self.stop()
        detail = f" ({reason.splitlines()[-1]})" if reason else ""
        if mode == CaptureMode.FILE:
            raise AudioCaptureError(f"Couldn't read any audio from {title}{detail}.")
        help_text = f"\n\n{WINDOWS_CAPTURE_HELP}" if sys.platform == "win32" else ""
        raise AudioCaptureError(f"Couldn't capture this computer's sound{detail}.{help_text}")

    async def read_frames(self) -> AsyncGenerator[bytes, None]:
        """Yield fixed-size PCM frames from the FFmpeg output.

        Each frame is exactly `settings.pcm_frame_size` bytes,
        representing `settings.frame_duration_ms` milliseconds of audio.
        """
        if self._process is None:
            raise AudioCaptureError("Audio capture not started")

        frame_size = settings.pcm_frame_size
        buffer = bytearray(self._first_chunk)
        self._first_chunk = b""

        restarts: list[float] = []
        try:
            while self._running and self._process is not None:
                while len(buffer) >= frame_size:
                    yield bytes(buffer[:frame_size])
                    del buffer[:frame_size]

                chunk = await self._read(self._process, frame_size * 4)
                if chunk:
                    buffer.extend(chunk)
                    continue
                if not self._running:
                    break  # stop() was called

                # The file finished, or the capture process failed.
                await self._log_exit(self._process)
                # Live native capture can end on a macOS hiccup; bring it
                # back (at most 3 times a minute) instead of going silent.
                now = time.monotonic()
                restarts = [t for t in restarts if now - t < 60] + [now]
                if not self._running or self._backend != "native" or len(restarts) > 3:
                    break
                logger.warning("Restarting native capture")
                self._process = await self._spawn()
        finally:
            self._running = False
            logger.info("Audio capture stream ended")

    async def _exit_status(self, proc: asyncio.subprocess.Process) -> tuple[int | None, str]:
        """Exit code and last words of a process whose output has ended."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=1.0)
        if self._stderr_task is not None:
            await asyncio.wait({self._stderr_task}, timeout=0.5)
        return proc.returncode, self._stderr_tail.strip()

    async def _log_exit(self, proc: asyncio.subprocess.Process) -> None:
        """Log why the capture process ended."""
        code, err = await self._exit_status(proc)
        logger.log(logging.INFO if code == 0 else logging.WARNING,
                   "Capture process exited with code %s%s", code, f": {err[-400:]}" if err else "")

    async def stop(self) -> None:
        """Stop the capture process and wait until it's gone."""
        self._running = False
        self._source = None
        proc, self._process = self._process, None
        if proc is None:
            return
        with contextlib.suppress(ProcessLookupError):
            proc.terminate()
        try:
            await asyncio.wait_for(self._discard_until_exit(proc), timeout=2.0)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await self._discard_until_exit(proc)
        logger.info("Audio capture stopped")

    async def _discard_until_exit(self, proc: asyncio.subprocess.Process) -> None:
        """Throw away the remaining audio until the process has exited.

        When playback stops, FFmpeg is usually blocked writing to a full pipe.
        Before Python 3.14, wait() doesn't return until that pipe is closed, so
        waiting without also reading would never finish.
        """
        while await self._read(proc, 65536):
            pass
        await proc.wait()
