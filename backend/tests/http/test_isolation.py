"""워크스페이스 격리 — HTTP 응답으로 본다.

행 수준 보안이 남의 행을 걸러 낸다는 것은 `tests/db/test_workspace_scope.py` 가 SQL 로 본다. 여기는 그 위의 한 겹이다:
**엔드포인트가 실제로 내놓는 응답**에서 남의 워크스페이스가 보이는가. 정책이 옳아도 핸들러가 정책을 안 거치는 길
(메모리의 잡 · 디스크의 파일 · 계정 쪽 테이블)로 답하면 샌다.

지키는 것:
  1. 🔴 **남의 id 는 없는 id 와 같은 응답이다.** 404 인지가 아니라 "같은지" 를 본다 — 상태 코드가 같아도 문구가
     다르면 그 id 가 다른 팀에 있다는 것이 드러난다. 경로 변수가 있는 라우트를 전부 돈다.
  2. 메모리에 있는 잡도 워크스페이스로 갈린다(행 수준 보안이 닿지 않는 곳).
  3. 🔴 읽기 응답 어디에도 비밀이 없다 — 비밀번호 해시 · 세션 토큰 · 초대와 재설정 토큰 · refresh token · 설정의 키.
     owner 가 아닌 사람의 응답에는 남의 이메일도 없다.

디스크의 파일(`{name}` — 원본 폴더 · 글자 층 PNG)과 "지금 도는 잡" 의 내용은 `tests/http/test_resources.py` 가 본다
(2026-12-01, update_plan D21 — 파일은 워크스페이스 폴더로 갈리고, 다른 팀의 잡은 내용을 가린다).
"""

import dataclasses
import re
import time
from unittest import mock

from psycopg.types.json import Jsonb

from shorts_maker import jobs
from shorts_maker.accounts import invites, resets, users
from shorts_maker.adapters import ffmpeg, youtube
from shorts_maker.db import store
from shorts_maker.http import auth, deps, server
from shorts_maker.pipeline import youtube_channel

from ..support import api_client, join, make_user, other_workspace
from .test_api_auth import EDITOR, NO_SUCH_UUID, OWNER, VIEWER, ApiAuthTestCase, _api_routes, _routes

# 경로 변수 이름마다 "남의 것" 을 무엇으로 대는가. 🔴 **표에 없는 이름이 라우트에 생기면 실패한다** — 새 리소스를
# 만든 사람이 여기 와서 그 리소스의 격리를 어떻게 볼지 정해야 한다.
#
# 정수 id: 시드가 그 이름의 테이블에 같은 번호로 한 행씩 심는다. 값은 테이블 이름이다.
INT_VARS = {
    "source_id": "sources", "chunk_id": "chunks", "segment_id": "segments", "run_id": "runs",
    "candidate_id": "run_candidates", "clip_id": "clips", "series_id": "series", "question_id": "questions",
    "cluster_id": "question_clusters", "idea_id": "source_ideas", "call_id": "stage_calls",
}
# 계정 쪽(uuid). 워크스페이스 테이블이 아니라 정책이 없다 — 손으로 좁힌 조건을 그 API 의 테스트가 따로 본다.
UUID_VARS = {
    "user_id": "test_workspace_admin.MembersTest — 이 워크스페이스의 멤버가 아니면 404",
    "invite_id": "test_workspace_admin.InvitesTest — 남의 워크스페이스의 초대는 404",
    "session_id": "test_account_api.MyAccountTest — 남의 세션은 404",
    "workspace_id": "test_api_auth.MembershipTest — 멤버가 아니면 404",
}
EXEMPT = {
    # 파일 이름. 원본 폴더와 글자 층 PNG 는 워크스페이스 폴더 안에서만 찾는다(`config.Config.work_dir` · `source_dir`).
    "name": "test_resources.MediaFolderTest — 남의 폴더의 파일은 없는 파일과 같은 응답이다",
    "job_id": "잡은 DB 가 아니라 메모리에 있다 — 아래 JobTest 가 본다",
}

MINE, THEIRS = 5001, 7001  # 시드가 쓰는 번호. 어느 테이블에서나 같은 번호다


