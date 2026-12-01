"""앱 조립과 **공개** 라우트 — /auth/** · /health · 프론트 서빙 (문서 §10 C · §13).

원래는 Spring 백엔드만 호출하는 내부 API 였다 — 관리자 인증은 backend 가 이미 했고
이 서비스는 도커 네트워크 안에서만 닿았다. **독립 서비스가 되면서 그 전제가 사라졌다.**
이제 브라우저가 직접 붙으므로 여기서 인증한다. 2026-11-30 부터는 계정이다(`accounts/` · update_plan D19).

인증이 필요한 `/api/**` 는 전부 라우터에 있고(`account.router` · `studio.router`), 조건은 그 라우터가 **라우터 레벨**로
건다(deps.py). 이 파일에는 로그인 **없이** 열려야 하는 것만 남는다 — 가입 · 로그인 · 둘러보기 · 로그아웃 · 내 상태 ·
초대 미리보기 · 비밀번호 재설정, 헬스체크, 정적 프론트. 여기에 `/api/...` 라우트를 직접 등록하면 조건이 빠진다.
`tests/http/test_api_auth.py` 가 "앱의 모든 /api/** 라우트는 라우터 소속" 을 확인한다.

🔴 `/auth/**` 는 로그인하지 않은 사람이 부른다. 그래서 여기 응답에는 **그 사람 자신의 것**만 싣는다 — 다른 계정이
있는지 · 어떤 워크스페이스가 있는지를 알려 주는 것은 없다(초대 미리보기는 링크의 토큰을 가진 사람에게만 답한다).
🔴 토큰(초대 · 재설정)은 **본문**으로만 받는다. 경로나 쿼리에 실으면 uvicorn 접근 로그와 앞단에 남는다.
"""

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

# 🔴 모듈을 별칭으로 들여온다. 아래 `/debug` 라우트 함수 이름이 `debug_page` 라서 그대로 import 하면
# 함수 정의가 모듈 전역 이름을 덮어써 `debug_page.INDEX_HTML` 이 AttributeError 가 된다.
from .. import accounts
from ..accounts import invites, resets, sessions, signup, users, workspaces
from ..answers import clusters
from ..pipeline import media
from . import account, auth, deps, studio
from . import debug_page as debug_html
from ..db import store

app = FastAPI(title="shorts_maker", docs_url="/docs")


# ---------------------------------------------------------------- 가입 · 로그인

class SignupIn(BaseModel):
    email: str = Field(max_length=300)
    name: str = Field(max_length=200)
    password: str = Field(max_length=1000)
    # 가입 코드(SHORTS_SIGNUP_MODE=code). 초대 링크로 왔으면 비운다.
    code: str | None = Field(default=None, max_length=200)
    # 초대 링크의 토큰. 있으면 코드 없이 가입하고 그 워크스페이스에만 속한다.
    invite: str | None = Field(default=None, max_length=200)


class LoginIn(BaseModel):
    email: str = Field(max_length=300)
    password: str = Field(max_length=1000)


class TokenIn(BaseModel):
    token: str = Field(max_length=200)


class ResetIn(BaseModel):
    token: str = Field(max_length=200)
    password: str = Field(max_length=1000)


def _me(user: dict | None, memberships: list[dict]) -> dict:
    """화면이 첫머리에 읽는 "나". 로그인 응답과 `/auth/me` 가 같은 꼴을 쓴다 — 화면이 한 벌만 다룬다.

    🔴 비밀번호 해시 · 세션 토큰은 여기 없다. 워크스페이스는 **내가 속한 것만**이다.
    """
    cfg = deps.cfg
    return {
        "authenticated": user is not None,
        "user": None if user is None else {
            "id": user["id"], "name": user["name"], "email": user["email"], "guest": user["guest"],
        },
        "workspaces": memberships,
        # 가입 화면이 코드 칸을 띄울지 정한다. 코드 자체는 싣지 않는다.
        "signup": cfg.signup_mode,
    }


