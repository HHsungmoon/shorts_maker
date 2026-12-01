"""비밀번호 재설정 링크(`accounts/resets.py`) — 운영자가 CLI 로 뽑아 전한다(결정 4)."""

from shorts_maker import accounts
from shorts_maker.accounts import resets, sessions, tokens, users

from ..support import DbTestCase, make_user

OLD, NEW = "the-old-password-1", "a-brand-new-password"


class ResetTest(DbTestCase):
    def setUp(self):
        super().setUp()
        self.user = users.create(self.conn, "kim@example.com", "김", OLD)
        self.conn.commit()

    def test_the_link_sets_a_new_password(self):
        token = resets.issue(self.conn, self.user["id"])
        self.assertEqual(resets.redeem(self.conn, token, NEW), self.user["id"])
        users.authenticate(self.conn, "kim@example.com", NEW)
        with self.assertRaises(users.BadCredentials):
            users.authenticate(self.conn, "kim@example.com", OLD)

    def test_only_the_hash_is_kept(self):
        token = resets.issue(self.conn, self.user["id"])
        stored = bytes(self.conn.execute("select token_hash from password_resets").fetchone()["token_hash"])
        self.assertEqual(stored, tokens.digest(token))

    def test_a_link_works_once(self):
        token = resets.issue(self.conn, self.user["id"])
        resets.redeem(self.conn, token, NEW)
        with self.assertRaises(accounts.Missing):
            resets.redeem(self.conn, token, "yet-another-password")
        users.authenticate(self.conn, "kim@example.com", NEW)

    def test_every_open_session_of_that_account_ends(self):
        # 🔴 재설정은 "비밀번호가 새 나갔을지 모른다" 는 상황에서도 쓰인다. 옛 세션이 남으면 바꾼 뜻이 없다.
        mine = sessions.create(self.conn, self.user["id"], 12)
        someone = sessions.create(self.conn, make_user(self.url), 12)
        resets.redeem(self.conn, resets.issue(self.conn, self.user["id"]), NEW)
        self.assertIsNone(sessions.find(self.conn, mine, None, 12))
        self.assertIsNotNone(sessions.find(self.conn, someone, None, 12))

    def test_issuing_again_kills_the_earlier_link(self):
        first = resets.issue(self.conn, self.user["id"])
        second = resets.issue(self.conn, self.user["id"])
        with self.assertRaises(accounts.Missing):
            resets.redeem(self.conn, first, NEW)
        resets.redeem(self.conn, second, NEW)

    def test_an_expired_or_made_up_link_is_missing(self):
        token = resets.issue(self.conn, self.user["id"])
        self.conn.execute("update password_resets set expires_at = now() - interval '1 second'")
        for attempt in (token, "made-up", "", None):
            with self.subTest(token=str(attempt)[:8]), self.assertRaises(accounts.Missing):
                resets.redeem(self.conn, attempt, NEW)
        users.authenticate(self.conn, "kim@example.com", OLD)

    def test_a_weak_password_leaves_the_link_usable(self):
        token = resets.issue(self.conn, self.user["id"])
        with self.assertRaises(accounts.AccountError):
            resets.redeem(self.conn, token, "short")
        resets.redeem(self.conn, token, NEW)

    def test_the_link_lives_an_hour(self):
        resets.issue(self.conn, self.user["id"])
        left = self.conn.execute(
            "select extract(epoch from expires_at - now()) as sec from password_resets"
        ).fetchone()["sec"]
        self.assertAlmostEqual(float(left), resets.TTL_MINUTES * 60, delta=5)

    def test_the_guest_account_gets_no_link(self):
        # 둘러보기 계정에 비밀번호가 생기면 누군가 그 계정의 주인이 된다.
        with self.assertRaises(accounts.Missing):
            resets.issue(self.conn, make_user(self.url, guest=True))
        with self.assertRaises(accounts.Missing):
            resets.issue(self.conn, "00000000-0000-7000-8000-000000000000")
