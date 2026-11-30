"""API 경계 — 무엇이 인증 없이 열려 있는가.

이 파일이 지키는 것은 하나다: **backend(Spring) 프록시가 사라진 뒤에도 /api/** 가 닫혀
있는가.** 예전에는 도커 네트워크가 울타리였고 코드는 열려 있어도 괜찮았다. 지금은
코드가 유일한 울타리다.

🔴 앱의 모든 `/api/**` 는 스튜디오 라우터(인증 있음) 소속이다. 예외가 없다.
2026-09-06 부터 2026-11-30 까지는 인증 없는 시청자 라우터(`/api/watch/**`)가 하나 더 있었고, 그때는
"둘 중 하나 소속 · 시청자 라우터는 `/api/watch/` 접두사만" 이 규칙이었다. 시청자 쪽을 걷어내면서
(update_plan D17) 규칙이 다시 하나가 됐다 — **인증 없는 데이터 경로는 0개**(불변식 I13).
"""

import dataclasses
import tempfile
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from fastapi.routing import APIRoute, iter_route_contexts

from shorts_maker.db import store
from shorts_maker.http import server, auth, deps, studio

from ..support import make_config, reset_db

PASSWORD = "test-admin-password"
READONLY = "test-readonly-password"
TOKEN = "test-machine-token"


class ApiAuthTestCase(unittest.TestCase):
    """cfg 를 갈아끼운 앱으로 테스트한다.

    라우트들이 모듈 전역 `deps.cfg` 를 호출 시점에 읽으므로 이 교체가 실제 경로에 반영된다.
    DB 는 비운 테스트 Postgres(make_config 가 database_url 을 shorts_test 로 맞춘다) — 200 을
    기대하는 `/api/sources` 가 실제로 테이블을 읽으므로 스키마가 있어야 한다.
    """

    admin_password = PASSWORD
    readonly_password = READONLY
    api_token = ""

    def setUp(self):
        reset_db()
        auth.reset_throttle()
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        base = make_config(
            root,
            web_dir=root / "nonexistent-dist",
            admin_password=self.admin_password,
            readonly_password=self.readonly_password,
            api_token=self.api_token,
            cookie_secure=False,
        )
        self._saved = deps.cfg
        deps.cfg = base
        self.client = TestClient(server.app)

    def tearDown(self):
        deps.cfg = self._saved
        self._tmp.cleanup()
        auth.reset_throttle()

    def login(self, password: str = PASSWORD) -> None:
        response = self.client.post("/auth/login", json={"password": password})
        self.assertEqual(response.status_code, 200, response.text)


class ClosedByDefaultTest(ApiAuthTestCase):
    def test_api_is_refused_without_credentials(self):
        for path in ("/api/sources", "/api/status", "/api/media", "/api/jobs"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)

    def test_writes_are_refused_too(self):
        # 조회만 막고 실행을 열어두면 남이 서버에서 STT 와 Gemini 를 돌릴 수 있다.
        response = self.client.post("/api/sources/1/rank", json={"criteria": "x"})
        self.assertEqual(response.status_code, 401)

    def test_health_stays_public(self):
        # 도커 헬스체크와 nginx 가 자격증명 없이 부른다.
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"ok": True})

    def test_health_leaks_no_configuration(self):
        # 🔴 예전 /health 는 모델명·스키마 버전을 담았다. 그때는 도커 네트워크 안이었지만
        # 지금은 인터넷에 열려 있다.
        body = self.client.get("/health").json()
        for leaked in ("geminiKey", "geminiModel", "whisperModel", "schema"):
            self.assertNotIn(leaked, body)

    def test_a_session_cookie_opens_the_api(self):
        self.login()
        self.assertEqual(self.client.get("/api/sources").status_code, 200)

    def test_logout_closes_it_again(self):
        self.login()
        self.client.post("/auth/logout")
        self.assertEqual(self.client.get("/api/sources").status_code, 401)

    def test_a_forged_cookie_does_not_open_it(self):
        self.client.cookies.set(auth.COOKIE_NAME, "99999999999.not-a-real-signature")
        self.assertEqual(self.client.get("/api/sources").status_code, 401)


# 경로 변수에 넣을 더미 값. 401 은 본문·경로 검증 **전에** 나야 하므로 값이 실제로 존재하는지는
# 상관없지만, 타입은 맞춰서 422 가 먼저 튀지 않게 한다.
PATH_VALUES = {"name": "x.mp4", "job_id": "abc"}


def _fill(path: str) -> str:
    out = path
    for name, value in PATH_VALUES.items():
        out = out.replace("{" + name + "}", value)
    import re

    return re.sub(r"\{[a-z_]+\}", "1", out)


