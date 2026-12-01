"""계정 쪽 테이블의 SQL 은 `accounts/` 안에만 있다(불변식 — accounts/__init__.py).

🔴 이 테이블들(`store.ACCOUNT_TABLES`)에는 행 수준 보안 정책이 없다. 로그인은 워크스페이스를 고르기 전에 일어나고
초대 수락은 아직 멤버가 아닌 사람이 하기 때문이다. 정책이 없으니 앱 연결로 **전 행**이 읽힌다 — 누군가 파이프라인
쪽에서 `select … from users` 를 쓰면 그 응답에 남의 이메일이 통째로 실린다. 워크스페이스 테이블은 정책이 막아 주지만
여기는 아무도 안 막는다. 그래서 읽고 쓰는 자리를 한 패키지로 모으고 이 테스트가 소스를 훑는다.
"""

import re
import unittest
from pathlib import Path

from shorts_maker.db import store

SRC = Path(__file__).resolve().parents[2] / "src" / "shorts_maker"
# SQL 에서 테이블 이름이 오는 자리. 주석 · 설명글의 "sessions" 까지 잡지 않으려고 앞의 낱말을 함께 본다.
SQL = re.compile(
    r"\b(?:from|join|into|update|truncate|table)\s+(?:only\s+)?(" + "|".join(store.ACCOUNT_TABLES) + r")\b",
    re.IGNORECASE,
)
# 밖에서 이 테이블들을 만질 수 있는 곳: 계정 패키지와 db(마이그레이션 · 테이블 목록).
ALLOWED = ("accounts", "db")


class BoundaryTest(unittest.TestCase):
    def sources(self) -> list[Path]:
        found = [p for p in SRC.rglob("*.py") if p.relative_to(SRC).parts[0] not in ALLOWED]
        self.assertGreater(len(found), 30, "소스를 못 찾았다 — 순회가 헛돌았다")
        return found

    def test_no_sql_outside_the_accounts_package_names_an_account_table(self):
        for path in self.sources():
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                hit = SQL.search(line)
                with self.subTest(file=str(path.relative_to(SRC)), line=number):
                    self.assertIsNone(hit, f"{path.relative_to(SRC)}:{number} — {line.strip()}")

    def test_the_pattern_does_catch_such_sql(self):
        # 정규식이 헛돌면 위 검사는 아무것도 못 본 채 통과한다.
        for sql in (
            "select email from users where id = %s",
            "delete from sessions",
            "insert into memberships (workspace_id, user_id, role) values (%s, %s, %s)",
            "left join workspaces w on w.id = s.workspace_id",
            "UPDATE invites SET revoked_at = now()",
        ):
            with self.subTest(sql=sql):
                self.assertIsNotNone(SQL.search(sql))
        for prose in ("# 세션은 sessions 행이다", "users.create(conn, email, name, password)", "from ..accounts import sessions, users"):
            with self.subTest(prose=prose):
                self.assertIsNone(SQL.search(prose))

    def test_the_accounts_package_is_where_they_live(self):
        used = set()
        for path in (SRC / "accounts").glob("*.py"):
            used |= {m.group(1).lower() for m in SQL.finditer(path.read_text(encoding="utf-8"))}
        self.assertEqual(used, set(store.ACCOUNT_TABLES))


if __name__ == "__main__":
    unittest.main()
