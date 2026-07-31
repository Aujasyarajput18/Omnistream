"""Room management API routes.

Endpoints for creating, joining, and managing rooms.
These are separate from the audio WebSocket — rooms are managed via REST.
Room events (approved, rejected, kicked) are pushed over the audio WebSocket
using the ConnectionRegistry to find the right client.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from omnistream.core.connection_registry import ConnectionRegistry
from omnistream.core.distributor import Distributor
from omnistream.core.sync_engine import server_time_ms
from omnistream.core.room_manager import RoomManager

router = APIRouter(prefix="/api/rooms", tags=["rooms"])

# Global instances (set by app factory)
room_manager: RoomManager | None = None
connection_registry: ConnectionRegistry | None = None
distributor: Distributor | None = None
stream_state_provider: Callable[[], dict] | None = None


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


def set_stream_state_provider(provider: Callable[[], dict]) -> None:
    """Inject current playback state without coupling room routes to capture."""
    global stream_state_provider
    stream_state_provider = provider


# ==================== Room CRUD ====================

@router.post("/create")
async def create_room(
    host_name: str = Query(..., description="Display name of the host"),
    visibility: str = Query("private", description="public, private, or invite"),
    max_users: int = Query(50, description="Maximum users allowed"),
) -> dict:
    """Create a new room. Returns room info with host secret."""
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    # Generate a temporary host ID (in Phase 3, this comes from the WebSocket client_id)
    import secrets
    host_id = f"host_{secrets.token_hex(8)}"

    try:
        result = room_manager.create_room(
            host_id=host_id,
            host_name=host_name,
            visibility=visibility,
            max_users=max_users,
        )
        return result
    except Exception as e:
        return JSONResponse(status_code=400, content={"error": str(e)})


@router.post("/join")
async def join_room(
    room_code: str = Query(..., description="Room code (e.g., MOV-42K8)"),
    display_name: str = Query(..., description="Your display name"),
    invite_token: str | None = Query(None, description="Invite token for invite-only rooms"),
) -> dict:
    """Join a room. May require host approval for private rooms."""
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    import secrets
    user_id = f"user_{secrets.token_hex(8)}"

    result = room_manager.join_room(
        room_code=room_code,
        user_id=user_id,
        display_name=display_name,
        invite_token=invite_token,
    )

    if result.get("status") == "error":
        return JSONResponse(status_code=400, content=result)

    result["user_id"] = user_id
    return result


@router.post("/approve")
async def approve_join(
    room_code: str = Query(..., description="Room code"),
    user_id: str = Query(..., description="User ID to approve"),
    host_secret: str = Query(..., description="Host secret token"),
) -> dict:
    """Host approves a pending join request.

    Sends a 'room_approved' WebSocket event to the user if they have
    an open connection (they are in the waiting room screen).
    """
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    result = room_manager.approve_join(room_code, user_id, host_secret)
    if result.get("status") == "error":
        return JSONResponse(status_code=400, content=result)

    # Push real-time notification to the waiting client
    if connection_registry:
        await connection_registry.push(user_id, {
            "type": "room_approved",
            "room": result.get("room"),
            "message": result.get("message", "You have been approved!"),
        })

        # Pending guests keep a WebSocket solely to receive the decision.
        # Promote their existing socket to the audio distributor only after
        # approval so a private room cannot leak audio before the host agrees.
        client_id = connection_registry.get_ws_client_id(user_id)
        websocket = connection_registry.get_websocket(user_id)
        if distributor and client_id and websocket:
            await distributor.add_client(client_id, websocket)

        # A listener approved after playback has begun would otherwise wait
        # forever for the next track's play_start event.  Give that one socket
        # the same short lead-time start used for a late WebSocket connection.
        stream_state = stream_state_provider() if stream_state_provider else {}
        if websocket and stream_state.get("is_playing"):
            await websocket.send_json({
                "type": "play_start",
                "play_at_ms": server_time_ms() + 500,
                "source": stream_state.get("source"),
                "duration_ms": stream_state.get("duration_ms", 0),
                "sample_rate": stream_state.get("sample_rate"),
                "channels": stream_state.get("channels"),
            })

    return result


@router.post("/reject")
async def reject_join(
    room_code: str = Query(..., description="Room code"),
    user_id: str = Query(..., description="User ID to reject"),
    host_secret: str = Query(..., description="Host secret token"),
) -> dict:
    """Host rejects a pending join request.

    Sends a 'room_rejected' WebSocket event to the user if they have
    an open connection (they are in the waiting room screen).
    """
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    result = room_manager.reject_join(room_code, user_id, host_secret)
    if result.get("status") == "error":
        return JSONResponse(status_code=400, content=result)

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
) -> dict:
    """Leave your current room."""
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    client_id = connection_registry.get_ws_client_id(user_id) if connection_registry else None
    success = room_manager.leave_room(user_id)
    if success:
        if distributor and client_id:
            await distributor.remove_client(client_id)
        return {"status": "left"}
    return JSONResponse(status_code=400, content={"error": "Not in a room"})


@router.post("/close")
async def close_room(
    room_code: str = Query(..., description="Room code"),
    host_secret: str = Query(..., description="Host secret token"),
) -> dict:
    """Close a room (host only). Disconnects all users."""
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    room = room_manager.get_room_by_code(room_code)
    if not room or room.host_secret != host_secret:
        return JSONResponse(status_code=403, content={"error": "Invalid room or secret"})

    # Capture the active members before closing removes the room mappings.
    user_ids = list(room.users)
    success = room_manager.close_room(room_code, host_secret)
    if success:
        for user_id in user_ids:
            if connection_registry:
                await connection_registry.push(user_id, {
                    "type": "room_closed",
                    "message": "The host closed this room.",
                })
                client_id = connection_registry.get_ws_client_id(user_id)
                if distributor and client_id:
                    await distributor.remove_client(client_id)
        return {"status": "closed"}
    return JSONResponse(status_code=403, content={"error": "Invalid room or secret"})


# ==================== Room Info ====================

@router.get("/list")
async def list_rooms() -> dict:
    """List all discoverable rooms on this server."""
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    return {"rooms": room_manager.list_rooms()}


@router.get("/info")
async def room_info(
    room_code: str = Query(..., description="Room code"),
    host_secret: str | None = Query(None, description="Host secret — if provided, returns full room info"),
) -> dict:
    """Get info about a room.
    
    With host_secret: returns full room info including users list.
    Without host_secret: returns public info (user count but no names).
    """
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    room = room_manager.get_room_by_code(room_code)
    if not room:
        return JSONResponse(status_code=404, content={"error": "Room not found"})

    # Return full data to the host, public data to others
    if host_secret and room.host_secret == host_secret:
        return room.to_host_dict()
    return room.to_public_dict()


@router.get("/pending")
async def pending_requests(
    room_code: str = Query(..., description="Room code"),
    host_secret: str = Query(..., description="Host secret token"),
) -> dict:
    """Get pending join requests for a room (host only)."""
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    room = room_manager.get_room_by_code(room_code)
    if not room or room.host_secret != host_secret:
        return JSONResponse(status_code=403, content={"error": "Invalid room or secret"})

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
) -> dict:
    """Create an invite token for invite-only rooms."""
    if not room_manager:
        return JSONResponse(status_code=500, content={"error": "Room manager not initialized"})

    result = room_manager.create_invite(room_code, host_secret, max_uses)
    if result.get("status") == "error":
        return JSONResponse(status_code=400, content=result)
    return result