def _routes(routes) -> list:
    """하위 라우터까지 **펼친** API 라우트. 각 항목에 실제 경로(`path`)·메서드(`methods`)가 있다.

    🔴 `router.routes` 를 그대로 돌면 안 된다. FastAPI 0.141 은 `include_router` 를 복사하지 않고
    `_IncludedRouter` 한 칸으로 넣어서(2026-10-31 확인), 하위 라우터(`http/youtube.py`)의 라우트가 순회에서
    통째로 빠진다 — 그러면 이 파일의 검사가 그 라우트들을 본 적도 없이 통과한다.
    """
    return [ctx for ctx in iter_route_contexts(routes) if isinstance(ctx.original_route, APIRoute)]


class EveryStudioRouteIsClosedTest(ApiAuthTestCase):
    """🔴 라우트 테이블을 **순회**한다. 몇 개 골라 확인하는 방식은 새 엔드포인트를 놓친다 —
    v8 이전에 그렇게 `/api/segments/{id}/preview` 가 열린 채로 며칠 있었다."""

    def test_the_router_has_routes(self):
        # 순회 테스트가 빈 목록을 돌며 통과하는 것을 막는다.
        self.assertGreaterEqual(len(_routes(studio.router.routes)), 20)

    def test_sub_routers_are_walked_too(self):
        # 🔴 펼치기가 헛돌면 하위 라우터의 라우트가 위 401 검사에서 조용히 빠진다.
        paths = {route.path for route in _routes(studio.router.routes)}
        self.assertIn("/api/youtube/callback", paths)

    def test_every_route_and_method_returns_401_without_credentials(self):
        for route in _routes(studio.router.routes):
            for method in route.methods:
                with self.subTest(method=method, path=route.path):
                    response = self.client.request(method, _fill(route.path), json={})
                    self.assertEqual(response.status_code, 401, response.text)

    def test_every_api_route_of_the_app_belongs_to_the_studio_router(self):
        # server.py 에 `/api/...` 를 직접 등록하면 라우터 레벨 인증이 안 걸린다. 그 실수를 잡는다.
        # 🔴 2026-11-30 까지는 인증 없는 시청자 라우터가 둘째 주인이었다. 지금은 주인이 하나다 — 공개 라우터를
        # 다시 만들어 앱에 붙이면 그 라우트가 여기서 걸린다.
        known = {(r.path, m) for r in _routes(studio.router.routes) for m in r.methods}
        for route in _routes(server.app.routes):
            if not route.path.startswith("/api/"):
                continue
            for method in route.methods:
                with self.subTest(method=method, path=route.path):
                    self.assertIn((route.path, method), known)

    def test_no_api_route_answers_without_credentials(self):
        # 위 테스트의 다른 쪽 — 소속이 아니라 **실제 응답**으로 본다. 스튜디오 라우터를 순회하는 401 검사는
        # 그 라우터에 없는 것을 볼 수 없다. 여기는 **앱**의 라우트 테이블을 돈다.
        checked = 0
        for route in _routes(server.app.routes):
            if not route.path.startswith("/api/"):
                continue
            for method in route.methods:
                checked += 1
                with self.subTest(method=method, path=route.path):
                    response = self.client.request(method, _fill(route.path), json={})
                    self.assertEqual(response.status_code, 401, response.text)
        self.assertGreaterEqual(checked, 20, "앱에서 /api 라우트를 못 찾았다 — 순회가 헛돌았다")

    def test_the_viewer_api_is_gone(self):
        # 걷어낸 경로가 무엇으로 답하는가. 🔴 200 이면 공개 라우터가 되살아난 것이고, HTML 이 오면 catch-all 이
        # `/api/**` 를 삼킨 것이다(라우트 등록 순서 — CLAUDE.md "인증 경계").
        for path in ("/api/watch/sources", "/api/watch/sources/1", "/api/watch/me"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 404, response.text)
                self.assertNotIn("text/html", response.headers.get("content-type", ""))
        # 쓰기는 405 다 — 그 경로에 닿는 것이 GET 전용 catch-all 뿐이라서다. 404 든 405 든 받아 주지 않는다는 뜻은 같다.
        asked = self.client.post("/api/watch/sources/1/questions", json={"text": "질문"})
        self.assertIn(asked.status_code, (404, 405), asked.text)

    def test_the_only_routes_outside_api_are_health_auth_and_the_frontend(self):
        # 🔴 펼쳐서 본다. 라우터를 앱에 **직접** 붙이면(`app.include_router(youtube.router)`) 그 라우트는
        # `/api` 도 인증도 없이 열리는데, 펼치지 않으면 `_IncludedRouter` 한 칸이라 여기서 안 보인다.
        public = sorted(r.path for r in _routes(server.app.routes) if not r.path.startswith("/api/"))
        self.assertEqual(
            public, ["/auth/login", "/auth/logout", "/auth/me", "/debug", "/health", "/{full_path:path}"]
        )


