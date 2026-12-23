"""FastAPI application factory and main HTTP/WebSocket server."""

from __future__ import annotations

import array
import asyncio
import json
import logging
import mimetypes
import os
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager, suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import UploadFile
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint

from omnistream import __version__
from omnistream.api.access import ApiError, LocalPagesOnly, is_host, require_host
from omnistream.api.routes_rooms import (
    router as rooms_router,
)
from omnistream.api.routes_rooms import (
    set_connection_registry,
    set_distributor,
    set_room_manager,
    set_stream_state_provider,
)
from omnistream.config import settings
from omnistream.core.audio_capture import AudioCapture, CaptureMode
from omnistream.core.connection_registry import ConnectionRegistry
from omnistream.core.discovery import DiscoveryBeacon
from omnistream.core.distributor import Distributor
from omnistream.core.packet import HEADER_SIZE, server_time_us
from omnistream.core.playout import MediaClock, PlayoutDelay
from omnistream.core.room_manager import RoomManager
from omnistream.core.sync_engine import SyncEngine, server_time_ms
from omnistream.utils import native_capture
from omnistream.utils.macos_audio import OutputRouter
from omnistream.utils.platform import get_platform_info

# Some Windows machines are set up to call .js files plain text, which browsers
# refuse to run as an AudioWorklet.
mimetypes.add_type("text/javascript", ".js")

logger = logging.getLogger(__name__)

# ---------- Global state (single-process architecture) ----------
audio_capture = AudioCapture()
distributor = Distributor()
sync_engine = SyncEngine()
media_clock = MediaClock(frame_us=settings.frame_duration_ms * 1000)
playout = PlayoutDelay(floor_ms=settings.playout_floor_ms, max_ms=settings.playout_max_ms)
room_manager = RoomManager()
connection_registry = ConnectionRegistry()
discovery_beacon = DiscoveryBeacon(api_port=settings.port, room_manager=room_manager)

# Active streaming task
_stream_task: asyncio.Task[None] | None = None
_heartbeat_task: asyncio.Task[None] | None = None
# Held while switching what plays, so two requests can't start two streams.
_media_lock = asyncio.Lock()
# This run's own folder for uploads. Created when first needed, deleted on exit.
_upload_dir: Path | None = None

# Playback position tracking (milliseconds since stream start)
_playback_position_ms: int = 0
# How far ahead of time a file is sent. Phones keep playing from this reserve when
# the Wi-Fi stalls for a moment. Live audio can't have one: it doesn't exist yet.
FILE_HEAD_START_S = 0.2
# Consecutive silent frames from system-audio capture (see _is_silent).
_silent_frames: int = 0
SILENCE_WARN_FRAMES = 150  # 3 s of 20 ms frames
# Live capture speed as a fraction of real time, measured over ~5 s windows.
# Below ~0.97 listeners run out of audio (e.g. mismatched sample rates on macOS).
_capture_rate: float | None = None
# macOS: switches the sound output to reach BlackHole while capturing.
output_router = OutputRouter()


def _is_silent(pcm_frame: bytes, threshold: int = 8) -> bool:
    """True if every sample in an s16le frame is within ±threshold of zero."""
    samples = array.array("h")
    samples.frombytes(pcm_frame[: len(pcm_frame) - len(pcm_frame) % 2])
    return max(samples, default=0) <= threshold and -min(samples, default=0) <= threshold


def _route_output_for(source: str) -> dict[str, Any] | None:
    """Make sure system-audio capture can hear the Mac; undo it otherwise.

    Call after capture has started. Only the BlackHole path needs the Mac's
    output switched; the native helper hears the Mac directly.
    """
    if source.lower() != "system" or audio_capture.backend != "ffmpeg":
        output_router.restore()
        if audio_capture.backend == "native":
            return {"ok": True, "changed": False, "output": "", "native": True,
                    "message": "Capturing the Mac's sound directly. "
                               "Volume keys work, no BlackHole needed."}
        return None
    if sys.platform != "darwin":
        return None
    result = output_router.ensure_routed()
    note = audio_capture.native_problem
    if note and result.ok:
        result.message += f" For lower latency without BlackHole: {note}"
    return {"ok": result.ok, "changed": result.changed, "output": result.output,
            "message": result.message}


