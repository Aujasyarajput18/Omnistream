"""Room management API routes.

Endpoints for creating, joining, and managing rooms.
These are separate from the audio WebSocket — rooms are managed via REST.
Room events (approved, rejected, kicked) are pushed over the audio WebSocket
using the ConnectionRegistry to find the right client.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, Query

from omnistream.api.access import ApiError, require_host
from omnistream.config import settings
from omnistream.core.connection_registry import ConnectionRegistry
from omnistream.core.distributor import Distributor
from omnistream.core.room_manager import Room, RoomManager

router = APIRouter(prefix="/api/rooms", tags=["rooms"])

# Global instances (set by app factory)
room_manager: RoomManager | None = None
connection_registry: ConnectionRegistry | None = None
distributor: Distributor | None = None
stream_state_provider: Callable[[], dict[str, Any] | None] | None = None


def set_room_manager(manager: RoomManager) -> None:
    """Called by app factory to inject the room manager."""
    global room_manager
    room_manager = manager


def set_connection_registry(registry: ConnectionRegistry) -> None:
    """Called by app factory to inject the connection registry."""
    global connection_registry
    connection_registry = registry


def set_distributor(value: Distributor) -> None:
    """Called by app factory to inject the WebSocket audio distributor."""
    global distributor
    distributor = value


def set_stream_state_provider(provider: Callable[[], dict[str, Any] | None]) -> None:
    """Inject current playback state without coupling room routes to capture."""
    global stream_state_provider
    stream_state_provider = provider


def _rooms() -> RoomManager:
    if room_manager is None:
        raise ApiError(500, "Room manager not initialized")
    return room_manager


def _hosted_room(room_code: str, host_secret: str) -> Room:
    """The room with this code, if the caller is its host."""
    room = _rooms().get_room_by_code(room_code)
    if not room or room.host_secret != host_secret:
        raise ApiError(403, "Invalid room or secret")
    return room


# ==================== Room CRUD ====================

# Host only: being in any room lets you hear the stream, so if anyone could make
# one, a private room would keep nobody out.
@router.post("/create", dependencies=[Depends(require_host)])
async def create_room(
    host_name: str = Query(..., description="Display name of the host"),
    visibility: str = Query("private", description="public, private, or invite"),
    max_users: int = Query(
        settings.max_users_per_room, ge=1, description="Most people allowed, counting the host"
    ),
) -> dict[str, Any]:
    """Create a new room. Returns room info with host secret."""
    # Generate a temporary host ID (in Phase 3, this comes from the WebSocket client_id)
    host_id = f"host_{secrets.token_hex(8)}"

    try:
        return _rooms().create_room(
            host_id=host_id,
            host_name=host_name,
            visibility=visibility,
            max_users=max_users,
        )
    except ValueError as e:
        raise ApiError(400, str(e)) from e


@router.post("/join")
async def join_room(
    room_code: str = Query(..., description="Room code (e.g., MAV-42K8)"),
    display_name: str = Query(..., description="Your display name"),
    invite_token: str | None = Query(None, description="Invite token for invite-only rooms"),
) -> dict[str, Any]:
    """Join a room. May require host approval for private rooms."""
    user_id = f"user_{secrets.token_hex(8)}"

    result = _rooms().join_room(
        room_code=room_code,
        user_id=user_id,
        display_name=display_name,
        invite_token=invite_token,
    )

    if result.get("status") == "error":
        raise ApiError(400, result["message"])

    result["user_id"] = user_id
    return result


@router.post("/approve")
async def approve_join(
    room_code: str = Query(..., description="Room code"),
    user_id: str = Query(..., description="User ID to approve"),
    host_secret: str = Query(..., description="Host secret token"),
) -> dict[str, Any]:
    """Host approves a pending join request.

    Sends a 'room_approved' WebSocket event to the user if they have
    an open connection (they are in the waiting room screen).
    """
    result = _rooms().approve_join(room_code, user_id, host_secret)
    if result.get("status") == "error":
        raise ApiError(400, result["message"])

    # Push real-time notification to the waiting client
    if connection_registry:
        await connection_registry.push(user_id, {
            "type": "room_approved",
            "room": result.get("room"),
            "message": result.get("message", "You have been approved!"),
        })

        # Someone approved in the middle of a song has missed its play_start.
        now_playing = stream_state_provider() if stream_state_provider else None
        if now_playing:
            await connection_registry.push(user_id, now_playing)

        # Pending guests keep a WebSocket solely to receive the decision.
        # Promote their existing socket to the audio distributor only after
        # approval so a private room cannot leak audio before the host agrees.
        client_id = connection_registry.get_ws_client_id(user_id)
        websocket = connection_registry.get_websocket(user_id)
        if distributor and client_id and websocket:
            await distributor.add_client(client_id, websocket)

    return result


@router.post("/reject")
async def reject_join(
    room_code: str = Query(..., description="Room code"),
    user_id: str = Query(..., description="User ID to reject"),
    host_secret: str = Query(..., description="Host secret token"),
) -> dict[str, Any]:
    """Host rejects a pending join request.

    Sends a 'room_rejected' WebSocket event to the user if they have
    an open connection (they are in the waiting room screen).
    """
    result = _rooms().reject_join(room_code, user_id, host_secret)
    if result.get("status") == "error":
        raise ApiError(400, result["message"])

    # Push real-time notification to the waiting client
    if connection_registry:
        await connection_registry.push(user_id, {
            "type": "room_rejected",
            "message": result.get("message", "Your request was rejected."),
        })

    return result


@router.post("/leave")
async def leave_room(
    user_id: str = Query(..., description="Your user ID"),
) -> dict[str, Any]:
    """Leave your current room."""
    client_id = connection_registry.get_ws_client_id(user_id) if connection_registry else None
    if not _rooms().leave_room(user_id):
        raise ApiError(400, "Not in a room")
    if distributor and client_id:
        await distributor.remove_client(client_id)
    return {"status": "left"}


@router.post("/close")
async def close_room(
    room_code: str = Query(..., description="Room code"),
    host_secret: str = Query(..., description="Host secret token"),
) -> dict[str, Any]:
    """Close a room (host only). Disconnects all users."""
    room = _hosted_room(room_code, host_secret)

    # Everyone in the room, and everyone still waiting to be let in.
    user_ids = [*room.users, *room.join_requests]
    _rooms().close_room(room_code, host_secret)
    if connection_registry:
        # All at once: one unresponsive phone shouldn't keep the host waiting.
        await asyncio.gather(*(_tell_closed(connection_registry, uid) for uid in user_ids))
    return {"status": "closed"}


async def _tell_closed(registry: ConnectionRegistry, user_id: str) -> None:
    client_id = registry.get_ws_client_id(user_id)
    if distributor and client_id:
        await distributor.remove_client(client_id)
    await registry.push(user_id, {"type": "room_closed", "message": "The host closed this room."})


# ==================== Room Info ====================

@router.get("/list")
async def list_rooms() -> dict[str, Any]:
    """List all discoverable rooms on this server."""
    return {"rooms": _rooms().list_rooms()}


@router.get("/info")
async def room_info(
    room_code: str = Query(..., description="Room code"),
    host_secret: str | None = Query(
        None, description="Host secret — if provided, returns full room info"
    ),
) -> dict[str, Any]:
    """Get info about a room.

    With host_secret: returns full room info including users list.
    Without host_secret: returns public info (user count but no names).
    """
    room = _rooms().get_room_by_code(room_code)
    if not room:
        raise ApiError(404, "Room not found")

    # Return full data to the host, public data to others
    if not host_secret or room.host_secret != host_secret:
        return room.to_public_dict()
    info = room.to_host_dict()
    # People stay members when they close the page, so they can come back. Tell
    # the host who is actually there.
    for user_id, user in info["users"].items():
        user["connected"] = bool(connection_registry and connection_registry.is_connected(user_id))
    return info


@router.get("/pending")
async def pending_requests(
    room_code: str = Query(..., description="Room code"),
    host_secret: str = Query(..., description="Host secret token"),
) -> dict[str, Any]:
    """Get pending join requests for a room (host only)."""
    room = _hosted_room(room_code, host_secret)
    pending = {
        uid: {"display_name": r.display_name, "requested_at": r.requested_at}
        for uid, r in room.join_requests.items()
        if r.status.value == "pending"
    }
    return {"pending": pending, "count": len(pending)}


# ==================== Invites ====================

@router.post("/invite")
async def create_invite(
    room_code: str = Query(..., description="Room code"),
    host_secret: str = Query(..., description="Host secret token"),
    max_uses: int = Query(1, description="Max number of uses for this invite"),
) -> dict[str, Any]:
    """Create an invite token for invite-only rooms."""
    result = _rooms().create_invite(room_code, host_secret, max_uses)
    if result.get("status") == "error":
        raise ApiError(400, result["message"])
    return result