class ReadOnlyRoleTest(ApiAuthTestCase):
    """🔴 보기 전용은 **읽기만** 한다 (2026-09-16).

    해커톤 심사처럼 여럿이 스튜디오를 들여다보는 동안 누군가 [답하기]를 누르면 Gemini 하루
    할당량이 타고 실데이터가 바뀐다. 경계는 엔드포인트마다 적지 않고 **HTTP 메서드**로 가른다 —
    여기서도 라우트 테이블을 순회해서, 새 엔드포인트가 생기면 자동으로 이 검사에 들어온다.
    """

    def test_every_action_is_refused_with_403_not_401(self):
        # 🔴 401 이면 화면이 "다시 로그인하라" 로 읽는다. 로그인은 돼 있으니 403 이어야 한다.
        self.login(READONLY)
        checked = 0
        for route in _routes(studio.router.routes):
            for method in route.methods:
                if method in deps.SAFE_METHODS:
                    continue
                checked += 1
                with self.subTest(method=method, path=route.path):
                    response = self.client.request(method, _fill(route.path), json={})
                    self.assertEqual(response.status_code, 403, response.text)
        self.assertGreater(checked, 10, "행동 라우트를 하나도 못 찾았다 — 순회가 헛돌았다")

    def test_reading_still_works(self):
        self.login(READONLY)
        for route in _routes(studio.router.routes):
            if "GET" not in route.methods:
                continue
            with self.subTest(path=route.path):
                response = self.client.get(_fill(route.path))
                # 404·422 는 정상이다(없는 id·빈 본문). 401·403 이면 구경조차 막힌 것이다.
                self.assertNotIn(response.status_code, (401, 403), response.text)

    def test_the_admin_password_still_acts(self):
        self.login()
        # 없는 묶음이라 400 이지만, 중요한 건 403 이 아니라는 것이다.
        # (2026-11-30 까지는 `/api/clips/1/publish` 였다 — 없는 경로는 누구에게나 404 라 이 검사가 헛돈다.)
        response = self.client.patch("/api/clusters/1", json={"status": "DECLINED"})
        self.assertEqual(response.status_code, 400, response.text)

    def test_a_readonly_cookie_cannot_be_promoted_by_editing_it(self):
        """🔴 역할이 서명 안에 있다. 쿠키의 readonly 를 admin 으로 바꿔도 서명이 깨진다."""
        self.login(READONLY)
        cookie = self.client.cookies.get(auth.COOKIE_NAME)
        self.assertTrue(cookie.startswith("readonly."))
        self.client.cookies.set(auth.COOKIE_NAME, cookie.replace("readonly.", "admin.", 1))
        self.assertEqual(self.client.get("/api/sources").status_code, 401)

    def test_a_token_signed_with_the_readonly_password_is_not_an_admin_token(self):
        # 보기 전용 비밀번호를 아는 사람이 admin 역할 토큰을 직접 만들어도 키가 다르다.
        forged = auth.issue(READONLY, 1, auth.ADMIN)
        self.client.cookies.set(auth.COOKIE_NAME, forged)
        self.assertEqual(self.client.get("/api/sources").status_code, 401)

    def test_an_old_format_cookie_is_rejected(self):
        # 2026-09-16 이전 형식(<만료>.<서명>). 역할이 없는 토큰을 관리자로 읽으면 안 된다.
        expires = int(time.time()) + 3600
        legacy = f"{expires}.{auth._sign(auth._key(PASSWORD), str(expires))}"
        self.client.cookies.set(auth.COOKIE_NAME, legacy)
        self.assertEqual(self.client.get("/api/sources").status_code, 401)

    def test_the_login_response_says_which_role_you_got(self):
        body = self.client.post("/auth/login", json={"password": READONLY}).json()
        self.assertEqual(body["role"], "readonly")
        self.assertEqual(self.client.get("/auth/me").json()["role"], "readonly")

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
        self.login(READONLY)
        self.assertEqual(self.client.get(f"/api/segments/{segment}/preview").status_code, 403)


