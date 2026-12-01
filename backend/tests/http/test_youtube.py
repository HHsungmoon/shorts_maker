"""유튜브 채널 연결 · 업로드 · 댓글 API(`http/youtube.py`) — 경계(tease §3-5 · §7-5).

🔴 지키는 것: ① 콜백은 GET 인데 행동이라 메서드로 안 갈린다 — state 와 역할을 그 자리에서 본다
② refresh token 은 **어떤 응답에도** 실리지 않는다(viewer 도 읽는다) ③ 스튜디오 주소의 호스트가
콜백 주소와 다르면 동의 화면에 보내기 전에 막는다(세션 쿠키가 따라가지 않는다) ④ 이 모듈의 라우터 셋은
각자 붙은 곳의 조건을 받는다 — 멤버 · owner · 로그인(2026-11-30) ⑤ 콜백은 워크스페이스 주소 밖에 있고, 어느
워크스페이스의 연결인지는 state 가 안다 — 돌아온 사람이 시작한 사람이고 아직 owner 여야 한다.
"""

import dataclasses
import unittest
import urllib.parse
from unittest import mock

from shorts_maker.adapters import youtube
from shorts_maker.answers import replies
from shorts_maker.db import store
from shorts_maker.accounts import workspaces
from shorts_maker.http import account, deps, studio
from shorts_maker.http import youtube as youtube_routes
from shorts_maker.pipeline import youtube_channel

from ..support import join, make_user, other_workspace
from .test_api_auth import EDITOR, OWNER, VIEWER, ApiAuthTestCase, _routes

SECRET_REFRESH = "refresh-token-that-must-never-leave"


class YoutubeApiTestCase(ApiAuthTestCase):
    def setUp(self):
        super().setUp()
        deps.cfg = dataclasses.replace(
            deps.cfg,
            youtube_client_id="cid",
            youtube_client_secret="client-secret",
            # TestClient 의 호스트에 맞춘다. 다른 호스트는 HostTest 가 따로 본다.
            youtube_redirect_uri="http://testserver/api/youtube/callback",
        )

    def connect_channel(self) -> None:
        with store.connect(deps.cfg.database_url) as conn:
            youtube_channel.save_channel(conn, youtube.Grant(refresh_token=SECRET_REFRESH, scopes=youtube.UPLOAD_SCOPE))
            conn.commit()

    def stored_token(self, workspace_id: str | None = None) -> str | None:
        with store.use_workspace(workspace_id or self.workspace_id), store.connect(deps.cfg.database_url) as conn:
            row = conn.execute("select refresh_token from youtube_channel").fetchone()
        return row["refresh_token"] if row else None

    def state(self, user_id: str, workspace_id: str | None = None) -> str:
        """그 사람이 그 워크스페이스에서 [채널 연결] 을 눌렀을 때 생기는 state."""
        return youtube_channel.issue_state(workspace_id or self.workspace_id, user_id)

    def seed_clip(self) -> tuple[int, int]:
        with store.connect(deps.cfg.database_url) as conn:
            source_id = conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status, youtube_id)"
                " values ('강연', 'LECTURE', 'a.mp4', 'sha256:y', 'DONE', 'abcDEF12345') returning id"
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
                " values (%s, %s, 61, 90, '제목') returning id", (run_id, segment_id)
            ).fetchone()["id"]
            conn.commit()
        return source_id, clip_id

    def callback(self, **query):
        return self.client.get(f"/api/youtube/callback?{urllib.parse.urlencode(query)}", follow_redirects=False)

    def assert_back_home(self, response, result: str, workspace_id: str | None = "mine") -> None:
        """홈으로 303. 어느 워크스페이스의 연결인지 알면 그 홈, 모르면(state 가 틀렸다) 스튜디오 입구다."""
        self.assertEqual(response.status_code, 303, response.text)
        location = urllib.parse.urlsplit(response.headers["location"])
        if workspace_id == "mine":
            workspace_id = self.workspace_id
        self.assertEqual(location.path, f"/studio/w/{workspace_id}" if workspace_id else "/studio")
        self.assertEqual(urllib.parse.parse_qs(location.query)["youtube"], [result])


