# Changelog

All notable changes to Open Trainer are documented here.

## Unreleased

- The app can show a food report for each finished day: whether protein was on
  target, how far off, what to add today and what was counted
  (`GET /v1/nutrition/reports`).
- A food note typed in the app in the morning can be logged for the day before.
- No database migrations.

## v0.1.7 — Shorter replies to urgent symptoms

- The answers to urgent symptoms are one to three short sentences that sound like a
  coach, in Discord and in the app.
- "cant breathe" and "cant put weight on it" are caught without the apostrophe.
- No database migrations.

## v0.1.6 — Emergency symptoms get a real answer

- A check-in reply that describes an emergency or serious injury (chest pain, fainting,
  a joint that can't take weight) now gets an answer that says to stop and get seen,
  even in quiet hours, instead of the usual acknowledgement. `trainer replies list` shows
  it first as `urgent`.
- Check-ins and workout notes sent from the app get the same answer in the response, as
  `urgent`. Showing it needs an app update.
- No database migrations.

## v0.1.5 — iPhone app API and metrics

- The server has an API for the OpenTrainer iPhone app: the approved week, check-ins,
  bodyweight, food notes, lift logging, run history and an optional birthday and sex.
  `trainer pair` connects a phone. `docs/GETTING_STARTED.md` covers self-hosting.
- `trainer query metrics` and the app's Metrics tab show training load, strength,
  balance and how lifts compare. Comparisons stay hidden without a birthday, sex or
  bodyweight. The General Pop and Trained curves are labelled estimates.
- Food notes typed in the app are listed by `trainer query nutrition` until
  `trainer food log` saves them.
- Discord check-ins skip workouts already answered in the app, and scheduled jobs no
  longer overwrite what the app saves while they run.
- No database migrations.

## v0.1.4 — Every check-in reply gets dealt with

- `trainer replies` lists check-in replies nobody has dealt with and closes each with
  an outcome. It points out possible pain that no tracked concern covers, as a
  question for the athlete; nothing is tracked automatically.
- `trainer query feedback` and `symptoms` stop returning an old reply once it is
  closed. New fields: `open_replies`, `handled`, and `review_status: reviewed`.
- No database migrations.

## v0.1.3 — Lifts matched by routine, clearer weights

- `trainer query adherence` matches a lift to the routine it names, so swapped,
  early or late sessions are compared with the right prescription and no longer
  count as missed. New fields: `moved_from`, `moved_sessions`. Publishing now stores
  each routine's title.
- Progression rules: every main lift's Hevy note gives a reason, a way up and a
  ceiling; a lighter weight says what earns it back; a prescription the athlete has
  gone past twice is changed, not repeated.
- No database migrations.

## v0.1.2 — Food-log reminder fix

- The evening food-log reminder is no longer skipped because of a morning
  #nutrition post, which is usually yesterday's food. Only posts from local noon
  on count as today's log.
- `docs/POST_WORKOUT_REVIEWS.md` now describes the check-in schedule and concern
  questions as they work.
- No database migrations.

## v0.1.1 — Faster, more accurate sync alerts

- Missing HealthKit uploads alert after 8 waking hours (time outside quiet hours)
  instead of 54 clock hours. Configure with `health.stale_waking_hours`. A phone
  that uploads once and goes silent again gets a new alert.
- Persistent server-side upload failures alert at the next check. Uploads refused
  for a schema or settings problem are now recorded.
- New `GET /readyz` checks upload settings and database schema. Point
  `ops.upload_health_url` at it; `/healthz` remains a liveness check.
- A stale phone upload no longer fails `trainer ingest` or looks like a runner
  outage, and a takeover ends only when the primary runner succeeds.
- `trainer food log-correct` replaces a logged message's items and keeps the
  earlier version. The evening food-log reminder is shorter.
- The four coaching skills are now one `trainer` skill with a reference file per
  job. New message style guide in `docs/VOICE.md`.
- No database migrations.

## v0.1.0 — Initial Public Release

- Installable `trainer` Python package and CLI (`trainer query`, `publish`,
  `ingest`, `checkins`, `migrate`, `selfcheck`, `strategy`, `environment`,
  `injury`, `food`, `discord`, `sync-alerts`, `import-feedback`,
  `pi-recently-ran`, `check-hevy-names`, `backfill-bot-state`).
- Unified TOML configuration (`trainer.toml`) with environment overrides.
- Checksummed PostgreSQL migration runner with expand-then-contract version
  compatibility and squashed `001_initial_schema.sql` baseline.
- Direct Apple Health upload WSGI server (`trainer.server:application`) and
  Apple Watch running workout delivery.
- Generalized coaching skills in `.agents/skills/` and curated documentation.
