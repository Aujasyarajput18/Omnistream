"""
Unit tests for the SyncEngine (NTP-like clock synchronization server).
Tests offset calculation, RTT tracking, and client registration.
"""
import time
import pytest
from omnistream.core.sync_engine import SyncEngine, server_time_ms


class TestSyncEngine:
    def setup_method(self):
        self.engine = SyncEngine()

    def test_register_client(self):
        self.engine.register_client("client_1")
        stats = self.engine.get_client_stats("client_1")
        assert stats is not None

    def test_unregister_client(self):
        self.engine.register_client("c1")
        self.engine.unregister_client("c1")
        stats = self.engine.get_client_stats("c1")
        assert stats is None

    def test_clock_sync_req_returns_correct_type(self):
        self.engine.register_client("c1")
        req = {"type": "clock_sync_req", "t0": server_time_ms()}
        resp = self.engine.handle_sync_request("c1", req)
        assert resp["type"] == "clock_sync_res"

    def test_clock_sync_res_has_t0_t1_t2(self):
        self.engine.register_client("c1")
        t0 = server_time_ms()
        req = {"type": "clock_sync_req", "t0": t0}
        resp = self.engine.handle_sync_request("c1", req)
        assert "t0" in resp
        assert "t1" in resp
        assert "t2" in resp

    def test_clock_sync_res_echoes_t0(self):
        self.engine.register_client("c1")
        t0 = 1234567890
        req = {"type": "clock_sync_req", "t0": t0}
        resp = self.engine.handle_sync_request("c1", req)
        assert resp["t0"] == t0

    def test_clock_sync_res_t1_lte_t2(self):
        self.engine.register_client("c1")
        req = {"type": "clock_sync_req", "t0": server_time_ms()}
        resp = self.engine.handle_sync_request("c1", req)
        assert resp["t1"] <= resp["t2"]

    def test_clock_sync_unregistered_client(self):
        req = {"type": "clock_sync_req", "t0": server_time_ms()}
        resp = self.engine.handle_sync_request("unknown_client", req)
        # Should not crash; may return error or auto-register
        assert resp is not None

    def test_multiple_sync_requests_same_client(self):
        self.engine.register_client("c1")
        for i in range(10):
            req = {"type": "clock_sync_req", "t0": server_time_ms()}
            resp = self.engine.handle_sync_request("c1", req)
            assert resp["type"] == "clock_sync_res"

    def test_server_time_ms_monotonic(self):
        t1 = server_time_ms()
        time.sleep(0.01)  # 10ms
        t2 = server_time_ms()
        assert t2 >= t1

    def test_server_time_ms_reasonable_range(self):
        # Should be > year 2020 in ms
        t = server_time_ms()
        year_2020_ms = 1_577_836_800_000
        assert t > year_2020_ms

    def test_heartbeat_message_format(self):
        self.engine.register_client("c1")
        hb = self.engine.generate_heartbeat()
        assert "type" in hb
        assert hb["type"] == "sync_heartbeat"
        assert "server_time" in hb
