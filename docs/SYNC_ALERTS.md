# Source-sync alerts

The existing workout-review worker evaluates deterministic source-sync incidents
in sync_alerts_v1 in bot_state. Alerts make no coaching decisions: the coaching
session proposes those and the athlete approves them. No new scheduler, external
monitoring service or cloud model is added. Existing worker
scheduling determines when observations/delivery happen, not an exact-time SLA.
Alerts cannot report a total worker/database outage while that worker cannot run.

## Notification rules

- HealthKit: use generated_at from the latest successfully imported direct-upload
  receipt. An old export re-upload does not renew freshness. 8 waking hours
  without a fresh export start a silent suspicion (configurable via
  `health.stale_waking_hours` / `HEALTHKIT_STALE_WAKING_HOURS`). Waking hours are
  those outside review quiet hours in the published travel timezone, because a
  locked phone rarely uploads overnight. Example: with the last upload at 10:00,
  the alert arrives soon after 18:00; with the last upload at 21:00, soon after
  15:00 the next day.
  Repeated server-side upload failures (`import_failed`, `service_unavailable`,
  or `schema_mismatch`) start a suspicion immediately instead of waiting.
  That takes at least two failures since the last successful import, spread over at
  least 5 minutes so one upload's quick retries don't count as an outage. A schema
  mismatch can't clear by itself, so it skips the 5 minutes.
- Hevy: last completed sync must be at least 24 hours old, with at least two failed
  attempts after that success. Zero-workout/zero-new-row successful syncs count.
  Missing attempts alone are unknown, not proof that the Hevy source failed.
- Confirm the suspicion on another worker observation at least 10 minutes later for
  HealthKit (in practice the next 15-minute check) and 6 hours later for Hevy.
  Healthy data cancels an unsent suspicion. Unknown evidence breaks confirmation.
  No sleep/nap, ring completion or expected-workout inference participates.
- Use existing review quiet hours (default 22:00–08:00), in the published travel
  timezone. Re-evaluate source evidence before delivering a queued alert.
- Each source incident gets one owner mention. Persist a send claim before POST;
  stable nonce and bot-authored history markers recover interrupted delivery.
  A missing history match after an ambiguous POST never authorizes a second POST.
  Only a definite 429 rejection returns to pending. An uncertain incident remains
  visible in preview/log status for reconciliation. Do not reset a sent or
  uncertain incident to force a retry.
- Recovery edits the original message without any mentions. A relapse before
  24 hours of observed health updates that same message silently, with one
  exception: a phone that uploads and then goes silent for the full limit again is a
  new outage and gets a new mention. After a healthy
  observation at least 24 hours after recovery, close/rearm the incident. A new
  outage still needs its own confirmation. An unsent suspicion can be
  cancelled immediately; it never produced a user notification.
- Expected offline time must be explicitly configured. Do not infer it from a trip
  or suppress all travel alerts. Offline time counts toward neither
  the waking-hours limit nor confirmation. Only a newer export resolves an alert
  that was already sent; a snooze or timezone change does not.

Messages distinguish missing phone uploads, rejected uploads and failed server
imports, or a Hevy server sync problem. They include the last source success in
local time, implications and an appropriate action. No source health rows, error
bodies, credentials or arbitrary source prose enter messages or cloud logs.

## Operation

Use `python scripts/sync_alerts.py` with the private .env (global --env-file,
--athlete and --output before the command). Discord scope comes from existing
review state unless explicitly supplied in environment; mismatches stop delivery.
Inputs, previews and private receipts do not belong in Git.

- `preview`: read-only evaluation; no Discord calls, imports or state writes.
  Before activation it uses a hypothetical enabled_at of now. Future runs persist
  real suspicion observations; this preview alone cannot earn confirmation.
- `enable`: validate the existing Discord channel, initialize/enable durable state;
  sends no test message. Requires explicit authorization for these alerts.
- `disable`: stop delivery and discard unsent suspicions; retain sent/uncertain
  incidents so re-enabling cannot resend an already delivered or ambiguous alert.
- `offline --until ISO_TIMESTAMP`: require an aware future timestamp; `--until clear`
  resumes normal observation. Setting offline time cancels unsent suspicions
  immediately; sent/uncertain incidents remain available for reconciliation.
- `run`: perform one tick under the same pooler-safe singleton lock used by the
  existing worker. The cloud worker invokes it through sync_alerts.tick instead.

Only the sync_alerts_v1 JSON key is written, preserving program, strategy and
feedback state. CLI configuration and worker ticks share the existing review lock.
Normal alert failures do not prevent workout check-ins from being attempted, and
normal review failures do not prevent source alerts from being attempted.

## The Pi and GitHub fallback

The check-in and ingestion jobs can run on an always-on host (such as a
Raspberry Pi), with GitHub Actions workflows as the fallback. This is separate
from the source-sync incidents above and has its own state, `pi_fallback_v1` in
`bot_state` (`src/trainer/job_heartbeat.py`).

- Every real run of either job records the machine (`TRAINER_RUNNER`), times and
  success in the `job_heartbeat` table (`src/trainer/migrations/007_job_heartbeat.sql`).
  Previews, `--initialize` and runs that find another run holding the job's lock
  record nothing. A recording failure never fails the job.
- A scheduled GitHub run first calls `scripts/pi_recently_ran.py JOB` with only
  the Postgres driver installed. It skips when the Pi did that job successfully
  within its window (check-ins: 45 min; ingestion: since the latest 01:23/13:23
  UTC slot whose 2-hour grace has passed, counting runs up to 10 min early).
  Anything else, including any error, means GitHub runs the job as before. A
  hand-started workflow always runs and records `github_manual`.
- Each check-in run, on either machine, compares the runs. GitHub has taken over
  a job when its latest scheduled run came after the Pi's last success at that
  job and the Pi was already outside that job's window (the same one the skip
  check uses) when that GitHub run started. So a GitHub run that happened only
  because the skip check failed, or that won the job's lock while the Pi was on
  time, never alerts. Likewise, stale direct-push Apple Health uploads are
  reported as `stale` by `trainer ingest` without failing the runner's
  heartbeat (since `sync_alerts_v1` owns HealthKit freshness alerts), and when
  the Pi ran on schedule and failed a job that GitHub also failed, it is treated
  as a shared upstream error rather than a Pi takeover. GitHub runs from before
  the Pi first ran a job don't count, and a job the Pi has never run isn't a
  takeover. The athlete gets one message, with a mention, when GitHub takes
  over ("The Pi missed its runs (...); GitHub took over."), and one without a
  mention when the Pi has every job back. If another job is taken over while the
  takeover message is still waiting, the message names it too. Nothing is sent
  before the Pi has run at all, and nothing on every run.
- Messages wait for the end of review quiet hours. If the change undoes itself
  before its message went out, neither message is sent. The send claim is saved
  before the POST, with a Discord nonce; only a definite 429 is retried, so an
  uncertain send is never repeated.
- To see the state, read `pi_fallback_v1` (mode `pi` or `github`, the jobs taken
  over and the last message's delivery) or query `job_heartbeat`.
