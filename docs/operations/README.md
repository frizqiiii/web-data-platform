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
-- versions are contiguous per key (1..n), for datasets that never had a version
-- retention rule. Since Phase 8 a rule deletes old versions, so a dataset with
-- (or that once had) a rule may have gaps BELOW the latest version; its
-- invariant is only "versions are unique (a constraint) and the latest exists".
SELECT e.dataset_id, e.record_key, count(*), max(e.version)
FROM extracted_records e JOIN datasets d ON d.id = e.dataset_id
WHERE d.version_keep_last IS NULL AND d.version_max_age_days IS NULL
GROUP BY 1, 2 HAVING max(e.version) <> count(*);

-- counters balance (also enforced by a CHECK)
SELECT scrape_run_id FROM run_extractions
WHERE records_found <> records_invalid + records_duplicate
  + records_unchanged + records_created + records_updated;

-- extraction summary without a succeeded run
SELECT e.scrape_run_id FROM run_extractions e
JOIN scrape_runs r ON r.id = e.scrape_run_id WHERE r.status <> 'SUCCEEDED';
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
| `retention_sweep_versions` | 1 h (`RETENTION_VERSIONS_INTERVAL_SECONDS`) | hard-deletes historical record versions that no dataset rule keeps (500 rows per transaction, up to 10 per dataset per pass, under the dataset advisory lock); the latest version of a key is never deleted; one `DATASET_VERSIONS_PRUNED` audit row per batch |
| `storage_reconcile` | 1 h (`RECONCILE_INTERVAL_SECONDS`); with the bucket scan daily (`RECONCILE_SCAN_INTERVAL_SECONDS`) | resolves PENDING documents older than `RAW_PENDING_GRACE_SECONDS` (3600) whose run is recorded: matching object -> AVAILABLE, otherwise -> DELETED. The scan lists `orgs/` and REPORTS objects with no live row; it never deletes them |

A PENDING document is left alone while its run is QUEUED or RUNNING, and rows
written to a different bucket than the configured one are never touched.
After the first start (and each scheduler restart) every task runs once after
about a minute.

Log events to watch (`service="worker"`): `retention_deletion_completed`,
`retention_deletion_failed` (rows stuck in DELETING after
`RAW_DELETE_MAX_ATTEMPTS`, default 5, logged every pass), `orphan_object_detected`
(at most 100 per scan), `storage_reconcile_completed`.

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
