"""가입(`accounts/signup.py`) — 누구에게 문을 여는가, 무엇이 함께 생기는가.

🔴 가입한 사람은 누구든 운영자의 모델 키와 잡 워커를 쓴다. 문이 설정보다 넓게 열리면 그게 사고다.
"""

import dataclasses
import tempfile
from pathlib import Path

from shorts_maker import accounts
from shorts_maker.accounts import invites, signup, users, workspaces
from shorts_maker.db import store

from ..support import DbTestCase, make_config, make_user

PASSWORD = "correct-horse-battery"
CODE = "open-sesame-2026"


class SignupTestCase(DbTestCase):
    mode, code = "invite", ""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_config(Path(tmp.name), signup_mode=self.mode, signup_code=self.code)

    def register(self, email: str = "kim@example.com", **kwargs) -> tuple[dict, dict]:
        return signup.register(self.conn, self.cfg, email, "김", PASSWORD, **kwargs)

    def nobody_joined(self) -> bool:
        return users.everyone(self.conn) == []


class InviteOnlyTest(SignupTestCase):
    def test_the_default_is_closed(self):
        # 설정을 빠뜨리면 닫힌 쪽으로 간다(config.DEFAULTS).
        from shorts_maker import config

        self.assertEqual(config.DEFAULTS["SHORTS_SIGNUP_MODE"], "invite")

    def test_without_a_link_nobody_gets_in(self):
        for code in (None, "", CODE, "anything"):
            with self.subTest(code=code), self.assertRaises(accounts.Refused):
                self.register(code=code)
        self.assertTrue(self.nobody_joined())

    def test_a_link_lets_a_new_person_into_that_workspace_only(self):
        owner = make_user(self.url)
        workspace_id = workspaces.create(self.conn, "우리 팀", owner)["id"]
        token = invites.create(self.conn, workspace_id, workspaces.EDITOR, owner)["token"]
        user, workspace = self.register(invite=token)
        self.assertEqual((workspace["id"], workspace["role"]), (workspace_id, workspaces.EDITOR))
        # 초대로 온 사람에게는 자기 워크스페이스가 생기지 않는다 — 들어갈 곳이 이미 있다.
        self.assertEqual([w["id"] for w in workspaces.of_user(self.conn, user["id"])], [workspace_id])
        self.assertIsNone(invites.preview(self.conn, token))

    def test_a_dead_link_is_missing_and_creates_no_account(self):
        with self.assertRaises(accounts.Missing):
            self.register(invite="made-up")
        self.assertTrue(self.nobody_joined())

    def test_whether_an_email_is_taken_is_not_told_at_a_closed_door(self):
        # 🔴 문을 먼저 본다. 거꾸로면 코드를 모르는 사람이 아무 주소나 넣어 보며 누가 가입했는지 알아낸다.
        users.create(self.conn, "kim@example.com", "김", PASSWORD)
        with self.assertRaises(accounts.Refused):
            self.register("kim@example.com")


class CodeTest(SignupTestCase):
    mode, code = "code", CODE

    def test_the_code_opens_the_door_and_a_workspace_comes_with_the_account(self):
        user, workspace = self.register(code=CODE)
        self.assertEqual((workspace["name"], workspace["role"]), ("김의 워크스페이스", workspaces.OWNER))
        self.assertEqual(workspaces.of_user(self.conn, user["id"])[0]["id"], workspace["id"])
        users.authenticate(self.conn, "kim@example.com", PASSWORD)

    def test_the_code_survives_stray_whitespace(self):
        self.register(code=f"  {CODE}\n")

    def test_a_wrong_code_is_its_own_refusal(self):
        # http 가 이것을 로그인 실패와 같은 잠금에 센다 — 서버에 하나뿐인 값을 두드려 맞히지 못하게.
        for code in (None, "", "nope", CODE[:-1], CODE + "x", CODE.upper()):
            with self.subTest(code=code), self.assertRaises(signup.WrongCode):
                self.register(code=code)
        self.assertTrue(self.nobody_joined())

    def test_an_empty_expected_code_matches_nothing(self):
        # 🔴 `compare_digest("", "")` 는 참이다. 기동 검사가 막지만 여기서도 닫혀 있어야 한다.
        for expected in ("", "short"):
            self.cfg = dataclasses.replace(self.cfg, signup_code=expected)
            for attempt in (None, "", expected):
                with self.subTest(expected=expected, attempt=attempt), self.assertRaises(signup.WrongCode):
                    self.register(code=attempt)

    def test_a_taken_email_is_told_only_past_the_door(self):
        users.create(self.conn, "kim@example.com", "김", PASSWORD)
        with self.assertRaises(signup.WrongCode):
            self.register("kim@example.com", code="nope")
        with self.assertRaises(accounts.Conflict):
            self.register("kim@example.com", code=CODE)

    def test_an_invite_still_works_without_the_code(self):
        owner = make_user(self.url)
        workspace_id = workspaces.create(self.conn, "우리 팀", owner)["id"]
        token = invites.create(self.conn, workspace_id, workspaces.VIEWER, owner)["token"]
        _, workspace = self.register(invite=token)
        self.assertEqual(workspace["id"], workspace_id)


class OpenTest(SignupTestCase):
    mode = "open"

    def test_anyone_signs_up(self):
        _, workspace = self.register()
        self.assertEqual(workspace["role"], workspaces.OWNER)


class AtomicTest(SignupTestCase):
    mode = "open"

    def test_a_failure_after_the_account_leaves_nothing_behind(self):
        # 계정만 생기고 워크스페이스가 안 생기면 그 사람은 로그인해도 갈 곳이 없다. 둘은 함께 생기거나 함께 없다.
        from unittest import mock

        with self.assertRaises(RuntimeError):
            with store.connect(self.url) as conn, mock.patch.object(
                workspaces, "create", side_effect=RuntimeError("boom")
            ):
                signup.register(conn, self.cfg, "kim@example.com", "김", PASSWORD)
        self.assertTrue(self.nobody_joined())

    def test_a_weak_password_or_bad_email_creates_nothing(self):
        for email, password in (("kim@example.com", "short"), ("not-an-email", PASSWORD)):
            with self.subTest(email=email), self.assertRaises(accounts.AccountError):
                signup.register(self.conn, self.cfg, email, "김", password)
        self.assertTrue(self.nobody_joined())
        self.assertEqual([w["name"] for w in workspaces.everything(self.conn)], ["테스트 워크스페이스"])


class ModeConfigTest(DbTestCase):
    def test_a_typo_in_the_mode_refuses_to_load(self):
        # 🔴 모르는 값을 조용히 기본값으로 바꾸면 "code 로 열었다" 고 믿은 서버가 닫혀 있고, 거꾸로 오타가 open 으로
        # 읽히면 문이 열린다.
        from shorts_maker import config

        for raw in ("opne", "", "closed", "code,open"):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                config._signup_mode(raw)
        self.assertEqual(config._signup_mode(" Code "), "code")
