"""Create the object-storage bucket for local development (idempotent).

    docker compose up -d storage
    uv run --with boto3 python scripts/storage_create_bucket.py

Reads STORAGE_ENDPOINT_URL, STORAGE_REGION, STORAGE_BUCKET,
STORAGE_ACCESS_KEY_ID and STORAGE_SECRET_ACCESS_KEY (the same names the
worker uses; defaults match .env.example). Production buckets are provisioned
outside the application (encryption, versioning and lifecycle are infra
decisions); this script is for the local SeaweedFS container.
"""

import os
import sys

import boto3
from botocore.exceptions import ClientError


def main() -> int:
    endpoint = os.environ.get("STORAGE_ENDPOINT_URL", "http://localhost:8333")
    bucket = os.environ.get("STORAGE_BUCKET", "web-data-platform")
    client = boto3.client(
        "s3",
        endpoint_url=endpoint,
        region_name=os.environ.get("STORAGE_REGION", "us-east-1"),
        aws_access_key_id=os.environ.get("STORAGE_ACCESS_KEY_ID", "platform"),
        aws_secret_access_key=os.environ.get("STORAGE_SECRET_ACCESS_KEY", "platform123"),
    )
    try:
        client.create_bucket(Bucket=bucket)
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}:
            print(f"could not create bucket: {exc.response['Error']['Code']}", file=sys.stderr)
            return 1
    print(f"bucket {bucket!r} ready at {endpoint}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
