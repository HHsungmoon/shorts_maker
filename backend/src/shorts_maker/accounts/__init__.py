"""계정 — 누구인가, 어디에 속하는가(update_plan D19, 2026-11-30).

`pipeline` · `answers` 와 같은 높이다. http 가 이 패키지를 부르고, 이 패키지는 db 만 부른다.

  passwords    비밀번호 해시(stdlib scrypt)와 규칙
  tokens       무작위 토큰과 그 해시 — 세션 · 초대 · 재설정이 같이 쓴다
  users        계정 만들기 · 로그인 확인 · 비밀번호 변경 · 둘러보기 계정
  sessions     로그인한 상태(쿠키 토큰 ↔ `sessions` 행)
  workspaces   워크스페이스와 소속(역할) — 마지막 owner 지키기
  invites      초대 링크
  resets       비밀번호 재설정 링크
  signup       가입(계정 + 첫 워크스페이스, 또는 계정 + 초대받은 소속)을 한 트랜잭션으로

🔴 **계정 쪽 테이블의 SQL 은 이 패키지 안에만 있다**(`store.ACCOUNT_TABLES` — workspaces · users · memberships ·
sessions · invites · password_resets). 이 테이블들에는 행 수준 보안 정책이 없다 — 로그인은 워크스페이스를 고르기 전에
일어나고 초대 수락은 아직 멤버가 아닌 사람이 한다. 정책이 없으니 앱 연결로 전 행이 읽힌다. 그래서 읽고 쓰는 자리를
여기로 모으고, 워크스페이스로 좁혀야 하는 조회(멤버 · 초대 목록)는 **조건을 손으로 적는다**. `tests/accounts/test_boundary.py`
가 이 패키지 밖의 소스에서 그 테이블 이름이 SQL 에 나오지 않는지 본다.

🔴 **밖으로 내보내지 않는 값**: 비밀번호 해시 · 세션 토큰의 해시 · 초대와 재설정 토큰. 토큰 원문은 만든 함수가 **한 번**
돌려주고 DB 에는 sha256 만 남는다. 이 패키지의 함수가 돌려주는 dict 에는 해시가 들어 있지 않다.
"""


class AccountError(RuntimeError):
    """사람이 고칠 수 있는 이유로 거절했다. 메시지를 그대로 보인다(http 는 400)."""


class Missing(AccountError):
    """그런 것이 없다 — 또는 이 사람에게는 없는 것과 같다(http 는 404)."""


class Conflict(AccountError):
    """요청은 옳은데 지금 상태와 부딪힌다 — 이미 가입한 이메일, 이미 멤버, 마지막 owner(http 는 409)."""


class Refused(AccountError):
    """할 수 없는 사람이 불렀다 — 가입 문이 닫혀 있다, 둘러보기 계정이다(http 는 403)."""
