# Changelog

All notable changes to Open Trainer are documented here.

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