async def _stream_audio_loop() -> None:
    """Main audio streaming loop: read PCM frames → distribute to clients."""
    global _playback_position_ms, _silent_frames, _capture_rate
    frame_duration = settings.frame_duration_ms / 1000.0  # 0.02 seconds
    frame_count = 0
    _playback_position_ms = 0

    logger.info("Audio streaming loop started")
    is_live = audio_capture.capture_mode == CaptureMode.SYSTEM
    next_due = 0.0  # when the next frame of a file should play, by time.perf_counter()
    media_clock.reset()
    _silent_frames = 0
    _capture_rate = None
    window_start: float | None = None  # set at the first frame, not at startup
    window_frames = 0

    try:
        async with aclosing(audio_capture.read_frames()) as frames:
            async for pcm_frame in frames:
                frame_count += 1
                _playback_position_ms = frame_count * settings.frame_duration_ms
                if is_live:
                    _silent_frames = _silent_frames + 1 if _is_silent(pcm_frame) else 0
                    if window_start is None:
                        window_start = time.monotonic()
                    window_frames += 1
                    if window_frames >= 250:  # ~5 s
                        now = time.monotonic()
                        _capture_rate = window_frames * frame_duration / (now - window_start)
                        if _capture_rate < 0.97:
                            logger.warning(
                                "System capture is running at %.0f%% of real time; "
                                "listeners will hear breaks", _capture_rate * 100,
                            )
                        window_start, window_frames = now, 0

                due_us = server_time_us()
                if not is_live:
                    now = time.perf_counter()
                    # At the start, or if listeners ran out because reading the file
                    # stalled, play on from here. Otherwise keep to the schedule.
                    if frame_count == 1 or now - next_due > playout.current_ms / 1000:
                        next_due = now
                    due_us += int((next_due - now) * 1_000_000)
                    next_due += frame_duration

                # Distribute this frame to all connected clients
                await distributor.distribute_pcm(
                    pcm_frame,
                    channel_id=0,
                    timestamp_us=media_clock.stamp(due_us),
                    members_only=room_manager.has_restricted_room,
                )

                # Pace files to real time, or we'd read the entire file instantly.
                # Live capture sets its own pace. Holding it to our clock as well
                # would let audio pile up if the sound card runs slightly fast.
                if not is_live:
                    sleep_time = next_due - FILE_HEAD_START_S - time.perf_counter()
                    if sleep_time > 0:
                        await asyncio.sleep(sleep_time)

    except asyncio.CancelledError:
        logger.info("Audio streaming loop cancelled")
    except Exception as e:
        logger.error("Audio streaming error: %s", e, exc_info=True)
    finally:
        _playback_position_ms = 0
        # However it ended (song over, stopped, failed), don't leave pages saying "Playing".
        await distributor.broadcast_json({"type": "play_stop"})
        logger.info("Audio streaming loop ended after %d frames", frame_count)


async def _heartbeat_loop() -> None:
    """Broadcast sync heartbeats to all connected clients every 200ms.

    Each heartbeat contains the server's monotonic time and current playback
    position, so clients can verify their clock offset and correct drift.
    """
    interval = settings.sync_heartbeat_interval_ms / 1000.0  # 0.2 seconds
    logger.info("Sync heartbeat loop started (interval=%dms)", settings.sync_heartbeat_interval_ms)

    try:
        while True:
            heartbeat = sync_engine.generate_heartbeat(
                playback_position_ms=_playback_position_ms,
                is_playing=audio_capture.is_running,
            )
            heartbeat["playout_delay_ms"] = playout.update()
            await distributor.broadcast_json(heartbeat)
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info("Sync heartbeat loop cancelled")


# ---------- Starting and stopping a stream ----------

