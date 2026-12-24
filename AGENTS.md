# Open Trainer

An AI-assisted personal training toolkit: health and workout data sync into
PostgreSQL, scheduled jobs run check-ins, and an agent coach reads live data and
publishes approved training plans to your calendar, workout log, and watch.
`docs/ARCHITECTURE.md` maps the system layout.

## Coaching

- Use `.agents/skills/trainer/SKILL.md` (with per-job references in
  `.agents/skills/trainer/references/` and guides in `docs/`).
- Athlete-specific preferences and constraints live in PostgreSQL (`trainer query
  goals` and `injuries`).
- Get explicit athlete approval before publishing plan changes, and never commit
  personal health data, credentials, or query outputs.

## Development

- Installable package lives in `src/trainer/` (`docs/ARCHITECTURE.md`).
- Test and lint: `python -m unittest discover -s tests -t . -q`, `ruff check .`,
  and `ruff format --check .`.
- Schema changes use numbered migrations applied before deploy (`docs/DATABASE.md`).
- Outbound message templates follow `docs/VOICE.md`.
- Never commit real athlete data, personal identifiers, or secrets into code,
  skills, docs, or test fixtures.