def seed(url: str, workspace_id: str, n: int, label: str, cfg=None) -> None:
    """그 워크스페이스에 `INT_VARS` 의 테이블마다 id = n 인 행을 하나씩 심는다. `label` 이 그 행들의 글에 들어간다.

    `cfg` 를 주면 **디스크에도** 심는다 — 원본 · 렌더된 클립 · 구간 미리보기 캐시 · 시리즈 배지. 🔴 파일은 행 수준
    보안이 닿지 않는 곳이다. 핸들러가 행을 거치지 않고 id 로 지은 이름(`clip7001.mp4`)에서 파일을 집으면 정책이
    아무리 옳아도 샌다 — 파일이 실제로 있어야 그 실수가 응답의 차이로 드러난다.
    """
    files = {
        "source": f"seed{n}.mp4",                       # source_dir 기준
        "chunk": f"source{n}_chunk0.wav",                # 아래는 work_dir 기준 — 앱이 짓는 이름 그대로다
        "clip": f"clips/clip{n:03d}.mp4",                # pipeline/render.py
        "preview": f"previews/segment{n:04d}.mp4",       # http/studio.py get_segment_preview
        "badge": f"badges/series{n}-seed.png",           # http/layouts.py put_badge
    }
    if cfg is not None:
        # 🔴 그 워크스페이스의 폴더에 심는다 — `cfg.source_dir` · `work_dir` 는 지금 워크스페이스의 폴더다.
        with store.use_workspace(workspace_id):
            for kind, name in files.items():
                path = (cfg.source_dir if kind == "source" else cfg.work_dir) / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(f"{label}의 파일({kind})".encode())
    with store.use_workspace(workspace_id), store.connect(url) as conn:
        conn.execute(
            "insert into sources (id, title, content_type, path, fingerprint, status, youtube_id)"
            " values (%s, %s, 'LECTURE', %s, %s, 'DONE', 'abcDEF12345')",
            (n, f"{label}의 강연", files["source"], f"sha256:{label}"),
        )
        conn.execute(
            "insert into chunks (id, source_id, idx, start_sec, end_sec, path) values (%s, %s, 0, 0, 600, %s)",
            (n, n, files["chunk"]),
        )
        conn.execute(
            "insert into utterances (chunk_id, idx, start_sec, end_sec, text) values (%s, 0, 0, 10, %s)",
            (n, f"{label}의 대사"),
        )
        conn.execute(
            "insert into segments (id, chunk_id, idx, start_sec, end_sec, start_utterance_idx, end_utterance_idx)"
            " values (%s, %s, 0, 0, 100, 0, 0)", (n, n),
        )
        conn.execute("insert into runs (id, source_id, criteria_prompt) values (%s, %s, %s)", (n, n, f"{label}의 기준"))
        conn.execute(
            "insert into run_candidates (id, run_id, ordinal, parts, total_sec) values (%s, %s, 0, %s, 30)",
            (n, n, Jsonb([])),
        )
        conn.execute(
            "insert into clips (id, run_id, segment_id, start_sec, end_sec, title, path, rendered)"
            " values (%s, %s, %s, 0, 30, %s, %s, %s)",
            (n, n, n, f"{label}의 클립", files["clip"] if cfg else None, cfg is not None),
        )
        conn.execute(
            "insert into series (id, name, badge_path) values (%s, %s, %s)",
            (n, f"{label}의 시리즈", files["badge"] if cfg else None),
        )
        conn.execute(
            "insert into question_clusters (id, source_id, canonical_text) values (%s, %s, %s)",
            (n, n, f"{label}의 질문 묶음"),
        )
        conn.execute(
            "insert into questions (id, source_id, text, viewer_id, cluster_id, origin, external_id)"
            " values (%s, %s, %s, 'yt:1', %s, 'comment', %s)", (n, n, f"{label}의 질문", n, f"c-{label}"),
        )
        conn.execute(
            "insert into source_ideas (id, source_id, result) values (%s, %s, %s)", (n, n, Jsonb({"ideas": []}))
        )
        conn.execute(
            "insert into stage_calls (id, stage, prompt, response) values (%s, 'rank', %s, %s)",
            (n, f"{label}의 프롬프트", f"{label}의 응답"),
        )


