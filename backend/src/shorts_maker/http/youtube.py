"""유튜브 API — 채널 연결 · Shorts 업로드 · 댓글 질문과 답글 · 성과(tease §3-5 · §7-5 · §7-6). **인증 필요.**

🔴 이 모듈의 라우터 셋은 전부 **하위 라우터**다. 접두사도 인증도 적지 않는다 — 붙는 곳의 것을 받는다(2026-11-30):

  `router`          워크스페이스 라우터(`studio.py`)에 붙는다 → `/api/w/{workspace_id}/…`, 멤버
                    연결 상태 · 업로드 · 댓글과 답글 · 성과
  `owner_router`    관리 라우터(`workspace_admin.py`)에 붙는다 → `/api/w/{workspace_id}/admin/…`, owner
                    채널 연결(동의 화면 주소) · 연결 끊기
  `account_router`  계정 라우터(`account.py`)에 붙는다 → `/api/youtube/callback`, 로그인
                    Google 이 돌려보내는 자리

🔴 앱(`server.py`)에 **직접** 붙이면 인증 없이 열린다 — `tests/http/test_api_auth.py` 가 라우트 테이블을 돌며 본다.

도메인 로직은 없다. 무엇을 저장하고 언제 거절하나는 `pipeline/youtube_channel.py`(연결) ·
`pipeline/upload.py`(업로드) · `answers/comments.py`(댓글 → 질문) · `answers/replies.py`(답글) ·
`pipeline/youtube_stats.py`(성과) 가 정하고,
여기는 HTTP 로 옮기기만 한다.

🔴 콜백은 **GET 인데 행동이다**(토큰을 저장한다). Google 이 브라우저를 GET 으로 돌려보내니 메서드를
바꿀 수 없고, 그래서 `deps.SAFE_METHODS` 로 갈리지 않는다. 구간 미리보기처럼 그 자리에서 막는다.
🔴 콜백만 `/api/w/{ws}` **밖**에 있다. 돌아올 주소는 Cloud 콘솔의 "승인된 리디렉션 URI" 와 글자까지 같아야 해서
워크스페이스 id 를 실을 수 없다. 어느 워크스페이스의 연결인지는 **state** 가 안다 — 연결을 시작한 owner 의
워크스페이스와 사람을 state 에 묶어 두고(`youtube_channel.issue_state`), 돌아온 사람이 그 사람이며 아직 owner 인지 본다.
"""

import urllib.parse
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from . import deps
from .deps import connect, submit
from ..accounts import workspaces
from ..adapters import youtube as youtube_api
from ..answers import comments, replies
from ..db import store
from ..pipeline import upload, youtube_channel, youtube_stats

# 🔴 접두사·의존성을 두지 않는다(모듈 머리 주석). 붙는 곳의 것을 받는다.
router = APIRouter()
owner_router = APIRouter()
account_router = APIRouter()


class YoutubeUploadIn(BaseModel):
    """유튜브에 올릴 값. 대화상자에서 사람이 고친 뒤의 것이다.

    🔴 정확한 한도(제목 100자 · 설명 5000바이트 · < > 금지)는 `upload.check_metadata` 가 본다. 여기
    상한은 터무니없는 입력만 막는다 — 잘라서 받으면 사람이 쓴 적 없는 제목이 채널에 올라간다(III.C.3).
    공개 범위는 기본값을 두지 않는다. 고르는 것 자체가 정책상 요구다(III.E.3).
    """

    title: str = Field(max_length=1000)
    description: str = Field(default="", max_length=20000)
    privacy: Literal["private", "unlisted", "public"]


def _back_home(result: str, reason: str | None = None, workspace_id: str | None = None) -> RedirectResponse:
    # 홈이 이 값을 읽어 안내를 띄우고 주소에서 지운다(StudioHome). 이유는 짧게 — 주소창에 남는 글이다.
    # 어느 워크스페이스의 연결이었는지 알면 그 홈으로, 모르면(state 가 틀렸다) 스튜디오 입구로 보낸다.
    query = {"youtube": result}
    if reason:
        query["reason"] = reason[:300]
    home = f"/studio/w/{workspace_id}" if workspace_id else "/studio"
    return RedirectResponse(f"{home}?{urllib.parse.urlencode(query)}", status_code=303)


# ---------------------------------------------------------------- 채널 연결

@router.get("/youtube")
def youtube_state() -> dict:
    """연결 상태. 🔴 refresh token 은 싣지 않는다 — viewer 도 읽는 응답이다."""
    with connect() as conn:
        found = youtube_channel.channel(conn)
    return {
        "configured": youtube_channel.configured(deps.cfg),
        "redirectUri": deps.cfg.youtube_redirect_uri,
        "channel": found,
    }


