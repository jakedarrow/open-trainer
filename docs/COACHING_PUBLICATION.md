# Approved program and Calendar publication

The coaching session proposes the prescription, and the athlete approves it: the session
obtains their explicit approval or identifies an existing approval for the same change. This local command provides deterministic bookkeeping using existing
PostgreSQL `bot_state`, the connected Calendar tools and the Hevy API. It contains no
coaching model, background publisher, Calendar credentials or autonomous
schedule changes.

A Calendar edit alone is not a saved-program update. Stage the approved program
before writing, use stable session/event IDs, and activate the new program only
when a fresh Calendar readback matches every managed event. Calendar and PostgreSQL
cannot share a network transaction: failures remain visibly pending/partial while
the last verified program remains active. Do not describe a partial operation as
complete. The ledger uses row locks and rechecks current approval and macrocycle
references before each state transition; unrelated bot_state keys are preserved.

## Plan file (Calendar + Hevy + Watch in one command)

Use one private plan file for every publication; do not write one-off scripts.
`scripts/publish_training.py` builds the Calendar manifest below from it, writes
Hevy routines, and attaches the typed Watch document at commit. Calendar writes
remain the coaching agent's job through its connected Calendar tool: the command
emits the same claim requests and consumes the same readback snapshots.

A plan has the manifest's top-level fields (version=1, athlete_id, program_id,
revision, title, target_start/target_end, approval_source, source_approval_id,
source_macrocycle) plus:

- `destinations`: the destinations the athlete approved, e.g. `["calendar","hevy","watch"]`.
  Calendar is required. A Hevy or Watch spec without its destination is refused.
- optional `zone` / `calendar_id` defaults for sessions.
- optional `hevy: {"folder_title": "🎯 Current Week (Dec 8 - Dec 13)"}`: new
  routines go in this folder (found by exact title, else created once).
- optional `watch: {"defaults": {...}}`: `warmup_seconds`, `cooldown_seconds`,
  `instructions`, `condition` and a `work_pace_limit` applied to every jog
  interval that does not set its own (an interval may set `work_pace_limit: null`).
- `sessions`: only the sessions this plan adds or changes. Each is a manifest
  session; its event may use the shorthand `date` + `start_time`/`end_time`
  ("HH:MM", local to the session zone) or `date` + `all_day: true` (+ optional
  exclusive `end_date`). visibility defaults to private; transparency to opaque
  (timed) or transparent (all-day). A lift session may add `hevy_routine`; a run
  session may add `watch_run`.

`hevy_routine` = {title, exercises}. Each exercise has `title` (resolved
through the exercise library; its hevy_name must match exactly one Hevy template,
or pin `template_id`), `sets` (a count, or a list of per-set overrides), one of
`reps`, `rep_range: [low, high]`, `duration_seconds` or `distance_meters`,
optional `weight_lb` (per dumbbell; omit or 0 for bodyweight), required
`rest_seconds`, optional `superset` label (exercises sharing a label form one
superset) and `notes`. Pounds are converted to kg for Hevy with Hevy's own
factor (2.20462 lb/kg) and no rounding, so Hevy shows the prescribed pounds
exactly (15 lb shows as 15 lb, not 14.99).

Put cues in an exercise's `notes`, never in a routine-level `notes`. Hevy saves
the routine but drops its routine-level note (every routine read back on Dec 3
had `notes: null`), so `validate` refuses a non-empty one with
`hevy_routine_notes_not_kept:SESSION` and asks for the text in an exercise's
notes. An empty `notes` is accepted, and the readback no longer compares the
routine-level field. Exercise notes are kept by Hevy and are still compared.

`watch_run` = {intervals, condition, plus optional title, instructions,
warmup_seconds, cooldown_seconds, scheduled_at}. scheduled_at defaults to the
Calendar start and title to the event summary without "PT - ". The contract is
[WATCH_RUNNING_WORKOUTS.md](WATCH_RUNNING_WORKOUTS.md).

