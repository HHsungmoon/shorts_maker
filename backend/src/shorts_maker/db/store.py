"""Postgres 접속과 스키마 적용.

2026-09-06 에 SQLite 에서 옮겼다(update_plan D5 번복). 이유는 셋 — ① SQLite 는 CHECK·제약을
ALTER 로 못 바꿔 마이그레이션마다 테이블 재생성 곡예가 필요했다(v9 에서 실제로 겪었다),
② 서비스가 되면 잡 워커를 별도 프로세스로 빼야 하는데 단일 쓰기 잠금이 웹 서버와 워커를 서로
막는다, ③ 사용자·인가가 붙으면 전 테이블에 소유자 스코프가 들어가고 그건 Postgres 에선 ALTER
한 줄이다. ORM 은 쓰지 않는다 — SQL 이 눈에 보이는 게 지금 코드의 장점이고, 런타임 근거가 없다.

마이그레이션은 `migrations/NNN_*.sql` 을 번호 순으로 적용하고 `schema_version` 에 적는다.
🔴 파일 하나 = 트랜잭션 하나. Postgres 는 DDL 도 트랜잭션이라 중간에 죽으면 그 파일은 통째로
되돌아가고, 다음 기동 때 다시 시도된다. 이미 적용된 파일은 절대 고치지 않는다 — 새 번호로 덧붙인다.

🔴 **연결이 둘이다**(2026-11-30, 마이그레이션 027 · update_plan D18).
  · `connect(url)` — 앱이 쓰는 연결. 풀에서 빌리고, 일반 역할(`shorts_app`)이라 **행 수준 보안**에 걸린다.
    빌릴 때 지금 워크스페이스(`use_workspace`)와 사용자(`set_user`)를 연결에 넣는다. 워크스페이스를 안 넣었으면
    0행이고 INSERT 는 거절된다
  · `admin(url)` — 관리 연결. 역할을 바꾸지 않아(superuser) 정책을 건너뛴다. 마이그레이션 · 기동 때의 정리 ·
    `sm db …` · 테스트의 truncate 만 쓴다. 🔴 요청을 처리하는 코드가 이걸 쓰면 격리가 통째로 꺼진다
"""

import contextvars
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

MIGRATIONS_DIR = Path(__file__).with_name("migrations")

# `sm db status` 가 세는 테이블. 새 테이블을 만들면 여기도 넣는다(tests/db 가 확인한다).
TABLES = (
    "sources", "chunks", "utterances", "segments", "runs", "run_candidates",
    "clips", "clip_parts", "clip_reviews",
    "stage_calls", "question_clusters", "questions", "embeddings",
    "admin_standards", "youtube_channel", "clip_uploads", "transcripts", "stt_spans", "question_replies",
    "source_comments", "reaction_summaries", "short_stats", "short_stats_daily",
    # 숏폼 편집(019). 🔴 테스트의 truncate 가 기본 템플릿 둘(시드)까지 지운다 — 테스트는 자기 템플릿을 넣는다.
    "templates", "series",
    # 관리자 숏폼의 AI 추천(023, tease §5-11)
    "source_ideas",
)


# 워크스페이스로 갈리지 않는 테이블(계정 쪽 — 026 · 028). 정책이 없다. 나머지 `TABLES` 는 전부 workspace_id 와 정책을
# 가져야 하고 tests/db/test_workspace_scope.py 가 그 둘을 맞춰 본다.
# 🔴 이 테이블들의 SQL 은 `accounts/` 안에만 둔다(tests/accounts/test_boundary.py) — 정책이 없으니 앱 연결로 전 행이 읽힌다.
ACCOUNT_TABLES = ("workspaces", "users", "memberships", "sessions", "invites", "password_resets")
TABLES = TABLES + ACCOUNT_TABLES

# 앱 역할(027). 로그인하지 않는 역할이고 풀이 연결을 만들 때 이 역할로 바꾼다.
APP_ROLE = "shorts_app"


