"""Route plain (non-Reply) Discord messages to the one open workout check-in.

The athlete often types in the channel instead of using Discord Reply. The rule:

- exactly one check-in awaiting feedback -> save the message to that session as
  if it were a reply, and say so ("reply 'wrong' to undo");
- more than one -> save nothing, ask once which session it belongs to, and hold
  the message until he answers with a label or Replies to the right check-in;
- none -> ignore it, as before. General chat never becomes workout feedback.

Silence never resolves anything: an unanswered question leaves the messages
unassigned. State lives under ``plain_feedback`` inside the existing
``post_workout_review_v1`` JSON; no schema change. Called from
``post_workout_review.consume_replies`` (one hook) so replies and plain
messages are handled in Discord message order. ``consume_replies`` is passed in
as ``consume`` rather than imported, so this module never imports the bot.
"""

from datetime import date, datetime, timedelta, timezone
import re

from trainer.bodyweight import is_weight_message
from trainer.discord_checkins import enqueue, extract_feedback, identity
from trainer.trainer_core import instant

ROUTING_KEY = "plain_feedback"
CHECKIN_PHASES = ("post", "morning", "missing")
# A check-in is open for plain messages as long as its own prompt would be.
PENDING_WINDOW = timedelta(hours=48)
# Follow-up lines shortly after an answer still belong to that check-in.
CONTINUATION_WINDOW = timedelta(minutes=30)
# The review job can run hours late, so the undo window is generous.
UNDO_WINDOW = timedelta(hours=24)
CLARIFY_WINDOW = timedelta(hours=48)
# An acknowledgement's "what was your effort?" follow-up stays open for less time.
FOLLOWUP_WINDOW = timedelta(hours=12)
DISCORD_EPOCH_MS = 1420070400000
EFFORT_QUESTION = " What was your overall effort, from 0–10?"
UTC = timezone.utc


def routing(state):
    r = state.setdefault(ROUTING_KEY, {})
    for key, empty in (("auto", []), ("questions", {}), ("unassigned", {})):
        r.setdefault(key, empty)
    return r


def snowflake_time(message_id):
    """Discord IDs encode their creation time; tiny test/legacy IDs are unknown."""
    try:
        value = int(message_id)
    except (TypeError, ValueError):
        return None
    moment = datetime.fromtimestamp(((value >> 22) + DISCORD_EPOCH_MS) / 1000, UTC)
    return moment if moment.year >= 2016 else None


def message_time(msg, fallback):
    if msg.get("timestamp"):
        return instant(msg["timestamp"])
    return snowflake_time(msg.get("id")) or fallback


def feedback_time(feedback):
    if feedback.get("message_at"):
        return instant(feedback["message_at"])
    return snowflake_time(feedback.get("message_id"))


def is_plain(msg):
    """A normal channel message, not a Discord Reply (or pin/thread/system event)."""
    return msg.get("type", 0) == 0 and not (msg.get("message_reference") or {}).get(
        "message_id"
    )


def is_undo(text):
    return text.strip().lower().rstrip(".!") == "wrong"


def pending_checkins(state, at):
    """Sessions whose check-in, sent before ``at``, is still awaiting an answer.

    Returns {session_id: (outbox_key, event)} using each session's newest open
    check-in. Acknowledgements only count when they asked the effort follow-up.
    """
    found = {}
    for key, event in state["outbox"].items():
        checkin = event.get("phase") in CHECKIN_PHASES and event.get("proactive")
        # An acknowledgement that asked for effort is open too, so a bare "6" lands as effort.
        effort_followup = event.get(
            "phase"
        ) == "post" and EFFORT_QUESTION.strip() in event.get("content", "")
        if not (checkin or effort_followup) or not event.get("session_id"):
            continue
        if (
            event.get("status") != "sent"
            or not event.get("sent_at")
            or not event.get("message_id")
        ):
            continue
        sent = instant(event["sent_at"])
        if at <= sent or at - sent > (PENDING_WINDOW if checkin else FOLLOWUP_WINDOW):
            continue
        session = state["sessions"].get(event["session_id"])
        if not session:
            continue
        answers = [
            feedback_time(f)
            for f in session.get("feedback", [])
            if f.get("phase") == event["phase"]
        ]
        if None in answers:
            continue  # answered at an unknown time: treat as answered
        earlier = (
            [t for t in answers if sent <= t <= at]
            if effort_followup
            else [t for t in answers if t <= at]
        )
        if earlier and at > max(earlier) + CONTINUATION_WINDOW:
            continue
        previous = found.get(event["session_id"])
        if not previous or instant(previous[1]["sent_at"]) < sent:
            found[event["session_id"]] = (key, event)
    return found


