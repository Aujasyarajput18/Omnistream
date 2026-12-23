"""
Unit tests for RoomManager — covers the full room lifecycle:
create → join → approve/reject → leave → close, plus edge cases.
"""
import pytest

from omnistream.core.room_manager import JoinStatus, RoomManager, _generate_room_code


class TestCreateRoom:
    def setup_method(self):
        self.mgr = RoomManager()

    def test_create_returns_host_id(self):
        result = self.mgr.create_room("host_1", "Alice", "public")
        assert "host_id" in result
        assert result["host_id"] == "host_1"

    def test_create_returns_room_code(self):
        result = self.mgr.create_room("host_1", "Alice", "public")
        code = result["room_code"]
        assert isinstance(code, str)
        # Format: ABC-WXYZ
        assert len(code) == 8
        assert code[3] == "-"

    def test_codes_have_no_characters_that_look_alike(self):
        """People read codes out loud and type them on phones."""
        codes = {_generate_room_code() for _ in range(500)}
        assert not set("".join(codes)) & set("0O1IL")

    def test_create_returns_host_secret(self):
        result = self.mgr.create_room("host_1", "Alice", "public")
        assert "host_secret" in result
        assert len(result["host_secret"]) > 10

    def test_create_visibility_public(self):
        result = self.mgr.create_room("h", "Host", "public")
        assert result["visibility"] == "public"

    def test_create_visibility_private(self):
        result = self.mgr.create_room("h", "Host", "private")
        assert result["visibility"] == "private"

    def test_create_visibility_invite(self):
        result = self.mgr.create_room("h", "Host", "invite")
        assert result["visibility"] == "invite"

    def test_create_invalid_visibility_raises(self):
        with pytest.raises(ValueError, match="banana"):
            self.mgr.create_room("h", "Host", "banana")

    def test_create_host_is_first_user(self):
        result = self.mgr.create_room("h1", "Bob", "public")
        code = result["room_code"]
        room = self.mgr.get_room_by_code(code)
        assert "h1" in room.users
        assert room.users["h1"].display_name == "Bob"
        assert room.users["h1"].is_host is True

    def test_create_sets_user_count_to_1(self):
        result = self.mgr.create_room("h1", "Bob", "public")
        assert result["user_count"] == 1

    def test_create_room_code_unique_across_multiple(self):
        codes = set()
        for i in range(20):
            r = self.mgr.create_room(f"host_{i}", f"Host{i}", "public")
            codes.add(r["room_code"])
        assert len(codes) == 20  # all unique

    def test_get_room_by_code_works(self):
        result = self.mgr.create_room("h", "Host", "public")
        code = result["room_code"]
        room = self.mgr.get_room_by_code(code)
        assert room is not None
        assert room.room_code == code

    def test_get_room_by_code_case_insensitive(self):
        result = self.mgr.create_room("h", "Host", "public")
        code = result["room_code"]
        room = self.mgr.get_room_by_code(code.lower())
        assert room is not None

    def test_get_nonexistent_room_returns_none(self):
        assert self.mgr.get_room_by_code("ZZZ-9999") is None


class TestJoinRoom:
    def setup_method(self):
        self.mgr = RoomManager()

    def _make_public_room(self):
        r = self.mgr.create_room("h", "Host", "public")
        return r["room_code"], r["host_secret"]

    def _make_private_room(self):
        r = self.mgr.create_room("h", "Host", "private")
        return r["room_code"], r["host_secret"]

    def test_join_public_auto_approved(self):
        code, _ = self._make_public_room()
        result = self.mgr.join_room(code, "u1", "Alice")
        assert result["status"] == "approved"

    def test_join_public_adds_to_users(self):
        code, _ = self._make_public_room()
        self.mgr.join_room(code, "u1", "Alice")
        room = self.mgr.get_room_by_code(code)
        assert "u1" in room.users

    def test_join_public_user_count_increases(self):
        code, _ = self._make_public_room()
        self.mgr.join_room(code, "u1", "Alice")
        room = self.mgr.get_room_by_code(code)
        assert room.user_count == 2  # host + Alice

    def test_join_private_is_pending(self):
        code, _ = self._make_private_room()
        result = self.mgr.join_room(code, "u1", "Alice")
        assert result["status"] == "pending"

    def test_join_private_not_in_users_yet(self):
        code, _ = self._make_private_room()
        self.mgr.join_room(code, "u1", "Alice")
        room = self.mgr.get_room_by_code(code)
        assert "u1" not in room.users

    def test_join_private_appears_in_join_requests(self):
        code, _ = self._make_private_room()
        self.mgr.join_room(code, "u1", "Alice")
        room = self.mgr.get_room_by_code(code)
        assert "u1" in room.join_requests
        assert room.join_requests["u1"].status == JoinStatus.PENDING

    def test_join_nonexistent_room(self):
        result = self.mgr.join_room("ZZZ-9999", "u1", "Alice")
        assert result["status"] == "error"

    def test_join_already_in_room(self):
        code, _ = self._make_public_room()
        self.mgr.join_room(code, "u1", "Alice")
        result = self.mgr.join_room(code, "u1", "Alice")  # join again
        assert result["status"] == "approved"  # re-entry is OK

    def test_join_full_room(self):
        r = self.mgr.create_room("h", "Host", "public", max_users=1)
        code = r["room_code"]
        result = self.mgr.join_room(code, "u1", "Alice")
        assert result["status"] == "error"
        assert "full" in result["message"].lower()

    def test_join_invite_without_token(self):
        r = self.mgr.create_room("h", "Host", "invite")
        code = r["room_code"]
        result = self.mgr.join_room(code, "u1", "Alice")
        assert result["status"] == "rejected"

    def test_join_invite_with_valid_token(self):
        r = self.mgr.create_room("h", "Host", "invite")
        code, secret = r["room_code"], r["host_secret"]
        inv = self.mgr.create_invite(code, secret, max_uses=1)
        token = inv["token"]
        result = self.mgr.join_room(code, "u1", "Alice", invite_token=token)
        assert result["status"] == "approved"

    def test_join_invite_exhausted_token_rejected(self):
        r = self.mgr.create_room("h", "Host", "invite")
        code, secret = r["room_code"], r["host_secret"]
        inv = self.mgr.create_invite(code, secret, max_uses=1)
        token = inv["token"]
        self.mgr.join_room(code, "u1", "Alice", invite_token=token)
        result = self.mgr.join_room(code, "u2", "Bob", invite_token=token)
        assert result["status"] == "rejected"


