"""Composer Drafts debounced autosave and safe resume endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from oms.auth import AuthContext, assert_owned, get_db, require_user
from oms.models import ComposerDraft, Workspace, utcnow
from oms.schemas import ComposerDraftOut, ComposerDraftPayload, ComposerDraftPut
from oms.security import sanitize_untrusted_text

router = APIRouter(tags=["drafts"])


async def _get_draft(workspace_id: str, ctx: AuthContext, db: AsyncSession) -> ComposerDraftOut:
    assert_owned(await db.get(Workspace, workspace_id), ctx.user, "Workspace")
    stmt = select(ComposerDraft).where(
        ComposerDraft.owner_user_id == ctx.user.id,
        ComposerDraft.workspace_id == workspace_id,
    )
    draft = (await db.execute(stmt)).scalar_one_or_none()
    if draft is None:
        return ComposerDraftOut(
            workspace_id=workspace_id,
            mode="simple",
            payload=ComposerDraftPayload().model_dump(),
            updated_at=None,
        )
    return ComposerDraftOut(
        workspace_id=workspace_id,
        mode=draft.mode,
        payload=draft.payload_json,
        updated_at=draft.updated_at,
    )


async def _put_draft(
    workspace_id: str,
    body: ComposerDraftPut,
    ctx: AuthContext,
    db: AsyncSession,
) -> ComposerDraftOut:
    assert_owned(await db.get(Workspace, workspace_id), ctx.user, "Workspace")
    stmt = select(ComposerDraft).where(
        ComposerDraft.owner_user_id == ctx.user.id,
        ComposerDraft.workspace_id == workspace_id,
    )
    draft = (await db.execute(stmt)).scalar_one_or_none()
    now = utcnow()
    data = body.payload.model_dump()
    data["caption"] = sanitize_untrusted_text(str(data.get("caption") or ""), 1000)
    data["lyrics"] = sanitize_untrusted_text(str(data.get("lyrics") or ""), 8000)
    data["style_prompt"] = sanitize_untrusted_text(str(data.get("style_prompt") or ""), 1000)
    data["exclude_styles"] = sanitize_untrusted_text(str(data.get("exclude_styles") or ""), 1000)

    if draft is None:
        draft = ComposerDraft(
            owner_user_id=ctx.user.id,
            workspace_id=workspace_id,
            mode=body.mode,
            payload_json=data,
            updated_at=now,
        )
        db.add(draft)
    else:
        draft.mode = body.mode
        draft.payload_json = data
        draft.updated_at = now
    await db.commit()
    await db.refresh(draft)
    return ComposerDraftOut(
        workspace_id=workspace_id,
        mode=draft.mode,
        payload=draft.payload_json,
        updated_at=draft.updated_at,
    )


@router.get("/api/workspaces/{workspace_id}/draft", response_model=ComposerDraftOut)
async def get_workspace_draft(
    workspace_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> ComposerDraftOut:
    return await _get_draft(workspace_id, ctx, db)


@router.put("/api/workspaces/{workspace_id}/draft", response_model=ComposerDraftOut)
async def put_workspace_draft(
    workspace_id: str,
    body: ComposerDraftPut,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> ComposerDraftOut:
    return await _put_draft(workspace_id, body, ctx, db)


@router.get("/api/drafts/{workspace_id}", response_model=ComposerDraftOut)
async def get_draft_alias(
    workspace_id: str,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> ComposerDraftOut:
    return await _get_draft(workspace_id, ctx, db)


@router.put("/api/drafts/{workspace_id}", response_model=ComposerDraftOut)
async def put_draft_alias(
    workspace_id: str,
    body: ComposerDraftPut,
    ctx: AuthContext = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> ComposerDraftOut:
    return await _put_draft(workspace_id, body, ctx, db)
