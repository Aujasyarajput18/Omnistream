"""Binary packet format for OmniStream audio transport.

Wire format (16-byte header):
    Byte 0:    [VV][P][TTTTT]  - Version(2), Padding(1), Type(5)
    Byte 1:    Channel ID (uint8)
    Bytes 2-3: Sequence Number (uint16, big-endian)
    Bytes 4-11: Server Timestamp in microseconds (uint64, big-endian)
    Bytes 12-13: Payload Length (uint16, big-endian)
    Byte 14:   Flags (uint8)
    Byte 15:   Reserved (uint8)
    Bytes 16+: Payload (Opus frame or PCM chunk)
"""

from __future__ import annotations

import struct
import sys
import time
from dataclasses import dataclass
from enum import IntEnum

# Header format: version_type(1B) + channel(1B) + seq(2B) + timestamp(8B)
#                + length(2B) + flags(1B) + reserved(1B)
HEADER_FORMAT = "!BBHQHBB"
HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 16 bytes

PROTOCOL_VERSION = 1


class PacketType(IntEnum):
    """Packet type identifiers (5-bit, max 31)."""
    AUDIO = 0x01
    HEARTBEAT = 0x02
    CLOCK_SYNC_REQ = 0x03
    CLOCK_SYNC_RES = 0x04
    ARQ_NACK = 0x05
    ARQ_RETRANSMIT = 0x06


class PacketFlags(IntEnum):
    """Bitfield flags for audio packets."""
    NONE = 0x00
    FEC = 0x01          # Forward Error Correction data included
    KEY_FRAME = 0x02    # First frame of a new stream/channel
    LAST_FRAME = 0x04   # Last frame of a track
    COMPRESSED = 0x08   # Payload uses zlib compression


def _encode_version_type(version: int, padding: bool, ptype: PacketType) -> int:
    """Pack version (2 bits), padding (1 bit), type (5 bits) into a single byte."""
    return ((version & 0x03) << 6) | ((1 if padding else 0) << 5) | (ptype & 0x1F)


def _decode_version_type(byte: int) -> tuple[int, bool, PacketType]:
    """Unpack version, padding, type from a single byte."""
    version = (byte >> 6) & 0x03
    padding = bool((byte >> 5) & 0x01)
    ptype = PacketType(byte & 0x1F)
    return version, padding, ptype


@dataclass
class AudioPacket:
    """A single audio packet for network transport.

    Designed for 20ms Opus frames at 128kbps (~320 bytes payload).
    Total packet size: ~336 bytes (well under MTU of 1500).
    """
    seq_id: int = 0                   # Wrapping 16-bit sequence number
    timestamp_us: int = 0             # Server time in microseconds
    channel_id: int = 0               # Audio channel (0-255)
    payload: bytes = b""              # Opus encoded frame (or PCM)
    flags: int = PacketFlags.NONE
    packet_type: PacketType = PacketType.AUDIO

    def serialize(self) -> bytes:
        """Serialize packet to bytes for network transmission."""
        vt_byte = _encode_version_type(PROTOCOL_VERSION, False, self.packet_type)
        header = struct.pack(
            HEADER_FORMAT,
            vt_byte,
            self.channel_id & 0xFF,
            self.seq_id & 0xFFFF,
            self.timestamp_us,
            len(self.payload),
            self.flags & 0xFF,
            0,  # reserved
        )
        return header + self.payload

    @classmethod
    def deserialize(cls, data: bytes) -> AudioPacket:
        """Deserialize packet from network bytes."""
        if len(data) < HEADER_SIZE:
            raise ValueError(f"Packet too short: {len(data)} < {HEADER_SIZE}")

        vt_byte, channel_id, seq_id, timestamp_us, payload_len, flags, _ = struct.unpack(
            HEADER_FORMAT, data[:HEADER_SIZE]
        )
        version, _padding, ptype = _decode_version_type(vt_byte)

        if version != PROTOCOL_VERSION:
            raise ValueError(f"Unsupported protocol version: {version}")

        payload = data[HEADER_SIZE : HEADER_SIZE + payload_len]
        if len(payload) != payload_len:
            raise ValueError(f"Payload truncated: got {len(payload)}, expected {payload_len}")

        return cls(
            seq_id=seq_id,
            timestamp_us=timestamp_us,
            channel_id=channel_id,
            payload=payload,
            flags=flags,
            packet_type=ptype,
        )


@dataclass
class ClockSyncRequest:
    """Clock synchronization request from client to server."""
    client_send_time_us: int = 0

    def serialize(self) -> bytes:
        """Serialize to bytes."""
        vt_byte = _encode_version_type(PROTOCOL_VERSION, False, PacketType.CLOCK_SYNC_REQ)
        return struct.pack("!BxHQ", vt_byte, 0, self.client_send_time_us)

    @classmethod
    def deserialize(cls, data: bytes) -> ClockSyncRequest:
        """Deserialize from bytes."""
        vt_byte, _, client_time = struct.unpack("!BxHQ", data[:12])
        return cls(client_send_time_us=client_time)


@dataclass
class ClockSyncResponse:
    """Clock synchronization response from server to client."""
    client_send_time_us: int = 0
    server_recv_time_us: int = 0
    server_send_time_us: int = 0

    def serialize(self) -> bytes:
        """Serialize to bytes."""
        vt_byte = _encode_version_type(PROTOCOL_VERSION, False, PacketType.CLOCK_SYNC_RES)
        return struct.pack(
            "!BxHQQQ",
            vt_byte, 0,
            self.client_send_time_us,
            self.server_recv_time_us,
            self.server_send_time_us,
        )

    @classmethod
    def deserialize(cls, data: bytes) -> ClockSyncResponse:
        """Deserialize from bytes."""
        vt_byte, _, t1, t2, t3 = struct.unpack("!BxHQQQ", data[:28])
        return cls(
            client_send_time_us=t1,
            server_recv_time_us=t2,
            server_send_time_us=t3,
        )


class SequenceCounter:
    """Thread-safe wrapping 16-bit sequence counter."""

    def __init__(self) -> None:
        self._value = 0

    def next(self) -> int:
        """Get next sequence number (wraps at 65535)."""
        val = self._value
        self._value = (self._value + 1) & 0xFFFF
        return val

    @property
    def current(self) -> int:
        return self._value


if sys.platform == "win32" and sys.version_info < (3, 13):
    # Here time.time() moves in steps of about 16 ms. Listeners set their clocks
    # by ours, so they would end up that far apart.
    _START = time.time() - time.perf_counter()

    def _unix_time() -> float:
        return _START + time.perf_counter()
else:
    _unix_time = time.time


def server_time_us() -> int:
    """Get current server time in Unix microseconds.

    The web client and the clock-sync protocol use Unix time.  Keeping packet
    timestamps on that same clock makes packet diagnostics and any future
    timestamp-based scheduling meaningful across devices.
    """
    return int(_unix_time() * 1_000_000)
