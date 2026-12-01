"""프로세스 전역 상태와 FastAPI 의존성 — 라우터들이 공유하는 것.

`server.py`(앱 조립 · 공개 라우트) 와 라우터들(`account.py` · `studio.py` · `workspace_admin.py`)이 설정과
잡 큐, 인증 의존성을 쓴다. 한쪽 모듈에 두면 다른 쪽이 그 모듈을 import 해야 하고, 앱을
조립하는 `server.py` 는 라우터 모듈을 import 하므로 순환이 된다. 그래서 여기로 뺐다.

🔴 `cfg` 는 **호출 시점에** 읽어야 한다(`deps.cfg`). `from .deps import cfg` 로 값을 복사해
가면 테스트가 `deps.cfg` 를 갈아끼워도 그 모듈에는 반영되지 않는다 — test_api_auth.py 가
그 방식으로 앱을 테스트한다.

🔴 인증 의존성은 셋이고 전부 **라우터 레벨**로 건다(2026-11-30, update_plan D19) — 엔드포인트마다 적지 않는다:

  `require_user`    계정 라우터(`/api/me/**`). 로그인했는가
  `require_member`  워크스페이스 라우터(`/api/w/{workspace_id}/**`). 그 워크스페이스의 멤버인가
  `require_owner`   관리 라우터(`…/admin/**`). owner 인가 — `require_member` 뒤에 한 번 더 붙는다
"""

import uuid
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg
from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool

from .. import accounts, config, jobs
from ..accounts import sessions, workspaces
from . import auth
from ..db import store

cfg = config.load()

# 🔴 워커 1개. 동시 1건은 정책이 아니라 구조다(jobs.py) — 큐를 두 개 만들면 그 구조가 깨진다.
queue = jobs.JobQueue()


# 🔴 **읽기로 치는 메서드.** 나머지는 전부 행동이다.
#
# 역할을 엔드포인트마다 적지 않는 이유는 라우터 레벨 인증과 같다 — 적는 방식은 새로 생긴 것을
# 반드시 빠뜨린다. 메서드로 가르면 새 엔드포인트가 자동으로 옳은 쪽에 들어가고, 라우트 테이블을
# 순회하는 테스트가 그걸 증명한다(tests/http/test_api_auth.py).
#
# GET 인데 실제로는 행동인 것이 둘 있다. 구간 미리보기는 없으면 ffmpeg 로 만들고(http/studio.py),
# 유튜브 콜백은 토큰을 저장한다(http/youtube.py — Google 이 GET 으로 돌려보내 메서드를 못 바꾼다).
# 둘 다 그 자리에서 따로 막는다.
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class Principal:
    """이 요청을 보낸 사람. 인증 의존성이 `request.state.principal` 에 둔다.

    `workspace_id` · `role` 은 워크스페이스 라우터 안에서만 채워진다. 계정 라우터에서는 둘 다 None 이다 —
    그 요청은 어느 워크스페이스의 일도 아니다.
    """

    user_id: str
    session_id: str
    name: str
    email: str | None
    guest: bool
    workspace_id: str | None = None
    role: str | None = None


def _identify(request: Request, workspace_id: str | None) -> Principal:
    """쿠키에서 사람을, 주소에서 워크스페이스를 읽어 확인한다. DB 를 읽으므로 스레드풀에서 돈다.

    거절하는 순서가 곧 규칙이다:
      401  세션이 없다 · 끝났다 · 계정이 정지됐다
      403  둘러보기 계정이 읽기 밖의 메서드를 불렀다 — 어느 라우터에서든
      404  이 워크스페이스의 멤버가 아니다 — 🔴 403 이 아니다. 403 은 "그런 워크스페이스가 있다" 를 알려 준다
      403  viewer 가 읽기 밖의 메서드를 불렀다 — 로그인은 돼 있으니 401(다시 로그인하라)이면 안 된다
    """
    if workspace_id is not None:
        try:
            workspace_id = str(uuid.UUID(workspace_id))
        except ValueError:
            # 꼴이 틀린 id 도 "없는 워크스페이스" 다. 422 로 답하면 꼴이 맞는 id 와 응답이 갈린다. 🔴 로그인하지 않은
            # 사람에게는 이것도 401 이어야 한다 — 그래서 여기서 바로 던지지 않고 세션을 먼저 본다.
            workspace_id = ""
    with connect() as conn:
        found = sessions.find(
            conn, request.cookies.get(auth.COOKIE_NAME), workspace_id or None, cfg.session_ttl_hours
        )
    if found is None:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")
    acting = request.method.upper() not in SAFE_METHODS
    if found["guest"] and acting:
        raise HTTPException(status_code=403, detail="둘러보기에서는 보기만 할 수 있습니다. 직접 해 보려면 가입해 주세요.")
    if workspace_id is None:
        found["role"] = None
    else:
        if found["role"] is None:
            raise HTTPException(status_code=404, detail="not found")
        if acting and found["role"] not in workspaces.ACTING:
            raise HTTPException(
                status_code=403, detail="보기 권한으로 들어와 있습니다. 이 동작은 편집 권한이 있어야 할 수 있습니다."
            )
    return Principal(
        user_id=found["user_id"], session_id=found["session_id"], name=found["name"], email=found["email"],
        guest=found["guest"], workspace_id=workspace_id, role=found["role"],
    )


