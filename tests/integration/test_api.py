"""
Integration tests for the FastAPI REST API.
Uses httpx AsyncClient to test all endpoints end-to-end.
"""
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from omnistream.api.app import create_app


@pytest.fixture(scope="module")
def app():
    return create_app()


@pytest_asyncio.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


# ──────────────────────────────────────────────────────────────────────────────
# Health / Status
# ──────────────────────────────────────────────────────────────────────────────

class TestHealthEndpoints:
    async def test_health_returns_200(self, client):
        resp = await client.get("/api/health")
        assert resp.status_code == 200

    async def test_health_has_status_ok(self, client):
        resp = await client.get("/api/health")
        data = resp.json()
        assert data.get("status") == "ok"

    async def test_media_state_returns_200(self, client):
        resp = await client.get("/api/media/state")
        assert resp.status_code == 200

    async def test_system_audio_check_returns_200(self, client):
        resp = await client.get("/api/system-audio/check")
        assert resp.status_code == 200

    async def test_system_audio_check_has_supported_field(self, client):
        resp = await client.get("/api/system-audio/check")
        data = resp.json()
        assert "supported" in data

    async def test_no_duplicate_routes(self, app):
        """Regression: duplicate /api/system-audio/check caused 500 errors."""
        import inspect
        import re
        from collections import Counter

        from omnistream.api import app as app_module
        src = inspect.getsource(app_module)
        routes = re.findall(r'@app\.(get|post|websocket)\("([^"]+)"', src)
        counts = Counter(routes)
        dups = {k: v for k, v in counts.items() if v > 1}
        assert not dups, f"Duplicate routes found: {dups}"


# ──────────────────────────────────────────────────────────────────────────────
# Rooms API
# ──────────────────────────────────────────────────────────────────────────────

class TestRoomsCreate:
    async def test_create_returns_room_code(self, client):
        resp = await client.post("/api/rooms/create?host_name=TestHost&visibility=public")
        assert resp.status_code == 200
        data = resp.json()
        assert "room_code" in data
        assert len(data["room_code"]) == 8

    async def test_create_returns_host_secret(self, client):
        resp = await client.post("/api/rooms/create?host_name=TestHost&visibility=public")
        data = resp.json()
        assert "host_secret" in data
        assert len(data["host_secret"]) > 10

    async def test_create_returns_host_id(self, client):
        """Bug fix: host_id was previously missing from the response."""
        resp = await client.post("/api/rooms/create?host_name=TestHost&visibility=public")
        data = resp.json()
        assert "host_id" in data
        assert data["host_id"] != ""

    async def test_create_missing_host_name_returns_422(self, client):
        resp = await client.post("/api/rooms/create")
        assert resp.status_code == 422  # FastAPI validation error

    async def test_create_invalid_visibility_returns_error(self, client):
        resp = await client.post("/api/rooms/create?host_name=Host&visibility=banana")
        assert resp.status_code in (400, 422)

    async def test_create_multiple_rooms_unique_codes(self, client):
        codes = set()
        for i in range(5):
            resp = await client.post(f"/api/rooms/create?host_name=Host{i}&visibility=public")
            codes.add(resp.json()["room_code"])
        assert len(codes) == 5


class TestRoomsList:
    async def test_list_returns_rooms_key(self, client):
        resp = await client.get("/api/rooms/list")
        assert resp.status_code == 200
        assert "rooms" in resp.json()

    async def test_list_includes_newly_created_room(self, client):
        create_resp = await client.post("/api/rooms/create?host_name=Lister&visibility=public")
        code = create_resp.json()["room_code"]
        list_resp = await client.get("/api/rooms/list")
        codes = [r["room_code"] for r in list_resp.json()["rooms"]]
        assert code in codes


class TestRoomInfo:
    async def test_info_nonexistent_returns_404(self, client):
        resp = await client.get("/api/rooms/info?room_code=ZZZ-9999")
        assert resp.status_code == 404

    async def test_info_public_returns_public_data(self, client):
        create_resp = await client.post("/api/rooms/create?host_name=InfoTest&visibility=public")
        code = create_resp.json()["room_code"]
        resp = await client.get(f"/api/rooms/info?room_code={code}")
        assert resp.status_code == 200
        data = resp.json()
        assert data["room_code"] == code

    async def test_info_with_host_secret_returns_users(self, client):
        """Bug fix: previously host dashboard always showed empty user list."""
        create_resp = await client.post("/api/rooms/create?host_name=InfoHost&visibility=public")
        d = create_resp.json()
        code, secret = d["room_code"], d["host_secret"]
        resp = await client.get(f"/api/rooms/info?room_code={code}&host_secret={secret}")
        assert resp.status_code == 200
        data = resp.json()
        assert "users" in data
        assert len(data["users"]) >= 1  # host is a user

    async def test_info_without_secret_hides_users(self, client):
        create_resp = await client.post("/api/rooms/create?host_name=InfoHost&visibility=public")
        code = create_resp.json()["room_code"]
        resp = await client.get(f"/api/rooms/info?room_code={code}")
        data = resp.json()
        assert "users" not in data


