# Trainer skills

This document describes the routine coaching jobs, which ones have dedicated
skills, the shared shape every skill follows, and how skills hand off to one
another.

A skill is a focused set of instructions an agent session loads for one job. It
does not add a separate rules engine: it specifies which database queries to
read, which decisions require coaching judgment, what the athlete must approve,
and which CLI command performs any write. A job earns a skill when it occurs
regularly, takes several steps that are easy to get out of order, and is not
already covered by an existing skill, a query, or `AGENTS.md`.

## Routine jobs

| Job | Owner | Notes |
|---|---|---|
| Review a single workout and next session | `trainer-workout-review` | Reads workouts, feedback, recovery, runs and exercise exposure; hands plan changes to `trainer-plan-change` and illness to `trainer-illness-return`. |
| Plan the next dated week | `trainer-weekly-planning` | Drafts a new Monday–Sunday program using `docs/PROGRESSION.md`, recovery, bodyweight trend and calendar availability; hands the approved week to `trainer-plan-change`. |
| Illness and return to training | `trainer-illness-return` | Combines athlete symptoms with `recovery` baselines, applies full-rest vs. lighter-session rules, agrees on a return check, and hands approved changes to `trainer-plan-change`. |
| Mid-week plan change and publishing | `trainer-plan-change` | Sole owner of `trainer publish`, Calendar readback verification, and stuck-publish recovery (`abandon`). |
| Strategy revisions | `docs/TRAINING_STRATEGY.md` | `trainer strategy` (`preview` / `commit`) for macrocycle changes and dated-program consistency checks. |
| Injury phase transitions | `docs/INJURY_PHASES.md` | `trainer injury` for evidence-gated return-to-training phases. |
| Daily readiness ("how should I train today?") | `trainer-workout-review` | Covered by next-session assessment + `recovery` query; no readiness score. |
| Sync and data trouble | `docs/SYNC_ALERTS.md` | Operational, not coaching (`trainer query health`). |

## Shared skill shape

**Where skills live.** One folder per skill in `.agents/skills/<name>/SKILL.md`,
named `trainer-<job>`, listed under Skills in `AGENTS.md`.

**What every skill does:**

1. **Declares ownership clearly.** Front-matter `description` and the opening
   section state what the skill owns and when to hand off to a sibling skill.
2. **Reads current facts through `trainer query`.** Uses canonical database
   queries—never stale handoffs, files or memory—and respects coverage,
   partial days and receipts. Null is missing data, never normal, and silence
   is never clearance.
3. **Does no calculations.** All math lives in shared Python code (`recovery`,
   `runs`, `adherence`, `weight`, `nutrition`). The skill supplies judgment,
   never copied thresholds or ad-hoc arithmetic.
4. **Asks the athlete what the data can't tell.** Plain language, with a
   concrete recommendation.
5. **Requires approval before publishing.** The athlete approves the concrete
   change and its destinations (Calendar, Hevy, Watch).
6. **Hands writing to the owning command.** Only `trainer-plan-change` runs
   `trainer publish`. Other writes use their dedicated commands
   (`trainer injury`, `trainer strategy`, `trainer discord attach --confirm`)
   after athlete confirmation.
7. **Records the decision** with `trainer query handoff --file`, citing query
   receipts rather than copying raw query outputs.

## Hand-offs

A hand-off passes the decision and its evidence (the athlete's approval text,
approved destinations, query receipts), not a copy of raw data. The receiving
skill re-reads `plan` before acting:

- Workout review hears illness -> `trainer-illness-return`.
- Illness return changes this week -> `trainer-plan-change` to publish; changes
  reaching next week -> `trainer-weekly-planning`.
- Workout review proposes a coming-session change -> `trainer-plan-change`.
- Weekly planning gets a week approved -> `trainer-plan-change` to publish.
