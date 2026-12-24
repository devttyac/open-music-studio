"""Workspace CRUD routes scoped strictly to the authenticated user."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.auth import AuthContext, assert_owned, get_db, require_user
from oms.models import Workspace
from oms.schemas import WorkspaceCreate, WorkspaceOut, WorkspaceUpdate
from oms.security import sanitize_untrusted_text

router = APIRouter(prefix="/api/workspaces", tags=["workspaces"])


@router.get("", response_model=list[WorkspaceOut])
async def list_workspaces(
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> list[WorkspaceOut]:
    stmt = (
        select(Workspace)
        .where(Workspace.owner_user_id == ctx.user.id)
        .order_by(Workspace.is_default.desc(), Workspace.created_at.asc())
    )
    rows = (await db.execute(stmt)).scalars().all()
    return [WorkspaceOut.model_validate(r) for r in rows]


@router.post("", response_model=WorkspaceOut, status_code=status.HTTP_201_CREATED)
async def create_workspace(
    payload: WorkspaceCreate,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> WorkspaceOut:
    safe_name = sanitize_untrusted_text(payload.name, 120) or "Untitled Workspace"
    safe_desc = sanitize_untrusted_text(payload.description, 1000) if payload.description else None
    ws = Workspace(
        owner_user_id=ctx.user.id,
        name=safe_name,
        description=safe_desc,
        is_default=False,
    )
    db.add(ws)
    await db.commit()
    await db.refresh(ws)
    return WorkspaceOut.model_validate(ws)


@router.patch("/{workspace_id}", response_model=WorkspaceOut)
async def update_workspace(
    workspace_id: str,
    payload: WorkspaceUpdate,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> WorkspaceOut:
    ws = assert_owned(await db.get(Workspace, workspace_id), ctx.user, "Workspace")
    if payload.name is not None:
        ws.name = sanitize_untrusted_text(payload.name, 120) or ws.name
    if payload.description is not None:
        ws.description = sanitize_untrusted_text(payload.description, 1000)
    await db.commit()
    await db.refresh(ws)
    return WorkspaceOut.model_validate(ws)


@router.delete("/{workspace_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_workspace(
    workspace_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    ws = assert_owned(await db.get(Workspace, workspace_id), ctx.user, "Workspace")
    if ws.is_default:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot delete the default workspace",
        )
    await db.delete(ws)
    await db.commit()