Abbreviated example (one lift, one run):

    {"version": 1, "athlete_id": "alex", "program_id": "alex-block-2026-12-07", "revision": 1,
     "title": "...", "target_start": "2026-12-07", "target_end": "2026-12-13",
     "approval_source": "Chat 2026-12-06: \"Publish it\" ...", "source_approval_id": "...",
     "source_macrocycle": {"plan_id": "...", "revision": 3, "block_id": "half_rebuild"},
     "destinations": ["calendar", "hevy", "watch"], "zone": "America/Los_Angeles",
     "hevy": {"folder_title": "🎯 Current Week (Dec 8 - Dec 13)"},
     "watch": {"defaults": {"warmup_seconds": 300, "cooldown_seconds": 360, "instructions": "...",
               "work_pace_limit": {"fastest_seconds_per_mile": 570, "slowest_seconds_per_mile": 1800}}},
     "sessions": [
      {"session_id": "dec09-lift-a", "kind": "lift",
       "event": {"summary": "PT - Legs A + Chest – Wed, Dec 9", "description": "Hevy routine: ...\n\n1. ...\n2. ...",
                 "date": "2026-12-09", "start_time": "18:30", "end_time": "19:15"},
       "hevy_routine": {"title": "Wed Dec 9 • Legs A + Chest", "exercises": [
         {"title": "Pendulum Squat (Machine)", "sets": 4, "rep_range": [8, 10], "weight_lb": 90,
          "rest_seconds": 45, "superset": "A", "notes": "..."},
         {"title": "Lateral Raise (Dumbbell)", "sets": 4, "rep_range": [12, 20], "weight_lb": 10,
          "rest_seconds": 60, "superset": "A"}]}},
      {"session_id": "dec10-run", "kind": "run",
       "event": {"summary": "PT - Run/walk – Thu, Dec 10", "description": "35 min: ...\n\nStop for ...",
                 "date": "2026-12-10", "start_time": "17:45", "end_time": "18:25"},
       "watch_run": {"condition": "...", "intervals": [
         {"work_seconds": 360, "recovery_seconds": 60, "repetitions": 3},
         {"work_seconds": 360, "recovery_seconds": 0, "repetitions": 1}]}}]}

### Event descriptions

Write each description as plain text with real newlines (`\n` in JSON), never
HTML. Reading events on mobile or desktop Calendar apps drops HTML tags without breaking lines, so
an HTML description reads as one block. Lay it out like paragraphs:

- one item per line: the Hevy routine or dose line, each exercise block or
  interval, each cue, the plan reference;
- a blank line (`\n\n`) between groups: overview, the blocks, cues and stop
  rules, then the plan reference last.

    Hevy routine: "Sun Nov 29 • Legs B + Chest" (~45–50 min, supersets loaded).

    1. Sled push/pull 3 rounds (warm-up, 4–5/10)
    2. Barbell RDL 3×8 @95 lb ↔ dumbbell lateral raise 3×12–20 @10 lb
    3. Incline bench 3×8–12 @115 lb ↔ seated cable row 3×12 @100 lb

    Lateral raise: lead with the elbows, stop at shoulder height.
    RDL: hinge at the hips with the spine held still.

    Plan reference: alex-2026-11-25-block-week-1. Scheduled effort, not a completed workout.

`validate` reports `calendar_description_html:SESSION` for an HTML description
in a planned session. Carried sessions published before this rule keep their HTML
until a plan lists them again with a plain-text description; that republish is an
update, because line breaks and HTML-vs-text count as changes (only line endings
and trailing spaces are ignored when comparing with the Calendar readback).

What carries automatically (no copying by hand):

- Sessions of the current program that the plan does not list: every one for a
  revision of the same program; for a new program, every session inside the new
  window. A session that has not ended yet but falls outside the new window is a
  validation error (stage() refuses to drop it); reconcile it explicitly.
- Calendar event IDs of listed sessions that already exist (`adopt_existing`).
- Hevy routine IDs: a changed routine is updated in place (PUT) under its prior
  ID; unchanged sessions keep their routine. `hevy_routine: null` drops a session's
  routine from the approval (nothing is deleted in Hevy).
- Watch runs: a carried run keeps its workout, and a re-planned run keeps its
  workout ID. A carried run whose date changed is not carried (warning);
  `watch_run: null` drops it. The document covers the whole program window
  (at most 14 days and 7 runs).

