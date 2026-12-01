"""가입 · 로그인 · 내 계정 — `/auth/**`(로그인 없이) 와 `/api/me/**`(로그인) 의 HTTP 쪽.

도메인 규칙(누가 가입하나 · 마지막 owner · 한 번만 쓰는 링크)은 `tests/accounts/` 가 본다. 여기는 그 규칙이
**HTTP 로 옳게 옮겨지는지**를 본다 — 상태 코드, 쿠키, 잠금, 그리고 응답에 실리면 안 되는 것.
"""

import dataclasses

from shorts_maker.accounts import invites, resets, sessions, users, workspaces
from shorts_maker.db import store
from shorts_maker.http import auth, deps

from ..support import join, make_user, other_workspace, sign_in
from .test_api_auth import EDITOR, NO_SUCH_UUID, OWNER, VIEWER, ApiAuthTestCase

EMAIL, NAME, PASSWORD = "kim@example.com", "김철수", "correct-horse-battery"
CODE = "open-sesame-2026"


class AccountTestCase(ApiAuthTestCase):
    def open_door(self, mode: str, code: str = "") -> None:
        deps.cfg = dataclasses.replace(deps.cfg, signup_mode=mode, signup_code=code)

    def person(self, email: str = EMAIL, password: str = PASSWORD, name: str = NAME) -> str:
        """비밀번호를 가진 계정(로그인 · 변경 테스트용). 해시를 한 번 돌린다."""
        with store.connect(self.url) as conn:
            return users.create(conn, email, name, password)["id"]

    def signup(self, **overrides):
        body = {"email": EMAIL, "name": NAME, "password": PASSWORD, **overrides}
        return self.client.post("/auth/signup", json=body)

    def count(self, table: str) -> int:
        with store.connect(self.url) as conn:
            return conn.execute(f"select count(*) as n from {table}").fetchone()["n"]


