# Injury phases

Recorded concerns can be tracked through four evidence-gated phases stored in
PostgreSQL.

**The tracker is the only source of active concerns.** A concern is active when
it has a record that isn't cleared (`injury_phases.active_concerns`). Check-ins
and the weekly planner read that through `state_store.active_concerns`; the
`injuries` and `symptoms` queries read `state_store.injury_phases` and apply the
same function. `injury_signal` rows are evidence a record can cite in
`signal_ids`, or proposals to track when no record cites them. They are never a
second active list.

| Phase | Selector effect | Leave it when |
|---|---|---|
| protect | movements that load the concern are excluded | at least 7 days, plus one tolerated rest/daily-life pain report |
| reintroduce | caution: reduced load, at least 3 reps in reserve | at least 7 days, plus 2 tolerated loaded sessions |
| rebuild | caution: normal load, report pain | at least 14 days, plus 3 tolerated loaded sessions |
| cleared | none, and the concern leaves `symptoms` active lists | (archived with its basis) |

**Tolerated** means a cited Hevy session that actually loaded the concern (one of
its exercises matches the record's `loads`, checked through the library), with
the athlete's pain report for it at or below the record's `pain_limit` (default 3/10)
and no next-morning worsening. The store checks every cited workout and
feedback reference in PostgreSQL before recording.

- **Time never advances a phase on its own.** Silence pauses progress.
- **A flare** (`regress`) can move back any number of phases, including reopening
  a cleared concern.
- **`clear_attested`:** the athlete can clear a concern in their own words (quoted in
  `approval_source`) once at least one tolerated loaded session is cited.
  The record keeps `clearance_basis: user_attested`.

**Check-ins.** Post-workout and morning check-ins ask only about tracked
concerns the workout loaded, worded by phase, and save each answer with the
concern ids it answers. `injuries` lists them per record as `checkin_evidence`
(`workout_ref`, `feedback_ref`, the athlete's words). Read the pain number from their
words before citing a session. Runs count as loading a concern through the
library's `ex_running_*` entries and can be cited as `workout:apple_health:<id>`.
Every cited session's pain report must be its own check-in: the cited
`feedback_ref` is the check-in for that run or lift (its
Hevy or Apple Health alias), and the athlete answered it about this concern. Workouts
that share one check-in count as one session. Apple Health workouts that aren't
runs load nothing.

State lives at `bot_state.injury_phases_v1` (`records` by concern_id, plus an
append-only `history`), copied into the `injury_concern` and `injury_concern_event`
tables on every write (see `src/trainer/state_store.py`). `injuries`, `symptoms` and the post-workout check-ins
read active concerns from these records only. `injury_signal` rows are not
rewritten, because Hevy ingestion re-upserts them as active. Rows a record cites
(open or cleared) are covered by that record. Uncovered rows, including new ones
after a clearance, show up as `untracked_signals` until a record is started.

## Commands
```
python scripts/trainer.py injuries          # phases, what each next step needs, untracked concerns
python scripts/injury_phase.py status
python scripts/injury_phase.py preview --file PATH
python scripts/injury_phase.py commit --file PATH
```

Request: `{version: 1, athlete_id, action, concern_id, approval_source, reason, expected_hash, ...}`.
`expected_hash` is the record `hash` from `status`, or null for `start`.

- `start`: `start: {label, region, side, signal_ids, loads: {exercise_ids|movement_patterns|joint_stress_points|...}, phase?, pain_limit?}`
- `advance` / `clear_attested`: `sessions: [{workout_ref, feedback_ref, pain_0_10, next_morning_worse}]`.
  From protect: `pain_reports: [{feedback_ref, pain_0_10}]`.
- `regress`: `to_phase`

Pain numbers come from the athlete's own words in the cited feedback. Never infer one
from a missing reply. Recording a phase changes no program, Calendar, Hevy or
Watch data. It changes what `options` shortlists from then on.
