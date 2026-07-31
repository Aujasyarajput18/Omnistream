"""Room, User, and Session data models for OmniStream."""

from __future__ import annotations

import secrets
import string
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class RoomVisibility(str, Enum):
    """Room access control mode."""
    PUBLIC = "public"    # Anyone with code joins immediately
    PRIVATE = "private"  # Users enter waiting room, host approves
    INVITE = "invite"    # Host generates invite tokens


class UserRole(str, Enum):
    """User role within a room."""
    HOST = "host"
    LISTENER = "listener"


class UserStatus(str, Enum):
    """Connection status of a user."""
    CONNECTED = "connected"
    PENDING = "pending"       # In waiting room (private rooms)
    DISCONNECTED = "disconnected"
    KICKED = "kicked"


class PlaybackState(str, Enum):
    """Media playback state."""
    IDLE = "idle"
    PLAYING = "playing"
    PAUSED = "paused"


def _generate_room_code() -> str:
    """Generate a memorable room code like 'MOV-42K8'."""
    prefix = "".join(secrets.choice(string.ascii_uppercase) for _ in range(3))
    suffix = "".join(secrets.choice(string.ascii_uppercase + string.digits) for _ in range(4))
    return f"{prefix}-{suffix}"


def _generate_secret() -> str:
    """Generate a cryptographically secure secret token."""
    return secrets.token_urlsafe(32)


def _generate_id() -> str:
    """Generate a unique identifier."""
    return str(uuid.uuid4())


@dataclass
class User:
    """A user connected (or pending) in a room."""
    id: str = field(default_factory=_generate_id)
    username: str = ""
    role: UserRole = UserRole.LISTENER
    status: UserStatus = UserStatus.CONNECTED
    session_token: str = field(default_factory=_generate_secret)
    channel_id: int = 0
    ip_address: str = ""
    connected_at: float = field(default_factory=time.time)
    last_heartbeat: float = field(default_factory=time.time)

    # Client audio endpoint (for UDP audio delivery)
    audio_addr: tuple[str, int] | None = None

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize user info visible to other room members."""
        return {
            "id": self.id,
            "username": self.username,
            "role": self.role.value,
            "status": self.status.value,
            "channel_id": self.channel_id,
        }


@dataclass
class Invite:
    """An invite token for INVITE-mode rooms."""
    token: str = field(default_factory=lambda: f"inv_{secrets.token_urlsafe(16)}")
    max_uses: int = 1
    uses: int = 0
    expires_at: float | None = None  # Unix timestamp, None = no expiry
    created_at: float = field(default_factory=time.time)

    @property
    def is_valid(self) -> bool:
        """Check if invite is still usable."""
        if self.uses >= self.max_uses:
            return False
        if self.expires_at is not None and time.time() > self.expires_at:
            return False
        return True


@dataclass
class MediaState:
    """Current playback state of a room's media source."""
    state: PlaybackState = PlaybackState.IDLE
    source_path: str | None = None
    source_name: str | None = None
    duration_ms: int = 0
    position_ms: int = 0
    started_at: float | None = None  # When playback started (server clock)

    def to_dict(self) -> dict[str, Any]:
        """Serialize media state."""
        return {
            "state": self.state.value,
            "source_name": self.source_name,
            "duration_ms": self.duration_ms,
            "position_ms": self.position_ms,
        }


@dataclass
class Channel:
    """An audio channel within a room (for multi-channel/silent disco mode)."""
    id: int = 0
    name: str = "Main"
    description: str = ""
    listener_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        """Serialize channel info."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "listener_count": self.listener_count,
        }


@dataclass
class Room:
    """A streaming room managed by a host."""
    id: str = field(default_factory=_generate_id)
    code: str = field(default_factory=_generate_room_code)
    name: str = "Untitled Room"
    host_id: str = ""
    host_secret: str = field(default_factory=_generate_secret)
    visibility: RoomVisibility = RoomVisibility.PRIVATE

    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_activity: float = field(default_factory=time.time)

    # User management
    users: dict[str, User] = field(default_factory=dict)       # user_id → User
    pending: dict[str, User] = field(default_factory=dict)     # user_id → User (waiting room)
    invites: dict[str, Invite] = field(default_factory=dict)   # token → Invite

    # Audio
    channels: list[Channel] = field(default_factory=lambda: [Channel()])
    media_state: MediaState = field(default_factory=MediaState)

    # Settings
    max_users: int = 50

    def touch(self) -> None:
        """Update last activity timestamp."""
        self.last_activity = time.time()

    @property
    def user_count(self) -> int:
        """Number of connected users (excluding pending)."""
        return sum(1 for u in self.users.values() if u.status == UserStatus.CONNECTED)

    @property
    def is_full(self) -> bool:
        """Check if room is at capacity."""
        return self.user_count >= self.max_users

    def get_host(self) -> User | None:
        """Get the host user."""
        return self.users.get(self.host_id)

    def find_user_by_session(self, session_token: str) -> User | None:
        """Find a user by their session token."""
        for user in self.users.values():
            if user.session_token == session_token:
                return user
        return None

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize room info visible to anyone (pre-join)."""
        return {
            "code": self.code,
            "name": self.name,
            "visibility": self.visibility.value,
            "user_count": self.user_count,
            "max_users": self.max_users,
            "channels": [c.to_dict() for c in self.channels],
        }

    def to_member_dict(self) -> dict[str, Any]:
        """Serialize room info visible to members (post-join)."""
        return {
            **self.to_public_dict(),
            "id": self.id,
            "users": [u.to_public_dict() for u in self.users.values()
                       if u.status == UserStatus.CONNECTED],
            "media": self.media_state.to_dict(),
        }
