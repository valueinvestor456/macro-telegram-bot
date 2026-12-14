"""Shared GitHub ledger for the Morning Brief's primary and backup clocks."""
from datetime import date, timedelta
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from macro_scheduler import GitHubStore, StateConflict

BANGKOK = ZoneInfo("Asia/Bangkok")
SCHEDULE = json.loads(Path(__file__).with_name("brief_schedule.json").read_text(encoding="utf-8"))
MAX_SEND_ATTEMPTS = 3


def validate_state(state):
    if state.get("version") != 1 or not isinstance(state.get("days"), dict):
        raise ValueError("Invalid Morning Brief ledger")
    date.fromisoformat(state["activated_on"])
    for day, entry in state["days"].items():
        date.fromisoformat(day)
        if entry["status"] not in {"sending", "sent", "retry", "failed", "uncertain"}:
            raise ValueError("Invalid Morning Brief delivery status")
        if type(entry.get("attempt")) is not int or not 1 <= entry["attempt"] <= MAX_SEND_ATTEMPTS:
            raise ValueError("Invalid Morning Brief attempt number")
        if entry["status"] == "sent" and (type(entry.get("message_id")) is not int or entry["message_id"] <= 0):
            raise ValueError("Missing Telegram acknowledgement")
        if entry["status"] == "retry" and (
            type(entry.get("retry_at")) is not int or entry["attempt"] >= MAX_SEND_ATTEMPTS
        ):
            raise ValueError("Missing Morning Brief retry time")
    return state


class BriefStore(GitHubStore):
    filename = "brief_delivery.json"
    commit_message = "Record Morning Brief delivery status"
    validate = staticmethod(validate_state)

    def __init__(self):
        super().__init__(os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN"), "brief-delivery-state")


def eligible(now, scheduled_day=None):
    local = now.astimezone(BANGKOK)
    minute = 60 * local.hour + local.minute
    return scheduled_day is None or (
        scheduled_day in ("schedule", local.date().isoformat())
        and SCHEDULE["start_minute"] <= minute < SCHEDULE["end_minute"]
    )


def pending(state, now):
    day = now.astimezone(BANGKOK).date().isoformat()
    if day < state["activated_on"]:
        return False
    entry = state["days"].get(day)
    return entry is None or entry["status"] == "retry" and entry["retry_at"] <= now.timestamp()


def send_once(store, state, revision, text, now, sender, now_fn):
    local = now.astimezone(BANGKOK)
    day = local.date().isoformat()
    prior = state["days"].get(day, {})
    entry = {"status": "sending", "attempt": prior.get("attempt", 0) + 1, "at": local.isoformat()}
    state["days"][day] = entry
    cutoff = (local.date() - timedelta(days=35)).isoformat()
    state["days"] = {key: value for key, value in state["days"].items() if key >= cutoff}
    try:
        revision = store.save(state, revision)
    except StateConflict:
        return {"status": "claimed"}

    # A crash or failed write after this point leaves 'sending' in the ledger.
    # Telegram may already have received the message, so neither clock retries it.
    result = sender(text)
    finished = now_fn()
    entry.update(result, at=finished.astimezone(BANGKOK).isoformat())
    if entry["status"] == "retry":
        if entry["attempt"] >= MAX_SEND_ATTEMPTS:
            entry["status"] = "failed"
        else:
            entry["retry_at"] = int(finished.timestamp()) + max(60 * entry["attempt"], result["retry_after"])
    store.save(state, revision)
    return entry
