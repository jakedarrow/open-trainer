# Security Policy

## Handling secrets and personal data

- Secrets (`DATABASE_URL`, `HEVY_API_KEY`, `DISCORD_BOT_TOKEN`,
  `HEALTH_UPLOAD_TOKEN_SHA256`) live exclusively in environment variables or
  local `.env` files—never in `trainer.toml` or source control.
- CI workflows run on `pull_request` with zero repository secrets.
- When reviewing external pull requests locally, never check out or run
  untrusted PR code inside a directory containing `.env`, `token.json`, or
  `credentials.json`.

## Reporting a vulnerability

If you discover a security issue, please report it privately via GitHub
Security Advisories rather than opening a public issue.
