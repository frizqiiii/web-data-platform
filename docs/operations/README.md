# Operations Runbooks

Only components that exist and were verified have a runbook. Present:
**Scheduler** and **Data pipeline** (below). Not written yet: job system / worker runbook,
backup and restore, disaster recovery, Kubernetes (Phases 13 to 16 and 65).
Procedures that do not exist yet are deliberately not written (Master Prompt
Section 1.5).

## Scheduler

Design and guarantees: `docs/decisions/ADR-015-scheduler-design.md`.
Status and evidence: `PHASE_6_REPORT.md`.

### Run

```bash
docker compose up -d --build scheduler      # with postgres and redis
docker compose ps scheduler                 # healthy once the heartbeat is fresh
docker compose logs scheduler --tail 20
docker compose stop scheduler               # logs "scheduler_stopped"; grace period 30 s
```

Locally: `uv run python -m scheduler.main` (stops on SIGTERM or SIGINT).
Required environment: `DATABASE_URL`, `REDIS_URL`. Optional:
`POLL_INTERVAL_SECONDS` (5), `BATCH_SIZE` (50), `SWEEPER_INTERVAL_SECONDS`
(60), `JOB_DEFAULT_MAX_ATTEMPTS` (3), `HEARTBEAT_PATH`,
`HEARTBEAT_MAX_AGE_SECONDS` (30). Inside containers, `docker-compose.yml`
points the URLs at the `postgres` and `redis` services.

### Health

Each successful database tick rewrites a heartbeat file. The Docker
HEALTHCHECK (`python -m scheduler.healthcheck`) fails when the file is older
than `HEARTBEAT_MAX_AGE_SECONDS`. A database outage therefore turns the
container `unhealthy` after about 30 s. Compose reports this but does not
restart the container (no restart policy yet).

### Log events (JSON, `service="scheduler"`)

| Event | Meaning |
|---|---|
| `scheduler_started`, `scheduler_stopped` | process lifecycle |
| `scheduler_tick` | one poll finished (`dispatched`, `outcomes`) |
| `schedule_dispatched` | a job was created for a fire (`schedule_id`, `job_id`, `runs`, `missed`) |
| `schedule_skipped` | a fire was skipped (`outcome`: misfire, inactive scraper, no targets, duplicate) |
| `schedule_invalid` | the schedule cannot be computed; `next_run_at` is cleared and it stops firing |
| `scheduler_tick_failed` | database error; the next tick retries |
| `scheduler_publish_incomplete`, `scheduler_publish_failed` | broker problem after commit; runs stay QUEUED |
| `scheduler_sweeper_triggered`, `scheduler_sweeper_trigger_failed` | retry/DLQ sweeper trigger |

### Multiple instances, failover, locking

- Any number of instances may run. There is no leader: each polls and claims
  due schedules with `SELECT ... FOR UPDATE SKIP LOCKED`, advancing
  `next_run_at` in the same transaction that inserts the job. An instance
  never waits for another.
- Failover: a crashed instance holds no lock beyond its open transaction.
  PostgreSQL rolls it back, the schedule stays due, and another instance
  claims it on its next poll (within `POLL_INTERVAL_SECONDS`). With a single
  instance, fires wait until it returns and are then handled as missed.
- Duplicate prevention backstop: the job's idempotency key is
  `sched:{schedule_id}:{fire_time_utc}`, protected by a unique index.
- Every instance also triggers the retry/DLQ sweeper each
  `SWEEPER_INTERVAL_SECONDS`. Extra triggers are harmless (compare-and-set).
  If all schedulers are down, the sweeper does not run.

### Missed fires

Per schedule: `SKIP` (default) drops fires that were missed; `RUN_ONCE` runs
at most one catch-up job when the latest missed fire is within
`misfire_grace_seconds` (default 3600). A fire at most 120 s late counts as on
time. Nothing is backfilled. `schedule_skipped` and `schedule_dispatched`
logs carry `missed`.

### Checks

Duplicate check (expect zero rows):