def _day_and_noun(session):
    day = date.fromisoformat(session["local_day"])
    noun = session.get("planned_kind") or session.get("kind")
    return day, noun


def describe(session):
    """Thursday's run (Nov 26)"""
    day, noun = _day_and_noun(session)
    return f"{day:%A}'s {noun} ({day:%b} {day.day})"


def list_label(session):
    day, noun = _day_and_noun(session)
    return f"{day:%A} {day:%b} {day.day} {noun}"


def _normalize(text):
    text = text.lower().replace("’", "'").replace("'s", "")
    text = re.sub(r"[^a-z0-9-]+", " ", text).strip()
    return re.sub(r"^(?:the|it was|its|for)\s+", "", text)


def _answer_keys(state, candidates):
    owners = {}
    for cand in candidates:
        session = state["sessions"][cand["session_id"]]
        day, noun = _day_and_noun(session)
        variants = {
            cand["letter"].lower(),
            noun,
            f"{day:%A}",
            f"{day:%a}",
            f"{day:%A} {noun}",
            f"{day:%a} {noun}",
            f"{session['local_day']} {noun}",
            f"{day:%b} {day.day} {noun}",
            f"{day:%B} {day.day} {noun}",
            f"{day:%A} {day:%b} {day.day} {noun}",
            session["local_day"],
        }
        for variant in {_normalize(v) for v in variants}:
            owners.setdefault(variant, set()).add(cand["session_id"])
    # Drop anything that could mean two sessions (e.g. "thursday" for a run and a lift).
    return {k: next(iter(v)) for k, v in owners.items() if len(v) == 1}


def match_answer(state, question, text):
    sid = _answer_keys(state, question["candidates"]).get(_normalize(text))
    return next((c for c in question["candidates"] if c["session_id"] == sid), None)


def _rewrite_ack(state, group):
    ack = state["outbox"].get(group["ack_key"])
    if not ack or ack.get("status") != "pending":
        return
    session = state["sessions"][group["session_id"]]
    target = group.get("label") or describe(session)
    count = len(group["message_ids"])
    rest = re.sub(
        r"^Saved your feedback for the [^.]*\.", "", group["base_ack"], count=1
    )
    efforts = [
        f["effort_0_10"]
        for f in session["feedback"]
        if f.get("message_id") in group["message_ids"]
        and f.get("effort_0_10") is not None
    ]
    if efforts and "Effort recorded" not in rest:
        rest = f" Effort recorded as {efforts[-1]:g}/10." + rest.replace(
            EFFORT_QUESTION, ""
        )
    what = "that" if count == 1 else f"your {count} messages"
    if group["reason"] == "single_pending":
        it = "it" if count == 1 else "them"
        prefix = (
            f"Saved {what} to {target}. You didn't use Reply, so I matched {it} "
            "to the only open check-in. Reply 'wrong' to undo."
        )
    else:
        prefix = f"Saved {what} to {target}. Reply 'wrong' to undo."
    ack["content"] = (prefix + rest)[:1900]


