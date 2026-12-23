"""Clock synchronization engine for multi-client audio sync.

Implements an NTP-like protocol to synchronize clocks between server and clients.
Each client maintains a clock offset estimate so that all clients can agree on
"what time is it on the server?" — enabling them to play audio packets at the
same wall-clock moment.

Protocol (over WebSocket JSON):
    1. Client sends:  {"type": "clock_sync_req", "t0": <client_send_time_ms>}
    2. Server responds: {"type": "clock_sync_res", "t0": ...,
                         "t1": <server_recv>, "t2": <server_send>}
    3. Client receives at t3 and calculates:
        RTT = (t3 - t0) - (t2 - t1)
        offset = ((t1 - t0) + (t2 - t3)) / 2
        → server_time ≈ client_time + offset

The client keeps measuring, and uses the offset from its quickest recent
exchange: that's the most accurate one. The server flags replies that it was slow
to send (``rtt_spike``), and the client then measures again.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from statistics import median
from typing import Any

from omnistream.core.packet import server_time_us

logger = logging.getLogger(__name__)


def server_time_ms() -> float:
    """Get current server time in milliseconds (Unix wall clock).

    It matches the client's Date.now() — both are ms since Unix epoch.
    The resulting clock offset between client and server will be
    near-zero (just network propagation delay), making the Offset stat
    human-readable.
    """
    return server_time_us() / 1000


@dataclass
class SyncSample:
    """A single NTP exchange measurement."""
    t0: float          # Client send time (client's clock, Unix ms)
    t1: float          # Server receive time (server's clock, Unix ms)
    t2: float          # Server send time (server's clock, Unix ms)
    # t3 is not known server-side; client calculates RTT and offset itself
    server_processing_ms: float = 0.0   # t2 - t1

    @property
    def one_way_estimate_ms(self) -> float:
        """Estimate one-way latency from server-side timing.
        This is a lower bound: (t2 - t1) is server overhead."""
        return self.server_processing_ms


@dataclass
class ClientSyncState:
    """Per-client synchronization state tracked by the server."""
    client_id: str
    samples: list[SyncSample] = field(default_factory=list)

    # Running stats
    sync_count: int = 0
    last_sync_ms: float = 0.0          # Server time of last sync
    min_server_processing_ms: float = float('inf')

    # Drift tracking: server side can only estimate; client reports via heartbeat
    # Server emits a drift_warning in the sync response when RTT history spikes
    rtt_history: list[float] = field(default_factory=list)
    baseline_rtt_ms: float = 0.0       # Established baseline after warmup

    MAX_SAMPLES: int = 20
    MAX_RTT_HISTORY: int = 30
    WARMUP_SAMPLES: int = 5            # Samples needed before baseline is set
    RTT_SPIKE_FACTOR: float = 3.0      # Spike = RTT > baseline * this

    def record_sync(self, t0: float, t1: float, t2: float) -> dict[str, Any]:
        """Record a clock sync exchange and produce the JSON response.

        The response includes t0/t1/t2 so the client can compute:
            RTT  = (t3 - t0) - (t2 - t1)
            offset = ((t1 - t0) + (t2 - t3)) / 2
        where t3 is the client's receive time.

        Args:
            t0: Client send time in ms (from client's Date.now()).
            t1: Server receive time in ms.
            t2: Server send time in ms (measured just before returning).

        Returns:
            Dict response to send back over WebSocket.
        """
        processing = t2 - t1
        self.sync_count += 1
        self.last_sync_ms = t2

        sample = SyncSample(t0=t0, t1=t1, t2=t2, server_processing_ms=processing)
        self.samples.append(sample)
        if len(self.samples) > self.MAX_SAMPLES:
            self.samples = self.samples[-self.MAX_SAMPLES:]

        # Track server-side processing time as a proxy for RTT lower bound
        if processing < self.min_server_processing_ms:
            self.min_server_processing_ms = processing

        # Track RTT history (using server processing as proxy until we have real RTT)
        self.rtt_history.append(processing)
        if len(self.rtt_history) > self.MAX_RTT_HISTORY:
            self.rtt_history = self.rtt_history[-self.MAX_RTT_HISTORY:]

        # Establish baseline after warmup
        spike_detected = False
        if self.sync_count == self.WARMUP_SAMPLES:
            # Baseline = median of first N samples
            self.baseline_rtt_ms = median(self.rtt_history[:self.WARMUP_SAMPLES])
            logger.debug(
                "Sync baseline set for %s: %.2fms", self.client_id[:8], self.baseline_rtt_ms
            )
        elif (
            self.sync_count > self.WARMUP_SAMPLES
            and self.baseline_rtt_ms > 0
            and processing > self.baseline_rtt_ms * self.RTT_SPIKE_FACTOR
        ):
            spike_detected = True
            logger.debug(
                "Slow sync reply to client %s: %.2fms vs baseline %.2fms",
                self.client_id[:8], processing, self.baseline_rtt_ms,
            )

        response: dict[str, Any] = {
            "type": "clock_sync_res",
            "t0": t0,
            "t1": t1,
            "t2": t2,
            "sync_count": self.sync_count,
            "server_processing_ms": round(processing, 3),
        }

        if spike_detected:
            response["rtt_spike"] = True

        return response

    def get_stats(self) -> dict[str, Any]:
        """Serialize client sync state for the debug endpoint."""
        avg_proc = (
            sum(s.server_processing_ms for s in self.samples) / len(self.samples)
            if self.samples else 0.0
        )
        return {
            "client_id": self.client_id,
            "sync_count": self.sync_count,
            "last_sync_ms": round(self.last_sync_ms, 1),
            "avg_server_processing_ms": round(avg_proc, 3),
            "min_server_processing_ms": round(self.min_server_processing_ms, 3)
                if self.min_server_processing_ms != float('inf') else 0.0,
            "baseline_rtt_ms": round(self.baseline_rtt_ms, 3),
            "sample_count": len(self.samples),
            "warmed_up": self.sync_count >= self.WARMUP_SAMPLES,
        }


class SyncEngine:
    """Manages clock synchronization for all connected clients.

    Usage:
        engine = SyncEngine()

        # When client sends clock_sync_req:
        response = engine.handle_sync_request(client_id, msg)
        await ws.send_json(response)

        # Generate periodic sync heartbeats:
        heartbeat = engine.generate_heartbeat(playback_position_ms)
        # broadcast to all clients
    """

    def __init__(self) -> None:
        self._clients: dict[str, ClientSyncState] = {}

    def register_client(self, client_id: str) -> None:
        """Register a new client for sync tracking."""
        self._clients[client_id] = ClientSyncState(client_id=client_id)
        logger.debug("Sync: registered client %s", client_id[:8])

    def unregister_client(self, client_id: str) -> None:
        """Remove a client from sync tracking."""
        self._clients.pop(client_id, None)
        logger.debug("Sync: unregistered client %s", client_id[:8])

    def handle_sync_request(self, client_id: str, msg: dict[str, Any]) -> dict[str, Any]:
        """Handle a clock_sync_req from a client.

        Timestamps t1 and t2 bracket server processing — their difference
        tells the client how much server overhead to subtract from RTT.

        Args:
            client_id: The client's unique ID.
            msg: The parsed JSON message with "t0" field.

        Returns:
            Response dict to send back via WebSocket.
        """
        t1 = server_time_ms()   # Server receive time — measured FIRST
        t0 = float(msg.get("t0", 0.0))

        if client_id not in self._clients:
            self.register_client(client_id)

        state = self._clients[client_id]
        t2 = server_time_ms()   # Server send time — measured LAST (after all processing)

        return state.record_sync(t0, t1, t2)

    def generate_heartbeat(
        self,
        playback_position_ms: int = 0,
        is_playing: bool = False,
    ) -> dict[str, Any]:
        """Generate a sync heartbeat to broadcast to all clients.

        Clients use this to:
          1. Verify their clock offset is still accurate.
          2. Detect if their playback position has diverged from the server.
          3. Trigger a hard resync if drift > maxDriftMs.

        Args:
            playback_position_ms: Current media playback position.
            is_playing: Whether audio is currently streaming.
        """
        return {
            "type": "sync_heartbeat",
            "server_time": server_time_ms(),
            "playback_position_ms": playback_position_ms,
            "is_playing": is_playing,
            "client_count": len(self._clients),
        }

    def get_client_stats(self, client_id: str) -> dict[str, Any] | None:
        """Get sync statistics for a specific client."""
        state = self._clients.get(client_id)
        if state is None:
            return None
        return state.get_stats()

    def get_all_stats(self) -> dict[str, Any]:
        """Get sync stats for all clients."""
        return {
            "client_count": len(self._clients),
            "server_time_ms": round(server_time_ms(), 1),
            "clients": {
                cid: state.get_stats()
                for cid, state in self._clients.items()
            },
        }
