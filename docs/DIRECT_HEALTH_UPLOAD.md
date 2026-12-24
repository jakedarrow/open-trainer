# Direct Apple Health uploads

The iPhone posts one JSON batch containing all four existing CSV exports to
`POST /v1/health/batches`. The worker validates all inputs before importing.
PostgreSQL stores the canonical rows, a retry receipt, and a raw copy of the batch
with the existing 90-day raw-payload expiry. The existing importer materializes
workouts, daily metrics and sleep; alert CSVs are retained for replay, rather
than introducing a new alert interpretation in this transport change.

## Hosting

`render.yaml` describes an independent Python web service. It does not run the
Discord bot. Connect your private deployment repository.
Configure the existing pooled `DATABASE_URL`, `HEALTH_UPLOAD_ATHLETE=<your-athlete-id>`
(or `health.upload_athlete` in `trainer.toml`), and
`HEALTH_UPLOAD_TOKEN_SHA256` (the lowercase SHA-256 of a random device token).
Never put the plaintext device token or database password in source control.

Use at least 32 random bytes for a device token. Store the plaintext securely
for the phone setup, and only its hash on the upload server. Changing the hash
revokes that device token. The token is scoped to the configured athlete and
this upload endpoint; the phone has no database credentials or read endpoint.
The initial deployment supports one configured device token.

Migrations run through `trainer migrate` (`docs/DATABASE.md`). Apply migrations
before sending uploads; optional `effort_score_estimated` and `effort_score_user`
columns in `daily_workouts.csv` are saved on the workout, blank meaning no score.

Start locally with:

    pip install -r requirements-upload.txt
    gunicorn health_upload_server:application --bind 127.0.0.1:8080 --workers 1 --threads 4 --timeout 120

Render terminates TLS and supplies the HTTPS URL. `/healthz` is a liveness
check, not an assertion that the database is reachable. `/readyz` checks
configuration and database schema compatibility (`migrate.check`) and returns a
sanitized `200` or `503` without writing any records; point
`ops.upload_health_url` at it. Request bodies are
limited to 16 MiB, must include Content-Length, and are authenticated before
reading. Authenticated `POST /v1/health/batches` requests that fail schema or
settings checks record a sanitized failed `sync_run` row so source-sync alerts
can detect server-side outages promptly. HTTP responses never return health
rows, SQL errors or credentials. Do not enable request-body,
Authorization-header or SQL parameter logging.

Free Render instances sleep after inactivity; cold starts can take about a
minute. Use paid always-on hosting if opportunistic iOS background execution
cannot accommodate the cold start. The app retains a pending snapshot across
launches, retries transient failures up to three times per attempt, and retries
on opening the app. iOS ultimately controls background execution. This does
not remove iOS development-signing expiry or the need to unlock for HealthKit.

## iPhone setup and cutover

Build the updated `Mac Healthkit Sync` app. In **Connect to Trainer**, enter
`https://<service>.onrender.com/v1/health/batches` and the device token. Keychain
stores the token using AfterFirstUnlockThisDeviceOnly protection. No token is
bundled in the application. Tap **Sync & Upload to Trainer**.

Only mark a sync successful after HTTP 200 with a matching batch UUID and a
completed import receipt. A local CSV export is displayed separately. The
server commits all repository writes, source success markers, the receipt and
raw snapshot in one transaction. A shared advisory lock blocks overlapping
imports; older generated batches cannot overwrite newer ones. Retrying an
accepted UUID returns its original receipt, without repeating database writes.

After the first real phone upload is confirmed in PostgreSQL, scheduled
ingestion imports Hevy and checks that a successful phone batch was generated
within 48 hours (`health.transport = "direct"`, the default).

## Verification

    python3.12 -m unittest tests.test_health_upload tests.test_cloud_ingestion tests.test_sync_ingestion tests.test_workout_history tests.test_db_config -q

Real transaction tests run only when `HEALTH_UPLOAD_TEST_DATABASE_URL` is
explicitly set to an isolated test branch. Apply the new receipt migration on
that branch first. Tests create and remove synthetic athletes; they check
complete imports, duplicate receipts, stale/conflicting batches, lock
contention, and rollback after a failure between workout and metric writes.
