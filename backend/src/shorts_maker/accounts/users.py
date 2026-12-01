"""계정 — 만들기 · 로그인 확인 · 비밀번호 · 둘러보기 계정.

🔴 여기서 돌려주는 dict 는 `PUBLIC` 의 칸뿐이다. 비밀번호 해시는 이 모듈 밖으로 나가지 않는다 — 해시가 필요한 곳
(`authenticate` · `change_password`)은 이 모듈 안에서 읽고 비교까지 끝낸다.
"""

import re

import psycopg

from . import AccountError, Conflict, Missing, passwords

# 밖으로 나가는 칸. 응답에 그대로 실린다(이메일은 본인과 owner 전용 응답에만 — http 가 가른다).
PUBLIC = "id, email, name, guest, disabled_at, created_at"

GUEST_NAME = "둘러보기"

# 🔴 꼴만 본다. 이 주소의 주인인지는 확인하지 않는다 — 메일을 보내지 않기로 했다(결정 1 · 4).
#    그래서 이메일은 "로그인에 쓰는 이름" 이상의 뜻이 없고, 남의 주소로 가입한 사람이 생길 수 있다.
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class BadCredentials(AccountError):
    """이메일이나 비밀번호가 맞지 않는다. 🔴 어느 쪽이 틀렸는지 말하지 않는다 — 문구가 갈리면 가입 여부가 드러난다."""


def normalize_email(raw: str) -> str:
    email = (raw or "").strip().lower()
    if len(email) > 254 or not _EMAIL.match(email):
        raise AccountError("이메일 주소의 꼴이 맞지 않습니다")
    return email


def clean_name(raw: str) -> str:
    name = " ".join((raw or "").split())
    if not 1 <= len(name) <= 60:
        raise AccountError("이름은 1자 이상 60자 이하여야 합니다")
    return name


def _public(row: dict | None) -> dict | None:
    if row is None:
        return None
    found = dict(row)
    found["id"] = str(found["id"])
    return found


def create(conn: psycopg.Connection, email: str, name: str, password: str) -> dict:
    """계정을 만든다. 워크스페이스는 만들지 않는다 — 가입은 `signup.register` 가 둘을 한 트랜잭션으로 묶는다."""
    email, name = normalize_email(email), clean_name(name)
    try:
        passwords.check_rule(password)
    except passwords.WeakPassword as exc:
        raise AccountError(str(exc)) from exc
    if conn.execute("select 1 from users where email = %s", (email,)).fetchone():
        raise Conflict("이미 가입한 이메일입니다")
    hashed = passwords.make(password)
    try:
        row = conn.execute(
            f"insert into users (email, name, password_hash) values (%s, %s, %s) returning {PUBLIC}",
            (email, name, hashed),
        ).fetchone()
    except psycopg.errors.UniqueViolation as exc:
        # 위 조회와 여기 사이에 같은 주소가 먼저 들어왔다(동시에 누른 둘). 🔴 Postgres 는 실패한 문장 뒤로 트랜잭션이
        # 중단되므로 부르는 쪽이 롤백한다 — `store.connect` 는 예외로 나가면 롤백한다.
        raise Conflict("이미 가입한 이메일입니다") from exc
    return _public(row)


def create_guest(conn: psycopg.Connection, name: str = GUEST_NAME) -> dict:
    """둘러보기 계정(결정 15). 서버에 하나다 — 이미 있으면 거절한다(`users_guest_key`)."""
    if guest(conn) is not None:
        raise Conflict("둘러보기 계정이 이미 있습니다")
    row = conn.execute(
        f"insert into users (name, guest) values (%s, true) returning {PUBLIC}", (clean_name(name),)
    ).fetchone()
    return _public(row)


def get(conn: psycopg.Connection, user_id: str) -> dict | None:
    return _public(conn.execute(f"select {PUBLIC} from users where id = %s", (user_id,)).fetchone())


def by_email(conn: psycopg.Connection, email: str) -> dict | None:
    try:
        email = normalize_email(email)
    except AccountError:
        return None
    return _public(conn.execute(f"select {PUBLIC} from users where email = %s", (email,)).fetchone())


