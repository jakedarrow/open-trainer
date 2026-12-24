# Scheduled ingestion

Imports completed Hevy workouts into PostgreSQL and verifies direct Apple
Health upload freshness. No coaching, plan edits, Calendar writes, Discord bot,
or outbound messages run in this worker.

Run with Python 3.12+:

    trainer ingest

Required environment secrets: `DATABASE_URL` (PostgreSQL connection string) and
`HEVY_API_KEY`. Never commit credentials or health exports.

Scheduled ingestion runs twice daily (01:23 and 13:23 UTC) and checks that the
phone's direct upload service (`docs/DIRECT_HEALTH_UPLOAD.md`) has recorded a
successful Apple Health upload within the last 48 hours. A failed Hevy import
exits non-zero. A missing phone upload is only reported as `stale`, because the
runner can't fix it; source-sync alerts cover it (`docs/SYNC_ALERTS.md`). Data writes use
idempotent repositories, and a PostgreSQL transaction advisory lock prevents
overlapping runs.

If a primary runner (such as a local Raspberry Pi) runs ingestion on schedule,
a cloud fallback (such as GitHub Actions) skips when `trainer pi-recently-ran
ingestion` succeeds; see `docs/SYNC_ALERTS.md`.