def fill(path: str, workspace_id: str, n: int) -> str:
    out = path.replace("{workspace_id}", workspace_id)
    for name in INT_VARS:
        out = out.replace("{" + name + "}", str(n))
    for name in ("user_id", "invite_id", "session_id"):
        out = out.replace("{" + name + "}", NO_SUCH_UUID)
    return out.replace("{name}", "x.mp4").replace("{job_id}", "abc")


def path_vars(route) -> set:
    return set(re.findall(r"\{([a-z_]+)\}", route.path))


# 스키마는 통과하지만 **핸들러가 값의 뜻을 보는** 칸. 아무 글자나 넣으면 400 으로 끝나 그 뒤의 id 조회까지 못 간다.
MEANINGFUL = {"verdict": "OK", "origin": "youtube"}
# 첫 바이트를 보는 라우트(시리즈 배지)에 보낼 가장 작은 PNG 꼴.
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 16


def _sample(schema: dict, defs: dict):
    """JSON 스키마를 통과하는 가장 작은 값. 필수 칸만 채운다."""
    if "$ref" in schema:
        return _sample(defs[schema["$ref"].rsplit("/", 1)[-1]], defs)
    if "const" in schema:
        return schema["const"]
    if "enum" in schema:
        return schema["enum"][0]
    if "anyOf" in schema:
        return _sample(next(s for s in schema["anyOf"] if s.get("type") != "null"), defs)
    kind = schema.get("type")
    if kind == "string":
        return "x" * max(1, schema.get("minLength", 1))
    if kind in ("integer", "number"):
        low = max(1, schema.get("minimum", 1), schema.get("exclusiveMinimum", 0) + 1)
        return min(low, schema["maximum"]) if "maximum" in schema else low
    if kind == "boolean":
        return False
    if kind == "array":
        return [_sample(schema.get("items", {"type": "string"}), defs) for _ in range(schema.get("minItems", 0))]
    if kind == "object" or "properties" in schema:
        return {
            key: MEANINGFUL.get(key, _sample(schema["properties"][key], defs)) for key in schema.get("required", [])
        }
    return None


def body_for(route, method: str) -> dict:
    """그 라우트의 본문 검증을 **통과하는** 요청 인자. 🔴 빈 본문을 보내면 필수 칸이 있는 라우트는 422 로 끝나
    핸들러에 닿지 않는다 — 그러면 "남의 id 와 없는 id 가 같은 응답" 이 검증기의 문구끼리 같다는 뜻밖에 안 된다.
    본문 모델의 스키마에서 필수 칸만 채운 값을 만든다(2026-11-30 에 49개 라우트×메서드 전부에서 모델을 통과했다)."""
    field = getattr(route, "body_field", None)
    if field is None or method in ("GET", "DELETE"):
        return {}
    model = field.field_info.annotation
    if not hasattr(model, "model_json_schema"):
        # 바이트를 그대로 받는 라우트(시리즈 배지). 꼴 검사를 지나야 시리즈 조회까지 간다.
        return {"content": PNG, "headers": {"content-type": "image/png"}}
    schema = model.model_json_schema()
    body = _sample(schema, schema.get("$defs", {}))
    if method == "PATCH" and not body and schema.get("properties"):
        # 전부 선택인 PATCH 는 "고칠 값이 없습니다" 로 끝난다. 칸 하나를 채워 행 조회까지 보낸다.
        key = next(iter(schema["properties"]))
        body = {key: MEANINGFUL.get(key, _sample(schema["properties"][key], schema.get("$defs", {})))}
    return {"json": body}


class PathVariableTableTest(ApiAuthTestCase):
    def test_every_path_variable_has_an_isolation_story(self):
        known = set(INT_VARS) | set(UUID_VARS) | set(EXEMPT)
        for route in _api_routes():
            for name in path_vars(route):
                with self.subTest(path=route.path, name=name):
                    self.assertIn(name, known, f"새 경로 변수 `{name}` — 남의 것을 어떻게 막는지 이 파일의 표에 적는다")

    def test_the_seed_covers_every_integer_variable(self):
        seed(self.url, self.workspace_id, MINE, "우리")
        with store.connect(self.url) as conn:
            for name, table in INT_VARS.items():
                with self.subTest(name=name):
                    self.assertIsNotNone(conn.execute(f"select 1 from {table} where id = %s", (MINE,)).fetchone())


