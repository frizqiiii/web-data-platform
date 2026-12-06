import uuid

import pytest

from packages.storage import StorageKeyError, raw_document_key
from packages.storage.keys import (
    MAX_KEY_LENGTH,
    parse_raw_document_key,
    validate_object_key,
    validate_prefix,
)


def test_key_shape_and_round_trip() -> None:
    org, run = uuid.uuid4(), uuid.uuid4()
    key = raw_document_key(org, run)
    assert key == f"orgs/{org}/raw/{run}"
    assert validate_object_key(key) == key
    assert parse_raw_document_key(key) == (org, run)
    assert len(key) < MAX_KEY_LENGTH


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "orgs/",
        "orgs/not-a-uuid/raw/also-not",
        "ORGS/00000000-0000-0000-0000-000000000000/raw/00000000-0000-0000-0000-000000000000",
        "orgs/00000000-0000-0000-0000-000000000000/raw/00000000-0000-0000-0000-000000000000/",
        "orgs/00000000-0000-0000-0000-000000000000/raw/../../x",
        "orgs/00000000-0000-0000-0000-00000000000A/raw/00000000-0000-0000-0000-000000000000",
        "x" * 600,
    ],
)
def test_invalid_keys_are_refused(bad: str) -> None:
    with pytest.raises(StorageKeyError):
        validate_object_key(bad)
    with pytest.raises(StorageKeyError):
        parse_raw_document_key(bad)


def test_prefix_shapes() -> None:
    org = uuid.uuid4()
    for ok in ("orgs/", f"orgs/{org}/", f"orgs/{org}/raw/"):
        assert validate_prefix(ok) == ok
    for bad in ("", "orgs", "orgs/x/", f"orgs/{org}/raw", f"orgs/{org}/other/", "/"):
        with pytest.raises(StorageKeyError):
            validate_prefix(bad)