def _open_session(response: Response, conn, user: dict) -> None:
    """세션을 만들고 쿠키를 심는다. 둘러보기는 짧고 밀리지 않는 세션이다(accounts/sessions.py)."""
    cfg = deps.cfg
    if user["guest"]:
        hours, max_age = sessions.GUEST_TTL_HOURS, sessions.GUEST_TTL_HOURS * 3600
    else:
        # 🔴 쿠키의 수명은 세션의 **가장 긴** 수명이다. 서버는 쓰는 동안 만료를 미는데(12시간씩), 쿠키가 12시간에
        # 사라지면 밀어 준 것이 소용없다. 언제 끝나는지는 서버의 행이 정한다 — 쿠키는 그보다 먼저 죽지만 않으면 된다.
        hours, max_age = cfg.session_ttl_hours, sessions.MAX_AGE_DAYS * 86400
    auth.set_cookie(response, sessions.create(conn, user["id"], hours), max_age, cfg.cookie_secure)


def _refuse_if_locked(ip: str) -> None:
    locked = auth.locked_for(ip)
    if locked:
        raise HTTPException(429, f"시도가 너무 많습니다. {locked}초 뒤에 다시 시도하세요.")


@app.post("/auth/signup")
def sign_up(body: SignupIn, request: Request, response: Response) -> dict:
    """가입하고 바로 로그인된 상태로 돌려준다. 누구에게 열려 있는지는 `accounts/signup.py`."""
    ip = deps.client_ip(request)
    # 🔴 잠금을 먼저 본다. 틀린 가입 코드는 로그인 실패와 같은 카운터에 센다 — 서버에 하나뿐인 값을 두드려 맞히지 못하게.
    _refuse_if_locked(ip)
    if not auth.signups.allow(ip):
        raise HTTPException(429, "가입 요청이 너무 많습니다. 잠시 뒤에 다시 시도하세요.")
    with deps.connect() as conn:
        try:
            user, workspace = signup.register(
                conn, deps.cfg, body.email, body.name, body.password, body.code, body.invite
            )
        except signup.WrongCode as exc:
            auth.note_failure(ip)
            raise deps.account_error(exc) from exc
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
        _open_session(response, conn, user)
        memberships = workspaces.of_user(conn, user["id"])
    return {**_me(user, memberships), "workspace": workspace}


@app.post("/auth/login")
def login(body: LoginIn, request: Request, response: Response) -> dict:
    # 🔴 잠금은 **IP 별**이다(2026-09-16, auth.py). IP 는 앞단(nginx · Cloudflare)이 덮어쓰는 헤더 하나에서 온다
    # (SHORTS_CLIENT_IP_HEADER) — 클라이언트가 위조할 수 없는 값이다. 잠긴 동안에는 맞는 비밀번호도 보지 않는다.
    ip = deps.client_ip(request)
    _refuse_if_locked(ip)
    with deps.connect() as conn:
        try:
            user = users.authenticate(conn, body.email, body.password)
        except users.BadCredentials as exc:
            auth.note_failure(ip)
            raise HTTPException(401, str(exc)) from exc
        auth.note_success(ip)
        _open_session(response, conn, user)
        memberships = workspaces.of_user(conn, user["id"])
    return _me(user, memberships)


@app.post("/auth/guest")
def look_around(request: Request, response: Response) -> dict:
    """**[둘러보기]** — 입력 없이 둘러보기 계정으로 들어온다(결정 15). 2026-09-16 의 "화면에 공개한 보기 전용
    비밀번호" 를 대신한다: 공개된 비밀이 없고, 이 계정은 어느 라우터에서도 읽기만 한다(`deps._identify`).

    무엇이 보이는지는 운영자가 소속으로 정한다(`sm member add <ws> --guest`). 계정이 없으면 이 문은 닫혀 있다.
    """
    if not auth.guests.allow(deps.client_ip(request)):
        raise HTTPException(429, "요청이 너무 많습니다. 잠시 뒤에 다시 시도하세요.")
    with deps.connect() as conn:
        user = users.guest(conn)
        if user is None:
            raise HTTPException(404, "둘러보기가 열려 있지 않습니다")
        _open_session(response, conn, user)
        memberships = workspaces.of_user(conn, user["id"])
    return _me(user, memberships)


