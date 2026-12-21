# Exercise selection

Exercises are picked by coaching judgment from a shortlist that code produces.
Code enforces the hard limits. The coach chooses from what's left and explains
the choice.

## Training environment (PostgreSQL)
`bot_state.athlete_goals_v1.training_environment` records:

- `locations`: `{id: {label, equipment: [tags], specific_equipment: [exercise_ids]}}`
  and a `default_location`. Equipment tags match the library's `equipment`
  field (barbell, dumbbell, cable, bench, ...). Exercises tagged `machine` or
  `other` (sleds, pec deck, pendulum squat) are only available when their
  exercise id is listed in `specific_equipment`, because every gym's machines
  differ. `bodyweight` is always available.
- `constraints`: `{id, action, match, reason, source, cue?}`.
  - `action: exclude` removes matching exercises from shortlists.
  - `action: caution` keeps them, with the reason and cue attached.
  - `match` applies if any of its lists hits: `exercise_ids`,
    `movement_patterns`, `joint_stress_points`, `equipment`, `valsalva_risk`.

Constraints hold only what the athlete has confirmed. Symptom rows are not turned into
exclusions automatically, and a missing report doesn't clear a constraint.
Change constraints when the athlete confirms a change.

Record or revise with the athlete's approval:

```
trainer environment status
trainer environment preview --file PATH
trainer environment commit --file PATH
```

Request: `{version: 1, athlete_id, approval_source, reason, expected_hash, environment}`.
`expected_hash` is the `hash` from `status`, or null for the first record. Each
commit increments `revision` and keeps the previous version in
`training_environment_history_v1`. Recording the environment changes no
program, Calendar, Hevy or Watch data.

## Shortlist
`trainer query options --pattern PATTERN [--muscle M] [--location ID]`
returns:

- `eligible`: exercises with category labels, cautions and `recent_sessions`
  (in the last 28 days by default). Recently performed movements are listed
  first: keep a block's exercises unless there's a reason to change.
- `excluded`: each with the specific reason (missing gear or constraint id).

`options --planned PATH` checks proposed sessions (the `exposure --planned`
format, plus an optional per-session `location`). It reports exercises that
aren't in the library, gear that's unavailable at the location, exclusions and
cautions. Any finding other than a caution sets `review_required`.

There's no weighted scoring. Ordering is only incumbents first, then by name.
