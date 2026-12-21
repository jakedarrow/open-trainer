# Contributing to Open Trainer

Thank you for helping improve Open Trainer!

## Workflow

1. Fork this repository and create a topic branch from `main`.
2. Keep pull requests focused on one clear change.
3. Run tests and linting before opening a PR:

   ```bash
   python -m unittest discover -s tests -t . -q
   ruff check .
   ruff format --check .
   ```

4. All changes to `main` go through pull requests with passing CI and
   maintainer review.

## Privacy and test data

- **Never commit real athlete data** in code, skills, docs, or test fixtures:
  no personal health metrics, injury histories, real Discord IDs, emails,
  deployment URLs, or credentials.
- All tests must run cleanly offline using synthetic fixtures (with optional
  isolated PostgreSQL integration tests gated on `TRAINER_TEST_DATABASE_URL`).

## Database migrations

If your change modifies the PostgreSQL schema, follow [docs/DATABASE.md](docs/DATABASE.md):

1. Add the next numbered file under `src/trainer/migrations/` (never edit an
   existing migration).
2. Include `-- works-with: NNN` so the previous release remains compatible for
   safe rollbacks (expand-then-contract).
3. Update `src/trainer/migrations/CHECKSUMS` (`shasum -a 256 <file>`).
4. Note the migration clearly in your PR description.

## Coding agent rules

Automated coding sessions opening PRs on this repository follow the same rules:
no personal data, passing tests and ruff, and external contributor PRs are
merged only after explicit maintainer approval.