class SchemaError(RuntimeError):
    pass


# ---------------------------------------------------------------- 지금 워크스페이스 · 사용자

# 이 실행 흐름이 어느 워크스페이스의 일을 하는가. `connect` 가 빌릴 때 읽어 연결에 넣는다.
#
# 인자로 넘기지 않고 컨텍스트 변수로 두는 이유: 연결을 빌리는 곳이 124곳이고 그 사이의 함수가 전부 `conn` 만
# 받는다. 인자로 하면 그 전부의 서명이 바뀌고, 한 곳이 빠뜨리면 그 연결은 워크스페이스 없이 돈다.
# 🔴 스레드를 넘어가지 않는다 — 워커 스레드에는 컨텍스트를 **복사해** 넘겨야 보인다(jobs.JobQueue.submit).
#    FastAPI 는 동기 의존성에서 넣은 값이 엔드포인트에 안 보인다 — 비동기 의존성에서 넣는다(http/deps.require_member).
#
# 누가 정하나(2026-11-30, 3단계): 요청은 주소의 `/api/w/{workspace_id}` 와 소속 검사가, CLI 는 `--workspace` 가,
# 테스트는 `support.reset_db` 가 정한다. 2단계에 있던 "가장 먼저 생긴 워크스페이스로" 는 지웠다.
_workspace: contextvars.ContextVar[str | None] = contextvars.ContextVar("shorts_workspace", default=None)

# 누가 하는가(028). 격리와는 무관하다 — `stage_calls.user_id` 의 기본값이 이 값을 읽어 "누가 했는지" 를 남긴다.
# 워크스페이스와 같은 길로 가므로 잡 워커에도 따라간다. CLI 는 사람이 없어 비어 있다.
_user: contextvars.ContextVar[str | None] = contextvars.ContextVar("shorts_user", default=None)


def current_workspace() -> str | None:
    return _workspace.get()


def set_workspace(workspace_id: str | None) -> None:
    """이 실행 흐름의 워크스페이스를 정한다(요청 하나 · CLI 명령 하나 · 테스트 하나). 되돌리지 않는다."""
    _workspace.set(str(workspace_id) if workspace_id is not None else None)


@contextmanager
def use_workspace(workspace_id: str | None) -> Iterator[None]:
    """블록 안에서만 다른 워크스페이스로 일한다. 나오면 앞의 값으로 돌아간다."""
    token = _workspace.set(str(workspace_id) if workspace_id is not None else None)
    try:
        yield
    finally:
        _workspace.reset(token)


def current_user() -> str | None:
    return _user.get()


def set_user(user_id: str | None) -> None:
    """이 실행 흐름의 사용자를 정한다. 요청의 인증 의존성만 부른다(http/deps.py)."""
    _user.set(str(user_id) if user_id is not None else None)


def enter_workspace(conn: psycopg.Connection, workspace_id: str) -> None:
    """이 연결을 **지금 트랜잭션 안에서만** 그 워크스페이스로 돌린다. 커밋 · 롤백하면 빌릴 때의 값으로 돌아간다.

    쓰는 곳은 하나다 — 워크스페이스를 **만드는 순간** 그 안에 첫 행(기본 템플릿)을 넣을 때(accounts/workspaces.py).
    만드는 요청은 아직 그 워크스페이스의 요청이 아니어서 컨텍스트 변수가 비어 있다. 🔴 요청을 다른 워크스페이스로
    옮기는 용도로 쓰지 않는다 — 그건 소속 검사를 건너뛰는 길이다.
    """
    conn.execute("select set_config('app.workspace_id', %s, true)", (str(workspace_id),))


# ---------------------------------------------------------------- 접속

_pools: dict[str, ConnectionPool] = {}
_pools_lock = threading.Lock()

DEFAULT_POOL_MAX = 8
_pool_max = DEFAULT_POOL_MAX