@owner_router.post("/youtube/connect")
def youtube_connect(request: Request) -> dict:
    """동의 화면 주소를 돌려준다. 화면이 그 주소로 이동한다. owner 만 부른다(관리 라우터)."""
    who = deps.principal(request)
    try:
        return {"url": youtube_channel.start(deps.cfg, request.url.hostname, who.workspace_id, who.user_id)}
    except youtube_channel.ChannelError as exc:
        raise HTTPException(400, str(exc)) from exc


@owner_router.delete("/youtube")
def youtube_disconnect() -> dict:
    """연결을 끊는다. 올린 기록은 남는다(`youtube_channel.disconnect`). owner 만 부른다(관리 라우터)."""
    with connect() as conn:
        return youtube_channel.disconnect(conn)


@account_router.get("/youtube/callback")
def youtube_callback(
    request: Request, state: str | None = None, code: str | None = None, error: str | None = None,
) -> RedirectResponse:
    """Google 이 돌려보내는 자리. 결과는 홈으로 넘겨 안내한다 — JSON 을 그대로 띄우면 사람이 갈 곳을 잃는다.

    🔴 **state 를 먼저** 본다(한 번 쓰고 버림 · CSRF). 틀리면 무엇도 하지 않고 스튜디오 입구로 보낸다. 그다음에
    "돌아온 사람이 시작한 사람인가 · 아직 그 워크스페이스의 owner 인가" 를 본다 — state 는 owner 만 부르는 POST 에서만
    나오므로 이중 울타리다(동의 화면에 머무는 10분 사이에 owner 에서 내려갔을 수 있다).
    """
    started = youtube_channel.take_state(state)
    if started is None:
        return _back_home("failed", "연결 요청이 만료됐거나 이 서버가 만든 것이 아닙니다. 다시 연결하세요")
    workspace_id, user_id = started
    who = deps.principal(request)
    if who.user_id != user_id:
        return _back_home("failed", "연결을 시작한 계정으로 로그인해 다시 연결하세요")
    with connect() as conn:
        role = workspaces.role_of(conn, workspace_id, who.user_id)
    if role != workspaces.OWNER:
        raise HTTPException(403, "이 워크스페이스의 owner 만 채널을 연결할 수 있습니다")
    if error:
        # access_denied — 동의 화면에서 [취소] 를 눌렀다.
        return _back_home("denied", error, workspace_id)
    if not code:
        return _back_home("failed", "Google 이 code 를 주지 않았습니다", workspace_id)
    # 🔴 이 요청은 계정 라우터로 들어와 워크스페이스가 없다. state 가 말한 워크스페이스로 들어가서 저장한다 —
    # 위에서 이 사람이 그곳의 owner 임을 확인한 뒤다.
    with store.use_workspace(workspace_id), connect() as conn:
        try:
            youtube_channel.finish(conn, deps.cfg, code)
        except youtube_channel.ChannelError as exc:
            return _back_home("failed", str(exc), workspace_id)
        conn.commit()
    return _back_home("connected", workspace_id=workspace_id)


# ---------------------------------------------------------------- 업로드

@router.get("/clips/{clip_id}/youtube")
def youtube_upload_form(clip_id: int) -> dict:
    """업로드 대화상자에 채울 값과 이 클립을 올린 기록."""
    with connect() as conn:
        try:
            defaults = upload.defaults(conn, clip_id)
        except upload.ClipNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        return {
            "defaults": defaults,
            "uploads": upload.history(conn, clip_id),
            "channel": youtube_channel.channel(conn),
            "configured": youtube_channel.configured(deps.cfg),
        }


@router.post("/clips/{clip_id}/youtube")
def youtube_upload(clip_id: int, body: YoutubeUploadIn) -> dict:
    """연결된 채널에 Shorts 로 올린다. 잡이다(워커 1개 — 도는 잡이 있으면 409).

    🔴 사람이 누를 때만 온다. 이 요청 하나가 개발자 정책이 말하는 "명시적 동의" 다(III.I.2).
    """
    try:
        title, description, privacy = upload.check_metadata(body.title, body.description, body.privacy)
    except upload.UploadError as exc:
        raise HTTPException(422, str(exc)) from exc
    with connect() as conn:
        try:
            upload.check_ready(conn, deps.cfg, clip_id)
        except upload.ClipNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except upload.NotReady as exc:
            raise HTTPException(409, str(exc)) from exc

    def work() -> dict:
        with connect() as conn:
            return upload.run(conn, deps.cfg, clip_id, title, description, privacy)

    return submit("upload", f"clip {clip_id}", work)


# ---------------------------------------------------------------- 댓글 → 질문 · 답글 (2026-11-01)

