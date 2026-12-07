"""Raw document endpoints (Phase 8 stage 4, ADR-018).

    GET    /runs/{id}/raw-document        VIEWER+   metadata only
    GET    /raw-documents/{id}/download   ANALYST+  bytes, streamed through the API
    DELETE /raw-documents/{id}            MANAGER+, CSRF

No presigned URLs: the bytes always pass through the API so every read is
authorized, hash-verified and audited. A raw body is untrusted content, so
it is always served as an opaque attachment. Storage failures answer with
a fixed message; endpoints, keys and provider errors are never returned.
Anything the caller cannot see is a 404, never a 403 (ADR-004).
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_user,
    require_csrf,
    require_raw_document_role,
    require_run,
)
from app.core.database import get_db
from app.core.storage import get_object_store
from app.models.organization_member import OrgRole
from app.models.raw_document import RawDocument
from app.models.scrape_run import ScrapeRun
from app.models.user import User
from app.schemas.raw_document import RawDocumentResponse
from app.services import raw_document_service as svc
from app.services.audit_service import record_audit_event
from packages.storage import ObjectStore

runs_raw_router = APIRouter(prefix="/runs/{run_id}", tags=["raw-documents"])
router = APIRouter(prefix="/raw-documents", tags=["raw-documents"])


def _to_response(d: RawDocument) -> RawDocumentResponse:
    return RawDocumentResponse(
        id=str(d.id),
        scrape_run_id=str(d.scrape_run_id),
        status=d.status,
        content_hash=d.content_hash,
        content_length=d.content_length,
        content_type=d.content_type,
        storage_provider=d.storage_provider,
        created_at=d.created_at,
        stored_at=d.stored_at,
        retention_until=d.retention_until,
        deleted_at=d.deleted_at,
    )


async def _audit(
    db: AsyncSession, request: Request, *, action: str, user: User, doc: RawDocument
) -> None:
    # Ids and numbers only: never the object key, bucket or any content.
    await record_audit_event(
        db,
        action=action,
        user_id=user.id,
        organization_id=doc.organization_id,
        resource_type="raw_document",
        resource_id=str(doc.id),
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        metadata={"scrape_run_id": str(doc.scrape_run_id), "content_length": doc.content_length},
    )


def _unavailable() -> HTTPException:
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Object storage is unavailable")


@runs_raw_router.get("/raw-document", response_model=RawDocumentResponse)
async def get_run_raw_document_endpoint(
    run: ScrapeRun = Depends(require_run),
    db: AsyncSession = Depends(get_db),
) -> RawDocumentResponse:
    doc = await svc.get_for_run(db, organization_id=run.organization_id, run_id=run.id)
    if doc is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Raw document not found")
    return _to_response(doc)


@router.get("/{document_id}/download")
async def download_raw_document_endpoint(
    request: Request,
    doc: RawDocument = Depends(require_raw_document_role(OrgRole.ANALYST.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    store: ObjectStore | None = Depends(get_object_store),
) -> Response:
    try:
        body = await svc.read_bytes(db, doc, store)
    except svc.DocumentNotReady as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Raw document is not stored yet") from exc
    except svc.DocumentGone as exc:
        await db.commit()  # persists a freshly detected MISSING
        raise HTTPException(status.HTTP_410_GONE, "Raw document is no longer available") from exc
    except svc.IntegrityFailure as exc:
        await _audit(
            db, request, action="RAW_DOCUMENT_INTEGRITY_FAILED", user=current_user, doc=doc
        )
        await db.commit()
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "Stored document failed integrity verification"
        ) from exc
    except (svc.StorageNotConfigured, svc.StorageFailure) as exc:
        raise _unavailable() from exc

    await _audit(db, request, action="RAW_DOCUMENT_DOWNLOADED", user=current_user, doc=doc)
    await db.commit()
    return Response(
        content=body,
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f'attachment; filename="raw-{doc.scrape_run_id}.bin"',
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, no-store",
            "X-Content-SHA256": doc.content_hash,
        },
    )


@router.delete(
    "/{document_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_raw_document_endpoint(
    request: Request,
    doc: RawDocument = Depends(require_raw_document_role(OrgRole.MANAGER.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    store: ObjectStore | None = Depends(get_object_store),
) -> None:
    doc_id = doc.id
    try:
        started = await svc.begin_delete(db, doc_id, store)
        if not started:
            return  # already DELETED: idempotent
        assert store is not None  # begin_delete raised otherwise
        wrote = await svc.finish_delete(db, doc_id, store)
    except svc.DocumentNotReady as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Raw document is not stored yet") from exc
    except (svc.StorageNotConfigured, svc.StorageFailure) as exc:
        raise _unavailable() from exc
    if wrote:
        deleted = await svc.lock(db, doc_id)
        await _audit(db, request, action="RAW_DOCUMENT_DELETED", user=current_user, doc=deleted)
    await db.commit()
