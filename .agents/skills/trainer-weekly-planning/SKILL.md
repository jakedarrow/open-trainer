---
name: trainer-weekly-planning
description: Draft the athlete's next dated training week (a new program) using the canonical macrocycle plan, approved prescriptions, completed workouts, feedback, recovery, bodyweight, any ongoing illness and calendar availability. Use for weekly coaching and scheduling decisions. Changing the current program and publishing any approved week belong to trainer-plan-change; feedback about an individual workout to trainer-workout-review; deciding training while ill to trainer-illness-return.
---

# Weekly planning

Follow the workspace's `AGENTS.md` (and `AGENTS.local.md` if present) and the
shared skill shape in `docs/TRAINER_SKILLS.md`. Use `trainer query RESOURCE`
(or `python scripts/trainer.py RESOURCE`) with the private `.env` / process
`DATABASE_URL`. Never print credentials. Global CLI options precede the
resource; from another directory, pass `--env-file` explicitly. Read
`docs/TRAINER_QUERIES.md` for query semantics, proposed-strength input and
compact handoffs. This skill produces a coaching proposal using existing facts;
it does not create a standing dossier.

**Owns:** drafting the next dated week (a new program) and getting the athlete's
approval for it. **Hands off:** publishing the approved week, and any change to
the current program, to `trainer-plan-change`; deciding training while the
athlete is ill to `trainer-illness-return`; a focused single-workout review to
`trainer-workout-review`; strategy revisions to `docs/TRAINING_STRATEGY.md`.

## Establish the planning basis

Read `goals`, `plan`, and `handoff`. The macrocycle in `goals` owns the current
strategy; `plan` owns the approved week. Check `plan.strategy_consistency`: an
older source revision can be explicitly reconciled, while `review_required`
needs a coaching decision before using the program as aligned with the strategy;
`handoff` supplies decision history only. Use `coaching_preferences` for
recovery-day structure and `activity_rings` for the athlete's reported settings.
Reported targets do not establish current ring completion or automatically
become required training doses. When ring settings/completion affect planning,
query `rings --days 7` for the latest uploaded HealthKit observations; retain
source/date and partial-today or unavailable status. Keep the existing steps
habit in the plan: runs and hikes already count toward total steps; a recovery
day does not require extra activity to force all rings or a daily step minimum.

If the latest handoff is an unrelated technical update, expand
`handoff --history N` only as needed to recover relevant coaching clarifications
or a referenced source handoff. Match clarifications to their session/date; a
newer technical entry does not supersede them. Record the macrocycle `plan_id`,
`revision` and `current_block_id`, the source weekly `approval_id`, and query
receipts as the proposal's planning basis. Keep these references in the compact
handoff rather than copying the macrocycle into it. For an approved-week record,
use `source_macrocycle: {plan_id, revision, block_id}` and `source_approval_id`
for the prior prescription that informed the proposal.

