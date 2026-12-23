"""Audio packet distribution to connected clients.

For Phase 1, audio is relayed via WebSocket (binary frames) to web clients.
UDP distribution to native clients will be added in Phase 4 (Flutter).

The distributor maintains a set of connected WebSocket clients and
sends each audio packet as a binary WebSocket message.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from starlette.websockets import WebSocket, WebSocketState

from omnistream.core.packet import AudioPacket, SequenceCounter, server_time_us

logger = logging.getLogger(__name__)


@dataclass
class ConnectedClient:
    """A connected client receiving audio."""
    client_id: str
    websocket: WebSocket
    channel_id: int = 0
    connected_at: float = field(default_factory=time.time)
    packets_sent: int = 0
    packets_dropped: int = 0


class Distributor:
    """Distributes audio packets to connected clients.

    Phase 1: WebSocket relay (binary frames)
    Phase 4: UDP unicast per client (for Flutter/native clients)
    """

    def __init__(self) -> None:
        self._clients: dict[str, ConnectedClient] = {}
        self._seq = SequenceCounter()
        self._running = False
        self._lock = asyncio.Lock()

        # Stats
        self.total_packets_sent = 0
        self.total_bytes_sent = 0

    @property
    def client_count(self) -> int:
        return len(self._clients)

    @property
    def is_running(self) -> bool:
        return self._running

    async def add_client(self, client_id: str, websocket: WebSocket) -> None:
        """Register a new WebSocket client for audio delivery."""
        async with self._lock:
            self._clients[client_id] = ConnectedClient(
                client_id=client_id,
                websocket=websocket,
            )
        logger.info("Client added to distributor: %s (total: %d)", client_id, self.client_count)

    async def remove_client(self, client_id: str) -> None:
        """Unregister a client."""
        async with self._lock:
            if client_id in self._clients:
                del self._clients[client_id]
        logger.info("Client removed from distributor: %s (total: %d)", client_id, self.client_count)

    async def set_client_channel(self, client_id: str, channel_id: int) -> None:
        """Switch a client to a different audio channel."""
        async with self._lock:
            if client_id in self._clients:
                self._clients[client_id].channel_id = channel_id

    async def distribute_pcm(
        self, pcm_data: bytes, channel_id: int = 0, timestamp_us: int | None = None
    ) -> None:
        """Distribute a PCM audio chunk to all clients on the given channel.

        For Phase 1, we send raw PCM over WebSocket. In later phases,
        this will be Opus-encoded and sent via UDP.

        Args:
            pcm_data: Raw PCM audio data (s16le, 48kHz, stereo)
            channel_id: Which channel this audio belongs to
            timestamp_us: Server time the frame belongs to (defaults to now).
                Clients play each frame at ``timestamp + room playout delay``.
        """
        if not self._clients:
            return

        # Build the packet
        packet = AudioPacket(
            seq_id=self._seq.next(),
            timestamp_us=server_time_us() if timestamp_us is None else timestamp_us,
            channel_id=channel_id,
            payload=pcm_data,
        )
        packet_bytes = packet.serialize()

        # Send to all subscribed clients
        disconnected: list[str] = []

        async with self._lock:
            clients_snapshot = list(self._clients.items())

        for client_id, client in clients_snapshot:
            # Only send to clients subscribed to this channel
            if client.channel_id != channel_id:
                continue

            try:
                if client.websocket.client_state == WebSocketState.CONNECTED:
                    await client.websocket.send_bytes(packet_bytes)
                    client.packets_sent += 1
                    self.total_packets_sent += 1
                    self.total_bytes_sent += len(packet_bytes)
                else:
                    disconnected.append(client_id)
            except Exception as e:
                logger.warning("Failed to send to client %s: %s", client_id, e)
                disconnected.append(client_id)
                client.packets_dropped += 1

        # Clean up disconnected clients
        for client_id in disconnected:
            await self.remove_client(client_id)

    async def broadcast_json(self, data: dict[str, Any]) -> None:
        """Broadcast a JSON message to all connected clients.

        Used for sync heartbeats, playback state changes, and room events.
        Silently skips disconnected clients.
        """
        if not self._clients:
            return

        async with self._lock:
            clients_snapshot = list(self._clients.items())

        disconnected: list[str] = []
        for client_id, client in clients_snapshot:
            try:
                if client.websocket.client_state == WebSocketState.CONNECTED:
                    await client.websocket.send_json(data)
                else:
                    disconnected.append(client_id)
            except Exception:
                disconnected.append(client_id)

        for client_id in disconnected:
            await self.remove_client(client_id)

    def get_stats(self) -> dict[str, Any]:
        """Get distributor statistics."""
        return {
            "connected_clients": self.client_count,
            "total_packets_sent": self.total_packets_sent,
            "total_bytes_sent": self.total_bytes_sent,
            "sequence_number": self._seq.current,
        }
