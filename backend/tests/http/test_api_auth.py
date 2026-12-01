"""API 경계 — 누가 무엇을 부를 수 있는가.

이 파일이 지키는 것: **코드가 유일한 울타리다.** 예전에는 도커 네트워크가 울타리였고(backend 프록시 시절) 코드는
열려 있어도 괜찮았다. 지금은 브라우저가 직접 붙는다.

2026-11-30 부터 울타리가 한 겹이 아니다(update_plan D19). 라우트 테이블을 **순회**해서 겹마다 본다:

  무인증                    → 401   앱의 모든 `/api/**`
  로그인했지만 멤버가 아님   → 404   워크스페이스 라우터 전부(403 은 "있다" 를 알려 준다)
  viewer 의 행동             → 403   읽기 메서드가 아닌 전부
  editor 의 관리 라우트      → 403   `/admin/**` 는 읽기도
  둘러보기 계정의 행동       → 403   계정 라우터까지 전부

🔴 몇 개 골라 확인하는 방식은 새 엔드포인트를 놓친다 — v8 이전에 그렇게 `/api/segments/{id}/preview` 가 열린 채로
며칠 있었다. 그래서 전부 순회다. 남의 워크스페이스의 **리소스 id** 는 `test_isolation.py` 가 본다.
🔴 **인증 없는 데이터 경로는 0개다**(불변식 I13). 시청자 라우터(`/api/watch/**`)는 2026-11-30 에 걷어냈다(D17).
"""

import dataclasses
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.routing import APIRoute, iter_route_contexts

from shorts_maker.accounts import users, workspaces
from shorts_maker.db import store
from shorts_maker.http import account, auth, deps, server, studio

from ..support import anonymous_client, join, make_config, make_user, other_workspace, reset_db, sign_in

OWNER, EDITOR, VIEWER = workspaces.OWNER, workspaces.EDITOR, workspaces.VIEWER
# 꼴은 맞지만 아무 행도 가리키지 않는 uuid.
NO_SUCH_UUID = "00000000-0000-7000-8000-000000000000"


class ApiAuthTestCase(unittest.TestCase):
    """cfg 를 갈아끼운 앱으로 테스트한다. `self.client` 는 **로그인하지 않은** 채로 시작한다.

    라우트들이 모듈 전역 `deps.cfg` 를 호출 시점에 읽으므로 이 교체가 실제 경로에 반영된다.
    DB 는 비운 테스트 Postgres(make_config 가 database_url 을 shorts_test 로 맞춘다). `reset_db` 가 만든
    워크스페이스가 `self.workspace_id` 이고, 클라이언트는 `/api/…` 를 그 워크스페이스의 주소로 바꿔 보낸다.
    """

    def setUp(self):
        self.url = reset_db()
        auth.reset_throttle()
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self._saved = deps.cfg
        deps.cfg = make_config(root, web_dir=root / "nonexistent-dist")
        self.workspace_id = store.current_workspace()
        self.client = anonymous_client(server.app)

    def tearDown(self):
        deps.cfg = self._saved
        self._tmp.cleanup()
        auth.reset_throttle()

    def login(self, role: str | None = OWNER, guest: bool = False) -> str:
        """새 계정을 그 역할로 이 워크스페이스에 넣고 로그인한다. 계정 id 를 준다."""
        return sign_in(self.client, role, guest)


class ClosedByDefaultTest(ApiAuthTestCase):
    def test_api_is_refused_without_credentials(self):
        for path in ("/api/sources", "/api/status", "/api/media", "/api/jobs", "/api/me/workspaces"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)

    def test_writes_are_refused_too(self):
        # 조회만 막고 실행을 열어두면 남이 서버에서 STT 와 Gemini 를 돌릴 수 있다.
        response = self.client.post("/api/sources/1/rank", json={"criteria": "x"})
        self.assertEqual(response.status_code, 401)

    def test_health_stays_public(self):
        # 도커 헬스체크와 앞단이 자격증명 없이 부른다.
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})

    def test_health_leaks_no_configuration(self):
        # 🔴 예전 /health 는 모델명·스키마 버전을 담았다. 그때는 도커 네트워크 안이었지만
        # 지금은 인터넷에 열려 있다.
        body = self.client.get("/health").json()
        for leaked in ("geminiKey", "geminiModel", "whisperModel", "schema", "signup"):
            self.assertNotIn(leaked, body)

    def test_a_session_cookie_opens_the_api(self):
        self.login()
        self.assertEqual(self.client.get("/api/sources").status_code, 200)

    def test_logout_ends_the_session_on_the_server(self):
        self.login()
        token = self.client.cookies.get(auth.COOKIE_NAME)
        self.client.post("/auth/logout")
        self.assertEqual(self.client.get("/api/sources").status_code, 401)
        # 🔴 쿠키만 지운 것이 아니다. 로그아웃 전에 토큰을 복사해 둔 쪽도 못 들어온다 — 서명 쿠키 시절에는 들어왔다.
        self.client.cookies.set(auth.COOKIE_NAME, token)
        self.assertEqual(self.client.get("/api/sources").status_code, 401)

    def test_a_made_up_cookie_does_not_open_it(self):
        # 둘째는 2026-11-30 이전의 서명 쿠키 꼴이다 — 옛 쿠키를 든 브라우저는 그냥 로그인 화면을 본다.
        for forged in ("not-a-real-token", "admin.99999999999.0123456789abcdef"):
            with self.subTest(forged=forged):
                self.client.cookies.set(auth.COOKIE_NAME, forged)
                self.assertEqual(self.client.get("/api/sources").status_code, 401)

    def test_an_expired_session_is_refused(self):
        self.login()
        with store.connect(self.url) as conn:
            conn.execute("update sessions set expires_at = now() - interval '1 second'")
        self.assertEqual(self.client.get("/api/sources").status_code, 401)

    def test_a_disabled_account_is_out_on_the_next_request(self):
        user_id = self.login()
        token = self.client.cookies.get(auth.COOKIE_NAME)
        with store.connect(self.url) as conn:
            users.set_disabled(conn, user_id, True)
        self.assertEqual(self.client.get("/api/sources").status_code, 401)
        # 정지를 풀어도 옛 세션은 되살아나지 않는다 — 정지할 때 지웠다.
        with store.connect(self.url) as conn:
            users.set_disabled(conn, user_id, False)
        self.client.cookies.set(auth.COOKIE_NAME, token)
        self.assertEqual(self.client.get("/api/sources").status_code, 401)