```sql
SELECT idempotency_key, count(*) FROM jobs
WHERE idempotency_key LIKE 'sched:%'
GROUP BY 1 HAVING count(*) > 1;
```

Next fires: `SELECT id, cron_expression, timezone, enabled, next_run_at,
last_run_at FROM schedules ORDER BY next_run_at;`

Multi-instance exercise (not part of the verified evidence): create a
schedule through the API, run `docker compose up -d --scale scheduler=3`,
wait for a few fires, then run the duplicate check above.

Sweeper trigger check (needs more than `SWEEPER_INTERVAL_SECONDS` of uptime):
`docker compose logs scheduler | grep scheduler_sweeper_triggered` and
`docker compose logs worker | grep reclaim_stale_runs`.

### Troubleshooting

| Symptom | Check |
|---|---|
| Container `unhealthy` | `docker compose logs scheduler`: `scheduler_tick_failed` means the database is unreachable (check `DATABASE_URL`) |
| A schedule never fires | `enabled`, `next_run_at` (NULL means paused or invalid), the scraper is ACTIVE, the scraper has enabled targets |
| Jobs stay QUEUED | worker down or broker unreachable; the sweeper republishes them once a worker and a scheduler run |
| `schedule_invalid` | fix the cron or timezone with `PATCH /schedules/{id}`; on an enabled schedule this recomputes `next_run_at` |

## Data pipeline

Design and guarantees: `docs/decisions/ADR-016-data-pipeline.md`.
Status and evidence: `PHASE_7_REPORT.md`.

### How extraction runs

1. Create a dataset (`POST /projects/{id}/datasets`) with a typed field spec
   and `key_fields` (key fields must be `required`).
2. Give an HTTP scraper `configuration.extraction` that points at the dataset
   (`dataset_id`, `parser`, selectors or paths). It is validated when saved.
3. Run the scraper. The worker fetches, extracts, validates and stores in the
   same transaction that marks the run SUCCEEDED. Nothing is stored when the
   run fails.
4. Read results: `GET /datasets/{id}/records`, `GET /runs/{id}/extraction`,
   `GET /runs/{id}/validation-failures`.

A run whose records are all invalid is still SUCCEEDED: look at
`records_invalid` in the run's extraction summary.

### Run outcomes

| Outcome | Meaning | Retried? |
|---|---|---|
| `PARSER_FAILURE` | unparseable document, no records, or extraction timeout | no |
| `VALIDATION_ERROR` (dataset or rules) | dataset missing/foreign, or rules no longer match the schema | no |
| `VALIDATION_ERROR` (dataset changed) | the dataset schema changed while processing | yes |
| `RESPONSE_TOO_LARGE` | body over 5 MB with extraction configured | no |
| `INTERNAL_ERROR` | storage failure; the transaction rolled back, run is dead-lettered | no |

### Integrity checks (expect zero rows)

```sql
-- versions are contiguous per key (1..n) ONLY for datasets that were never pruned.
-- Since Phase 8 a retention rule deletes old versions, and clearing the rule later
-- (null = keep all) does not bring them back, so the current rule columns are not
-- enough: a dataset that has a DATASET_VERSIONS_PRUNED audit row may keep gaps BELOW
-- the latest version for good. For such datasets the invariant is only "versions
-- are unique (a constraint), start at 1 or higher, and the highest version of every
-- key exists" (the sweep never deletes it).
SELECT e.dataset_id, e.record_key, count(*), max(e.version)
FROM extracted_records e
WHERE NOT EXISTS (
    SELECT 1 FROM audit_logs a
    WHERE a.action = 'DATASET_VERSIONS_PRUNED' AND a.resource_id = e.dataset_id::text
)
GROUP BY 1, 2 HAVING max(e.version) <> count(*);

-- informational: datasets whose history was pruned (gaps are expected there)
SELECT resource_id AS dataset_id, count(*) AS batches,
       sum((metadata ->> 'rows_deleted')::int) AS rows_deleted, max(created_at) AS last_pruned
FROM audit_logs WHERE action = 'DATASET_VERSIONS_PRUNED' GROUP BY 1;

-- counters balance (also enforced by a CHECK)
SELECT scrape_run_id FROM run_extractions
WHERE records_found <> records_invalid + records_duplicate
  + records_unchanged + records_created + records_updated;

-- extraction summary without a succeeded run (since Phase 8 a replay of a retained
-- document legitimately creates one, and is audited: those are excluded)
SELECT e.scrape_run_id FROM run_extractions e
JOIN scrape_runs r ON r.id = e.scrape_run_id
WHERE r.status <> 'SUCCEEDED'
  AND NOT EXISTS (
    SELECT 1 FROM audit_logs a
    WHERE a.action = 'RAW_DOCUMENT_REPLAYED'
      AND a.metadata ->> 'scrape_run_id' = e.scrape_run_id::text
  );
```

