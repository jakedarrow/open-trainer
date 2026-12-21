# Strategy revisions and dated-program consistency

The coaching session drafts the strategy and judges from current evidence whether
the approved dated program still fits it; the athlete approves both. This command records
that approved judgment; it has no model, progression engine, scheduler or Calendar writer.
The canonical strategy remains athlete_goals_v1.macrocycle_plan in bot_state.

Use `python scripts/revise_strategy.py` with the private .env; global --env-file,
--athlete and --output options precede the subcommand. Output files are mode0600.
Read current goals and plan before preparing a private version1 request:

- athlete_id, approval_source and reason: exact authorized scope and rationale.
- evidence: relevant trainer query receipt objects, not copied source reports.
- expected_macrocycle_hash: training_strategy.digest(current macrocycle).
- expected_approval_id and expected_program_hash: current approved program's
  ID and digest of its **raw saved record**. Read that record using
  StrategyStore.read()/current_program(); `plan` intentionally filters its view.
- macrocycle: complete revised strategy, same plan_id, revision exactly +1,
  status draft/active, current_block_id present in unique blocks with purpose,
  explicit review_dates and aware evidence_as_of. Later phases can remain draft.
- program_decision: compatible_unchanged or requires_replan. A compatible decision
  needs the coaching session's explicit review of the current program, not
  matching IDs alone.

Run `preview --file REQUEST` to inspect the proposed strategy and consistency,
then `commit --file REQUEST` for the already authorized change. Commit rechecks
both full saved records under a row lock, refuses pending Calendar publication,
archives the previous strategy in macrocycle_history_v1, and records provenance
and program compatibility atomically. Unrelated goals, approved programs, event
IDs, Calendar receipts and other bot_state keys are preserved. Exact retries are
no-ops only while the resulting strategy and program remain unchanged.

Read `status` and `trainer.py goals` / `trainer.py plan` afterward. Plan now exposes
strategy_consistency: aligned, review_required, strategy_missing or program_missing.
Aligned means published from this strategy or explicitly reviewed as compatible
with it. It is not a fresh Calendar readback or approval of injury/race readiness.
A compatibility receipt binds both complete saved records; subsequent changes
invalidate it. No background monitor or notification is enabled.

Keep a program's source_macrocycle as its historical planning basis. Revising
strategy does not rewrite that reference or manufacture a new program approval.
The reconciliation receipt explains why an older-basis program still fits. If
requires_replan is recorded, the existing prescription remains active and the
mismatch stays visible until the coaching session revises the dated program, the athlete
approves it, and it is published through COACHING_PUBLICATION.md. No automatic progression or Calendar edits follow.
Finish with a compact decision handoff referring to the revisions and receipts.
