import copy
from contextlib import contextmanager
from datetime import timedelta
import json
import unittest

from trainer.trainer_handoffs import HandoffJournal, JOURNAL_KEY, prepare_handoff
from tests.test_trainer_queries import NOW


def handoff():
    return dict(
        version=2,
        athlete_id="alex",
        approval_id="approved",
        summary="Reviewed actual movements",
        evidence=[
            dict(
                query_id="query-123",
                query="exposure",
                query_version=1,
                calculation_version=1,
                athlete_id="alex",
                as_of=(NOW - timedelta(minutes=1)).isoformat(),
                result_hash="a" * 64,
                record_refs=["workout:hevy:sunday"],
            )
        ],
        decisions=[
            dict(
                text="Dips count as pressing regardless of title",
                evidence_refs=["workout:hevy:sunday"],
            )
        ],
        changes=[],
        validation=["Actual set rows checked"],
        limitations=["Effort unknown"],
        next_actions=[],
        new_issues=[],
        issue_updates=[],
    )


class JournalDB:
    def __init__(self):
        self.state = {
            JOURNAL_KEY: {
                "latest_packet": {"private": "legacy"},
                "handoffs": [{"handoff_id": "old"}],
                "issues": {"agent:old": {"status": "open"}},
            },
            "unrelated": {"keep": True},
        }
        self.calls = []

    @contextmanager
    def get_cursor(self):
        db = self

        class JournalCursor:
            def execute(self, sql, params):
                db.calls.append((sql, params))
                if sql.startswith("UPDATE"):
                    db.state[JOURNAL_KEY].update(json.loads(params[2]))

            def fetchone(self):
                journal = db.state[JOURNAL_KEY]
                return copy.deepcopy(
                    dict(
                        handoffs=journal["handoffs"],
                        issues=journal["issues"],
                        approval_id="approved",
                    )
                )

        yield JournalCursor()


class HandoffTests(unittest.TestCase):
    def test_legacy_copied_concerns_are_references_not_a_second_live_symptom_list(self):
        db = JournalDB()
        db.state[JOURNAL_KEY]["issues"]["concern:old-intake"] = {
            "status": "open",
            "evidence": {"raw_text": "historical shoulder statement"},
        }
        before = copy.deepcopy(db.state)
        result = HandoffJournal(db, "alex").read()
        self.assertEqual(result["open_issues"], [{"status": "open"}])
        self.assertEqual(
            result["historical_concern_issue_refs"], ["concern:old-intake"]
        )
        self.assertEqual(db.state, before)

    def prepare(self, value):
        return prepare_handoff(
            value, "alex", "approved", {"agent:old": {"status": "open"}}, NOW
        )

    def test_record_does_not_mutate_input_or_copy_results(self):
        value = handoff()
        before = copy.deepcopy(value)
        record = self.prepare(value)
        self.assertEqual(value, before)
        self.assertTrue(record["handoff_id"].startswith("handoff-"))
        value["evidence"][0]["data"] = {"copied": "report"}
        with self.assertRaisesRegex(ValueError, "invalid_query_receipt"):
            self.prepare(value)

    def test_cross_athlete_and_unknown_reference_rejected(self):
        for change in ("athlete", "receipt", "reference", "future"):
            value = handoff()
            if change == "athlete":
                value["athlete_id"] = "someone_else"
            elif change == "receipt":
                value["evidence"][0]["athlete_id"] = "someone_else"
            elif change == "reference":
                value["decisions"][0]["evidence_refs"] = ["missing"]
            else:
                value["evidence"][0]["as_of"] = (NOW + timedelta(seconds=1)).isoformat()
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.prepare(value)

    def test_training_publication_requires_source_and_current_approval(self):
        value = handoff()
        value["changes"] = [
            dict(
                description="Change bench",
                area="training",
                status="implemented",
                approval_source="",
            )
        ]
        with self.assertRaisesRegex(ValueError, "training_approval_required"):
            self.prepare(value)
        value["changes"][0]["approval_source"] = "Athlete approved in chat"
        value["approval_id"] = "stale"
        with self.assertRaisesRegex(ValueError, "approval_changed"):
            self.prepare(value)
        value["approval_id"] = "approved"
        self.prepare(value)

    def test_cannot_resolve_without_evidence_or_reset_existing_issue(self):
        value = handoff()
        value["issue_updates"] = [dict(id="agent:old", status="resolved", evidence="")]
        with self.assertRaisesRegex(ValueError, "resolution_evidence_required"):
            self.prepare(value)
        value["issue_updates"] = []
        value["new_issues"] = [
            dict(
                id="agent:old",
                title="Overwrite",
                category="operations",
                level="info",
                evidence_refs=["query-123"],
            )
        ]
        with self.assertRaisesRegex(ValueError, "issue_already_exists"):
            self.prepare(value)

    def test_save_preserves_legacy_and_unrelated_state_and_is_idempotent(self):
        db = JournalDB()
        journal = HandoffJournal(db, "alex")
        a = journal.save(handoff(), now=NOW)
        b = journal.save(handoff(), now=NOW + timedelta(minutes=1))
        self.assertEqual(a, b)
        self.assertEqual(len(db.state[JOURNAL_KEY]["handoffs"]), 2)
        self.assertEqual(db.state[JOURNAL_KEY]["latest_packet"], {"private": "legacy"})
        self.assertEqual(db.state["unrelated"], {"keep": True})
        self.assertEqual(sum(sql.startswith("UPDATE") for sql, _ in db.calls), 1)
        self.assertTrue(all("latest_packet" not in sql for sql, _ in db.calls))
        self.assertEqual(journal.read()["handoffs"], [a])
        self.assertEqual(len(journal.read()["open_issues"]), 1)


if __name__ == "__main__":
    unittest.main()
