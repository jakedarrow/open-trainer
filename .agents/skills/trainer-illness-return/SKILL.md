---
name: trainer-illness-return
description: Handle the athlete being ill (a cold, flu, fever, stomach bug) and returning to training. Reads self-reports and recovery numbers against their usual baseline, decides what to rest, lighten or keep in the current program, and agrees on the check for stepping back up. Use when the athlete says they are sick or asks whether they are well enough to train after being ill. Joint pain and injuries are not illness (use `injuries`); publishing any change belongs to trainer-plan-change; drafting next week belongs to trainer-weekly-planning.
---

# Illness and return to training

Follow the workspace's `AGENTS.md` (and `AGENTS.local.md` if present) and the
shared skill shape in `docs/TRAINER_SKILLS.md`. Run `trainer query RESOURCE`
(or `python scripts/trainer.py RESOURCE`) with the private `.env` (from another
directory, pass `--env-file`). Never print credentials.
`docs/TRAINER_QUERIES.md` explains each query.

**Owns:** deciding how training changes while the athlete is ill and how they
step back up. **Hands off:** publishing an approved change to
`trainer-plan-change`; a new week, or a return that reaches into next week, to
`trainer-weekly-planning`; moving a block or its review dates to
`docs/TRAINING_STRATEGY.md`; joint pain to `injuries` and
`docs/INJURY_PHASES.md`.

## Read the current facts

- `goals`: the current block and its review dates, and
  `coaching_preferences.recovery_day` (illness is one of its full-rest
  exceptions). `plan`: the approved program, its remaining sessions, and
  `pending_publication`.
- `recovery --days 14`, widened to cover the whole illness plus a few normal
  days before it. Each day gives resting HR, HRV, sleep, sleeping wrist
  temperature, breathing rate and SpO2 against the athlete's own median, with
  the `difference`. Read `coverage`: today is `partial`, and a missing day or a
  null value is unknown, not normal. If the latest day is missing, `health`
  shows when the phone last uploaded.
- `feedback --days 14` and `symptoms` (`recent_self_reports`): the athlete's own
  words, including replies to missed-session check-ins.
- `adherence --days 14`: what was prescribed and what synced. `unknown` means
  nothing synced, not that they skipped it.
- `handoff --history 5`: earlier illness decisions and the return check agreed
  then. Illness lives in the handoff journal and feedback replies rather than a
  separate database record. Handoff prose is context, not current fact.
- `workouts --days 7` and `runs --days 7` once they have trained again: what
  they actually did and whether a run was harder than prescribed.
- `injuries`: illness doesn't clear or move a tracked concern. Keep its phase
  and cautions in any lighter session.

## Ask what the data can't tell

Ask the athlete, in plain words, only what the reads above don't answer:
- How they feel today, and where: head only (stuffy, sneezing, sore throat), or
  also chest or body (fever, chills, aches, a chest cough, stomach).
- Is it better, the same or worse than yesterday?
- Anything coming up that adds load (travel, hiking, a long day on their feet)?

Never treat a missing reply as feeling better.

## Decide

This is judgment. Don't compute a readiness score, and don't write thresholds
into the decision. The numbers are prompts: say which ones sit away from their
usual and for how many days, next to what they report.

- **Full rest** for fever, chills, body aches, chest symptoms, stomach illness,
  or anything getting worse. Say why (`AGENTS.md`: illness is a full-rest
  exception). Ordinary daily movement is fine; don't set step or ring targets.
- **Head-only and improving:** keep planned sessions only in a lighter form
  (shorter, easier, more reps in reserve), or swap them for an easy walk with
  permission to skip. Drop intensity first.
- **No catch-up.** Missed sessions stay missed. Don't stack them into the
  remaining days.
- **Stepping back up:** restart from the last dose that went well, not from
  where the plan would be by now. Progress again only after the athlete
  tolerates a session at that dose and says so.
- **The return check:** agree it with the athlete in words ("no cough when you
  jog, resting HR back near your usual for a couple of mornings"). Check it each
  time with a fresh `recovery` read rather than a number copied into the plan.
- Count load already coming (travel, hiking, long days on their feet) before
  adding anything.
- If the illness has cost enough of the block that its criteria or review date
  no longer fit, say so and propose a block review; don't stretch or compress
  the block quietly.

## Propose and hand off

Give the athlete one short message:
1. What you see: their words and the few numbers that stand out against their
   usual, with today marked as partial if it is.
2. What changes, session by session: keep, lighten, swap or rest, each with the
   date. Unchanged sessions say "unchanged".
3. The return check, and what to do if they get worse.
4. Your recommendation, and the destinations you'd publish to (Calendar, Hevy,
   Watch).

Once they approve, hand the approved change, its wording and destinations to
`trainer-plan-change`. This skill doesn't run `trainer publish`.

## Record

Finish with `trainer query handoff --file PATH` (version 2, see
`docs/TRAINER_QUERIES.md`): when the illness started and the athlete's words (as
`feedback:` refs), the decisions, the agreed return check, and the `recovery`
and `feedback` receipts. Open an issue (`agent:illness-YYYY-MM-DD`, category
`coaching`, level `attention`) and resolve it only with evidence that the return
check passed.
