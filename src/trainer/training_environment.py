"""User-approved training environment: gear per location and confirmed movement constraints.

Stored at bot_state.athlete_goals_v1.training_environment with revision history.
Writes are preview/commit with a stale-basis hash, like strategy revisions. No
training decision, Calendar or Hevy change follows from recording it.
"""

import copy

from trainer import exercise_library
from trainer.exercise_selection import TrainingEnvironmentError, validate_environment
from trainer.training_strategy import digest
from trainer.state_store import StateStore

KEY = "training_environment"
HISTORY = "training_environment_history_v1"
SERVER_FIELDS = ("revision", "updated_at", "approval_source", "reason", "request_hash")


def current(state):
    return (state.get("athlete_goals_v1") or {}).get(KEY)


def validate(request, athlete, library=None):
    if (
        not isinstance(request, dict)
        or request.get("version") != 1
        or request.get("athlete_id") != athlete
    ):
        raise TrainingEnvironmentError("invalid_environment_request")
    for key in ("approval_source", "reason"):
        if not isinstance(request.get(key), str) or not request[key].strip():
            raise TrainingEnvironmentError("environment_provenance_required")
    if "expected_hash" not in request or not (
        request["expected_hash"] is None or isinstance(request["expected_hash"], str)
    ):
        raise TrainingEnvironmentError("expected_hash_required")
    request = copy.deepcopy(request)
    env = request.get("environment")
    validate_environment(
        env, library if library is not None else exercise_library.load()
    )
    # Server-managed fields may be copied back from `status`; they are always recomputed.
    for field in SERVER_FIELDS:
        env.pop(field, None)
    return request


def revise(state, request, now):
    """Pure transition; the store applies it under a row lock."""
    old = current(state)
    if old and old.get("request_hash") == digest(request):
        return copy.deepcopy(state), {
            "status": "already_applied",
            "revision": old["revision"],
        }
    if (digest(old) if old else None) != request["expected_hash"]:
        raise TrainingEnvironmentError("environment_changed")
    new = copy.deepcopy(request["environment"])
    revision = (old or {}).get("revision", 0) + 1
    new.update(
        revision=revision,
        updated_at=now.isoformat(),
        approval_source=request["approval_source"],
        reason=request["reason"],
        request_hash=digest(request),
    )
    updated = copy.deepcopy(state)
    if old:
        key = str(old["revision"])
        if key in updated.get(HISTORY, {}):
            raise TrainingEnvironmentError("history_collision")
        updated.setdefault(HISTORY, {})[key] = copy.deepcopy(old)
    updated.setdefault("athlete_goals_v1", {})[KEY] = new
    return updated, {"status": "revised", "revision": revision, "hash": digest(new)}


class EnvironmentStore:
    def __init__(self, db, athlete):
        self.db, self.athlete = db, athlete

    def read(self):
        return StateStore(self.db, self.athlete, TrainingEnvironmentError).state()

    def commit(self, request, now):
        with StateStore(self.db, self.athlete, TrainingEnvironmentError).locked() as tx:
            state, result = revise(tx.state, request, now)
            if result["status"] == "revised":
                tx.replace(state)
            return result