def _play_start_event() -> dict[str, Any]:
    """Tells a listener's page what is playing.

    Frames carry their own timestamps, so play_at_ms is only for the UI.
    """
    return {
        "type": "play_start",
        "play_at_ms": server_time_ms() + playout.current_ms,
        "playout_delay_ms": playout.current_ms,
        "source": audio_capture.title,
        "mode": audio_capture.capture_mode.value,
        "duration_ms": audio_capture.duration_ms,
        "sample_rate": settings.sample_rate,
        "channels": settings.channels,
    }


async def _halt_stream() -> None:
    """Stop the current stream, if any. Call with _media_lock held."""
    global _stream_task
    if _stream_task is not None:
        _stream_task.cancel()
        with suppress(asyncio.CancelledError):
            await _stream_task
        _stream_task = None
    await audio_capture.stop()


async def _start_stream(source: str) -> dict[str, Any]:
    """Replace whatever is playing with ``source`` and tell every listener."""
    global _stream_task
    async with _media_lock:
        await _halt_stream()
        try:
            await audio_capture.start(source)
        except Exception as e:
            output_router.restore()
            raise ApiError(400, str(e)) from e
        route = _route_output_for(source)
        event = _play_start_event()
        await distributor.broadcast_json(event, members_only=room_manager.has_restricted_room)
        _stream_task = asyncio.create_task(_stream_audio_loop())
    return {
        "status": "streaming",
        "source": audio_capture.source,
        "mode": event["mode"],
        "output_route": route,
        "play_at_ms": event["play_at_ms"],
        "playout_delay_ms": event["playout_delay_ms"],
        "duration_ms": event["duration_ms"],
        "frame_size_bytes": settings.pcm_frame_size,
        "sample_rate": settings.sample_rate,
        "channels": settings.channels,
    }


def _new_upload_path(filename: str) -> Path:
    """Where to store an uploaded file, inside this run's own folder.

    Every upload gets its own subfolder: choosing the same song again must not
    overwrite the file FFmpeg is reading right now.
    """
    global _upload_dir
    if _upload_dir is None:
        settings.media_dir.mkdir(parents=True, exist_ok=True)
        _upload_dir = Path(tempfile.mkdtemp(prefix="session-", dir=settings.media_dir))
    return Path(tempfile.mkdtemp(dir=_upload_dir)) / (Path(filename).name or "upload")


def _save_upload(file: UploadFile, path: Path) -> None:
    with path.open("wb") as f:
        shutil.copyfileobj(file.file, f)


async def _turn_away(websocket: WebSocket, event_type: str, message: str) -> None:
    """Close a connection, first telling the page what to show instead."""
    await websocket.send_json({"type": event_type, "message": message})
    await websocket.close(code=1008)


# ---------- Lifespan ----------

