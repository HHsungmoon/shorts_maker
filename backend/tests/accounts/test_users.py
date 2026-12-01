"""계정(`accounts/users.py`) — 만들기 · 로그인 확인 · 비밀번호 변경 · 정지 · 둘러보기 계정."""

import psycopg

from shorts_maker import accounts
from shorts_maker.accounts import passwords, sessions, users

from ..support import DbTestCase

PASSWORD = "correct-horse-battery"


class CreateTest(DbTestCase):
    def test_the_email_is_stored_trimmed_and_lowercased(self):
        user = users.create(self.conn, "  Kim@Example.COM ", "  김  철수 ", PASSWORD)
        self.assertEqual((user["email"], user["name"]), ("kim@example.com", "김 철수"))
        self.assertEqual(users.by_email(self.conn, "KIM@example.com")["id"], user["id"])

    def test_nothing_it_returns_carries_the_hash(self):
        user = users.create(self.conn, "kim@example.com", "김", PASSWORD)
        for found in (user, users.get(self.conn, user["id"]), users.by_email(self.conn, "kim@example.com"),
                      *users.everyone(self.conn), users.authenticate(self.conn, "kim@example.com", PASSWORD)):
            self.assertNotIn("password_hash", found)
        stored = self.conn.execute("select password_hash from users").fetchone()["password_hash"]
        self.assertNotIn(PASSWORD, stored)

    def test_the_same_email_twice_is_a_conflict_whatever_its_case(self):
        users.create(self.conn, "kim@example.com", "김", PASSWORD)
        with self.assertRaises(accounts.Conflict):
            users.create(self.conn, "KIM@example.com", "다른 김", PASSWORD)

    def test_bad_input_is_refused_before_anything_is_hashed(self):
        for email, name, password in (
            ("not-an-email", "김", PASSWORD), ("a@b", "김", PASSWORD), ("", "김", PASSWORD),
            ("kim@example.com", "", PASSWORD), ("kim@example.com", "가" * 61, PASSWORD),
            ("kim@example.com", "김", "short"),
        ):
            with self.subTest(email=email, name=name[:4], password=password[:5]):
                with self.assertRaises(accounts.AccountError):
                    users.create(self.conn, email, name, password)
        self.assertEqual(users.everyone(self.conn), [])

    def test_the_schema_refuses_an_email_that_is_not_lowercase(self):
        # 코드가 소문자로 바꾸지만, 다른 경로로 들어온 `Kim@…` 과 `kim@…` 이 두 계정이 되면 로그인이 갈린다.
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("insert into users (email, name) values ('Kim@example.com', '김')")


class GuestTest(DbTestCase):
    def test_there_is_one_guest_and_it_has_no_email_or_password(self):
        guest = users.create_guest(self.conn)
        self.assertTrue(guest["guest"])
        self.assertIsNone(guest["email"])
        self.assertIsNone(self.conn.execute("select password_hash from users").fetchone()["password_hash"])
        with self.assertRaises(accounts.Conflict):
            users.create_guest(self.conn)

    def test_the_schema_refuses_a_guest_with_a_password(self):
        # 둘러보기 계정에 비밀번호가 생기면 누군가 그 계정의 주인이 된다.
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("insert into users (name, guest, password_hash) values ('둘러보기', true, 'x')")

    def test_the_schema_refuses_a_person_without_an_email(self):
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("insert into users (name) values ('이메일 없는 사람')")

    def test_a_disabled_guest_closes_the_door(self):
        guest = users.create_guest(self.conn)
        users.set_disabled(self.conn, guest["id"], True)
        self.assertIsNone(users.guest(self.conn))
        users.set_disabled(self.conn, guest["id"], False)
        self.assertEqual(users.guest(self.conn)["id"], guest["id"])