class SignupTest(AccountTestCase):
    def test_a_closed_door_refuses_and_creates_nothing(self):
        response = self.signup()
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotIn(auth.COOKIE_NAME, response.cookies)
        self.assertEqual(self.count("users"), 0)

    def test_the_code_signs_up_logs_in_and_makes_a_workspace(self):
        self.open_door("code", CODE)
        response = self.signup(code=CODE)
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertTrue(body["authenticated"])
        self.assertEqual((body["user"]["email"], body["user"]["name"], body["user"]["guest"]), (EMAIL, NAME, False))
        self.assertEqual((body["workspace"]["name"], body["workspace"]["role"]), (f"{NAME}의 워크스페이스", OWNER))
        self.assertEqual([w["id"] for w in body["workspaces"]], [body["workspace"]["id"]])
        # 가입하자마자 그 워크스페이스에서 일할 수 있다 — 쿠키가 심겼고, 기본 템플릿 둘이 들어 있다.
        home = f"/api/w/{body['workspace']['id']}"
        self.assertEqual(self.client.get(f"{home}/sources").json(), [])
        self.assertEqual(len(self.client.get(f"{home}/templates").json()), 2)

    def test_the_response_carries_neither_the_password_nor_the_session_token(self):
        self.open_door("open")
        response = self.signup()
        self.assertNotIn(PASSWORD, response.text)
        self.assertNotIn("password", response.text)
        self.assertNotIn(self.client.cookies.get(auth.COOKIE_NAME), response.text)
        self.assertIn("HttpOnly", response.headers["set-cookie"])

    def test_a_wrong_code_counts_toward_the_lockout(self):
        # 🔴 가입 코드는 서버에 하나뿐인 값이다. 로그인 실패와 같은 잠금에 세지 않으면 두드려 맞힌다.
        self.open_door("code", CODE)
        for _ in range(auth.MAX_FAILURES):
            self.assertEqual(self.signup(code="nope").status_code, 403)
        locked = self.signup(code=CODE)
        self.assertEqual(locked.status_code, 429, locked.text)
        self.assertEqual(self.count("users"), 0)

    def test_the_lockout_is_shared_with_login(self):
        self.open_door("code", CODE)
        for _ in range(auth.MAX_FAILURES):
            self.client.post("/auth/login", json={"email": EMAIL, "password": "wrong-password-here"})
        self.assertEqual(self.signup(code=CODE).status_code, 429)

    def test_a_taken_email_is_a_conflict_only_past_the_door(self):
        self.person()
        self.assertEqual(self.signup().status_code, 403)  # 닫힌 문 — 가입돼 있는지 말하지 않는다
        self.open_door("code", CODE)
        self.assertEqual(self.signup(code="nope").status_code, 403)
        self.assertEqual(self.signup(code=CODE).status_code, 409)

    def test_bad_input_is_400_with_the_reason(self):
        self.open_door("open")
        for overrides in ({"password": "short"}, {"email": "not-an-email"}, {"name": "   "}):
            with self.subTest(overrides=overrides):
                response = self.signup(**overrides)
                self.assertEqual(response.status_code, 400, response.text)
                self.assertTrue(response.json()["detail"])
        self.assertEqual(self.count("users"), 0)

    def test_an_invite_link_joins_that_workspace_without_a_code(self):
        owner = make_user(self.url)
        join(self.url, self.workspace_id, owner, OWNER)
        with store.connect(self.url) as conn:
            token = invites.create(conn, self.workspace_id, EDITOR, owner)["token"]
        response = self.signup(invite=token)  # 문은 닫혀 있다(invite 모드) — 링크가 연다
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["workspace"]["id"], body["workspace"]["role"]), (self.workspace_id, EDITOR))
        self.assertEqual(len(body["workspaces"]), 1)  # 자기 워크스페이스는 생기지 않는다
        self.assertEqual(self.client.get("/api/sources").status_code, 200)
        # 한 번만 쓰는 링크다.
        self.client.cookies.clear()
        again = self.signup(email="lee@example.com", invite=token)
        self.assertEqual(again.status_code, 404, again.text)

    def test_signups_from_one_address_are_limited(self):
        for _ in range(auth.signups.limit):
            self.assertEqual(self.signup().status_code, 403)
        self.assertEqual(self.signup().status_code, 429)


class LoginTest(AccountTestCase):
    def login_with(self, email: str = EMAIL, password: str = PASSWORD):
        return self.client.post("/auth/login", json={"email": email, "password": password})

    def test_the_right_pair_logs_in(self):
        user_id = self.person()
        join(self.url, self.workspace_id, user_id, EDITOR)
        response = self.login_with(" KIM@example.com ")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body["user"], {"id": user_id, "name": NAME, "email": EMAIL, "guest": False})
        self.assertEqual(body["workspaces"], [{"id": self.workspace_id, "name": "테스트 워크스페이스", "role": EDITOR}])
        self.assertEqual(self.client.get("/api/sources").status_code, 200)

    def test_every_failure_reads_the_same(self):
        # 🔴 문구가 갈리면 가입 여부가 드러난다.
        self.person()
        make_user(self.url, email="nopass@example.com")
        answers = set()
        for email, password in ((EMAIL, "wrong-password-here"), ("nobody@example.com", PASSWORD),
                                ("nopass@example.com", PASSWORD), ("not-an-email", PASSWORD)):
            response = self.login_with(email, password)
            answers.add((response.status_code, response.text))
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers.pop()[0], 401)

    def test_repeated_failures_get_locked_out(self):
        self.person()
        for _ in range(auth.MAX_FAILURES):
            self.assertEqual(self.login_with(password="wrong-password-here").status_code, 401)
        # 🔴 잠긴 뒤에는 **올바른 비밀번호도** 거부해야 한다. 안 그러면 잠금이 무의미하다.
        self.assertEqual(self.login_with().status_code, 429)

    def test_a_success_forgives_earlier_typos(self):
        self.person()
        for _ in range(auth.MAX_FAILURES - 1):
            self.login_with(password="wrong-password-here")
        self.assertEqual(self.login_with().status_code, 200)
        for _ in range(auth.MAX_FAILURES - 1):
            self.login_with(password="wrong-password-here")
        self.assertEqual(self.login_with().status_code, 200)

    def test_a_disabled_account_cannot_log_in(self):
        user_id = self.person()
        with store.connect(self.url) as conn:
            users.set_disabled(conn, user_id, True)
        self.assertEqual(self.login_with().status_code, 401)

    def test_the_cookie_is_not_readable_by_scripts_and_outlives_the_idle_limit(self):
        self.person()
        header = self.login_with().headers["set-cookie"]
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=lax", header)
        # 쿠키는 세션의 가장 긴 수명만큼 산다. 언제 끝나는지는 서버의 행이 정한다(쓰지 않으면 12시간).
        self.assertIn(f"Max-Age={sessions.MAX_AGE_DAYS * 86400}", header)

    def test_the_response_does_not_echo_secrets(self):
        self.person()
        response = self.login_with()
        self.assertNotIn(PASSWORD, response.text)
        self.assertNotIn("scrypt", response.text)
        self.assertNotIn(self.client.cookies.get(auth.COOKIE_NAME), response.text)