class MountTest(YoutubeApiTestCase):
    def paths(self, router) -> set:
        return {(route.path, method) for route in _routes(router.routes) for method in route.methods}

    def test_every_route_sits_under_the_router_that_guards_it(self):
        # 🔴 앱에 직접 붙으면 접두사도 인증도 없이 열린다. 셋 다 자기 자리에 보여야 한다.
        mounts = (
            (youtube_routes.router, studio.router, "/api/w/{workspace_id}"),              # 멤버
            (youtube_routes.owner_router, studio.router, "/api/w/{workspace_id}/admin"),  # owner
            (youtube_routes.account_router, account.router, "/api"),                      # 로그인
        )
        for sub, parent, prefix in mounts:
            mounted = self.paths(parent)
            self.assertTrue(sub.routes, "하위 라우터가 비어 있다")
            for route in sub.routes:
                for method in route.methods:
                    with self.subTest(method=method, path=prefix + route.path):
                        self.assertIn((prefix + route.path, method), mounted)

    def test_nothing_is_open_without_a_login(self):
        for method, path in (
            ("GET", "/api/youtube"), ("GET", "/api/youtube/callback"),
            ("POST", "/api/admin/youtube/connect"), ("DELETE", "/api/admin/youtube"),
        ):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.client.request(method, path).status_code, 401)


class ConnectTest(YoutubeApiTestCase):
    def test_hands_back_the_consent_url_with_a_fresh_state(self):
        user_id = self.login()
        response = self.client.post("/api/admin/youtube/connect")
        self.assertEqual(response.status_code, 200, response.text)
        url = urllib.parse.urlsplit(response.json()["url"])
        self.assertEqual(url.netloc, "accounts.google.com")
        state = urllib.parse.parse_qs(url.query)["state"][0]
        # state 가 누가 어디서 시작했는지를 기억한다 — 콜백 주소에는 워크스페이스를 실을 수 없다.
        self.assertEqual(youtube_channel.take_state(state), (self.workspace_id, user_id))

    def test_only_the_owner_starts_a_connection(self):
        # 채널을 바꾸면 이 워크스페이스의 영상이 다른 채널로 올라간다.
        for role in (EDITOR, VIEWER):
            with self.subTest(role=role):
                self.login(role)
                self.assertEqual(self.client.post("/api/admin/youtube/connect").status_code, 403)

    def test_missing_settings_say_where_to_put_them(self):
        deps.cfg = dataclasses.replace(deps.cfg, youtube_client_id="")
        self.login()
        response = self.client.post("/api/admin/youtube/connect")
        self.assertEqual(response.status_code, 400)
        self.assertIn(".env", response.json()["detail"])

    def test_a_studio_on_another_host_is_stopped_before_the_consent_screen(self):
        # 🔴 127.0.0.1 로 열어 두고 localhost 로 돌아오면 쿠키가 없어 401 — 동의까지 마친 뒤에 터진다.
        deps.cfg = dataclasses.replace(deps.cfg, youtube_redirect_uri="http://localhost:8100/api/youtube/callback")
        self.login()
        response = self.client.post("/api/admin/youtube/connect")
        self.assertEqual(response.status_code, 400)
        self.assertIn("http://localhost:8100", response.json()["detail"])