@app.post("/auth/logout")
def logout(request: Request, response: Response) -> dict:
    """세션 행을 지우고 쿠키를 지운다. 🔴 쿠키만 지우면 그 토큰을 복사해 둔 쪽은 계속 들어온다."""
    with deps.connect() as conn:
        sessions.end(conn, request.cookies.get(auth.COOKIE_NAME))
    auth.clear_cookie(response)
    return {"ok": True}


@app.get("/auth/me")
def me(request: Request) -> dict:
    """프론트가 로그인 화면을 띄울지 결정하는 용도. 401 을 쓰지 않는다 —
    "로그인 안 됨"은 정상 상태이고, 에러로 만들면 콘솔이 매번 빨개진다.

    🔴 로그인하지 않은 사람에게 주는 것은 둘뿐이다: 가입 문이 어떻게 열려 있나(`signup`) · [둘러보기] 버튼을 띄울까
    (`guestAvailable`). 역할은 여기 없다 — 워크스페이스마다 다르고 `workspaces[].role` 에 있다. 화면은 그걸로 버튼을
    잠그지만 그건 **안내**일 뿐이고, 진짜 울타리는 서버의 검사다(http/deps.py).
    """
    with deps.connect() as conn:
        found = sessions.find(conn, request.cookies.get(auth.COOKIE_NAME), None, deps.cfg.session_ttl_hours)
        memberships = workspaces.of_user(conn, found["user_id"]) if found else []
        guest_open = users.guest(conn) is not None
    user = None if found is None else {
        "id": found["user_id"], "name": found["name"], "email": found["email"], "guest": found["guest"],
    }
    return {**_me(user, memberships), "guestAvailable": guest_open}


@app.post("/auth/invite")
def invite_preview(body: TokenIn) -> dict:
    """초대 링크가 가리키는 곳 — 워크스페이스 **이름과 역할만**. 수락 화면과 가입 화면이 "어디에 들어가는지" 를
    말하는 데 쓴다. 로그인 없이 부른다(아직 계정이 없는 사람이 링크를 받는다).

    없는 토큰 · 만료 · 거둔 것 · 다 쓴 것은 전부 같은 404 다.
    """
    with deps.connect() as conn:
        found = invites.preview(conn, body.token)
    if found is None:
        raise HTTPException(404, "초대 링크가 만료됐거나 이미 쓰였습니다. 새 링크를 받아 주세요")
    return found


@app.post("/auth/reset")
def reset_password(body: ResetIn, request: Request) -> dict:
    """재설정 링크로 비밀번호를 바꾼다. 링크는 운영자가 `sm user reset-link` 로 만들어 전한 것이다(결정 4).

    로그인시키지 않는다 — 그 계정의 세션을 전부 끊고, 새 비밀번호로 다시 로그인하게 한다(`resets.redeem`).
    """
    ip = deps.client_ip(request)
    _refuse_if_locked(ip)
    with deps.connect() as conn:
        try:
            resets.redeem(conn, body.token, body.password)
        except accounts.Missing as exc:
            # 토큰은 256비트라 두드려 맞힐 수 없지만, 틀린 토큰을 끝없이 받아 줄 이유도 없다.
            auth.note_failure(ip)
            raise deps.account_error(exc) from exc
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
    return {"ok": True}


@app.get("/health")
def health() -> dict:
    """무인증. 도커 헬스체크와 nginx 가 부른다.

    🔴 설정값을 여기 담지 않는다. backend 프록시 뒤에 있을 때는 이 응답이 도커 네트워크
    밖으로 안 나갔지만 지금은 인터넷에 열려 있다 — 모델명·스키마 버전은 공격자에게
    먼저 주지 않는다. 화면이 쓰는 값은 /api/status 로 옮겼다.
    """
    return {"ok": True}


# ---------------------------------------------------------------- 인증 필요한 API

# 🔴 라우터는 아래 프론트 catch-all **앞에** 붙여야 한다. FastAPI 는 등록 순서대로 매칭한다.
app.include_router(account.router)  # /api/me/** · /api/youtube/callback — 로그인
app.include_router(studio.router)   # /api/w/{workspace_id}/** — 멤버. 그 아래 /admin/** 는 owner