### Troubleshooting

| Symptom | Check |
|---|---|
| Run SUCCEEDED but no records | `GET /runs/{id}/extraction`: `records_invalid` and the failure paths and codes |
| `PATCH /datasets/{id}` returns 409 | `key_fields` locked once records exist, or `detail.scraper_ids` lists scrapers whose rules the new schema breaks |
| Cannot delete a dataset | it has records or a scraper still references it (`detail`) |
| `failures_truncated` is true | only the first 100 failures are stored; counters stay exact |
| Same content not re-stored | by design: unchanged content creates no new version |

### Manual Docker check (not part of the verified evidence)

```bash
docker compose up -d --build api worker postgres redis
# create a dataset and an HTTP scraper with extraction rules through the API,
# point a target at a page you control, execute the scraper, then:
curl -s -b cookies.txt localhost:8000/api/v1/runs/<run_id>/extraction
curl -s -b cookies.txt "localhost:8000/api/v1/datasets/<dataset_id>/records?all_versions=true"
```
Run it twice: the second run should report `records_unchanged` and add no
version. Targets must pass SSRF validation (public addresses only).

## Object storage (Phase 8)

Local and CI use SeaweedFS (ADR-017); production uses AWS S3 through the same
interface (`packages/storage`).

```bash
docker compose up -d storage                      # S3 API on http://127.0.0.1:8333
export STORAGE_TEST_ENDPOINT=http://127.0.0.1:8333
export STORAGE_TEST_ACCESS_KEY=platform STORAGE_TEST_SECRET_KEY=platform123
uv run pytest apps/worker/tests/storage -q        # contract suite also runs against the real server
```

Without `STORAGE_TEST_ENDPOINT` the contract suite runs against the in-memory
store and a fake S3 client only (CI always sets it). `scripts/storage_spike.py`
re-runs the provider compatibility checks against any S3-compatible endpoint.
SeaweedFS rejects server-side-encryption headers, so local runs use
`STORAGE_ENCRYPTION=none`; production must not.


### Retention and reconciliation (stage 5)

The scheduler triggers three idempotent worker tasks on the `maintenance`
queue (several scheduler instances triggering them is harmless):

| Task | Default interval (setting) | What it does |
|---|---|---|
| `retention_sweep_raw` | 15 min (`RETENTION_RAW_INTERVAL_SECONDS`) | deletes the object, then tombstones the row, for AVAILABLE documents past `retention_until` and for DELETING rows left by a failure (100 rows per pass, one row per transaction, `SKIP LOCKED`) |
| `retention_sweep_versions` | 1 h (`RETENTION_VERSIONS_INTERVAL_SECONDS`) | for datasets with at least one rule set (`version_keep_last`, `version_max_age_days`; both null = keep everything, nothing is touched), hard-deletes historical record versions that no set rule keeps: a version is deleted only when it is outside the newest N AND older than the age limit, for every rule that is set (500 rows per transaction, up to 10 batches per dataset per pass, under the dataset advisory lock). The latest version of a key is never deleted. One `DATASET_VERSIONS_PRUNED` audit row per batch (aggregates only). Deleted versions are not recoverable and clearing a rule later does not restore them |
| `storage_reconcile` | 1 h (`RECONCILE_INTERVAL_SECONDS`); with the bucket scan daily (`RECONCILE_SCAN_INTERVAL_SECONDS`) | resolves PENDING documents older than `RAW_PENDING_GRACE_SECONDS` (3600; at most 100 per pass) once their run is no longer QUEUED or RUNNING: object present with the recorded length (and SHA-256 when the provider reports it) -> AVAILABLE with the platform default retention; object absent -> DELETED (tombstone); object present but different -> deleted, then DELETED; a provider error leaves the row PENDING for the next pass. The scan lists `orgs/` and REPORTS objects with no live row; it never deletes them |