class CallbackTest(YoutubeApiTestCase):
    def test_a_good_callback_stores_the_grant_once(self):
        state = self.state(self.login())
        grant = youtube.Grant(refresh_token="r-new", scopes=youtube.UPLOAD_SCOPE)
        with mock.patch.object(youtube, "exchange_code", return_value=grant) as exchange:
            self.assert_back_home(self.callback(state=state, code="c1"), "connected")
            # 뒤로 가기·새로고침으로 같은 주소를 다시 열어도 두 번 바꾸지 않는다. state 를 이미 써서 어느
            # 워크스페이스였는지도 모른다 — 스튜디오 입구로 간다.
            self.assert_back_home(self.callback(state=state, code="c1"), "failed", workspace_id=None)
        exchange.assert_called_once_with(deps.cfg, "c1")
        self.assertEqual(self.stored_token(), "r-new")

    def test_the_grant_lands_in_the_workspace_the_state_names(self):
        # 🔴 콜백은 워크스페이스 주소 밖으로 들어온다. 저장할 곳은 state 가 정한다 — 두 곳의 owner 인 사람이
        # 한쪽에서 시작한 연결이 다른 쪽에 저장되면 그 팀의 영상이 엉뚱한 채널로 올라간다.
        theirs = other_workspace(self.url)
        user_id = self.login()
        join(self.url, theirs, user_id, OWNER)
        grant = youtube.Grant(refresh_token="r-theirs", scopes=youtube.UPLOAD_SCOPE)
        with mock.patch.object(youtube, "exchange_code", return_value=grant):
            self.assert_back_home(self.callback(state=self.state(user_id, theirs), code="c1"), "connected", theirs)
        self.assertEqual(self.stored_token(theirs), "r-theirs")
        self.assertIsNone(self.stored_token())

    def test_a_state_this_server_did_not_make_is_refused(self):
        # 🔴 CSRF — 남이 만든 동의 링크로 남의 채널이 우리 스튜디오에 연결되면 영상이 그쪽으로 올라간다.
        self.login()
        with mock.patch.object(youtube, "exchange_code") as exchange:
            self.assert_back_home(self.callback(state="forged", code="c1"), "failed", workspace_id=None)
            self.assert_back_home(self.callback(code="c1"), "failed", workspace_id=None)
        exchange.assert_not_called()
        self.assertIsNone(self.stored_token())

    def test_someone_else_cannot_finish_a_connection_another_person_started(self):
        # 시작한 사람과 돌아온 사람이 같아야 한다. 같은 워크스페이스의 다른 owner 여도 그렇다 —
        # 남이 만든 동의 링크를 눌러 자기 구글 계정의 채널을 연결하게 만드는 길이다.
        starter = make_user(self.url)
        join(self.url, self.workspace_id, starter, OWNER)
        self.login(OWNER)
        with mock.patch.object(youtube, "exchange_code") as exchange:
            self.assert_back_home(self.callback(state=self.state(starter), code="c1"), "failed", workspace_id=None)
        exchange.assert_not_called()
        self.assertIsNone(self.stored_token())

    def test_only_an_owner_finishes_even_with_a_live_state(self):
        # GET 이라 deps.SAFE_METHODS 를 통과한다. 그 자리에서 막는다. state 는 owner 만 부르는 POST 에서만
        # 나오지만, 동의 화면에 머무는 사이에 owner 에서 내려갔을 수 있다.
        for role in (EDITOR, VIEWER):
            with self.subTest(role=role):
                state = self.state(self.login(role))
                with mock.patch.object(youtube, "exchange_code") as exchange:
                    response = self.callback(state=state, code="c1")
                self.assertEqual(response.status_code, 403)
                exchange.assert_not_called()
                self.assertIsNone(self.stored_token())

    def test_a_person_removed_meanwhile_cannot_finish(self):
        keeper = make_user(self.url)
        join(self.url, self.workspace_id, keeper, OWNER)
        user_id = self.login(OWNER)
        state = self.state(user_id)
        with store.connect(self.url) as conn:
            workspaces.remove_member(conn, self.workspace_id, user_id)
        with mock.patch.object(youtube, "exchange_code") as exchange:
            self.assertEqual(self.callback(state=state, code="c1").status_code, 403)
        exchange.assert_not_called()

    def test_a_cancelled_consent_goes_home_quietly(self):
        state = self.state(self.login())
        self.assert_back_home(self.callback(state=state, error="access_denied"), "denied")
        self.assertIsNone(self.stored_token())

    def test_an_exchange_failure_goes_home_with_the_reason(self):
        state = self.state(self.login())
        with mock.patch.object(youtube, "exchange_code", side_effect=youtube.YoutubeError("업로드 권한이 체크되지 않았다")):
            response = self.callback(state=state, code="c1")
        self.assert_back_home(response, "failed")
        self.assertIn("업로드 권한", urllib.parse.unquote_plus(response.headers["location"]))


