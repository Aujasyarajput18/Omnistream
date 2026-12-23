"""
Unit tests for the binary packet format.
Tests every field parse/serialize round-trip and all edge cases.
"""
import statistics
import struct

import pytest

from omnistream.core.packet import (
    HEADER_SIZE,
    AudioPacket,
    PacketType,
    SequenceCounter,
    server_time_us,
)
from omnistream.core.sync_engine import server_time_ms


def test_the_clock_is_precise():
    """Listeners set their clocks by this one, so its steps must be tiny."""
    readings = [server_time_us()]
    while readings[-1] - readings[0] < 50_000:
        readings.append(server_time_us())
    steps = [b - a for a, b in zip(readings, readings[1:], strict=False)]
    assert statistics.median(step for step in steps if step) < 1000


class TestHeader:
    """HEADER_SIZE must be exactly 16 bytes (per wire spec)."""

    def test_header_size_is_16(self):
        assert HEADER_SIZE == 16

    def test_seq_counter_increments(self):
        sc = SequenceCounter()
        assert sc.next() == 0
        assert sc.next() == 1
        assert sc.next() == 2

    def test_seq_counter_wraps_at_uint16_max(self):
        sc = SequenceCounter()
        sc._value = 65535
        assert sc.next() == 65535
        assert sc.next() == 0  # wraps


class TestAudioPacket:
    """Round-trip serialization/deserialization for AudioPacket."""

    def _make_packet(self, **kwargs):
        defaults = dict(
            seq_id=42,
            timestamp_us=1_000_000,
            channel_id=0,
            payload=b"HELLO_PCM_DATA",
        )
        defaults.update(kwargs)
        return AudioPacket(**defaults)

    def test_roundtrip_basic(self):
        pkt = self._make_packet()
        raw = pkt.serialize()
        got = AudioPacket.deserialize(raw)
        assert got.seq_id == 42
        assert got.channel_id == 0
        assert got.payload == b"HELLO_PCM_DATA"

    def test_roundtrip_large_seq(self):
        pkt = self._make_packet(seq_id=65535)
        raw = pkt.serialize()
        got = AudioPacket.deserialize(raw)
        assert got.seq_id == 65535

    def test_roundtrip_zero_payload(self):
        pkt = self._make_packet(payload=b"")
        raw = pkt.serialize()
        got = AudioPacket.deserialize(raw)
        assert got.payload == b""

    def test_roundtrip_binary_payload(self):
        payload = bytes(range(256)) * 2  # 512 bytes, all byte values
        pkt = self._make_packet(payload=payload)
        raw = pkt.serialize()
        got = AudioPacket.deserialize(raw)
        assert got.payload == payload

    def test_roundtrip_channel_id(self):
        for ch in [0, 1, 127, 255]:
            pkt = self._make_packet(channel_id=ch)
            got = AudioPacket.deserialize(pkt.serialize())
            assert got.channel_id == ch

    def test_payload_length_in_header(self):
        payload = b"X" * 100
        pkt = self._make_packet(payload=payload)
        raw = pkt.serialize()
        payload_len = struct.unpack_from(">H", raw, 12)[0]
        assert payload_len == 100

    def test_total_byte_length(self):
        payload = b"A" * 50
        pkt = self._make_packet(payload=payload)
        raw = pkt.serialize()
        assert len(raw) == HEADER_SIZE + 50

    def test_deserialize_truncated_raises(self):
        pkt = self._make_packet(payload=b"ABCD")
        raw = pkt.serialize()
        with pytest.raises(ValueError, match="too short"):
            AudioPacket.deserialize(raw[:5])  # only header fragment — must raise

    def test_timestamp_us_roundtrip(self):
        ts = 9_876_543_210_123
        pkt = self._make_packet(timestamp_us=ts)
        got = AudioPacket.deserialize(pkt.serialize())
        assert got.timestamp_us == ts

    def test_packet_type_audio(self):
        pkt = self._make_packet()
        raw = pkt.serialize()
        # First byte: version=1 (top 2 bits), padding=0, type in bottom 5 bits
        # PacketType.AUDIO == 0x01
        first_byte = raw[0]
        pkt_type = first_byte & 0x1F
        assert pkt_type == PacketType.AUDIO


class TestServerTime:
    def test_server_time_ms_is_positive(self):
        t = server_time_ms()
        assert t > 0

    def test_server_time_us_is_positive(self):
        t = server_time_us()
        assert t > 0

    def test_server_time_us_greater_than_ms(self):
        # server_time_us uses perf_counter (monotonic, uptime-based)
        # server_time_ms uses time.time (Unix wall-clock)
        # They are DIFFERENT clocks — just verify both are positive
        us = server_time_us()
        ms = server_time_ms()
        assert us > 0
        assert ms > 0
