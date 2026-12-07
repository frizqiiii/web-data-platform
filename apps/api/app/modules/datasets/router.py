"""Dataset endpoints (Phase 7 stage 5, ADR-016).

    POST   /projects/{id}/datasets            MANAGER+, CSRF
    GET    /projects/{id}/datasets            VIEWER+
    GET    /datasets/{id}                     VIEWER+
    PATCH  /datasets/{id}                     MANAGER+, CSRF
    DELETE /datasets/{id}                     MANAGER+, CSRF
    GET    /datasets/{id}/records             VIEWER+  (latest per key; ?all_versions=true)
    GET    /runs/{id}/extraction              VIEWER+
    GET    /runs/{id}/validation-failures     VIEWER+

Data is read-only over the API: records are written only by the worker.
Anything the caller cannot see is a 404, never a 403 (ADR-004).
"""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_current_user,
    require_csrf,
    require_dataset,
    require_dataset_role,
    require_project_role,
    require_run,
)
from app.core.database import get_db
from app.models.dataset import Dataset
from app.models.extracted_record import ExtractedRecord
from app.models.organization_member import OrgRole
from app.models.project import Project
from app.models.record_validation_failure import RecordValidationFailure
from app.models.run_extraction import RunExtraction
from app.models.scrape_run import ScrapeRun
from app.models.user import User
from app.schemas.dataset import (
    DatasetCreate,
    DatasetResponse,
    DatasetUpdate,
    RecordResponse,
    RunExtractionResponse,
    ValidationFailureResponse,
)
from app.services import dataset_service as svc
from app.services.audit_service import record_audit_event
from app.services.execution_history_service import MAX_LIST_LIMIT

project_datasets_router = APIRouter(prefix="/projects/{project_id}/datasets", tags=["datasets"])
router = APIRouter(prefix="/datasets", tags=["datasets"])
runs_extraction_router = APIRouter(prefix="/runs/{run_id}", tags=["datasets"])

Limit = Annotated[int, Query(ge=1, le=MAX_LIST_LIMIT)]
Offset = Annotated[int, Query(ge=0)]


def _to_response(d: Dataset) -> DatasetResponse:
    return DatasetResponse(
        id=str(d.id),
        organization_id=str(d.organization_id),
        project_id=str(d.project_id),
        name=d.name,
        slug=d.slug,
        description=d.description,
        schema_definition=d.schema_definition,
        schema_version=d.schema_version,
        version_keep_last=d.version_keep_last,
        version_max_age_days=d.version_max_age_days,
        created_at=d.created_at,
        updated_at=d.updated_at,
    )


def _record(r: ExtractedRecord) -> RecordResponse:
    return RecordResponse(
        id=str(r.id),
        record_key=r.record_key,
        version=r.version,
        data=r.data,
        content_hash=r.content_hash,
        schema_version=r.schema_version,
        scraper_version=r.scraper_version,
        scrape_run_id=str(r.scrape_run_id) if r.scrape_run_id else None,
        scraper_id=str(r.scraper_id) if r.scraper_id else None,
        target_id=str(r.target_id) if r.target_id else None,
        source_url=r.source_url,
        source_content_hash=r.source_content_hash,
        extracted_at=r.extracted_at,
    )


def _extraction(e: RunExtraction) -> RunExtractionResponse:
    return RunExtractionResponse(
        scrape_run_id=str(e.scrape_run_id),
        dataset_id=str(e.dataset_id),
        schema_version=e.schema_version,
        records_found=e.records_found,
        records_invalid=e.records_invalid,
        records_duplicate=e.records_duplicate,
        records_unchanged=e.records_unchanged,
        records_created=e.records_created,
        records_updated=e.records_updated,
        failures_truncated=e.failures_truncated,
        source_content_hash=e.source_content_hash,
        source_content_length=e.source_content_length,
        created_at=e.created_at,
    )


def _failure(f: RecordValidationFailure) -> ValidationFailureResponse:
    return ValidationFailureResponse(
        id=str(f.id),
        dataset_id=str(f.dataset_id),
        scrape_run_id=str(f.scrape_run_id),
        schema_version=f.schema_version,
        record_index=f.record_index,
        errors=f.errors,
        created_at=f.created_at,
    )


async def _audit(
    db: AsyncSession,
    request: Request,
    *,
    action: str,
    user: User,
    dataset: Dataset,
    extra: dict | None = None,
) -> None:
    # Metadata is names/ids/numbers only: never schema contents or values.
    await record_audit_event(
        db,
        action=action,
        user_id=user.id,
        organization_id=dataset.organization_id,
        resource_type="dataset",
        resource_id=str(dataset.id),
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
        metadata={
            "project_id": str(dataset.project_id),
            "slug": dataset.slug,
            "schema_version": dataset.schema_version,
            **(extra or {}),
        },
    )


