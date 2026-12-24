# How lifts and runs progress

This guide sets out how weekly planning decides whether each main lift goes up,
holds, or comes down, and by how much. It is **a few firm rules plus defaults
applied with judgment**, not a rigid rules engine: the firm rules guard against
stale prescriptions and unsafe effort, and the defaults leave jump sizing to
coaching judgment informed by RPE and feedback.

It is guidance for the coaching session, not code. The trainer drafts the week,
gives every hold or jump a one-line reason, and the athlete approves the week as
usual. Nothing changes Hevy, Calendar or the Watch on its own.

## Firm rules

1. **Start from the last performed session, never the last plan.** The next
   weight comes from what the athlete actually did in the last normal session
   of the lift (`exercise`, `progression`, `adherence`). If they lifted more
   than prescribed and stayed in range, that is the base; if they lifted less,
   that is the base and the proposal asks why (gear, a twinge, a crowded gym).
   Sessions done in a deliberately lighter week, an illness return or an
   injury-phase dose don't lower the base; after those, return to the weights
   from before them.
2. **Each exercise's rep range comes from the table below:** its class (heavy
   compound, stable compound, isolation) crossed with the current block's
   purpose for that body region.
3. **Athlete-specific constraints hold in every block.** Enforce any personal
   effort caps, rep floors, breathing cues, or joint limits recorded in
   `goals` (`coaching_preferences.training_constraints`) and `training_environment`
   before applying the
   default tables.
4. **A week drafted before its last lift writes that lift's increase as a
   condition** in the exercise note, using the lift's own target effort:
   "Bench 125 lb; if Sunday's sets all reach 10 at RPE 7 or lower, use 130." A
   session that hasn't happened earns nothing, but its increase isn't deferred
   a week.
5. **A weight below the last normal session says why, and what earns it back.**
   The exercise note names the last weight, the reason, and the result that
   restores it: "Press 70 today, was 80: first week back after being ill.
   Back to 80 next time if all sets reach 8 at RPE 7 or lower." If no reason holds up, use the last
   weight.
6. **An ignored prescription isn't repeated.** When the athlete goes past the
   prescribed weight or reps on the same lift in two sessions, the next plan
   changes: raise the base if effort was at or below target and no symptom
   followed, or ask what would make the limit worth keeping. The same note a
   third time won't work.

## Defaults, applied with judgment

- **Reps first, then weight.** Inside the range, keep the weight and add reps.
  Once the working sets reach the top of the range at a sensible effort (at or
  below the target RPE), add weight. This is double progression: adding reps is
  as effective for growth as adding load (Plotkin 2022), and adding load once
  the lifter beats the target reps follows standard resistance-training
  progression models (ACSM 2009).
- **Normally one smallest loadable step.**
- **A clear overshoot justifies a bigger jump**, sized by judgment and informed
  by RPE. Reps well past the top at a low RPE mean the weight is well short of
  the range: RPE gives reps in reserve, reps plus reserve estimate reps to
  failure, and that indicates roughly how much heavier the top of the range can
  be. Reasonable examples, not rules: two or three steps after 15 reps at
  RPE 6–7 in an 8–15 range; waiting for a second session before jumping when
  the first overshoot is a surprise.
- **Give a way up and a ceiling.** Each main lift's note says when to add weight
  during the session and where to stop: "Press 80. If the first set reaches 10 at
  RPE 7 or lower, use 85. Nothing above 85 today." An athlete who feels strong then has
  a planned next step instead of a guess. When pain or an injury phase limits the
  lift, the prescribed weight is the ceiling, and the note says so.
- **Extra reps at high effort aren't earned weight.** Reps past the range at RPE 9
  or 10 mean the set went too close to failure for the target: hold the weight and
  stop earlier.
- **Hold or go down when the evidence says so:** pain on that lift, an injury
  phase, illness, the lift not done, effort above the target, or soreness that
  interfered with priority endurance sessions.
- **Every hold or jump gets a one-line reason in the weekly proposal**, for
  example "Row 115 -> 125: 15 reps at RPE 7, clearly light" or "Lateral raise
  holds at 15: 15 reps at RPE 9, inside the range".

## Effort: RPE first

When the athlete logs RPE on working sets in Hevy, it is imported as
`lift_set.rpe` and shown by `exercise`. RPE on the reps-in-reserve scale
(RPE 8 = 2 reps left, RPE 10 = none) is a practical effort measure for lifting
(Zourdos 2016; Helms 2016), and sets don't need to reach failure to grow muscle
(Refalo 2023).

- **Target effort** comes from the current block (`goals`), typically RPE 7–8
  (2–3 in reserve) on compounds and ~RPE 7 on new movements, bounded by any
  personal effort ceiling (firm rule 3).
- **Until a lift has RPE**, read reps against the range together with the
  athlete's check-in reply about that lift or session. Reaching the top of the
  range with no effort logged counts as earned; reps well past the top suggest
  effort was below target. Unknown effort is never read as "too hard".

## Choosing the rep range (firm)

