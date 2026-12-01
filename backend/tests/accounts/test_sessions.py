"""세션(`accounts/sessions.py`) — 쿠키의 토큰과 `sessions` 행.

서명 쿠키(2026-11-30 까지)와 다른 점은 **서버가 끊을 수 있다**는 것 하나다. 그게 실제로 되는지를 본다.
"""

from shorts_maker.accounts import sessions, tokens, workspaces

from ..support import DbTestCase, make_user

TTL = 12


class SessionTestCase(DbTestCase):
    def setUp(self):
        super().setUp()
        self.user_id = make_user(self.url, name="김")
        self.workspace_id = self.conn.execute("select id from workspaces").fetchone()["id"]

    def row(self) -> dict:
        return self.conn.execute("select * from sessions").fetchone()

    def age(self, **columns) -> None:
        """세션의 시각을 옮긴다 — `created_at = '40 days'` 는 40일 전에 로그인했다는 뜻이다."""
        sets = ", ".join(f"{name} = now() - interval '{value}'" for name, value in columns.items())
        self.conn.execute(f"update sessions set {sets}")


class CreateFindTest(SessionTestCase):
    def test_the_token_finds_the_person(self):
        token = sessions.create(self.conn, self.user_id, TTL)
        found = sessions.find(self.conn, token, None, TTL)
        self.assertEqual((found["user_id"], found["name"], found["guest"], found["role"]), (self.user_id, "김", False, None))
        self.assertEqual(found["session_id"], str(self.row()["id"]))

    def test_the_database_holds_only_the_hash(self):
        # DB 가 새도 그 값으로는 로그인하지 못한다.
        token = sessions.create(self.conn, self.user_id, TTL)
        stored = bytes(self.row()["token_hash"])
        self.assertEqual(stored, tokens.digest(token))
        self.assertNotIn(token.encode(), stored)
        self.assertIsNone(sessions.find(self.conn, stored.hex(), None, TTL))

    def test_unknown_and_empty_tokens_find_nobody(self):
        sessions.create(self.conn, self.user_id, TTL)
        for token in (None, "", "nope", tokens.new()):
            with self.subTest(token=token):
                self.assertIsNone(sessions.find(self.conn, token, None, TTL))

    def test_two_logins_are_two_sessions(self):
        first, second = sessions.create(self.conn, self.user_id, TTL), sessions.create(self.conn, self.user_id, TTL)
        self.assertNotEqual(first, second)
        self.assertEqual(len(sessions.list_for(self.conn, self.user_id)), 2)

    def test_the_role_is_read_with_the_session(self):
        token = sessions.create(self.conn, self.user_id, TTL)
        self.assertIsNone(sessions.find(self.conn, token, self.workspace_id, TTL)["role"])
        workspaces.add_member(self.conn, self.workspace_id, self.user_id, workspaces.EDITOR)
        self.assertEqual(sessions.find(self.conn, token, self.workspace_id, TTL)["role"], workspaces.EDITOR)
        # 다른 워크스페이스에서의 역할이 섞이지 않는다.
        self.assertIsNone(sessions.find(self.conn, token, "00000000-0000-7000-8000-000000000000", TTL)["role"])