# 경로 변수에 넣을 더미 값. 401 · 403 · 404(비멤버)는 본문·경로 검증 **전에** 나야 하므로 값이 실제로 존재하는지는
# 상관없지만, 타입은 맞춰서 422 가 먼저 튀지 않게 한다. 나머지 이름(전부 정수 id)은 1 이 들어간다.
PATH_VALUES = {
    "name": "x.mp4", "job_id": "abc",
    "user_id": NO_SUCH_UUID, "invite_id": NO_SUCH_UUID, "session_id": NO_SUCH_UUID,
}


def _fill(path: str, workspace_id: str = NO_SUCH_UUID) -> str:
    out = path.replace("{workspace_id}", workspace_id)
    for name, value in PATH_VALUES.items():
        out = out.replace("{" + name + "}", value)
    return re.sub(r"\{[a-z_]+\}", "1", out)


def _routes(routes) -> list:
    """하위 라우터까지 **펼친** API 라우트. 각 항목에 실제 경로(`path`)·메서드(`methods`)가 있다.

    🔴 `router.routes` 를 그대로 돌면 안 된다. FastAPI 0.141 은 `include_router` 를 복사하지 않고
    `_IncludedRouter` 한 칸으로 넣어서(2026-10-31 확인), 하위 라우터(`http/youtube.py`)의 라우트가 순회에서
    통째로 빠진다 — 그러면 이 파일의 검사가 그 라우트들을 본 적도 없이 통과한다.
    """
    return [ctx for ctx in iter_route_contexts(routes) if isinstance(ctx.original_route, APIRoute)]


def _api_routes() -> list:
    """**앱**의 `/api/**` 전부. 라우터가 아니라 앱의 라우트 테이블에서 뽑는다 — 라우터에 없는 것도 보인다."""
    return [route for route in _routes(server.app.routes) if route.path.startswith("/api/")]


def _is_admin(route) -> bool:
    return "/admin/" in route.path


