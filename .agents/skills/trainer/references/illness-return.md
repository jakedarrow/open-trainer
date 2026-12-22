# Illness and return to training

Follow `../SKILL.md`. **Owns:** deciding how training changes while the athlete is
ill (cold, flu, fever, stomach bug — not joint pain) and how they step back up.

## Transitions

- **Publishing an approved change** -> `plan-change.md`.
- **A new week or return reaching into next week** -> `weekly-planning.md`.
- **Moving a block or review dates** -> `docs/TRAINING_STRATEGY.md` (`trainer strategy`).
- **Joint pain and injuries** -> `injuries` and `docs/INJURY_PHASES.md`.

## 1. Read the current facts

- `goals` (block/review dates and `coaching_preferences.recovery_day`), `plan`
  (remaining sessions and `pending_publication`), and `injuries` (illness never
  clears or advances a tracked concern; keep its cautions in lighter sessions).
- `recovery --days 14` (widen if needed to cover the illness plus normal baseline
  days). Note which vitals sit away from the athlete's median and for how many days;
  check `health` if the latest day is missing.
- `feedback --days 14`, `symptoms` (`recent_self_reports`), `adherence --days 14`
  (`unknown` means nothing synced, not skipped), and `handoff --history 5` (prior
  illness decisions and return check; illness lives in handoffs and replies, not a
  separate DB table).
- `workouts --days 7` and `runs --days 7` once they have resumed training.

## 2. Ask what the data can't tell

Ask briefly only what the reads don't answer (never treat a missing reply as
feeling better):

- How they feel today and where: head only (stuffy, sneezing, sore throat) or
  chest/body (fever, chills, aches, chest cough, stomach).
- Better, the same, or worse than yesterday?
- Any upcoming life load (travel, hiking, long days on their feet)?

## 3. Decide

Apply judgment—never invent a readiness score or rigid numerical thresholds:

- **Full rest** for fever, chills, body aches, chest symptoms, stomach illness, or
  anything getting worse. Ordinary daily movement is fine; no step or ring targets.
- **Head-only and improving:** keep sessions only in a lighter form (drop intensity
  first: shorter, easier, more reps in reserve), or swap for an easy walk with
  permission to skip.
- **No catch-up.** Missed sessions stay missed; never stack them into later days.
- **Step back up gradually:** restart from the last dose that went well, not where
  the plan would be by now, and progress only after they tolerate a session and
  confirm it.
- **Agree a return check in words** (e.g. "no cough when jogging, resting HR back
  near usual for a couple of mornings") and evaluate it each time with a fresh
  `recovery` read.
- Count upcoming travel/hiking load before adding sessions. If illness has cost
  enough of the block that its criteria or review date no longer fit, propose a
  block review rather than quietly stretching or compressing it.

## 4. Propose, publish, and record

Send one concise message covering: (1) what you see (their words + standout vitals,
marking today partial if so), (2) session-by-session changes by date (`unchanged`
where kept), (3) the return check and what to do if symptoms worsen, and (4) your
recommendation plus target destinations (Calendar, Hevy, Watch).

Once approved, switch to `plan-change.md` to publish. Finish with a version2 handoff
(`../SKILL.md`) recording illness start, `feedback:` refs, decisions, return check,
receipts, and an open `agent:illness-YYYY-MM-DD` issue (`category: coaching`,
`level: attention`)—resolved only with evidence that the return check passed.
