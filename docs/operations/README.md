# Operations Runbooks

Only components that exist and were verified have a runbook. Present:
**Scheduler** (below). Not written yet: job system / worker runbook,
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