def attach(state, msg, session_id, event, at, now, reason, consume):
    """Save one plain message to a session exactly as a Reply to ``event`` would."""
    mid = str(msg["id"])
    session = state["sessions"][session_id]
    # A catch-up check-in saves the answer on every workout it covered.
    covers = [x for x in event.get("covers") or [session_id] if x in state["sessions"]]
    snapshots = {}
    for sid in covers:
        s, morning = state["sessions"][sid], state["outbox"].get("morning:" + sid) or {}
        snapshots[sid] = {
            "review_status": s.get("review_status"),
            "morning_combined_with_post": s.get("morning_combined_with_post"),
            "morning_status": morning.get("status"),
        }
    snapshot = snapshots[session_id]
    before = len(session["feedback"])
    synthetic = {
        "id": mid,
        "author": msg["author"],
        "content": msg["content"],
        "_routed": True,
        "message_reference": {"message_id": event["message_id"]},
    }
    consume(state, [synthetic], now)
    if len(session["feedback"]) == before:
        return None
    for sid in covers:
        for feedback in state["sessions"][sid]["feedback"]:
            if feedback.get("message_id") == mid:
                feedback.update(message_at=at.isoformat(), routing=reason)
    r = routing(state)
    ack_key = "ack:" + mid
    group = r["auto"][-1] if r["auto"] else None
    pending_ack = (
        group
        and (state["outbox"].get(group["ack_key"]) or {}).get("status") == "pending"
    )
    if (
        group
        and pending_ack
        and not group.get("undone")
        and group["session_id"] == session_id
        and group["phase"] == event["phase"]
        and group["batch"] == now.isoformat()
    ):
        # Several lines in one run become one acknowledgement and one undo.
        group["message_ids"].append(mid)
        group["last_message_at"] = at.isoformat()
        state["outbox"].pop(ack_key, None)
    else:
        group = {
            "session_id": session_id,
            "phase": event["phase"],
            "batch": now.isoformat(),
            "reason": reason,
            "message_ids": [mid],
            "last_message_at": at.isoformat(),
            "ack_key": ack_key,
            "base_ack": state["outbox"].get(ack_key, {}).get("content", ""),
            "snapshot": snapshot,
        }
        if len(covers) > 1:
            group.update(
                covers=covers,
                snapshots=snapshots,
                label=f"your {len(covers)} catch-up workouts",
            )
        r["auto"].append(group)
    _rewrite_ack(state, group)
    return group


def undo(state, msg, at, now):
    """'wrong' removes the most recent auto-attached group; it becomes unassigned."""
    r = routing(state)
    group = r["auto"][-1] if r["auto"] else None
    if not group or group.get("undone"):
        return False
    last = instant(group["last_message_at"])
    if not last < at <= last + UNDO_WINDOW:
        return False
    mid = str(msg["id"])
    sid = group["session_id"]
    session = state["sessions"][sid]
    ids = set(group["message_ids"])
    removed = [f for f in session["feedback"] if f.get("message_id") in ids]
    for each in group.get("covers") or [sid]:
        s = state["sessions"][each]
        s["feedback"] = [f for f in s["feedback"] if f.get("message_id") not in ids]
        later = any(
            instant(f["received_at"]) > instant(group["batch"])
            for f in s["feedback"]
            if f.get("received_at")
        )
        snapshot = (group.get("snapshots") or {}).get(each, group["snapshot"])
        if later:
            continue
        for field in ("review_status", "morning_combined_with_post"):
            if snapshot.get(field) is None:
                s.pop(field, None)
            else:
                s[field] = snapshot[field]
        morning = state["outbox"].get("morning:" + each)
        if (
            morning
            and snapshot.get("morning_status") == "pending"
            and morning.get("status") == "expired"
        ):
            morning["status"] = "pending"  # its own window/expiry rules still apply
    ack = state["outbox"].get(group["ack_key"])
    if ack and ack.get("status") == "pending":
        ack["status"] = "expired"
    for f in removed:
        r["unassigned"][f["message_id"]] = {
            "text": f["text"],
            "message_at": f.get("message_at"),
            "reason": "undone",
            "former_session_id": sid,
        }
        state["processed_replies"][f["message_id"]] = "unassigned"
    group.update(undone=True, undone_by=mid)
    state["processed_replies"][mid] = "undo"
    count = len(removed)
    if count == 1:
        what, kept, belong = (
            "that message",
            "It's kept as an unassigned note",
            "it belongs",
        )
    else:
        what, kept, belong = (
            f"those {count} messages",
            "They're kept as unassigned notes",
            "they belong",
        )
    enqueue(
        state,
        "undo:" + mid,
        f"Undone: removed {what} from {group.get('label') or describe(session)}. {kept}, not workout feedback. "
        f"If {belong} to another workout, use Reply on that check-in.",
        None,
        "undo",
        mid,
        False,
    )
    return True


