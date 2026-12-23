"""Connection registry — maps room user_id → live WebSocket connection.

This is the missing link between the REST-based room system (which uses
opaque user_id strings) and the WebSocket audio stream (which assigns its
own client_id). By having a client pass its user_id as a query parameter
when opening the WebSocket, we can push room events (approve/reject/kicked)
directly to the right connection.

Usage:
    registry = ConnectionRegistry()

    # On WebSocket connect:
    registry.register(user_id="user_abc", ws_client_id="uuid-xyz", websocket=ws)

    # When host approves a join request:
    await registry.push(user_id="user_abc", message={"type": "room_approved", ...})

    # On WebSocket disconnect:
    registry.unregister(ws_client_id="uuid-xyz")
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket
from starlette.websockets import WebSocketState

logger = logging.getLogger(__name__)

# A phone that is locked or out of range accepts no data. Don't make the host's
# request (approve, close room) wait for it.
PUSH_TIMEOUT_S = 2.0


@dataclass
class RegisteredConnection:
    """A registered WebSocket connection tied to a room user."""
    user_id: str
    ws_client_id: str
    websocket: WebSocket


class ConnectionRegistry:
    """Global registry mapping room user_ids to live WebSocket connections."""

    def __init__(self) -> None:
        # user_id → connection (one active connection per user)
        self._by_user: dict[str, RegisteredConnection] = {}
        # ws_client_id → user_id (for efficient unregister on disconnect)
        self._by_ws_id: dict[str, str] = {}

    def register(self, user_id: str, ws_client_id: str, websocket: WebSocket) -> None:
        """Link a room user_id to a live WebSocket connection.

        Safe to call from an async context: mutates the dicts atomically within
        a single event-loop turn (no awaits between reads and writes).

        If the user already has an older connection registered (e.g. reconnect),
        it is replaced.
        """
        # Remove any stale mapping for this user
        old = self._by_user.get(user_id)
        if old:
            self._by_ws_id.pop(old.ws_client_id, None)
            logger.debug("Registry: replaced stale connection for user %s", user_id)

        conn = RegisteredConnection(
            user_id=user_id,
            ws_client_id=ws_client_id,
            websocket=websocket,
        )
        self._by_user[user_id] = conn
        self._by_ws_id[ws_client_id] = user_id
        logger.debug("Registry: registered user=%s ws=%s", user_id[:8], ws_client_id[:8])

    def unregister(self, ws_client_id: str) -> str | None:
        """Remove a connection by ws_client_id. Returns the user_id if found.

        Safe to call from an async context: all mutations happen within a single
        event-loop turn with no intermediate awaits.
        """
        user_id = self._by_ws_id.pop(ws_client_id, None)
        if user_id:
            # Only remove if this is still the active connection for the user
            conn = self._by_user.get(user_id)
            if conn and conn.ws_client_id == ws_client_id:
                del self._by_user[user_id]
                logger.debug("Registry: unregistered user=%s", user_id[:8])
        return user_id

    def get_user_id(self, ws_client_id: str) -> str | None:
        """Look up which user_id owns a given ws_client_id."""
        return self._by_ws_id.get(ws_client_id)

    def get_websocket(self, user_id: str) -> WebSocket | None:
        """Get the live WebSocket for a room user_id."""
        conn = self._by_user.get(user_id)
        return conn.websocket if conn else None

    def is_connected(self, user_id: str) -> bool:
        """True if this room user has the page open right now."""
        return user_id in self._by_user

    def get_ws_client_id(self, user_id: str) -> str | None:
        """Get the distributor/sync client ID associated with a room user."""
        conn = self._by_user.get(user_id)
        return conn.ws_client_id if conn else None

    async def push(self, user_id: str, message: dict[str, Any]) -> bool:
        """Push a JSON message to a specific user's WebSocket.

        Returns True if sent, False if the user has no live connection.
        """
        conn = self._by_user.get(user_id)
        if not conn:
            logger.debug("Registry: no connection for user %s (push dropped)", user_id[:8])
            return False

        try:
            if conn.websocket.client_state == WebSocketState.CONNECTED:
                async with asyncio.timeout(PUSH_TIMEOUT_S):
                    await conn.websocket.send_json(message)
                logger.debug("Registry: pushed %s to user %s", message.get("type"), user_id[:8])
                return True
            else:
                # Stale entry — clean up
                self.unregister(conn.ws_client_id)
                return False
        except Exception as e:
            logger.warning("Registry: push failed for user %s: %s", user_id[:8], e)
            self.unregister(conn.ws_client_id)
            return False

    async def push_to_all(self, message: dict[str, Any]) -> int:
        """Broadcast a JSON message to all registered users. Returns send count."""
        users = list(self._by_user.keys())
        count = 0
        for user_id in users:
            if await self.push(user_id, message):
                count += 1
        return count

    def get_stats(self) -> dict[str, Any]:
        """Get registry stats."""
        return {
            "registered_users": len(self._by_user),
            "user_ids": list(self._by_user.keys()),
        }
