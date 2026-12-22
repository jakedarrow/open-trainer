# Plan change and publishing

Follow `../SKILL.md`. The full publication contract lives in
`docs/COACHING_PUBLICATION.md`; this reference is the operational sequence to run it
in. **Owns:** mid-week changes to the current program (move, lighten, swap, drop, or
add a session) and every run of `trainer publish`, including Calendar readback and
stuck-publish recovery.

## Transitions

- **Drafting a new dated week** -> `weekly-planning.md` first, then return here to
  publish after approval.
- **Illness decisions** -> `illness-return.md` first, then return here to publish
  after approval.
- **Strategy revisions** -> `docs/TRAINING_STRATEGY.md` (`trainer strategy`).

## 1. Check current state

- Read `trainer query plan` (`approved_program`, `pending_publication`,
  `strategy_consistency`) and `trainer publish status`. If a save is pending, finish
  or recover it first (section 5) starting from its `next` command.
- Reuse evidence from the job you came from. For a direct mid-week change request,
  pull only what's needed (`workouts --days 3`, `adherence --days 7`, `symptoms` and
  `injuries` for lifts, `runs --days 7` for runs, and Calendar for the new slot).

## 2. Shape and validate the change

- Edit future sessions only; past sessions are history.
- Keep `program_id` and bump `revision + 1` for mid-week edits (list only changed
  sessions; unchanged ones carry forward). Use a new `program_id` for a new week.
- Preserve `session_id` on updated sessions so Calendar, Hevy, and Watch update in
  place rather than duplicating.
- Never delete a session silently: replace its kind (e.g. `walk` or `recovery`) with
  `hevy_routine: null` / `watch_run: null`. Nothing is deleted in Hevy, so tell the
  athlete the old routine stays in their folder.
- **Changed lift:** run `trainer query exposure --planned PATH` and
  `trainer query options --planned PATH` (using the "Proposed strength input" format
  in `docs/TRAINER_QUERIES.md`, not the publish plan file) and resolve any blocking
  finding. Put cues in each exercise's `notes`, not routine-level `notes`.
- **Changed run:** include a `watch_run` spec (`docs/WATCH_RUNNING_WORKOUTS.md`).
- Use plain-text descriptions with real newlines, follow the athlete's recovery-day
  preferences from `goals`, and set `track_completion: false` only for genuinely
  optional sessions.
- Write the plan file outside Git (e.g. `data/trainer_reviews/`) and run
  `trainer publish validate --plan PLAN`. Fix every issue before presenting to the
  athlete.

## 3. Confirm approval

Show each changed session before and after (day, time, what), what stays unchanged,
and the target destinations, with a clear recommendation. Publish only to explicitly
approved destinations ("Calendar only" excludes Hevy and Watch). Existing explicit
approval for the exact change counts; record their approval words in
`approval_source`.

## 4. Publish and verify

Re-read `plan` and `goals` first; if anything changed since approval, reconcile and
re-confirm. Every `--snapshot` step needs a Calendar snapshot (`{captured_at, events}`)
taken within the last 5 minutes, built directly from the tool's `calendar_reads` list
(read each `event_id` and list each `search` window on its `calendar_id`, keeping
every event with `calendar_id` attached; `validate` supplies the list before staging,
`status` after staging):

1. `validate --plan PLAN` -> take snapshot -> `preview --plan PLAN --snapshot SNAPSHOT`
   (resolve conflicts; never overwrite).
2. `stage --plan PLAN`, then `hevy` when routines change.
3. For each create/update (fresh snapshot from `status`):
   `--output ACTION claim --session-id ID --snapshot SNAPSHOT`, then execute
   `ACTION.request` via Calendar (reuse `event_id` on updates; new solo events set
   `attendees=[]`, `self_attendance="omit"`, `add_google_meet=false`).
4. `status` -> `verify --snapshot SNAPSHOT` -> `commit --snapshot SNAPSHOT` (each
   with a fresh snapshot from its `calendar_reads` list).
5. `trainer query plan`, then `status` -> `check --snapshot SNAPSHOT` to confirm
   everything matches.

## 5. Stuck-publish recovery

- **Hevy error or readback miss:** re-run `hevy` (verified routines are skipped).
- **Lost Calendar write result:** do not write again; `status` provides the claimed
  create's `search` window so `verify` can bind a unique match (if 0 or >1 matches,
  stop and show the athlete).
- **External drift/conflict:** stop and show the athlete; never overwrite silently.
- **Unverifiable save:** run `status`, explain what is stuck and why, and with the
  athlete's OK run `abandon --reason "WHY"` (leaves active program intact; already-made
  writes are reused on restage). Never edit the ledger by hand.

## 6. Report and record

Share the `commit` receipt (reporting partial publications as partial) plus any
manual follow-ups (deleting a leftover Hevy routine, checking Watch). Finish with a
compact version2 handoff (`../SKILL.md`).
