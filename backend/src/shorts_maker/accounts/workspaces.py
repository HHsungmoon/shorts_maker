"""워크스페이스와 소속 — 팀이 함께 쓰는 공간, 그리고 누가 어떤 역할로 속하는가(결정 5 · 6).

역할은 **소속마다** 따로다. 한 사람이 여기서는 owner, 저기서는 viewer 일 수 있다.

  owner   전부 + 멤버 · 초대 · 유튜브 채널 연결 · 이름
  editor  영상 작업 전부
  viewer  읽기만

🔴 **워크스페이스에는 owner 가 한 명 이상 있다.** 마지막 owner 가 나가거나 역할을 내리면 아무도 사람을 들이지도,
채널을 바꾸지도 못하는 공간이 남는다. 여러 행에 걸친 조건이라 CHECK 로 못 지켜서 여기서 지킨다 — owner 행을
`for update` 로 잠그고 센다(`_guard_last_owner`). 잠그지 않으면 owner 둘이 동시에 서로를 내릴 때 둘 다 통과한다.

🔴 정책이 없는 테이블이다(`accounts/__init__.py`). 멤버 · 초대처럼 워크스페이스 하나의 것만 읽어야 하는 조회는
조건을 **손으로 적는다** — 워크스페이스 테이블의 "조건을 적지 않는다" 와 반대다.
"""

import psycopg
from psycopg.types.json import Jsonb

from ..db import store
from ..pipeline import templates
from . import AccountError, Conflict, Missing, Refused

OWNER, EDITOR, VIEWER = "owner", "editor", "viewer"
ROLES = (OWNER, EDITOR, VIEWER)
# 행동(읽기 밖의 메서드)을 할 수 있는 역할. viewer 는 읽기만 한다(http/deps.SAFE_METHODS).
ACTING = (OWNER, EDITOR)

# 한 사람이 **만들 수 있는** 개수. 속할 수 있는 개수와는 다르다 — 초대로는 몇 곳이든 들어간다.
# 워크스페이스마다 STT · 모델 키를 쓰는 주인이 생기므로 가입 한 번이 서버 자원을 끝없이 늘리지 않게 한다.
MAX_CREATED = 3


def clean_name(raw: str) -> str:
    name = " ".join((raw or "").split())
    if not 1 <= len(name) <= 60:
        raise AccountError("워크스페이스 이름은 1자 이상 60자 이하여야 합니다")
    return name


def default_name(user_name: str) -> str:
    """가입하면 자동으로 생기는 워크스페이스의 이름(결정 5). 60자 제약에 걸리지 않게 이름 쪽을 자른다."""
    return f"{user_name[:48]}의 워크스페이스"


def _out(row: dict) -> dict:
    found = dict(row)
    found["id"] = str(found["id"])
    return found


def create(conn: psycopg.Connection, name: str, owner_id: str, enforce_limit: bool = True) -> dict:
    """워크스페이스를 만들고 `owner_id` 를 owner 로 넣는다. 기본 템플릿 둘을 복사해 넣는다.

    부르는 쪽의 트랜잭션 안에서 돈다 — 가입(`signup.register`)은 계정 · 워크스페이스 · 소속이 함께 생기거나 함께 없다.
    `enforce_limit=False` 는 운영자의 CLI 다(`sm workspace create`).
    """
    name = clean_name(name)
    owner = conn.execute("select guest from users where id = %s", (owner_id,)).fetchone()
    if owner is None:
        raise Missing("계정이 없습니다")
    if owner["guest"]:
        raise Refused("둘러보기 계정은 워크스페이스를 만들 수 없습니다")
    if enforce_limit:
        made = conn.execute(
            "select count(*) as n from workspaces where created_by = %s", (owner_id,)
        ).fetchone()["n"]
        if made >= MAX_CREATED:
            raise Conflict(f"워크스페이스는 한 사람이 {MAX_CREATED}개까지 만들 수 있습니다")
    row = conn.execute(
        "insert into workspaces (name, created_by) values (%s, %s) returning id, name, created_at",
        (name, owner_id),
    ).fetchone()
    conn.execute(
        "insert into memberships (workspace_id, user_id, role) values (%s, %s, %s)", (row["id"], owner_id, OWNER)
    )
    # 🔴 템플릿은 워크스페이스 테이블이라 정책에 걸린다 — 이 연결을 **이 트랜잭션 안에서만** 새 워크스페이스로 돌려야
    # 들어간다(workspace_id 는 기본값이 채운다). 커밋하면 연결은 빌릴 때의 값으로 돌아간다(store.enter_workspace).
    store.enter_workspace(conn, row["id"])
    for template_name, spec in templates.SEEDS:
        conn.execute(
            "insert into templates (name, kind, origin, spec) values (%s, 'card', 'seed', %s)",
            (template_name, Jsonb(spec)),
        )
    return {**_out(row), "role": OWNER}