def _enter(request: Request, who: Principal) -> None:
    """이 요청의 사람과 워크스페이스를 컨텍스트 변수에 둔다. 그 뒤에 빌리는 연결이 전부 이 값을 갖는다(db/store.py).
    잡을 띄우면 `jobs.JobQueue.submit` 이 컨텍스트를 복사해 워커 스레드로 넘긴다."""
    request.state.principal = who
    store.set_user(who.user_id)
    store.set_workspace(who.workspace_id)


# 🔴 아래 둘은 **비동기**여야 한다. FastAPI 는 동기 의존성을 스레드풀에서 돌려서 거기서 넣은 컨텍스트 변수가 엔드포인트에
# 안 보인다(0.141.1 에서 확인). 비동기 의존성은 요청의 컨텍스트에서 돌고, 동기 엔드포인트는 그 컨텍스트를 복사해
# 스레드풀로 간다. DB 조회는 이벤트 루프를 막으면 안 되므로 그 부분만 스레드풀로 보낸다 — 예외(HTTPException)는
# 그대로 건너온다.

async def require_user(request: Request) -> None:
    """로그인했는가. 계정 라우터(`http/account.py`)가 라우터 레벨로 건다."""
    _enter(request, await run_in_threadpool(_identify, request, None))


async def require_member(request: Request, workspace_id: str) -> None:
    """주소의 워크스페이스에 속하는가. 워크스페이스 라우터(`http/studio.py`)가 라우터 레벨로 건다.

    `workspace_id` 는 라우터 접두사(`/api/w/{workspace_id}`)의 경로 변수다. 엔드포인트 함수들은 이 값을 받지 않는다 —
    연결에 이미 들어 있고(행 수준 보안), SQL 에 적을 일이 없다.
    """
    _enter(request, await run_in_threadpool(_identify, request, workspace_id))


async def require_owner(request: Request) -> None:
    """owner 인가. 관리 라우터(`http/workspace_admin.py`)가 라우터 레벨로 건다 — `require_member` 다음에 돈다
    (하위 라우터의 의존성은 부모 것 뒤에 붙는다). 그래서 비멤버는 여기 오기 전에 404 로 끝난다.

    🔴 읽기(GET)도 막는다. 멤버 목록에는 이메일이 들어 있다.
    """
    if principal(request).role != workspaces.OWNER:
        raise HTTPException(status_code=403, detail="이 워크스페이스의 owner 만 할 수 있습니다")


def principal(request: Request) -> Principal:
    """이 요청을 보낸 사람. 인증 의존성을 통과한 뒤에만 있다 — 없으면 라우터에 의존성을 빠뜨린 것이다."""
    return request.state.principal


def can_act(request: Request) -> bool:
    """행동할 수 있는 역할인가(owner · editor). 🔴 **GET 인데 행동인 자리**만 부른다 — 나머지는 메서드 규칙이
    이미 갈랐다(`_identify`). 둘러보기 계정은 viewer 로만 들어오므로 여기서도 거짓이다."""
    return principal(request).role in workspaces.ACTING


def scoped(path: str) -> str:
    """응답에 싣는 API 주소 — 이 요청의 워크스페이스 접두사를 붙인다(`/clips/3/source` → `/api/w/<id>/clips/3/source`).

    화면은 이 값을 그대로 `<img src>` · `<video src>` 에 넣는다. 접두사를 화면이 붙이게 하면 붙이는 곳과 안 붙이는
    곳이 갈린다 — 서버가 준 주소는 그대로 쓰는 주소여야 한다. 워크스페이스 라우터 안에서만 부른다.
    """
    return f"/api/w/{store.current_workspace()}{path}"