A PENDING document is left alone while its run is QUEUED or RUNNING, and rows
written to a different bucket than the configured one are never touched.
After the first start (and each scheduler restart) every task runs once after
about a minute. The worker must be able to reach the storage endpoint (in compose
the name `storage`); if the `storage` container is stopped, `storage_reconcile`
fails with `StorageUnavailable` and PENDING rows simply wait.

Log events to watch (`service="worker"`): `retention_deletion_completed`,
`retention_deletion_failed` (rows stuck in DELETING after
`RAW_DELETE_MAX_ATTEMPTS`, default 5, logged every pass), `orphan_object_detected`
(at most 100 per scan), `storage_reconcile_completed`, `reconcile_pending_promoted`,
`reconcile_pending_tombstoned`, `reconcile_head_failed`.

`retention_bucket_mismatch` (level error) means a row belongs to another bucket than
the configured one; it is skipped, never read or deleted. In production it points to
a configuration change and needs a look. In a development database that is also used
by the test suite (each test uses its own bucket) it is expected noise.

```sql
-- documents past retention that were not deleted (expect none older than ~30 min)
SELECT id, status, retention_until, deletion_attempts FROM raw_documents
WHERE status IN ('AVAILABLE','DELETING') AND retention_until < now() - interval '30 minutes';

-- stuck deletions: fix the storage problem, then reset the counter to retry
SELECT id, deletion_attempts FROM raw_documents WHERE status = 'DELETING' AND deletion_attempts >= 5;
-- UPDATE raw_documents SET deletion_attempts = 0 WHERE id = '<id>';
```

Known limits: the bucket scan does not remember where it stopped, so a bucket
with more than `RECONCILE_SCAN_MAX_KEYS` (100000) objects is only scanned from
the start each day (`scan_truncated` is logged); a promoted PENDING document
gets the platform default retention, not the scraper's override.

### Replay of a retained document (stage 6)

Use it when a document was kept (`retain: on_failure` or `always`) but its extraction failed or the
scraper had no rules, and the rules are fixed now. There is no API for it; it is a manual worker task:

```bash
docker compose exec worker celery -A worker.main call \
  worker.tasks.replay.replay_raw_document --args='["<raw document id>"]'
docker compose logs worker | grep raw_document_replay
```

The result is one of: `STORED` (records created, linked to the original run), `NOT_FOUND`,
`NOT_AVAILABLE` (not AVAILABLE, or another bucket), `ALREADY_EXTRACTED` (a run is replayed once),
`NOT_CONFIGURED` (scraper has no extraction rules), `CONTEXT_FAILED` (scraper not ACTIVE, target
deleted or disabled), `STORAGE_NOT_CONFIGURED`, `STORAGE_UNAVAILABLE`, `OBJECT_MISSING`,
`INTEGRITY_FAILED` (stored bytes do not match their SHA-256), `PROCESSING_FAILED` (the rules still do not
fit the document; `detail` is the error category), `DATASET_CHANGED` (schema changed; run it again).
Only `STORED` writes anything. The run keeps its original status.

### Object storage operations (stage 6)

