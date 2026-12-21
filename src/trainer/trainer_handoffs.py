"""Compact decision journal. New entries reference query receipts, not reports.

Uses the existing journal key; legacy snapshots/entries remain audit history.
"""

import copy
from datetime import datetime, timezone
from trainer.trainer_metrics import clean, digest
from trainer import state_store
from trainer import settings

JOURNAL_KEY = "agent_trainer_review_v1"


def prepare_handoff(value, athlete, current_approval, issues, now):
    if now.tzinfo is None:
        raise ValueError("aware_handoff_time_required")
    required = {
        "version",
        "athlete_id",
        "approval_id",
        "summary",
        "evidence",
        "decisions",
        "changes",
        "validation",
        "limitations",
        "next_actions",
        "new_issues",
        "issue_updates",
    }
    if (
        not isinstance(value, dict)
        or set(value) != required
        or type(value["version"]) is not int
        or value["version"] != 2
    ):
        raise ValueError("invalid_handoff_schema")
    if value["athlete_id"] != athlete:
        raise ValueError("athlete_scope_mismatch")
    if not isinstance(value["summary"], str) or not value["summary"].strip():
        raise ValueError("summary_required")
    for k in required - {"version", "athlete_id", "approval_id", "summary"}:
        if not isinstance(value[k], list) or len(value[k]) > 100:
            raise ValueError("invalid_handoff_list")
    refs = set()
    for e in value["evidence"]:
        keys = {
            "query_id",
            "query",
            "query_version",
            "calculation_version",
            "athlete_id",
            "as_of",
            "result_hash",
            "record_refs",
        }
        if not isinstance(e, dict) or set(e) != keys or e["athlete_id"] != athlete:
            raise ValueError("invalid_query_receipt")
        if not isinstance(e["record_refs"], list) or any(
            not isinstance(x, str) for x in e["record_refs"]
        ):
            raise ValueError("invalid_record_references")
        if (
            not isinstance(e["result_hash"], str)
            or len(e["result_hash"]) != 64
            or any(ch not in "0123456789abcdef" for ch in e["result_hash"])
            or not isinstance(e["query_id"], str)
            or not e["query_id"].startswith("query-")
        ):
            raise ValueError("invalid_query_receipt")
        stamp = datetime.fromisoformat(e["as_of"])
        if stamp.tzinfo is None or stamp > now:
            raise ValueError("invalid_receipt_time")
        refs.update(e["record_refs"])
        refs.add(e["query_id"])
    for d in value["decisions"]:
        if (
            not isinstance(d, dict)
            or set(d) != {"text", "evidence_refs"}
            or not isinstance(d["text"], str)
            or not d["text"].strip()
        ):
            raise ValueError("invalid_decision")
        if (
            not isinstance(d["evidence_refs"], list)
            or not d["evidence_refs"]
            or any(r not in refs for r in d["evidence_refs"])
        ):
            raise ValueError("decision_reference_missing")
    for change in value["changes"]:
        if (
            not isinstance(change, dict)
            or set(change) != {"description", "area", "status", "approval_source"}
            or change["area"] not in ("technical", "training")
            or change["status"] not in ("implemented", "proposed")
        ):
            raise ValueError("invalid_change")
        if (
            not isinstance(change["description"], str)
            or not change["description"].strip()
            or not isinstance(change["approval_source"], str)
        ):
            raise ValueError("invalid_change")
        if change["area"] == "training" and change["status"] == "implemented":
            if not change["approval_source"].strip():
                raise ValueError("training_approval_required")
            if not value["approval_id"] or value["approval_id"] != current_approval:
                raise ValueError("approval_changed")
    for k in ("validation", "limitations", "next_actions"):
        if any(not isinstance(x, str) or not x.strip() for x in value[k]):
            raise ValueError("invalid_handoff_text")
    known = set(issues)
    for issue in value["new_issues"]:
        if (
            not isinstance(issue, dict)
            or set(issue) != {"id", "title", "category", "level", "evidence_refs"}
            or not isinstance(issue["id"], str)
            or not issue["id"].startswith("agent:")
        ):
            raise ValueError("invalid_new_issue")
        if issue["category"] not in (
            "coaching",
            "operations",
            "question",
            "verification",
        ) or issue["level"] not in ("info", "attention", "blocking"):
            raise ValueError("invalid_new_issue")
        if (
            not isinstance(issue["title"], str)
            or not issue["title"].strip()
            or not issue["evidence_refs"]
            or any(r not in refs for r in issue["evidence_refs"])
        ):
            raise ValueError("issue_reference_missing")
        if issue["id"] in known:
            raise ValueError("issue_already_exists")
        known.add(issue["id"])
    for update in value["issue_updates"]:
        if (
            not isinstance(update, dict)
            or set(update) != {"id", "status", "evidence"}
            or update["id"] not in known
            or update["status"] not in ("open", "waiting_for_user", "resolved")
        ):
            raise ValueError("invalid_issue_update")
        if not isinstance(update["evidence"], str) or not update["evidence"].strip():
            raise ValueError("resolution_evidence_required")
    return {
        **copy.deepcopy(value),
        "handoff_id": "handoff-" + digest(value)[:24],
        "recorded_at": now.isoformat(),
    }


class HandoffJournal:
    def __init__(self, db, athlete=None):
        self.db, self.athlete = db, athlete or settings.athlete_id()

    def read(self, history=1):
        if type(history) is not int or not 1 <= history <= 100:
            raise ValueError("invalid_history_limit")
        with self.db.get_cursor() as c:
            row = state_store.handoff_journal(c, self.athlete, JOURNAL_KEY)
        return {
            "handoffs": (row["handoffs"] or [])[-history:],
            "open_issues": [
                x
                for issue_id, x in (row["issues"] or {}).items()
                if x.get("status") != "resolved" and not issue_id.startswith("concern:")
            ],
            "historical_concern_issue_refs": [
                issue_id
                for issue_id in (row["issues"] or {})
                if issue_id.startswith("concern:")
            ],
            "concern_source": "Use the symptoms query for current concern context; copied legacy findings are audit references only.",
            "legacy_snapshots": "Retained for audit only; query current data for current facts.",
        }

    def save(self, value, now=None):
        now = now or datetime.now(timezone.utc)
        with self.db.get_cursor() as c:
            row = state_store.handoff_journal(c, self.athlete, JOURNAL_KEY, lock=True)
            entries = row["handoffs"] or []
            issues = row["issues"] or {}
            record = prepare_handoff(
                value, self.athlete, row["approval_id"], issues, now
            )
            previous = next(
                (x for x in entries if x["handoff_id"] == record["handoff_id"]), None
            )
            if previous:
                return previous
            for issue in record["new_issues"]:
                issues[issue["id"]] = {
                    **issue,
                    "status": "open",
                    "created_at": now.isoformat(),
                }
            for update in record["issue_updates"]:
                issues[update["id"]].update(
                    status=update["status"],
                    resolution_evidence=update["evidence"],
                    updated_at=now.isoformat(),
                    handoff_id=record["handoff_id"],
                )
            entries.append(record)
            # Merge only journal fields on the server; do not fetch or copy its old packets.
            payload = clean(
                {"workflow_version": 2, "handoffs": entries, "issues": issues}
            )
            state_store.merge_key(c, self.athlete, JOURNAL_KEY, payload)
            return record