class EveryRouteIsClosedTest(ApiAuthTestCase):
    def test_the_routers_have_routes(self):
        # 순회 테스트가 빈 목록을 돌며 통과하는 것을 막는다.
        self.assertGreaterEqual(len(_routes(studio.router.routes)), 60)
        self.assertGreaterEqual(len(_routes(account.router.routes)), 8)
        self.assertGreaterEqual(len([r for r in _routes(studio.router.routes) if _is_admin(r)]), 8)

    def test_sub_routers_are_walked_too(self):
        # 🔴 펼치기가 헛돌면 하위 라우터의 라우트가 아래 검사들에서 조용히 빠진다.
        studio_paths = {route.path for route in _routes(studio.router.routes)}
        self.assertIn("/api/w/{workspace_id}/youtube", studio_paths)             # youtube.router
        self.assertIn("/api/w/{workspace_id}/clips/{clip_id}/layout", studio_paths)  # layouts.router
        self.assertIn("/api/w/{workspace_id}/admin/members", studio_paths)       # workspace_admin.router
        self.assertIn("/api/w/{workspace_id}/admin/youtube/connect", studio_paths)   # 그 밑의 youtube.owner_router
        self.assertIn("/api/youtube/callback", {route.path for route in _routes(account.router.routes)})

    def test_every_workspace_route_carries_the_workspace_in_its_address(self):
        for route in _routes(studio.router.routes):
            with self.subTest(path=route.path):
                self.assertTrue(route.path.startswith("/api/w/{workspace_id}/"), route.path)

    def test_no_api_route_answers_without_credentials(self):
        # **앱**의 라우트 테이블을 돈다 — 어느 라우터 소속이든, 직접 붙였든 `/api/**` 는 전부 401 이어야 한다.
        # 워크스페이스가 진짜든 · 없든 · 꼴이 틀리든 답은 같다. 로그인하지 않은 사람에게 404 로 "없다" 도 말해 주지 않는다.
        checked = 0
        for route in _api_routes():
            for method in route.methods:
                for workspace_id in (self.workspace_id, NO_SUCH_UUID, "not-a-uuid"):
                    checked += 1
                    with self.subTest(method=method, path=route.path, workspace=workspace_id[:8]):
                        response = self.client.request(method, _fill(route.path, workspace_id), json={})
                        self.assertEqual(response.status_code, 401, response.text)
        self.assertGreaterEqual(checked, 200, "앱에서 /api 라우트를 못 찾았다 — 순회가 헛돌았다")

    def test_every_api_route_of_the_app_belongs_to_one_of_the_two_routers(self):
        # server.py 에 `/api/...` 를 직접 등록하면 라우터 레벨 인증이 안 걸린다. 그 실수를 잡는다.
        # 🔴 2026-11-30 까지는 인증 없는 시청자 라우터가 주인 중 하나였다. 공개 라우터를 다시 만들어 앱에 붙이면
        # 그 라우트가 여기서 걸린다(그리고 위의 401 검사에서도 걸린다).
        known = {(r.path, m) for router in (account.router, studio.router) for r in _routes(router.routes) for m in r.methods}
        for route in _api_routes():
            for method in route.methods:
                with self.subTest(method=method, path=route.path):
                    self.assertIn((route.path, method), known)

    def test_the_account_router_holds_only_what_is_outside_a_workspace(self):
        # 계정 라우터에는 멤버 검사가 없다. 워크스페이스의 데이터를 읽는 라우트가 여기 등록되면 격리를 건너뛴다.
        for route in _routes(account.router.routes):
            with self.subTest(path=route.path):
                self.assertTrue(route.path.startswith("/api/me") or route.path == "/api/youtube/callback", route.path)

    def test_the_viewer_api_is_gone(self):
        # 걷어낸 경로가 무엇으로 답하는가. 🔴 200 이면 공개 라우터가 되살아난 것이고, HTML 이 오면 catch-all 이
        # `/api/**` 를 삼킨 것이다(라우트 등록 순서 — CLAUDE.md "인증 경계").
        for path in ("/api/watch/sources", "/api/watch/sources/1", "/api/watch/me"):
            with self.subTest(path=path):
                response = server_get(path)
                self.assertEqual(response.status_code, 404, response.text)
                self.assertNotIn("text/html", response.headers.get("content-type", ""))
        # 쓰기는 405 다 — 그 경로에 닿는 것이 GET 전용 catch-all 뿐이라서다. 404 든 405 든 받아 주지 않는다는 뜻은 같다.
        asked = raw_client().post("/api/watch/sources/1/questions", json={"text": "질문"})
        self.assertIn(asked.status_code, (404, 405), asked.text)

    def test_the_old_unscoped_addresses_are_gone(self):
        # 2026-11-30 까지의 주소(`/api/sources`)는 이제 아무 라우트도 아니다. 로그인한 사람에게도 404 다.
        client = raw_client()
        client.cookies.set(auth.COOKIE_NAME, self.owner_token())
        for path in ("/api/sources", "/api/status", "/api/jobs", "/api/youtube"):
            with self.subTest(path=path):
                response = client.get(path)
                self.assertEqual(response.status_code, 404, response.text)
                self.assertNotIn("text/html", response.headers.get("content-type", ""))

    def owner_token(self) -> str:
        self.login()
        return self.client.cookies.get(auth.COOKIE_NAME)

    def test_the_only_routes_outside_api_are_health_auth_and_the_frontend(self):
        # 🔴 펼쳐서 본다. 라우터를 앱에 **직접** 붙이면(`app.include_router(youtube.router)`) 그 라우트는
        # 접두사도 인증도 없이 열리는데, 펼치지 않으면 `_IncludedRouter` 한 칸이라 여기서 안 보인다.
        public = sorted(r.path for r in _routes(server.app.routes) if not r.path.startswith("/api/"))
        self.assertEqual(
            public,
            ["/auth/guest", "/auth/invite", "/auth/login", "/auth/logout", "/auth/me", "/auth/reset", "/auth/signup",
             "/debug", "/health", "/{full_path:path}"],
        )


def raw_client():
    """주소를 바꿔 보내지 않는 클라이언트 — 옛 주소 · 걷어낸 주소가 무엇으로 답하는지 볼 때만 쓴다."""
    from fastapi.testclient import TestClient

    return TestClient(server.app)


def server_get(path: str):
    return raw_client().get(path)


