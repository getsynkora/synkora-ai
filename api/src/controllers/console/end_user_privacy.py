"""Data requests for the end users of a workspace's widgets and bots.

An end user (the person chatting) asks the business that runs the chat, not this platform. These
endpoints let that business answer:

Article 15 — access:   POST /console/api/end-users/export-data
Article 17 — erasure:  POST /console/api/end-users/erase-data

Workspace admins only. Both are recorded in the activity log.
"""

import hashlib
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from src.core.database import get_async_db
from src.middleware.auth_middleware import get_current_account, get_current_tenant_id, require_role
from src.models.tenant import Account, AccountRole
from src.services.activity.activity_log_service import ActivityLogService
from src.services.privacy.end_user_data import (
    AmbiguousEndUser,
    EndUser,
    StoredFilesNotErased,
    erase_end_user_data,
    export_end_user_data,
)

logger = logging.getLogger(__name__)

router = APIRouter()


class EndUserRef(BaseModel):
    """The end user as the workspace's own system knows them: their ID, their phone number, or both.

    A WhatsApp user who never linked an account is known by phone number only.
    """

    external_user_id: str | None = Field(None, min_length=1, max_length=255)
    # Needed when the same user ID exists under more than one organization of the workspace.
    external_org_id: str | None = Field(None, min_length=1, max_length=255)
    phone: str | None = Field(None, min_length=5, max_length=50)

    @model_validator(mode="after")
    def _names_someone(self) -> "EndUserRef":
        if not self.external_user_id and not self.phone:
            raise ValueError("Send external_user_id, phone, or both.")
        return self

    def end_user(self) -> EndUser:
        return EndUser(external_user_id=self.external_user_id, external_org_id=self.external_org_id, phone=self.phone)

    def reference(self) -> str:
        # The audit trail shows that a request was handled without keeping the person's identifier.
        return hashlib.sha256(f"{self.external_user_id or ''}|{self.phone or ''}".encode()).hexdigest()[:16]


class EndUserErasure(EndUserRef):
    # Erasure cannot be undone: the caller states it, as on a delete confirmation.
    confirm: bool = False


class EndUserErasureResult(BaseModel):
    conversations_erased: int
    messages_erased: int
    files_erased: int


def _ambiguous(exc: AmbiguousEndUser) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "organization_required",
            "message": (
                f"This user ID exists under {exc.organization_count} organizations. "
                "Send external_org_id to name the one you mean."
            ),
        },
    )


@router.post(
    "/export-data",
    dependencies=[Depends(require_role(AccountRole.ADMIN))],
    summary="Export one end user's chat data (GDPR Article 15)",
)
async def export_end_user(
    body: EndUserRef,
    current_account: Account = Depends(get_current_account),
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
) -> dict[str, Any]:
    try:
        export = await export_end_user_data(db, tenant_id, body.end_user())
    except AmbiguousEndUser as exc:
        raise _ambiguous(exc) from exc

    await ActivityLogService(db).log_activity(
        tenant_id=tenant_id,
        account_id=current_account.id,
        action="end_user_data_exported",
        resource_type="end_user",
        details={
            "user_reference": body.reference(),
            "conversations": len(export["conversations"]),
            "truncated": export["truncated"],
        },
    )
    return export


@router.post(
    "/erase-data",
    dependencies=[Depends(require_role(AccountRole.ADMIN))],
    summary="Erase one end user's chat data (GDPR Article 17)",
)
async def erase_end_user(
    body: EndUserErasure,
    current_account: Account = Depends(get_current_account),
    tenant_id: uuid.UUID = Depends(get_current_tenant_id),
    db: AsyncSession = Depends(get_async_db),
) -> EndUserErasureResult:
    if not body.confirm:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Erasure cannot be undone. Send confirm: true to go ahead.",
        )
    try:
        erased = await erase_end_user_data(db, tenant_id, body.end_user())
    except AmbiguousEndUser as exc:
        raise _ambiguous(exc) from exc
    except StoredFilesNotErased as exc:
        await db.rollback()
        logger.error("End-user erasure stopped: stored files could not be deleted (tenant=%s)", tenant_id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The user's uploaded files could not be deleted, so nothing was erased. Try again.",
        ) from exc

    # One commit for the erasure and its audit entry: data is never erased without the record.
    await ActivityLogService(db).log_activity(
        tenant_id=tenant_id,
        account_id=current_account.id,
        action="end_user_data_erased",
        resource_type="end_user",
        details={
            "user_reference": body.reference(),
            "conversations": erased.conversations,
            "messages": erased.messages,
            "files": erased.files,
        },
        commit=True,
    )

    # Cached copies of the erased conversations (history, summary) go too.
    from src.services.cache.conversation_cache_service import get_conversation_cache

    cache = get_conversation_cache()
    for conversation_id in erased.conversation_ids:
        await cache.invalidate(str(conversation_id))

    logger.info(
        "End-user erasure: tenant=%s conversations=%d messages=%d files=%d",
        tenant_id,
        erased.conversations,
        erased.messages,
        erased.files,
    )
    return EndUserErasureResult(
        conversations_erased=erased.conversations, messages_erased=erased.messages, files_erased=erased.files
    )