class TokenNeverLeavesTest(YoutubeApiTestCase):
    def test_no_response_carries_the_refresh_token(self):
        # 🔴 이 값만 있으면 그 채널에 영상을 올릴 수 있다. viewer 도 읽는 응답들이다.
        source_id, clip_id = self.seed_clip()
        self.connect_channel()
        self.login(VIEWER)
        for path in ("/api/youtube", f"/api/clips/{clip_id}/youtube", f"/api/sources/{source_id}"):
            with self.subTest(path=path):
                response = self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn(SECRET_REFRESH, response.text)
                self.assertNotIn("client-secret", response.text)

    def test_the_state_shows_the_channel_without_its_secret(self):
        self.connect_channel()
        self.login()
        body = self.client.get("/api/youtube").json()
        self.assertTrue(body["configured"])
        self.assertEqual(body["channel"]["scopes"], youtube.UPLOAD_SCOPE)


class DisconnectTest(YoutubeApiTestCase):
    def test_disconnect_forgets_locally_even_if_google_does_not_answer(self):
        self.connect_channel()
        self.login()
        with mock.patch.object(youtube, "revoke", return_value=False) as revoke:
            response = self.client.delete("/api/admin/youtube")
        self.assertEqual(response.json(), {"disconnected": True, "revoked": False})
        revoke.assert_called_once_with(SECRET_REFRESH)
        self.assertIsNone(self.stored_token())


class UploadRequestTest(YoutubeApiTestCase):
    def test_privacy_has_no_default(self):
        # 🔴 개발자 정책 III.E.3 — 공개 범위는 사람이 고른다. 빠지면 서버가 대신 정하지 않는다.
        _, clip_id = self.seed_clip()
        self.login()
        response = self.client.post(f"/api/clips/{clip_id}/youtube", json={"title": "제목"})
        self.assertEqual(response.status_code, 422)

    def test_bad_values_are_refused_before_anything_runs(self):
        _, clip_id = self.seed_clip()
        self.connect_channel()
        self.login()
        response = self.client.post(f"/api/clips/{clip_id}/youtube", json={"title": "<제목>", "privacy": "private"})
        self.assertEqual(response.status_code, 422)

    def test_not_ready_is_409_and_says_why(self):
        _, clip_id = self.seed_clip()
        self.login()
        response = self.client.post(f"/api/clips/{clip_id}/youtube", json={"title": "제목", "privacy": "private"})
        self.assertEqual(response.status_code, 409)

    def test_a_missing_clip_is_404(self):
        self.connect_channel()
        self.login()
        response = self.client.post("/api/clips/9999/youtube", json={"title": "제목", "privacy": "private"})
        self.assertEqual(response.status_code, 404)


