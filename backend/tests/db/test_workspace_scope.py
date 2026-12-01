"""워크스페이스 격리 — 행 수준 보안이 실제로 막는가 (마이그레이션 027, update_plan D18).

🔴 이 파일이 지키는 것은 **새 코드가 격리를 빠뜨릴 수 없다**는 것이다. 몇 테이블을 골라 확인하지 않고
`store.TABLES` 를 돈다 — 새 테이블을 만들고 workspace_id 나 정책을 빼면 여기서 걸린다(인증 경계를 라우트 테이블
순회로 지키는 tests/http/test_api_auth.py 와 같은 방식이다).

  1. 계정 쪽이 아닌 모든 테이블은 workspace_id(not null) · 켜진 행 수준 보안 · 정책을 가진다
  2. 워크스페이스 테이블 사이의 외래키는 전부 workspace_id 를 포함한다 — 외래키 검사는 정책을 건너뛴다
  3. 남의 워크스페이스의 행은 0행이고, 워크스페이스 없는 연결은 아무것도 못 보고 못 넣는다
  4. 반납한 연결에 앞 사람의 워크스페이스가 남지 않는다
  5. 잡 워커 스레드가 잡을 띄운 쪽의 워크스페이스로 돈다
  6. 정책을 건너뛰는 관리 연결(`store.admin`)을 빌리는 곳은 기동과 운영자 명령뿐이다(2026-12-01)
"""

import ast
import threading
import unittest
import uuid
from pathlib import Path

import psycopg

from shorts_maker import jobs
from shorts_maker.db import store

from ..support import DbTestCase, other_workspace

SCOPED = [t for t in store.TABLES if t not in store.ACCOUNT_TABLES]


