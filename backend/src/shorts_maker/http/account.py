"""계정 API — `/api/me/**` 와 `/api/youtube/callback`. **로그인 필요.**

워크스페이스 **밖**의 일이다: 내가 속한 곳 · 새 워크스페이스 만들기 · 초대 수락 · 이름과 비밀번호 · 로그인된 기기 ·
워크스페이스에서 나가기. 이 요청들에는 워크스페이스가 없다 — 연결이 워크스페이스 테이블에서 0행만 본다(db/store.py).

🔴 조건은 **라우터 레벨**이다(`require_user`). 여기 등록하면 로그인이 필요하고, 둘러보기 계정은 읽기 메서드만 통과한다
(`deps._identify`) — 그래서 워크스페이스 만들기 · 초대 수락 · 비밀번호 변경 · 모든 기기 로그아웃이 따로 적지 않아도 막힌다.

🔴 나가기가 워크스페이스 라우터가 아니라 여기 있는 이유: 그쪽은 viewer 의 행동을 메서드로 막는다. viewer 도 나갈 수는
있어야 하는데, 나가기는 그 워크스페이스의 데이터가 아니라 **내 소속**을 고치는 일이다.

유튜브 콜백이 여기 붙는 이유는 `http/youtube.py` 머리 주석 — 주소가 Cloud 콘솔 값과 같아야 한다.
"""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import accounts
from ..accounts import invites, sessions, users, workspaces
from . import deps, youtube
from .deps import connect, require_user

router = APIRouter(prefix="/api", dependencies=[Depends(require_user)])
router.include_router(youtube.account_router)  # GET /api/youtube/callback


class NameIn(BaseModel):
    name: str = Field(max_length=200)


class PasswordIn(BaseModel):
    current: str = Field(max_length=1000)
    new: str = Field(max_length=1000)


class InviteTokenIn(BaseModel):
    token: str = Field(max_length=200)


def _uuid(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise HTTPException(404, "not found") from exc


# ---------------------------------------------------------------- 내 계정

@router.patch("/me")
def rename_me(body: NameIn, request: Request) -> dict:
    with connect() as conn:
        try:
            user = users.rename(conn, deps.principal(request).user_id, body.name)
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
    return {"id": user["id"], "name": user["name"], "email": user["email"], "guest": user["guest"]}


@router.post("/me/password")
def change_password(body: PasswordIn, request: Request) -> dict:
    """비밀번호를 바꾼다. 지금 비밀번호를 한 번 더 받고, **다른 기기의 세션을 끊는다** — 이 기기는 남는다."""
    who = deps.principal(request)
    with connect() as conn:
        try:
            users.change_password(conn, who.user_id, body.current, body.new)
        except users.BadCredentials as exc:
            # 🔴 401 이 아니다. 화면은 401 을 "세션이 끝났다 — 로그인 화면으로" 로 읽는다. 로그인은 돼 있다.
            raise HTTPException(403, str(exc)) from exc
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
        ended = sessions.revoke_all(conn, who.user_id, keep=who.session_id)
    return {"ok": True, "endedSessions": ended}


# ---------------------------------------------------------------- 로그인된 기기

@router.get("/me/sessions")
def list_sessions(request: Request) -> list[dict]:
    """이 계정의 살아 있는 세션. 지금 쓰는 것에 `current` 가 붙는다.

    🔴 둘러보기 계정은 **자기 세션 하나만** 본다. 그 계정의 세션은 서로 모르는 방문자들의 것이다 — 목록을 주면
    지금 몇 명이 언제부터 둘러보고 있는지가 방문자에게 보인다.
    """
    who = deps.principal(request)
    with connect() as conn:
        found = sessions.list_for(conn, who.user_id)
    return [
        {**row, "current": row["id"] == who.session_id}
        for row in found if not who.guest or row["id"] == who.session_id
    ]


@router.delete("/me/sessions/{session_id}")
def end_session(session_id: str, request: Request) -> dict:
    """세션 하나를 끊는다(다른 기기에서 로그아웃). 남의 세션 id 는 404 다 — 내 계정의 것만 찾는다."""
    with connect() as conn:
        if not sessions.revoke(conn, deps.principal(request).user_id, _uuid(session_id)):
            raise HTTPException(404, "not found")
    return {"ok": True}


@router.delete("/me/sessions")
def end_other_sessions(request: Request) -> dict:
    """이 기기만 남기고 전부 끊는다."""
    who = deps.principal(request)
    with connect() as conn:
        return {"ok": True, "endedSessions": sessions.revoke_all(conn, who.user_id, keep=who.session_id)}


# ---------------------------------------------------------------- 내 워크스페이스

@router.get("/me/workspaces")
def my_workspaces(request: Request) -> list[dict]:
    with connect() as conn:
        return workspaces.of_user(conn, deps.principal(request).user_id)


@router.post("/me/workspaces")
def create_workspace(body: NameIn, request: Request) -> dict:
    """워크스페이스를 하나 더 만든다. 만든 사람이 owner 다. 한 사람이 만들 수 있는 개수에 상한이 있다."""
    with connect() as conn:
        try:
            return workspaces.create(conn, body.name, deps.principal(request).user_id)
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc


@router.delete("/me/workspaces/{workspace_id}")
def leave_workspace(workspace_id: str, request: Request) -> dict:
    """나간다. 마지막 owner 는 나갈 수 없다(409). 멤버가 아닌 워크스페이스는 404 다 — 있는지도 알리지 않는다."""
    with connect() as conn:
        try:
            workspaces.remove_member(conn, _uuid(workspace_id), deps.principal(request).user_id)
        except accounts.Missing as exc:
            raise HTTPException(404, "not found") from exc
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
    return {"ok": True}


@router.post("/me/invites/accept")
def accept_invite(body: InviteTokenIn, request: Request) -> dict:
    """초대 링크를 수락한다. 들어간 워크스페이스를 돌려준다 — 화면이 그리로 간다.

    🔴 토큰은 **본문**으로 받는다. 경로나 쿼리에 실으면 접근 로그에 남는다.
    """
    with connect() as conn:
        try:
            return invites.accept(conn, body.token, deps.principal(request).user_id)
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