class ExpiryTest(SessionTestCase):
    def test_an_expired_session_finds_nobody(self):
        token = sessions.create(self.conn, self.user_id, TTL)
        self.conn.execute("update sessions set expires_at = now() - interval '1 second'")
        self.assertIsNone(sessions.find(self.conn, token, None, TTL))

    def test_use_pushes_the_expiry_forward(self):
        # 하루 종일 작업하는 사람이 12시간마다 쫓겨나지 않는다.
        token = sessions.create(self.conn, self.user_id, TTL)
        self.age(last_seen_at="1 hour")
        self.conn.execute("update sessions set expires_at = now() + interval '5 minutes'")
        sessions.find(self.conn, token, None, TTL)
        left = self.conn.execute("select extract(epoch from expires_at - now()) as sec from sessions").fetchone()["sec"]
        self.assertGreater(left, (TTL - 1) * 3600)

    def test_a_recent_request_does_not_write(self):
        # 요청마다 쓰면 읽기 요청 전부가 쓰기가 된다. SEEN_EVERY_SEC 안에서는 건드리지 않는다.
        token = sessions.create(self.conn, self.user_id, TTL)
        before = self.row()
        sessions.find(self.conn, token, None, TTL)
        self.assertEqual(self.row(), before)

    def test_the_push_stops_at_the_maximum_age(self):
        # 처음 로그인에서 30일이 지나면 쓰고 있어도 다시 로그인한다.
        token = sessions.create(self.conn, self.user_id, TTL)
        self.age(created_at=f"{sessions.MAX_AGE_DAYS} days", last_seen_at="1 hour")
        self.conn.execute("update sessions set expires_at = now() + interval '5 minutes'")
        self.assertIsNotNone(sessions.find(self.conn, token, None, TTL))
        self.assertIsNone(sessions.find(self.conn, token, None, TTL))

    def test_a_guest_session_is_never_pushed(self):
        guest = make_user(self.url, guest=True)
        token = sessions.create(self.conn, guest, sessions.GUEST_TTL_HOURS)
        self.conn.execute("update sessions set last_seen_at = now() - interval '1 hour'")
        before = self.row()["expires_at"]
        self.assertTrue(sessions.find(self.conn, token, None, TTL)["guest"])
        self.assertEqual(self.row()["expires_at"], before)

    def test_creating_one_sweeps_the_expired(self):
        sessions.create(self.conn, self.user_id, TTL)
        self.conn.execute("update sessions set expires_at = now() - interval '1 second'")
        sessions.create(self.conn, self.user_id, TTL)
        self.assertEqual(self.conn.execute("select count(*) as n from sessions").fetchone()["n"], 1)


class EndTest(SessionTestCase):
    def test_logout_removes_the_row(self):
        token = sessions.create(self.conn, self.user_id, TTL)
        sessions.end(self.conn, token)
        self.assertIsNone(sessions.find(self.conn, token, None, TTL))
        sessions.end(self.conn, None)  # 쿠키 없이 로그아웃을 눌러도 조용히 지나간다

    def test_revoking_needs_the_owner_of_the_session(self):
        # 🔴 남의 세션 id 를 알아도 끊지 못한다.
        sessions.create(self.conn, self.user_id, TTL)
        session_id = str(self.row()["id"])
        self.assertFalse(sessions.revoke(self.conn, make_user(self.url), session_id))
        self.assertTrue(sessions.revoke(self.conn, self.user_id, session_id))
        self.assertFalse(sessions.revoke(self.conn, self.user_id, session_id))

    def test_revoke_all_can_keep_the_one_in_use(self):
        kept = sessions.create(self.conn, self.user_id, TTL)
        keep_id = sessions.find(self.conn, kept, None, TTL)["session_id"]
        other = sessions.create(self.conn, self.user_id, TTL)
        someone = sessions.create(self.conn, make_user(self.url), TTL)
        self.assertEqual(sessions.revoke_all(self.conn, self.user_id, keep=keep_id), 1)
        self.assertIsNotNone(sessions.find(self.conn, kept, None, TTL))
        self.assertIsNone(sessions.find(self.conn, other, None, TTL))
        self.assertIsNotNone(sessions.find(self.conn, someone, None, TTL))  # 남의 세션은 그대로다
        self.assertEqual(sessions.revoke_all(self.conn, self.user_id), 1)

    def test_the_listing_carries_no_token_or_hash(self):
        sessions.create(self.conn, self.user_id, TTL)
        listed = sessions.list_for(self.conn, self.user_id)[0]
        self.assertEqual(set(listed), {"id", "created_at", "last_seen_at", "expires_at"})