def get(conn: psycopg.Connection, workspace_id: str) -> dict | None:
    row = conn.execute("select id, name, created_at from workspaces where id = %s", (workspace_id,)).fetchone()
    return _out(row) if row else None


def oldest_id(conn: psycopg.Connection) -> str | None:
    """가장 먼저 생긴 워크스페이스. 워크스페이스가 생기기 전의 것(옛 파일)이 누구의 것인지를 이것으로 정한다 —
    027 이 기존 데이터를 전부 넣은 "기본 워크스페이스" 가 늘 가장 오래됐다(`pipeline/media.adopt`, update_plan D21)."""
    row = conn.execute("select id from workspaces order by created_at, id limit 1").fetchone()
    return str(row["id"]) if row else None


def everything(conn: psycopg.Connection) -> list[dict]:
    """전 워크스페이스와 멤버 수. 🔴 CLI(`sm workspace list`) 전용이다."""
    rows = conn.execute(
        """select w.id, w.name, w.created_at, count(m.user_id) as members,
                  count(m.user_id) filter (where m.role = 'owner') as owners
           from workspaces w left join memberships m on m.workspace_id = w.id
           group by w.id order by w.created_at, w.id"""
    ).fetchall()
    return [_out(r) for r in rows]


def rename(conn: psycopg.Connection, workspace_id: str, name: str) -> dict:
    row = conn.execute(
        "update workspaces set name = %s where id = %s returning id, name, created_at",
        (clean_name(name), workspace_id),
    ).fetchone()
    if row is None:
        raise Missing("워크스페이스가 없습니다")
    return _out(row)


def of_user(conn: psycopg.Connection, user_id: str) -> list[dict]:
    """이 사람이 속한 워크스페이스와 거기서의 역할. 로그인 직후 화면이 갈 곳을 정하는 데 쓴다."""
    rows = conn.execute(
        """select w.id, w.name, m.role from memberships m join workspaces w on w.id = m.workspace_id
           where m.user_id = %s order by m.created_at, w.id""",
        (user_id,),
    ).fetchall()
    return [_out(r) for r in rows]


def role_of(conn: psycopg.Connection, workspace_id: str, user_id: str) -> str | None:
    row = conn.execute(
        "select role from memberships where workspace_id = %s and user_id = %s", (workspace_id, user_id)
    ).fetchone()
    return row["role"] if row else None


def members(conn: psycopg.Connection, workspace_id: str) -> list[dict]:
    """멤버 목록. 🔴 이메일이 들어 있다 — owner 전용 응답(관리 라우터)에만 싣는다."""
    rows = conn.execute(
        """select u.id as user_id, u.name, u.email, u.guest, m.role, m.created_at as joined_at
           from memberships m join users u on u.id = m.user_id
           where m.workspace_id = %s order by m.created_at, u.id""",
        (workspace_id,),
    ).fetchall()
    return [{**dict(r), "user_id": str(r["user_id"])} for r in rows]