### Plan workflow

    python scripts/publish_training.py validate --plan PLAN
    python scripts/publish_training.py preview --plan PLAN --snapshot SNAPSHOT
    python scripts/publish_training.py status          # before each step below
    python scripts/publish_training.py stage --plan PLAN
    python scripts/publish_training.py hevy
    python scripts/publish_training.py --output ACTION claim --session-id ID --snapshot SNAPSHOT
    python scripts/publish_training.py verify --snapshot SNAPSHOT
    python scripts/publish_training.py commit --snapshot SNAPSHOT
    python scripts/publish_training.py receipt
    python scripts/publish_training.py abandon --reason "WHY"   # only for a stuck save

`validate` checks everything together and writes nothing: library titles, Hevy
template IDs (a read-only Hevy catalog request; needs HEVY_API_KEY when the plan
has routines), Watch runs inside the window, pace limits, and the Calendar
manifest. It lists every problem at once and shows what is planned vs carried,
and prints the plan's `calendar_reads` for the `preview` snapshot (see "Which
Calendar events to read" below).
`stage` repeats that validation, then stages one fingerprint covering Calendar,
Hevy and Watch. `hevy` writes the staged routines: it records intent in the
ledger before each write, reuses the prior or recorded routine ID, recovers a
create whose response was lost by finding that routine instead of creating a
duplicate, and reads every routine back. Re-run it after any failure; verified
routines are skipped. Claim/verify follow the Connected-tool workflow below.
`commit` refuses until the Hevy routines are verified, then activates the
program, attaches `hevy_routines` and `watch_running_workouts` in the same
transaction, snapshots each routine's prescription as read back from Hevy in
`hevy_routines.routine_specs[session_id]` = {captured_at, routine_id, title, exercises}
(Hevy overwrites a routine with performed values after a workout, so this is
the record of what was prescribed; carried routines keep their snapshot), reads the Watch document back through the phone's endpoint code
and prints one receipt (Calendar events, Hevy routines created/updated/carried,
Watch runs planned/carried, warnings). `receipt` reprints it later. A change
after commit is a new plan with revision+1.

### Abandoning a stuck save

A staged save that can never verify (for example a Hevy readback that keeps
reporting the same mismatch) blocks every other plan: `stage` refuses a different
plan with `another_publication_pending`. With the athlete's OK, set it aside instead of
editing the ledger by hand. A save stuck only on a routine-level notes mismatch
now verifies on a plain re-run of `hevy`, so try that before abandoning:

    python scripts/publish_training.py status
    python scripts/publish_training.py abandon --reason "Hevy drops the routine note; restaging without it"

`abandon` only works on a save that was never committed. It refuses with
`no_pending_publication` when nothing is staged, `abandon_reason_required` without
a reason, and `pending_publication_already_committed` if the staged fingerprint is
already the active program's or `last_published`'s. It moves the staged entry,
unchanged, to `coaching_publication_v1.abandoned` (the last 20 are kept) with the
time, the reason, the program that was active and what it had already written,
and prints that record. The active program, `last_published`, the Watch document
and the phone's plan stay as they were. Nothing is deleted in Calendar or Hevy.

Then fix the plan and run `validate` and `stage` again. Writes the abandoned save
already made are reused, not duplicated, when the restaged plan is for the same
program and the same program is still active:

- a Hevy routine it wrote (`written.hevy[].routine_id`) is updated in place
  (warning `reusing_abandoned_hevy_routine:SESSION`), and when the restaged
  `folder_title` matches the folder the abandoned save created
  (`written.hevy_folder`), that folder is recorded as the program's folder;
- a Calendar event it created and verified is bound to the session with its
  verified hash as `expected_event_hash`, so it is updated rather than created
  again (warning `reusing_abandoned_calendar_event:SESSION`).

A write whose result was never confirmed has no ID to reuse: a Hevy entry still
in `intent` with no `routine_id`, or a Calendar session only `claimed` for a
create. Before restaging, look for it (the Hevy routine title in the folder, or
the event in its Calendar time window) and bind a found event with `event_id` and
`adopt_existing: true` in the plan. Abandon is not a way to undo a commit; a
change after commit is a new revision.

## Manifest