def set_pool_max(n: int) -> None:
    """풀 크기를 정한다(`SHORTS_DB_POOL_MAX`).

    🔴 **풀이 만들어지기 전에** 불러야 한다 — 풀은 URL 당 한 번 만들어져 프로세스가 죽을 때까지
    그대로다. 서버는 기동 때 부른다(http/server.py::serve). CLI·테스트는 기본값으로 돈다.
    """
    global _pool_max
    _pool_max = max(1, n)


def pool(url: str) -> ConnectionPool:
    """URL 당 풀 하나. 프로세스 안에서 공유한다 — API 스레드와 잡 워커가 같은 풀을 쓴다.

    기본 8: uvicorn 의 동기 엔드포인트는 스레드풀에서 돌고 잡 워커는 1개다. 조회가 인덱스 조회와
    수백 행 스캔뿐이라 한 요청이 연결을 쥐는 시간이 ms 단위고, 8개면 그 수십 배의 동시 요청을
    받아넘긴다.

    운영은 20이다(compose.yaml 의 `SHORTS_DB_POOL_MAX`). 🔴 크게 잡는 비용은 **연결 자체가 아니다** —
    실측(2026-09-16): 연결 하나가 1.8MB 이고 20연결을 유지해도 db 컨테이너는 47MiB → 81MiB 였다.
    상한을 400m → 600m 로 올린 건 autovacuum(64MB × 워커 3)과 work_mem(4MB × 정렬 × 연결) 쪽
    꼬리 때문이다. 그래서 풀을 더 키울 일이 생기면 보는 값은 연결 수가 아니라 **그 두 개**다.
    """
    with _pools_lock:
        found = _pools.get(url)
        if found is None:
            found = ConnectionPool(
                url, min_size=1, max_size=_pool_max, open=True,
                # 행을 dict 로 받는다. `row["col"]` 이 코드 전체의 관례다.
                kwargs={"row_factory": dict_row},
                configure=_as_app_role, reset=_clear_scope,
            )
            _pools[url] = found
        return found


def _as_app_role(conn: psycopg.Connection) -> None:
    """풀이 연결을 **만들 때** 한 번. 풀 안의 연결은 기본 상태가 "앱 역할 · 워크스페이스 없음" 이다.

    접속 계정(shorts)은 superuser 라 행 수준 보안을 건너뛴다. 일반 역할로 바꿔야 정책에 걸린다.
    🔴 주입된 SQL 은 `reset role` 로 되돌릴 수 있다 — 이 장치는 **빠뜨린 조건**을 막는 것이고 SQL 주입을 막는
    것은 자리표시자다(지금 SQL 은 전부 `%s` 다). 더 단단하게 하려면 로그인하는 별도 역할로 접속을 바꾼다.
    """
    try:
        conn.execute(psycopg.sql.SQL("set role {}").format(psycopg.sql.Identifier(APP_ROLE)))
    except psycopg.errors.InvalidParameterValue as exc:
        # 027 이전의 DB — 역할이 아직 없다. 풀이 재시도를 거듭하다 시간 초과로 죽기 전에 할 일을 말한다.
        raise SchemaError(f"DB 역할 {APP_ROLE} 이 없다 — `sm db init` 으로 마이그레이션을 먼저 적용한다") from exc
    conn.commit()


def _clear_scope(conn: psycopg.Connection) -> None:
    """풀에 **돌아올 때**마다. 앞 요청의 워크스페이스와 사용자가 다음에 빌리는 쪽으로 새지 않게 비운다."""
    conn.execute("select set_config('app.workspace_id', '', false), set_config('app.user_id', '', false)")
    conn.commit()