class MembershipTest(ApiAuthTestCase):
    """🔴 멤버가 아닌 사람에게 워크스페이스는 **없다**(404). 403 은 "있는데 못 들어간다" 를 알려 준다."""

    NOT_FOUND = (404, {"detail": "not found"})

    def answer(self, method: str, path: str) -> tuple[int, object]:
        response = self.client.request(method, path, json={})
        return response.status_code, response.json()

    def test_every_workspace_route_is_404_to_someone_who_is_not_a_member(self):
        self.login(role=None)
        checked = 0
        for route in _routes(studio.router.routes):
            for method in route.methods:
                checked += 1
                with self.subTest(method=method, path=route.path):
                    self.assertEqual(self.answer(method, _fill(route.path, self.workspace_id)), self.NOT_FOUND)
        self.assertGreater(checked, 60)

    def test_a_workspace_that_does_not_exist_answers_exactly_the_same(self):
        # 있는 워크스페이스 · 없는 워크스페이스 · 꼴이 틀린 id 가 한 가지 응답이다 — 응답으로는 셋을 가를 수 없다.
        self.login(role=None)
        for route in _routes(studio.router.routes):
            for method in route.methods:
                for workspace_id in (NO_SUCH_UUID, "not-a-uuid", "1"):
                    with self.subTest(method=method, path=route.path, workspace=workspace_id):
                        self.assertEqual(self.answer(method, _fill(route.path, workspace_id)), self.NOT_FOUND)

    def test_a_member_of_one_workspace_is_a_stranger_in_another(self):
        theirs = other_workspace(self.url)
        self.login(OWNER)  # 내 워크스페이스의 owner 다. 남의 곳에서는 아무도 아니다
        for route in _routes(studio.router.routes):
            for method in route.methods:
                with self.subTest(method=method, path=route.path):
                    self.assertEqual(self.answer(method, _fill(route.path, theirs)), self.NOT_FOUND)

    def test_a_removed_member_is_out_on_the_next_request(self):
        keeper = make_user(self.url)
        join(self.url, self.workspace_id, keeper, OWNER)  # 마지막 owner 는 못 뺀다 — owner 를 하나 더 둔다
        user_id = self.login(EDITOR)
        self.assertEqual(self.client.get("/api/sources").status_code, 200)
        with store.connect(self.url) as conn:
            workspaces.remove_member(conn, self.workspace_id, user_id)
        # 세션은 살아 있다(계정은 남는다). 소속을 요청마다 읽으므로 이 워크스페이스만 사라진다.
        self.assertEqual(self.client.get("/api/sources").status_code, 404)
        self.assertEqual(self.client.get("/api/me/workspaces").status_code, 200)


class RoleTest(ApiAuthTestCase):
    """🔴 viewer 는 **읽기만** 한다.

    여럿이 스튜디오를 들여다보는 동안 누군가 [답하기]를 누르면 Gemini 하루 할당량이 타고 실데이터가 바뀐다.
    경계는 엔드포인트마다 적지 않고 **HTTP 메서드**로 가른다 — 여기서도 라우트 테이블을 순회해서, 새 엔드포인트가
    생기면 자동으로 이 검사에 들어온다.
    """

    def test_every_action_is_refused_with_403_not_401(self):
        # 🔴 401 이면 화면이 "다시 로그인하라" 로 읽는다. 로그인은 돼 있으니 403 이어야 한다.
        self.login(VIEWER)
        checked = 0
        for route in _routes(studio.router.routes):
            for method in route.methods:
                if method in deps.SAFE_METHODS:
                    continue
                checked += 1
                with self.subTest(method=method, path=route.path):
                    response = self.client.request(method, _fill(route.path, self.workspace_id), json={})
                    self.assertEqual(response.status_code, 403, response.text)
        self.assertGreater(checked, 10, "행동 라우트를 하나도 못 찾았다 — 순회가 헛돌았다")

    def test_reading_still_works(self):
        self.login(VIEWER)
        self.assertEqual(self.client.get("/api/sources").status_code, 200)
        for route in _routes(studio.router.routes):
            if "GET" not in route.methods or _is_admin(route):
                continue
            with self.subTest(path=route.path):
                response = self.client.get(_fill(route.path, self.workspace_id))
                # 404·422 는 정상이다(없는 id·빈 본문). 401·403 이면 구경조차 막힌 것이다.
                self.assertNotIn(response.status_code, (401, 403), response.text)

    def test_an_editor_acts(self):
        self.login(EDITOR)
        # 없는 묶음이라 400 이지만, 중요한 건 403 이 아니라는 것이다.
        response = self.client.patch("/api/clusters/1", json={"status": "DECLINED"})
        self.assertEqual(response.status_code, 400, response.text)

    def test_a_role_change_applies_on_the_next_request(self):
        # 역할이 쿠키 안에 있던 시절에는 다시 로그인해야 바뀌었다. 지금은 요청마다 소속을 읽는다.
        user_id = self.login(VIEWER)
        self.assertEqual(self.client.patch("/api/clusters/1", json={"status": "DECLINED"}).status_code, 403)
        with store.connect(self.url) as conn:
            workspaces.set_role(conn, self.workspace_id, user_id, EDITOR)
        self.assertEqual(self.client.patch("/api/clusters/1", json={"status": "DECLINED"}).status_code, 400)

    def test_making_a_preview_is_an_action_even_though_it_is_a_get(self):
        """🔴 GET 인데 ffmpeg 를 돌린다. 메서드 규칙만으로는 안 걸려서 그 자리에서 따로 막는다."""
        with store.connect(deps.cfg.database_url) as conn:
            source = conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status)"
                " values ('강연', 'LECTURE', 'a.mp4', 'sha256:a', 'DONE') returning id"
            ).fetchone()["id"]
            chunk = conn.execute(
                "insert into chunks (source_id, idx, start_sec, end_sec, path)"
                " values (%s, 0, 0, 600, 'c.wav') returning id", (source,)
            ).fetchone()["id"]
            segment = conn.execute(
                "insert into segments (chunk_id, idx, start_sec, end_sec, start_utterance_idx,"
                " end_utterance_idx) values (%s, 0, 0, 30, 0, 3) returning id", (chunk,)
            ).fetchone()["id"]
            conn.commit()
        self.login(VIEWER)
        self.assertEqual(self.client.get(f"/api/segments/{segment}/preview").status_code, 403)