def expire_questions(state, at):
    r = routing(state)
    for q in r["questions"].values():
        if q["status"] == "open" and at - instant(q["asked_at"]) > CLARIFY_WINDOW:
            q["status"] = "expired"
            for mid in q["held"]:
                if mid in r["unassigned"]:
                    r["unassigned"][mid]["reason"] = "clarification_unanswered"
            event = state["outbox"].get(q["outbox_key"])
            if event and event.get("status") == "pending":
                event["status"] = "expired"
    open_questions = [
        (qid, q) for qid, q in r["questions"].items() if q["status"] == "open"
    ]
    return (
        max(open_questions, key=lambda x: x[1]["asked_at"])
        if open_questions
        else (None, None)
    )


def hold(state, qid, question, msg, at):
    mid = str(msg["id"])
    if mid not in question["held"]:
        question["held"].append(mid)
    routing(state)["unassigned"][mid] = {
        "text": msg["content"][:4000],
        "message_at": at.isoformat(),
        "reason": "awaiting_clarification",
        "question_id": qid,
    }
    state["processed_replies"][mid] = "held:" + qid


def ask(state, msg, pending, at):
    mid = str(msg["id"])
    qid = identity("clarify:" + mid)
    ordered = sorted(
        pending.items(),
        key=lambda kv: (state["sessions"][kv[0]]["local_day"], kv[1][1]["sent_at"]),
    )
    candidates = [
        {
            "letter": chr(ord("A") + i),
            "session_id": sid,
            "phase": event["phase"],
            "event_key": key,
        }
        for i, (sid, (key, event)) in enumerate(ordered)
    ]
    question = {
        "status": "open",
        "asked_at": at.isoformat(),
        "outbox_key": "clarify:" + qid,
        "held": [],
        "candidates": candidates,
    }
    routing(state)["questions"][qid] = question
    hold(state, qid, question, msg, at)

    def label(c):
        covers = state["outbox"][c["event_key"]].get("covers") or []
        extra = len(covers) - 1
        more = (
            f" and {extra} earlier workout{'s' if extra > 1 else ''} (catch-up)"
            if extra > 0
            else ""
        )
        return list_label(state["sessions"][c["session_id"]]) + more

    lines = "\n".join(f"{c['letter']}: {label(c)}" for c in candidates)
    example = list_label(state["sessions"][candidates[-1]["session_id"]]).split(" ")
    enqueue(
        state,
        question["outbox_key"],
        "Got it, but more than one check-in is open, so I haven't saved that yet. Which workout was it for?\n"
        f'{lines}\nAnswer with the letter or label (for example "{candidates[-1]["letter"]}" or '
        f'"{example[0]} {example[-1]}"), or use Reply on the right check-in. Nothing is saved until you choose.',
        None,
        "clarify",
        mid,
        False,
    )


def resolve(state, qid, question, cand, now, consume):
    question.update(status="resolved", session_id=cand["session_id"])
    event = state["outbox"][cand["event_key"]]
    r = routing(state)
    group = None
    for hid in question["held"]:
        entry = r["unassigned"].get(hid)
        if not entry or entry.get("reason") != "awaiting_clarification":
            continue
        r["unassigned"].pop(hid)
        state["processed_replies"].pop(hid, None)
        msg = {"id": hid, "author": {"id": state["user_id"]}, "content": entry["text"]}
        group = (
            attach(
                state,
                msg,
                cand["session_id"],
                event,
                instant(entry["message_at"]),
                now,
                "clarified",
                consume,
            )
            or group
        )
    pending_question = state["outbox"].get(question["outbox_key"])
    if pending_question and pending_question.get("status") == "pending":
        pending_question["status"] = "expired"
    return group


