# Approved running workouts on Apple Watch

The existing iPhone HealthKit sync app now grows into the trainer app with two
tabs: Training and Health Sync. No separate watch app or new login is required.
The phone builds custom running intervals with WorkoutKit and schedules them
into Apple's Workout app on the paired watch. Completed activity remains on the
existing HealthKit -> authenticated upload -> Neon path. Hevy remains the lifting
interface. No planned session is written as a completed HealthKit workout.

## Server contract

`GET /v1/training/running-workouts` uses the existing personal device bearer token.
The server scopes reads to the configured athlete, not a client-supplied athlete
ID. It returns only a validated running-workout document from the current
explicitly approved coaching week in `bot_state`. It never parses coaching prose
or guesses intervals from a marathon template. No new database schema is needed.

The typed document is stored under the approval's
`implementation_state.watch_running_workouts`. Its approval ID and date window
must match that approval: `week_start` and `week_end` are the program's own
`target_start` and `target_end`. A program runs from the day it is planned through
the Sunday that ends the Monday-Sunday week it plans for, so the window is at
most 14 days (planning on a Monday for the following week) and at most 7 runs. Empty/missing approvals produce an empty workout list;
invalid data fails closed with a private service error. Responses are no-store.
Only the defined delivery fields are returned; unrelated coaching state and
credentials remain server-side.

`scripts/publish_training.py commit` writes this document from the plan file
(docs/COACHING_PUBLICATION.md). The stored copy also has a private `sessions` map
(session_id -> workout ID) used to carry runs across revisions; it is not served.

Version 1 fields: `version`, `approval_id`, `week_start`, `week_end`, `workouts`.
Each workout has a stable UUID, title, offset-bearing `scheduled_at`, IANA
`timezone`, `warmup_seconds`, `cooldown_seconds`, an `intervals` array of
`work_seconds`, `recovery_seconds`, `repetitions`, plus instructions and a
condition. Workout IDs remain stable for the same dated run across revisions.
Only the final interval may set `recovery_seconds` to 0, and only with
`repetitions` 1: that last jog then runs straight into the cool-down walk instead
of a separate 1-minute walk step (one fewer Watch alert). Every other interval
keeps a positive recovery walk.
An interval may add optional `work_pace_limit` (legacy current-pace range) or the general `work_alert` / `recovery_alert` fields (and workouts may also set `warmup_alert`, `cooldown_alert`, `location` of `"outdoor"` or `"indoor"`, or a `pacer` target with `distance_meters` and `target_seconds` for Apple Watch Pacer mode). Supported Apple Watch running alert types:

- `pace_range`: `fastest_seconds_per_mile`, `slowest_seconds_per_mile` (`240 <= fastest < slowest <= 1800`), optional `metric` (`"current"` or `"average"`)
- `pace_threshold`: `seconds_per_mile` (`240..1800`), optional `metric` (`"current"` or `"average"`)
- `heart_rate_zone`: `zone` (`1..5`)
- `heart_rate_range`: `min_bpm`, `max_bpm` (`40 <= min < max <= 240`)
- `power_range` (outdoor only): `min_watts`, `max_watts` (`50 <= min < max <= 1000`), optional `metric` (`"current"` or `"average"`)
- `power_threshold` (outdoor only): `watts` (`50..1000`), optional `metric` (`"current"` or `"average"`)
- `cadence_range` (outdoor only): `min_spm`, `max_spm` (`100 <= min < max <= 250`)
- `cadence_threshold` (outdoor only): `spm` (`100..250`)

Coaching sets alerts explicitly per run; the app never invents a target for an approved session.

## Phone behavior

- Read the plan using the same Keychain credential and no-redirect URLSession
  as uploads. The credential never enters the app bundle or logs.
- Show the exact intervals, total duration, local time zone and conditional
  progression guidance. Existing health sync remains available and still runs
  when opening the app.
- Require an explicit Send to Watch tap. WorkoutKit asks for its own permission;
  HealthKit read permission alone does not grant workout scheduling.
- Re-fetch the current approval before sending, rejecting a stale preview.
- Warm-up and cool-down are timed walking steps. Work is easy jogging; recovery
  is walking. No pace or heart-rate targets are invented; a jog step carries a
  pace alert only when the approved interval includes `work_pace_limit`.
- Schedule by day using the session's explicit time zone. WorkoutKit's scheduled
  workout is not an alarm or automatic workout start. Calendar retains the
  suggested start time. It may take time to appear on the paired watch.
- Use stable WorkoutPlan IDs to detect an identical scheduled plan. Replace only
  a matching ID on revision, never clear unrelated workouts. Don't re-add plans
  marked completed; disable sends for past days. Verify Apple's scheduler returns
  the plan before reporting scheduled. Scheduler confirmation is not proof the
  user has opened it on the watch.
- Conditional Thursday/Saturday progression remains the athlete's decision based
  on symptoms. Sending a plan does not clear an injury or authorize progression.

## Validation and rollout

Python boundary/contract tests are in `tests/test_running_workout_delivery.py`
and run with upload tests in CI. The native app has
`Tests/RunningWorkoutContractTests.swift` in its existing local repository;
these execute the actual WorkoutKit conversion against the exact approved
20-, 22- and 25-minute plans, checking stable IDs, interval purposes/goals,
dates/time zones and malformed contracts. Xcode builds the signed iOS app.

Deploy the server, then install the updated app on the same iPhone using its
existing bundle ID so Keychain and app data persist. On iPhone, open Training,
refresh, and send a session. The athlete must approve scheduling permission and
verify the named workout in Workout -> Outdoor Run on the paired watch. No
watch developer-mode install is required. Physical watch delivery is a separate
check from a successful build or scheduler call.

References: https://developer.apple.com/documentation/workoutkit and
https://developer.apple.com/documentation/workoutkit/workoutscheduler

## Automatic-delivery follow-up

Automatic delivery happens only after chat approval. The native app uses one shared coordinator on launch/foreground/background sync, with an opt-out toggle and optional Sync now fallback. No per-run approval is required after initial WorkoutKit permission. It remains dependent on iPhone sync opportunities. Future approved publication must write typed Watch runs alongside the Hevy publication; this is not a direct cloud-to-Watch push or an autonomous program generator. Actual scheduler reconciliation tests now include repeated batches and timezone normalization.
