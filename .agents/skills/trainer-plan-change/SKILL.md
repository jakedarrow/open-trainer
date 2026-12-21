---
name: trainer-plan-change
description: Change the athlete's current approved training program mid-week (move, lighten, swap, drop or add a session) and publish any approved program to Calendar, Hevy and the Watch through to a verified readback, including getting a stuck publish unstuck. Use when the athlete asks to change this week's sessions, or when another trainer skill hands over an approved change or an approved new week to publish. Drafting a new week belongs to trainer-weekly-planning; deciding what to change while ill belongs to trainer-illness-return.
---

# Plan change and publishing

Follow the workspace's `AGENTS.md` (and `AGENTS.local.md` if present) and the
shared skill shape in `docs/TRAINER_SKILLS.md`. Use the trainer Python
environment and the private `.env` (from another directory, pass `--env-file`).
Never print credentials. The publication contract is
`docs/COACHING_PUBLICATION.md`; this skill is the order to run it in.

**Owns:** every run of `trainer publish` (or `scripts/publish_training.py`),
from an approved change to a verified, committed program. **Hands off:** a new
dated week back to `trainer-weekly-planning` for drafting; illness decisions to
`trainer-illness-return`; strategy changes to `docs/TRAINING_STRATEGY.md`.

## 1. Start from the current program

- `trainer query plan`: `approved_program` (its `program_id`, `revision`,
  sessions with their `session_id`, `event_id`, kind and dose),
  `pending_publication` and `strategy_consistency`.
- `trainer publish status`. If a save is pending, finish or recover it first
  (section 5), starting from its `next` command. A different plan can't be
  staged over it.
- The facts behind the change. When another skill hands it over, reuse its
  evidence. When the athlete asks directly, read only what the change needs:
  `workouts --days 3`, `adherence --days 7`, `symptoms` and `injuries` for a
  lift, `runs --days 7` for a run, and the Calendar for the new time.

## 2. Shape the change

- Change only sessions that haven't happened. Past sessions are history.
- A change to the current program is the same `program_id` with `revision` + 1.
  The plan file lists only the sessions that change; the rest carry with their
  Calendar event, Hevy routine and Watch run. A new week from weekly planning is
  a new `program_id`.
- Keep a session's `session_id` when changing it, so its Calendar event, Hevy
  routine and Watch run are updated rather than duplicated.
- Don't delete a session: the tool refuses silent removal. Turn it into what
  replaces it (for example kind `walk` or `recovery`), with `hevy_routine: null`
  or `watch_run: null` to drop the routine or Watch run from the program. Nothing
  is deleted in Hevy, so tell the athlete the old routine stays in the folder.
- A changed lift: run `trainer query exposure --planned PATH` and
  `trainer query options --planned PATH` on it, and resolve any blocking
  `options` finding. `PATH` is a separate private file in the "Proposed strength
  input" format of `docs/TRAINER_QUERIES.md` (a list of sessions with `id`,
  aware `start_time`/`end_time`, and `exercises[].exercise_title` with `sets`),
  not the publish plan file. Cues go in an exercise's `notes`, never a
  routine-level `notes`.
- A changed run: a `watch_run` with intervals and a pace limit (see
  `docs/WATCH_RUNNING_WORKOUTS.md`).
- Descriptions are plain text with real newlines ("Event descriptions" in the
  publication doc). An easy day gets a concrete easy option per `AGENTS.md`.
- `track_completion: false` only for a genuinely optional session.
- Write the plan file outside Git (for example an ignored `data/trainer_reviews/`
  folder) and run `trainer publish validate --plan PLAN`. It writes nothing. Fix
  every problem it lists before showing the athlete.

## 3. Get approval

Show the athlete, in plain words, each changed session before and after (day,
time, what), what stays the same, and the destinations it would go to. Recommend
an answer. Publish only to the destinations they approve; "Calendar only"
doesn't cover Hevy or the Watch. Existing explicit approval for this exact
change counts, so don't ask again for the bookkeeping. Put their approval words
in `approval_source`.

## 4. Publish

Re-read `plan` and `goals` first. If the program, approval or block changed
since the proposal, reconcile and ask again.

Every step with `--snapshot` needs a Calendar snapshot (`{captured_at, events}`)
taken in the last five minutes. Build each one from the tool's `calendar_reads`
list, not by working out the events yourself: read each entry with an `event_id`
through the connected Calendar tool, and for an entry with `search` list its
`calendar_id` between `time_min` and `time_max` and keep every event found. Put
each event's `calendar_id` on it. Before staging the list comes from `validate`;
after staging, from `status`, which also gives the `next` command.

1. `validate --plan PLAN` again for a fresh `calendar_reads`, take the snapshot,
   then `preview --plan PLAN --snapshot SNAPSHOT`. Resolve every conflict; don't
   overwrite.
2. `stage --plan PLAN`, then `hevy` when routines change.
3. For each create or update, with a snapshot from `status`: `--output ACTION
   claim --session-id ID --snapshot SNAPSHOT`, then send exactly
   `ACTION.request` through the Calendar tool. Reuse the event ID on updates;
   new solo events set `attendees=[]`, `self_attendance="omit"`,
   `add_google_meet=false`.
4. `status` again, then `verify --snapshot SNAPSHOT` and `commit --snapshot
   SNAPSHOT`, each with a snapshot from its list. A created event's ID is found
   through its `search` window until `verify` binds it.
5. `trainer query plan`, then `status` (now the active program's events) and
   `check --snapshot SNAPSHOT` to confirm it all matches.

## 5. When it gets stuck

- **Hevy failed or didn't read back:** re-run `hevy`. Verified routines are
  skipped.
- **A Calendar write result was lost:** don't write again. `status` lists the
  claimed create with its `search` window; a snapshot from it lets `verify` bind
  a unique match. Several matches or none: stop and show the athlete.
- **Drift or conflict** (someone edited the event): stop and show the athlete.
  Never overwrite it to make the check pass.
- **A save that can never verify:** run `status`, explain to the athlete what is
  stuck and why, and with their OK run `abandon --reason "WHY"`. It sets the
  save aside and leaves the active program as it was. Fix the plan, `validate`,
  and stage again: writes the abandoned save already made are reused. Look for
  any write that was never confirmed before restaging. Never edit the ledger by
  hand.

## 6. Report and record

Tell the athlete what changed and where, using the `commit` receipt, plus
anything they have to do themselves (delete a leftover Hevy routine, check the
Watch). A partial publication is reported as partial. Then
`trainer query handoff --file PATH` (version 2): the change, the approval, the
receipt, and open actions.
