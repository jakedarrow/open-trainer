"""Evening reminder to post the day's food in #nutrition.

One message per local day, inside an evening window, skipped when the athlete has
already posted in #nutrition since local noon. A morning post is usually
yesterday's food or a weigh-in, so it doesn't count. It only asks; nothing here
reads or parses food. Delivery uses the weigh-in prompt contract: an outbox key per
local day, a durable claim before the send, reconciliation from Discord history
after a failed send, and quiet hours.
"""

import copy
from datetime import datetime, time, timedelta, timezone
import os
from zoneinfo import ZoneInfo

from trainer.bodyweight import _clock, deliver, prune
from trainer.discord_checkins import APP_SCOPE, STATE_KEY, identity
from trainer.state_store import StateStore
from trainer.trainer_core import approved, aware_instant as instant, zone_at

KEY = "food_log_reminder_v1"
UTC = timezone.utc
TEXT = (
    "Evening food log: drop what you ate today. Rough meat/protein weights "
    "(or fraction of a pack), milk or protein brand, and bread/tortilla size help most."
)
DISCORD_EPOCH_MS = 1420070400000
# Only posts from this local time on count as today's food log.
POSTED_FROM = time(12)
# The reconciliation search starts this long before the claim, for clock skew.
HISTORY_MARGIN = timedelta(minutes=5)


def config(env=None):
    """Disabled unless ``food_log.reminder`` / ``FOOD_LOG_REMINDER_ENABLED`` is true."""
    if env is None:
        from trainer import settings

        try:
            all_cfg = settings.load()
        except settings.SettingsError:
            all_cfg = {}
        food_cfg = all_cfg.get("food_log", {})
        discord_cfg = all_cfg.get("discord", {})
        start_raw = (
            food_cfg.get("reminder_time")
            or os.environ.get("FOOD_LOG_REMINDER_TIME")
            or "20:45"
        )
        deadline_raw = (
            food_cfg.get("deadline")
            or os.environ.get("FOOD_LOG_REMINDER_DEADLINE")
            or "21:45"
        )
        if "reminder" in food_cfg:
            enabled = bool(food_cfg["reminder"])
        else:
            enabled = (
                os.environ.get("FOOD_LOG_REMINDER_ENABLED") or ""
            ).strip().lower() == "true"
        channel_id = (
            discord_cfg.get("nutrition_channel_id")
            or os.environ.get("NUTRITION_CHANNEL_ID")
            or ""
        ).strip()
        coach_channel_id = (
            discord_cfg.get("coach_channel_id")
            or os.environ.get("DISCORD_CHANNEL_ID")
            or ""
        ).strip()
    else:
        start_raw = env.get("FOOD_LOG_REMINDER_TIME") or "20:45"
        deadline_raw = env.get("FOOD_LOG_REMINDER_DEADLINE") or "21:45"
        enabled = (env.get("FOOD_LOG_REMINDER_ENABLED") or "").strip().lower() == "true"
        channel_id = (env.get("NUTRITION_CHANNEL_ID") or "").strip()
        coach_channel_id = (env.get("DISCORD_CHANNEL_ID") or "").strip()
    start = _clock(start_raw, "food_log_reminder_time")
    deadline = _clock(deadline_raw, "food_log_reminder_deadline")
    # An evening window that ends by the start of quiet hours (10 p.m.). Checked
    # only when enabled, so an unused setting can't fail the check-in run.
    if enabled and not time(12) <= start < deadline <= time(22):
        raise ValueError("invalid_food_log_reminder_window")
    return {
        "enabled": enabled,
        "start": start,
        "deadline": deadline,
        "channel_id": channel_id,
        "coach_channel_id": coach_channel_id,
    }