def route_message(state, msg, now, consume):
    """Hook for consume_replies. True means this message is fully handled here."""
    if msg.get("_routed"):
        return False
    mid = str(msg["id"])
    text = msg.get("content", "")
    at = message_time(msg, now)
    if is_undo(text):
        if undo(state, msg, at, now):
            return True
        return is_plain(
            msg
        )  # a bare "wrong" is never feedback; a Reply keeps old behavior
    if is_weight_message(text):
        return True  # a weigh-in, Reply or not, belongs to bodyweight.py
    qid, question = expire_questions(state, at)
    parent = str((msg.get("message_reference") or {}).get("message_id", ""))
    if not is_plain(msg):
        if not question or not parent:
            return False
        if parent == state["outbox"].get(question["outbox_key"], {}).get("message_id"):
            # A Reply to the clarifying question is an answer (or more of the same message).
            cand = match_answer(state, question, text)
            if cand:
                resolve(state, qid, question, cand, now, consume)
                state["processed_replies"][mid] = "clarify_answer"
            else:
                hold(state, qid, question, msg, at)
            return True
        target = next(
            (e for e in state["outbox"].values() if e.get("message_id") == parent), None
        )
        cand = next(
            (
                c
                for c in question["candidates"]
                if target and c["session_id"] == target.get("session_id")
            ),
            None,
        )
        if not cand:
            return False
        # Replying to the right check-in answers the question; the Reply itself is saved too.
        group = resolve(state, qid, question, cand, now, consume)
        if group:
            state["outbox"].pop(group["ack_key"], None)
        consume(state, [{**msg, "_routed": True}], now)
        ack = state["outbox"].get("ack:" + mid)
        if group and ack and ack.get("status") == "pending":
            ack["content"] = (
                ack["content"]
                + " I also saved your earlier message to it; reply 'wrong' to undo that part."
            )[:1900]
        return True
    if question:
        cand = match_answer(state, question, text)
        if cand:
            resolve(state, qid, question, cand, now, consume)
            state["processed_replies"][mid] = "clarify_answer"
        else:
            hold(state, qid, question, msg, at)
        return True
    pending = pending_checkins(state, at)
    if not pending:
        return False  # general chat: ignored exactly as before
    if len(pending) == 1:
        ((sid, (_, event)),) = pending.items()
        attach(state, msg, sid, event, at, now, "single_pending", consume)
        return True
    ask(state, msg, pending, at)
    return True


def backfill_candidates(state, messages, now):
    """Dry-run mapping of past plain messages under the same single-pending rule.

    Works on (and mutates) the given copy so consecutive lines continue the same
    check-in exactly as the live rule would. Returns (mapped, skipped_counts).
    """
    mapped, skipped = (
        [],
        {
            "ambiguous": 0,
            "no_open_checkin": 0,
            "not_plain_or_handled": 0,
            "bodyweight": 0,
        },
    )
    for msg in sorted(messages, key=lambda m: int(m["id"])):
        mid = str(msg["id"])
        author = msg.get("author", {})
        if author.get("bot") or str(author.get("id")) != state["user_id"]:
            continue
        text = msg.get("content", "")
        if (
            mid in state["processed_replies"]
            or not text.strip()
            or not is_plain(msg)
            or is_undo(text)
        ):
            skipped["not_plain_or_handled"] += 1
            continue
        if is_weight_message(text):
            skipped["bodyweight"] += 1
            continue
        at = message_time(msg, now)
        pending = pending_checkins(state, at)
        if len(pending) != 1:
            skipped["ambiguous" if pending else "no_open_checkin"] += 1
            continue
        ((sid, (key, event)),) = pending.items()
        session = state["sessions"][sid]
        feedback = {
            **extract_feedback(text, allow_bare_effort=False),
            "message_id": mid,
            "received_at": now.isoformat(),
            "message_at": at.isoformat(),
            "phase": event["phase"],
            "routing": "backfill_unthreaded",
        }
        session["feedback"].append(feedback)
        if session.get("review_status") == "awaiting_post_workout_feedback":
            session["review_status"] = "ready_for_coach_review"
        state["processed_replies"][mid] = sid
        mapped.append(
            {
                "message_id": mid,
                "message_at": at.isoformat(),
                "session_id": sid,
                "session": describe(session),
                "phase": event["phase"],
                "feedback": feedback,
            }
        )
    return mapped, skipped