def _check_role(conn: psycopg.Connection, user_id: str, role: str) -> None:
    if role not in ROLES:
        raise AccountError(f"역할은 {' · '.join(ROLES)} 중 하나입니다")
    user = conn.execute("select guest from users where id = %s", (user_id,)).fetchone()
    if user is None:
        raise Missing("계정이 없습니다")
    # 🔴 둘러보기 계정은 누구나 들어오는 계정이다. viewer 밖의 역할을 주면 관리 라우터의 읽기(멤버의 이메일)가 열린다.
    if user["guest"] and role != VIEWER:
        raise Refused("둘러보기 계정은 viewer 로만 넣을 수 있습니다")


def add_member(conn: psycopg.Connection, workspace_id: str, user_id: str, role: str) -> None:
    """소속을 만든다. 이미 멤버면 `Conflict` — 역할을 바꾸려면 `set_role` 이다."""
    _check_role(conn, user_id, role)
    if get(conn, workspace_id) is None:
        raise Missing("워크스페이스가 없습니다")
    inserted = conn.execute(
        """insert into memberships (workspace_id, user_id, role) values (%s, %s, %s)
           on conflict (workspace_id, user_id) do nothing""",
        (workspace_id, user_id, role),
    ).rowcount
    if not inserted:
        raise Conflict("이미 멤버입니다")


def _guard_last_owner(conn: psycopg.Connection, workspace_id: str, user_id: str) -> None:
    """`user_id` 가 owner 에서 빠져도 owner 가 남는가. 🔴 owner 행을 잠근 채로 센다 — 이 트랜잭션이 끝날 때까지
    다른 요청은 같은 행들을 잠그지 못하고 기다린다. 그래서 owner 둘이 동시에 서로를 내려도 한쪽만 통과한다."""
    owners = [
        str(r["user_id"]) for r in conn.execute(
            "select user_id from memberships where workspace_id = %s and role = 'owner' for update",
            (workspace_id,),
        ).fetchall()
    ]
    if owners == [str(user_id)]:
        raise Conflict("마지막 owner 입니다. 다른 멤버를 owner 로 올린 뒤에 할 수 있습니다")


def set_role(conn: psycopg.Connection, workspace_id: str, user_id: str, role: str) -> None:
    """멤버의 역할을 바꾼다.

    🔴 **멤버인지를 먼저** 본다. 계정이 있는지부터 보면(`_check_role`) owner 가 아무 id 나 넣어 보며 "없는 계정" 과
    "남의 팀에만 있는 계정" 을 가른다 — 이 워크스페이스 밖의 사람은 있든 없든 같은 답이어야 한다.
    """
    if role not in ROLES:
        raise AccountError(f"역할은 {' · '.join(ROLES)} 중 하나입니다")
    member = conn.execute(
        """select u.guest from memberships m join users u on u.id = m.user_id
           where m.workspace_id = %s and m.user_id = %s""",
        (workspace_id, user_id),
    ).fetchone()
    if member is None:
        raise Missing("멤버가 아닙니다")
    if member["guest"] and role != VIEWER:
        raise Refused("둘러보기 계정은 viewer 로만 넣을 수 있습니다")
    if role != OWNER:
        _guard_last_owner(conn, workspace_id, user_id)
    conn.execute(
        "update memberships set role = %s where workspace_id = %s and user_id = %s", (role, workspace_id, user_id)
    )


def remove_member(conn: psycopg.Connection, workspace_id: str, user_id: str) -> None:
    """내보내기와 나가기. 계정은 그대로 남는다 — 소속만 사라진다. 그 사람의 다음 요청부터 이 워크스페이스는 404 다
    (소속을 요청마다 읽는다, `sessions.find`)."""
    _guard_last_owner(conn, workspace_id, user_id)
    removed = conn.execute(
        "delete from memberships where workspace_id = %s and user_id = %s", (workspace_id, user_id)
    ).rowcount
    if not removed:
        raise Missing("멤버가 아닙니다")