@contextmanager
def connect(url: str) -> Iterator[psycopg.Connection]:
    """`with store.connect(url) as conn:` — 정상 종료면 commit, 예외면 rollback 하고 풀에 돌려준다.

    안에서 `conn.commit()` 을 불러도 된다(긴 잡이 중간 결과를 먼저 굳힐 때). 🔴 STT 처럼 몇 분 도는
    계산 앞에서는 먼저 commit 해서 트랜잭션을 끊는다 — 읽기만 했어도 트랜잭션이 열려 있다.

    🔴 지금 워크스페이스(`current_workspace`)와 사용자(`current_user`)를 연결에 넣는다. **세션 단위**로 넣고 바로
    커밋한다 — 트랜잭션 단위(`set local`)면 긴 잡이 중간에 부르는 `conn.commit()` 에서 사라지고, 커밋하지 않으면 그 뒤의
    rollback 이 설정까지 되돌린다(SET 도 트랜잭션을 탄다). 워크스페이스가 없으면 그 연결은 워크스페이스 테이블에서
    0행만 보고 INSERT 는 정책이 거절한다 — 계정 쪽 테이블(로그인 · 가입)은 그 상태로 읽고 쓴다.
    """
    workspace, user = _workspace.get(), _user.get()
    with pool(url).connection() as conn:
        if workspace is not None or user is not None:
            # 풀의 연결은 둘 다 비운 상태로 돌아와 있다(`_clear_scope`). 없는 쪽은 빈 값으로 둔다.
            conn.execute(
                "select set_config('app.workspace_id', %s, false), set_config('app.user_id', %s, false)",
                (workspace or "", user or ""),
            )
            conn.commit()
        yield conn


@contextmanager
def admin(url: str) -> Iterator[psycopg.Connection]:
    """관리 연결 — 역할을 바꾸지 않아 정책을 건너뛴다. 풀을 쓰지 않고 그때그때 열고 닫는다.

    쓰는 곳은 넷뿐이다: 마이그레이션(`apply_schema`), 서버 기동 때 매달린 잡 정리, `sm db …` · `sm doctor`,
    테스트의 truncate. 🔴 요청을 처리하는 경로에서 부르지 않는다 — 전 워크스페이스의 행이 보인다.
    """
    with psycopg.connect(url, row_factory=dict_row) as conn:
        yield conn


def close_pools() -> None:
    """테스트·종료 시. 열린 풀을 닫는다."""
    with _pools_lock:
        for p in _pools.values():
            p.close()
        _pools.clear()


# ---------------------------------------------------------------- 스키마

def migration_files() -> list[tuple[int, Path]]:
    found = []
    for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
        try:
            found.append((int(path.name.split("_", 1)[0]), path))
        except ValueError as exc:
            raise SchemaError(f"마이그레이션 파일명은 NNN_이름.sql 이어야 한다: {path.name}") from exc
    return found


SCHEMA_VERSION = max((n for n, _ in migration_files()), default=0)


def schema_version(conn: psycopg.Connection) -> int:
    conn.execute(
        "create table if not exists schema_version"
        " (version integer primary key, applied_at timestamptz not null default now())"
    )
    row = conn.execute("select max(version) as v from schema_version").fetchone()
    conn.commit()
    return row["v"] or 0


def applied_version(conn: psycopg.Connection) -> int:
    """적용된 스키마 버전을 **읽기만** 한다. 앱 연결용이다 — `schema_version()` 은 표가 없으면 만드는데,
    앱 역할은 DDL 권한이 없어 "이미 있으면 건너뛴다" 조차 권한 오류다(027)."""
    return conn.execute("select max(version) as v from schema_version").fetchone()["v"] or 0


def apply_schema(conn: psycopg.Connection) -> int:
    """아직 안 된 마이그레이션 파일을 번호 순으로 적용한다. 파일 하나가 트랜잭션 하나다."""
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        raise SchemaError(f"DB 가 v{current} 인데 코드는 v{SCHEMA_VERSION} 이다 — 코드가 오래됐다")
    for number, path in migration_files():
        if number <= current:
            continue
        # 파라미터 없는 execute 는 여러 문장을 한 번에 보낸다. 실패하면 파일 전체가 롤백된다.
        conn.execute(path.read_text(encoding="utf-8"))
        conn.execute("insert into schema_version (version) values (%s)", (number,))
        conn.commit()
    return SCHEMA_VERSION