# 🔴 `/api/**` 라우터는 위의 둘뿐이다. 시청자용 공개 라우터(`/api/watch/**`, 인증 없음)는 2026-11-30 에
# 걷어냈다(update_plan D17) — 인증 없는 데이터 경로는 0개다. 여기에 조건 없는 라우터를 하나 더 붙이면 그 순간
# 무인증으로 열리고, `tests/http/test_api_auth.py` 가 "앱의 /api/** 는 전부 두 라우터 소속 · 무인증은 401" 로 막는다.


# ---------------------------------------------------------------- 프론트

# 🔴 이 아래 라우트들은 경로를 통째로 삼키므로 **반드시 API 라우트 뒤에** 등록돼야 한다.
# 위로 올리면 /api/** 가 전부 프론트로 빨려 들어간다.

@app.get("/debug", response_class=HTMLResponse)
def debug_page() -> str:
    """node 빌드 없이 파이프라인 상태를 보는 화면. `web/dist` 가 없을 때 `/` 도 여기로 온다."""
    return debug_html.INDEX_HTML


def _spa_file(rel: str) -> Path | None:
    """web/dist 안의 실제 파일만 돌려준다. 없으면 None.

    🔴 `..` 로 디렉터리를 빠져나가는 요청을 막는다 — 정적 서빙에서 이 검사를 빼면
    서버의 아무 파일이나 읽힌다.
    """
    root = deps.cfg.web_dir.resolve()
    candidate = (root / rel).resolve()
    if not candidate.is_relative_to(root) or not candidate.is_file():
        return None
    return candidate


@app.get("/{full_path:path}", include_in_schema=False)
def spa(full_path: str) -> Any:
    index = deps.cfg.web_dir / "index.html"
    if not index.is_file():
        # 아직 프론트를 빌드하지 않았다. 루트만 개발용 화면으로 받아주고 나머지는 404 다.
        if full_path in ("", "index.html"):
            return HTMLResponse(debug_html.INDEX_HTML)
        raise HTTPException(404, "not found")
    # 없는 API 경로가 index.html 로 200 을 받으면 프론트가 HTML 을 JSON 으로 파싱하다
    # 엉뚱한 곳에서 죽는다. 여기서 404 로 끊는다.
    if full_path.startswith(("api/", "auth/", "health")):
        raise HTTPException(404, "not found")
    found = _spa_file(full_path) if full_path else None
    if found:
        return FileResponse(found)
    # 🔴 빌드 산출물(assets/)이 없으면 index.html 이 아니라 404 다(2026-10-24). 재배포 전에 열어 둔 탭은
    # 옛 해시의 조각(`assets/StudioApp-옛해시.js`)을 부르는데, 여기에 index.html 을 200 으로 주면
    # 브라우저가 HTML 을 JS 로 읽다 실패하고 화면이 하얗게 남았다 — 새로고침해야만 나왔다.
    # 404 여야 프론트가 "조각을 못 받았다" 로 알아듣고 새로 불러온다(web/src/App.tsx lazyPage).
    if full_path.startswith("assets/"):
        raise HTTPException(404, "not found")
    # 클라이언트 라우팅(/login 등)은 파일이 없다 — index.html 을 주고 브라우저가 처리한다.
    # 🔴 index.html 은 캐시하지 않는다. 옛 index.html 이 남으면 옛 조각 이름을 계속 부른다.
    # 조각 파일은 이름에 해시가 있어 캐시해도 안전하다.
    return FileResponse(index, headers={"Cache-Control": "no-cache"})


