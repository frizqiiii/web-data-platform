"""Import every model here so Alembic's `target_metadata = Base.metadata`
(see migrations/env.py) sees the full schema for autogenerate."""

from app.models.audit_log import AuditLog
from app.models.base import Base
from app.models.dataset import Dataset
from app.models.dead_letter import DeadLetter
from app.models.extracted_record import ExtractedRecord
from app.models.job import Job
from app.models.organization import Organization
from app.models.organization_member import OrganizationMember
from app.models.project import Project
from app.models.raw_document import RawDocument
from app.models.record_validation_failure import RecordValidationFailure
from app.models.run_extraction import RunExtraction
from app.models.schedule import Schedule
from app.models.scrape_run import ScrapeRun
from app.models.scraper import Scraper
from app.models.target import Target
from app.models.user import User

__all__ = [
    "Base",
    "User",
    "Organization",
    "OrganizationMember",
    "AuditLog",
    "Project",
    "Scraper",
    "Target",
    "Job",
    "ScrapeRun",
    "DeadLetter",
    "Schedule",
    "Dataset",
    "ExtractedRecord",
    "RecordValidationFailure",
    "RunExtraction",
    "RawDocument",
]
