# Getting Started (Self-Hosting Open Trainer)

Run your own private Open Trainer stack in about 10 minutes on a free-tier database and web host—no Mac or Xcode required once you have the OpenTrainer TestFlight invite.

Nothing is shared between users: your health data lives strictly in **your** PostgreSQL database behind **your** upload server.

## 1. Create a PostgreSQL database (Neon Free recommended)

1. Create a free project at [Neon](https://neon.tech) (or any PostgreSQL 16+ database).
2. Copy the **pooled** `DATABASE_URL` connection string (for the web server) and **direct** connection string (for migrations, or use the same URL on standard Postgres).

## 2. Configure locally and run migrations

```bash
git clone https://github.com/<owner>/open-trainer.git
cd open-trainer
python3 -m venv .venv && source .venv/bin/activate
pip install ".[server]"

cp trainer.example.toml trainer.toml
cp .env.example .env
```

Edit `trainer.toml` with your `athlete.id`, `athlete.name`, `athlete.time_zone`, and `athlete.units` (`lb` or `kg`), and put `DATABASE_URL=...` into `.env`.

Apply the schema and create your athlete row:

```bash
trainer migrate --apply
psql "$DATABASE_URL" -c "INSERT INTO athlete (athlete_id, name, home_tz, current_tz) VALUES ('<your-athlete-id>', '<Your Name>', 'America/Los_Angeles', 'America/Los_Angeles') ON CONFLICT DO NOTHING;"
trainer selfcheck
```

## 3. Deploy the upload & companion server (Render Free or Docker)

The companion iOS app talks to `trainer.server:application` over HTTPS:

- `GET /v1/status` — verifies connection & athlete preferences
- `POST /v1/health/batches` — imports Apple Health workouts, sleep, daily metrics & body mass
- `GET /v1/training/week` — serves your full approved coaching week
- `GET /v1/training/running-workouts` — serves Apple Watch WorkoutKit run intervals
- `GET /v1/checkins/pending` & `POST /v1/checkins/reply` — native in-app post-workout check-ins
- `POST /v1/bodyweight` — native in-app daily weigh-ins
- `POST /v1/profile` — optional birthday (year, month and year, or full date) and sex
- `GET /v1/exercises`, `POST /v1/lifts/workouts` & `GET /v1/lifts/history` — native lift tracker
- `GET /v1/runs/history` — run history for the app's History screen
- `GET /v1/nutrition/today` & `POST /v1/nutrition/log` — food notes and today's totals ([NUTRITION](NUTRITION.md))
- `GET /v1/nutrition/reports` — the app's food report for each finished day
- `GET /v1/metrics/overview` — the Metrics screen (same data as `trainer query metrics`)

### Option A: Render Free Tier
1. Fork `open-trainer` on GitHub and connect it in [Render](https://render.com) as a Web Service (copy `render.example.yaml` or configure directly).
2. Build command: `pip install ".[server]"`
3. Start command: `gunicorn trainer.server:application --bind 0.0.0.0:$PORT --workers 1 --threads 4 --timeout 120 --limit-request-line 4094`
4. Health check path: `/healthz`
5. Set environment variables: `DATABASE_URL`, `HEALTH_UPLOAD_ATHLETE` (your `athlete.id`), and `HEALTH_UPLOAD_TOKEN_SHA256` (generated in step 4).

> Free Render instances sleep after 15 minutes of inactivity and take ~30–50 seconds to wake up. OpenTrainer queues uploads and check-in replies offline and retries automatically, so cold starts are handled seamlessly.

### Option B: Docker (Fly.io, Railway, Raspberry Pi, etc.)
Build and run the included `Dockerfile` with `DATABASE_URL`, `HEALTH_UPLOAD_ATHLETE`, and `HEALTH_UPLOAD_TOKEN_SHA256`.

## 4. Pair the OpenTrainer iPhone app

Run the built-in pairing helper with your deployed HTTPS URL:

```bash
trainer pair --url https://<your-service>.onrender.com
```

1. Copy the printed `HEALTH_UPLOAD_TOKEN_SHA256=...` value into your server's environment variables and redeploy. Never commit the raw device token.
2. Open **OpenTrainer** on iPhone (installed via TestFlight), tap **Scan QR Code**, and scan the QR code in your terminal.
3. Tap **Test Connection**, grant Apple Health access (and optional Apple Watch scheduling access), and run your first sync (or a one-time 90-day historical backfill).

Birthday and sex are optional. Leaving them blank is never an error; they only
unlock the strength, DOTS and VO2 max percentiles in Metrics. A year alone or a
month and year is enough.

## 5. Start coaching

Open the repository in your coding agent (Claude Code, Codex, Antigravity, etc.). The included `.agents/skills/` teach the agent how to review workouts (`trainer query`), plan your week, and publish approved sessions (`trainer publish`).

Discord and Hevy are completely optional—native in-app check-ins and weigh-ins work directly against your upload server with zero Discord setup required. If you add Discord later, `trainer checkins --initialize` keeps the check-ins and weigh-ins already recorded in the app.
