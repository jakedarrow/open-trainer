"""An older version must not drop what a newer one saved.

After an update is undone, the older program reads and rewrites bot_state keys the
newer one wrote. Each key below gets a field this program doesn't know; the key's own
writer then runs, and the field has to survive. A new key needs a case here.
"""

import ast
import copy
from datetime import timedelta
from pathlib import Path
import re
import unittest

from tests import (
    test_bodyweight,
    test_coaching_publication,
    test_exercise_selection,
    test_food_log_reminder,
    test_injury_phases,
    test_job_heartbeat,
    test_post_workout_review,
    test_sync_alerts,
    test_trainer_handoffs,
    test_training_strategy,
)

FIELD, VALUE = "from_a_newer_version", {"keep": [1, None]}
# A plain date, replaced as a whole.
NOT_OBJECTS = {"current_approved_coaching_week"}
KEY_CALLS = {"read_key": 2, "save_key": 2, "merge_key": 2}
SQL_KEY = re.compile(r"\bstate\s*->>?\s*'([a-z][a-z0-9_]*)'")


def _bot_state_keys():
    """Scan src/trainer for top-level bot_state JSON keys."""
    package = Path(__file__).resolve().parents[1] / "src" / "trainer"
    keys = set()
    for path in sorted(package.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {
            id(n.body[0].value)
            for n in ast.walk(tree)
            if isinstance(
                n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            )
            and n.body
            and isinstance(n.body[0], ast.Expr)
            and isinstance(n.body[0].value, ast.Constant)
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if id(node) in docstrings:
                    continue
                if re.fullmatch(r"[a-z][a-z0-9_]*_v1", node.value):
                    keys.add(node.value)
                keys.update(SQL_KEY.findall(node.value))
            if isinstance(node, ast.Call):
                name = getattr(node.func, "attr", getattr(node.func, "id", None))
                index = KEY_CALLS.get(name)
                if index is not None and len(node.args) > index:
                    arg = node.args[index]
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        keys.add(arg.value)
    return keys


def plant(*objects):
    for value in objects:
        value[FIELD] = copy.deepcopy(VALUE)


class UnknownFieldsTest(unittest.TestCase):
    def kept(self, *objects):
        for value in objects:
            self.assertEqual(value.get(FIELD), VALUE)

    def test_every_key_has_a_case(self):
        source = Path(__file__).read_text(encoding="utf-8")
        keys = _bot_state_keys() - NOT_OBJECTS
        self.assertEqual({k for k in keys if f'"{k}"' not in source}, set())

    def test_strategy_revision(self):
        from trainer.training_strategy import revise, validate

        t = test_training_strategy
        state = t.state()
        state["macrocycle_history_v1"] = {"plan:0": {}}
        state["training_strategy_v1"] = {"revisions": {"plan:0": {}}}
        plant(
            state["athlete_goals_v1"],
            state["macrocycle_history_v1"]["plan:0"],
            state["training_strategy_v1"],
            state["training_strategy_v1"]["revisions"]["plan:0"],
            state["athlete_goals_v1"]["macrocycle_plan"],
        )
        new, _ = revise(state, validate(t.request(state), "test"), t.NOW)
        self.kept(
            new["athlete_goals_v1"],
            new["macrocycle_history_v1"]["plan:0"],
            new["training_strategy_v1"],
            new["training_strategy_v1"]["revisions"]["plan:0"],
            # The replaced plan itself is kept whole in the history.
            new["macrocycle_history_v1"]["plan:1"],
        )

    def test_environment_revision(self):
        from trainer.training_environment import revise, validate

        t = test_exercise_selection
        state = {
            "athlete_goals_v1": {"training_environment": {"revision": 1}},
            "training_environment_history_v1": {"0": {}},
        }
        plant(
            state["athlete_goals_v1"],
            state["athlete_goals_v1"]["training_environment"],
            state["training_environment_history_v1"]["0"],
        )
        old = t.digest(state["athlete_goals_v1"]["training_environment"])
        request = validate(t.request(t.environment(), old), "test", t.LIB)
        new, _ = revise(state, request, t.NOW)
        self.kept(
            new["athlete_goals_v1"],
            new["training_environment_history_v1"]["0"],
            new["training_environment_history_v1"]["1"],
        )

    def test_injury_phase_change(self):
        t = test_injury_phases
        state = t.started("reintroduce")
        book = state["injury_phases_v1"]
        plant(book, book["records"]["right_shoulder"], book["history"][0])
        request = t.req("regress", state, to_phase="protect")
        new, _ = t.transition(
            state, request, t.DAY0 + timedelta(days=1), t.verified({})
        )
        book = new["injury_phases_v1"]
        self.kept(book, book["records"]["right_shoulder"], book["history"][0])

    def test_publishing_a_program(self):
        from trainer.coaching_publication import finalize, stage

        t = test_coaching_publication
        state = t.state()
        state["approved_program_history_v1"] = {"older": {}}
        state["coaching_publication_v1"] = {}
        plant(
            state["coaching_publication_v1"],
            state["approved_coaching_weeks"]["old"],
            state["approved_program_history_v1"]["older"],
        )
        m = t.manifest()
        # A program already approved for the same week moves to the history whole.
        state["approved_coaching_weeks"][m["target_start"]] = {"approval_id": "same"}
        plant(state["approved_coaching_weeks"][m["target_start"]])
        new, _ = stage(state, m, t.NOW)
        new, _ = finalize(new, t.snap(t.row(m)), t.NOW)
        self.kept(
            new["coaching_publication_v1"],
            new["approved_coaching_weeks"]["old"],
            new["approved_program_history_v1"]["older"],
            new["approved_program_history_v1"]["same"],
        )

    def test_check_ins(self):
        t = test_post_workout_review
        key = "post_workout_review_v1"
        state = t.new_state(t.NOW - timedelta(hours=3), "alex", "channel", "1")
        store, api = t.MemoryStore(state, [t.workout()]), t.FakeAPI()
        api.store = store
        t.tick(store, api, t.NOW)
        saved = store.root[key]
        self.assertTrue(saved["sessions"] and saved["outbox"])
        session, event = next(iter(saved["sessions"])), next(iter(saved["outbox"]))
        plant(saved, saved["sessions"][session], saved["outbox"][event])
        count = len(store.saves)
        t.tick(store, api, t.NOW + timedelta(minutes=30))
        self.assertGreater(len(store.saves), count)
        saved = store.root[key]
        self.kept(saved, saved["sessions"][session], saved["outbox"][event])

    def test_weigh_ins_and_the_food_reminder(self):
        for t, key, first in (
            (test_bodyweight, "bodyweight_v1", test_bodyweight.MORNING),
            (
                test_food_log_reminder,
                "food_log_reminder_v1",
                test_food_log_reminder.at(20, 50),
            ),
        ):
            with self.subTest(key):
                store = t.MemoryStore()
                api = t.FakeAPI(store)
                run = lambda now, t=t, s=store, a=api: t.tick(  # noqa: E731
                    s, a, t.config(t.ENABLED), now=now
                )
                api.now = first
                run(first)
                saved = store.root[key]
                event = next(iter(saved["outbox"]))
                plant(saved, saved["outbox"][event])
                count = len(store.saves)
                run(first + timedelta(days=1))
                self.assertGreater(len(store.saves), count)
                saved = store.root[key]
                self.kept(saved, saved["outbox"][event])

    def test_sync_alerts(self):
        self.assertEqual(test_sync_alerts.KEY, "sync_alerts_v1")
        t = test_sync_alerts
        state = t.step(t.initial())
        source = next(iter(state["incidents"]))
        plant(state, state["incidents"][source])
        new = t.step(state, t.NOW + timedelta(hours=1))
        self.kept(new, new["incidents"][source])

    def test_the_pi_fallback(self):
        self.assertEqual(test_job_heartbeat.hb.KEY, "pi_fallback_v1")
        t = test_job_heartbeat
        state = t.observe(None, t.PI_RUNNING, t.API())
        plant(state)
        self.kept(t.observe(state, t.PI_DOWN, t.API()))

    def test_the_handoff_journal(self):
        t = test_trainer_handoffs
        self.assertEqual(t.JOURNAL_KEY, "agent_trainer_review_v1")
        db = t.JournalDB()
        journal = db.state[t.JOURNAL_KEY]
        plant(journal, journal["handoffs"][0], journal["issues"]["agent:old"])
        value = t.handoff()
        value["issue_updates"] = [
            {"id": "agent:old", "status": "resolved", "evidence": "Done"}
        ]
        t.HandoffJournal(db, "alex").save(value, t.NOW)
        journal = db.state[t.JOURNAL_KEY]
        self.assertEqual(journal["issues"]["agent:old"]["status"], "resolved")
        self.kept(journal, journal["handoffs"][0], journal["issues"]["agent:old"])


if __name__ == "__main__":
    unittest.main()