class ScopeTestCase(DbTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.mine = store.current_workspace()
        self.theirs = other_workspace(self.url)

    def add_source(self, fingerprint: str = "sha256:a") -> int:
        with store.connect(self.url) as conn:
            return conn.execute(
                "insert into sources (title, content_type, path, fingerprint) values ('강연', 'LECTURE', 'a.mp4', %s)"
                " returning id", (fingerprint,)
            ).fetchone()["id"]

    def count(self, table: str = "sources") -> int:
        with store.connect(self.url) as conn:
            return conn.execute(f"select count(*) as n from {table}").fetchone()["n"]


class EveryTableIsFencedTest(ScopeTestCase):
    """🔴 `store.TABLES` 순회. 테이블을 새로 만들면 자동으로 이 검사에 들어온다."""

    def test_there_are_tables_to_check(self):
        self.assertGreaterEqual(len(SCOPED), 20)

    def test_every_table_has_a_not_null_workspace_column(self):
        with store.admin(self.url) as conn:
            rows = conn.execute(
                "select table_name, is_nullable from information_schema.columns"
                " where table_schema = 'public' and column_name = 'workspace_id'"
            ).fetchall()
        found = {r["table_name"]: r["is_nullable"] for r in rows}
        for table in SCOPED:
            with self.subTest(table=table):
                self.assertEqual(found.get(table), "NO")

    def test_every_table_has_row_security_and_a_policy(self):
        with store.admin(self.url) as conn:
            enabled = {r["relname"] for r in conn.execute(
                "select relname from pg_class where relnamespace = 'public'::regnamespace and relrowsecurity"
            ).fetchall()}
            policies = {r["tablename"]: r["qual"] for r in conn.execute(
                "select tablename, qual from pg_policies where schemaname = 'public'"
            ).fetchall()}
        for table in SCOPED:
            with self.subTest(table=table):
                self.assertIn(table, enabled)
                self.assertIn("app.workspace_id", policies.get(table, ""))

    def test_account_tables_have_no_policy(self):
        # 계정 쪽은 워크스페이스 **밖**에 있다 — 로그인은 워크스페이스를 고르기 전에 일어난다.
        with store.admin(self.url) as conn:
            enabled = {r["relname"] for r in conn.execute(
                "select relname from pg_class where relnamespace = 'public'::regnamespace and relrowsecurity"
            ).fetchall()}
        for table in store.ACCOUNT_TABLES:
            self.assertNotIn(table, enabled)

    def test_every_foreign_key_between_them_carries_the_workspace(self):
        # 🔴 외래키 검사는 정책을 건너뛴다. 한 칸짜리가 하나라도 남으면 그 칸으로 남의 부모를 가리킬 수 있다.
        with store.admin(self.url) as conn:
            rows = conn.execute(
                """select child.relname as child, parent.relname as parent, c.conname,
                          (select array_agg(a.attname::text) from pg_attribute a
                            where a.attrelid = c.conrelid and a.attnum = any(c.conkey)) as cols
                   from pg_constraint c
                   join pg_class child on child.oid = c.conrelid
                   join pg_class parent on parent.oid = c.confrelid
                   where c.contype = 'f' and c.connamespace = 'public'::regnamespace"""
            ).fetchall()
        between = [r for r in rows if r["child"] in SCOPED and r["parent"] in SCOPED]
        self.assertGreaterEqual(len(between), 30)
        for row in between:
            with self.subTest(fk=row["conname"]):
                self.assertIn("workspace_id", row["cols"])

    def test_the_app_connection_is_not_a_superuser(self):
        # 이게 superuser 면 위의 정책이 전부 장식이다.
        row = self.conn.execute(
            "select current_user as who, (select rolsuper from pg_roles where rolname = current_user) as su"
        ).fetchone()
        self.assertEqual((row["who"], row["su"]), (store.APP_ROLE, False))


class RowsStayInsideTest(ScopeTestCase):
    def test_another_workspace_sees_none_of_my_rows(self):
        source_id = self.add_source()
        self.assertEqual(self.count(), 1)
        with store.use_workspace(self.theirs):
            self.assertEqual(self.count(), 0)
            with store.connect(self.url) as conn:
                # id 를 알아도 못 읽고, 못 고치고, 못 지운다.
                self.assertIsNone(conn.execute("select 1 from sources where id = %s", (source_id,)).fetchone())
                self.assertEqual(conn.execute("update sources set title = 'x' where id = %s", (source_id,)).rowcount, 0)
                self.assertEqual(conn.execute("delete from sources where id = %s", (source_id,)).rowcount, 0)
        self.assertEqual(self.count(), 1)

    def test_a_connection_without_a_workspace_sees_nothing_and_cannot_insert(self):
        # 🔴 닫힌 쪽으로 실패한다. 워크스페이스를 넣는 것을 잊은 코드는 새는 대신 빈 화면과 오류를 낸다.
        self.add_source()
        with store.use_workspace(None):
            self.assertEqual(self.count(), 0)
            # 기본값이 null 이 되어 정책의 조건을 통과하지 못한다(not null 보다 정책이 먼저 본다).
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                self.add_source("sha256:b")

    def test_a_row_cannot_be_written_into_another_workspace(self):
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            with store.connect(self.url) as conn:
                conn.execute(
                    "insert into sources (title, content_type, path, fingerprint, workspace_id)"
                    " values ('강연', 'LECTURE', 'a.mp4', 'sha256:z', %s)", (self.theirs,)
                )
        source_id = self.add_source()
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            with store.connect(self.url) as conn:
                conn.execute("update sources set workspace_id = %s where id = %s", (self.theirs, source_id))

    def test_a_child_cannot_hang_off_another_workspaces_parent(self):
        # 🔴 이 테스트가 두 칸 외래키의 이유다. 한 칸짜리였을 때 이 INSERT 가 들어갔다(설계 14절).
        source_id = self.add_source()
        with store.use_workspace(self.theirs):
            with self.assertRaises(psycopg.errors.ForeignKeyViolation):
                with store.connect(self.url) as conn:
                    conn.execute(
                        "insert into chunks (source_id, idx, start_sec, end_sec, path) values (%s, 0, 0, 60, 'c.wav')",
                        (source_id,),
                    )

    def test_two_workspaces_can_register_the_same_video(self):
        # 지문 · 템플릿 이름 · 시리즈 이름의 유일 제약이 워크스페이스 안으로 들어왔다.
        self.add_source("sha256:same")
        with store.use_workspace(self.theirs):
            self.add_source("sha256:same")
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.add_source("sha256:same")

    def test_each_workspace_has_its_own_youtube_channel(self):
        for workspace, token in ((self.mine, "mine"), (self.theirs, "theirs")):
            with store.use_workspace(workspace), store.connect(self.url) as conn:
                conn.execute("insert into youtube_channel (refresh_token, scopes) values (%s, 's')", (token,))
        with store.connect(self.url) as conn:
            rows = conn.execute("select refresh_token from youtube_channel").fetchall()
        self.assertEqual([r["refresh_token"] for r in rows], ["mine"])

    def test_set_null_still_clears_only_the_parent_column(self):
        # `on delete set null (col)` — workspace_id 까지 비우면 not null 에 걸려 부모를 지울 수 없게 된다.
        source_id = self.add_source()
        with store.connect(self.url) as conn:
            conn.execute("insert into stage_calls (source_id, stage) values (%s, 'stt')", (source_id,))
            conn.execute("delete from sources where id = %s", (source_id,))
            row = conn.execute("select source_id, workspace_id from stage_calls").fetchone()
        self.assertIsNone(row["source_id"])
        self.assertEqual(str(row["workspace_id"]), self.mine)

    def test_workspace_ids_are_uuid7(self):
        self.assertEqual(uuid.UUID(self.mine).version, 7)


class ConnectionHygieneTest(ScopeTestCase):
    def test_a_returned_connection_forgets_its_workspace(self):
        # 🔴 풀이 연결을 돌려쓴다. 앞 요청의 워크스페이스가 남으면 다음 요청이 남의 데이터를 본다.
        self.add_source()
        with store.connect(self.url) as conn:
            self.assertEqual(conn.execute("select current_setting('app.workspace_id', true) as w").fetchone()["w"], self.mine)
        with store.use_workspace(None):
            for _ in range(store.DEFAULT_POOL_MAX + 2):   # 풀의 연결을 한 바퀴 넘게 돈다
                with store.connect(self.url) as conn:
                    left = conn.execute("select current_setting('app.workspace_id', true) as w").fetchone()["w"]
                    self.assertIn(left, ("", None))
                    self.assertEqual(conn.execute("select count(*) as n from sources").fetchone()["n"], 0)

    def test_the_workspace_survives_commit_and_rollback_inside_the_block(self):
        # 긴 잡은 중간에 commit 한다. 트랜잭션 단위 설정이면 첫 commit 에서 사라져 그 뒤가 0행이 된다.
        self.add_source()
        with store.connect(self.url) as conn:
            conn.commit()
            self.assertEqual(conn.execute("select count(*) as n from sources").fetchone()["n"], 1)
            conn.rollback()
            self.assertEqual(conn.execute("select count(*) as n from sources").fetchone()["n"], 1)

    def test_a_plain_thread_does_not_inherit_the_workspace(self):
        # 컨텍스트 변수는 스레드를 넘어가지 않는다 — 그래서 잡 큐가 복사해 넘긴다(아래 테스트).
        seen = []
        thread = threading.Thread(target=lambda: seen.append(store.current_workspace()))
        thread.start()
        thread.join()
        self.assertEqual(seen, [None])

    def test_a_job_runs_in_the_workspace_that_submitted_it(self):
        self.add_source()
        queue = jobs.JobQueue()
        with store.use_workspace(self.theirs):
            theirs = queue.submit("count", "sources", self.count)
        self._wait(queue, theirs.id)
        mine = queue.submit("count", "sources", self.count)
        self._wait(queue, mine.id)
        self.assertEqual((queue.get(theirs.id).result, queue.get(mine.id).result), (0, 1))

    def _wait(self, queue: jobs.JobQueue, job_id: str) -> None:
        done = threading.Event()
        for _ in range(200):
            if queue.get(job_id).status in ("DONE", "FAILED"):
                return
            done.wait(0.02)
        self.fail("잡이 끝나지 않았다")


class AdminConnectionTest(unittest.TestCase):
    """🔴 관리 연결(`store.admin`)은 행 수준 보안을 **건너뛴다.** 요청을 처리하는 코드가 이것을 빌리면 그 핸들러는
    모든 워크스페이스의 행을 본다 — 위의 정책이 전부 옳아도 샌다. DB 없이 소스만 읽는다.

    빌려도 되는 곳을 이름으로 적어 둔다. 새로 빌리는 곳이 생기면 여기서 실패하고, 그 사람이 "이것이 요청을 처리하는
    코드가 아닌가" 를 정해야 한다.
    """

    ALLOWED = {
        ("cli/main.py", "_cmd_db_init"),     # 마이그레이션 적용
        ("cli/main.py", "_cmd_db_status"),   # 전 워크스페이스의 행 수 — 운영자의 눈
        ("doctor.py", "_check_db"),          # 스키마 버전 확인
        ("http/server.py", "serve"),         # 기동 때의 마이그레이션과 정리. 요청을 받기 전이다
    }

    def borrowers(self) -> set:
        root = Path(store.__file__).parents[1]
        found = set()
        for path in root.rglob("*.py"):
            if path == Path(store.__file__):
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            owner = {}  # 노드 → 그것을 감싼 함수 이름
            for func in ast.walk(tree):
                if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for node in ast.walk(func):
                        owner[node] = func.name   # 안쪽 함수가 뒤에 돌아 덮어쓴다 — 가장 안쪽 이름이 남는다
            where = path.relative_to(root).as_posix()
            for node in ast.walk(tree):
                through_module = (
                    isinstance(node, ast.Attribute) and node.attr == "admin"
                    and isinstance(node.value, ast.Name) and node.value.id == "store"
                )
                # `from ..db.store import admin` 으로 이름만 들여와도 같은 것이다.
                by_name = isinstance(node, ast.ImportFrom) and (node.module or "").endswith("store") and any(
                    alias.name == "admin" for alias in node.names
                )
                if through_module or by_name:
                    found.add((where, owner.get(node, "<module>")))
        return found

    def test_only_startup_and_operator_commands_borrow_it(self):
        self.assertEqual(self.borrowers() - self.ALLOWED, set())

    def test_the_allow_list_has_no_stale_entries(self):
        # 지운 함수가 목록에 남으면 같은 이름의 새 함수가 검사 없이 통과한다.
        self.assertEqual(self.ALLOWED - self.borrowers(), set())