Muscle grows similarly across a wide range of reps when sets end reasonably
close to failure (Schoenfeld 2017; Schoenfeld 2021), so the choice within that
range is practical: which range lets this exercise be done well, safely and
efficiently. Two things decide it.

**The exercise type.** Three classes, read from fields in
`src/trainer/data/exercise_taxonomy.json` (`docs/EXERCISE_LIBRARY.md`), so
every prescribed exercise gets its class from shared data rather than case by
case:

| Class | From the library | Examples | Why this range |
|---|---|---|---|
| **Heavy compounds** | Any `hip_hinge`, plus compound patterns with `stability: free` and barbell equipment | Deadlift, RDL (barbell or dumbbell), back and front squat, bench, incline barbell bench, overhead press, barbell, Pendlay and T-bar rows | Long sets of hinges and heavy barbell lifts end with technique failing before the muscles do: as the back fatigues, spine flexion and load rise (Dolan 1998). Heavy free-weight lifts are the core exercises programs load heaviest (NSCA). Keep sets shorter. |
| **Stable compounds** | Every other compound pattern: machine, supported, cable, dumbbell or bodyweight | Pendulum squat, leg press, lat pulldown, seated cable row, chest-supported row, chest press, dumbbell presses, split squats, dips, chin-ups | The machine, pad or cable holds the position, so a longer set stays clean. Moderate loads are an efficient middle ground for growth (Schoenfeld 2021). |
| **Isolation and small muscles** | Patterns ending `_isolation`, plus `ankle_plantarflexion`, `scapular_elevation`, `horizontal_pull_external_rotation`, `trunk_flexion`, `posterior_chain_endurance`, `hip_extension_bridge` | Curls, lateral raises, triceps pushdowns and extensions, flys, leg curl and extension, calf raises, face pulls, shrugs, cable crunch, back extension, glute bridge | One small muscle over one joint: heavy low-rep sets load the joint and tendon more than they add growth (Schoenfeld 2021), so these stay higher-rep. |

Not covered: entries with `modality: prehab` or `modality: mobility`, every
`*_isometric` pattern (side plank, L-sit, wall sit), and every `locomotion_*`
pattern (sled push and drag, backward walking). They keep the doses the block's
durability or conditioning work sets, in reps, seconds, rounds or distance.

**The block's purpose.** Read the working target for each body region in the
current macrocycle block (`goals`). A region the block doesn't name follows the
block's overall lifting purpose. A lift being phased back in uses the introduce
row for its first 1–2 sessions, then its region's row.

| Block purpose for the region | When it applies | Heavy compounds | Stable compounds | Isolation |
|---|---|---|---|---|
| **Introduce or phase back in** (new movements, returning lifts, ~3 in reserve) | First 1–2 sessions of any lift that is new, returning after a break or illness, or coming out of an injury phase | 8–10 (hinges 6–8) | 10–15 | 12–20 |
| **Hypertrophy** | Muscle-growth blocks | 6–10 (hinges 5–8) | 8–15 | 12–20 |
| **Maintenance** | Holding strength/size while another priority dominates | Last used range; fewer sets, keep the weight (Spiering 2021) | same | same |
| **Strength** | Dedicated strength blocks (subject to athlete effort caps) | 3–6 | 6–10 | 10–15 |
| **Taper, lighter week, illness return** | Race tapers, deloads, post-illness return | Keep the range; cut sets and leave more in reserve. No new weights. | same | same |

Athlete-specific constraints in `goals` (`coaching_preferences.training_constraints`)
override the
table above (for example personal rep floors on specific joint groups, or
effort ceilings on heavy compounds).

**Moving a lift to a new range.** When a lift's range changes (a new block, or
first transition to this approach), pick the starting weight from a recent set:
reps done plus reps left in reserve (estimate 2 if not logged) give estimated
reps to failure, and standard reps-to-%1RM tables (NSCA) give a weight that
leaves the target reserve at the top of the new range. Round to a loadable
weight, err one step light for the first session, and let the next session's
RPE correct it. Sets longer than ~15 reps give a rough estimate only, which is
another reason to start light. A set done in the old range says little about
how far past the new range's top the athlete would get, so the first session in
a new range is not read as an overshoot.

## The smallest loadable step

Use the smallest increment the athlete can load on that exercise (recorded in
`training_environment`, or inferred from workout logs and
confirmed with the athlete when unsure). Typical defaults:

| Equipment | Typical smallest step |
|---|---|
| Barbell | 5 lb (2.5 lb plate per side) or 2.5 kg |
| Dumbbells | 2.5–5 lb per hand or 1–2 kg |
| Cable stacks and pin-loaded machines | 5 lb or 2.5 kg |
| Plate-loaded machines | 5–10 lb or 2.5–5 kg |

When one step is large relative to the weight (for example 2.5 lb on 12.5 lb
dumbbells is 20%), it is usually better to push reps past the top or add a set
first, then take the step and accept reps dropping to the bottom of the range.

## When to hold back

Each of these is a reason to hold or come down, named in the proposal's line
for that lift:

- **Pain on that lift.** Read pain from the athlete's own reports (`feedback`,
  `symptoms`) against the block's and athlete's pain thresholds. Silence isn't
  clearance, and it isn't automatically a hold either.
