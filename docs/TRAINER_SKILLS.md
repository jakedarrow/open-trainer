# Trainer skills

This document explains how coaching instructions are organized, why Open Trainer
uses one `trainer` skill with per-job reference files instead of separate skills per
job, and how sessions move between jobs.

## How instructions divide

- **The Coach (`.agents/skills/trainer/`):** coaching identity, the `trainer` CLI
  toolkit, core principles, and per-job reference files (`references/*.md`).
- **The Athlete (PostgreSQL `goals` & `injuries`):** athlete-specific priorities,
  coaching preferences, training constraints, equipment/locations, and active
  injuries—read live via `trainer query`, never hardcoded into the skill.
- **The Codebase (`AGENTS.md`):** repo layout, test/lint commands, and privacy
  rules, pointing coaching sessions at `.agents/skills/trainer/SKILL.md`.

## Single skill vs. separate skills

Earlier versions shipped four separate skills (`trainer-workout-review`,
`trainer-weekly-planning`, `trainer-illness-return`, `trainer-plan-change`).
Consolidating them into one `trainer` router skill with per-job reference files
solves four problems that grew with every added job:

| Aspect | Separate skills per job | One `trainer` skill + `references/` (current) |
|---|---|---|
| **Shared rules & identity** | Repeated across every `SKILL.md`; adding a job meant editing every sibling. | Stated once in `.agents/skills/trainer/SKILL.md`. |
| **Triggering & context** | Multiple long descriptions competed in every session's prompt, even outside coaching. | One `trainer` skill triggers for coaching; `SKILL.md` loads only the `references/<job>.md` file(s) needed for that turn. |
| **Multi-job conversations** | Real chats cross boundaries (e.g. review a workout, note an illness, adjust the week, and publish), forcing formal hand-offs between sibling skills. | Load the next reference file in the same skill context without losing retrieved facts. |
| **Adding a new job** | New folder, new local symlink, and cross-link edits in every sibling skill. | Add one file in `references/` and one row in `SKILL.md`. |

## Layout and routine jobs

```text
.agents/skills/trainer/
├── SKILL.md                      # Coaching identity, toolkit map, core principles, routing
└── references/
    ├── workout-review.md         # Single workout review & next-session assessment
    ├── weekly-planning.md        # Drafting the next dated Mon–Sun week
    ├── illness-return.md         # Illness decisions & return to training
    └── plan-change.md            # Mid-week edits & sole owner of `trainer publish`
```

| Job | Owner | Notes |
|---|---|---|
| Review a single workout and next session | `trainer` -> `references/workout-review.md` | Reads workouts, feedback, recovery, runs, and exercise exposure; transitions to `plan-change.md` for program changes and `illness-return.md` for illness. |
| Daily readiness ("how should I train today?") | `trainer` -> `references/workout-review.md` | Covered by next-session assessment + `recovery` query; no readiness score. |
| Plan the next dated week | `trainer` -> `references/weekly-planning.md` | Drafts a new Monday–Sunday program using `docs/PROGRESSION.md`, recovery, bodyweight trend, and calendar availability; transitions to `plan-change.md` once approved. |
| Illness and return to training | `trainer` -> `references/illness-return.md` | Combines athlete symptoms with `recovery` baselines, applies full-rest vs. lighter-session rules, agrees on a return check, and transitions to `plan-change.md` once approved. |
| Mid-week plan change and publishing | `trainer` -> `references/plan-change.md` | Sole owner of `trainer publish`, readback verification, and stuck-publish recovery (`abandon`). |
| Strategy revisions | `docs/TRAINING_STRATEGY.md` | `trainer strategy` (`preview` / `commit`) for macrocycle changes and dated-program consistency checks. |
| Injury phase transitions | `docs/INJURY_PHASES.md` | `trainer injury` for evidence-gated return-to-training phases. |
| Sync and data trouble | `docs/SYNC_ALERTS.md` | Operational, not coaching (`trainer query health`). |

## Transitions between jobs

When a session moves between references, carry the decision and its evidence
(approval words, approved destinations, planning basis, query receipts) without
copying raw query output. Before publishing, `plan-change.md` always re-reads `plan`
and `goals`:

- `workout-review.md` hears illness -> `illness-return.md`.
- `illness-return.md` changes this week -> `plan-change.md` to publish; changes
  reaching next week -> `weekly-planning.md`.
- `workout-review.md` proposes a coming-session change -> `plan-change.md`.
- `weekly-planning.md` gets a week approved -> `plan-change.md` to publish.