class AdminRouterTest(ApiAuthTestCase):
    """🔴 `/admin/**` 는 owner 만 — **읽기도.** 멤버 목록에는 이메일이 들어 있다."""

    def admin_routes(self) -> list:
        found = [route for route in _routes(studio.router.routes) if _is_admin(route)]
        self.assertGreaterEqual(len(found), 8, "관리 라우트를 못 찾았다 — 순회가 헛돌았다")
        return found

    def statuses(self) -> dict:
        return {
            (method, route.path): self.client.request(method, _fill(route.path, self.workspace_id), json={}).status_code
            for route in self.admin_routes() for method in route.methods
        }

    def test_an_editor_is_refused_everywhere_reads_included(self):
        self.login(EDITOR)
        for key, status in self.statuses().items():
            with self.subTest(route=key):
                self.assertEqual(status, 403)

    def test_a_viewer_is_refused_everywhere(self):
        self.login(VIEWER)
        for key, status in self.statuses().items():
            with self.subTest(route=key):
                self.assertEqual(status, 403)

    def test_a_stranger_gets_404_before_the_owner_check(self):
        # 의존성의 순서 — 멤버 검사가 먼저 돈다. 거꾸로면 비멤버가 403 을 받아 워크스페이스가 있다는 것을 안다.
        self.login(role=None)
        for key, status in self.statuses().items():
            with self.subTest(route=key):
                self.assertEqual(status, 404)

    def test_the_owner_gets_through(self):
        self.login(OWNER)
        for key, status in self.statuses().items():
            with self.subTest(route=key):
                # 빈 본문 · 없는 id 라 400 · 404 · 422 가 섞인다. 401 · 403 이 아니면 울타리는 통과한 것이다.
                self.assertNotIn(status, (401, 403))

    def test_connecting_the_channel_is_an_owner_matter(self):
        # 채널을 바꾸면 그 워크스페이스의 영상이 다른 채널로 올라간다. editor 의 일이 아니다.
        paths = {(method, route.path) for route in self.admin_routes() for method in route.methods}
        self.assertIn(("POST", "/api/w/{workspace_id}/admin/youtube/connect"), paths)
        self.assertIn(("DELETE", "/api/w/{workspace_id}/admin/youtube"), paths)
        everywhere = {(m, r.path) for r in _routes(studio.router.routes) for m in r.methods}
        self.assertNotIn(("POST", "/api/w/{workspace_id}/youtube/connect"), everywhere)
        self.assertNotIn(("DELETE", "/api/w/{workspace_id}/youtube"), everywhere)


