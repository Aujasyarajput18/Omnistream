"""UDP discovery beacon — broadcasts server presence on the local network.

Sends a JSON beacon via UDP broadcast every 3 seconds so that clients
on the same WiFi/LAN can discover the OmniStream server without needing
to know its IP address in advance.

Beacon payload (JSON):
    {
        "service": "omnistream",
        "version": 1,
        "api_port": 8000,
        "host_ip": "192.168.1.42",
        "rooms": [{"code": "MAV-42K8", "name": "John's Room", ...}]
    }

Clients listen on UDP port 45353 for these beacons and automatically
populate their server list / room discovery UI.

Usage:
    beacon = DiscoveryBeacon(api_port=8000, room_manager=manager)
    await beacon.start()
    # ...
    await beacon.stop()
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import socket
import time
from typing import TYPE_CHECKING, Any

from omnistream.config import settings

if TYPE_CHECKING:
    from omnistream.core.room_manager import RoomManager

logger = logging.getLogger(__name__)

BEACON_PORT = 45353     # Custom port for OmniStream discovery (5353 is reserved for mDNS/Bonjour)
BEACON_INTERVAL = 3.0   # seconds between broadcasts


def _get_local_ip() -> str:
    """Get the machine's LAN IP address."""
    return settings.local_ip


def _get_broadcast_address() -> str:
    """Get the broadcast address for the local subnet."""
    local_ip = _get_local_ip()
    if ":" in local_ip:
        # IPv6 link-local all-nodes multicast
        return "ff02::1"
    parts = local_ip.split(".")
    if len(parts) == 4:
        parts[-1] = "255"
        return ".".join(parts)
    return "255.255.255.255"


class DiscoveryBeacon:
    """Broadcasts server presence on the LAN via UDP.

    Clients listen on the same port and learn the server's IP, port,
    and available rooms without the user needing to type an IP address.
    """

    def __init__(self, api_port: int, room_manager: RoomManager | None = None) -> None:
        self._api_port = api_port
        self._room_manager = room_manager
        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._local_ip = _get_local_ip()
        self._broadcast_addr = _get_broadcast_address()

    async def start(self) -> None:
        """Start broadcasting beacons."""
        self._running = True
        self._task = asyncio.create_task(self._broadcast_loop())
        logger.info(
            "Discovery beacon started: broadcasting to %s:%d every %.0fs",
            self._broadcast_addr, BEACON_PORT, BEACON_INTERVAL,
        )

    async def stop(self) -> None:
        """Stop broadcasting."""
        self._running = False
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        logger.info("Discovery beacon stopped")

    async def _broadcast_loop(self) -> None:
        """Loop: build beacon payload and broadcast every interval."""
        try:
            while self._running:
                payload = self._build_payload()
                await self._send_beacon(payload)
                await asyncio.sleep(BEACON_INTERVAL)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            logger.error("Beacon loop error: %s", e, exc_info=True)

    def _build_payload(self) -> bytes:
        """Build the JSON beacon payload."""
        rooms = []
        if self._room_manager is not None:
            rooms = self._room_manager.list_rooms(include_private=False)

        data = {
            "service": "omnistream",
            "version": 1,
            "api_port": self._api_port,
            "host_ip": self._local_ip,
            "timestamp": time.time(),
            "rooms": rooms,
        }
        return json.dumps(data, separators=(",", ":")).encode("utf-8")

    async def _send_beacon(self, payload: bytes) -> None:
        """Send a single UDP broadcast/multicast packet."""
        loop = asyncio.get_event_loop()

        def _send() -> None:
            try:
                if ":" in self._broadcast_addr:
                    # IPv6 multicast socket
                    sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
                    sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_MULTICAST_HOPS, 1)
                else:
                    # IPv4 broadcast socket
                    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)

                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.settimeout(1.0)
                sock.sendto(payload, (self._broadcast_addr, BEACON_PORT))
                sock.close()
            except OSError as e:
                logger.debug("Beacon send failed: %s", e)

        # Run the blocking socket in a thread pool to avoid blocking the event loop
        await loop.run_in_executor(None, _send)


class DiscoveryListener:
    """Listens for OmniStream beacons on the LAN.

    For use in test utilities or future CLI tools that need to
    discover servers without knowing their IP.
    """

    def __init__(self) -> None:
        self._servers: dict[str, dict[str, Any]] = {}  # host_ip → beacon payload

    async def scan(self, timeout: float = 5.0) -> list[dict[str, Any]]:
        """Scan for servers for `timeout` seconds and return discovered servers.

        Args:
            timeout: How long to listen for beacons (seconds).

        Returns:
            List of beacon payloads from discovered servers.
        """
        loop = asyncio.get_event_loop()

        def _listen() -> list[dict[str, Any]]:
            servers: dict[str, dict[str, Any]] = {}
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.settimeout(timeout)
                sock.bind(("", BEACON_PORT))

                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    try:
                        data, addr = sock.recvfrom(4096)
                        payload = json.loads(data.decode("utf-8"))
                        if payload.get("service") == "omnistream":
                            host_ip = payload.get("host_ip", addr[0])
                            servers[host_ip] = payload
                    except (OSError, json.JSONDecodeError):
                        break
                sock.close()
            except OSError as e:
                logger.debug("Discovery scan failed: %s", e)
            return list(servers.values())

        return await loop.run_in_executor(None, _listen)
