"""로그인한 상태 — 쿠키의 토큰과 `sessions` 행(결정 2).

쿠키에는 무작위 토큰, DB 에는 그 sha256 만 있다. 서명 쿠키(2026-11-30 까지)와 달리 **서버가 끊을 수 있다** —
로그아웃 · 비밀번호 변경 · 계정 정지 · 멤버 내보내기가 다음 요청부터 반영된다. 값은 요청마다 조회 한 번이다.
소속(멤버인가 · 역할)도 요청마다 읽어야 하므로 둘을 한 쿼리로 합쳤다(`find`) — 조회 없는 쿠키의 이점이 애초에 없다.
"""

import psycopg

from . import tokens

# 마지막으로 본 시각을 이 간격으로만 적는다. 요청마다 쓰면 읽기 요청 전부가 쓰기가 된다.
SEEN_EVERY_SEC = 300
# 쓰는 동안 만료를 밀어 주되(아래 `find`), 처음 로그인한 뒤 이만큼 지나면 다시 로그인한다. 쿠키의 수명도 이 값이다 —
# 쿠키가 먼저 사라지면 서버가 밀어 준 만료가 소용없다.
MAX_AGE_DAYS = 30
# 둘러보기 세션은 밀어 주지 않는다. 누구나 만드는 세션이라 짧게 끝낸다(결정 15).
GUEST_TTL_HOURS = 12


def create(conn: psycopg.Connection, user_id: str, ttl_hours: int) -> str:
    """세션을 만들고 **쿠키에 넣을 토큰**을 돌려준다. 이 값은 다시 얻을 수 없다.

    만드는 김에 만료된 행을 치운다 — 따로 도는 청소 잡이 없고, 둘러보기 버튼이 누를 때마다 행을 하나 만든다.
    """
    conn.execute("delete from sessions where expires_at < now()")
    token = tokens.new()
    conn.execute(
        "insert into sessions (user_id, token_hash, expires_at) values (%s, %s, now() + make_interval(hours => %s))",
        (user_id, tokens.digest(token), ttl_hours),
    )
    return token


def find(conn: psycopg.Connection, token: str | None, workspace_id: str | None, ttl_hours: int) -> dict | None:
    """이 토큰이 가리키는 사람과, `workspace_id` 를 주면 그곳에서의 역할. 세션이 없거나 끝났으면 None.

    돌려주는 칸: `session_id` · `user_id` · `name` · `email` · `guest` · `role`(멤버가 아니면 None).

    🔴 **한 쿼리**다. 세션 · 계정 정지 · 소속을 따로 읽으면 그 사이에 내보낸 멤버가 한 번 더 통과한다.
    🔴 `workspace_id` 는 부르는 쪽이 uuid 꼴인지 먼저 본다(http/deps.py) — 아니면 Postgres 가 형 변환에서 죽는다.
    """
    if not token:
        return None
    row = conn.execute(
        """select s.id as session_id, u.id as user_id, u.name, u.email, u.guest, m.role,
                  s.last_seen_at < now() - make_interval(secs => %s) as stale
           from sessions s
           join users u on u.id = s.user_id
           left join memberships m on m.user_id = u.id and m.workspace_id = %s
           where s.token_hash = %s and s.expires_at > now() and u.disabled_at is null""",
        (SEEN_EVERY_SEC, workspace_id, tokens.digest(token)),
    ).fetchone()
    if row is None:
        return None
    found = dict(row)
    if found.pop("stale"):
        # 쓰는 동안은 만료를 민다 — 하루 종일 작업하는 사람이 12시간마다 쫓겨나지 않는다. 처음 로그인에서
        # MAX_AGE_DAYS 가 지나면 더 밀리지 않는다. 둘러보기는 밀지 않는다.
        conn.execute(
            """update sessions set last_seen_at = now(),
                   expires_at = case when %s then expires_at else
                       least(now() + make_interval(hours => %s), created_at + make_interval(days => %s)) end
               where id = %s""",
            (found["guest"], ttl_hours, MAX_AGE_DAYS, found["session_id"]),
        )
    found["session_id"], found["user_id"] = str(found["session_id"]), str(found["user_id"])
    return found


def end(conn: psycopg.Connection, token: str | None) -> None:
    """로그아웃. 쿠키만 지우면 그 토큰을 가진 쪽(복사해 간 쪽)은 계속 들어온다 — 행을 지운다."""
    if token:
        conn.execute("delete from sessions where token_hash = %s", (tokens.digest(token),))


def list_for(conn: psycopg.Connection, user_id: str) -> list[dict]:
    """이 계정의 살아 있는 세션(로그인된 기기). 🔴 토큰도 해시도 싣지 않는다 — id 는 끊을 때 쓰는 이름일 뿐이다."""
    rows = conn.execute(
        """select id, created_at, last_seen_at, expires_at from sessions
           where user_id = %s and expires_at > now() order by last_seen_at desc, id""",
        (user_id,),
    ).fetchall()
    return [{**dict(r), "id": str(r["id"])} for r in rows]


def revoke(conn: psycopg.Connection, user_id: str, session_id: str) -> bool:
    """세션 하나를 끊는다. 🔴 `user_id` 를 함께 건다 — 남의 세션 id 를 알아도 끊지 못한다."""
    return conn.execute(
        "delete from sessions where id = %s and user_id = %s", (session_id, user_id)
    ).rowcount > 0


def revoke_all(conn: psycopg.Connection, user_id: str, keep: str | None = None) -> int:
    """이 계정의 세션을 전부 끊는다. `keep` 은 남길 세션 id(지금 쓰는 것) — 비밀번호를 바꾼 그 기기는 남는다."""
    if keep is None:
        return conn.execute("delete from sessions where user_id = %s", (user_id,)).rowcount
    return conn.execute(
        "delete from sessions where user_id = %s and id <> %s", (user_id, keep)
    ).rowcount
