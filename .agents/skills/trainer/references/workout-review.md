# Workout review and next-session assessment

Follow `../SKILL.md`. **Owns:** judging one completed workout and assessing the next
session ("how should I train today?").

## Transitions

- **Illness** (cold, flu, fever, stomach bug; not joint pain) -> `illness-return.md`
  with the facts and receipts already retrieved.
- **Approved change to a coming session or any publishing** -> `plan-change.md` with
  the change, approval words, approved destinations, and evidence.
- **Drafting a new dated week** -> `weekly-planning.md`.
- **Authorized strategy revision** -> `docs/TRAINING_STRATEGY.md` (`trainer strategy`).

## What to read

Start with `goals`, `plan`, and `handoff`, then pull what the question needs:

- **Latest workout:** `workouts --days 3 --limit 3`, `feedback --days 3 --limit 3`,
  and `symptoms` (narrow if the athlete names a specific session).
- **Open replies:** `trainer replies list`: check-in replies nobody has dealt with yet.
- **Next session:** `recovery --days 14`. Note which vitals (resting HR, HRV, sleep,
  wrist temp, breathing rate, SpO2) sit away from the athlete's baseline and for how
  many days, alongside how they actually feel.
- **Runs:** `runs --days 3` for duration, average pace (includes walk breaks), and
  average HR vs. the easy-run baseline. Check `feedback[].effort` first (Apple
  effort, Watch rating, reply) so you don't re-ask for an effort already logged; ask
  when a run came out harder; treat `unknown` as missing data, not easy.
- **Lifting:** `exposure` for actual movement sets (regardless of session title) and
  `exercise --name "EXACT TITLE" --limit 3` for recent progression. Review unmapped
  exercises or missing sets; for a proposed strength change, run
  `exposure --planned PATH` and explain the overlap/effort/symptom rationale before
  publishing.
- **Walking or data issues:** `steps` when walking targets matter; `health`
  (optionally `--external`) for stale imports, missing workouts, or delivery issues.

## Coach and record

- Compare actual exercises/dose against the approved prescription and the athlete's
  own words. Separate facts, uncertainties, and recommendations; never infer a
  diagnosis or readiness from a single metric, and never advance a phase just
  because a review date passed.
- Answer the athlete's question directly and recommend any concrete adjustment for
  their approval before handing off to `plan-change.md`.
- Deal with every open reply before you finish: read each one, act on it, then
  `trainer replies close ID --outcome OUTCOME --note "..."`.
  - **`possible_pain` marked `untracked`:** ask the athlete, in plain words, whether to
    track it, quoting what they said and when. Start a concern (`docs/INJURY_PHASES.md`)
    only after a clear yes. Close it as `concern_proposed` once they answer, either way;
    until then leave it open. `unclear` means ask what they meant.
  - **A request about the check-ins, app or trainer itself:** write it down where the
    athlete keeps those, then close it as `added_to_backlog`.
  - **A plan change:** close it as `plan_changed` after it is approved and published.
  - **Nothing to do:** close it as `nothing_needed`. Add a note if it mentioned pain.
  - Tell the athlete in one or two lines what you closed and what still needs them.
- Finish a substantive review with a compact version2 handoff (`../SKILL.md`).
