"""Room manager — handles room lifecycle, codes, and visibility modes.

Room Visibility Modes:
    PUBLIC   — Anyone with the code can join immediately
    PRIVATE  — Users request, host approves/rejects (waiting room)
    INVITE   — Host generates invite tokens, only valid tokens can join

Room Code Format: XXX-XXXX (e.g., MAV-42K8)
    3 letters + 4 alphanumeric = ~2.1 billion unique codes
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

logger = logging.getLogger(__name__)


class RoomVisibility(StrEnum):
    PUBLIC = "public"
    PRIVATE = "private"
    INVITE = "invite"


class JoinStatus(StrEnum):
    APPROVED = "approved"
    PENDING = "pending"
    REJECTED = "rejected"


@dataclass
class JoinRequest:
    """A pending request to join a private room."""
    user_id: str
    display_name: str
    requested_at: float = field(default_factory=time.time)
    status: JoinStatus = JoinStatus.PENDING


@dataclass
class RoomUser:
    """A user currently in a room."""
    user_id: str
    display_name: str
    is_host: bool = False
    joined_at: float = field(default_factory=time.time)
    channel_id: int = 0


@dataclass
class InviteToken:
    """A one-time or limited-use invite token for invite-only rooms."""
    token: str
    created_at: float = field(default_factory=time.time)
    max_uses: int = 1
    uses: int = 0
    expired: bool = False

    @property
    def is_valid(self) -> bool:
        return not self.expired and self.uses < self.max_uses


@dataclass
class Room:
    """A streaming room."""
    room_id: str
    room_code: str
    host_id: str
    host_name: str
    visibility: RoomVisibility = RoomVisibility.PRIVATE
    created_at: float = field(default_factory=time.time)
    max_users: int = 50

    # Room state
    users: dict[str, RoomUser] = field(default_factory=dict)
    join_requests: dict[str, JoinRequest] = field(default_factory=dict)
    invites: dict[str, InviteToken] = field(default_factory=dict)

    # Host secret — used to verify host operations
    host_secret: str = field(default_factory=lambda: secrets.token_urlsafe(24))

    # Media state
    is_streaming: bool = False
    media_source: str | None = None

    @property
    def user_count(self) -> int:
        return len(self.users)

    @property
    def is_full(self) -> bool:
        return self.user_count >= self.max_users

    def to_public_dict(self) -> dict[str, Any]:
        """Room info visible to anyone (for discovery)."""
        return {
            "room_id": self.room_id,
            "room_code": self.room_code,
            "host_name": self.host_name,
            "visibility": self.visibility.value,
            "user_count": self.user_count,
            "max_users": self.max_users,
            "is_streaming": self.is_streaming,
            "created_at": self.created_at,
        }

    def to_host_dict(self) -> dict[str, Any]:
        """Full room info for the host."""
        info = self.to_public_dict()
        info.update({
            "host_id": self.host_id,         # Needed by web client to set userId for WebSocket
            "host_secret": self.host_secret,
            "users": {uid: {"display_name": u.display_name, "joined_at": u.joined_at}
                      for uid, u in self.users.items()},
            "pending_requests": {
                uid: {"display_name": r.display_name, "requested_at": r.requested_at}
                for uid, r in self.join_requests.items()
                if r.status == JoinStatus.PENDING
            },
            "invites": {tok: {"max_uses": i.max_uses, "uses": i.uses, "is_valid": i.is_valid}
                        for tok, i in self.invites.items()},
        })
        return info


# Codes get read out loud and typed on phones, so leave out the characters
# people mix up: 0 and O, and 1, I and L.
_CODE_LETTERS = "ABCDEFGHJKMNPQRSTUVWXYZ"
_CODE_DIGITS = "23456789"


def _generate_room_code() -> str:
    """Generate a room code like MAV-42K8."""
    letters = ''.join(secrets.choice(_CODE_LETTERS) for _ in range(3))
    suffix = ''.join(secrets.choice(_CODE_LETTERS + _CODE_DIGITS) for _ in range(4))
    return f"{letters}-{suffix}"


def _generate_room_id() -> str:
    """Generate a unique room ID."""
    return secrets.token_urlsafe(12)


class RoomManager:
    """Manages all active rooms.

    Usage:
        manager = RoomManager()

        # Host creates a room
        room = manager.create_room("host_123", "John", visibility="private")

        # Guest tries to join
        result = manager.join_room("MAV-42K8", "guest_456", "Jane")
        # result.status == "pending" for private rooms

        # Host approves
        manager.approve_join("MAV-42K8", "guest_456", host_secret="...")
    """

    def __init__(self) -> None:
        self._rooms: dict[str, Room] = {}           # room_id -> Room
        self._code_to_id: dict[str, str] = {}       # room_code -> room_id
        self._user_to_room: dict[str, str] = {}     # user_id -> room_id

    @property
    def room_count(self) -> int:
        return len(self._rooms)

    @property
    def has_restricted_room(self) -> bool:
        """True if the host has limited who may listen (private or invite-only)."""
        return any(r.visibility != RoomVisibility.PUBLIC for r in self._rooms.values())

    def get_room_by_code(self, code: str) -> Room | None:
        """Look up a room by its public code."""
        code = code.upper().strip()
        room_id = self._code_to_id.get(code)
        if room_id:
            return self._rooms.get(room_id)
        return None

    def get_room_by_id(self, room_id: str) -> Room | None:
        return self._rooms.get(room_id)

    def get_user_room(self, user_id: str) -> Room | None:
        """Get the room a user is currently in."""
        room_id = self._user_to_room.get(user_id)
        if room_id:
            return self._rooms.get(room_id)
        return None

    def _waiting_room(self, user_id: str) -> Room | None:
        """The private room this user has asked to join, if the host hasn't answered yet."""
        for room in self._rooms.values():
            request = room.join_requests.get(user_id)
            if request and request.status == JoinStatus.PENDING:
                return room
        return None

    def is_waiting(self, user_id: str) -> bool:
        """True if this user is waiting for a host to let them in."""
        return self._waiting_room(user_id) is not None

    def list_rooms(self, include_private: bool = False) -> list[dict[str, Any]]:
        """List all discoverable rooms."""
        rooms = []
        for room in self._rooms.values():
            if room.visibility == RoomVisibility.INVITE and not include_private:
                continue  # Invite-only rooms aren't discoverable
            rooms.append(room.to_public_dict())
        return rooms

    # ==================== Room Lifecycle ====================

    def create_room(
        self,
        host_id: str,
        host_name: str,
        visibility: str = "private",
        max_users: int = 50,
    ) -> dict[str, Any]:
        """Create a new room. Returns host-level room info including secret."""
        # Generate unique code
        for _ in range(100):
            code = _generate_room_code()
            if code not in self._code_to_id:
                break
        else:
            raise RuntimeError("Failed to generate unique room code")

        room_id = _generate_room_id()
        vis = RoomVisibility(visibility)

        room = Room(
            room_id=room_id,
            room_code=code,
            host_id=host_id,
            host_name=host_name,
            visibility=vis,
            max_users=max_users,
        )

        # Add host as first user
        room.users[host_id] = RoomUser(
            user_id=host_id,
            display_name=host_name,
            is_host=True,
        )

        self._rooms[room_id] = room
        self._code_to_id[code] = room_id
        self._user_to_room[host_id] = room_id

        logger.info("Room created: %s (%s) by %s [%s]", code, room_id, host_name, vis.value)

        return room.to_host_dict()

    def close_room(self, room_code: str, host_secret: str) -> bool:
        """Close a room (host only)."""
        room = self.get_room_by_code(room_code)
        if not room or room.host_secret != host_secret:
            return False

        # Remove all user mappings
        for uid in room.users:
            self._user_to_room.pop(uid, None)

        self._code_to_id.pop(room.room_code, None)
        self._rooms.pop(room.room_id, None)

        logger.info("Room closed: %s", room_code)
        return True

    # ==================== Join Flow ====================

    def join_room(
        self,
        room_code: str,
        user_id: str,
        display_name: str,
        invite_token: str | None = None,
    ) -> dict[str, Any]:
        """Request to join a room.

        Returns:
            {"status": "approved|pending|rejected", "room": {...}, ...}
        """
        room = self.get_room_by_code(room_code)
        if not room:
            return {"status": "error", "message": "Room not found"}

        if room.is_full:
            return {"status": "error", "message": "Room is full"}

        # Already in this room?
        if user_id in room.users:
            return {
                "status": "approved",
                "room": room.to_public_dict(),
                "message": "Already in room",
            }

        # Check visibility mode
        if room.visibility == RoomVisibility.PUBLIC:
            # Auto-join
            return self._admit_user(room, user_id, display_name)

        elif room.visibility == RoomVisibility.PRIVATE:
            # Add to waiting room
            room.join_requests[user_id] = JoinRequest(
                user_id=user_id,
                display_name=display_name,
            )
            logger.info("Join request: %s (%s) → room %s", display_name, user_id, room.room_code)
            return {
                "status": "pending",
                "room": room.to_public_dict(),
                "message": "Waiting for host approval",
            }

        elif room.visibility == RoomVisibility.INVITE:
            # Validate invite token
            if not invite_token:
                return {"status": "rejected", "message": "Invite token required"}

            invite = room.invites.get(invite_token)
            if not invite or not invite.is_valid:
                return {"status": "rejected", "message": "Invalid or expired invite"}

            invite.uses += 1
            return self._admit_user(room, user_id, display_name)

        return {"status": "error", "message": "Unknown room type"}

    def approve_join(self, room_code: str, user_id: str, host_secret: str) -> dict[str, Any]:
        """Host approves a pending join request."""
        room = self.get_room_by_code(room_code)
        if not room or room.host_secret != host_secret:
            return {"status": "error", "message": "Invalid room or secret"}

        request = room.join_requests.get(user_id)
        if not request or request.status != JoinStatus.PENDING:
            return {"status": "error", "message": "No pending request for this user"}

        request.status = JoinStatus.APPROVED
        result = self._admit_user(room, user_id, request.display_name)

        logger.info("Join approved: %s → room %s", request.display_name, room.room_code)
        return result

    def reject_join(self, room_code: str, user_id: str, host_secret: str) -> dict[str, Any]:
        """Host rejects a pending join request."""
        room = self.get_room_by_code(room_code)
        if not room or room.host_secret != host_secret:
            return {"status": "error", "message": "Invalid room or secret"}

        request = room.join_requests.get(user_id)
        if not request:
            return {"status": "error", "message": "No request from this user"}

        request.status = JoinStatus.REJECTED
        logger.info("Join rejected: %s → room %s", request.display_name, room.room_code)
        return {"status": "rejected", "message": "Host rejected your request"}

    def leave_room(self, user_id: str) -> bool:
        """User leaves their current room."""
        room = self.get_user_room(user_id)
        if not room:
            # Pending private-room users are not in _user_to_room yet, but
            # they must still be able to cancel a request from another device.
            waiting_room = self._waiting_room(user_id)
            if waiting_room is None:
                return False
            waiting_room.join_requests.pop(user_id)
            logger.info("Pending join cancelled: %s → %s", user_id, waiting_room.room_code)
            return True

        room.users.pop(user_id, None)
        room.join_requests.pop(user_id, None)
        self._user_to_room.pop(user_id, None)

        logger.info("User left room: %s → %s", user_id, room.room_code)

        # If host left, close the room
        if user_id == room.host_id:
            logger.info("Host left, closing room: %s", room.room_code)
            for uid in list(room.users.keys()):
                self._user_to_room.pop(uid, None)
            self._code_to_id.pop(room.room_code, None)
            self._rooms.pop(room.room_id, None)

        return True

    # ==================== Invites ====================

    def create_invite(self, room_code: str, host_secret: str, max_uses: int = 1) -> dict[str, Any]:
        """Create an invite token for an invite-only room."""
        room = self.get_room_by_code(room_code)
        if not room or room.host_secret != host_secret:
            return {"status": "error", "message": "Invalid room or secret"}

        token = secrets.token_urlsafe(16)
        room.invites[token] = InviteToken(token=token, max_uses=max_uses)

        logger.info("Invite created for room %s: %s... (max_uses=%d)",
                    room.room_code, token[:8], max_uses)
        return {
            "status": "ok",
            "token": token,
            "max_uses": max_uses,
            "join_url": f"?room={room.room_code}&invite={token}",
        }

    # ==================== Internal ====================

    def _admit_user(self, room: Room, user_id: str, display_name: str) -> dict[str, Any]:
        """Add a user to a room."""
        room.users[user_id] = RoomUser(
            user_id=user_id,
            display_name=display_name,
        )
        self._user_to_room[user_id] = room.room_id

        # Clean up any pending request
        room.join_requests.pop(user_id, None)

        logger.info("User admitted: %s (%s) → room %s (%d/%d)",
                     display_name, user_id, room.room_code, room.user_count, room.max_users)

        return {
            "status": "approved",
            "room": room.to_public_dict(),
            "message": f"Welcome, {display_name}!",
        }

    def get_stats(self) -> dict[str, Any]:
        """Get room manager stats."""
        return {
            "total_rooms": self.room_count,
            "total_users": len(self._user_to_room),
            "rooms": [r.to_public_dict() for r in self._rooms.values()],
        }