class ForeignIdTest(ApiAuthTestCase):
    """🔴 남의 워크스페이스의 id 는 없는 id 와 **같은 응답**이다."""

    def setUp(self):
        super().setUp()
        self.theirs = other_workspace(self.url)
        # 설정이 없어서 끝나는 길("유튜브 앱 키가 없다" · "채널이 연결되지 않았다")을 지나 id 조회까지 가게 한다:
        # 유튜브 앱 키를 넣고 **내** 워크스페이스에 채널을 연결해 둔다. 밖으로 나가는 길은 아래에서 막는다.
        deps.cfg = dataclasses.replace(deps.cfg, youtube_client_id="client-id", youtube_client_secret="client-secret")
        with store.connect(self.url) as conn:
            youtube_channel.save_channel(conn, youtube.Grant(refresh_token="mine", scopes=" ".join(youtube.SCOPES)))
        # 잡은 큐에 띄우지 않는다 — 큐에 닿으면 늘 같은 가짜 잡을 준다. 넘어온 일(work)은 남고, 아래에서 직접 돌려 본다.
        self.fixed = jobs.Job(id="fixed", kind="k", target="t", created_at="2026-11-30T00:00:00+00:00")
        patcher = mock.patch.object(deps.queue, "submit", return_value=self.fixed)
        self.submit = patcher.start()
        self.addCleanup(patcher.stop)
        # 🔴 없는 id · 남의 id 로는 밖(유튜브 · Google)을 부를 일이 없다. 부르는 길이 생기면 여기서 걸린다.
        patcher = mock.patch("urllib.request.urlopen", side_effect=AssertionError("없는 id 로 네트워크를 탔다"))
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def outcome(work) -> tuple:
        """잡이 끝났을 때 화면이 `/jobs/{id}` 로 읽게 될 것 — 결과나 오류 문구. 잡 큐가 하는 것과 같다(jobs.JobQueue._run)."""
        try:
            return ("DONE", repr(work()))
        except AssertionError:
            raise
        except Exception as exc:  # noqa: BLE001 — 큐도 전부 받아 문구로 남긴다
            return ("FAILED", f"{type(exc).__name__}: {exc}")

    def routes(self) -> list:
        found = [r for r in _routes(server.app.routes) if path_vars(r) & set(INT_VARS)]
        self.assertGreater(len(found), 40, "정수 id 를 받는 라우트를 못 찾았다 — 순회가 헛돌았다")
        return found

    def ask_everything(self, client) -> dict:
        answers = {}
        for route in self.routes():
            for method in sorted(route.methods):
                self.submit.reset_mock()
                response = client.request(method, fill(route.path, client.workspace_id, THEIRS), **body_for(route, method))
                answer = (response.status_code, response.text)
                # 🔴 잡을 띄우는 라우트 여럿은 그 id 가 있는지를 **잡 안에서** 본다 — 응답은 어느 쪽이든 "잡 하나" 다.
                # 그래서 넘어온 일을 직접 돌려 그 결과까지 맞춰 본다. 화면은 그것을 잡 조회로 읽는다.
                for call in self.submit.call_args_list:
                    answer += self.outcome(call.args[2])
                answers[(method, route.path)] = answer
        self.assertFalse(self.urlopen.called, "없는 id 로 네트워크를 탔다")
        return answers

    def test_a_foreign_id_answers_exactly_like_a_missing_one(self):
        # 같은 번호를 두 번 묻는다 — 아무도 안 쓸 때 한 번, 남의 워크스페이스가 그 번호를 쓰게 된 뒤에 한 번.
        # 번호가 같으니 문구에 번호가 들어 있어도 비교가 된다. owner 로 묻는다: 행동 메서드까지 전부 핸들러에 닿는다.
        self.login(OWNER)
        missing = self.ask_everything(self.client)
        seed(self.url, self.theirs, THEIRS, "남", deps.cfg)   # 행과 **파일**을 함께 심는다
        foreign = self.ask_everything(self.client)
        self.assertEqual(set(missing), set(foreign))
        # 헛돌지 않았다는 증거 둘. ① 대부분은 핸들러까지 가서 "없다" 는 답을 받았다(검증기의 422 에서 끝나지 않았다).
        not_found = [key for key, answer in missing.items() if answer[0] == 404]
        self.assertGreaterEqual(len(not_found), len(missing) * 2 // 3, sorted(set(missing) - set(not_found)))
        # ② 잡으로 넘어간 것은 그 잡을 끝까지 돌려 봤다.
        ran = [key for key, answer in missing.items() if len(answer) > 2]
        self.assertGreaterEqual(len(ran), 8, ran)
        for key in sorted(missing):
            with self.subTest(method=key[0], path=key[1]):
                self.assertEqual(foreign[key], missing[key])
                self.assertNotIn("남의", " ".join(map(str, foreign[key])))

    def test_the_seed_is_really_there_for_its_own_members(self):
        # 위 검사가 헛돌지 않는다는 증거 — 같은 번호를 그 워크스페이스의 멤버가 물으면 다른 답(진짜 행)이 온다.
        seed(self.url, self.theirs, THEIRS, "남", deps.cfg)
        member = api_client(server.app, role=OWNER, workspace_id=self.theirs)
        self.login(OWNER)
        for path, expected in (
            ("/api/w/{workspace_id}/sources/{source_id}", "남의 강연"),
            ("/api/w/{workspace_id}/chunks/{chunk_id}/utterances", "남의 대사"),
            ("/api/w/{workspace_id}/stage-calls/{call_id}", "남의 프롬프트"),
            ("/api/w/{workspace_id}/sources/{source_id}/clusters", "남의 질문 묶음"),
            # 파일이 나가는 길 넷. 멤버에게는 그 파일이 오고, 밖의 사람에게는 같은 번호로 물어도 오지 않는다.
            ("/api/w/{workspace_id}/clips/{clip_id}/file", "남의 파일(clip)"),
            ("/api/w/{workspace_id}/clips/{clip_id}/source", "남의 파일(source)"),
            ("/api/w/{workspace_id}/series/{series_id}/badge", "남의 파일(badge)"),
            ("/api/w/{workspace_id}/segments/{segment_id}/preview", "남의 파일(preview)"),
        ):
            with self.subTest(path=path):
                theirs = member.get(fill(path, self.theirs, THEIRS))
                self.assertEqual(theirs.status_code, 200, theirs.text)
                self.assertIn(expected, theirs.text)
                self.assertNotIn(expected, self.client.get(fill(path, self.workspace_id, THEIRS)).text)

    def test_listings_hold_only_my_own_rows(self):
        seed(self.url, self.theirs, THEIRS, "남")
        seed(self.url, self.workspace_id, MINE, "우리")
        self.login(VIEWER)
        checked = 0
        for route in _routes(server.app.routes):
            if "GET" not in route.methods or not route.path.startswith("/api/w/") or path_vars(route) - {"workspace_id"}:
                continue
            if "/admin/" in route.path:
                continue
            checked += 1
            with self.subTest(path=route.path):
                response = self.client.get(fill(route.path, self.workspace_id, MINE))
                self.assertNotIn("남의", response.text)
        self.assertGreaterEqual(checked, 5)
        self.assertIn("우리의 강연", self.client.get("/api/sources").text)


class JobTest(ApiAuthTestCase):
    """잡은 메모리에 있다 — 행 수준 보안이 닿지 않는다. 손으로 가른 것을 본다(`studio.get_job` · `list_jobs`)."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(deps, "queue", jobs.JobQueue())
        patcher.start()
        self.addCleanup(patcher.stop)
        self.theirs = other_workspace(self.url)

    def finished(self, workspace_id: str) -> jobs.Job:
        job = deps.queue.submit("render", "clip 1", lambda: {"secret": "남의 결과"}, workspace_id=workspace_id)
        deadline = time.time() + 5
        while job.status not in ("DONE", "FAILED") and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(job.status, "DONE")
        return job

    def test_another_workspaces_job_is_the_same_404_as_none(self):
        job = self.finished(self.theirs)
        self.login(OWNER)
        foreign, missing = self.client.get(f"/api/jobs/{job.id}"), self.client.get("/api/jobs/no-such-job")
        self.assertEqual((foreign.status_code, foreign.text), (missing.status_code, missing.text))
        self.assertEqual(foreign.status_code, 404)
        self.assertEqual(self.client.get("/api/jobs").json(), [])

    def test_its_own_members_see_it(self):
        job = self.finished(self.theirs)
        member = api_client(server.app, role=VIEWER, workspace_id=self.theirs)
        self.assertEqual(member.get(f"/api/jobs/{job.id}").json()["result"], {"secret": "남의 결과"})
        self.assertEqual([j["id"] for j in member.get("/api/jobs").json()], [job.id])

    def test_a_job_started_over_http_belongs_to_the_workspace_in_the_address(self):
        self.login(EDITOR)
        with store.connect(self.url) as conn:
            conn.execute(
                "insert into sources (title, content_type, path, fingerprint, status)"
                " values ('강연', 'LECTURE', 'a.mp4', 'sha256:j', 'DONE')"
            )
        with mock.patch.object(jobs.JobQueue, "_run"):  # 띄우기만 하고 돌리지 않는다
            started = self.client.post("/api/sources/1/aggregate")
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(deps.queue.get(started.json()["id"]).workspace_id, self.workspace_id)
        # 응답에는 워크스페이스를 싣지 않는다 — 걸러 내는 데만 쓰는 값이다.
        self.assertNotIn(self.workspace_id, started.text)


class SecretsTest(ApiAuthTestCase):
    """🔴 읽기 응답 어디에도 비밀이 없다. 키 이름이 아니라 **값**을 찾는다 — 필드 이름을 바꿔도 이 검사는 유효하다."""

    PASSWORD = "the-owners-real-password"
    REFRESH = "refresh-token-that-must-never-leave"
    CONFIG = {
        "gemini_api_key": "gemini-key-that-must-not-leak",
        "jev_api_key": "jev-key-that-must-not-leak",
        "youtube_client_id": "client-id",
        "youtube_client_secret": "client-secret-that-must-not-leak",
        "signup_mode": "code",
        "signup_code": "signup-code-that-must-not-leak",
    }

    def setUp(self):
        super().setUp()
        deps.cfg = dataclasses.replace(deps.cfg, **self.CONFIG)
        # 읽기 라우트 몇이 ffmpeg · ffprobe 를 부른다(편집 화면 · 구간 미리보기). 원본 파일이 없는 시드라 바이너리를
        # 띄우지 않게 막는다 — 여기서 보는 것은 응답의 글이다.
        for name, behavior in (
            ("video_size", {"return_value": (1920, 1080)}), ("video_fps", {"return_value": 30.0}),
            ("font_available", {"return_value": True}),
            ("copy_segment", {"side_effect": ffmpeg.FfmpegError("원본 파일이 없는 시드")}),
        ):
            patcher = mock.patch.object(ffmpeg, name, **behavior)
            patcher.start()
            self.addCleanup(patcher.stop)
        # 🔴 읽기 라우트는 밖을 부르지 않는다(유튜브 · Google). 가짜 refresh token 이 저장돼 있어서, 부르는 라우트가
        # 생기면 테스트가 그 값을 들고 진짜 Google 로 나간다 — 나가기 전에 여기서 걸린다.
        patcher = mock.patch("urllib.request.urlopen", side_effect=AssertionError("읽기 라우트가 네트워크를 탔다"))
        self.urlopen = patcher.start()
        self.addCleanup(patcher.stop)
        seed(self.url, self.workspace_id, MINE, "우리")
        with store.connect(self.url) as conn:
            self.owner_id = users.create(conn, "owner@secret.example", "주인", self.PASSWORD)["id"]
        join(self.url, self.workspace_id, self.owner_id, OWNER)
        self.editor_id = make_user(self.url, email="editor@secret.example")
        join(self.url, self.workspace_id, self.editor_id, EDITOR)
        with store.connect(self.url) as conn:
            self.invite_token = invites.create(conn, self.workspace_id, EDITOR, self.owner_id)["token"]
            self.reset_token = resets.issue(conn, self.owner_id)
            self.password_hash = conn.execute(
                "select password_hash from users where id = %s", (self.owner_id,)
            ).fetchone()["password_hash"]
            youtube_channel.save_channel(conn, youtube.Grant(refresh_token=self.REFRESH, scopes=" ".join(youtube.SCOPES)))
        # 500 이 예외가 아니라 응답으로 오게 한다 — 파일이 없어 죽는 읽기 라우트가 있어도 나머지를 계속 훑는다.
        kwargs = {"raise_server_exceptions": False}
        self.clients = {
            OWNER: api_client(server.app, role=None, user_id=self.owner_id, **kwargs),
            EDITOR: api_client(server.app, role=None, user_id=self.editor_id, **kwargs),
            VIEWER: api_client(server.app, role=VIEWER, **kwargs),
            "guest": api_client(server.app, guest=True, **kwargs),
        }

    def secrets(self) -> dict:
        found = {
            "비밀번호": self.PASSWORD, "비밀번호 해시": self.password_hash, "refresh token": self.REFRESH,
            "초대 토큰": self.invite_token, "재설정 토큰": self.reset_token,
            **{f"설정 {key}": value for key, value in self.CONFIG.items() if "must-not-leak" in value},
            **{f"{who}의 세션 토큰": client.cookies.get(auth.COOKIE_NAME) for who, client in self.clients.items()},
        }
        # 짧은 값은 뺀다 — `shorts` 같은 낱말이면 응답의 키 이름과 겹쳐 헛경보가 난다. 운영 값은 무작위 32자다.
        db_password = deps.cfg.database_url.split("@")[0].rsplit(":", 1)[-1]
        if len(db_password) >= 12:
            found["DB 비밀번호"] = db_password
        return found

    def read_everything(self, client) -> dict:
        """그 사람으로 모든 읽기 라우트를 부른다. (경로 → 응답)"""
        pages = {"/auth/me": client.get("/auth/me")}
        for route in _api_routes():
            if "GET" not in route.methods:
                continue
            path = fill(route.path, self.workspace_id, MINE)
            pages[route.path] = client.get(path, follow_redirects=False)
        self.assertFalse(self.urlopen.called, "읽기 라우트가 네트워크를 탔다")
        return pages

    def test_no_read_response_carries_a_secret(self):
        secrets = self.secrets()
        self.assertGreaterEqual(len(secrets), 12)
        for who, client in self.clients.items():
            pages = self.read_everything(client)
            answered = [p for p, r in pages.items() if r.status_code == 200]
            # 헛돌지 않았다는 증거 — 누구든 꽤 많은 읽기 라우트에서 진짜 본문을 받았다.
            self.assertGreaterEqual(len(answered), 10, f"{who}: 200 이 {len(answered)}개뿐이다")
            for path, response in pages.items():
                for label, secret in secrets.items():
                    with self.subTest(who=who, path=path, secret=label):
                        self.assertNotIn(secret, response.text)
                        self.assertNotIn(secret, str(response.headers))

    def test_only_the_owner_reads_other_peoples_emails(self):
        # 멤버 목록(이메일)은 관리 라우터에만 있다. 둘러보기 계정은 누구나 들어온다 — 거기 실리면 공개다.
        for who in (EDITOR, VIEWER, "guest"):
            for path, response in self.read_everything(self.clients[who]).items():
                for email in ("owner@secret.example", "editor@secret.example"):
                    if who == EDITOR and email == "editor@secret.example":
                        continue  # 자기 이메일은 자기 응답(/auth/me)에 있다
                    with self.subTest(who=who, path=path, email=email):
                        self.assertNotIn(email, response.text)
        members = self.clients[OWNER].get("/api/admin/members")
        self.assertIn("editor@secret.example", members.text)

    def test_the_seeded_data_is_actually_being_read(self):
        text = "".join(r.text for r in self.read_everything(self.clients[VIEWER]).values())
        for expected in ("우리의 강연", "우리의 대사", "우리의 프롬프트"):
            with self.subTest(expected=expected):
                self.assertIn(expected, text)


if __name__ == "__main__":
    import unittest

    unittest.main()