class GuestTest(ApiAuthTestCase):
    """🔴 둘러보기 계정은 **어느 라우터에서도** 읽기만 한다. 누구나 입력 없이 들어오는 계정이다(결정 15)."""

    def test_every_action_anywhere_is_403(self):
        # 워크스페이스 라우터는 viewer 역할이 막는다. 계정 라우터에는 역할이 없어서 `require_user` 가 따로 막는다 —
        # 안 막으면 방문자가 워크스페이스를 만들고 · 초대를 수락하고 · 다른 방문자들의 세션을 끊는다.
        self.login(guest=True)
        checked = 0
        for route in _api_routes():
            for method in route.methods:
                if method in deps.SAFE_METHODS:
                    continue
                checked += 1
                with self.subTest(method=method, path=route.path):
                    response = self.client.request(method, _fill(route.path, self.workspace_id), json={})
                    self.assertEqual(response.status_code, 403, response.text)
        self.assertGreater(checked, 40)

    def test_it_reads_the_workspace_it_was_put_in(self):
        self.login(guest=True)
        self.assertEqual(self.client.get("/api/sources").status_code, 200)
        self.assertEqual([w["role"] for w in self.client.get("/api/me/workspaces").json()], [VIEWER])

    def test_it_sees_nothing_where_it_was_not_put(self):
        self.login(role=None, guest=True)
        self.assertEqual(self.client.get("/api/sources").status_code, 404)
        self.assertEqual(self.client.get("/api/me/workspaces").json(), [])

    def test_it_cannot_read_the_admin_routes(self):
        self.login(guest=True)
        self.assertEqual(self.client.get("/api/admin/members").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/invites").status_code, 403)


class StartupGateTest(ApiAuthTestCase):
    """기동 검사 — 가입 문이 열린 채 뜨는 설정을 막는다(`server.check_binding`)."""

    def boot(self, **overrides) -> None:
        deps.cfg = dataclasses.replace(deps.cfg, **overrides)
        server.check_binding()

    def test_a_code_mode_without_a_code_refuses_to_start(self):
        # 🔴 빈 코드는 빈 입력과 같다 — 코드 칸을 비우고 가입하는 사람이 전부 통과한다.
        for code in ("", "1234", "1234567"):
            with self.subTest(code=code), self.assertRaises(SystemExit):
                self.boot(signup_mode="code", signup_code=code)

    def test_a_code_of_eight_or_more_starts(self):
        self.boot(signup_mode="code", signup_code="12345678")

    def test_the_other_modes_need_no_code(self):
        for mode in ("invite", "open"):
            with self.subTest(mode=mode):
                self.boot(signup_mode=mode, signup_code="", api_host="0.0.0.0")

    def test_the_refusal_does_not_print_the_code(self):
        with self.assertRaises(SystemExit) as raised:
            self.boot(signup_mode="code", signup_code="s3cr3t!")
        self.assertNotIn("s3cr3t!", str(raised.exception))


class SpaRoutingTest(ApiAuthTestCase):
    def test_unknown_api_paths_do_not_fall_through_to_the_frontend(self):
        # 🔴 catch-all 이 /api/** 를 삼키면 없는 엔드포인트가 index.html 로 200 을 받고,
        # 프론트는 HTML 을 JSON 으로 파싱하다 엉뚱한 곳에서 죽는다.
        self.login()
        for path in ("/api/nope", "/auth/nope"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 404)

    def test_a_missing_build_asset_is_404_not_the_index(self):
        # 🔴 재배포 뒤 옛 탭이 옛 해시의 조각을 부른다. index.html 이 200 으로 오면 브라우저가
        # 그걸 JS 로 읽다 실패하고 화면이 하얗게 남는다(2026-10-24). 화면 경로는 그대로 index 다.
        with tempfile.TemporaryDirectory() as tmp:
            web = Path(tmp)
            (web / "index.html").write_text("<!doctype html>")
            (web / "assets").mkdir()
            (web / "assets" / "app-new.js").write_text("export {}")
            deps.cfg = dataclasses.replace(deps.cfg, web_dir=web)
            self.assertEqual(self.client.get("/assets/app-new.js").status_code, 200)
            self.assertEqual(self.client.get("/assets/app-old.js").status_code, 404)
            page = self.client.get("/studio/sources/6")
            self.assertEqual(page.status_code, 200)
            self.assertEqual(page.headers["cache-control"], "no-cache")



class ClipOriginTest(ApiAuthTestCase):
    """🔴 클립이 **어디서 나왔는지**가 응답에 있어야 한다.

    질문에 답한 클립과 크리에이터가 자기 기준으로 뽑은 클립이 한 목록에 섞인다. "클립 3" 이라는
    이름만으로는 구분할 수 없어서 화면이 둘을 갈라 보여줄 수가 없었다(2026-09-08).
    """

    def seed(self) -> int:
        with store.connect(deps.cfg.database_url) as conn:
            source_id = conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status)"
                " values ('강연', 'LECTURE', 'a.mp4', 'sha256:a', 'DONE') returning id"
            ).fetchone()["id"]
            chunk_id = conn.execute(
                "insert into chunks (source_id, idx, start_sec, end_sec, path)"
                " values (%s, 0, 0, 600, 'c.wav') returning id", (source_id,)
            ).fetchone()["id"]
            segment_id = conn.execute(
                "insert into segments (chunk_id, idx, start_sec, end_sec, start_utterance_idx,"
                " end_utterance_idx) values (%s, 0, 0, 100, 0, 3) returning id", (chunk_id,)
            ).fetchone()["id"]
            # ① 크리에이터 기준으로 뽑은 클립
            criteria_run = conn.execute(
                "insert into runs (source_id, criteria_prompt) values (%s, '회사 문화는?') returning id",
                (source_id,),
            ).fetchone()["id"]
            conn.execute(
                "insert into clips (run_id, segment_id, start_sec, end_sec) values (%s, %s, 0, 30)",
                (criteria_run, segment_id),
            )
            # ② 시청자 질문에 답한 클립
            cluster_id = conn.execute(
                "insert into question_clusters (source_id, canonical_text) values (%s, '연봉은?')"
                " returning id", (source_id,)
            ).fetchone()["id"]
            for viewer in ("a", "b"):
                conn.execute(
                    "insert into questions (source_id, text, viewer_id, cluster_id)"
                    " values (%s, '연봉 얼마', %s, %s)", (source_id, viewer, cluster_id)
                )
            answer_run = conn.execute(
                "insert into runs (source_id, criteria_prompt, route) values (%s, '연봉은?', 'retrieval')"
                " returning id", (source_id,)
            ).fetchone()["id"]
            conn.execute(
                """insert into clips (run_id, segment_id, start_sec, end_sec, question_cluster_id)
                   values (%s, %s, 0, 30, %s)""",
                (answer_run, segment_id, cluster_id),
            )
            conn.commit()
        return source_id

    def test_each_clip_says_where_it_came_from(self):
        source_id = self.seed()
        self.login()
        clips = self.client.get(f"/api/sources/{source_id}").json()["clips"]
        by_question = {c["question"]: c for c in clips}
        self.assertEqual(set(by_question), {None, "연봉은?"})
        # 질문에서 나온 클립은 몇 명이 물었는지까지 온다.
        self.assertEqual(by_question["연봉은?"]["asked_by"], 2)
        self.assertEqual(by_question["연봉은?"]["route"], "retrieval")
        # 기준에서 나온 클립은 그때 쓴 기준 문장이 이름이 된다.
        self.assertEqual(by_question[None]["criteria_prompt"], "회사 문화는?")
        self.assertIsNone(by_question[None]["route"])