def check_binding() -> None:
    """기동 전에 **가입 문**을 본다. 설정 실수로 문이 열린 채 뜨는 길을 막는다.

    2026-11-30 까지 이 함수는 "루프백이 아닌 주소 + 관리자 비밀번호 없음" 을 막았다 — 그때는 비밀번호가 없으면
    무인증이었다. 지금은 무인증 모드가 없다: 계정이 하나도 없는 서버에는 아무도 못 들어오고, 가입은 아래 설정이 연다.
    """
    cfg = deps.cfg
    if cfg.signup_mode == "code" and len(cfg.signup_code) < signup.MIN_CODE_LENGTH:
        # 🔴 빈 코드는 빈 입력과 같다 — 코드 칸을 비우고 가입하는 사람이 전부 통과한다. 짧은 코드는 두드려 맞힌다.
        raise SystemExit(
            f"거부: SHORTS_SIGNUP_MODE=code 인데 SHORTS_SIGNUP_CODE 가 {signup.MIN_CODE_LENGTH}자 미만이다.\n"
            "가입한 사람은 누구든 이 서버의 모델 키와 잡 워커를 쓴다. 코드를 넣거나 SHORTS_SIGNUP_MODE=invite 로 닫는다.\n"
            "  openssl rand -hex 8"
        )


def serve() -> None:
    import uvicorn

    check_binding()
    # 🔴 풀이 만들어지기 **전에** 크기를 정한다 — 풀은 URL 당 한 번 만들어지고 그대로 산다.
    store.set_pool_max(deps.cfg.db_pool_max)
    # 🔴 관리 연결이다. 마이그레이션은 앱 역할로 못 돌고(DDL), 아래 정리는 **전 워크스페이스**의 매달린 행을
    # 한 번에 치워야 한다 — 앱 연결은 워크스페이스 하나만 본다(db/store.py).
    with store.admin(deps.cfg.database_url) as conn:
        store.apply_schema(conn)
        # 재기동 시 매달린 잡 정리 — 워커는 메모리에만 있으므로 RUNNING 은 이미 죽은 것이다.
        # sources 의 RUNNING 은 다운로드·등록 잡이 만든다(ingest.begin_source).
        conn.execute("update sources set status = 'FAILED', error = '재기동으로 중단됨' where status = 'RUNNING'")
        conn.execute("update runs set status = 'FAILED', error = '재기동으로 중단됨' where status = 'RUNNING'")
        # 유튜브 업로드 잡(pipeline/upload.py). 🔴 실제로는 올라갔을 수도 있다 — 바이트를 다 보낸 뒤 응답을
        # 받기 전에 죽었으면 영상은 채널에 있다. 그래서 "중단됨" 이라고만 적고 채널을 확인하라고 한다.
        conn.execute(
            "update clip_uploads set status = 'FAILED', finished_at = now(),"
            " error = '재기동으로 중단됨 — 채널에 올라갔는지 확인하세요' where status = 'UPLOADING'"
        )
        # 댓글 답글(answers/replies.py)도 같다. 요청이 나간 뒤 죽었으면 답글은 달려 있을 수 있다.
        conn.execute(
            "update question_replies set status = 'FAILED', finished_at = now(),"
            " error = '재기동으로 중단됨 — 유튜브에 답글이 달렸는지 확인하세요' where status = 'POSTING'"
        )
        # 클러스터의 IN_PROGRESS 도 같은 이유로 죽은 것이다 — 크리에이터가 다시 [답하기] 를 누를 수 있게 되돌린다.
        clusters.reopen_stuck(conn)
        conn.commit()
        # 워크스페이스 폴더가 생기기 전의 파일을 가장 오래된 워크스페이스(027 이 만든 "기본 워크스페이스")로 한 번 옮긴다
        # (update_plan D21). 그때는 워크스페이스가 하나였으므로 옛 파일은 전부 그곳의 것이다.
        oldest = workspaces.oldest_id(conn)
    adopted = media.adopt(deps.cfg, oldest)
    if adopted["moved"] or adopted["skipped"]:
        print(f"옛 파일을 워크스페이스 폴더로 옮겼다 — {adopted['moved']}개 옮김, {adopted['skipped']}개 남김(같은 이름이 있다)", flush=True)
    if deps.cfg.signup_mode == "open":
        # 막지는 않는다 — 고른 값이다. 다만 로그에 남겨 "왜 모르는 계정이 있나" 를 나중에 설명할 수 있게 한다.
        print("⚠ SHORTS_SIGNUP_MODE=open — 누구나 가입해 이 서버의 모델 키와 잡 워커를 쓴다.", flush=True)
    uvicorn.run(app, host=deps.cfg.api_host, port=deps.cfg.api_port, log_level="info")
