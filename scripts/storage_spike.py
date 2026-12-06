"""Phase 8 step 0: S3-compatible storage spike (ADR-017 evidence).

Starts a throwaway container (default: SeaweedFS), then checks, one by one,
the exact S3 operations the Phase 8 adapter will use. Every check prints
PASS / FAIL / INFO and the script NEVER stops at the first failure: the goal
is a complete compatibility table, not a green run.

    uv run --with boto3 python scripts/storage_spike.py
    uv run --with boto3 python scripts/storage_spike.py --image chrislusf/seaweedfs:<tag>
    uv run --with boto3 python scripts/storage_spike.py --endpoint http://localhost:9000 \
        --no-container   # test an already running service (credentials from env)

Safety: dev-only credentials, container bound to 127.0.0.1, removed at the end
unless --keep. Nothing is written inside the repository except the optional
--out JSON file. No secrets are printed.
"""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

import boto3
import botocore
from botocore.config import Config
from botocore.exceptions import ClientError

RESULTS: list[dict[str, str]] = []
NAME = "wdp-spike-s3"
ACCESS = "spikeaccess"
SECRET = "spikesecret-dev-only"
BUCKET = "wdp-spike"


def record(check: str, status: str, detail: str = "") -> None:
    RESULTS.append({"check": check, "status": status, "detail": detail})
    print(f"[{status:4}] {check}" + (f" :: {detail}" if detail else ""), flush=True)


def sha_b64(data: bytes) -> str:
    return base64.b64encode(hashlib.sha256(data).digest()).decode()


def code_of(exc: Exception) -> str:
    if isinstance(exc, ClientError):
        err = exc.response.get("Error", {})
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        return f"{err.get('Code')}/{status}"
    return type(exc).__name__


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=check)


def start_container(image: str, port: int) -> None:
    run(["docker", "rm", "-f", NAME], check=False)
    print(f"pulling/starting {image} ...", flush=True)
    r = run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            NAME,
            "-p",
            f"127.0.0.1:{port}:8333",
            "-e",
            f"AWS_ACCESS_KEY_ID={ACCESS}",
            "-e",
            f"AWS_SECRET_ACCESS_KEY={SECRET}",
            image,
            "server",
            "-s3",
            "-dir=/data",
        ],
        check=False,
    )
    if r.returncode != 0:
        record("container start", "FAIL", (r.stderr or r.stdout).strip()[:300])
        sys.exit(2)
    record("container start", "PASS", image)


def client(endpoint: str, access: str, secret: str, *, compat: bool = True) -> Any:
    kwargs: dict[str, Any] = {
        "signature_version": "s3v4",
        "s3": {"addressing_style": "path"},
        "retries": {"max_attempts": 1},
        "connect_timeout": 5,
        "read_timeout": 30,
    }
    if compat:
        try:  # botocore >= 1.36: do not add checksums unless asked
            return boto3.client(
                "s3",
                endpoint_url=endpoint,
                aws_access_key_id=access,
                aws_secret_access_key=secret,
                region_name="us-east-1",
                config=Config(
                    request_checksum_calculation="when_required",
                    response_checksum_validation="when_required",
                    **kwargs,
                ),
            )
        except TypeError:
            pass
    return boto3.client(
        "s3",
        endpoint_url=endpoint,
        aws_access_key_id=access,
        aws_secret_access_key=secret,
        region_name="us-east-1",
        config=Config(**kwargs),
    )


def wait_ready(s3: Any, timeout: int = 90) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            s3.list_buckets()
            return True
        except Exception:
            time.sleep(2)
    return False