class MeTest(AccountTestCase):
    def test_not_logged_in_is_a_normal_answer_not_an_error(self):
        # 401 을 쓰지 않는다 — "로그인 안 됨" 은 정상 상태이고, 에러로 만들면 콘솔이 매번 빨개진다.
        response = self.client.get("/auth/me")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"authenticated": False, "user": None, "workspaces": [], "signup": "invite", "guestAvailable": False},
        )

    def test_logged_in_it_lists_only_the_workspaces_i_belong_to(self):
        other_workspace(self.url)
        user_id = self.login(VIEWER)
        body = self.client.get("/auth/me").json()
        self.assertTrue(body["authenticated"])
        self.assertEqual(body["user"]["id"], user_id)
        self.assertEqual([(w["id"], w["role"]) for w in body["workspaces"]], [(self.workspace_id, VIEWER)])

    def test_it_says_how_the_door_is_open_but_never_the_code(self):
        self.open_door("code", CODE)
        response = self.client.get("/auth/me")
        self.assertEqual(response.json()["signup"], "code")
        self.assertNotIn(CODE, response.text)

    def test_it_says_whether_looking_around_is_possible(self):
        make_user(self.url, guest=True)
        self.assertTrue(self.client.get("/auth/me").json()["guestAvailable"])

    def test_a_dead_session_reads_as_logged_out(self):
        self.login()
        with store.connect(self.url) as conn:
            conn.execute("update sessions set expires_at = now() - interval '1 second'")
        self.assertFalse(self.client.get("/auth/me").json()["authenticated"])


class LookAroundTest(AccountTestCase):
    """[둘러보기] — 입력 없이 둘러보기 계정으로 들어온다(결정 15)."""

    def test_without_a_guest_account_the_door_is_closed(self):
        self.assertEqual(self.client.post("/auth/guest").status_code, 404)

    def test_it_logs_in_as_the_guest_with_a_short_session(self):
        guest = make_user(self.url, guest=True)
        join(self.url, self.workspace_id, guest, VIEWER)
        response = self.client.post("/auth/guest")
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["user"]["guest"], body["user"]["email"]), (True, None))
        self.assertEqual([w["role"] for w in body["workspaces"]], [VIEWER])
        self.assertIn(f"Max-Age={sessions.GUEST_TTL_HOURS * 3600}", response.headers["set-cookie"])
        self.assertEqual(self.client.get("/api/sources").status_code, 200)
        self.assertEqual(self.client.post("/api/me/workspaces", json={"name": "방문자의 팀"}).status_code, 403)

    def test_a_disabled_guest_closes_it(self):
        guest = make_user(self.url, guest=True)
        with store.connect(self.url) as conn:
            users.set_disabled(conn, guest, True)
        self.assertEqual(self.client.post("/auth/guest").status_code, 404)

    def test_presses_from_one_address_are_limited(self):
        make_user(self.url, guest=True)
        for _ in range(auth.guests.limit):
            self.assertEqual(self.client.post("/auth/guest").status_code, 200)
        self.assertEqual(self.client.post("/auth/guest").status_code, 429)

    def test_a_guest_sees_only_their_own_session(self):
        # 그 계정의 세션은 서로 모르는 방문자들의 것이다. 목록을 주면 지금 몇 명이 둘러보는지가 보인다.
        make_user(self.url, guest=True)
        for _ in range(3):
            self.client.post("/auth/guest")
        listed = self.client.get("/api/me/sessions").json()
        self.assertEqual([s["current"] for s in listed], [True])


