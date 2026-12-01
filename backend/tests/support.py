"""테스트용 Config 와 DB.

🔴 Config 를 테스트에서 직접 생성하면 필드를 추가할 때마다 전 테스트가 깨진다(실제로 두 번
겪었다). `dataclasses.replace` 로 실제 로딩 결과를 덮어쓰면 새 필드는 자동으로 채워지고,
테스트가 신경 쓰는 값만 명시하게 된다.

DB 는 **진짜 Postgres** 다. SQLite 를 테스트용으로 남기는 이중 방언은 하지 않는다 — 그게
가장 흔한 함정이다. `docker compose up -d db` 로 띄운 서버의 `shorts_test` 데이터베이스를 쓰고
(없으면 만든다), 테스트마다 전 테이블을 truncate 한다. Postgres 가 안 떠 있으면 DB 테스트는
skip 되고 요약에 skipped 로 잡힌다 — 조용히 통과하는 게 아니다.
"""

import contextlib
import dataclasses
import itertools
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg

from shorts_maker import config
from shorts_maker.accounts import sessions, users, workspaces
from shorts_maker.db import store

TEST_DB_NAME = "shorts_test"


def test_database_url() -> str:
    """실제 설정의 URL 에서 데이터베이스 이름만 shorts_test 로 바꾼다. 서버·계정은 같다."""
    parts = urlsplit(config.load().database_url)
    return urlunsplit(parts._replace(path="/" + TEST_DB_NAME))


TEST_URL = test_database_url()

_probe: str | None = None  # None = 아직 안 봄, "" = 접속됨, 그 외 = 실패 이유


def require_db() -> str:
    """Postgres 가 없으면 SkipTest. 한 번만 확인하고 결과를 기억한다."""
    global _probe
    if _probe is None:
        try:
            store.ensure_database(TEST_URL)
            with psycopg.connect(TEST_URL, connect_timeout=3):
                pass
            _probe = ""
        except Exception as exc:  # noqa: BLE001 — 어떤 이유든 "DB 없음"으로 skip
            _probe = f"{type(exc).__name__}: {exc}"
            print(
                f"\n⚠ Postgres 에 붙지 못해 DB 테스트를 건너뛴다: {_probe}\n"
                "   docker compose up -d db   (backend/.env 에 POSTGRES_PASSWORD 필요)\n",
                file=sys.stderr,
            )
    if _probe:
        raise unittest.SkipTest("Postgres 없음 — docker compose up -d db")
    return TEST_URL


def reset_db() -> str:
    """스키마를 최신으로 맞추고 전 테이블을 비운다. 각 테스트의 setUp 에서 부른다.

    스키마가 이미 최신이면 truncate(밀리초)로 끝난다. 아니면(마이그레이션이 바뀌었으면) public
    스키마를 통째로 지우고 다시 만든다.

    🔴 워크스페이스 하나를 새로 만들고 **이 실행 흐름의 워크스페이스**로 넣는다(2026-11-30, 027). 그 뒤에 빌리는
    `store.connect` 는 전부 그 워크스페이스의 연결이라, 테스트가 `insert into sources …` 를 그대로 써도 기본값이
    workspace_id 를 채운다. 앱(TestClient)은 주소로 같은 곳에 들어간다 — `api_client` 가 `/api/…` 를
    `/api/w/<이 워크스페이스>/…` 로 보낸다.
    여기만은 관리 연결이다 — truncate 와 DDL 은 앱 역할로 못 한다.
    🔴 워크스페이스를 `workspaces.create` 로 만들지 않는다 — 그건 기본 템플릿 둘을 넣는다. 테스트는 빈 곳에서 시작한다.
    """
    url = require_db()
    store.set_workspace(None)
    store.set_user(None)
    with store.admin(url) as conn:
        if store.schema_version(conn) != store.SCHEMA_VERSION or set(store.TABLES) - set(store.existing_tables(conn)):
            conn.execute("drop schema public cascade")
            conn.execute("create schema public")
            conn.commit()
            store.apply_schema(conn)
        conn.execute(f"truncate table {', '.join(store.TABLES)} restart identity cascade")
        workspace = conn.execute(
            "insert into workspaces (name) values ('테스트 워크스페이스') returning id"
        ).fetchone()["id"]
        conn.commit()
    store.set_workspace(workspace)
    return url