def account_error(exc: accounts.AccountError) -> HTTPException:
    """계정 쪽의 거절을 HTTP 로 옮긴다. 메시지는 사람이 읽으라고 쓴 문장이라 그대로 싣는다."""
    if isinstance(exc, accounts.Missing):
        status = 404
    elif isinstance(exc, accounts.Conflict):
        status = 409
    elif isinstance(exc, accounts.Refused):
        status = 403
    else:
        status = 400
    return HTTPException(status_code=status, detail=str(exc))


def client_ip(request: Request) -> str:
    """방문자 IP. 로그인 실패 잠금과 가입 · 둘러보기 제한이 이 값으로 센다(`server.py`).

    🔴 앞단이 **덮어쓰는** 헤더 하나만 믿는다(`SHORTS_CLIENT_IP_HEADER`).
    nginx 뒤면 `X-Real-IP`(`proxy_set_header X-Real-IP $remote_addr`), Cloudflare Tunnel 뒤면
    `CF-Connecting-IP`(2026-11-15, 집 서버). 다른 쪽 헤더는 앞단이 손대지 않고 넘겨서 방문자가 적은
    값이 그대로 온다 — 그래서 둘을 함께 보지 않는다(config.DEFAULTS 주석).

    `X-Forwarded-For` 는 쓰지 않는다 — 앞단이 클라이언트가 보낸 값 뒤에 덧붙이는 형태라 첫 항목을
    아무나 위조해 IP 한도를 피해 갈 수 있다. 프록시 없이 직접 띄운 경우(로컬)는 소켓 주소로 떨어진다.

    2026-11-30 까지는 `answers/viewers.py` 에 있었다(시청자 레이트리밋과 같이 썼다). 시청자 쪽을 걷어내며
    여기로 옮겼다 — 요청을 읽는 일이라 http 층의 것이고, 그쪽에 있을 때는 answers 가 http 를 거꾸로
    import 했다. `cfg` 는 호출 시점에 읽는다(모듈 docstring).
    """
    real = request.headers.get(cfg.client_ip_header)
    if real:
        return real.strip()
    return request.client.host if request.client else "unknown"


def connect() -> AbstractContextManager[psycopg.Connection]:
    """`with connect() as conn:` — 풀에서 연결을 빌려 정상 종료면 commit, 예외면 rollback.

    `store.connect` 가 이미 컨텍스트 매니저라 그대로 돌려준다. `cfg` 는 여기서 호출 시점에
    읽는다(모듈 docstring) — 테스트가 `deps.cfg` 를 갈아끼우면 다음 호출부터 그 DB 로 간다.
    """
    return store.connect(cfg.database_url)


def rows(conn: psycopg.Connection, sql: str, params: tuple = ()) -> list[dict]:
    # 풀이 dict_row 로 열어 두어 행이 이미 dict 다. 복사해서 호출부가 키를 덧붙여도 안전하게 한다.
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def submit(kind: str, target: str, fn) -> dict:
    """잡을 띄운다. 이미 도는 게 있으면 **409** 다.

    🔴 거절을 엔드포인트마다 적지 않고 여기 한 곳에 둔다 — 실행 엔드포인트가 열두 개이고,
    적는 방식은 새로 생긴 것을 반드시 빠뜨린다(라우터 레벨 인증과 같은 이유).

    409 를 고른 이유: 요청 자체는 옳고 **지금 상태와 충돌**할 뿐이다. 400 이면 사용자가 잘못
    보낸 것처럼 읽히고, 503 이면 서버가 고장난 것처럼 읽힌다.
    """
    try:
        # 잡에 워크스페이스를 적어 둔다 — 잡 조회(`/jobs/{id}` · `/jobs`)가 자기 워크스페이스의 것만 내준다.
        # 잡 **안의** 연결이 그 워크스페이스로 도는 것은 이 값과 무관하다(컨텍스트 복사가 한다 — jobs.py).
        return queue.submit(kind, target, fn, workspace_id=store.current_workspace()).as_dict()
    except jobs.Busy as busy:
        running = busy.running
        started = datetime.fromisoformat(running.created_at)
        seconds = max(0, int((datetime.now(timezone.utc) - started).total_seconds()))
        # 🔴 다른 워크스페이스의 잡이면 종류와 대상을 적지 않는다(결정 13-A). 대상에는 영상 번호와 파일 이름이 들어간다.
        if running.workspace_id == store.current_workspace():
            what = f"다른 작업이 실행 중입니다 — {running.kind}({running.target}), {seconds}초 경과. "
        else:
            what = f"서버가 다른 팀의 작업을 처리하고 있습니다 — {seconds}초 경과. "
        raise HTTPException(
            status_code=409,
            detail=what + "한 번에 하나만 돌릴 수 있습니다. 끝난 뒤에 다시 눌러 주세요.",
        ) from busy