**Configuration.** `STORAGE_*` in the API and the worker (same values); the worker alone needs write
access. Production: AWS S3, `STORAGE_ENDPOINT_URL` empty, `STORAGE_ENCRYPTION=sse-s3|sse-kms` (both
services refuse to start in production with a bucket and no encryption). The bucket must be private
(S3 Block Public Access on); the application never creates public URLs.

**Least privilege (example, UNVERIFIED on a real account).** The worker needs `s3:PutObject`,
`s3:GetObject` (also covers HEAD), `s3:DeleteObject` on `arn:aws:s3:::BUCKET/orgs/*` and `s3:ListBucket`
on the bucket with the condition `s3:prefix = orgs/*`. The API needs the same without `PutObject`. With
`sse-kms` add `kms:GenerateDataKey` (worker) and `kms:Decrypt` (both) on the key. No `s3:*`, no
bucket-management rights.

**Health.** There is no storage health endpoint. Signals: `retention_deletion_failed` and
`orphan_object_detected` log events, the stuck-deletion and overdue-retention queries above, and
`GET /ready` is unaffected by storage on purpose (a storage outage must not take the API down).

**Missing objects.** A download that finds no object moves the row to MISSING (HTTP 410). Cause is
almost always a restore of the provider without the database (or the reverse) or a manual deletion.
The row stays as a tombstone; `DELETE /raw-documents/{id}` turns it into DELETED. Data cannot be
recovered from the database.

**Backup and restore.** PostgreSQL and the bucket are separate backups. Restoring one without the other
leaves AVAILABLE rows without objects (MISSING on first download) or objects without rows (reported by
the daily scan as `orphan_object_detected`, never deleted automatically). Bucket versioning and a
provider lifecycle rule (expire a little after `RAW_MAX_RETENTION_DAYS`) are optional safety nets set
outside the code; the database stays the source of truth.

**Usage.**
```sql
SELECT organization_id, status, count(*), sum(content_length) AS bytes
FROM raw_documents GROUP BY 1, 2 ORDER BY 1, 2;
```

### Manual Docker check (stage 6)

Performed once on 2026-12-09 with a script kept outside the repository (one run, one public page; it
passed, see `PHASE_8_REPORT.md` section 10). That is the whole scope of the evidence: no several
workers, no failure injection, no scheduler scaling. The commands below are the manual equivalent.

Local pitfalls found while doing it:

* `.env` must contain the `STORAGE_*` block of `.env.example`; compose only overrides the endpoint.
  Without it the capture fails (`raw_capture_failed`, validation) and no document row is written.
* The `storage` container must be running (`docker compose up -d storage`). If it is stopped, workers
  fail with "Failed to resolve 'storage'" and the document stays PENDING until `storage_reconcile`.
* Choose selectors that exist on the target page. `records_not_found` (run FAILED, `PARSER_FAILURE`)
  means the selectors do not match; the raw document is still kept when `retain` is `always`.
* Host-side tests need `DATABASE_URL` and `REDIS_URL` exported from `.env`; host port 5432 may be held by
  another project's Postgres container.

```bash
docker compose up -d --build postgres redis storage api worker scheduler
uv run python scripts/storage_create_bucket.py          # dev bucket, once
# 1. register, create an organization, project, dataset, and an HTTP scraper whose configuration has
#    "storage": {"retain": "always", "retention_days": 1} and extraction rules, with a public page as target
# 2. execute it, then:
curl -s -b cookies.txt localhost:8000/api/v1/runs/<run_id>/raw-document          # AVAILABLE, hash, length
curl -s -b cookies.txt -o page.bin -D - localhost:8000/api/v1/raw-documents/<id>/download
sha256sum page.bin                                                                # equals content_hash
# 3. expire it and let the worker sweep it (or wait for the scheduler):
docker compose exec postgres psql -U platform -c \
  "UPDATE raw_documents SET retention_until = now() - interval '1 minute' WHERE id = '<id>';"
docker compose exec worker celery -A worker.main call worker.tasks.retention.retention_sweep_raw
# 4. status is DELETED and the download answers 410
```