class TestApproveRejectFlow:
    def setup_method(self):
        self.mgr = RoomManager()
        r = self.mgr.create_room("h", "Host", "private")
        self.code = r["room_code"]
        self.secret = r["host_secret"]
        self.mgr.join_room(self.code, "u1", "Alice")

    def test_approve_moves_user_to_members(self):
        result = self.mgr.approve_join(self.code, "u1", self.secret)
        assert result["status"] == "approved"
        room = self.mgr.get_room_by_code(self.code)
        assert "u1" in room.users

    def test_approve_wrong_secret_fails(self):
        result = self.mgr.approve_join(self.code, "u1", "wrongsecret")
        assert result["status"] == "error"

    def test_approve_nonexistent_user_fails(self):
        result = self.mgr.approve_join(self.code, "nobody", self.secret)
        assert result["status"] == "error"

    def test_reject_keeps_user_out_of_members(self):
        result = self.mgr.reject_join(self.code, "u1", self.secret)
        assert result["status"] == "rejected"
        room = self.mgr.get_room_by_code(self.code)
        assert "u1" not in room.users

    def test_reject_marks_request_as_rejected(self):
        self.mgr.reject_join(self.code, "u1", self.secret)
        room = self.mgr.get_room_by_code(self.code)
        assert room.join_requests["u1"].status == JoinStatus.REJECTED

    def test_reject_wrong_secret_fails(self):
        result = self.mgr.reject_join(self.code, "u1", "wrong")
        assert result["status"] == "error"

    def test_approve_after_reject_fails(self):
        self.mgr.reject_join(self.code, "u1", self.secret)
        result = self.mgr.approve_join(self.code, "u1", self.secret)
        assert result["status"] == "error"  # no longer pending


class TestLeaveAndClose:
    def setup_method(self):
        self.mgr = RoomManager()
        r = self.mgr.create_room("h", "Host", "public")
        self.code = r["room_code"]
        self.secret = r["host_secret"]
        self.mgr.join_room(self.code, "u1", "Alice")

    def test_leave_removes_user(self):
        success = self.mgr.leave_room("u1")
        assert success is True
        room = self.mgr.get_room_by_code(self.code)
        assert "u1" not in room.users

    def test_leave_unknown_user_returns_false(self):
        assert self.mgr.leave_room("nobody") is False

    def test_pending_user_can_cancel_join(self):
        private = self.mgr.create_room("private_host", "Private Host", "private")
        self.mgr.join_room(private["room_code"], "pending_user", "Guest")

        assert self.mgr.leave_room("pending_user") is True
        room = self.mgr.get_room_by_code(private["room_code"])
        assert "pending_user" not in room.join_requests

    def test_close_room_removes_room(self):
        success = self.mgr.close_room(self.code, self.secret)
        assert success is True
        assert self.mgr.get_room_by_code(self.code) is None

    def test_close_room_wrong_secret_fails(self):
        success = self.mgr.close_room(self.code, "wrong")
        assert success is False
        assert self.mgr.get_room_by_code(self.code) is not None


class TestHostDict:
    def test_to_host_dict_has_all_required_keys(self):
        mgr = RoomManager()
        r = mgr.create_room("h1", "Host", "private")
        room = mgr.get_room_by_code(r["room_code"])
        d = room.to_host_dict()
        for key in ["host_id", "host_secret", "users", "pending_requests", "room_code", "room_id",
                    "host_name", "visibility", "user_count", "max_users", "is_streaming"]:
            assert key in d, f"Missing key: {key}"

    def test_to_public_dict_hides_secret(self):
        mgr = RoomManager()
        r = mgr.create_room("h1", "Host", "public")
        room = mgr.get_room_by_code(r["room_code"])
        d = room.to_public_dict()
        assert "host_secret" not in d
        assert "users" not in d  # not in public dict

    def test_host_dict_users_after_approve(self):
        mgr = RoomManager()
        r = mgr.create_room("h1", "Host", "private")
        code, secret = r["room_code"], r["host_secret"]
        mgr.join_room(code, "u1", "Alice")
        mgr.approve_join(code, "u1", secret)
        room = mgr.get_room_by_code(code)
        d = room.to_host_dict()
        assert "u1" in d["users"]
        assert d["user_count"] == 2


class TestListRooms:
    def test_list_shows_public_rooms(self):
        mgr = RoomManager()
        mgr.create_room("h1", "Host", "public")
        rooms = mgr.list_rooms()
        assert len(rooms) == 1

    def test_list_hides_invite_rooms(self):
        mgr = RoomManager()
        mgr.create_room("h1", "Host", "invite")
        rooms = mgr.list_rooms(include_private=False)
        assert len(rooms) == 0

    def test_list_shows_private_rooms(self):
        mgr = RoomManager()
        mgr.create_room("h1", "Host", "private")
        rooms = mgr.list_rooms()
        assert len(rooms) == 1  # private is discoverable, invite is not
