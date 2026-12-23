"""Who may control OmniStream, and which web pages may talk to it."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from starlette.requests import HTTPConnection
from websockets.exceptions import InvalidStatus

from omnistream.api.access import is_host, refusal
from omnistream.config import settings
from tests.conftest import PHONE, Server

WEBSITE = {"Origin": "https://evil.example"}

HOST_ONLY = [
    ("POST", "/api/rooms/create?host_name=Eve"),
    ("POST", "/api/media/load?source=system"),
    ("POST", "/api/media/play?source=/etc/hosts"),
    ("POST", "/api/media/stop"),
    ("POST", "/api/media/upload"),
    ("GET", "/api/media/state"),
    ("POST", "/api/system-audio/start"),
]


class TestOtherWebsites:
    """A page the host has open in another tab must not be able to do anything."""

    @pytest.mark.parametrize(("method", "path"), [*HOST_ONLY, ("GET", "/api/health"), ("GET", "/")])
    def test_are_refused(self, server: Server, method: str, path: str) -> None:
        response = server.http.request(method, path, headers=WEBSITE)
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers

    def test_get_no_permission_from_a_preflight(self, server: Server) -> None:
        response = server.http.options(
            "/api/media/load", headers={**WEBSITE, "Access-Control-Request-Method": "POST"}
        )
        assert response.status_code == 403
        assert "access-control-allow-origin" not in response.headers

    def test_cannot_listen(self, server: Server) -> None:
        with pytest.raises(InvalidStatus) as refused:
            server.connect(origin="https://evil.example")
        assert refused.value.response.status_code == 403

    def test_cannot_pose_as_this_computer(self, server: Server) -> None:
        """DNS rebinding: evil.example points its own name at 127.0.0.1."""
        name = f"evil.example:{server.port}"
        response = server.get("/api/media/state", {"Host": name, "Origin": f"http://{name}"})
        assert response.status_code == 403
        assert "OMNI_ALLOWED_HOSTS=evil.example" in response.text

    def test_cannot_put_the_page_in_a_frame(self, server: Server) -> None:
        assert server.get("/").headers["x-frame-options"] == "DENY"


class TestAddressesThatWork:
    @pytest.mark.parametrize(
        "name", ["localhost", "127.0.0.1", "192.168.1.42", "[fd00::1]", "mayas-mac.local", "pc"]
    )
    def test_names_on_this_network(self, server: Server, name: str) -> None:
        assert server.get("/", {"Host": f"{name}:{server.port}"}).status_code == 200

    def test_own_domain(self, start_server: Callable[..., Server]) -> None:
        server = start_server(OMNI_ALLOWED_HOSTS="music.example.com, other.example.com")
        page = {"Host": "music.example.com", "Origin": "https://music.example.com"}
        assert server.get("/api/client-info", page).status_code == 200
        assert server.get("/api/client-info", {"Host": "evil.example"}).status_code == 403


class TestPhones:
    """Everyone else on the network can listen, and that's all."""

    @pytest.mark.parametrize(("method", "path"), HOST_ONLY)
    def test_cannot_host(self, server: Server, method: str, path: str) -> None:
        response = server.http.request(method, path, headers=PHONE)
        assert response.status_code == 403
        assert f"http://localhost:{server.port}" in response.json()["error"]

    def test_are_told_they_cannot_host(self, server: Server) -> None:
        assert server.get("/api/client-info", PHONE).json()["can_host"] is False
        assert server.get("/api/client-info").json()["can_host"] is True

    def test_can_join(self, server: Server) -> None:
        room = server.create_room("public")
        assert server.join(room)["status"] == "approved"
        server.close_room(room)

    def test_learn_nothing_about_rooms_from_the_health_check(self, server: Server) -> None:
        assert set(server.get("/api/health", PHONE).json()) == {
            "status", "version", "server_time_ms",
        }

    def test_can_host_if_the_owner_says_so(self, start_server: Callable[..., Server]) -> None:
        server = start_server("--anyone-can-host")
        assert server.get("/api/client-info", PHONE).json()["can_host"] is True
        created = server.post("/api/rooms/create", PHONE, host_name="Sam", visibility="public")
        assert created.status_code == 200


def _request(
    client: str = "127.0.0.1", server: str = "127.0.0.1", **headers: str
) -> HTTPConnection:
    headers.setdefault("host", "localhost:8000")
    return HTTPConnection({
        "type": "http",
        "headers": [(k.replace("_", "-").encode(), v.encode()) for k, v in headers.items()],
        "client": (client, 50000),
        "server": (server, 8000),
    })


class TestIsHost:
    def test_this_computer(self) -> None:
        assert is_host(_request())
        assert is_host(_request("::1", "::1", host="[::1]:8000"))

    def test_this_computer_through_its_network_address(self) -> None:
        assert is_host(_request("192.168.1.42", "192.168.1.42", host="192.168.1.42:8000"))
        assert is_host(_request("::ffff:192.168.1.42", "192.168.1.42", host="192.168.1.42:8000"))

    def test_another_device(self) -> None:
        assert not is_host(_request("192.168.1.50", "192.168.1.42", host="192.168.1.42:8000"))

    @pytest.mark.parametrize("header", ["x_forwarded_for", "x_real_ip", "forwarded"])
    def test_nobody_behind_a_proxy_on_this_computer(self, header: str) -> None:
        """Their requests arrive from this computer too, and only the header tells."""
        assert not is_host(_request(**{header: "192.168.1.50"}))

    def test_nobody_through_the_tunnel(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Tunnel requests arrive from this computer, but anyone can make them."""
        monkeypatch.setattr(settings, "public_url", "https://some-words.trycloudflare.com")
        through_tunnel = _request(host="some-words.trycloudflare.com")
        assert refusal(through_tunnel) is None
        for anyone_can_host in (False, True):
            monkeypatch.setattr(settings, "anyone_can_host", anyone_can_host)
            assert not is_host(through_tunnel)
            assert not is_host(_request(cf_connecting_ip="203.0.113.9"))
