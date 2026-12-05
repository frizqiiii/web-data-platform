"""Error types and stable machine-readable codes (ADR-016).

Codes never embed extracted values: they end up in
`record_validation_failures` and API responses, and scraped content may be
sensitive. A failure is identified by a field path and a code only.
"""

from __future__ import annotations

from dataclasses import dataclass

# Field-level validation codes (record_validation_failures.errors[].code)
REQUIRED = "required"
INVALID_TYPE = "invalid_type"
INVALID_FORMAT = "invalid_format"
OUT_OF_RANGE = "out_of_range"
TOO_LONG = "too_long"
NOT_IN_ENUM = "not_in_enum"
# Record-level codes (path is "$")
KEY_TOO_LONG = "key_too_long"
DUPLICATE_KEY_CONFLICT = "duplicate_key_conflict"

# Run-level parse failure codes (ParseError.code)
DOCUMENT_TOO_LARGE = "document_too_large"
TOO_MANY_RECORDS = "too_many_records"
MALFORMED_DOCUMENT = "malformed_document"
RECORDS_NOT_FOUND = "records_not_found"
PARSE_TIMEOUT = "parse_timeout"


@dataclass(frozen=True, slots=True)
class FieldError:
    path: str
    code: str

    def as_dict(self) -> dict[str, str]:
        return {"path": self.path, "code": self.code}


class ParseError(Exception):
    """The document as a whole could not be processed (fails the run)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class ConfigError(Exception):
    """A dataset schema or extraction config is invalid (API 422)."""

    def __init__(self, issues: list[FieldError]) -> None:
        super().__init__("; ".join(f"{i.path}: {i.code}" for i in issues))
        self.issues = issues