def other_workspace(url: str, name: str = "남의 워크스페이스") -> str:
    """둘째 워크스페이스를 만들고 id 를 준다. 격리 테스트가 `store.use_workspace(…)` 로 그쪽에 들어간다."""
    with store.admin(url) as conn:
        return str(conn.execute("insert into workspaces (name) values (%s) returning id", (name,)).fetchone()["id"])


def make_config(root: Path, **overrides) -> config.Config:
    base = dataclasses.replace(
        config.load(),
        # 실제 .env 의 키가 테스트로 새어들지 않게 한다.
        gemini_api_key="",
        jev_api_key="",
        youtube_client_id="",
        youtube_client_secret="",
        # 가입 문도 .env 를 따라가지 않는다 — 닫힌 기본값에서 시작하고, 여는 테스트가 직접 연다.
        signup_mode="invite",
        signup_code="",
        # TestClient 는 http 로 붙는다. Secure 쿠키는 http 로 실리지 않는다.
        cookie_secure=False,
        # CLI 가 일할 곳 — 이 테스트의 워크스페이스(reset_db 가 방금 넣었다). 없으면 영상 명령이 거절한다.
        workspace=store.current_workspace() or "",
        database_url=TEST_URL,
        work_root=root / "work",
        source_root=root / "sources",
    )
    # 🔴 `cfg.work_dir` · `cfg.source_dir` 는 **지금 워크스페이스의 폴더**다(`<뿌리>/w/<id>`, update_plan D21).
    # 만들어 두지 않는다 — 쓰는 테스트가 `mkdir(parents=True)` 로 만든다(앱 코드도 쓰기 전에 만든다).
    return dataclasses.replace(base, **overrides)


# ---------------------------------------------------------------- 사람 · 로그인 (2026-11-30, 028)

_serial = itertools.count(1)


def make_user(url: str, name: str = "테스트 사용자", email: str | None = None, guest: bool = False) -> str:
    """계정 하나를 만들고 id 를 준다. 🔴 **비밀번호가 없다** — 해시(scrypt)는 한 번에 0.1초 · 32MB 라 테스트마다
    돌리지 않는다. 그래서 이 계정은 비밀번호로 로그인할 수 없고 `login` 이 세션을 직접 만든다. 비밀번호가 필요한
    테스트(가입 · 로그인 · 변경)만 `users.create` 를 쓴다."""
    with store.connect(url) as conn:
        if guest:
            return users.create_guest(conn)["id"]
        email = email or f"user{next(_serial)}@test.example"
        row = conn.execute(
            "insert into users (email, name) values (%s, %s) returning id", (email, name)
        ).fetchone()
        return str(row["id"])


def join(url: str, workspace_id: str, user_id: str, role: str) -> None:
    with store.connect(url) as conn:
        workspaces.add_member(conn, workspace_id, user_id, role)


def login(url: str, user_id: str, ttl_hours: int = 12) -> str:
    """그 계정의 세션을 만들고 쿠키에 넣을 토큰을 준다."""
    with store.connect(url) as conn:
        return sessions.create(conn, user_id, ttl_hours)