class ReadOnlyWithoutAdminPasswordTest(ApiAuthTestCase):
    """🔴 보기 전용 비밀번호만 넣는 것으로는 인증이 켜지지 않는다.

    켜진다고 착각하면 "관리자 비밀번호 없이 외부 공개" 가 열린다. 그 조합은 check_binding 이
    기동 단계에서 막지만, 런타임 규칙도 같은 방향이어야 한다 — 로컬 개발 모드 그대로다.
    """

    admin_password = ""
    readonly_password = READONLY

    def test_the_api_is_open_as_in_local_development(self):
        self.assertEqual(self.client.get("/api/sources").status_code, 200)

    def test_actions_are_not_blocked_either(self):
        # 없는 묶음이라 400 이다. 401 · 403 이 아니면 행동이 열려 있는 것이다.
        response = self.client.patch("/api/clusters/1", json={"status": "DECLINED"})
        self.assertEqual(response.status_code, 400, response.text)


class LoginTest(ApiAuthTestCase):
    def test_a_wrong_password_is_refused(self):
        self.assertEqual(
            self.client.post("/auth/login", json={"password": "wrong"}).status_code, 401
        )

    def test_repeated_failures_get_locked_out(self):
        for _ in range(auth.MAX_FAILURES):
            self.client.post("/auth/login", json={"password": "wrong"})
        # 🔴 잠긴 뒤에는 **올바른 비밀번호도** 거부해야 한다. 안 그러면 잠금이 무의미하다.
        response = self.client.post("/auth/login", json={"password": PASSWORD})
        self.assertEqual(response.status_code, 429)

    def test_me_reports_the_state_without_erroring(self):
        self.assertEqual(
            self.client.get("/auth/me").json(),
            {
                "authenticated": False,
                "authRequired": True,
                "role": None,
                "readonlyHint": READONLY,
            },
        )
        self.login()
        self.assertEqual(
            self.client.get("/auth/me").json(),
            {
                "authenticated": True,
                "authRequired": True,
                "role": "admin",
                "readonlyHint": READONLY,
            },
        )

    def test_the_readonly_password_is_handed_out_but_the_admin_one_never_is(self):
        """🔴 보기 전용 비밀번호는 **무인증으로** 나간다 — 나눠 주려고 만든 값이라 그게 용도다.

        위험한 실수는 하나뿐이다: 같은 자리에 관리자 비밀번호가 실리는 것. 응답 전체를 문자열로
        훑어 그 값이 어디에도 없음을 본다(키 이름을 바꿔도 이 검사는 계속 유효하다).
        """
        body = self.client.get("/auth/me")
        self.assertEqual(body.json()["readonlyHint"], READONLY)
        self.assertNotIn(PASSWORD, body.text)

    def test_the_cookie_is_not_readable_by_scripts(self):
        self.login()
        header = self.client.post("/auth/login", json={"password": PASSWORD}).headers["set-cookie"]
        self.assertIn("HttpOnly", header)
        self.assertIn("SameSite=lax", header)


class MachineTokenTest(ApiAuthTestCase):
    api_token = TOKEN

    def test_a_valid_token_opens_the_api(self):
        response = self.client.get("/api/sources", headers={"X-Shorts-Token": TOKEN})
        self.assertEqual(response.status_code, 200)

    def test_a_wrong_token_does_not(self):
        response = self.client.get("/api/sources", headers={"X-Shorts-Token": "nope"})
        self.assertEqual(response.status_code, 401)

    def test_the_cookie_still_works_alongside_it(self):
        self.login()
        self.assertEqual(self.client.get("/api/sources").status_code, 200)


class LocalDevModeTest(ApiAuthTestCase):
    """비밀번호도 토큰도 없는 상태 = 루프백 전용 로컬 개발. 인증하지 않는다."""

    admin_password = ""
    api_token = ""

    def test_the_api_is_open(self):
        self.assertEqual(self.client.get("/api/sources").status_code, 200)

    def test_the_frontend_is_told_no_login_is_needed(self):
        self.assertEqual(
            self.client.get("/auth/me").json(),
            # 로그인 자체가 없으니 안내할 비밀번호도 없다 — 화면이 빈 안내를 그리지 않게 null 이다.
            {"authenticated": True, "authRequired": False, "role": "admin", "readonlyHint": None},
        )

    def test_binding_beyond_loopback_is_refused_in_this_state(self):
        # 🔴 이 조합(인증 없음 + 외부 바인딩)이 사고 경로다. 기동 자체를 막는다.
        deps.cfg = dataclasses.replace(deps.cfg, api_host="0.0.0.0")
        with self.assertRaises(SystemExit):
            server.check_binding()

    def test_loopback_binding_is_allowed(self):
        deps.cfg = dataclasses.replace(deps.cfg, api_host="127.0.0.1")
        server.check_binding()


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


if __name__ == "__main__":
    unittest.main()