A private JSON document has version=1, athlete_id, stable program_id, positive
revision, title, target_start/target_end, approval_source, source_approval_id,
source_macrocycle={plan_id,revision,block_id}, and sessions. Dates may span travel
weeks; no phase advancement or dose is inferred. A manifest given with --file is
Calendar-only; a plan file builds the manifest and adds Hevy and Watch.

Each session has a stable session_id, kind (run/lift/walk/hike/recovery/travel/
review/mobility), IANA zone, calendar_id, and event. The event contains summary,
complete prescription in description, visibility, transparency, start/end
boundaries, and optional reminders. Timed boundaries use dateTime with UTC offset
and timeZone equal to zone. All-day boundaries use date with an exclusive end.
Adopting an existing known event requires event_id and adopt_existing=true; build
that manifest from the approved prescription and fresh readback, not an arbitrary
Calendar event. Preserve existing event IDs in later revisions. expected_event_hash
can identify the Calendar state the revision was prepared against; otherwise a
saved verified hash supplies it. A mismatch is drift, not permission to overwrite.

Planned runs and lifts are tracked: the check-in job asks about one that never
syncs a workout. A run or lift without `track_completion` is tracked; set
`track_completion: false` to opt it out. Opt out a session that is genuinely
optional or conditional (a "only if you feel good" extra run, a bonus lift, a
session the athlete may swap for rest), so skipping it isn't asked about as a missed
workout. Don't opt out a session just because it is easy or short. Other kinds
(walk, hike, recovery, travel, review, mobility) are never tracked, and
`track_completion: true` on them is refused. Validation stores the resolved
value explicitly on every session.

Republishing keeps a deliberate opt-out: if the current program stored a run or
lift with `track_completion: false` and the new plan or manifest lists it again
without the flag, it stays untracked and `validate`/`stage` warn
`tracking_opt_out_kept:SESSION_ID` (plan files) or list it in
`tracking_opt_outs_kept` (`--file`). Set `track_completion: true` to turn it back
on. Sessions published before this default (stored without the flag) were
untracked only by the old default, so a republish tracks them if they are runs or
lifts; the plan report shows `track_completion` for every session. The dated
publication schedule also supplies the existing check-in worker's travel time
zones.

### Which Calendar events to read

`preview`, `claim`, `verify`, `commit` and `check` each compare a Calendar
snapshot taken in the last five minutes. Don't work out which events it needs:

    python scripts/publish_training.py status