class InvitePreviewTest(AccountTestCase):
    def invite(self, role: str = EDITOR) -> dict:
        owner = make_user(self.url)
        join(self.url, self.workspace_id, owner, OWNER)
        with store.connect(self.url) as conn:
            return invites.create(conn, self.workspace_id, role, owner)

    def test_a_live_link_shows_the_name_and_the_role_without_a_login(self):
        response = self.client.post("/auth/invite", json={"token": self.invite(VIEWER)["token"]})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual((body["workspace"], body["role"]), ("테스트 워크스페이스", VIEWER))
        self.assertEqual(set(body), {"workspace", "role", "expires_at"})

    def test_dead_and_made_up_links_are_one_404(self):
        made = self.invite()
        with store.connect(self.url) as conn:
            invites.revoke(conn, self.workspace_id, made["id"])
        answers = {
            (r.status_code, r.text)
            for r in (self.client.post("/auth/invite", json={"token": t}) for t in (made["token"], "made-up", ""))
        }
        self.assertEqual(len(answers), 1)
        self.assertEqual(answers.pop()[0], 404)

    def test_the_token_travels_in_the_body_only(self):
        # 🔴 경로 · 쿼리에 실으면 접근 로그와 앞단에 남는다. 그런 꼴의 주소는 아예 없다.
        token = self.invite()["token"]
        for path in (f"/auth/invite/{token}", f"/auth/invite?token={token}"):
            with self.subTest(path=path.split(token)[0]):
                self.assertIn(self.client.get(path).status_code, (404, 405))


class ResetTest(AccountTestCase):
    def link(self, user_id: str) -> str:
        with store.connect(self.url) as conn:
            return resets.issue(conn, user_id)

    def reset(self, token: str, password: str = "a-brand-new-password"):
        return self.client.post("/auth/reset", json={"token": token, "password": password})

    def test_the_link_changes_the_password_and_ends_every_session(self):
        user_id = self.person()
        sign_in(self.client, role=None, user_id=user_id)
        self.assertEqual(self.reset(self.link(user_id)).status_code, 200)
        # 로그인시키지 않는다 — 옛 세션은 끊기고 새 비밀번호로 다시 들어온다.
        self.assertEqual(self.client.get("/api/me/workspaces").status_code, 401)
        login = lambda password: self.client.post("/auth/login", json={"email": EMAIL, "password": password})  # noqa: E731
        self.assertEqual(login(PASSWORD).status_code, 401)
        self.assertEqual(login("a-brand-new-password").status_code, 200)

    def test_a_link_works_once(self):
        token = self.link(self.person())
        self.assertEqual(self.reset(token).status_code, 200)
        self.assertEqual(self.reset(token, "yet-another-password").status_code, 404)

    def test_a_weak_password_is_400_and_the_link_survives(self):
        token = self.link(self.person())
        self.assertEqual(self.reset(token, "short").status_code, 400)
        self.assertEqual(self.reset(token).status_code, 200)

    def test_made_up_links_count_toward_the_lockout(self):
        for _ in range(auth.MAX_FAILURES):
            self.assertEqual(self.reset("made-up").status_code, 404)
        self.assertEqual(self.reset("made-up").status_code, 429)


