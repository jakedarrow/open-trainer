# How the trainer works

A map of what runs, checked against the code on `main`. Details live in the
linked area docs. `tests/test_architecture_doc.py` fails when this page or the
key list in `src/trainer/state_store.py` falls behind the code; update both in
the same PR.

The iPhone app uploads Apple Health data to a web service; a scheduled job
imports Hevy. Both land in PostgreSQL (such as Neon). A check-in job sends
Discord check-ins and saves the athlete's replies. Coaching happens in an agent
chat that reads PostgreSQL through `trainer query` and, after the athlete
approves, publishes with `trainer publish`. No code changes the program on its
own.

## Where the code is

The program is one package, `src/trainer/`: modules (`trainer.db`,
`trainer.bodyweight`, ...), one module per command in `commands/`, the exercise
library in `data/` and the database migrations in `migrations/`. `pip install .`
installs it with a `trainer` command (`trainer --help` lists every command;
`trainer query plan` is equivalent to `python scripts/trainer.py plan`).

Compatibility shims (`health_upload_server.py`, `cloud_ingestion.py` and the
matching files in `scripts/`) stay in place during the package transition and
hand directly over to `src/trainer/`. Edit the package, never a shim.

## Entry points

| Entry point | Runs | What it does | Docs |
|---|---|---|---|
| `trainer.server:application` (`health_upload_server.py`) | Upload server (`render.example.yaml`), when the phone calls | `POST /v1/health/batches` imports an upload; `GET /v1/status` checks connection; `GET /v1/training/week` and `GET /v1/training/running-workouts` serve the approved week and Watch runs; `GET /v1/checkins/pending`, `POST /v1/checkins/reply` and `POST /v1/bodyweight` power in-app check-ins; profile, lift tracker, run history, food log and metrics routes back the app's other screens (full list in GETTING_STARTED) | [DIRECT_HEALTH_UPLOAD](DIRECT_HEALTH_UPLOAD.md), [WATCH_RUNNING_WORKOUTS](WATCH_RUNNING_WORKOUTS.md), [GETTING_STARTED](GETTING_STARTED.md) |
| `ingestion.yml` -> `trainer ingest` (`cloud_ingestion.py`) | Scheduled runner (or Actions fallback), cron `23 1,13 * * *` | Imports Hevy; checks a direct phone upload arrived in the last 48 h | [CLOUD_INGESTION](CLOUD_INGESTION.md) |
| `workout-reviews.yml` -> `trainer checkins` (`scripts/run_workout_reviews.py`) | Scheduled runner (or Actions fallback), cron `*/30 * * * *` | Refreshes Hevy, then check-ins, sync alerts, the weigh-in prompt, the evening food-log reminder in `#nutrition` and primary-runner fallback alerts | [POST_WORKOUT_REVIEWS](POST_WORKOUT_REVIEWS.md), [SYNC_ALERTS](SYNC_ALERTS.md), [BODYWEIGHT](BODYWEIGHT.md) |
| `trainer pi-recently-ran JOB` (`scripts/pi_recently_ran.py`) | Actions fallback, first step of both scheduled workflows | Exits 0 (skip) when the primary runner completed JOB within its window; any other result means run | [SYNC_ALERTS](SYNC_ALERTS.md#the-pi-and-github-fallback) |
| `validate-ingestion.yml` | Actions, every PR and push to `main` | CI: unit tests, package install check, and ruff | |
| `render-deploy-retry.yml` -> `scripts/render_deploy_retry.py` | Actions, push to `main` | Retries a failed Render deploy once | |
| `trainer query` (`scripts/trainer.py`) | Coaching session | Read-only PostgreSQL queries; `handoff --file` appends to the journal | [TRAINER_QUERIES](TRAINER_QUERIES.md) |
| `trainer publish` (`scripts/publish_training.py`) | Coaching session, after approval | Stages a program, writes Hevy, verifies Calendar readback, then commits and attaches Watch runs | [COACHING_PUBLICATION](COACHING_PUBLICATION.md) |
| `trainer selfcheck` (`scripts/selfcheck.py`) | Before scheduled jobs | Verifies package imports, settings validation, and database schema compatibility | [DATABASE](DATABASE.md) |
| Companion iPhone app | iPhone, on background refresh or open | Uploads recent Apple Health exports; fetches approved runs and schedules them on Apple Watch | [WATCH_RUNNING_WORKOUTS](WATCH_RUNNING_WORKOUTS.md) |
| Garmin watch app | Garmin watch, when opened | Lists approved runs and opens the chosen one in Garmin's Run activity | [GARMIN_WORKOUTS](GARMIN_WORKOUTS.md) |

Smaller approval-gated and maintenance commands: `trainer strategy`
([TRAINING_STRATEGY](TRAINING_STRATEGY.md)), `trainer environment`
([EXERCISE_SELECTION](EXERCISE_SELECTION.md)), `trainer injury`
([INJURY_PHASES](INJURY_PHASES.md)), `trainer food`
([NUTRITION](NUTRITION.md)), `trainer sync-alerts`, `trainer discord`,
`trainer replies` ([POST_WORKOUT_REVIEWS](POST_WORKOUT_REVIEWS.md)),
`trainer import-feedback`, `trainer check-hevy-names`,
`trainer backfill-bot-state`, `trainer pair`, and `trainer migrate`
([DATABASE](DATABASE.md)). Every module in `src/trainer/` is reachable from
these entry points; `tests/test_architecture_doc.py` fails on any orphan.

## Data flow

```mermaid
flowchart LR
  HK[HealthKit on iPhone] -- "direct upload" --> R[Upload server]
  R --> PG[(PostgreSQL)]
  HEVY[Hevy] -- "scheduled ingestion + check-in refresh" --> PG
  PG -- "check-in job" --> DISC[Discord]
  DISC -- "replies read on next run" --> PG
  PG -- "trainer query, on demand" --> AGENT[Coaching chat]
  AGENT -- "trainer publish, after approval" --> PG
  AGENT -- "Calendar connector" --> CAL[Google Calendar]
  AGENT -- "Hevy routines" --> HEVY
  PG -- "fetched on phone sync or app open" --> R --> WATCH[Apple Watch]
```

**Primary runner and GitHub Actions fallback.** Both scheduled jobs can run on
an always-on host (such as a Raspberry Pi on systemd timers) with GitHub
Actions as fallback. Every real run adds a row to `job_heartbeat` with the
runner (`TRAINER_RUNNER`: `pi`, `github`, `github_manual`, else `unknown`),
times and success. Scheduled Actions runs skip when the primary runner
completed the job within its window (45 min for check-ins; latest scheduled
slot plus 2-hour grace for ingestion). Advisory locks prevent overlaps from
posting twice. See [SYNC_ALERTS](SYNC_ALERTS.md#the-pi-and-github-fallback).

## Settings

`trainer.toml` (found at `$TRAINER_CONFIG`, else `./trainer.toml`, else the
source checkout root) configures athlete ID, optional Discord IDs, check-in
windows, feature flags and operational targets. `src/trainer/settings.py`
validates the file at startup and applies environment-variable overrides.
Secrets (`DATABASE_URL`, `HEVY_API_KEY`, `DISCORD_BOT_TOKEN`,
`HEALTH_UPLOAD_TOKEN_SHA256`) stay in environment variables or a `.env` file
next to `trainer.toml`. `trainer.example.toml` lists every supported key.

## Where state lives

All durable state lives in PostgreSQL (`src/trainer/migrations/*.sql`). Every
job and command checks schema compatibility first ([DATABASE](DATABASE.md)):

- **Synced data:** `workout`, `lift_set`, `daily_metrics` (sleep folded in),
  `sync_run`, `source_connection`, `health_upload_receipt`, `raw_payload`
  (raw phone upload batches with 90-day expiry).
- **Food log:** `food_portion` (usual portions with change history) and
  `food_log` (logged items with original text), written only by `trainer food`.
- **Job runs:** `job_heartbeat`, one row per real check-in or ingestion run
  (`job_heartbeat.py`).
- **Coaching and bot state:** one JSON document per athlete in `bot_state`.
  The list of keys and owning modules is in the header of
  [`state_store.py`](../src/trainer/state_store.py). Approved programs,
  Calendar/Hevy/Watch IDs, strategy, injury phases, check-in outbox and
  athlete replies all live there.
- **Mirrored relational tables:** tracked concerns (`injury_concern`,
  `injury_concern_event`), approved weeks and program history
  (`approved_program`), and check-in sessions (`checkin_session`). Every write
  updates `bot_state` and these tables in the same transaction; reads use the
  tables while `bot_state_table_sync` confirms they match `bot_state`.
  `trainer backfill-bot-state` copies existing records (`--dry-run` checks
  counts and checksums).
- **Read-only / historical tables:** `injury_signal` (read by `injuries` and
  `symptoms`), `intake_version`, `program`, `weekly_training_baseline`,
  `weekly_training_draft`.

**The plan lives in one place:** the approved week in `bot_state`
(`approved_coaching_weeks`, mirrored in `approved_program`), with the
macrocycle in `athlete_goals_v1`. Read it with `trainer query plan` and
`trainer query goals`.

## Notable behaviors

- **Check-in questions are fixed text in `post_workout_review.py`.** No model
  writes them. A post-workout check-in asks effort 0–10 unless the workout has
  Apple's effort score, which it states instead (a run without one waits 15
  minutes for it); lifts add "Anything you changed or skipped?".
- **Joint questions come only from tracked injuries** (`injury_phases_v1`),
  and only when the workout loaded that body part (Hevy exercises for lifts,
  the library's running entries for runs). No tracked concern loaded means no
  joint question and no morning check. See [INJURY_PHASES](INJURY_PHASES.md).
- **Missing-workout questions** come from the published schedule, not the live
  Calendar: a tracked run or lift with nothing synced by the later of 20:30 or
  90 minutes after it ends.
- **Watch workouts update when the phone syncs or opens the app.**
- **Feature flags** can be set in `trainer.toml` or overridden with environment
  variables / repository variables (`WORKOUT_REVIEWS_ENABLED`,
  `BODYWEIGHT_PROMPT_ENABLED`, `FOOD_LOG_REMINDER_ENABLED`,
  `RUN_INTENSITY_HEADS_UP_ENABLED`).
