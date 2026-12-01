"""비밀번호 재설정 링크(결정 4).

메일을 보내지 않는다. 운영자가 `sm user reset-link <email>` 로 링크를 뽑아 당사자에게 전한다 — 사람이 많아져 운영자가
번거로워지는 시점에 메일 발송(`adapters/mail.py`)을 붙인다. 그때도 이 모듈은 그대로 쓴다.

🔴 워크스페이스 owner 가 멤버의 링크를 만드는 길은 두지 않는다. 계정은 워크스페이스 **밖**에 있어서, 멤버의 비밀번호를
바꾼 owner 는 그 사람이 속한 다른 워크스페이스에도 들어간다.
🔴 링크는 `/studio/reset#<토큰>` 꼴이다(초대와 같은 이유 — `invites.py`).
"""

import psycopg

from . import Missing, sessions, tokens, users

# 링크를 받은 사람이 바로 쓰는 값이다. 길게 둘 이유가 없다.
TTL_MINUTES = 60


def issue(conn: psycopg.Connection, user_id: str) -> str:
    """재설정 토큰을 만들어 **원문**을 돌려준다. 그 계정의 앞선 링크는 지운다 — 살아 있는 링크는 늘 하나다."""
    user = conn.execute("select guest from users where id = %s", (user_id,)).fetchone()
    if user is None or user["guest"]:
        # 둘러보기 계정에는 비밀번호가 없어야 한다(028 의 CHECK). 링크를 만들면 누군가 그 계정의 주인이 된다.
        raise Missing("비밀번호를 가진 계정이 아닙니다")
    conn.execute("delete from password_resets where user_id = %s", (user_id,))
    token = tokens.new()
    conn.execute(
        """insert into password_resets (user_id, token_hash, expires_at)
           values (%s, %s, now() + make_interval(mins => %s))""",
        (user_id, tokens.digest(token), TTL_MINUTES),
    )
    return token


def redeem(conn: psycopg.Connection, token: str | None, new_password: str) -> str:
    """링크를 써서 비밀번호를 바꾼다. 바꾼 계정의 id 를 돌려준다.

    🔴 그 계정의 **세션을 전부 끊는다.** 재설정은 "비밀번호가 새 나갔을지 모른다" 는 상황에서도 쓰이므로, 옛
    비밀번호로 열린 세션이 남으면 바꾼 뜻이 없다. 바꾼 사람은 새 비밀번호로 다시 로그인한다.
    🔴 행을 잠그고 확인한다 — 한 번만 쓰는 링크다.
    """
    row = None
    if token:
        row = conn.execute(
            """select id, user_id from password_resets
               where token_hash = %s and used_at is null and expires_at > now() for update""",
            (tokens.digest(token),),
        ).fetchone()
    if row is None:
        raise Missing("재설정 링크가 만료됐거나 이미 쓰였습니다. 새 링크를 받아 주세요")
    # 규칙에 못 미치면 여기서 예외가 나고 링크는 쓰이지 않은 채 남는다 — 같은 링크로 다시 시도할 수 있다.
    users.set_password(conn, row["user_id"], new_password)
    conn.execute("update password_resets set used_at = now() where id = %s", (row["id"],))
    sessions.revoke_all(conn, row["user_id"])
    return str(row["user_id"])
