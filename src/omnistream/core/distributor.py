"""Audio packet distribution to connected clients.

For Phase 1, audio is relayed via WebSocket (binary frames) to web clients.
UDP distribution to native clients will be added in Phase 4 (Flutter).

The distributor maintains a set of connected WebSocket clients and
sends each audio packet as a binary WebSocket message.

Every client has its own outbox and its own sending task. A phone that is locked
or walks out of Wi-Fi range stops accepting data, and sending to it blocks until
the connection times out. With a shared loop that silences the whole room.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from starlette.websockets import WebSocket, WebSocketState

from omnistream.core.packet import AudioPacket, SequenceCounter, server_time_us

logger = logging.getLogger(__name__)


# Messages one client may have waiting. 100 audio packets are 2 s of sound, which
# is more than the longest playout delay, so anything older can't be played.
MAX_BACKLOG = 100

Message = bytes | dict[str, Any]


def _is_perishable(message: Message) -> bool:
    """Audio and heartbeats are useless once late. Other events must arrive."""
    return isinstance(message, bytes) or message.get("type") == "sync_heartbeat"


@dataclass
class ConnectedClient:
    """A connected client receiving audio."""
    client_id: str
    websocket: WebSocket
    channel_id: int = 0
    anonymous: bool = False      # connected to the server without joining a room
    connected_at: float = field(default_factory=time.time)
    packets_sent: int = 0
    packets_dropped: int = 0
    outbox: deque[Message] = field(default_factory=deque)
    has_mail: asyncio.Event = field(default_factory=asyncio.Event)
    sender: asyncio.Task[None] | None = None

    def post(self, message: Message) -> None:
        """Queue a message, dropping what's too old to matter if the client is behind."""
        if len(self.outbox) >= MAX_BACKLOG:
            self.packets_dropped += sum(isinstance(m, bytes) for m in self.outbox)
            self.outbox = deque(m for m in self.outbox if not _is_perishable(m))
        self.outbox.append(message)
        self.has_mail.set()


class Distributor:
    """Distributes audio packets to connected clients.

    Phase 1: WebSocket relay (binary frames)
    Phase 4: UDP unicast per client (for Flutter/native clients)
    """

    def __init__(self) -> None:
        self._clients: dict[str, ConnectedClient] = {}
        self._seq = SequenceCounter()

        # Stats
        self.total_packets_sent = 0
        self.total_bytes_sent = 0

    @property
    def client_count(self) -> int:
        return len(self._clients)

    def has_client(self, client_id: str) -> bool:
        """True if this client is being sent the audio."""
        return client_id in self._clients

    async def add_client(
        self, client_id: str, websocket: WebSocket, anonymous: bool = False
    ) -> None:
        """Register a new WebSocket client for audio delivery."""
        self._forget(client_id)
        client = ConnectedClient(client_id=client_id, websocket=websocket, anonymous=anonymous)
        client.sender = asyncio.create_task(self._send_outbox(client))
        self._clients[client_id] = client
        logger.info("Client added to distributor: %s (total: %d)", client_id, self.client_count)

    async def remove_client(self, client_id: str) -> None:
        """Unregister a client."""
        if self._forget(client_id):
            logger.info(
                "Client removed from distributor: %s (total: %d)", client_id, self.client_count
            )

    def _forget(self, client_id: str) -> bool:
        client = self._clients.pop(client_id, None)
        if client is None:
            return False
        if client.sender is not None:
            client.sender.cancel()
        return True

    async def set_client_channel(self, client_id: str, channel_id: int) -> None:
        """Switch a client to a different audio channel."""
        if client_id in self._clients:
            self._clients[client_id].channel_id = channel_id

    async def _send_outbox(self, client: ConnectedClient) -> None:
        """Send one client's messages in order, at whatever pace it can take them."""
        try:
            while client.websocket.client_state == WebSocketState.CONNECTED:
                await client.has_mail.wait()
                while client.outbox:
                    message = client.outbox.popleft()
                    if isinstance(message, bytes):
                        await client.websocket.send_bytes(message)
                        client.packets_sent += 1
                        self.total_packets_sent += 1
                        self.total_bytes_sent += len(message)
                    else:
                        await client.websocket.send_json(message)
                client.has_mail.clear()
        except Exception as e:
            logger.warning("Failed to send to client %s: %s", client.client_id, e)
        # Reached only if the connection is gone. Its handler also removes it.
        if self._clients.get(client.client_id) is client:
            del self._clients[client.client_id]

    async def distribute_pcm(
        self,
        pcm_data: bytes,
        channel_id: int = 0,
        timestamp_us: int | None = None,
        members_only: bool = False,
    ) -> None:
        """Distribute a PCM audio chunk to all clients on the given channel.

        For Phase 1, we send raw PCM over WebSocket. In later phases,
        this will be Opus-encoded and sent via UDP.

        Args:
            pcm_data: Raw PCM audio data (s16le, 48kHz, stereo)
            channel_id: Which channel this audio belongs to
            timestamp_us: Server time the frame belongs to (defaults to now).
                Clients play each frame at ``timestamp + room playout delay``.
            members_only: Skip clients that didn't join a room.
        """
        if not self._clients:
            return

        packet = AudioPacket(
            seq_id=self._seq.next(),
            timestamp_us=server_time_us() if timestamp_us is None else timestamp_us,
            channel_id=channel_id,
            payload=pcm_data,
        )
        packet_bytes = packet.serialize()
        for client in self._clients.values():
            if client.channel_id == channel_id and not (members_only and client.anonymous):
                client.post(packet_bytes)

    async def broadcast_json(self, data: dict[str, Any], members_only: bool = False) -> None:
        """Broadcast a JSON message to all connected clients.

        Used for sync heartbeats, playback state changes, and room events.
        """
        for client in self._clients.values():
            if not (members_only and client.anonymous):
                client.post(data)

    def get_stats(self) -> dict[str, Any]:
        """Get distributor statistics."""
        return {
            "connected_clients": self.client_count,
            "total_packets_sent": self.total_packets_sent,
            "total_bytes_sent": self.total_bytes_sent,
            "sequence_number": self._seq.current,
        }