class MyAccountTest(AccountTestCase):
    def test_renaming(self):
        self.login()
        response = self.client.patch("/api/me", json={"name": "  새  이름 "})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["name"], "새 이름")
        self.assertEqual(self.client.get("/auth/me").json()["user"]["name"], "새 이름")
        self.assertEqual(self.client.patch("/api/me", json={"name": ""}).status_code, 400)

    def test_changing_the_password_needs_the_current_one(self):
        sign_in(self.client, role=None, user_id=self.person())
        response = self.client.post("/api/me/password", json={"current": "wrong-password-here", "new": "a-brand-new-password"})
        # 🔴 401 이 아니다. 화면은 401 을 "세션이 끝났다 — 로그인 화면으로" 로 읽는다. 로그인은 돼 있다.
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.client.get("/api/me/workspaces").status_code, 200)

    def test_changing_the_password_ends_the_other_devices_and_keeps_this_one(self):
        user_id = self.person()
        sign_in(self.client, role=None, user_id=user_id)
        elsewhere = self.another_device(user_id)
        response = self.client.post("/api/me/password", json={"current": PASSWORD, "new": "a-brand-new-password"})
        self.assertEqual(response.json(), {"ok": True, "endedSessions": 1})
        self.assertEqual(self.client.get("/api/me/workspaces").status_code, 200)
        self.assertEqual(elsewhere.get("/api/me/workspaces").status_code, 401)
        self.assertEqual(self.client.post("/api/me/password", json={"current": PASSWORD, "new": "short"}).status_code, 400)

    def another_device(self, user_id: str):
        from ..support import api_client
        from shorts_maker.http import server

        return api_client(server.app, role=None, user_id=user_id)

    def test_the_session_list_marks_this_device_and_carries_no_token(self):
        user_id = self.login()
        self.another_device(user_id)
        response = self.client.get("/api/me/sessions")
        listed = response.json()
        self.assertEqual(sorted(s["current"] for s in listed), [False, True])
        self.assertEqual(set(listed[0]), {"id", "created_at", "last_seen_at", "expires_at", "current"})
        self.assertNotIn(self.client.cookies.get(auth.COOKIE_NAME), response.text)

    def test_ending_one_other_device(self):
        user_id = self.login()
        elsewhere = self.another_device(user_id)
        other = next(s for s in self.client.get("/api/me/sessions").json() if not s["current"])
        self.assertEqual(self.client.delete(f"/api/me/sessions/{other['id']}").status_code, 200)
        self.assertEqual(elsewhere.get("/api/me/workspaces").status_code, 401)
        self.assertEqual(self.client.get("/api/me/workspaces").status_code, 200)

    def test_someone_elses_session_is_the_same_404_as_none(self):
        self.login()
        stranger = self.another_device(make_user(self.url))
        with store.connect(self.url) as conn:
            theirs = sessions.list_for(conn, stranger.user_id)[0]["id"]
        answers = {
            (r.status_code, r.text)
            for r in (self.client.delete(f"/api/me/sessions/{sid}") for sid in (theirs, NO_SUCH_UUID, "not-a-uuid"))
        }
        self.assertEqual(answers, {(404, '{"detail":"not found"}')})
        self.assertEqual(stranger.get("/api/me/workspaces").status_code, 200)

    def test_ending_every_other_device(self):
        user_id = self.login()
        others = [self.another_device(user_id) for _ in range(2)]
        self.assertEqual(self.client.delete("/api/me/sessions").json(), {"ok": True, "endedSessions": 2})
        self.assertEqual({o.get("/api/me/workspaces").status_code for o in others}, {401})
        self.assertEqual(self.client.get("/api/me/workspaces").status_code, 200)