class TestJoinFlow:
    async def _create(self, client, visibility="public"):
        resp = await client.post(f"/api/rooms/create?host_name=Host&visibility={visibility}")
        d = resp.json()
        return d["room_code"], d["host_secret"]

    async def test_join_public_returns_approved(self, client):
        code, _ = await self._create(client, "public")
        resp = await client.post(f"/api/rooms/join?room_code={code}&display_name=Alice")
        assert resp.status_code == 200
        assert resp.json()["status"] == "approved"

    async def test_join_private_returns_pending(self, client):
        code, _ = await self._create(client, "private")
        resp = await client.post(f"/api/rooms/join?room_code={code}&display_name=Alice")
        assert resp.status_code == 200
        assert resp.json()["status"] == "pending"

    async def test_join_nonexistent_room_returns_400(self, client):
        resp = await client.post("/api/rooms/join?room_code=ZZZ-9999&display_name=Alice")
        assert resp.status_code == 400

    async def test_join_returns_user_id(self, client):
        code, _ = await self._create(client, "public")
        resp = await client.post(f"/api/rooms/join?room_code={code}&display_name=Alice")
        data = resp.json()
        assert "user_id" in data

    async def test_approve_flow(self, client):
        code, secret = await self._create(client, "private")
        join_resp = await client.post(f"/api/rooms/join?room_code={code}&display_name=Bob")
        uid = join_resp.json()["user_id"]

        approve_resp = await client.post(
            f"/api/rooms/approve?room_code={code}&user_id={uid}&host_secret={secret}"
        )
        assert approve_resp.status_code == 200
        assert approve_resp.json()["status"] == "approved"

    async def test_reject_flow(self, client):
        code, secret = await self._create(client, "private")
        join_resp = await client.post(f"/api/rooms/join?room_code={code}&display_name=Eve")
        uid = join_resp.json()["user_id"]

        reject_resp = await client.post(
            f"/api/rooms/reject?room_code={code}&user_id={uid}&host_secret={secret}"
        )
        assert reject_resp.status_code == 200
        assert reject_resp.json()["status"] == "rejected"

    async def test_pending_requests_endpoint(self, client):
        code, secret = await self._create(client, "private")
        join_resp = await client.post(f"/api/rooms/join?room_code={code}&display_name=Ansh")
        uid = join_resp.json()["user_id"]

        pending_resp = await client.get(
            f"/api/rooms/pending?room_code={code}&host_secret={secret}"
        )
        assert pending_resp.status_code == 200
        data = pending_resp.json()
        assert "pending" in data
        assert uid in data["pending"]

    async def test_leave_room(self, client):
        code, _ = await self._create(client, "public")
        join_resp = await client.post(f"/api/rooms/join?room_code={code}&display_name=Leaver")
        uid = join_resp.json()["user_id"]

        leave_resp = await client.post(f"/api/rooms/leave?user_id={uid}")
        assert leave_resp.status_code == 200
        assert leave_resp.json()["status"] == "left"

    async def test_close_room(self, client):
        code, secret = await self._create(client, "public")
        close_resp = await client.post(f"/api/rooms/close?room_code={code}&host_secret={secret}")
        assert close_resp.status_code == 200
        assert close_resp.json()["status"] == "closed"

        # Verify room is gone
        info_resp = await client.get(f"/api/rooms/info?room_code={code}")
        assert info_resp.status_code == 404


# ──────────────────────────────────────────────────────────────────────────────
# Media endpoints (no FFmpeg needed — just check routing)
# ──────────────────────────────────────────────────────────────────────────────

class TestMediaEndpoints:
    async def test_media_state_has_is_streaming(self, client):
        resp = await client.get("/api/media/state")
        data = resp.json()
        # The actual key is 'is_playing' (matches audio_capture.is_running)
        assert "is_playing" in data

    async def test_media_stop_when_idle_ok(self, client):
        resp = await client.post("/api/media/stop")
        assert resp.status_code == 200
        assert resp.json()["status"] == "stopped"

    async def test_media_load_nonexistent_file_returns_400(self, client):
        resp = await client.post("/api/media/load?source=/nonexistent/fake.mp3")
        assert resp.status_code == 400
        data = resp.json()
        assert "error" in data