@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Application startup and shutdown."""
    global _heartbeat_task, _upload_dir
    logger.info("OmniStream v%s starting on %s:%d", __version__, settings.host, settings.port)
    logger.info("Local IP: %s", settings.local_ip)
    logger.info("Audio config: %dHz, %dch, %d-bit, %dms frames (%d bytes/frame)",
                settings.sample_rate, settings.channels, settings.bit_depth,
                settings.frame_duration_ms, settings.pcm_frame_size)

    # Start the sync heartbeat loop
    _heartbeat_task = asyncio.create_task(_heartbeat_loop())

    # Start LAN discovery beacon
    if not settings.local_only:
        await discovery_beacon.start()

    # Auto-play a file if --play was passed on the command line
    autoplay_source = os.environ.get("OMNI_AUTOPLAY")
    if autoplay_source:
        logger.info("Auto-play: %s", autoplay_source)
        try:
            await _start_stream(autoplay_source)
            logger.info("Auto-play started successfully")
        except ApiError as e:
            logger.error("Auto-play failed: %s", e)

    # Build the native macOS capture helper now, so the first "Capture
    # system audio" press doesn't wait for the compiler.
    native_build = (
        asyncio.create_task(native_capture.ensure_built()) if native_capture.supported() else None
    )

    yield

    # Shutdown
    if native_build is not None and not native_build.done():
        native_build.cancel()
    await discovery_beacon.stop()
    if _heartbeat_task is not None:
        _heartbeat_task.cancel()
        with suppress(asyncio.CancelledError):
            await _heartbeat_task
    async with _media_lock:
        await _halt_stream()
    output_router.restore()
    if _upload_dir is not None:
        shutil.rmtree(_upload_dir, ignore_errors=True)
        _upload_dir = None
    logger.info("OmniStream stopped")


# ---------- App Factory ----------

def create_app() -> FastAPI:
    """Create and configure the FastAPI application."""
    app = FastAPI(
        title="OmniStream",
        description="Local media distribution platform for synchronized private audio streaming",
        version=__version__,
        lifespan=lifespan,
    )

    @app.exception_handler(ApiError)
    async def show_error(request: Request, error: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content={"status": "error", "error": error.message, "message": error.message},
        )

    # Register room routes (inject shared state)
    set_room_manager(room_manager)
    set_connection_registry(connection_registry)
    set_distributor(distributor)
    set_stream_state_provider(lambda: _play_start_event() if audio_capture.is_running else None)
    app.include_router(rooms_router)

    # ---------- Health & Info ----------

    @app.get("/api/health")
    async def health_check(request: Request) -> dict[str, Any]:
        """Whether the server is up. The host also gets details about rooms and listeners."""
        health = {"status": "ok", "version": __version__, "server_time_ms": server_time_ms()}
        if not is_host(request):
            return health
        return {
            **health,
            "local_ip": settings.local_ip,
            "public_url": settings.public_url,  # None if tunnel not active
            "audio": {
                "capturing": audio_capture.is_running,
                "source": audio_capture.source,
                "mode": audio_capture.capture_mode.value,
                "playback_position_ms": _playback_position_ms,
            },
            "distributor": distributor.get_stats(),
            "sync": sync_engine.get_all_stats(),
            "playout_delay_ms": playout.current_ms,
            "playout_needs": {cid[:8]: d for cid, d in playout.details.items()},
            "rooms": room_manager.get_stats(),
        }

    @app.get("/api/client-info")
    async def client_info(request: Request) -> dict[str, Any]:
        """What the web page needs to know before it shows anything."""
        return {
            "version": __version__,
            "can_host": is_host(request),
            "share_url": settings.share_url,
        }

    # Not async: FastAPI then runs it in a worker thread. Asking FFmpeg for its
    # devices takes a few hundred ms, which would interrupt the audio otherwise.
    @app.get("/api/system-audio/check")
    def system_audio_check() -> dict[str, Any]:
        """Check if system audio capture is available on this host.

        Returns:
            supported: True if ready to capture, False if setup needed
            instructions: Human-readable setup steps if not supported
            capture_method: Which method will be used (blackhole, pulse, dshow)
        """
        info = get_platform_info()
        if native_capture.can_build():
            # macOS 13+: captured directly, no BlackHole needed.
            return {
                "supported": True,
                "setup_required": False,
                "capture_method": "native",
                "os": info.get("os", "unknown"),
                "instructions": native_capture.PERMISSION_HELP,
            }
        return {
            "supported": info.get("system_audio_supported", False),
            "setup_required": info.get("setup_required", True),
            "capture_method": info.get("capture_method", "unknown"),
            "os": info.get("os", "unknown"),
            "instructions": info.get("instructions", ""),
        }

    @app.get("/api/rooms/discover")
    async def discover_rooms() -> dict[str, Any]:
        """Discover all rooms on this server (for LAN auto-discovery).

        Returns the same data the UDP beacon broadcasts, so clients that
        already know the server IP can get room info without listening for
        UDP beacons (useful for web clients which can't receive UDP).
        """
        rooms = room_manager.list_rooms(include_private=False)
        return {
            "service": "omnistream",
            "version": 1,
            "api_port": settings.port,
            "host_ip": settings.local_ip,
            "rooms": rooms,
        }

    @app.get("/api/sync/stats")
    async def sync_stats() -> dict[str, Any]:
        """Per-client clock sync statistics for debugging multi-client sync.

        Open this in a browser while 2+ clients are connected to see each
        client's RTT history, offset baseline, and drift detection state.
        Useful for diagnosing why clients are out of sync.
        """
        stats = sync_engine.get_all_stats()
        stats["server_time_ms"] = server_time_ms()
        stats["playback_position_ms"] = _playback_position_ms
        stats["is_playing"] = audio_capture.is_running
        return stats

    # Not async, for the same reason: the first QR code takes about half a second.
    @app.get("/api/qr")
    def generate_qr(
        room_code: str | None = Query(None, description="Room code to embed in QR"),
        invite: str | None = Query(None, description="Invite token, for invite-only rooms"),
    ) -> dict[str, Any]:
        """Generate a QR code for easy mobile access.

        When a Cloudflare Tunnel is active the QR points to the public internet
        URL so anyone can scan it from anywhere — not just devices on the LAN.
        Falls back to the Bonjour .local hostname for LAN-only mode.
        """
        import base64
        import io

        import qrcode

        # Prefer public URL.  On a LAN, raw IP addresses work on substantially
        # more phones than a bare hostname; Bonjour remains a useful fallback.
        params = {"room": room_code, "invite": invite}
        query = urlencode({key: value for key, value in params.items() if value})
        path = f"/?{query}" if query else "/"
        url = settings.share_url + path
        fallback_url = (
            url if settings.public_url
            else f"http://{settings.bonjour_hostname}:{settings.port}{path}"
        )

        img = qrcode.make(url)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        buf.seek(0)
        b64 = base64.b64encode(buf.read()).decode()

        return {
            "url": url,
            "fallback_url": fallback_url,
            "hostname": settings.hostname,
            "public_url": settings.public_url,
            "qr_png_base64": b64,
            "data_uri": f"data:image/png;base64,{b64}",
        }

    @app.get("/api/tunnel/status")
    async def tunnel_status() -> dict[str, Any]:
        """Tunnel status — useful for debugging and client share-link generation."""
        return {
            "enabled": settings.enable_tunnel,
            "active": settings.public_url is not None,
            "public_url": settings.public_url,
        }

    # ---------- Media Control ----------

    # These act on the host's computer (play its files, capture its sound), so
    # they are for the host only.

    @app.post("/api/media/load", dependencies=[Depends(require_host)])
    async def load_media(
        source: str = Query(..., description="File path, URL, or 'system' for system audio"),
    ) -> dict[str, Any]:
        """Load an audio source and start streaming.

        Pass source='system' to capture the device's audio output (whatever is playing).
        Pass a file path or URL to stream that specific media.
        """
        return await _start_stream(source)

    @app.post("/api/media/stop", dependencies=[Depends(require_host)])
    async def stop_media() -> dict[str, Any]:
        """Stop the current audio stream."""
        async with _media_lock:
            await _halt_stream()
        output_router.restore()
        return {"status": "stopped"}

    @app.get("/api/media/state", dependencies=[Depends(require_host)])
    async def media_state() -> dict[str, Any]:
        """What's playing, for the host's dashboard. Listeners get events instead."""
        return {
            "is_playing": audio_capture.is_running,
            "source": audio_capture.title,
            "path": audio_capture.source,
            "mode": audio_capture.capture_mode.value,
            "duration_ms": audio_capture.duration_ms,
            "backend": audio_capture.backend,
            # System capture has heard only silence for a while: usually the
            # Mac's sound isn't going to BlackHole, or nothing is playing.
            "capture_silent": (
                audio_capture.is_running
                and audio_capture.capture_mode == CaptureMode.SYSTEM
                and _silent_frames >= SILENCE_WARN_FRAMES
            ),
            "capture_rate": round(_capture_rate, 3) if _capture_rate is not None else None,
        }

    @app.post("/api/media/upload", dependencies=[Depends(require_host)])
    async def upload_media(request: Request) -> dict[str, Any]:
        """Upload an audio file (form field ``file``) and keep it until the server stops.

        The file is saved and prepared for streaming, but NOT started automatically.
        Call /api/media/play after this to actually start streaming.

        Accepts any audio format that FFmpeg supports (mp3, flac, wav, ogg, aac, etc.).
        """
        # Reading the form here, not in the signature, means nothing is received
        # from anyone who isn't the host.
        async with request.form() as form:
            file = form.get("file")
            if not isinstance(file, UploadFile):
                raise ApiError(422, "No file was sent.")
            try:
                path = _new_upload_path(file.filename or "")
                await asyncio.to_thread(_save_upload, file, path)
            except (OSError, ValueError) as e:
                raise ApiError(500, f"Failed to save file: {e}") from e
        return {
            "status": "ready",
            "filename": path.name,
            "path": str(path),
            "message": f"{path.name} uploaded. Click \u25b6 Start Streaming to begin.",
        }

    @app.post("/api/media/play", dependencies=[Depends(require_host)])
    async def play_media(
        source: str = Query(..., description="File path to stream"),
    ) -> dict[str, Any]:
        """Start streaming a file and broadcast a synchronized play_start event.

        All connected WebSocket clients will receive a 'play_start' message containing
        the server timestamp at which they should begin audio output. This ensures
        all listeners start playing at exactly the same moment.
        """
        return await _start_stream(source)

    # ---------- System Audio ----------

    @app.post("/api/system-audio/start", dependencies=[Depends(require_host)])
    async def start_system_audio() -> dict[str, Any]:
        """Start capturing system audio output.

        Whatever is playing on this device (Spotify, YouTube, movies, etc.)
        will be streamed to all connected clients.
        """
        return {
            **await _start_stream("system"),
            "message": "Capturing system audio output. Play something on this device!",
        }

    # ---------- Audio WebSocket ----------

    @app.websocket("/ws/audio")
    async def audio_websocket(
        websocket: WebSocket,
        user_id: str | None = Query(
            None, description="Room user_id to link this connection to the room system"
        ),
    ) -> None:
        """WebSocket endpoint for audio streaming to web clients.

        Pass ?user_id=<your_room_user_id> to link this connection to the room
        system, enabling server-push events (room_approved, room_rejected, etc.).

        The server sends binary messages containing serialized AudioPackets.
        Clients can send JSON control messages including clock sync requests.
        """
        await websocket.accept()
        is_member = user_id is not None and room_manager.get_user_room(user_id) is not None
        if user_id is None:
            if room_manager.has_restricted_room:
                # Otherwise "only people I approve" could be skipped by not joining.
                await _turn_away(websocket, "room_rejected",
                                 "The host is only letting in people who join with the room code.")
                return
        elif not is_member and not room_manager.is_waiting(user_id):
            # The room was closed or the server restarted while this page was
            # offline. It reconnects by itself and would wait here forever.
            await _turn_away(websocket, "room_closed",
                             "That room isn't open anymore. Ask the host for a new code.")
            return
        client_id = str(uuid.uuid4())
        logger.info("WebSocket client connected: %s (user_id=%s)", client_id, user_id or "anon")

        # Register with sync engine.  Only approved room members are registered
        # with the audio distributor; a pending private-room request needs a
        # socket for approval events but must not receive the stream yet.
        sync_engine.register_client(client_id)

        is_audio_member = user_id is None or is_member
        if user_id is not None:
            connection_registry.register(user_id, client_id, websocket)

        if is_audio_member:
            await distributor.add_client(client_id, websocket, anonymous=user_id is None)

        # Send initial state
        await websocket.send_json({
            "type": "connected",
            "client_id": client_id,
            "server_time": server_time_ms(),
            "audio_config": {
                "sample_rate": settings.sample_rate,
                "channels": settings.channels,
                "bit_depth": settings.bit_depth,
                "frame_duration_ms": settings.frame_duration_ms,
                "header_size": HEADER_SIZE,
            },
            "sync_config": {
                "heartbeat_interval_ms": settings.sync_heartbeat_interval_ms,
                "clock_sync_interval_s": settings.clock_sync_interval_s,
                "max_drift_ms": settings.max_drift_before_hard_resync_ms,
            },
            "is_playing": audio_capture.is_running,
            "source": audio_capture.title,
            "audio_authorized": is_audio_member,
        })

        # If audio is already streaming, tell the new client so its UI shows it.
        if audio_capture.is_running and is_audio_member:
            await websocket.send_json(_play_start_event())

        try:
            # Listen for client messages (control, sync, etc.)
            while True:
                message = await websocket.receive()

                # Starlette can return the disconnect ASGI message instead of
                # raising WebSocketDisconnect.  Exit immediately so we never
                # call receive() a second time on a closed socket.
                if message.get("type") == "websocket.disconnect":
                    break

                # Ignore binary frames on the control socket: audio only goes server→client
                if message.get("bytes") is not None:
                    logger.debug("Ignoring unexpected binary frame from %s", client_id)
                    continue

                data = message.get("text", "")
                if not data:
                    continue

                try:
                    msg = json.loads(data)
                    msg_type = msg.get("type", "")

                    if msg_type == "clock_sync_req":
                        # NTP-like clock sync — respond immediately for lowest RTT
                        response = sync_engine.handle_sync_request(client_id, msg)
                        await websocket.send_json(response)

                    elif msg_type == "ping":
                        await websocket.send_json({
                            "type": "pong",
                            "server_time": server_time_ms(),
                            "client_time": msg.get("client_time"),
                        })
                    elif msg_type == "latency_report":
                        if not distributor.has_client(client_id):
                            continue  # not let in yet, so no say in the room's delay
                        # How much delay this client needs to play without gaps
                        # (network jitter + audio buffer + headphone delay).
                        detail = {
                            k: msg[k] for k in
                            ("transit_ms", "lead_ms", "headphone_ms", "engine", "gaps")
                            if isinstance(msg.get(k), (int, float, str))
                        }
                        previous = playout.report(client_id, msg.get("need_ms"), detail=detail)
                        need = msg.get("need_ms")
                        if isinstance(need, (int, float)) and (
                            previous is None or abs(need - previous) >= 20
                        ):
                            logger.info("Client %s needs %s ms delay %s",
                                        client_id[:8], round(need), detail)
                    elif msg_type == "subscribe":
                        channel_id = msg.get("channel_id", 0)
                        await distributor.set_client_channel(client_id, channel_id)
                        await websocket.send_json({
                            "type": "subscribed",
                            "channel_id": channel_id,
                        })
                    else:
                        logger.debug("Unknown message type from %s: %s", client_id, msg_type)

                except json.JSONDecodeError:
                    logger.warning("Invalid JSON from client %s", client_id)

        except WebSocketDisconnect:
            logger.info("WebSocket client disconnected: %s", client_id)
        except Exception as e:
            logger.error("WebSocket error for %s: %s", client_id, e)
        finally:
            await distributor.remove_client(client_id)
            sync_engine.unregister_client(client_id)
            playout.remove(client_id)
            # Unlink from room system
            unregistered_user = connection_registry.unregister(client_id)
            if unregistered_user:
                logger.info("Registry: unlinked user %s on disconnect", unregistered_user[:8])

    # ---------- No-Cache Middleware for static files ----------

    class NoCacheStaticMiddleware(BaseHTTPMiddleware):
        """Force browsers to always revalidate the web client (HTML, JS, CSS).
        Prevents stale-cache bugs where old client code runs against a newer server.
        The page itself is included: a cached index.html keeps loading old markup.
        """
        async def dispatch(
            self, request: Request, call_next: RequestResponseEndpoint
        ) -> Response:
            response = await call_next(request)
            path = request.url.path
            if path == '/' or path.endswith(('.html', '.js', '.css')):
                response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
                response.headers['Pragma'] = 'no-cache'
                response.headers['Expires'] = '0'
                # Keep other sites from framing the page and tricking the host
                # into clicking its buttons.
                response.headers['X-Frame-Options'] = 'DENY'
            return response

    app.add_middleware(NoCacheStaticMiddleware)
    app.add_middleware(LocalPagesOnly)  # added last, so it runs first

    # ---------- Serve Web Client ----------

    app.mount("/", StaticFiles(directory=settings.web_client_dir, html=True), name="web-client")

    return app