def checks(endpoint: str, access: str, secret: str) -> None:
    s3 = client(endpoint, access, secret)
    org, run_id = uuid.uuid4(), uuid.uuid4()
    key = f"orgs/{org}/raw/{run_id}"
    body = b"<html><body>hello \xc3\xa9</body></html>" * 50

    try:
        s3.create_bucket(Bucket=BUCKET)
        record("create bucket", "PASS")
    except Exception as exc:
        record("create bucket", "FAIL", code_of(exc))
        return

    # 1. put with a SHA-256 checksum
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=key,
            Body=body,
            ContentType="text/html",
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=sha_b64(body),
        )
        record("put_object with ChecksumSHA256", "PASS")
    except Exception as exc:
        record("put_object with ChecksumSHA256", "FAIL", code_of(exc))
        try:
            s3.put_object(Bucket=BUCKET, Key=key, Body=body, ContentType="text/html")
            record("put_object without checksum (fallback)", "PASS")
        except Exception as exc2:
            record("put_object without checksum (fallback)", "FAIL", code_of(exc2))

    # 2. a WRONG checksum must be rejected
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=f"orgs/{org}/raw/{uuid.uuid4()}",
            Body=body,
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=sha_b64(b"something else"),
        )
        record("provider rejects a wrong SHA-256", "FAIL", "accepted a corrupted upload")
    except Exception as exc:
        record("provider rejects a wrong SHA-256", "PASS", code_of(exc))

    # 3. get round trip
    try:
        got = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        ok = got == body
        record(
            "get_object round trip",
            "PASS" if ok else "FAIL",
            "" if ok else "bytes differ",
        )
    except Exception as exc:
        record("get_object round trip", "FAIL", code_of(exc))

    # 4. head: size, content type, stored checksum
    try:
        h = s3.head_object(Bucket=BUCKET, Key=key, ChecksumMode="ENABLED")
        record(
            "head_object",
            "PASS" if h.get("ContentLength") == len(body) else "FAIL",
            f"length={h.get('ContentLength')} type={h.get('ContentType')} "
            f"checksum={'yes' if h.get('ChecksumSHA256') else 'no'} "
            f"sse={h.get('ServerSideEncryption')}",
        )
    except Exception as exc:
        record("head_object", "FAIL", code_of(exc))

    # 5. idempotent overwrite of the same key with the same bytes
    try:
        s3.put_object(Bucket=BUCKET, Key=key, Body=body, ContentType="text/html")
        got = s3.get_object(Bucket=BUCKET, Key=key)["Body"].read()
        record("overwrite same key, same bytes", "PASS" if got == body else "FAIL")
    except Exception as exc:
        record("overwrite same key, same bytes", "FAIL", code_of(exc))

    # 6. conditional create (optional feature)
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=f"orgs/{org}/raw/{uuid.uuid4()}",
            Body=b"x",
            IfNoneMatch="*",
        )
        try:
            s3.put_object(Bucket=BUCKET, Key=key, Body=b"y", IfNoneMatch="*")
            record(
                "If-None-Match: * on existing key",
                "INFO",
                "NOT enforced (overwrote); do not rely on it",
            )
        except Exception as exc:
            record("If-None-Match: * on existing key", "PASS", f"rejected {code_of(exc)}")
    except TypeError:
        record("If-None-Match", "INFO", "boto3 version has no IfNoneMatch parameter")
    except Exception as exc:
        record("If-None-Match: * on new key", "INFO", f"not supported {code_of(exc)}")

    # 7. list with prefix + pagination
    try:
        prefix = f"orgs/{org}/raw/"
        for _ in range(4):
            s3.put_object(Bucket=BUCKET, Key=f"{prefix}{uuid.uuid4()}", Body=b"z")
        seen, token, pages = set(), None, 0
        while True:
            kw: dict[str, Any] = {"Bucket": BUCKET, "Prefix": prefix, "MaxKeys": 2}
            if token:
                kw["ContinuationToken"] = token
            page = s3.list_objects_v2(**kw)
            pages += 1
            seen.update(o["Key"] for o in page.get("Contents", []))
            if not page.get("IsTruncated"):
                break
            token = page["NextContinuationToken"]
        record(
            "list_objects_v2 prefix + pagination",
            "PASS" if len(seen) >= 6 and pages >= 3 else "FAIL",
            f"keys={len(seen)} pages={pages}",
        )
    except Exception as exc:
        record("list_objects_v2 prefix + pagination", "FAIL", code_of(exc))

    # 8. delete is idempotent
    try:
        s3.delete_object(Bucket=BUCKET, Key=key)
        s3.delete_object(Bucket=BUCKET, Key=key)
        record("delete_object twice", "PASS")
    except Exception as exc:
        record("delete_object twice", "FAIL", code_of(exc))
    try:
        s3.head_object(Bucket=BUCKET, Key=key)
        record("head after delete is 404", "FAIL", "object still there")
    except ClientError as exc:
        status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
        record(
            "head after delete is 404",
            "PASS" if status == 404 else "FAIL",
            code_of(exc),
        )

    # 9. SSE (informational)
    try:
        s3.put_object(
            Bucket=BUCKET,
            Key=f"orgs/{org}/raw/{uuid.uuid4()}",
            Body=b"s",
            ServerSideEncryption="AES256",
        )
        record("SSE-S3 header (AES256) on put", "INFO", "accepted (verify head reports it)")
    except Exception as exc:
        record("SSE-S3 header (AES256) on put", "INFO", f"rejected {code_of(exc)}")

    # 10. lifecycle (optional safety net)
    try:
        s3.put_bucket_lifecycle_configuration(
            Bucket=BUCKET,
            LifecycleConfiguration={
                "Rules": [
                    {
                        "ID": "expire-raw",
                        "Status": "Enabled",
                        "Filter": {"Prefix": "orgs/"},
                        "Expiration": {"Days": 400},
                    }
                ]
            },
        )
        got = s3.get_bucket_lifecycle_configuration(Bucket=BUCKET)
        record("lifecycle expiration rule", "PASS", f"rules={len(got.get('Rules', []))}")
    except Exception as exc:
        record("lifecycle expiration rule", "INFO", f"not supported {code_of(exc)}")

    # 11. default boto3 behaviour (trailing checksums) vs this provider
    try:
        d = client(endpoint, access, secret, compat=False)
        d.put_object(Bucket=BUCKET, Key=f"orgs/{org}/raw/{uuid.uuid4()}", Body=body)
        record("put with boto3 DEFAULT checksum behaviour", "PASS")
    except Exception as exc:
        record(
            "put with boto3 DEFAULT checksum behaviour",
            "INFO",
            f"fails {code_of(exc)}: keep when_required",
        )

    # 12. 5 MB object (the platform cap)
    try:
        big = os.urandom(5 * 1024 * 1024)
        t0 = time.time()
        bkey = f"orgs/{org}/raw/{uuid.uuid4()}"
        s3.put_object(
            Bucket=BUCKET,
            Key=bkey,
            Body=big,
            ChecksumAlgorithm="SHA256",
            ChecksumSHA256=sha_b64(big),
        )
        got = s3.get_object(Bucket=BUCKET, Key=bkey)["Body"].read()
        record("5 MB put+get", "PASS" if got == big else "FAIL", f"{time.time() - t0:.2f}s")
    except Exception as exc:
        record("5 MB put+get", "FAIL", code_of(exc))

    # 13. anonymous access must be refused
    try:
        url = f"{endpoint.rstrip('/')}/{BUCKET}/orgs/{org}/raw/{run_id}"
        urllib.request.urlopen(url, timeout=10)  # noqa: S310 (local dev endpoint)
        record("anonymous GET refused", "FAIL", "anonymous request succeeded")
    except urllib.error.HTTPError as exc:
        record(
            "anonymous GET refused",
            "PASS" if exc.code in (401, 403) else "INFO",
            f"HTTP {exc.code}",
        )
    except Exception as exc:
        record("anonymous GET refused", "INFO", type(exc).__name__)

    # 14. wrong credentials refused
    try:
        bad = client(endpoint, access, "wrong-secret")
        bad.list_objects_v2(Bucket=BUCKET, MaxKeys=1)
        record("wrong credentials refused", "FAIL", "accepted")
    except Exception as exc:
        record("wrong credentials refused", "PASS", code_of(exc))


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--image", default="chrislusf/seaweedfs:latest")
    p.add_argument("--port", type=int, default=8333)
    p.add_argument("--endpoint", default=None)
    p.add_argument("--no-container", action="store_true")
    p.add_argument("--keep", action="store_true")
    p.add_argument("--out", default="storage_spike_result.json")
    a = p.parse_args()

    endpoint = a.endpoint or f"http://127.0.0.1:{a.port}"
    access = os.environ.get("AWS_ACCESS_KEY_ID", ACCESS) if a.no_container else ACCESS
    secret = os.environ.get("AWS_SECRET_ACCESS_KEY", SECRET) if a.no_container else SECRET
    print(f"boto3 {boto3.__version__} / botocore {botocore.__version__}")

    if not a.no_container:
        start_container(a.image, a.port)
        digest = run(
            [
                "docker",
                "image",
                "inspect",
                a.image,
                "--format",
                "{{index .RepoDigests 0}}",
            ],
            check=False,
        )
        record("image digest", "INFO", digest.stdout.strip() or "n/a")
    s3 = client(endpoint, access, secret)
    if not wait_ready(s3):
        record("service ready", "FAIL", "no S3 response within 90 s")
        if not a.no_container:
            print(run(["docker", "logs", "--tail", "30", NAME], check=False).stdout[-1500:])
    else:
        record("service ready", "PASS", endpoint)
        checks(endpoint, access, secret)

    if not a.no_container and not a.keep:
        run(["docker", "rm", "-f", NAME], check=False)
    summary = {s: sum(r["status"] == s for r in RESULTS) for s in ("PASS", "FAIL", "INFO")}
    with open(a.out, "w", encoding="utf-8") as fh:
        json.dump(
            {
                "boto3": boto3.__version__,
                "image": a.image,
                "summary": summary,
                "results": RESULTS,
            },
            fh,
            indent=2,
        )
    print(f"\nSUMMARY {summary}  ->  {a.out}")
    return 1 if summary["FAIL"] else 0


if __name__ == "__main__":
    sys.exit(main())
