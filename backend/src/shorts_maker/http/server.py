"""앱 조립과 **공개** 라우트 — /auth/** · /health · 프론트 서빙 (문서 §10 C · §13).

원래는 Spring 백엔드만 호출하는 내부 API 였다 — 관리자 인증은 backend 가 이미 했고
이 서비스는 도커 네트워크 안에서만 닿았다. **독립 서비스가 되면서 그 전제가 사라졌다.**
이제 브라우저가 직접 붙으므로 여기서 인증한다(auth.py — 비밀번호 1개 + 세션 쿠키).

인증이 필요한 `/api/**` 는 전부 `studio.router` 에 있고, 그 라우터가 **라우터 레벨**로
`require_auth` 를 건다(deps.py). 이 파일에는 인증 **없이** 열려야 하는 것만 남는다 — 로그인
자체, 헬스체크, 정적 프론트. 여기에 `/api/...` 라우트를 직접 등록하면 인증이 빠진다.
`tests/test_api_auth.py` 가 "앱의 모든 /api/** 라우트는 스튜디오 라우터 소속" 을 확인한다.

🔴 그 전제를 코드가 강제한다: 루프백이 아닌 주소에 바인딩하면서 SHORTS_ADMIN_PASSWORD
가 없으면 **기동을 거부한다**(check_binding). 설정 실수로 무인증 인스턴스가 외부에
열리는 경로를 막는다.
"""

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

# 🔴 모듈을 별칭으로 들여온다. 아래 `/debug` 라우트 함수 이름이 `debug_page` 라서 그대로 import 하면
# 함수 정의가 모듈 전역 이름을 덮어써 `debug_page.INDEX_HTML` 이 AttributeError 가 된다.
from ..answers import clusters
from . import auth, deps, studio
from . import debug_page as debug_html
from ..config import LOOPBACK
from ..db import store

app = FastAPI(title="shorts_maker", docs_url="/docs")


# ---------------------------------------------------------------- 로그인

class LoginIn(BaseModel):
    password: str


@app.post("/auth/login")
def login(body: LoginIn, request: Request, response: Response) -> dict:
    cfg = deps.cfg
    if not cfg.admin_password:
        # 로컬 개발 모드. 로그인 화면을 띄울 이유가 없으므로 프론트가 이 응답을 보고 건너뛴다.
        return {"ok": True, "authRequired": False, "role": auth.ADMIN, "readonlyHint": None}
    # 🔴 잠금은 **IP 별**이다(2026-09-16). 보기 전용 비밀번호를 화면에 공개하면서 서로 모르는
    # 여러 명이 같은 문으로 들어오게 됐고, 전역 카운터면 남의 오타가 나를 잠근다(auth.py).
    # IP 는 앞단(nginx · Cloudflare)이 덮어쓰는 헤더 하나에서 온다(SHORTS_CLIENT_IP_HEADER) — 클라이언트가
    # 위조할 수 없는 값이다.
    ip = deps.client_ip(request)
    locked = auth.locked_for(ip)
    if locked:
        raise HTTPException(429, f"시도가 너무 많습니다. {locked}초 뒤에 다시 시도하세요.")
    # 🔴 비밀번호 하나로 역할이 갈린다. 같은 화면에 들어오지만 할 수 있는 일이 다르다.
    role = auth.authenticate(cfg.admin_password, cfg.readonly_password, body.password, ip)
    if role is None:
        raise HTTPException(401, "비밀번호가 맞지 않습니다")
    response.set_cookie(
        auth.COOKIE_NAME,
        auth.issue(
            cfg.admin_password if role == auth.ADMIN else cfg.readonly_password,
            cfg.session_ttl_hours,
            role,
        ),
        max_age=cfg.session_ttl_hours * 3600,
        # 🔴 httponly: 쿠키를 JS 에서 못 읽게 한다. XSS 가 나도 세션이 바로 새지는 않는다
        # (admin-web 은 localStorage 였고, 그건 스크립트가 그대로 읽어간다).
        httponly=True,
        # lax: 외부 사이트에서 넘어온 POST 에 쿠키가 실리지 않는다 → CSRF 의 기본 경로가 막힌다.
        samesite="lax",
        secure=cfg.cookie_secure,
        path="/",
    )
    return {"ok": True, "authRequired": True, "role": role}