class CommentApiTest(YoutubeApiTestCase):
    """댓글 가져오기 · 답글(2026-11-01). 연결·권한은 큐에 넣기 **전에** 본다."""

    def seed_question(self, origin: str = "comment") -> tuple[int, int]:
        source_id, _ = self.seed_clip()
        with store.connect(deps.cfg.database_url) as conn:
            question_id = conn.execute(
                "insert into questions (source_id, text, viewer_id, origin, external_id)"
                " values (%s, '몇 번 보나요?', 'yt:1', %s, %s) returning id",
                (source_id, origin, "c1" if origin != "page" else None),
            ).fetchone()["id"]
            conn.commit()
        return source_id, question_id

    def test_importing_without_a_channel_says_to_connect_first(self):
        source_id, _ = self.seed_clip()
        self.login()
        response = self.client.post(f"/api/sources/{source_id}/comments")
        self.assertEqual(response.status_code, 409)
        self.assertIn("연결", response.json()["detail"])

    def test_importing_with_an_upload_only_connection_says_to_reconnect(self):
        source_id, _ = self.seed_clip()
        self.connect_channel()
        self.login()
        response = self.client.post(f"/api/sources/{source_id}/comments")
        self.assertEqual(response.status_code, 409)
        self.assertIn("다시 연결", response.json()["detail"])

    def test_importing_for_a_missing_source_is_404(self):
        self.login()
        self.assertEqual(self.client.post("/api/sources/9999/comments").status_code, 404)

    def test_the_draft_says_why_a_page_question_cannot_be_replied_to(self):
        _, question_id = self.seed_question(origin="page")
        self.login(VIEWER)
        body = self.client.get(f"/api/questions/{question_id}/reply").json()
        self.assertIn("유튜브 댓글", body["blocked"])
        self.assertEqual(self.client.get("/api/questions/9999/reply").status_code, 404)

    def test_readonly_cannot_reply(self):
        _, question_id = self.seed_question()
        self.login(VIEWER)
        with mock.patch.object(replies, "post") as post:
            response = self.client.post(f"/api/questions/{question_id}/reply", json={"text": "답"})
        self.assertEqual(response.status_code, 403)
        post.assert_not_called()

    def test_reply_failures_map_to_what_a_person_can_do(self):
        _, question_id = self.seed_question()
        self.login()
        cases = (
            (replies.InvalidText("답글을 입력하세요"), 422),
            (replies.NotReady("이 영상은 연결된 채널의 영상이 아닙니다"), 409),
            (youtube.ReconnectNeeded("다시 연결하세요"), 409),
            (youtube.YoutubeError("유튜브에 닿지 못했다"), 502),
            (replies.QuestionNotFound("question not found"), 404),
        )
        for error, status in cases:
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(replies, "post", side_effect=error):
                    response = self.client.post(f"/api/questions/{question_id}/reply", json={"text": "답"})
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.json()["detail"], str(error))


if __name__ == "__main__":
    unittest.main()


class StatsApiTest(YoutubeApiTestCase):
    """유튜브 성과(tease §7-6). GET 은 DB 만 읽고 POST 가 잡을 띄운다 — 막을 것은 큐에 넣기 **전에**."""

    def test_the_tab_reads_without_calling_youtube_even_for_readonly(self):
        source_id, _ = self.seed_clip()
        self.login(VIEWER)
        with mock.patch.object(youtube, "analytics_report") as analytics, \
                mock.patch.object(youtube, "video_stats") as stats:
            body = self.client.get(f"/api/sources/{source_id}/youtube/stats").json()
        analytics.assert_not_called()
        stats.assert_not_called()
        self.assertEqual((body["shorts"], body["totals"]), ([], None))
        self.assertEqual(self.client.get("/api/sources/9999/youtube/stats").status_code, 404)

    def test_refreshing_with_an_upload_only_connection_says_to_reconnect(self):
        source_id, _ = self.seed_clip()
        self.connect_channel()
        self.login()
        response = self.client.post(f"/api/sources/{source_id}/youtube/stats")
        self.assertEqual(response.status_code, 409)
        self.assertIn("다시 연결", response.json()["detail"])

    def test_refreshing_without_any_upload_is_refused(self):
        source_id, _ = self.seed_clip()
        with store.connect(deps.cfg.database_url) as conn:
            youtube_channel.save_channel(conn, youtube.Grant(refresh_token=SECRET_REFRESH, scopes=" ".join(youtube.SCOPES)))
            conn.commit()
        self.login()
        response = self.client.post(f"/api/sources/{source_id}/youtube/stats")
        self.assertEqual(response.status_code, 409)
        self.assertIn("올린 숏폼이 없습니다", response.json()["detail"])

    def test_readonly_cannot_refresh(self):
        source_id, _ = self.seed_clip()
        self.login(VIEWER)
        self.assertEqual(self.client.post(f"/api/sources/{source_id}/youtube/stats").status_code, 403)