@project_datasets_router.post(
    "",
    response_model=DatasetResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(require_csrf)],
)
async def create_dataset_endpoint(
    payload: DatasetCreate,
    request: Request,
    project: Project = Depends(require_project_role(OrgRole.MANAGER.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DatasetResponse:
    try:
        dataset = await svc.create_dataset(
            db,
            organization_id=project.organization_id,
            project_id=project.id,
            created_by=current_user.id,
            name=payload.name,
            slug=payload.slug,
            description=payload.description,
            schema_definition=payload.schema_definition,
        )
    except svc.InvalidSchemaDefinition as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.as_detail()) from exc
    except svc.SlugAlreadyTaken as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Slug already taken") from exc
    except svc.DatasetLimitReached as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "Dataset limit reached") from exc

    await _audit(db, request, action="DATASET_CREATED", user=current_user, dataset=dataset)
    body = _to_response(dataset)
    await db.commit()
    return body


@project_datasets_router.get("", response_model=list[DatasetResponse])
async def list_datasets_endpoint(
    limit: Limit = 50,
    offset: Offset = 0,
    project: Project = Depends(require_project_role(OrgRole.VIEWER.value)),
    db: AsyncSession = Depends(get_db),
) -> list[DatasetResponse]:
    rows = await svc.list_datasets(
        db,
        organization_id=project.organization_id,
        project_id=project.id,
        limit=limit,
        offset=offset,
    )
    return [_to_response(d) for d in rows]


@router.get("/{dataset_id}", response_model=DatasetResponse)
async def get_dataset_endpoint(dataset: Dataset = Depends(require_dataset)) -> DatasetResponse:
    return _to_response(dataset)


@router.patch(
    "/{dataset_id}",
    response_model=DatasetResponse,
    dependencies=[Depends(require_csrf)],
)
async def update_dataset_endpoint(
    payload: DatasetUpdate,
    request: Request,
    dataset: Dataset = Depends(require_dataset_role(OrgRole.MANAGER.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> DatasetResponse:
    try:
        changed = await svc.apply_update(
            db,
            dataset,
            name=payload.name,
            description=payload.description,
            schema_definition=payload.schema_definition,
            version_keep_last=(
                payload.version_keep_last
                if "version_keep_last" in payload.model_fields_set
                else svc.UNSET
            ),
            version_max_age_days=(
                payload.version_max_age_days
                if "version_max_age_days" in payload.model_fields_set
                else svc.UNSET
            ),
        )
    except svc.InvalidSchemaDefinition as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, exc.as_detail()) from exc
    except svc.KeyFieldsLocked as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "key_fields cannot change once records exist"
        ) from exc
    except svc.SchemaBreaksScrapers as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "Schema change would invalidate scraper extraction rules",
                "scraper_ids": [str(i) for i in exc.scraper_ids],
            },
        ) from exc

    if changed:
        await _audit(
            db,
            request,
            action="DATASET_UPDATED",
            user=current_user,
            dataset=dataset,
            extra={"changed": changed},
        )
    body = _to_response(dataset)
    await db.commit()
    return body


@router.delete(
    "/{dataset_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_csrf)],
)
async def delete_dataset_endpoint(
    request: Request,
    dataset: Dataset = Depends(require_dataset_role(OrgRole.MANAGER.value)),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    try:
        await svc.check_deletable(db, dataset)
    except svc.DatasetInUse as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {
                "message": "Dataset is in use",
                "has_records": exc.has_records,
                "scraper_ids": [str(i) for i in exc.scraper_ids],
            },
        ) from exc
    await _audit(db, request, action="DATASET_DELETED", user=current_user, dataset=dataset)
    await db.delete(dataset)
    await db.commit()


@router.get("/{dataset_id}/records", response_model=list[RecordResponse])
async def list_records_endpoint(
    key: Annotated[str | None, Query(min_length=1, max_length=512)] = None,
    all_versions: bool = False,
    limit: Limit = 50,
    offset: Offset = 0,
    dataset: Dataset = Depends(require_dataset),
    db: AsyncSession = Depends(get_db),
) -> list[RecordResponse]:
    rows = await svc.list_records(
        db, dataset, key=key, all_versions=all_versions, limit=limit, offset=offset
    )
    return [_record(r) for r in rows]


@runs_extraction_router.get("/extraction", response_model=RunExtractionResponse)
async def get_run_extraction_endpoint(
    run: ScrapeRun = Depends(require_run),
    db: AsyncSession = Depends(get_db),
) -> RunExtractionResponse:
    row = await svc.get_run_extraction(db, organization_id=run.organization_id, run_id=run.id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No extraction for this run")
    return _extraction(row)


@runs_extraction_router.get("/validation-failures", response_model=list[ValidationFailureResponse])
async def list_run_failures_endpoint(
    limit: Limit = 50,
    offset: Offset = 0,
    run: ScrapeRun = Depends(require_run),
    db: AsyncSession = Depends(get_db),
) -> list[ValidationFailureResponse]:
    rows = await svc.list_failures(
        db, organization_id=run.organization_id, run_id=run.id, limit=limit, offset=offset
    )
    return [_failure(f) for f in rows]