def guest(conn: psycopg.Connection) -> dict | None:
    """둘러보기 계정. 없거나 정지돼 있으면 None — [둘러보기] 버튼이 그걸 보고 숨는다."""
    return _public(
        conn.execute(f"select {PUBLIC} from users where guest and disabled_at is null").fetchone()
    )


def everyone(conn: psycopg.Connection) -> list[dict]:
    """전 계정. 🔴 CLI(`sm user list`) 전용이다 — 요청을 처리하는 코드가 부르면 남의 이메일이 통째로 나간다."""
    return [_public(r) for r in conn.execute(f"select {PUBLIC} from users order by created_at, id").fetchall()]


def authenticate(conn: psycopg.Connection, email: str, password: str) -> dict:
    """이메일과 비밀번호로 계정을 찾는다. 틀리면 `BadCredentials` 하나로 답한다.

    🔴 없는 이메일 · 비밀번호 없는 계정(둘러보기) · 정지된 계정 · 틀린 비밀번호가 **같은 예외 · 같은 시간**이다.
    해시 계산은 어느 경우에나 한 번 돈다(`passwords.verify` 가 가짜에 대고 돌린다).
    """
    try:
        normalized = normalize_email(email)
    except AccountError:
        normalized = None
    row = None
    if normalized is not None:
        row = conn.execute(
            f"select {PUBLIC}, password_hash from users where email = %s", (normalized,)
        ).fetchone()
    # 🔴 몇 분이 아니라 0.1초지만, 해시 계산 동안 트랜잭션을 쥐고 있을 이유가 없다 — 줄을 설 수도 있다(passwords._slots).
    conn.commit()
    matched = passwords.verify(row["password_hash"] if row else None, password)
    if row is None or not matched or row["disabled_at"] is not None:
        raise BadCredentials("이메일이나 비밀번호가 맞지 않습니다")
    found = dict(row)
    del found["password_hash"]
    return _public(found)


def _check_new_password(password: str) -> None:
    try:
        passwords.check_rule(password)
    except passwords.WeakPassword as exc:
        raise AccountError(str(exc)) from exc


def change_password(conn: psycopg.Connection, user_id: str, current: str, new: str) -> None:
    """로그인한 사람이 자기 비밀번호를 바꾼다. 🔴 지금 비밀번호를 한 번 더 받는다 — 자리를 비운 브라우저에서
    남이 바꾸지 못한다. 다른 기기의 세션을 끊는 것은 부르는 쪽이 한다(`sessions.revoke_all(keep=…)`)."""
    _check_new_password(new)
    row = conn.execute("select password_hash from users where id = %s", (user_id,)).fetchone()
    conn.commit()
    if row is None or not passwords.verify(row["password_hash"], current):
        raise BadCredentials("지금 비밀번호가 맞지 않습니다")
    conn.execute("update users set password_hash = %s where id = %s", (passwords.make(new), user_id))


def set_password(conn: psycopg.Connection, user_id: str, new: str) -> None:
    """지금 비밀번호를 묻지 않고 바꾼다. 재설정 링크(`resets.redeem`)만 부른다."""
    _check_new_password(new)
    updated = conn.execute(
        "update users set password_hash = %s where id = %s and not guest", (passwords.make(new), user_id)
    ).rowcount
    if not updated:
        raise Missing("계정이 없습니다")


def rename(conn: psycopg.Connection, user_id: str, name: str) -> dict:
    row = conn.execute(
        f"update users set name = %s where id = %s returning {PUBLIC}", (clean_name(name), user_id)
    ).fetchone()
    if row is None:
        raise Missing("계정이 없습니다")
    return _public(row)


def set_disabled(conn: psycopg.Connection, user_id: str, disabled: bool) -> None:
    """정지 · 해제(`sm user disable`). 정지하면 그 계정의 세션도 지운다 — 세션 조회가 `disabled_at` 을 보므로
    지우지 않아도 막히지만, 해제했을 때 옛 세션이 되살아나지 않게 한다."""
    updated = conn.execute(
        "update users set disabled_at = case when %s then now() end where id = %s", (disabled, user_id)
    ).rowcount
    if not updated:
        raise Missing("계정이 없습니다")
    if disabled:
        conn.execute("delete from sessions where user_id = %s", (user_id,))
