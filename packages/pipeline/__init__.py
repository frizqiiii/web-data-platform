"""Pure data-pipeline logic shared by apps/api (validating dataset schemas
and extraction rules at write time) and apps/worker (processing fetched
documents). No I/O, no database, no `app.*` / `worker.*` imports (ADR-016).

Stages implemented here: PARSED, VALIDATED, NORMALIZED, DEDUPLICATED
planning. RAW handling and STORED live in the worker (ADR-016 D1).
"""