class ReplyIn(BaseModel):
    """답글 본문. 입력란에서 사람이 고친 뒤의 것이다. 정확한 상한은 `replies.check_text` 가 본다."""

    text: str = Field(max_length=20000)


@router.post("/sources/{source_id}/comments")
def import_comments(source_id: int) -> dict:
    """**[댓글에서 질문 가져오기]** — 유튜브 댓글에서 질문 꼴만 골라 넣는다(tease §3-5). 잡이다.

    채널 연결 · 댓글 권한은 큐에 넣기 **전에** 본다 — 큐에서 실패하면 사람은 한참 뒤에야 이유를 안다.
    """
    with connect() as conn:
        source = conn.execute("select youtube_id from sources where id = %s", (source_id,)).fetchone()
        if source is None:
            raise HTTPException(404, "source not found")
        if not source["youtube_id"]:
            raise HTTPException(409, "유튜브 영상 id 가 없는 원본입니다. 영상 준비 탭에서 유튜브 주소를 먼저 넣어 주세요")
        try:
            youtube_channel.comment_access(conn, deps.cfg)
        except youtube_channel.NoCommentAccess as exc:
            raise HTTPException(409, str(exc)) from exc

    def work() -> dict:
        with connect() as conn:
            return comments.import_comments(conn, deps.cfg, source_id)

    return submit("comment", f"source {source_id}", work)


@router.get("/questions/{question_id}/reply")
def reply_draft(question_id: int) -> dict:
    """답글 입력란에 채울 초안 · 누구 이름으로 달리나 · 이미 단 답글 · 못 다는 이유. 네트워크를 쓰지 않는다."""
    with connect() as conn:
        try:
            return replies.draft(conn, deps.cfg, question_id)
        except replies.QuestionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc


@router.post("/questions/{question_id}/reply")
def reply_post(question_id: int, body: ReplyIn) -> dict:
    """그 댓글에 답글을 단다. **잡이 아니다** — 요청 두세 번(몇 초)이라 바로 결과를 돌려준다.

    🔴 사람이 누를 때만 온다. 이 요청 하나가 답글 하나에 대한 동의다(III.I.2). 실패해도 다시 보내지 않는다.
    """
    with connect() as conn:
        try:
            return replies.post(conn, deps.cfg, question_id, body.text)
        except replies.QuestionNotFound as exc:
            raise HTTPException(404, str(exc)) from exc
        except replies.InvalidText as exc:
            raise HTTPException(422, str(exc)) from exc
        except (replies.NotReady, youtube_api.ReconnectNeeded) as exc:
            raise HTTPException(409, str(exc)) from exc
        except youtube_api.YoutubeError as exc:
            # 유튜브가 거절했거나 닿지 못했다. 이유는 어댑터가 사람 말로 옮겨 뒀다.
            raise HTTPException(502, str(exc)) from exc


# ---------------------------------------------------------------- 성과 (2026-11-01, tease §7-6)

@router.get("/sources/{source_id}/youtube/stats")
def youtube_stats_view(source_id: int) -> dict:
    """[유튜브 성과] 탭 — 마지막으로 가져온 수치. 🔴 DB 만 읽는다(유튜브를 부르지 않는다) — 보기 전용도 연다.

    성과 엔드포인트는 이것 하나다 — 우리 시청자 퍼널(`/insights`)은 2026-11-30 에 걷어냈다.
    """
    with connect() as conn:
        if conn.execute("select 1 from sources where id = %s", (source_id,)).fetchone() is None:
            raise HTTPException(404, "source not found")
        return youtube_stats.view(conn, source_id)


@router.post("/sources/{source_id}/youtube/stats")
def youtube_stats_refresh(source_id: int) -> dict:
    """**[성과 가져오기]** — 이 원본에서 올린 숏폼의 성과를 유튜브에서 다시 읽는다. 잡이다.

    연결 · 분석 권한 · 올린 숏폼이 있는지는 큐에 넣기 **전에** 본다. Cloud 콘솔에서 Analytics API 를 켰는지는
    여기서 알 수 없다 — 잡의 첫 호출이 403 으로 알려 주고, 그 할 일이 잡 오류로 보인다.
    """
    with connect() as conn:
        if conn.execute("select 1 from sources where id = %s", (source_id,)).fetchone() is None:
            raise HTTPException(404, "source not found")
        try:
            youtube_stats.check_ready(conn, deps.cfg, source_id)
        except youtube_stats.StatsError as exc:
            raise HTTPException(409, str(exc)) from exc

    def work() -> dict:
        with connect() as conn:
            return youtube_stats.refresh(conn, deps.cfg, source_id)

    return submit("analytics", f"source {source_id}", work)