def snowflake(moment):
    """The smallest Discord message ID at or after this moment."""
    return str((int(moment.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22)


def window(cfg, zone, now):
    """Start of today's food posts, window start, window end and the local date."""
    tz = ZoneInfo(zone)
    day = now.astimezone(tz).date()
    return (
        datetime.combine(day, POSTED_FROM, tz),
        datetime.combine(day, cfg["start"], tz),
        datetime.combine(day, cfg["deadline"], tz),
        str(day),
    )


def new_state(now, user_id):
    return {
        "version": 1,
        "enabled_at": now.isoformat(),
        "user_id": str(user_id),
        "outbox": {},
    }


def posted_today(api, posted_from, now):
    """The athlete has a message in #nutrition between local noon and now."""
    return any(
        str(m["author"]["id"]) == api.user and instant(m["timestamp"]) <= now
        for m in api.messages(snowflake(posted_from))
    )


def settle_lapsed_claims(state, now):
    """Stop chasing a claim that couldn't be confirmed once its window is over.

    It is never resent either way, so after the window there's no duplicate to
    guard against; it is reported as attention required only during its own
    window, instead of failing every later run. Returns how many it settled.
    """
    lapsed = [
        e
        for e in state["outbox"].values()
        if e["status"] in ("attempted", "uncertain") and now >= instant(e["expires_at"])
    ]
    for e in lapsed:
        e.update(status="expired", unconfirmed=True)
    return len(lapsed)


def tick(store, api, cfg, now=None, dry_run=False):
    """api: a DiscordAPI for #nutrition, or None when NUTRITION_CHANNEL_ID is unset."""
    if not cfg["enabled"]:
        return {"status": "disabled"}
    if not cfg["channel_id"] or api is None:
        return {"status": "skipped", "reason": "no_nutrition_channel"}
    if cfg["channel_id"] == cfg["coach_channel_id"]:
        # Every coach-channel message would count as a food post.
        return {"status": "skipped", "reason": "same_as_coach_channel"}
    now = now or datetime.now(UTC)
    root = store.load()
    review = root.get(STATE_KEY)
    if not review or review["channel_id"] == APP_SCOPE:
        return {"status": "not_initialized"}
    if review["user_id"] != api.user:
        raise ValueError("discord_scope_mismatch")
    state = root.get(KEY) or new_state(now, api.user)
    if state["user_id"] == APP_SCOPE:
        state["user_id"] = api.user
    if state["user_id"] != api.user:
        raise ValueError("discord_scope_mismatch")
    zone = zone_at(approved(root), now)
    posted_from, start, end, day = window(cfg, zone, now)
    key = "reminder:" + day
    settled = settle_lapsed_claims(state, now)
    entry = state["outbox"].get(key)
    unresolved = any(
        e["status"] in ("attempted", "uncertain") for e in state["outbox"].values()
    )
    due = start <= now < end and (entry is None or entry["status"] == "pending")
    if not (due or unresolved):
        # Outside the window with nothing to settle: no Discord calls at all.
        # A reminder held back past its window (quiet hours, rate limit) lapses.
        stale = [
            e
            for e in state["outbox"].values()
            if e["status"] == "pending" and now >= instant(e["expires_at"])
        ]
        for e in stale:
            e["status"] = "expired"
        if (stale or settled) and not dry_run:
            store.save(state)
        return {
            "status": "dry_run" if dry_run else "completed",
            "sent": 0,
            "uncertain": 0,
        }
    if getattr(api, "bot_id", None) is None:
        api.check()
    skipped = False
    if due and posted_today(api, posted_from, now):
        skipped = True
        if entry is not None:
            entry["status"] = "expired"  # he posted before the reminder went out
    elif due and entry is None:
        state["outbox"][key] = {
            "status": "pending",
            "kind": "reminder",
            "content": TEXT,
            "reply_to": None,
            "proactive": True,
            "channel_id": api.channel,
            "created_at": now.isoformat(),
            "nonce": identity("food_log_reminder:" + key),
            "not_before": start.isoformat(),
            "expires_at": end.isoformat(),
        }
    prune(state, now)
    if dry_run:
        return {
            "status": "dry_run",
            "skipped_already_posted": skipped,
            "pending": sum(e["status"] == "pending" for e in state["outbox"].values()),
        }
    store.save(state)
    # Quiet hours apply in full: unlike the morning weigh-in, no window overrides them.
    # deliver also settles an earlier claim from Discord history; one made in
    # another channel (NUTRITION_CHANNEL_ID changed) isn't found and stays
    # uncertain rather than risk a second post.
    result = deliver(
        state,
        api,
        store.save,
        now,
        zone,
        review.get("quiet_start", 22),
        review.get("quiet_end", 8),
        history_after=snowflake(now - HISTORY_MARGIN),
    )
    return {
        "status": "attention_required" if result["uncertain"] else "completed",
        "skipped_already_posted": skipped,
        **result,
    }


class ReminderStore:
    def __init__(self, db, athlete):
        self.db, self.athlete = db, athlete
        self.loaded = None

    def load(self):
        root = StateStore(self.db, self.athlete).job_root(KEY)
        self.loaded = copy.deepcopy(root.get(KEY))
        return root

    def save(self, state):
        # Only this key changes, and what others wrote to it since load is kept.
        StateStore(self.db, self.athlete).save_merged(KEY, self.loaded, state)
        self.loaded = copy.deepcopy(state)
