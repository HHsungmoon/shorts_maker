"""워크스페이스 관리 API — `/api/w/{workspace_id}/admin/**`. **owner 만.**

🔴 이 라우터는 워크스페이스 라우터(`studio.py`)의 **하위 라우터**다. `studio.py` 가 `router.include_router(...)` 로
붙이고, 그때 `/api/w/{workspace_id}` 접두사와 `require_member` 가 함께 붙는다. 여기에는 그 위에 얹을 것만 적는다 —
`/admin` 과 `require_owner`. 의존성은 부모 것 다음에 돌아서, 비멤버는 404 로 먼저 끝나고 멤버인데 owner 가 아니면 403 이다.

🔴 owner 전용인지를 엔드포인트마다 적지 않는다. 여기 등록하면 owner 전용이다 — 라우터 레벨 인증과 같은 이유다.
읽기(GET)도 owner 만이다: 멤버 목록에는 **이메일**이 들어 있다. viewer(둘러보기 계정 포함)가 읽는 응답에는
남의 이메일이 없어야 한다(`tests/http/test_isolation.py`).

담는 것: 이름 · 멤버(역할 바꾸기 · 내보내기) · 초대(만들기 · 목록 · 거두기) · 유튜브 채널 연결과 해제.
도메인 로직은 `accounts/` 에 있다 — 마지막 owner 를 지키는 것도 거기다.
"""

import uuid
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import accounts
from ..accounts import invites, workspaces
from . import deps, youtube
from .deps import connect, require_owner

router = APIRouter(prefix="/admin", dependencies=[Depends(require_owner)])

# 채널 연결(동의 화면 주소) · 연결 끊기. 유튜브의 일이라 코드는 `http/youtube.py` 에 있고, owner 전용이라 여기 붙는다.
router.include_router(youtube.owner_router)


def _uuid(value: str, what: str) -> str:
    """경로의 id 가 uuid 꼴인가. 아니면 404 — 꼴이 틀린 id 는 없는 id 다(Postgres 의 형 변환 오류를 500 으로 내지 않는다)."""
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise HTTPException(404, f"{what} 없습니다") from exc


class WorkspaceIn(BaseModel):
    name: str = Field(max_length=200)


class RoleIn(BaseModel):
    role: Literal["owner", "editor", "viewer"]


class InviteIn(BaseModel):
    role: Literal["editor", "viewer"]
    days: int = Field(default=invites.DEFAULT_DAYS, ge=1, le=invites.MAX_DAYS)


# ---------------------------------------------------------------- 워크스페이스

@router.patch("/workspace")
def rename_workspace(body: WorkspaceIn, request: Request) -> dict:
    with connect() as conn:
        try:
            return workspaces.rename(conn, deps.principal(request).workspace_id, body.name)
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc


# ---------------------------------------------------------------- 멤버

@router.get("/members")
def list_members(request: Request) -> list[dict]:
    """멤버와 역할. 🔴 이메일이 실린다 — 이 응답이 owner 전용인 이유다."""
    with connect() as conn:
        return workspaces.members(conn, deps.principal(request).workspace_id)


@router.patch("/members/{user_id}")
def set_member_role(user_id: str, body: RoleIn, request: Request) -> dict:
    """역할을 바꾼다. 자기 자신도 바꿀 수 있다 — 마지막 owner 가 아니면."""
    with connect() as conn:
        try:
            workspaces.set_role(conn, deps.principal(request).workspace_id, _uuid(user_id, "멤버가"), body.role)
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
    return {"ok": True}


@router.delete("/members/{user_id}")
def remove_member(user_id: str, request: Request) -> dict:
    """내보낸다. 계정은 남고 소속만 사라진다 — 그 사람의 다음 요청부터 이 워크스페이스는 404 다."""
    with connect() as conn:
        try:
            workspaces.remove_member(conn, deps.principal(request).workspace_id, _uuid(user_id, "멤버가"))
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
    return {"ok": True}


# ---------------------------------------------------------------- 초대

@router.get("/invites")
def list_invites(request: Request) -> list[dict]:
    """만든 초대들. 🔴 토큰은 없다 — 만든 순간의 응답에만 있었다."""
    with connect() as conn:
        return invites.list_for(conn, deps.principal(request).workspace_id)


@router.post("/invites")
def create_invite(body: InviteIn, request: Request) -> dict:
    """초대를 만든다. 응답의 `token` 을 화면이 `/studio/invite#<token>` 으로 엮어 보여 준다 — **이번 한 번뿐이다.**"""
    who = deps.principal(request)
    with connect() as conn:
        try:
            return invites.create(conn, who.workspace_id, body.role, who.user_id, body.days)
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc


@router.delete("/invites/{invite_id}")
def revoke_invite(invite_id: str, request: Request) -> dict:
    with connect() as conn:
        try:
            invites.revoke(conn, deps.principal(request).workspace_id, _uuid(invite_id, "초대가"))
        except accounts.AccountError as exc:
            raise deps.account_error(exc) from exc
    return {"ok": True}