Set explicit target dates and the athlete's relevant time zones, and identify
the dated week being planned. A request to change sessions in the current
program (move, lighten, swap, drop or add) is not a new week: hand it to
`trainer-plan-change`. Use the macrocycle's priorities and block criteria, not
hardcoded goals, race dates or template week numbers. Training weeks run
Monday-Sunday. A new program starts the day it is planned (carrying the current
program's remaining sessions, which publication requires) and ends on the Sunday
that closes the Monday-Sunday week being planned: at most 14 days. Watch runs
are delivered for the whole program span (at most 7 runs).

A draft macrocycle permits a proposal with explicit assumptions; it does not
establish approved phase criteria or race readiness. An overdue review or target
date calls for reassessment, never automatic advancement or compressed training.
If strategy needs to change, distinguish that decision from the weekly dose. Use
`trainer strategy` and `docs/TRAINING_STRATEGY.md` for the athlete-approved
revision: preview, commit with stale-basis checks/history, then read back.
Decide explicitly whether the existing program remains compatible unchanged or
needs replanning. Preserve its historical `source_macrocycle`; compatibility is
recorded separately. Do not overwrite the roadmap through an ad hoc script or
treat a strategy revision as permission to change Calendar prescriptions.

## Retrieve the evidence that changes this week

Start with `workouts --days 14 --limit 20`, `feedback --days 14 --limit 20`, and
`symptoms`. Identify which completed sessions fall within the intended review
window and what was actually prescribed for those dates. To review the past
week, run `adherence --days 7 --external` (or `--days 14`): per day it shows
matched, unknown (scheduled, nothing synced) and unplanned sessions; lift
substitutions, additions and omissions with sets x reps x load; and planned vs
actual duration. Use `progression --weeks 8` to see the best working set per
exercise by week, so stalls and progress are visible before you change a dose.
Where `adherence` reports a prescription as unknown or `modified_after_session`,
keep it unknown; do not reconstruct it from Calendar prose. The `plan` query
returns the current approval only: for earlier prescriptions without
authoritative history, mark the comparison unknown rather than treating a
template as history. If feedback is missing or a swap/symptom is unexplained,
search the trainer channel with `trainer discord search` (read-only; "Missed
Discord context" in `docs/TRAINER_QUERIES.md`) and ask the athlete before
attaching anything. Expand windows/limits when needed; inspect capture time,
coverage, truncation, source aliases and import freshness. Use `health` only for
missing/stale data.

For running decisions, query `runs --days 14`: it shows which recent runs were
easy as prescribed or harder (HR over the easy baseline, average pace beyond the
jog alert, longer than prescribed), with reasons and receipts. Weigh it with the
self-reports before progressing intervals; unknown verdicts are missing data.

Read actual exercise sets and exact replies, not session titles. Query
`exercise --name "EXACT TITLE" --days 90 --limit 3` for lifts whose dose needs a
decision, and `exposure --days 14` for recent movement overlap. Preserve
equipment, load conventions and set method: rest-pause totals are not
continuous-rep results. Unknown effort is not reps in reserve; unfamiliar
machine loads are not directly transferable. Use the workout-review skill for a
focused review when needed, reusing facts already retrieved rather than
collecting another report.

Historical concern status and imported note flags are not current diagnoses or
blanket holds. Read recent self-reports beside their provenance; silence is not
clearance. Clarify material symptoms, substitutions or execution ambiguity with
targeted questions while continuing independent parts of the proposal.

Read `recovery --days 14` before setting the week's dose. Each day gives resting
HR, HRV, sleep, wrist temperature, breathing rate and SpO2 against the athlete's
own usual; say which values sit away from it and for how many days, beside what
they report. Today is partial, and a null or missing day is unknown, not normal.
These are review prompts: no readiness score, and no illness verdict.

Check for an ongoing illness or a return to training still in progress: an open
`agent:illness-*` issue in `handoff`, recent illness replies in `feedback` and
`symptoms`, and the return check agreed in earlier handoffs
(`handoff --history N`). If the athlete is ill and no decision covers it yet,
use `trainer-illness-return` first. Plan the week from its decisions and agreed
return check rather than from where the plan would be by now.

Review the weight trend every 2 weeks, not weekly: read `weight --days 28` in
the planning session two weeks after the last trend review (find it in
`handoff --history N`; if none is recorded, review now). Take the verdict from
`trend_vs_target` and `fitted_rate` as reported; do not fit, average or compare
weeks yourself, and never judge from `weekly_change_lb` or one week. The trend
is a nutrition review prompt (`docs/BODYWEIGHT.md`), not an automatic calorie or
training change:
- `insufficient_data`: not enough weigh-ins yet, not on target. Report
  `fitted_rate.weigh_ins` and `span_days` against `minimum_fit_weigh_ins` and
  `minimum_fit_span_days` and suggest nothing.
- `no_clear_miss`: no change. Report the rate and its range plainly; it is not
  proof of being on target. If `trend_weight.as_of` is before the fit window,
  the trend weight is stale: say so.
- `below_target` or `above_target` (a clear miss): suggest one small step of
  about 150 kcal a day, said as food (for example "add a shake" or "drop a
  snack"), for the athlete to agree or not. Never a calorie number on its own,
  and nothing changes without their OK.
- If the fit window includes an illness or the week after it, say the trend is
  distorted by it and suggest nothing until it has passed out of the 28 days.
In the same review, read `nutrition --days 14` beside the weight trend and
report it as given, without adding up or averaging anything yourself: the
`protein_target`, the 7-day average protein as a range, and the `hit_days` and
`short_days` (a day counts only when its low estimate clears the target).
Unknown days are unknown, not zero. Calories are context for the weight trend,
never a target. With no food logged yet, say so and move on. Record the review
and anything the athlete agreed in the handoff so the next one is two weeks on.
In off weeks, mention weight only if the athlete asks.

Use `steps` when the walking goal affects the decision; its shared calculation
already excludes partial today and includes running steps. Do not add those
steps again or impose an urgent target contrary to the canonical goal.

Check connected Calendar for the target dates when assigning session times.
Distinguish the athlete's commitments from other people's shared events. Flights,
airport travel and location changes matter even when marked free. Do not carry
last week's travel forward automatically. Combine current events with
established preferences; ask only for constraints that the sources cannot
establish.

## Make the weekly coaching decision

Decide whether the current block should progress, repeat or be reassessed using
its actual criteria and available evidence. Existing shared code supplies
calculations; this skill supplies judgment, not a readiness score.

Decide each main lift's and run's dose with `docs/PROGRESSION.md` (and any
athlete-specific constraints in `AGENTS.local.md` and `goals`): a few firm rules
plus defaults applied with judgment. Firm: start from the last normal session
the athlete performed (`exercise`, `progression`, `adherence`; a lighter week,
illness return or injury-phase dose doesn't lower it), never the last
prescription; take each exercise's rep range from the doc's table (its class
from the exercise library, crossed with the current block's purpose for that
region); enforce any recorded personal constraints or effort caps. By default
add reps first, then the smallest loadable step once sets reach the top of the
range at a sensible effort; a clear overshoot can justify a bigger jump, sized
by judgment and RPE (logged on the last set; until a lift has RPE, use reps
against the range and feedback). Give every hold or jump a one-line reason in
the proposal, for example "Row 115 -> 125: 15 reps at RPE 7, clearly light".

An unfinished calendar week does not prevent a useful proposal. On Sunday night,
the athlete can confirm that the week's training is finished; distinguish that
from complete-day metrics or final imports. Mark genuinely outstanding sessions
and responses as pending. A session that hasn't happened earns nothing; when the
week is drafted before the last lift, write its increase as a condition in the
exercise note (`docs/PROGRESSION.md`). Do not blanket-block the whole proposal
until Monday midnight either.

Present a dated, usable week: each session's purpose, exercises or run
intervals, dose, effort, local timing and relevant fallback/hold conditions.
Explain changes from the approved prescription and tradeoffs against the current
block. Retain appropriate unchanged work; do not rebuild the entire program each
review. Apply `AGENTS.md`'s recovery guidance: give recovery days an intentional
easy movement option when appropriate, not a bare "nothing planned" entry. State
when ordinary movement is enough, or why full rest is the better choice. Do not
add exercise to an already demanding travel/hiking day just to fill a schedule.
If evidence is insufficient, provide a bounded conditional option and identify
the specific decision awaiting an answer. Do not label it final or approved.

Keep last block's movements unless pain, a stall, missing gear or avoidance
gives a reason to change. When adding or swapping a movement, start from
`options --pattern PATTERN` (optionally `--muscle`, `--location` for travel):
the shortlist is a starting point, not a fence. Say why you picked an option. A
genuinely better lift that isn't in the library is welcome: propose its library
entry with the plan (`options --planned PATH --proposed-entries ENTRIES`) and
add it to `src/trainer/data/exercise_taxonomy.json` once the athlete approves
the week. Excluded options carry their reason. Don't re-add them without the
athlete confirming the constraint changed (`trainer environment`). If `options`
reports `training_environment_missing`, say so and ask the athlete for
gear/constraints rather than assuming. See `docs/EXERCISE_SELECTION.md`.

Before recommending a lifting proposal for publication, create explicit future
sessions in the format from `docs/TRAINER_QUERIES.md` and run both
`exposure --planned PATH` and `options --planned PATH`. Resolve every blocking
`options` finding (`not_in_library`, `invalid_proposed_entry`,
`equipment_unavailable`, `excluded_by_constraint`) before publication, and carry
cautions' cues into the session instructions.

Use `injuries` for recorded concerns: the phase tracker alone decides which
concerns are active (`active_concern_ids`); its phases drive
exclusions/cautions, and its eligibility shows what each next step still needs.
Propose a phase change only from cited sessions and the athlete's own pain
reports (`trainer injury`, `docs/INJURY_PHASES.md`). `untracked_signals` are
proposals to ask the athlete about and track, not active concerns; don't assume
they are current or cleared. Keep this optional input private; never import it
as completed training. Address actual/proposed overlap and unknown movements in
the coaching rationale. Counts alone do not establish safety or recovery.

## Approval, hand-off and continuity

Draft each session completely enough to publish: its kind, time, Calendar
description (plain text with one item per line, "Event descriptions" in
`docs/COACHING_PUBLICATION.md`), `hevy_routine` spec on lifts (cues in an
exercise's `notes`; Hevy drops routine-level notes) and `watch_run` spec on
runs. Planned runs and lifts are tracked by default, so the check-in job asks
the athlete about one that never syncs. Mark a run or lift
`track_completion: false` only when it is genuinely optional or conditional (an
extra run "only if it feels good", a bonus lift, a session they may swap for
rest), and say so in the proposal. Don't opt out a session because it is easy or
short. If the current program opted a session out and the approved week makes it
required again, set `track_completion: true` on it.

Building or invoking this skill does not approve a training proposal. Obtain
approval for the concrete week before publication; existing explicit approval
for that same proposal counts. If the exact prior proposal is unavailable,
present a reconstructed proposal for approval rather than guessing what was
approved. Re-read `goals` and `plan` before handing the week off. If the
macrocycle revision/current block, approval, availability or relevant symptoms
changed, reconcile the proposal and obtain renewed approval for material changes.

Once the athlete approves the week, hand it to `trainer-plan-change` to publish:
the approved sessions, their approval words, the destinations they approved
(Calendar, Hevy, Watch; "Calendar only" doesn't cover the others), and the
planning basis (`source_macrocycle` and `source_approval_id`). That skill re-reads
`plan`, writes and validates the plan file, runs `trainer publish` and reports
the receipt. This skill doesn't run `trainer publish`.

Finish a substantive planning review with `handoff --file PATH`, using the
version2 schema in `docs/TRAINER_QUERIES.md`. Record the target week, source
macrocycle ID/revision/block, decisions, proposed versus implemented changes,
validation and open actions with relevant query receipts. Record reasons and
references, not another copy of the macrocycle, weekly proposal or query results.