def anonymous_client(app, workspace_id: str | None = None, **client_kwargs):
    """로그인하지 **않은** TestClient. 옛 주소(`/api/sources`)로 불러도 이 테스트의 워크스페이스로 간다.

    주소를 바꿔 보내는 이유: 워크스페이스 라우터의 테스트가 수백 군데에서 `/api/…` 를 부른다. 접두사는 그 테스트들이
    보려는 것이 아니고, 접두사 자체는 `tests/http/test_api_auth.py` 가 본다.
    """
    from fastapi.testclient import TestClient

    workspace_id = str(workspace_id or store.current_workspace())

    class ApiClient(TestClient):
        def request(self, method, url, **kwargs):  # noqa: ANN001 — TestClient 의 서명을 그대로 받는다
            return super().request(method, scope_path(str(url), workspace_id), **kwargs)

    # `raise_server_exceptions=False` 를 넘기면 500 이 예외가 아니라 응답으로 온다(응답 본문을 훑는 테스트용).
    client = ApiClient(app, **client_kwargs)
    client.workspace_id, client.user_id = workspace_id, None
    return client


def sign_in(client, role: str | None = "owner", guest: bool = False, user_id: str | None = None) -> str:
    """그 클라이언트를 로그인시키고 계정 id 를 준다. 앞서 로그인한 세션은 쿠키에서 밀려난다(행은 남는다).

    `role` 을 주면 새 계정을 만들어 클라이언트의 워크스페이스에 그 역할로 넣는다(None 이면 어디에도 속하지 않은 계정).
    `guest=True` 는 둘러보기 계정이다 — 서버에 하나라 있으면 그것을 쓰고, 역할은 viewer 로만 들어간다.
    `user_id` 를 주면 그 계정으로 세션만 하나 더 연다.
    """
    from shorts_maker.http import auth

    if user_id is None:
        if guest:
            with store.connect(TEST_URL) as conn:
                found = users.guest(conn)
            user_id = found["id"] if found else make_user(TEST_URL, guest=True)
            role = role and "viewer"
        else:
            user_id = make_user(TEST_URL)
        if role:
            with store.connect(TEST_URL) as conn:
                already = workspaces.role_of(conn, client.workspace_id, user_id)
            if already is None:
                join(TEST_URL, client.workspace_id, user_id, role)
    client.cookies.set(auth.COOKIE_NAME, login(TEST_URL, user_id))
    client.user_id = user_id
    return user_id


def api_client(app, role: str | None = "owner", workspace_id: str | None = None, guest: bool = False,
               user_id: str | None = None, **client_kwargs):
    """로그인된 TestClient — `anonymous_client` + `sign_in`. 돌려주는 클라이언트의 `workspace_id` · `user_id` 로 누구인지 안다."""
    client = anonymous_client(app, workspace_id, **client_kwargs)
    sign_in(client, role, guest, user_id)
    return client


def scope_path(path: str, workspace_id: str) -> str:
    """`/api/…` 를 `/api/w/<워크스페이스>/…` 로. 이미 워크스페이스가 실렸거나 워크스페이스 밖의 주소(계정 라우터)는 그대로 둔다."""
    # 🔴 `/api/me` 는 **칸 단위**로 맞춘다. 글자 접두사로 보면 `/api/media` 까지 계정 라우터의 주소로 읽혀
    #    워크스페이스가 안 붙는다(2026-12-01 에 그 실수로 `/api/media` 가 404 였다).
    bare = path.split("?", 1)[0]
    outside = bare == "/api/me" or bare.startswith(("/api/w/", "/api/me/", "/api/youtube/callback"))
    if not path.startswith("/api/") or outside:
        return path
    return f"/api/w/{workspace_id}{path[len('/api'):]}"


class DbTestCase(unittest.TestCase):
    """비운 테스트 DB 에 연결된 `self.conn` 을 주는 케이스. 연결은 tearDown 에서 풀로 돌아간다.

    `self.conn` 은 psycopg 연결이다 — `execute(...).fetchone()` 이 dict 를 돌려주고, 커밋은 명시적으로
    `self.conn.commit()`. 롤백된 채 끝나도 다음 테스트가 truncate 하므로 상관없다.
    """

    def setUp(self) -> None:
        self.url = reset_db()
        self._stack = contextlib.ExitStack()
        self.conn = self._stack.enter_context(store.connect(self.url))
        self.addCleanup(self._stack.close)
