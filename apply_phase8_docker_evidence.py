"""Phase 8: record the Docker real-worker check (R8-19) and close the phase. Idempotent."""
from pathlib import Path

root = Path(__file__).resolve().parent
E = [
("PHASE_8_REPORT.md", "Status: **PARTIAL**. Everything in the approved plan",
 "Status: **PASS** against the acceptance criterion, with the limits listed below. Everything in the approved plan"),
("PHASE_8_REPORT.md",
"""worker and API, the CI result of the stage 6 PR, and the active encryption self-test, which was not
built. Each is listed in sections 10, 12 and 14 so it is not mistaken for verified. The phase moves to
PASS when the Docker check in `docs/operations/README.md` is run and reported.""",
"""worker and API, the CI result of the stage 6 PR, and the active encryption self-test, which was not
built. Each is listed in sections 10, 12 and 14 so it is not mistaken for verified. The Docker check
(2026-12-09, real api, worker, PostgreSQL, Redis and SeaweedFS containers) passed: capture, metadata,
download with SHA-256 match, expiry, retention sweep and 410 after deletion."""),
("PHASE_8_REPORT.md",
"| Docker real-worker run | UNVERIFIED (manual steps in `docs/operations/README.md`) |",
"| Docker real-worker run | PASS (2026-12-09): run SUCCEEDED, document AVAILABLE, download hash equal to `content_hash` (headers: attachment, nosniff, CSP sandbox, no-store), 1 record created, sweep in the worker container, download 410, metadata DELETED |"),
("PHASE_8_REPORT.md",
"| PARTIAL: the real worker/API containers run is still UNVERIFIED (manual steps in the runbook) |",
"| PASS: real containers run verified 2026-12-09 (scripted, one run, public page) |"),
("PHASE_8_REPORT.md",
"**PARTIAL.** The implementation matches the approved plan and all six stages are verified locally,",
"**PASS** (with limits). The implementation matches the approved plan and all six stages are verified locally,"),
("README.md",
"**PARTIAL**: implemented in 6 stages; 970 tests pass locally on real PostgreSQL, and the end-to-end suite passes against a real SeaweedFS server. UNVERIFIED: real AWS S3, a Docker real-worker run, CI of the stage 6 PR;",
"**PASS** against the acceptance criterion: implemented in 6 stages; 970 tests pass locally on real PostgreSQL, the end-to-end suite passes against a real SeaweedFS server, and a Docker run with the real api and worker containers passed. UNVERIFIED: real AWS S3, CI of the stage 6 PR;"),
("docs/operations/README.md",
"### Manual Docker check (stage 6; not part of the verified evidence)\n",
"""### Manual Docker check (stage 6; passed once on 2026-12-09)

Things that broke the first attempts, so they are not rediscovered:
* `.env` must contain the `STORAGE_*` block of `.env.example`; compose only overrides the endpoint.
  Without it the capture fails with `raw_capture_failed` (validation) and no document row is written.
* The `storage` container must be running. If it is stopped, workers fail with "Failed to resolve
  'storage'" and the document stays `PENDING` until `storage_reconcile` handles it.
* The target page decides whether extraction finds records: use selectors that exist on the page
  (the check script uses `body` and `p`). `records_not_found` means the selectors do not match.
* Host-side tests need `DATABASE_URL` and `REDIS_URL` exported from `.env`, and host port 5432 may be
  held by another project's Postgres.
"""),
("PHASE_8_REPORT.md",
"""including end-to-end on a real SeaweedFS server. The phase can be called PASS once the Docker check
(real worker and API containers) is run and reported; real AWS S3
behaviour""",
"""including end-to-end on a real SeaweedFS server and the Docker run with the real worker and API
containers. Real AWS S3
behaviour"""),
]
for rel, old, new in E:
    p = root / rel
    s = p.read_text()
    if new in s:
        print("already applied:", rel)
    elif old in s:
        p.write_text(s.replace(old, new, 1)); print("patched:", rel)
    else:
        raise SystemExit(f"anchor not found in {rel}: {old[:70]!r}")
