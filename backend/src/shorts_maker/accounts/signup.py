"""가입 — 계정과 들어갈 곳을 **한 트랜잭션으로** 만든다(결정 3 · 5).

  초대 링크로 왔다   → 계정 + 그 워크스페이스의 소속(초대가 정한 역할). 자기 워크스페이스는 생기지 않는다
  그냥 왔다          → 계정 + "○○의 워크스페이스" + owner 소속. 로그인하면 항상 들어갈 곳이 있다

누구에게 문을 여는가는 `SHORTS_SIGNUP_MODE` 가 정한다(값의 목록은 `config.SIGNUP_MODES`):

  invite  초대 링크로만 가입한다(기본 — 설정을 빠뜨리면 닫힌 쪽으로 간다)
  code    `SHORTS_SIGNUP_CODE` 를 아는 사람도 가입한다
  open    누구나 가입한다

🔴 서버는 집 PC 한 대다. Gemini · Jev 키는 운영자 것이고 잡 워커는 하나다(STT 피크 3.5~4.0GB). 가입한 사람은 누구든
그 자원을 쓴다 — 그래서 기본이 닫혀 있다. 초대 링크는 어느 모드에서나 코드 없이 통과한다(팀원은 코드를 몰라도 된다).
"""

import hmac

import psycopg

from .. import config
from . import Missing, Refused, invites, users, workspaces

# 🔴 이보다 짧은 가입 코드로는 서버가 뜨지 않는다(http/server.check_binding). 빈 코드는 빈 입력과 같아 문이 열리고,
#    네 자리 숫자는 잠금(IP 당 5회/분 · 전체 50회/분)을 받아도 몇 시간이면 맞는다.
MIN_CODE_LENGTH = 8


class WrongCode(Refused):
    """가입 코드가 맞지 않는다. http 가 이것을 로그인 실패와 같은 잠금에 센다 — 코드를 두드려 맞히지 못하게."""


def _gate(conn: psycopg.Connection, cfg: config.Config, code: str | None, invite: str | None) -> bool:
    """문을 통과하는가. 초대로 통과했으면 True, 그냥(코드 · 개방) 통과했으면 False. 못 통과하면 예외다."""
    if invite:
        if invites.preview(conn, invite) is None:
            raise Missing("초대 링크가 만료됐거나 이미 쓰였습니다. 새 링크를 받아 주세요")
        return True
    if cfg.signup_mode == "open":
        return False
    if cfg.signup_mode == "code":
        expected = cfg.signup_code
        # 🔴 기대값이 비어 있으면 무엇을 넣어도 틀린 것이다. 기동 검사가 이미 막지만 여기서도 닫아 둔다 —
        #    `compare_digest("", "")` 는 참이다.
        if len(expected) >= MIN_CODE_LENGTH and hmac.compare_digest((code or "").strip().encode(), expected.encode()):
            return False
        raise WrongCode("가입 코드가 맞지 않습니다")
    raise Refused("지금은 초대 링크로만 가입할 수 있습니다")


def register(
    conn: psycopg.Connection, cfg: config.Config, email: str, name: str, password: str,
    code: str | None = None, invite: str | None = None,
) -> tuple[dict, dict]:
    """가입시킨다. (계정, 들어간 워크스페이스)를 돌려준다. 커밋은 부르는 쪽(`store.connect` 블록)이 한다 —
    중간에 예외가 나면 계정도 워크스페이스도 남지 않는다.

    🔴 **문을 먼저** 본다. 이메일이 이미 있는지는 문을 통과한 사람에게만 말한다 — 거꾸로면 코드를 모르는 사람이
    아무 주소나 넣어 보며 누가 가입했는지 알아낸다.
    """
    invited = _gate(conn, cfg, code, invite)
    user = users.create(conn, email, name, password)
    if invited:
        # 여기서 초대 행을 잠그고 다시 확인한다(invites.accept). 위의 미리보기와 여기 사이에 남이 먼저 썼으면
        # `Missing` 이 나고 방금 만든 계정도 함께 롤백된다.
        workspace = invites.accept(conn, invite, user["id"])
    else:
        workspace = workspaces.create(conn, workspaces.default_name(user["name"]), user["id"])
    return user, workspace
