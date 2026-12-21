"""Strategy revisions and explicit program compatibility receipts.

The coaching session proposes strategy revisions and the athlete approves them; this module
only records them.

No training decisions, calendar writes, or automatic phase advancement.
"""

import copy
from datetime import date, datetime
import hashlib
import json
from trainer.state_store import StateStore

HISTORY = "macrocycle_history_v1"
LEDGER = "training_strategy_v1"


class StrategyError(ValueError):
    pass


def digest(value):
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


def reference(plan):
    return {
        k: plan.get(v)
        for k, v in [
            ("plan_id", "plan_id"),
            ("revision", "revision"),
            ("block_id", "current_block_id"),
        ]
    }


def current_program(state):
    return state.get("approved_coaching_weeks", {}).get(
        state.get("current_approved_coaching_week")
    )


def consistency(plan, program, ledger=None):
    """A source reference is historical; reconciliation never rewrites it."""
    ref = reference(plan or {})
    result = dict(
        current_macrocycle=ref,
        source_macrocycle=(program or {}).get("source_macrocycle"),
    )
    if not plan or not ref["plan_id"] or not ref["revision"] or not ref["block_id"]:
        return dict(result, status="strategy_missing")
    if not program or program.get("status") != "approved":
        return dict(result, status="program_missing")
    proof = (ledger or {}).get("alignment", {})
    if (
        proof.get("macrocycle") == ref
        and proof.get("approval_id") == program.get("approval_id")
        and proof.get("program_hash") == digest(program)
        and proof.get("macrocycle_hash") == digest(plan)
    ):
        return dict(result, status=proof["status"], reconciliation=proof)
    if program.get("source_macrocycle") == ref:
        return dict(result, status="aligned", basis="published_from_current_strategy")
    return dict(
        result,
        status="review_required",
        reason="Strategy changed; dated program compatibility has not been recorded.",
    )


def status(state):
    return consistency(
        state.get("athlete_goals_v1", {}).get("macrocycle_plan"),
        current_program(state),
        state.get(LEDGER),
    )


def validate(request, athlete):
    if (
        not isinstance(request, dict)
        or request.get("version") != 1
        or request.get("athlete_id") != athlete
    ):
        raise StrategyError("invalid_strategy_request")
    for key in ("approval_source", "reason", "expected_macrocycle_hash"):
        if not isinstance(request.get(key), str) or not request[key].strip():
            raise StrategyError("strategy_provenance_required")
    if request.get("program_decision") not in (
        "compatible_unchanged",
        "requires_replan",
    ):
        raise StrategyError("explicit_program_decision_required")
    if not isinstance(request.get("evidence"), list) or not request["evidence"]:
        raise StrategyError("strategy_evidence_required")
    for receipt in request["evidence"]:
        if (
            not isinstance(receipt, dict)
            or receipt.get("athlete_id") != athlete
            or not receipt.get("query_id")
            or not receipt.get("result_hash")
        ):
            raise StrategyError("invalid_evidence_receipt")
    plan = request.get("macrocycle")
    if (
        not isinstance(plan, dict)
        or not isinstance(plan.get("plan_id"), str)
        or not plan["plan_id"].strip()
    ):
        raise StrategyError("invalid_macrocycle")
    if (
        type(plan.get("revision")) is not int
        or plan["revision"] < 1
        or plan.get("status") not in ("draft", "active")
    ):
        raise StrategyError("invalid_macrocycle_revision")
    blocks = plan.get("blocks")
    if (
        not isinstance(blocks, list)
        or not blocks
        or any(
            not isinstance(b, dict) or not b.get("block_id") or not b.get("purpose")
            for b in blocks
        )
    ):
        raise StrategyError("invalid_blocks")
    ids = [b["block_id"] for b in blocks]
    if len(set(ids)) != len(ids) or plan.get("current_block_id") not in ids:
        raise StrategyError("invalid_current_block")
    try:
        if not plan.get("review_dates"):
            raise ValueError()
        for day in plan["review_dates"]:
            date.fromisoformat(day)
        stamp = datetime.fromisoformat(plan["evidence_as_of"].replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError()
    except (KeyError, ValueError, TypeError, AttributeError):
        raise StrategyError("invalid_strategy_dates") from None
    return copy.deepcopy(request)


def revise(state, request, now):
    """Pure transition; store applies under a row lock, including all basis checks."""
    before = state
    old = before.get("athlete_goals_v1", {}).get("macrocycle_plan")
    program = current_program(before)
    last = before.get(LEDGER, {}).get("last_revision", {})
    fingerprint = digest(request)
    if last.get("request_hash") == fingerprint:
        if (
            digest(old) == last["macrocycle_hash"]
            and digest(program) == last["program_hash"]
        ):
            return copy.deepcopy(before), {
                "status": "already_applied",
                "consistency": status(before),
            }
        raise StrategyError("revision_retry_basis_changed")
    if before.get("coaching_publication_v1", {}).get("pending"):
        raise StrategyError("publication_pending")
    if not old or digest(old) != request["expected_macrocycle_hash"]:
        raise StrategyError("strategy_changed")
    if (program or {}).get("approval_id") != request.get(
        "expected_approval_id"
    ) or digest(program) != request.get("expected_program_hash"):
        raise StrategyError("program_changed")
    plan = copy.deepcopy(request["macrocycle"])
    if plan["plan_id"] != old["plan_id"] or plan["revision"] != old["revision"] + 1:
        raise StrategyError("revision_must_increment")
    key = old["plan_id"] + ":" + str(old["revision"])
    if key in before.get(HISTORY, {}):
        raise StrategyError("history_collision")
    state = copy.deepcopy(before)
    state.setdefault(HISTORY, {})[key] = copy.deepcopy(old)
    plan["updated_at"] = now.isoformat()
    state["athlete_goals_v1"]["macrocycle_plan"] = plan
    ledger = state.setdefault(LEDGER, {})
    proof = dict(
        macrocycle=reference(plan),
        macrocycle_hash=digest(plan),
        approval_id=(program or {}).get("approval_id"),
        program_hash=digest(program),
        status="aligned"
        if request["program_decision"] == "compatible_unchanged"
        else "review_required",
        reason=request["reason"],
        approval_source=request["approval_source"],
        reviewed_at=now.isoformat(),
    )
    if not program:
        proof["status"] = "program_missing"
    ledger["alignment"] = proof
    receipt = dict(
        request_hash=fingerprint,
        macrocycle_hash=digest(plan),
        program_hash=digest(program),
        recorded_at=now.isoformat(),
        approval_source=request["approval_source"],
        reason=request["reason"],
        program_decision=request["program_decision"],
        evidence=request["evidence"],
    )
    ledger.setdefault("revisions", {})[
        plan["plan_id"] + ":" + str(plan["revision"])
    ] = receipt
    ledger["last_revision"] = receipt
    return state, dict(status="revised", consistency=status(state))


class StrategyStore:
    def __init__(self, db, athlete):
        self.db, self.athlete = db, athlete

    def read(self):
        return StateStore(self.db, self.athlete, StrategyError).state()

    def commit(self, request, now):
        request = validate(request, self.athlete)
        with StateStore(self.db, self.athlete, StrategyError).locked() as tx:
            state, result = revise(tx.state, request, now)
            tx.replace(state)
            return result