@app.post("/auth/logout")
def logout(response: Response) -> dict:
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return {"ok": True}


@app.get("/auth/me")
def me(request: Request) -> dict:
    """프론트가 로그인 화면을 띄울지 결정하는 용도. 401 을 쓰지 않는다 —
    "로그인 안 됨"은 정상 상태이고, 에러로 만들면 콘솔이 매번 빨개진다."""
    cfg = deps.cfg
    if not cfg.admin_password:
        # 로컬 개발 모드. 로그인이 없으니 안내할 비밀번호도 없다.
        return {"authenticated": True, "authRequired": False, "role": auth.ADMIN, "readonlyHint": None}
    role = auth.role_of(
        cfg.admin_password, cfg.readonly_password, request.cookies.get(auth.COOKIE_NAME)
    )
    # 🔴 역할을 화면에 준다. 화면은 이걸로 행동 버튼을 잠그지만 그건 **안내**일 뿐이고,
    # 진짜 울타리는 서버의 메서드 검사다(http/deps.py) — 버튼을 우회해도 403 이다.
    return {
        "authenticated": role is not None,
        "authRequired": True,
        "role": role,
        # 🔴 보기 전용 비밀번호를 **무인증 응답에 그대로 싣는다.** 실수가 아니라 용도다 —
        # 해커톤 방문자에게 나눠 주려고 만든 값이고, 첫 화면과 로그인 화면이 이걸 읽어 사람에게
        # 보여준다. 그래서 규칙이 둘이다:
        #   ① 여기에 실리는 건 **보기 전용뿐이다.** 관리자 비밀번호는 어떤 응답에도 넣지 않는다
        #   ② `SHORTS_READONLY_PASSWORD` 에 넣는 값은 **공개된다고 전제한다** — 다른 곳에서
        #      쓰는 비밀번호를 재활용하지 않는다(그래서 관리자 것과 같으면 기동을 거부한다)
        # 화면에 박아두지 않고 서버가 주는 이유는 값을 바꿨을 때 화면이 옛 값을 보여주면
        # 그걸 믿은 사람이 못 들어오기 때문이다.
        "readonlyHint": cfg.readonly_password or None,
    }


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
app.include_router(studio.router)

# 🔴 `/api/**` 라우터는 위의 하나뿐이다. 시청자용 공개 라우터(`/api/watch/**`, 인증 없음)는 2026-11-30 에
# 걷어냈다(update_plan D17) — 인증 없는 데이터 경로는 0개다. 여기에 라우터를 하나 더 붙이면 그 순간
# 무인증으로 열리고, `tests/http/test_api_auth.py` 가 "앱의 /api/** 는 전부 스튜디오 라우터 소속" 으로 막는다.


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
    cfg = deps.cfg
    # 🔴 두 비밀번호가 같으면 보기 전용이 조용히 무력해진다 — `role_of` 가 관리자를 먼저 보므로
    # 보기 전용으로 들어온 사람이 전권을 갖는다. 기동을 막아 그 실수를 배포 전에 드러낸다.
    if cfg.readonly_password and cfg.readonly_password == cfg.admin_password:
        raise SystemExit(
            "거부: SHORTS_READONLY_PASSWORD 가 SHORTS_ADMIN_PASSWORD 와 같다.\n"
            "같으면 보기 전용으로 로그인한 사람이 관리자 권한을 갖는다. 다른 값을 쓴다."
        )
    if cfg.api_host not in LOOPBACK and not cfg.admin_password:
        raise SystemExit(
            f"거부: {cfg.api_host} 에 바인딩하려면 SHORTS_ADMIN_PASSWORD 가 필요하다.\n"
            "브라우저가 직접 붙는 서비스라 비밀번호 없이 외부에 열면 무인증으로 노출된다.\n"
            "  openssl rand -base64 24"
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
    uvicorn.run(app, host=deps.cfg.api_host, port=deps.cfg.api_port, log_level="info")
