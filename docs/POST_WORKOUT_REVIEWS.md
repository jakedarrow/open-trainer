# Discord workout review loop

The worker is a scheduled job, not a real-time chat server. You supply the
schedule in your own deployment: an always-on host (such as a Raspberry Pi) every
15 minutes, with a GitHub Actions workflow every 30 minutes as the fallback.
GitHub can start scheduled jobs hours late, so on Actions alone check-ins and
acknowledgements may arrive late, and a next-morning check is skipped if no run
happens inside its window. Neither needs the Mac to be awake. No new paid hosting
service, model provider, or iPhone permission is required. Existing HealthKit
upload and Watch scheduling are unchanged.

## Behavior

- New completed runs and lifts after explicit initialization produce one short
  check-in in the existing coach-channel. Historical workouts are excluded.
- Late syncs still get a check-in. The 48h window starts when the worker
  first sees the workout (`discovered_at`), not when it ended, so a run that
  reaches PostgreSQL days late is still asked about. A workout more than 24h late
  gets "It only just synced, so answer as best you remember." Workouts that
  arrive more than 7 days after they ended get no check-in. Legacy sessions
  without `discovered_at` keep the end-time window.
- Catch-up check-ins. When two or more post-workout check-ins are
  waiting to go out in the same worker run (an upload gap, a late job run, or
  a lift and run on the same evening), `combine_catch_up()` sends one message
  instead. It lists the workouts newest first (at most 4, then "and N more"),
  asks effort for the newest workout without Apple's effort score only (see
  below), asks once about each tracked joint and which
  workout bothered it, how they feel today, and whether anything else happened.
  If the oldest workout ended inside a HealthKit upload gap of at least two days
  that a sync alert was sent for (between the last upload and `healthy_since`), it opens with
  "Your phone hadn't synced for a few days". A post past its 48h window is
  expired, not folded in. A run-intensity heads-up for a covered run is
  carried into the catch-up. The
  replaced entries stay in the outbox as `combined` with `combined_into`, so
  they are never re-queued. An unsent catch-up is rebuilt when more workouts
  arrive. A reply, Reply or plain message, is saved on every covered workout
  (`catch_up` lists them) and counts as one open check-in, so it never
  triggers the "which workout?" question. Effort is saved on the workout the
  catch-up asked about (`effort_asked_for`; the newest for older catch-ups),
  or on the workout whose day the sentence names ("Saturday felt
  rough, effort 7").
  Like other multi-question prompts it must be labelled, so "Saturday was a
  7" is not saved as effort. `wrong` undoes the answer on all of them. A
  covered on-time run still gets its next-morning check. A single check-in is
  unchanged.
- Check-ins answered in the iPhone app (`POST /v1/checkins/reply`) are not
  asked again on Discord: the unsent Discord prompt is expired with
  `answered_in_app`. An unsent catch-up covering that workout is dropped and
  its other workouts are asked again (one rebuilt catch-up, or one check-in
  each); workouts already covered by a sent catch-up are not re-asked. A
  Discord reply to a sent catch-up skips workouts answered in the app, and
  no effort follow-up is sent for one.
- Apple's effort score. When a workout has Apple's score (columns
  `effort_score_estimated`, Apple's estimate, and `effort_score_user`, the athlete's
  own Watch rating), it is saved on the session as `effort_scores` and the
  check-in states it ("Apple rated this run 6/10." or "You rated this run 7/10
  on your Watch; Apple estimated 6.") instead of asking effort. It asks only
  about tracked joints, other soreness or symptoms and anything else. A
  catch-up lists the score beside each scored workout, asks effort only for
  the newest unscored one and, with none unscored, asks no effort. The
  acknowledgement never sends "What was your overall effort?" for a scored
  workout. A reply's effort is still saved in `feedback` and never replaces
  Apple's score: `trainer query feedback` shows each session's `effort` with its
  `value`, `source` (`watch_rating`, then `apple_estimate`, then `athlete_reply`)
  and all three values. Workouts without a score are asked as before.
  Timing: the score can reach PostgreSQL after the run. A run without one waits 15
  minutes after it ends (`SCORE_WAIT`) before its check-in is queued. A queued
  but unsent check-in or catch-up is rewritten when the score arrives, an
  unsent acknowledgement drops its effort follow-up, and scores are refreshed
  before replies are read. A check-in already sent stays as it was; the reply
  is kept beside the score. A later row without a score never clears one.
- Hevy is refreshed each run under the ingestion lock. HealthKit is read from
  the existing authenticated upload results in PostgreSQL. Apple-only lifts wait 90
  minutes for Hevy; overlapping Hevy/HealthKit sessions are combined by activity
  kind and at least 70% temporal overlap. Identifiers remain as source aliases.
- Running duration is compared with the typed, explicitly approved Watch run
  for that local date. It does not claim interval, pace, or HR compliance.
- Discord **Reply** on a check-in or its acknowledgement always works.
  Only the configured athlete user ID in the configured channel is accepted;
  other users and bots never become workout feedback.
- Plain (non-Reply) messages follow `src/trainer/feedback_routing.py`; see
  "Plain channel messages" below. With no open check-in they are ignored, so
  general chat never becomes workout feedback.
- Optional run-intensity heads-up (off by default). When enabled and the shared
  src/trainer/run_intensity.py check rates a run `harder_than_prescribed`, one sentence is
  added to that run's existing post-run check-in, for example "Heads-up: avg HR
  was 12 bpm above your recent easy runs. Did it feel harder than easy?". No new
  standalone message is sent, sent or in-flight messages are never edited, each
  check-in is checked once, and a database error just sends the check-in without
  it. The verdict is saved on the session as `intensity_check`. It is
  information for the athlete and the coach, not a plan change. Use
  `trainer query runs --days 14` for the full verdicts and receipts.
- Exact reply text, phase, timestamp, Discord ID, and explicit effort 0–10 are
  saved against the session in PostgreSQL. Pain scores are not parsed as effort.
  Symptoms are preserved as self-report, never inferred to mean injury clearance.
- A short acknowledgement contextualizes effort and records a review status.
  It does not modify the plan, Hevy, Calendar or Watch prescriptions. This is
  structured feedback collection and conservative templated feedback, not a
  new general-purpose AI coach. Full next-session recommendations still need
  coach review, using the saved workout and response evidence.
- Injury questions come only from the injury tracker (`docs/INJURY_PHASES.md`):
  a check-in asks about a tracked concern only when the workout loaded it,
  worded by its phase (protect, reintroduce, rebuild). Lifts match their Hevy
  exercises against the record's `loads`; runs count as loading a concern when
  any `ex_running_*` library entry matches (the ankle matches through
  `ex_running_trail`). A lift with no Hevy exercises loads nothing. The session
  keeps a `tracked_concerns` snapshot (phase when asked, loaded exercises), and
  each answer to its post/morning check-in saves `concern_ids`. The `injuries`
  query lists those as `checkin_evidence` (workout and feedback refs to cite).
  Nothing advances or clears a phase without the athlete's OK through
  `trainer injury`. A workout that loaded nothing tracked gets an
  effort question only (or, with Apple's score, a symptoms question) and no
  morning check.
- Workouts that loaded a tracked concern get a next-morning question about it at the athlete's saved local time:
  weekdays 05:30 and weekends 06:00 by default. The following day's published
  location supplies the time zone when traveling; otherwise the workout zone
  is retained. Local calendar times follow daylight saving changes.
  Late imports combine post-run and morning questions; volunteered
  morning feedback naming every tracked area it loaded suppresses a redundant question.
- At the later of 8:30 p.m. or 90 minutes after the published session end,
  missing workout data triggers a neutral train/move/skip/still-syncing question.
  It reads the approved publication receipt, not live arbitrary calendars.
  It covers tracked runs and lifts: every planned one unless published with
  `track_completion: false` (see COACHING_PUBLICATION.md).
- Quiet hours are 10 p.m.–8 a.m. in the current approved published location,
  when traveling across time zones. The requested morning prompt and acknowledgements to
  morning replies are exceptions during their delivery window. The weekday
  morning window targets 05:30 and ends at 09:00: a delayed prompt may still
  arrive before 09:00, even if he has already put his phone away at work. Missing morning replies are still
  unknown, never symptom clearance. Weekend morning prompts can catch up during
  the day until overnight quiet hours. Other pending notifications wait. Prompts expire 48h after the workout syncs;
  missing-workout prompts expire after their scheduled date. No generic daily
  morning briefs, repeated unanswered nudges, or automatic approval from silence.

## Plain channel messages

The athlete often types in the channel instead of using Reply. A check-in is *open*
while its prompt (post, morning or missing) has been delivered, is under 48h old
and has no answer yet. Lines within 30 minutes of an answer still count as part
of it, and an acknowledgement that asked "What was your overall effort?" stays
open for 12h so a bare `6` is saved as effort. That follow-up is never sent for
a workout with Apple's effort score.

- **Exactly one open check-in:** the message is saved to that session exactly
  as a Reply would be (same text, phase, effort parsing and review status) and
  marked `routing: single_pending`. The acknowledgement starts "Saved that to
  Thursday's run (Nov 26)… Reply 'wrong' to undo." Several lines in one run
  share one acknowledgement.
- **`wrong`** (the whole message, any case) within 24h undoes the most recent
  auto-saved group: the feedback is removed, the session's previous review
  status is restored, the messages are kept under `plain_feedback.unassigned`
  (reason `undone`), and a short confirmation is sent. A bare `wrong` with
  nothing to undo is never saved as feedback.
- **More than one open check-in:** nothing is saved. One short question lists
  the open sessions as A, B, … and asks for the letter, a label such as
  "Thursday run", or a Reply on the right check-in. Held messages (and any
  further plain messages while the question is open) are attached once the athlete
  answers. A label that fits two sessions (for example "Thursday" for a run and
  a lift) is not treated as an answer. Unanswered questions expire after 48h
  and the messages stay unassigned (`clarification_unanswered`); silence never
  picks a session.
- **No open check-in:** ignored, as before.
- A weigh-in such as `182.4 lb` or `195.5 this morning!` is never routed to a
  workout, whether it's plain or a Reply to a check-in. The test is
  `bodyweight.is_weight_message`, the same one that records weigh-ins. A message
  that mixes a weight with workout news ("196 and the run felt great") is routed
  as feedback like any other; the weigh-in job asks the athlete to send the weight alone.

Acknowledgements and questions are normal replies: they obey quiet hours, the
pre-send outbox claim and the 48h prompt expiry. Each Discord message ID is
processed once (`processed_replies`), so re-runs are idempotent. State lives
under `plain_feedback` in the same JSON key; no migration.

### Backfill of earlier plain messages

`python scripts/import_unthreaded_feedback.py --days 14` lists past plain
messages that the same rule would have mapped to exactly one check-in, and counts
the ambiguous and unmatched ones. It reads PostgreSQL and Discord history only and
writes nothing. `--commit` saves the listed messages as feedback
(`routing: backfill_unthreaded`) under the worker lock; it never sends Discord
messages. Review the dry-run list with the athlete before committing. Messages newer
than the worker's cursor are left to the live worker.

## Urgent replies

Every message the athlete sends in the check-in channel is first checked for signs that
need a doctor, not a training answer (`src/trainer/urgent_signs.py`). This covers Replies,
plain messages and chat that matches no check-in. Check-ins sent from the app get the same
answer in the response (`urgent`: `level` and `message`), and in Discord too. The rules are fixed text patterns, not a
model.

| Level | Examples | The answer says |
|---|---|---|
| `emergency` | Chest pain or pressure, fainting or nearly, trouble breathing, stroke signs | Stop; call 911 or the local number if it's happening or returns; otherwise see a doctor today |
| `today` | Can't put weight on it, a pop with swelling, a likely break or tear, a hit to the head, very dark urine, pain of 8/10 or more | Stop; doctor or urgent care today |
| `before_training` | Dizziness, unusual heartbeat, shortness of breath | Stop for today; get checked before the next session |

The reply is still saved, but this answer replaces the usual acknowledgement and effort
question. It goes out first and ignores quiet hours. For the next 24 hours, other
acknowledgements only repeat that it stands. `trainer replies list` shows it first, with
`urgent`, and closing it needs a note.

Limits: the job runs on a timer, so the answer can take as long as the time between runs,
and it says not to wait for one. The patterns can miss things, so no match does not mean
the athlete is fine. Messages in the food-log channel are not checked. Nothing changes the
program automatically.

## Dealing with replies

Every saved reply stays open until a coaching session closes it.

```
trainer replies list
trainer replies close ID [ID ...] --outcome nothing_needed
trainer replies close ID --outcome plan_changed --note "Moved rows to Friday"
trainer replies reopen ID
```

`list` is read-only: open replies, urgent ones first, then newest first (20 unless `--limit` says more; `open` is
the full count), with the workouts each was saved on. Parked notes the worker could not
place on a workout are included with `unassigned_reason`, except while its question is
still open.

| Outcome | Use it when |
|---|---|
| `nothing_needed` | Read it; no action follows. |
| `plan_changed` | It led to an approved change to the plan. |
| `concern_proposed` | The athlete was asked about tracking it, and answered. |
| `added_to_backlog` | It asks for a change to the trainer, now written down where those are kept. |

`--note` says what was decided. It is required unless nothing was needed and the reply
is not urgent and mentions no new pain. Closing saves `handled` on the reply and nothing else: no plan or
concern changes and no Discord message is sent. A later reply to the same workout is open
again. If the check-in job is running, `close` fails with `already_running`; try again.

`possible_pain` lists phrases that may be pain (`src/trainer/pain_mentions.py`), each
`tracked` (an active concern covers it), `untracked` (none does; `cleared_concern_ids`
names cleared concerns in the same place) or `unclear` (no body part named). It leans
towards asking, and it can miss things, so read the text. It never creates, changes or
clears a concern; that takes the athlete's agreement and `trainer injury`
([INJURY_PHASES](INJURY_PHASES.md)).

## Durable storage and delivery

Existing `bot_state.state.post_workout_review_v1` stores configuration, sessions,
raw feedback, ingestion aliases, cursor, and the message outbox. Its `sessions`
are also copied into the `checkin_session` table on every write (see `src/trainer/state_store.py`).
Its `morning_schedule` contains `weekday`, `weekend` and `weekday_deadline`
as local HH:MM strings. Unconfigured existing states retain their legacy
`morning_hour` (09:00 by default) until explicitly updated.
Only this JSON key is updated; other approval/planning keys are preserved.
All SQL is athlete-scoped. A pooler-safe transaction advisory lock serializes
workers; production concurrency is also limited by the workflow.

Each send is durably claimed **before** POST with a stable Discord nonce and
footer marker. An ambiguous response/crash is reconciled from Discord history;
if the message cannot be found it stays `uncertain` and the workflow reports
attention required, rather than risking repeated messages. Only a definite 429
is automatically requeued. This is intentionally not a claim of exactly-once
network delivery. Operators can inspect an uncertain outbox entry privately and
requeue only after confirming it was not delivered. Logs contain status/counts,
not credentials or athlete messages. Discord messages disable mass mentions.

## Setup and operations

The workflow is gated by `WORKOUT_REVIEWS_ENABLED=true`. It reuses DATABASE_URL
and HEVY_API_KEY and needs the existing DISCORD_BOT_TOKEN as an Actions secret.
Repository variables DISCORD_CHANNEL_ID and DISCORD_ATHLETE_USER_ID scope access.
Initialize once with `python scripts/run_workout_reviews.py --initialize` using
those same private environment values. This records an activation boundary and
latest message cursor without replaying chat/history. `--dry-run` performs no
imports, writes, or sends. Workflow dispatch defaults to dry-run; scheduled runs
perform real processing. Disable with WORKOUT_REVIEWS_ENABLED=false.
A scheduled run skips when the Raspberry Pi ran check-ins in the last 45 min; see
[SYNC_ALERTS](SYNC_ALERTS.md#the-pi-and-github-fallback).

To enable the run-intensity heads-up, set the repository variable
`RUN_INTENSITY_HEADS_UP_ENABLED` to `true`
(`gh variable set RUN_INTENSITY_HEADS_UP_ENABLED --body true`). The workflow
passes it to the worker; any other value or an unset variable keeps it off.
Disable with `gh variable set RUN_INTENSITY_HEADS_UP_ENABLED --body false`.
It only affects post-run check-ins created while it is on; nothing is re-sent.

The old Mac launch agent must remain stopped to avoid conflicting legacy daily
briefings and automatic-plan behavior. Its files remain available for reference;
it is not the runtime for this feature.

Tests use fake Discord delivery and storage to cover deduplication, travel,
late replies, wrong users, privacy boundaries, morning timing, dry-run behavior,
pre-send durability, accepted-but-lost responses, and uncertain send handling.
Physical end-to-end reply verification should use a real newly completed run;
never insert a fictional completed workout in the athlete's production history.

## Daily weigh-in

The same worker can send one morning weigh-in prompt and record weight replies.
It ships disabled (`BODYWEIGHT_PROMPT_ENABLED`), keeps its own cursor and outbox
in `bot_state.bodyweight_v1`, and records a message that is clearly a weigh-in
wherever it's posted, so the review loop leaves those alone. Its configured
morning window is a requested quiet-hours exception like the next-morning run
check. See [BODYWEIGHT.md](BODYWEIGHT.md).

It also sends the evening food-log reminder to the separate #nutrition channel
(`NUTRITION_CHANNEL_ID`, off unless `FOOD_LOG_REMINDER_ENABLED=true`); see
[BODYWEIGHT.md](BODYWEIGHT.md#evening-food-log-reminder).

## Active concern monitoring

The worker reads the active concerns from the injury phase tracker
(`state_store.active_concerns`: tracked records not cleared; see
[INJURY_PHASES.md](INJURY_PHASES.md)), not injury_signal rows.
Any tracked concern, whatever the body part, adds a pain question to the check-in
for a run or lift that loaded it, and to the next-morning follow-up. The check-in
question gives the canonical body part and side, the concern's phase and, for
lifts, the exercises that loaded it; clinical note text is never inserted.
Questions do not infer a diagnosis, change prescriptions, or clear an active
concern. The on-demand trainer review explicitly flags recorded active concerns
for coaching review before load progression. A tracked concern requires
reassessment; it is not proof the symptom is still present or an automatic deload.

A bare numeric rating is accepted as effort only when replying to the explicit
effort follow-up. Multi-question pain/effort prompts require a labeled effort
answer so a pain score is not silently converted into session RPE.
