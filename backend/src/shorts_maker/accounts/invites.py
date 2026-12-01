"""초대 링크 — owner 가 역할을 골라 만들고, 받은 사람이 눌러 들어온다(결정 7).

메일을 보내지 않는다. owner 가 링크를 복사해 자기가 쓰는 길(메신저 · 메일)로 전한다. 그래서 **링크를 가진 사람이면
누구든** 들어온다 — 어디로 전하는지는 owner 의 책임이고, 그 대신 한 번만 쓰이고(기본) 7일이면 끝나며 owner 가
거둘 수 있다.

🔴 토큰 원문은 `create` 가 **한 번** 돌려준다. DB 에는 sha256 만 있어 목록에서 다시 보여 줄 수 없다 — 잃어버리면
새로 만든다.
🔴 링크는 `/studio/invite#<토큰>` 꼴이다. `#` 뒤는 서버로 가지 않는다 — 경로에 실으면 접근 로그와 앞단에 남는다.
🔴 owner 는 초대로 줄 수 없다(`INVITABLE`). 링크는 사람을 가리지 않으므로, 들어온 뒤에 사람을 보고 올린다.
"""

import psycopg

from . import AccountError, Conflict, Missing, Refused, tokens, workspaces

INVITABLE = (workspaces.EDITOR, workspaces.VIEWER)
DEFAULT_DAYS = 7
MAX_DAYS = 30

# 밖으로 나가는 칸. 🔴 token_hash 는 없다.
_LISTED = """i.id, i.role, i.expires_at, i.max_uses, i.used_count, i.revoked_at, i.created_at,
             u.name as created_by_name"""


def create(conn: psycopg.Connection, workspace_id: str, role: str, created_by: str, days: int = DEFAULT_DAYS) -> dict:
    """초대를 만든다. 돌려주는 dict 의 `token` 이 링크에 실을 원문이다 — 이 응답 밖에서는 다시 볼 수 없다."""
    if role not in INVITABLE:
        raise AccountError(f"초대로 줄 수 있는 역할은 {' · '.join(INVITABLE)} 입니다")
    if not 1 <= days <= MAX_DAYS:
        raise AccountError(f"초대 기간은 1일 이상 {MAX_DAYS}일 이하입니다")
    token = tokens.new()
    row = conn.execute(
        """insert into invites (workspace_id, token_hash, role, created_by, expires_at)
           values (%s, %s, %s, %s, now() + make_interval(days => %s))
           returning id, role, expires_at, max_uses, used_count, revoked_at, created_at""",
        (workspace_id, tokens.digest(token), role, created_by, days),
    ).fetchone()
    return {**dict(row), "id": str(row["id"]), "token": token}


def list_for(conn: psycopg.Connection, workspace_id: str) -> list[dict]:
    """이 워크스페이스의 초대. 끝난 것(썼다 · 거뒀다 · 만료)도 보인다 — 누가 언제 만들었는지가 기록이다."""
    rows = conn.execute(
        f"""select {_LISTED},
                   (i.revoked_at is null and i.expires_at > now() and i.used_count < i.max_uses) as usable
            from invites i left join users u on u.id = i.created_by
            where i.workspace_id = %s order by i.created_at desc, i.id""",
        (workspace_id,),
    ).fetchall()
    return [{**dict(r), "id": str(r["id"])} for r in rows]


def revoke(conn: psycopg.Connection, workspace_id: str, invite_id: str) -> None:
    """초대를 거둔다. 🔴 `workspace_id` 를 함께 건다 — 남의 워크스페이스의 초대 id 를 알아도 거두지 못한다."""
    updated = conn.execute(
        "update invites set revoked_at = now() where id = %s and workspace_id = %s and revoked_at is null",
        (invite_id, workspace_id),
    ).rowcount
    if not updated:
        raise Missing("초대가 없습니다")


def _usable(conn: psycopg.Connection, token: str | None, lock: bool = False) -> dict | None:
    """지금 쓸 수 있는 초대. 없는 토큰 · 거둔 것 · 만료 · 다 쓴 것은 전부 None 이다 — 이유를 가르지 않는다."""
    if not token:
        return None
    row = conn.execute(
        f"""select i.id, i.workspace_id, i.role, i.expires_at, w.name as workspace_name
            from invites i join workspaces w on w.id = i.workspace_id
            where i.token_hash = %s and i.revoked_at is null and i.expires_at > now()
              and i.used_count < i.max_uses {'for update of i' if lock else ''}""",
        (tokens.digest(token),),
    ).fetchone()
    return dict(row) if row else None


def preview(conn: psycopg.Connection, token: str | None) -> dict | None:
    """수락 화면이 보여 줄 것 — 워크스페이스 **이름과 역할만**. 수락하기 전에는 안의 데이터가 보이지 않는다.
    로그인하지 않은 사람도 부른다(가입 화면이 "어디에 들어가는지" 를 말해야 한다)."""
    found = _usable(conn, token)
    if found is None:
        return None
    return {"workspace": found["workspace_name"], "role": found["role"], "expires_at": found["expires_at"]}


def accept(conn: psycopg.Connection, token: str | None, user_id: str) -> dict:
    """초대를 써서 `user_id` 를 그 워크스페이스에 넣는다. 들어간 워크스페이스(id · 이름 · 역할)를 돌려준다.

    🔴 초대 행을 잠그고 확인한다(`for update`). 한 번만 쓰는 링크를 둘이 동시에 누르면 한쪽은 기다렸다가
    "다 쓴 초대" 를 본다 — 잠그지 않으면 둘 다 통과한다.
    이미 멤버면 초대를 쓰지 않고 `Conflict` 다. 역할을 초대로 바꾸지 않는다(owner 가 viewer 초대를 눌러 내려가지 않는다).
    """
    found = _usable(conn, token, lock=True)
    if found is None:
        raise Missing("초대 링크가 만료됐거나 이미 쓰였습니다. 새 링크를 받아 주세요")
    user = conn.execute("select guest from users where id = %s", (user_id,)).fetchone()
    if user is None:
        raise Missing("계정이 없습니다")
    if user["guest"]:
        raise Refused("둘러보기 계정은 초대를 수락할 수 없습니다")
    try:
        workspaces.add_member(conn, found["workspace_id"], user_id, found["role"])
    except Conflict as exc:
        raise Conflict("이미 이 워크스페이스의 멤버입니다") from exc
    conn.execute("update invites set used_count = used_count + 1 where id = %s", (found["id"],))
    return {"id": str(found["workspace_id"]), "name": found["workspace_name"], "role": found["role"]}
