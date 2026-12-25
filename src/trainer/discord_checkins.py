"""Discord check-in plumbing shared by the workout review, weigh-in and sync-alert jobs.

The ``post_workout_review_v1`` state key, the idempotent outbox (``enqueue`` with a
stable nonce), reply effort parsing, delivery reconciliation and the Discord client.
"""

import hashlib
import re

import requests

STATE_KEY = "post_workout_review_v1"
# channel_id and user_id of check-in state the iPhone app created before Discord
# was set up. Discord setup adopts such state instead of rejecting it.
APP_SCOPE = "app"


def identity(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]


def enqueue(
    state, key, content, session_id=None, phase=None, reply_to=None, proactive=True
):
    if key not in state["outbox"]:
        state["outbox"][key] = {
            "status": "pending",
            "content": content[:1900],
            "session_id": session_id,
            "phase": phase,
            "reply_to": reply_to,
            "proactive": proactive,
            "nonce": identity(key),
        }


def extract_feedback(text, allow_bare_effort=True):
    """Preserve original text. Extract only explicit effort; no inferred pain clearance."""
    match = re.search(
        r"\b(?:effort|rpe)\s*(?:was|is|of|:|=)?\s*(10|[0-9](?:\.[0-9])?)(?![\d.])",
        text,
        re.I,
    )
    if not match and allow_bare_effort:
        match = re.fullmatch(
            r"\s*(10|[0-9](?:\.[0-9])?)\s*(?:/\s*10)?\s*[.!]?\s*", text
        )
    effort = float(match.group(1)) if match else None
    return {
        "text": text[:4000],
        "effort_0_10": effort,
        "symptom_assessment": "self_report_requires_review",
    }


class DiscordAPI:
    def __init__(self, token, channel, user):
        self.channel, self.user = str(channel), str(user)
        self.session = requests.Session()
        self.session.headers.update(
            {"Authorization": "Bot " + token, "User-Agent": "PersonalTrainerReview/1.0"}
        )
        self.bot_id = None

    def request(self, method, route, **kwargs):
        r = self.session.request(
            method, "https://discord.com/api/v10" + route, timeout=20, **kwargs
        )
        if not r.ok:
            # Never include the credential, response body or athlete text in logs.
            raise RuntimeError(f"discord_http_{r.status_code}")
        return r.json()

    def check(self):
        me = self.request("GET", "/users/@me")
        self.bot_id = me["id"]
        channel = self.request("GET", "/channels/" + self.channel)
        if channel["type"] not in (0, 1):
            raise ValueError("unsupported_coaching_channel")

    def messages(self, after):
        result = []
        cursor = str(after)
        for _ in range(20):
            page = self.request(
                "GET",
                f"/channels/{self.channel}/messages",
                params={"limit": 100, "after": cursor},
            )
            result.extend(page)
            if len(page) < 100:
                return sorted(result, key=lambda m: int(m["id"]))
            cursor = str(max(int(m["id"]) for m in page))
        raise RuntimeError("discord_history_backlog_limit")

    def send(self, event):
        payload = {
            "content": (f"<@{self.user}> " if event.get("proactive") else "")
            + event["content"],
            "nonce": event["nonce"],
            "enforce_nonce": True,
            "allowed_mentions": {
                "parse": [],
                "users": [self.user] if event.get("proactive") else [],
                "replied_user": False,
            },
            "embeds": [{"footer": {"text": "PT review " + event["nonce"]}}],
        }
        if event.get("reply_to"):
            payload["message_reference"] = {
                "message_id": event["reply_to"],
                "fail_if_not_exists": False,
            }
        return self.request("POST", f"/channels/{self.channel}/messages", json=payload)


def reconcile_event(event, api):
    history = api.messages(event["history_after"])
    found = next(
        (
            m
            for m in history
            if str(m["author"]["id"]) == str(api.bot_id)
            and any(
                x.get("footer", {}).get("text") == "PT review " + event["nonce"]
                for x in m.get("embeds", [])
            )
        ),
        None,
    )
    if found:
        event.update(status="sent", message_id=found["id"], sent_at=found["timestamp"])
        return True
    return False