class AuthenticateTest(DbTestCase):
    def setUp(self):
        super().setUp()
        self.user = users.create(self.conn, "kim@example.com", "김", PASSWORD)
        self.conn.commit()

    def test_the_right_pair_returns_the_account(self):
        self.assertEqual(users.authenticate(self.conn, " KIM@example.com", PASSWORD)["id"], self.user["id"])

    def test_every_kind_of_failure_looks_the_same(self):
        # 🔴 문구가 갈리면 가입 여부가 드러난다. 없는 이메일 · 틀린 비밀번호 · 정지 · 비밀번호 없는 계정이 한 가지다.
        users.create_guest(self.conn)
        self.conn.execute("insert into users (email, name) values ('nopass@example.com', '비번 없음')")
        other = users.create(self.conn, "off@example.com", "정지", PASSWORD)
        users.set_disabled(self.conn, other["id"], True)
        self.conn.commit()
        messages = set()
        for email, password in (
            ("kim@example.com", "wrong-password-here"), ("nobody@example.com", PASSWORD), ("not-an-email", PASSWORD),
            ("off@example.com", PASSWORD), ("nopass@example.com", ""), ("nopass@example.com", PASSWORD), ("", ""),
        ):
            with self.subTest(email=email), self.assertRaises(users.BadCredentials) as raised:
                users.authenticate(self.conn, email, password)
            messages.add(str(raised.exception))
        self.assertEqual(len(messages), 1)

    def test_an_unknown_email_costs_one_hash_too(self):
        from unittest import mock

        with mock.patch.object(passwords, "_derive", wraps=passwords._derive) as derive:
            with self.assertRaises(users.BadCredentials):
                users.authenticate(self.conn, "nobody@example.com", PASSWORD)
        self.assertEqual(derive.call_count, 1)


class PasswordChangeTest(DbTestCase):
    def setUp(self):
        super().setUp()
        self.user = users.create(self.conn, "kim@example.com", "김", PASSWORD)
        self.conn.commit()

    def test_changing_needs_the_current_password(self):
        with self.assertRaises(users.BadCredentials):
            users.change_password(self.conn, self.user["id"], "wrong-password-here", "a-brand-new-password")
        users.authenticate(self.conn, "kim@example.com", PASSWORD)

    def test_the_new_password_replaces_the_old(self):
        users.change_password(self.conn, self.user["id"], PASSWORD, "a-brand-new-password")
        users.authenticate(self.conn, "kim@example.com", "a-brand-new-password")
        with self.assertRaises(users.BadCredentials):
            users.authenticate(self.conn, "kim@example.com", PASSWORD)

    def test_a_weak_new_password_is_refused_and_the_old_one_stays(self):
        with self.assertRaises(accounts.AccountError):
            users.change_password(self.conn, self.user["id"], PASSWORD, "short")
        users.authenticate(self.conn, "kim@example.com", PASSWORD)

    def test_set_password_never_gives_the_guest_a_password(self):
        guest = users.create_guest(self.conn)
        with self.assertRaises(accounts.Missing):
            users.set_password(self.conn, guest["id"], "a-brand-new-password")


class DisableTest(DbTestCase):
    def test_disabling_ends_the_sessions_and_enabling_does_not_bring_them_back(self):
        user = users.create(self.conn, "kim@example.com", "김", PASSWORD)
        token = sessions.create(self.conn, user["id"], 12)
        users.set_disabled(self.conn, user["id"], True)
        self.assertIsNone(sessions.find(self.conn, token, None, 12))
        users.set_disabled(self.conn, user["id"], False)
        self.assertIsNone(sessions.find(self.conn, token, None, 12))
        self.assertIsNone(users.get(self.conn, user["id"])["disabled_at"])

    def test_a_missing_account_says_so(self):
        with self.assertRaises(accounts.Missing):
            users.set_disabled(self.conn, "00000000-0000-7000-8000-000000000000", True)
        with self.assertRaises(accounts.Missing):
            users.rename(self.conn, "00000000-0000-7000-8000-000000000000", "이름")
