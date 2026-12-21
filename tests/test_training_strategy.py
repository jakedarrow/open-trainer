import copy
from datetime import datetime, timezone
import unittest
from trainer.training_strategy import (
    digest,
    reference,
    status,
    validate,
    revise,
    StrategyError,
)

NOW = datetime(2026, 11, 3, tzinfo=timezone.utc)


def state():
    p = dict(
        plan_id="plan",
        revision=1,
        current_block_id="base",
        status="draft",
        blocks=[dict(block_id="base", purpose="Base")],
        review_dates=["2026-11-08"],
        evidence_as_of=NOW.isoformat(),
    )
    a = dict(
        approval_id="approval",
        status="approved",
        source_macrocycle=reference(p),
        plan={"days": [{"event_id": "event"}]},
    )
    return dict(
        athlete_goals_v1={"macrocycle_plan": p, "daily_steps": {"keep": True}},
        approved_coaching_weeks={"week": a},
        current_approved_coaching_week="week",
        other={"keep": True},
    )


def request(s):
    plan = copy.deepcopy(s["athlete_goals_v1"]["macrocycle_plan"])
    plan.update(
        revision=2,
        current_block_id="travel",
        blocks=[dict(block_id="travel", purpose="Travel maintenance")],
    )
    return dict(
        version=1,
        athlete_id="test",
        macrocycle=plan,
        expected_macrocycle_hash=digest(s["athlete_goals_v1"]["macrocycle_plan"]),
        expected_approval_id="approval",
        expected_program_hash=digest(s["approved_coaching_weeks"]["week"]),
        program_decision="compatible_unchanged",
        approval_source="User approved revision in chat",
        reason="Travel program already reflects this strategy",
        evidence=[dict(athlete_id="test", query_id="query-test", result_hash="test")],
    )


class StrategyTests(unittest.TestCase):
    def test_revision_preserves_history_program_and_unrelated_state(self):
        s = state()
        before = copy.deepcopy(s)
        r = validate(request(s), "test")
        updated, result = revise(s, r, NOW)
        self.assertEqual(s, before)
        self.assertEqual(
            updated["macrocycle_history_v1"]["plan:1"],
            before["athlete_goals_v1"]["macrocycle_plan"],
        )
        for key in (
            "approved_coaching_weeks",
            "current_approved_coaching_week",
            "other",
        ):
            self.assertEqual(updated[key], before[key])
        self.assertEqual(
            updated["athlete_goals_v1"]["daily_steps"],
            before["athlete_goals_v1"]["daily_steps"],
        )
        self.assertEqual(result["consistency"]["status"], "aligned")
        self.assertEqual(result["consistency"]["source_macrocycle"]["revision"], 1)
        self.assertEqual(result["consistency"]["current_macrocycle"]["revision"], 2)
        self.assertEqual(revise(updated, r, NOW)[1]["status"], "already_applied")

    def test_stale_strategy_program_and_pending_publication_block(self):
        for mutate in (
            lambda s: s["athlete_goals_v1"]["macrocycle_plan"].update(title="edited"),
            lambda s: s["approved_coaching_weeks"]["week"]["plan"]["days"].append(
                {"event_id": "new"}
            ),
            lambda s: s.update(
                coaching_publication_v1={"pending": {"status": "staged"}}
            ),
        ):
            s = state()
            r = request(s)
            mutate(s)
            before = copy.deepcopy(s)
            with self.assertRaises(StrategyError):
                revise(s, r, NOW)
            self.assertEqual(s, before)

    def test_drift_does_not_reuse_old_compatibility_receipt(self):
        s, _ = revise(state(), request(state()), NOW)
        s["approved_coaching_weeks"]["week"]["plan"]["days"][0]["event_id"] = "changed"
        self.assertEqual(status(s)["status"], "review_required")
        with self.assertRaises(StrategyError):
            revise(s, request(state()), NOW)
        s, _ = revise(state(), request(state()), NOW)
        s["athlete_goals_v1"]["macrocycle_plan"]["title"] = "changed"
        self.assertEqual(status(s)["status"], "review_required")

    def test_incompatible_strategy_remains_visibly_unreconciled(self):
        r = request(state())
        r["program_decision"] = "requires_replan"
        s, result = revise(state(), r, NOW)
        self.assertEqual(result["consistency"]["status"], "review_required")
        self.assertEqual(
            s["approved_coaching_weeks"], state()["approved_coaching_weeks"]
        )

    def test_invalid_scope_reference_revision_and_missing_approval_rejected(self):
        for mutate in (
            lambda r: r.update(athlete_id="other"),
            lambda r: r.update(approval_source=""),
            lambda r: r.update(evidence=[]),
            lambda r: r["macrocycle"].update(current_block_id="missing"),
            lambda r: r["macrocycle"].update(revision=True),
            lambda r: r["macrocycle"].update(review_dates=["bad"]),
        ):
            r = request(state())
            mutate(r)
            with self.assertRaises(StrategyError):
                validate(r, "test")
        for key, value in [("revision", 3), ("plan_id", "new-plan")]:
            r = request(state())
            r["macrocycle"][key] = value
            with self.assertRaises(StrategyError):
                revise(state(), r, NOW)

    def test_publication_and_legacy_program_states(self):
        s = state()
        self.assertEqual(status(s)["status"], "aligned")
        del s["approved_coaching_weeks"]["week"]["source_macrocycle"]
        self.assertEqual(status(s)["status"], "review_required")
        s["approved_coaching_weeks"] = {}
        self.assertEqual(status(s)["status"], "program_missing")
        s["athlete_goals_v1"]["macrocycle_plan"] = None
        self.assertEqual(status(s)["status"], "strategy_missing")
