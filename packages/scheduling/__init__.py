"""Pure scheduling logic shared by apps/api (validation of cron/timezone)
and apps/scheduler (computing fire times). No I/O, no database, no
`app.*` / `worker.*` imports (ADR-015)."""
