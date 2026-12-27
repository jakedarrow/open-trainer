# Open Trainer

**A personal training toolkit for coding agents.** Builds your training plan, adapts it to your workouts and recovery, and syncs approved sessions to your calendar and training apps.

[![CI](https://github.com/jakedarrow/open-trainer/actions/workflows/ci.yml/badge.svg)](https://github.com/jakedarrow/open-trainer/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%20%7C%203.13-3776ab?logo=python&logoColor=white)](https://www.python.org/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16%2B-336791?logo=postgresql&logoColor=white)](https://www.postgresql.org/)
[![License: MIT](https://img.shields.io/badge/license-MIT-2ea44f)](LICENSE)

## How it works

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/workflow-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/workflow-light.svg">
  <img alt="Open Trainer workflow: Your data flows into PostgreSQL, your coding agent drafts your week, you approve, and approved sessions sync to your calendar, training app, and watch." src="docs/assets/workflow-light.svg">
</picture>

- **Training history:** pulls workouts, sleep, and recovery metrics into PostgreSQL.
- **Post-workout check-ins:** prompts you in Discord to log effort, pain, and session notes.
- **Minimalist diet & weight tracking:** tracks bodyweight trends and range-based protein/calorie logs from quick Discord weigh-ins and plain-text meal summaries (no smart scale or food weighing).
- **Weekly planning:** review workouts and plan weeks with your coding agent using your training history and calendar.
- **Calendar & app sync:** syncs approved sessions to your calendar, lifting app, and watch.

## Current integrations

These are the integrations supported today. PRs adding other wearables, lifting apps, or calendars are welcome.

| Category | Supported today | Notes |
|---|---|---|
| **Health & sleep** | Apple Health (any device syncing to HealthKit) | Uploaded by the companion iPhone app. Currently requires **macOS and Xcode** to build and re-sign onto your device; no Mac needed once the TestFlight build is available. |
| **Lifting app** | Hevy | Requires a **Hevy Pro** subscription for API access. |
| **Calendar** | Google Calendar | Read and updated through your coding agent's Calendar connector. |
| **Watch workouts** | Apple Watch (WorkoutKit) | Delivers approved structured run intervals via the companion iPhone app. |
| **Check-ins** | Discord | Optional bot for post-workout replies, weigh-ins, and food reminders. |
| **Database** | PostgreSQL 16+ | Local Postgres, Neon, Supabase, or self-hosted. |

## What's next

- **TestFlight companion iOS app:** install and sync Apple Health and Apple Watch run intervals directly on iPhone without macOS or Xcode.
- **More integrations:** additional wearables (Fitbit, Garmin), lifting apps, and calendar providers.
- **Automated food logging:** parse Discord meal summaries directly into the food log with less manual work.
- **Dedicated chat interface:** interact with the trainer directly instead of through a coding agent.

## Quickstart

Requires Python 3.12 or 3.13 and a PostgreSQL database. Apple Health and Apple Watch sync currently also require **macOS and Xcode** to build and periodically re-sign the companion iPhone app (this macOS dependency goes away once TestFlight distribution is live).

```bash
pip install ".[server]"
cp trainer.example.toml trainer.toml   # non-secret settings (gitignored)
cp .env.example .env                   # DATABASE_URL, HEVY_API_KEY, DISCORD_BOT_TOKEN
trainer migrate --apply
trainer selfcheck
```

## CLI & layout

<details>
<summary>All 16 <code>trainer</code> commands</summary>

| Command | Purpose |
|---|---|
| `trainer query` | Read-only queries (`plan`, `goals`, `workouts`, `recovery`, `runs`, `adherence`, `progression`, `weight`, `nutrition`, `injuries`, `exposure`, `options`, `handoff`) |
| `trainer publish` | Validate, stage, sync Hevy, verify Calendar readback, and commit an approved program |
| `trainer ingest` | Import Hevy workouts and verify direct Apple Health upload freshness |
| `trainer checkins` | Run Discord check-ins, sync alerts, weigh-in prompts, and food reminders |
| `trainer migrate` | Inspect, apply, baseline, or rebaseline PostgreSQL migrations |
| `trainer selfcheck` | Verify imports, settings, and database compatibility |
| `trainer strategy` | Record an approved macrocycle strategy revision |
| `trainer environment` | Record available training locations, equipment, and constraints |
| `trainer injury` | Track and update injury phases |
| `trainer food` | Manage the portion library and food log |
| `trainer replies` | List check-in replies nobody has dealt with, and close them with an outcome |
| `trainer discord` | Search Discord channel history and attach confirmed missed replies |
| `trainer sync-alerts` | Preview, enable, disable, or pause source-sync alerts |
| `trainer import-feedback` | Backfill unthreaded plain Discord messages as workout feedback |
| `trainer pi-recently-ran` | Exit `0` when the primary runner completed a scheduled job within its window |
| `trainer check-hevy-names` | Validate library exercise titles against the Hevy catalog |
| `trainer backfill-bot-state` | Backfill relational mirror tables from `bot_state` JSONB |

</details>

<details>
<summary>Repository layout</summary>

```text
open-trainer/
├── src/trainer/           # Package, 16 CLI commands, squashed schema, exercise library
├── .agents/skills/        # Coaching skill (SKILL.md router + per-job references)
├── docs/                  # 17 technical and coaching guides
├── tests/                 # Offline & PostgreSQL tests on synthetic fixtures
├── trainer.example.toml   # Non-secret settings template
└── .env.example           # Secret environment variables template
```

</details>

## Documentation

- **Core:** [Architecture](docs/ARCHITECTURE.md) · [Database Migrations](docs/DATABASE.md) · [Queries & Handoffs](docs/TRAINER_QUERIES.md)
- **Coaching:** [Trainer Skills](docs/TRAINER_SKILLS.md) · [Progression](docs/PROGRESSION.md) · [Exercise Library](docs/EXERCISE_LIBRARY.md) · [Exercise Selection](docs/EXERCISE_SELECTION.md) · [Training Strategy](docs/TRAINING_STRATEGY.md) · [Injury Phases](docs/INJURY_PHASES.md)
- **Integrations:** [Coaching Publication](docs/COACHING_PUBLICATION.md) · [Direct Apple Health Upload](docs/DIRECT_HEALTH_UPLOAD.md) · [Watch Running Workouts](docs/WATCH_RUNNING_WORKOUTS.md) · [Garmin Workouts](docs/GARMIN_WORKOUTS.md) · [Scheduled Ingestion](docs/CLOUD_INGESTION.md)
- **Daily loop:** [Post-Workout Reviews](docs/POST_WORKOUT_REVIEWS.md) · [Bodyweight & Reminders](docs/BODYWEIGHT.md) · [Protein & Food Log](docs/NUTRITION.md) · [Sync Alerts](docs/SYNC_ALERTS.md)

## Contributing & security

Contributions are welcome via forks—see [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md). All tests run offline on synthetic fixtures; never commit personal health data or credentials.

## License

MIT — see [LICENSE](LICENSE).