class MyWorkspacesTest(AccountTestCase):
    def test_the_list_holds_only_mine(self):
        other_workspace(self.url)
        self.login(EDITOR)
        self.assertEqual(
            self.client.get("/api/me/workspaces").json(),
            [{"id": self.workspace_id, "name": "테스트 워크스페이스", "role": EDITOR}],
        )

    def test_making_another_one_makes_me_its_owner(self):
        self.login(VIEWER)  # 한 곳의 viewer 여도 자기 워크스페이스는 만든다
        response = self.client.post("/api/me/workspaces", json={"name": "새 팀"})
        self.assertEqual(response.status_code, 200, response.text)
        made = response.json()
        self.assertEqual((made["name"], made["role"]), ("새 팀", OWNER))
        self.assertEqual(self.client.get(f"/api/w/{made['id']}/admin/members").status_code, 200)
        self.assertEqual(len(self.client.get(f"/api/w/{made['id']}/templates").json()), 2)

    def test_there_is_a_cap_per_person(self):
        self.login(role=None)
        for n in range(workspaces.MAX_CREATED):
            self.assertEqual(self.client.post("/api/me/workspaces", json={"name": f"팀 {n}"}).status_code, 200)
        self.assertEqual(self.client.post("/api/me/workspaces", json={"name": "넷째"}).status_code, 409)
        self.assertEqual(self.client.post("/api/me/workspaces", json={"name": " "}).status_code, 400)

    def test_leaving(self):
        keeper = make_user(self.url)
        join(self.url, self.workspace_id, keeper, OWNER)
        self.login(VIEWER)  # viewer 도 나갈 수는 있다 — 그래서 나가기가 워크스페이스 라우터 밖에 있다
        self.assertEqual(self.client.delete(f"/api/me/workspaces/{self.workspace_id}").status_code, 200)
        self.assertEqual(self.client.get("/api/me/workspaces").json(), [])
        self.assertEqual(self.client.get("/api/sources").status_code, 404)

    def test_the_last_owner_cannot_leave(self):
        self.login(OWNER)
        response = self.client.delete(f"/api/me/workspaces/{self.workspace_id}")
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.client.get("/api/sources").status_code, 200)

    def test_leaving_a_place_i_am_not_in_is_the_same_404_as_none(self):
        theirs = other_workspace(self.url)
        self.login(OWNER)
        answers = {
            (r.status_code, r.text)
            for r in (self.client.delete(f"/api/me/workspaces/{wid}") for wid in (theirs, NO_SUCH_UUID, "not-a-uuid"))
        }
        self.assertEqual(answers, {(404, '{"detail":"not found"}')})

    def test_accepting_an_invite(self):
        theirs = other_workspace(self.url)
        owner = make_user(self.url)
        join(self.url, theirs, owner, OWNER)
        with store.connect(self.url) as conn:
            token = invites.create(conn, theirs, EDITOR, owner)["token"]
        self.login(OWNER)
        self.assertEqual(self.client.get(f"/api/w/{theirs}/sources").status_code, 404)
        response = self.client.post("/api/me/invites/accept", json={"token": token})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((response.json()["id"], response.json()["role"]), (theirs, EDITOR))
        self.assertEqual(self.client.get(f"/api/w/{theirs}/sources").status_code, 200)
        # 이미 멤버가 됐다 — 같은 링크는 다 썼고(404), 새 링크를 눌러도 역할은 안 바뀐다(409).
        self.assertEqual(self.client.post("/api/me/invites/accept", json={"token": token}).status_code, 404)
        with store.connect(self.url) as conn:
            second = invites.create(conn, theirs, VIEWER, owner)["token"]
        self.assertEqual(self.client.post("/api/me/invites/accept", json={"token": second}).status_code, 409)
        self.assertEqual(self.client.post("/api/me/invites/accept", json={"token": "made-up"}).status_code, 404)


if __name__ == "__main__":
    import unittest

    unittest.main()