class ClipTitleEditTest(ApiAuthTestCase):
    """제목은 크리에이터가 고칠 수 있어야 한다 — 기본값(질문·구간 설명)은 제목으로 쓰라고 쓴 문장이 아니다."""

    def seed(self) -> int:
        with store.connect(deps.cfg.database_url) as conn:
            source_id = conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status)"
                " values ('강연', 'LECTURE', 'a.mp4', 'sha256:t', 'DONE') returning id"
            ).fetchone()["id"]
            chunk_id = conn.execute(
                "insert into chunks (source_id, idx, start_sec, end_sec, path)"
                " values (%s, 0, 0, 600, 'c.wav') returning id", (source_id,)
            ).fetchone()["id"]
            segment_id = conn.execute(
                "insert into segments (chunk_id, idx, start_sec, end_sec, start_utterance_idx,"
                " end_utterance_idx) values (%s, 0, 0, 100, 0, 3) returning id", (chunk_id,)
            ).fetchone()["id"]
            run_id = conn.execute(
                "insert into runs (source_id) values (%s) returning id", (source_id,)
            ).fetchone()["id"]
            clip_id = conn.execute(
                "insert into clips (run_id, segment_id, start_sec, end_sec, title)"
                " values (%s, %s, 0, 30, '옛 제목') returning id", (run_id, segment_id)
            ).fetchone()["id"]
            conn.commit()
        return clip_id

    def test_the_title_can_be_replaced(self):
        clip_id = self.seed()
        self.login()
        response = self.client.patch(f"/api/clips/{clip_id}", json={"title": "  새 제목  "})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["title"], "새 제목")

    def test_a_blank_or_overlong_title_is_refused(self):
        clip_id = self.seed()
        self.login()
        for title in ("", "   ", "가" * 201):
            with self.subTest(title=title[:8]):
                response = self.client.patch(f"/api/clips/{clip_id}", json={"title": title})
                self.assertIn(response.status_code, (400, 422))

    def test_editing_a_missing_clip_is_404(self):
        self.login()
        self.assertEqual(self.client.patch("/api/clips/9999", json={"title": "x"}).status_code, 404)



