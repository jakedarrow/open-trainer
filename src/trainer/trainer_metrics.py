"""Shared factual normalization and calculations; no reports or database writes."""

from datetime import date, datetime, timedelta
from decimal import Decimal
import hashlib
import json
from zoneinfo import ZoneInfo
from trainer.trainer_core import (
    instant,
    is_lift_source,
    kind,
    lift_source_priority,
    overlaps,
    workout_effort,
)
from trainer.running_workout_delivery import RunningPlanError, validate_document

METRIC_VERSION = 2


def clean(value):
    if isinstance(value, dict):
        return {str(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def digest(value):
    return hashlib.sha256(
        json.dumps(
            clean(value), sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    ).hexdigest()


def fields(value, names):
    return {k: clean(value[k]) for k in names if k in value}


def concern_context(rows):
    """Group repeated statements for display, retaining every source identity.

    Storage status is historical metadata, not a current symptom assessment.
    Imported workout notes need confirmation; no prose parser diagnoses or
    resolves concerns here.
    """
    groups = {}
    for raw in rows:
        row = clean(raw)
        reported = row.get("source") in (
            "chat",
            "discord",
            "intake_form",
            "intake_survey",
        )
        evidence_type = (
            "reported_concern" if reported else "source_note_requires_confirmation"
        )
        key = (
            row.get("canonical_region"),
            row.get("side"),
            row.get("category"),
            " ".join((row.get("raw_text") or "").split()).casefold(),
            evidence_type,
        )
        if key not in groups:
            groups[key] = {
                **row,
                "evidence_type": evidence_type,
                "current_symptoms": "not_established_by_record",
                "source_records": [],
            }
        group = groups[key]
        group["source_records"].append(
            fields(
                row,
                (
                    "id",
                    "source",
                    "status",
                    "severity",
                    "first_reported_date",
                    "last_mentioned_date",
                ),
            )
        )
        for name, choose in (
            ("first_reported_date", min),
            ("last_mentioned_date", max),
        ):
            values = [x for x in (group.get(name), row.get(name)) if x]
            group[name] = choose(values) if values else None
    result = {
        "reported_concerns": [],
        "unconfirmed_source_notes": [],
        "source_record_count": len(rows),
    }
    for group in groups.values():
        group["record_count"] = len(group["source_records"])
        category = (
            "reported_concerns"
            if group["evidence_type"] == "reported_concern"
            else "unconfirmed_source_notes"
        )
        result[category].append(group)
    return result


def group_workouts(rows, sets):
    """Prefer structured lifting details (OpenTrainer / Hevy) while retaining every source identity."""
    groups = []
    for row in sorted(
        rows,
        key=lambda w: (lift_source_priority(w["source"]), instant(w["start_time"])),
    ):
        category = kind(row) or row["workout_type"]
        candidate = {**clean(row), "kind": category}
        match = next(
            (
                g
                for g in groups
                if g["kind"] in ("run", "lift")
                and row["source"] not in {s["source"] for s in g["sources"]}
                and overlaps(g, candidate)
            ),
            None,
        )
        alias = {"source": row["source"], "external_id": row["external_id"]}
        if match:
            match["sources"].append(alias)
            continue
        key = f"{row['source']}:{row['external_id']}"
        candidate.update(
            id=digest(key)[:20], evidence_ref="workout:" + key, sources=[alias], sets=[]
        )
        if is_lift_source(row["source"]):
            candidate["sets"] = [
                clean(s)
                for s in sets
                if s["source"] == row["source"]
                and s["workout_external_id"] == row["external_id"]
            ]
        groups.append(candidate)
    return sorted(groups, key=lambda g: instant(g["start_time"]), reverse=True)


def safe_approval(approval):
    if not approval:
        return None
    result = fields(
        approval,
        (
            "approval_id",
            "approved_at",
            "status",
            "approval_source",
            "program_id",
            "revision",
            "source_macrocycle",
            "source_approval_id",
        ),
    )
    result["plan"] = fields(
        approval.get("plan", {}),
        (
            "target_start",
            "target_end",
            "title",
            "days",
            "support_block",
            "reported_symptoms",
            "scheduling_preferences",
            "source_note",
        ),
    )
    implementation = approval.get("implementation_state", {})
    receipt = implementation.get("publication_receipt", {})
    result["publication"] = fields(
        receipt,
        (
            "approval_id",
            "status",
            "schedule",
            "hevy_verified_at",
            "calendar_verified_at",
            "destinations",
            "sessions",
        ),
    )
    # Delivery verification is evidence, not a guarantee of present device state.
    result["watch_verification"] = fields(
        implementation.get("watch_delivery_verification", {}),
        (
            "verified_at",
            "verification_source",
            "verified_scope",
            "workout_title",
            "watch",
            "automatic_delivery_verified",
            "per_workout_iphone_approval",
        ),
    )
    document = implementation.get("watch_running_workouts")
    if document:
        try:
            result["watch_runs"] = validate_document(document, approval)
            result["watch_contract_status"] = "valid"
        except RunningPlanError:
            result["watch_contract_status"] = "invalid"
    else:
        result["watch_contract_status"] = "missing"
    return result


MORNING_OVER = timedelta(days=2)


def compact_feedback(state, start, now):
    result = []
    for sid, s in state.get("sessions", {}).items():
        within = s.get("end_time") and start <= instant(s["end_time"]) <= now
        replies = s.get("feedback", [])
        open_replies = sum(not f.get("handled") for f in replies)
        if not within and not open_replies:
            continue
        item = fields(
            s,
            (
                "id",
                "kind",
                "local_day",
                "timezone",
                "aliases",
                "start_time",
                "end_time",
                "duration_min",
                "approval_id",
                "review_status",
                "planned_kind",
                "morning_combined_with_post",
                "tracked_concerns",
            ),
        )
        item["id"] = sid
        item["evidence_ref"] = "feedback:" + sid
        # Open until `trainer replies close`; the stored status only tracks prompts.
        item["open_replies"] = open_replies
        if (
            replies
            and not open_replies
            and (
                s.get("review_status") == "ready_for_coach_review"
                # The next-morning check has come and gone unanswered.
                or (s.get("end_time") and now - instant(s["end_time"]) > MORNING_OVER)
            )
        ):
            item["review_status"] = "reviewed"
        # The workout's effort and its source; Apple's score and the athlete's reply are both kept.
        if s.get("kind") in ("run", "lift"):
            item["effort"] = workout_effort(s)
        item["responses"] = [
            fields(
                f,
                (
                    "text",
                    "effort_0_10",
                    "symptom_assessment",
                    "message_id",
                    "received_at",
                    "phase",
                    "routing",
                    "concern_ids",
                    "handled",
                ),
            )
            for f in replies
        ]
        item["delivery"] = [
            {
                "event_key": k,
                **fields(
                    e,
                    (
                        "status",
                        "phase",
                        "message_id",
                        "sent_at",
                        "attempted_at",
                        "combined_into",
                    ),
                ),
            }
            for k, e in state.get("outbox", {}).items()
            if e.get("session_id") == sid
        ]
        result.append(item)
    return sorted(result, key=lambda r: (r.get("local_day", ""), r["id"]), reverse=True)


def step_progress(metrics, now, zone, target=None, days=7):
    """Closed local days only; missing records and nonwear are not zero steps."""
    import statistics

    today = now.astimezone(ZoneInfo(zone)).date()
    start = today - timedelta(days=days)
    rows = {
        str(r["date"]): r.get("step_count")
        for r in metrics
        if start <= date.fromisoformat(str(r["date"])) < today
    }
    values = [
        int(n)
        for n in rows.values()
        if isinstance(n, (int, float, Decimal)) and not isinstance(n, bool) and n >= 0
    ]
    expected = [str(start + timedelta(days=i)) for i in range(days)]
    valid = {
        d
        for d, n in rows.items()
        if isinstance(n, (int, float, Decimal)) and not isinstance(n, bool) and n >= 0
    }
    return {
        "window_start": str(start),
        "window_end": str(today - timedelta(days=1)),
        "recorded_days": len(values),
        "expected_days": days,
        "missing_dates": [d for d in expected if d not in valid],
        "average_steps": round(statistics.mean(values)) if values else None,
        "median_steps": round(statistics.median(values)) if values else None,
        "days_at_long_term_goal": (
            sum(n >= target for n in values) if target is not None else None
        ),
        "long_term_goal_steps": target,
        "today_excluded_as_partial": True,
        "includes_running": True,
        "interpretation": "Observed steps only; no automatic progression, completion target, or symptom clearance.",
    }