- **An injury phase.** If `injuries` has an active concern loading this lift,
  the phase's limits decide (`docs/INJURY_PHASES.md`).
- **Illness.** The illness-return skill decides. Coming back, restart from the
  last dose that went well, not from where the plan would be by now.
- **The lift wasn't done.** Nothing has been earned since the last
  prescription. After a long gap, a session back at the last good weight is
  usually the sensible start.
- **Effort above the target** (RPE above target, or the athlete reports a
  grind): hold, or come down a step if it keeps happening.
- **Interference with priority sessions.** When the macrocycle prioritizes
  endurance work, soreness that altered a key run holds lower-body lifts rather
  than upper-body lifts.

## Lighter weeks (deloads)

A lighter week cuts volume first: about half the working sets, same or slightly
lighter weights, more reps in reserve. Evidence supports reducing volume and
letting deload timing respond to fatigue rather than a rigid calendar (Bell
2023); every 4–8 weeks is common practice. Propose one when several main lifts
stall or feel harder at the same weights for effort reasons (not pain, illness
or missed sessions), when aches accumulate or the athlete feels worn down, or
to align with a lighter running week. An illness, travel or heavy hiking week
already counts as one. After a lighter week, return to the weights from before
it.

## Runs

Runs progress according to the current macrocycle block (`goals`), following
the same evidence-first idea:

- **Progress one variable** after a run that went as prescribed: `runs` says
  easy as prescribed, and the athlete's during, after and next-morning reports
  are fine.
- **Repeat** after a run that was harder than prescribed (heart rate over the
  easy baseline, jogs faster than the alert), a missed run, or an uncertain
  response.
- **Hold back** for the same named reasons as lifts: active injury-phase
  limits, illness, missed runs, and leg soreness that altered the run.

## How it shows up in the weekly proposal

One line per main lift: last performed session, the range for this block, the
proposed dose with its reason, and its way up and ceiling. The same reason, way up
and ceiling go in the exercise's `notes`, in one or two short sentences, because
that is what the athlete reads in Hevy between sets. For example (illustrative):

> Bench (heavy compound, phased back in: 8–10 at RPE 7): last healthy session
> 3x16 @120 lb -> new range, weight from reps table -> 3x8–10 @125 lb. Ceiling 125
> while it's phased back in.
>
> Lat pulldown (stable compound, hypertrophy 8–15): last time 3x15 @115 lb, no
> RPE yet -> top of the range -> 3x8–15 @120 lb. If the first set reaches 15 at
> RPE 7 or lower, 125; nothing above that.
>
> Lateral raise (isolation, 12–20): last time 3x15 @15 lb -> inside the range
> -> hold at 15 lb, aim for more reps.

The athlete approves or changes the week as usual; the plan-change skill
publishes it. The plan's `hevy_routine` carries the weight and range so Hevy
shows both.

## Sources

- American College of Sports Medicine. Progression models in resistance
  training for healthy adults. *Med Sci Sports Exerc* 2009;41(3):687–708.
  doi:10.1249/MSS.0b013e3181915670
- Zourdos MC, et al. Novel resistance training-specific rating of perceived
  exertion scale measuring repetitions in reserve. *J Strength Cond Res*
  2016;30(1):267–275.
- Helms ER, Cronin J, Storey A, Zourdos MC. Application of the repetitions in
  reserve-based rating of perceived exertion scale for resistance training.
  *Strength Cond J* 2016;38(4):42–49.
- Plotkin D, et al. Progressive overload without progressing load? The effects
  of load or repetition progression on muscular adaptations. *PeerJ*
  2022;10:e14142. doi:10.7717/peerj.14142
- Schoenfeld BJ, Grgic J, Ogborn D, Krieger JW. Strength and hypertrophy
  adaptations between low- vs. high-load resistance training: a systematic
  review and meta-analysis. *J Strength Cond Res* 2017;31(12):3508–3523.
- Refalo MC, et al. Influence of resistance training proximity-to-failure on
  skeletal muscle hypertrophy: a systematic review with meta-analysis.
  *Sports Med* 2023;53(3):649–665. doi:10.1007/s40279-022-01784-y
- Schoenfeld BJ, Grgic J, Van Every DW, Plotkin DL. Loading recommendations
  for muscle strength, hypertrophy, and local endurance: a re-examination of
  the repetition continuum. *Sports* 2021;9(2):32. doi:10.3390/sports9020032
- Spiering BA, Mujika I, Sharp MA, Foulis SA. Maintaining physical performance:
  the minimal dose of exercise needed to preserve endurance and strength over
  time. *J Strength Cond Res* 2021;35(5):1449–1458.
- Dolan P, Adams MA. Repetitive lifting tasks fatigue the back muscles and
  increase the bending moment acting on the lumbar spine. *J Biomech*
  1998;31(8):713–721.
- Bell L, et al. Integrating deloading into strength and physique sports
  training programmes: an international Delphi consensus approach. *Sports Med
  Open* 2023;9:87. doi:10.1186/s40798-023-00633-0