def existing_tables(conn: psycopg.Connection) -> list[str]:
    rows = conn.execute(
        "select table_name from information_schema.tables"
        " where table_schema = 'public' and table_type = 'BASE TABLE' order by table_name"
    ).fetchall()
    return [r["table_name"] for r in rows]


def row_counts(conn: psycopg.Connection) -> dict[str, int]:
    present = set(existing_tables(conn))
    # 테이블명은 TABLES 상수에서만 오므로 f-string 삽입이 안전하다(사용자 입력 아님).
    return {t: conn.execute(f"select count(*) as n from {t}").fetchone()["n"] for t in TABLES if t in present}


def reset(url: str) -> None:
    """public 스키마를 통째로 지우고 다시 만든다. 되돌릴 수 없다 — 호출부에서 명시적 동의를 받는다."""
    with admin(url) as conn:
        conn.execute("drop schema public cascade")
        conn.execute("create schema public")
        conn.commit()


def ensure_database(url: str) -> None:
    """URL 의 데이터베이스가 없으면 만든다(테스트 DB 용). 같은 서버의 `postgres` DB 로 붙어서 한다.

    CREATE DATABASE 는 트랜잭션 안에서 못 돌아 autocommit 이 필요하다.
    """
    info = psycopg.conninfo.conninfo_to_dict(url)
    name = info.pop("dbname")
    with psycopg.connect(**info, dbname="postgres", autocommit=True) as admin:
        exists = admin.execute("select 1 from pg_database where datname = %s", (name,)).fetchone()
        if not exists:
            admin.execute(psycopg.sql.SQL("create database {}").format(psycopg.sql.Identifier(name)))


# ---------------------------------------------------------------- 소스 잠금

# 어드바이저리 락의 네임스페이스. 다른 용도의 락과 키가 겹치지 않게 첫 인자를 고정한다.
SOURCE_LOCK_NS = 8317


class SourceBusy(RuntimeError):
    pass


@contextmanager
def source_lock(conn: psycopg.Connection, source_id: int, what: str = "작업") -> Iterator[None]:
    """이 원본을 건드리는 긴 작업을 **한 번에 하나만** 돌게 한다.

    🔴 실제로 당했다(2026-09-06): 4조각 전사가 도는 중에 화면에서 "다시 추출" 을 누르자 청크가
    삭제됐고, 마지막 조각의 발화를 넣던 STT 가 외래키 위반으로 죽었다. API 는 잡 큐가 워커
    하나라 동시 실행이 구조적으로 없지만 **CLI 는 그 큐를 우회한다** — 그래서 DB 에 건다.

    `pg_try_advisory_lock` 을 쓰는 이유: 연결이 끊기면 **자동으로 풀린다.** 상태 컬럼으로 하면
    프로세스가 죽었을 때 RUNNING 이 남아 손으로 치워야 한다.
    """
    got = conn.execute(
        "select pg_try_advisory_lock(%s, %s) as ok", (SOURCE_LOCK_NS, source_id)
    ).fetchone()["ok"]
    if not got:
        raise SourceBusy(
            f"source {source_id} 에 다른 {what}이 돌고 있다 — 끝난 뒤에 다시 시도한다"
        )
    try:
        yield
    finally:
        # 🔴 락은 **세션**에 걸린다. 커밋/롤백으로 풀리지 않으므로 반드시 여기서 푼다.
        conn.execute("select pg_advisory_unlock(%s, %s)", (SOURCE_LOCK_NS, source_id))


def source_is_busy(conn: psycopg.Connection, source_id: int) -> bool:
    """지금 잠겨 있는가. 화면이 버튼을 미리 잠그는 데 쓴다 — 판단의 근거는 락 자체다."""
    row = conn.execute(
        """select count(*) as n from pg_locks
           where locktype = 'advisory' and classid = %s and objid = %s and granted""",
        (SOURCE_LOCK_NS, source_id),
    ).fetchone()
    return row["n"] > 0