class SourceListingTest(ApiAuthTestCase):
    """홈 화면이 카드 하나에 진행 상황을 그리려면 목록에 그 수치가 있어야 한다.

    🔴 영상마다 상세를 따로 부르면 N+1 이다 — 영상이 열 개만 돼도 홈이 느려진다.
    """

    def seed(self) -> int:
        with store.connect(deps.cfg.database_url) as conn:
            source_id = conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status)"
                " values ('강연', 'LECTURE', 'a.mp4', 'sha256:L', 'DONE') returning id"
            ).fetchone()["id"]
            chunk_id = conn.execute(
                "insert into chunks (source_id, idx, start_sec, end_sec, path)"
                " values (%s, 0, 0, 600, 'c.wav') returning id", (source_id,)
            ).fetchone()["id"]
            for idx in range(3):
                conn.execute(
                    "insert into utterances (chunk_id, idx, start_sec, end_sec, text)"
                    " values (%s, %s, %s, %s, '말')", (chunk_id, idx, idx * 10, idx * 10 + 10)
                )
            segment_id = conn.execute(
                "insert into segments (chunk_id, idx, start_sec, end_sec, start_utterance_idx,"
                " end_utterance_idx) values (%s, 0, 0, 30, 0, 2) returning id", (chunk_id,)
            ).fetchone()["id"]
            cluster_id = conn.execute(
                "insert into question_clusters (source_id, canonical_text) values (%s, '연봉은?')"
                " returning id", (source_id,)
            ).fetchone()["id"]
            for viewer in ("a", "b"):
                conn.execute(
                    "insert into questions (source_id, text, viewer_id, cluster_id)"
                    " values (%s, '연봉', %s, %s)", (source_id, viewer, cluster_id)
                )
            run_id = conn.execute(
                "insert into runs (source_id) values (%s) returning id", (source_id,)
            ).fetchone()["id"]
            clip_id = conn.execute(
                "insert into clips (run_id, segment_id, start_sec, end_sec)"
                " values (%s, %s, 0, 30) returning id", (run_id, segment_id)
            ).fetchone()["id"]
            # 유튜브에 올린 기록. 같은 클립을 두 번 올려도(다시 올리기) 클립은 하나로 센다 —
            # 실패한 업로드와 클립이 지워진 업로드(clip_id null)는 세지 않는다.
            for status, video in (("DONE", "vid1"), ("DONE", "vid2"), ("FAILED", None)):
                conn.execute(
                    "insert into clip_uploads (clip_id, source_id, title, privacy, status, youtube_video_id)"
                    " values (%s, %s, '제목', 'private', %s, %s)", (clip_id, source_id, status, video)
                )
            conn.execute(
                "insert into clip_uploads (clip_id, source_id, title, privacy, status, youtube_video_id)"
                " values (null, %s, '지워진 클립', 'private', 'DONE', 'vid3')", (source_id,)
            )
            conn.commit()
        return source_id

    def test_the_listing_carries_the_progress_of_each_video(self):
        self.seed()
        self.login()
        found = self.client.get("/api/sources").json()[0]
        self.assertEqual(found["chunk_count"], 1)
        self.assertEqual(found["utterance_count"], 3)
        self.assertEqual(found["segment_count"], 1)
        self.assertEqual(found["question_count"], 2)
        self.assertEqual(found["open_cluster_count"], 1)
        self.assertEqual(found["clip_count"], 1)
        # 홈 카드의 "올림 N". 2026-11-30 까지 이 자리는 우리 페이지 발행 수(`published_clip_count`)였다.
        self.assertEqual(found["uploaded_clip_count"], 1)
        self.assertNotIn("published_clip_count", found)
        self.assertNotIn("published", found)

    def test_a_video_with_nothing_done_reports_zeros(self):
        with store.connect(deps.cfg.database_url) as conn:
            conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status)"
                " values ('새 영상', 'LECTURE', 'b.mp4', 'sha256:N', 'DONE')"
            )
            conn.commit()
        self.login()
        found = self.client.get("/api/sources").json()[0]
        for key in ("chunk_count", "utterance_count", "segment_count", "question_count",
                    "open_cluster_count", "clip_count", "uploaded_clip_count"):
            with self.subTest(key=key):
                self.assertEqual(found[key], 0)


class RequestIdentityTest(ApiAuthTestCase):
    """요청의 워크스페이스와 사람이 **그 요청이 빌리는 DB 연결**까지 가는가.

    🔴 인증 의존성이 동기 함수면 FastAPI 가 스레드풀에서 돌리고, 거기서 넣은 컨텍스트 변수는 엔드포인트에 안 보인다
    (0.141.1 에서 확인). 워크스페이스가 안 가면 모든 화면이 비어서 바로 보이지만, **사람이 안 가는 것은 조용하다** —
    `stage_calls.user_id` 가 전부 null 로 남을 뿐이다. 그래서 따로 본다.
    """

    def seen_by_the_handler(self) -> dict:
        seen = {}

        def spy(conn):
            row = conn.execute(
                "select current_setting('app.workspace_id', true) as w, current_setting('app.user_id', true) as u"
            ).fetchone()
            seen.update(workspace=row["w"], user=row["u"], context_user=store.current_user())
            return store.SCHEMA_VERSION

        with mock.patch.object(store, "applied_version", side_effect=spy):
            self.assertEqual(self.client.get("/api/status").status_code, 200)
        return seen

    def test_the_handler_connection_carries_the_workspace_and_the_user(self):
        user_id = self.login(VIEWER)
        self.assertEqual(
            self.seen_by_the_handler(),
            {"workspace": self.workspace_id, "user": user_id, "context_user": user_id},
        )

    def test_the_next_request_carries_its_own_user(self):
        first = self.login(EDITOR)
        self.assertEqual(self.seen_by_the_handler()["user"], first)
        second = self.login(VIEWER)
        self.assertNotEqual(first, second)
        self.assertEqual(self.seen_by_the_handler()["user"], second)


if __name__ == "__main__":
    unittest.main()