prints `active_approval_id`, `pending` (as before), `calendar_reads` and `next`.
`calendar_reads.source` is `pending` for a staged save, `active` when nothing is
pending (the active program's sessions that have a Calendar event, for
`check`; older-format days without one are skipped), or null when there is
neither. `calendar_reads.sessions` has one entry per session, using the same
binding the steps use (the claim's event, then the manifest's, then the active
program's):

- `{session_id, calendar_id, title, state, event_id}`: read that event.
- `{session_id, calendar_id, title, state, search: {time_min, time_max}}`: a
  create with no event yet. Before it is claimed there is nothing to read. Once
  `state` is `claimed`, list that calendar between `time_min` and `time_max`
  (the planned start and end; local midnights for all-day events) and keep every
  event found, so `verify` can bind the created event even if the write's result
  was lost. After `verify`, the entry has its `event_id`.

`state` is the session's receipt (`claimed`, `verified` or null). Build the
snapshot from exactly these reads, with each event's `calendar_id` set, and
capture `captured_at` right after them. `next` is `{command, why}`: `hevy` while
routines are unwritten, `preview` (then claim each create or update) until
something is claimed, `verify` once writes are claimed, `commit` when every
session is verified, `check` when nothing is pending, and `validate` when there
is no program with Calendar sessions. Before staging, `validate` prints the
same `calendar_reads` for the plan, which is what `preview --plan` compares.

## Connected-tool workflow

Use Python with requirements-ingestion.txt and the existing private .env.
Global options precede the subcommand. All file inputs/outputs containing athlete
data stay private, outside Git. --output writes mode0600 JSON.

1. Read goals, plan and the exact user approval. Produce the manifest for the
   approved changes; preserve unrelated sessions. Read the owned Calendar events
   listed in `calendar_reads` (from `validate` before staging, `status` after)
   with the connected tool. A snapshot is {captured_at: aware UTC time, events:[]};
   capture it immediately after those reads. Each event needs id, calendar_id,
   confirmed status, title/summary, description, visibility, transparency, start
   and end. Connector strings and Google API boundary objects are supported.
   Include all bound IDs. A snapshot is a caller-provided audit receipt, not
   cryptographic proof of authorization. Snapshots expire after five minutes.
2. Preview without writes (`--plan PLAN` instead of `--file MANIFEST` for plan files):

       python scripts/publish_training.py preview --file MANIFEST --snapshot SNAPSHOT

   Resolve conflicts rather than overwriting them. Known missing events are not
   automatically recreated. Adoption of an already matching event needs no
   external write. The preview compares managed title, prescription, boundaries,
   privacy and transparency; attendees and unrelated metadata are not owned.
3. Stage the approved manifest before external changes:

       python scripts/publish_training.py stage --file MANIFEST

   With a plan file use `stage --plan PLAN`, then `hevy` (see Plan workflow).
   Same-manifest retries resume or report already_published. A different manifest
   cannot take over an unfinished publication. A changed current approval or
   macrocycle blocks the operation. Existing approval records remain intact.
4. For each create/update action, refresh the Calendar snapshot from `status`
   and call:

       python scripts/publish_training.py --output ACTION claim --session-id ID --snapshot SNAPSHOT

   Only then dispatch ACTION.request through the corresponding connected Calendar
   create/update tool. Reuse the exact event ID on updates. New solo events set
   attendees=[], self_attendance="omit", add_google_meet=false. No notifications
   or messages to other people are authorized by this workflow.
5. Read back the actual event through the connector, including the returned ID.
   If a write result is lost or ambiguous, do not create/update blindly again.
   The claimed action becomes reconcile/conflict on retry. Search the exact
   Calendar/time window; a unique matching readback can recover a created ID.
   `status` lists that window as the claimed session's `search`. Multiple
   matches, absent events or mismatched content need the coaching session to
   resolve them.
   Keep the operation pending until resolved. Past prescriptions cannot be
   rewritten by a create/update action; unchanged past events can be adopted as
   previously approved history.
6. Verify progress or commit with a fresh snapshot of every session listed by
   `status`:

       python scripts/publish_training.py verify --snapshot SNAPSHOT
       python scripts/publish_training.py commit --snapshot SNAPSHOT

   Verify records partial results. Commit rechecks every event, preserves the
   previous same-date revision in approved_program_history_v1, writes the existing
   approved_coaching_weeks contract and switches current_approved_coaching_week
   atomically. Plan days and publication receipts use the same verified session
   IDs, event IDs, doses, dates, zones and activity kinds. Repeat commit is a no-op
   only when the current program still matches a fresh complete readback.
7. Read plan and confirm consistency:

       python scripts/trainer.py plan
       python scripts/publish_training.py check --snapshot SNAPSHOT

No ongoing drift monitor is enabled. Run check when reviewing or changing the
plan; external edits are reported for the coaching session to reconcile. Requests and receipts
do not prove that a human has seen the events on their phone.

Strategy revisions and explicit compatibility decisions use
[TRAINING_STRATEGY.md](TRAINING_STRATEGY.md). `plan.strategy_consistency` is separate
from Calendar consistency: both must be considered during coaching review.

## Scope and limits

This version deliberately refuses silent session removal, event-ID rebinding,
missing-event recreation and taking over a partial publication. Keep sessions as
explicit approved recovery/rescheduled entries where appropriate. Destructive
cancellation/replacement needs explicit reconciliation before extending this
workflow; do not delete arbitrary events or reset the ledger to hide a failure.
A stuck save is set aside only with `abandon`, which keeps a record of it.

A readback proves observed consistency at its capture time. Google Calendar
changes made afterward can cause drift; the connector lacks ETag conditional
writes and caller-selected create IDs, so the ledger stops ambiguous retries
rather than claiming cross-service atomicity or exactly-once delivery. Equivalent
UTC offsets, line endings and trailing spaces are normalized; line breaks, blank
lines and HTML-vs-text are compared as written. Hashes saved before plain-text
descriptions are still recognised, so a pre-existing HTML event matching its saved
state can be updated rather than reported as drift. The prescription is not
summarized or inferred.
