from copy import deepcopy
from datetime import datetime, timedelta
import unittest
from unittest.mock import Mock, patch

import brief_delivery as delivery
import daily_brief


class MemoryStore:
    def __init__(self):
        self.state = {"version": 1, "activated_on": "2026-12-15", "days": {}}
        self.revision = 0

    def load(self):
        return deepcopy(self.state), self.revision

    def save(self, state, revision):
        if revision != self.revision:
            raise delivery.StateConflict
        self.state = deepcopy(delivery.validate_state(state))
        self.revision += 1
        return self.revision


class BriefDeliveryTests(unittest.TestCase):
    now = datetime.fromisoformat("2026-12-19T07:45:00+07:00")

    def test_both_clocks_share_the_same_daily_telegram_claim(self):
        store = MemoryStore()
        primary, revision = store.load()
        backup, old_revision = store.load()
        sender = Mock(return_value={"status": "sent", "message_id": 82})
        first = delivery.send_once(store, primary, revision, "brief", self.now, sender, lambda: self.now)
        self.assertEqual(first["message_id"], 82)
        self.assertFalse(delivery.pending(store.state, self.now))
        second = delivery.send_once(store, backup, old_revision, "brief", self.now, sender, lambda: self.now)
        self.assertEqual(second["status"], "claimed")
        sender.assert_called_once_with("brief")

    def test_explicit_rejection_waits_for_telegram_then_can_retry(self):
        store = MemoryStore()
        state, revision = store.load()
        sender = Mock(return_value={"status": "retry", "retry_after": 180})
        delivery.send_once(store, state, revision, "brief", self.now, sender, lambda: self.now)
        self.assertFalse(delivery.pending(store.state, self.now + timedelta(minutes=2)))
        self.assertTrue(delivery.pending(store.state, self.now + timedelta(minutes=3)))

    def test_interrupted_telegram_request_is_never_automatically_replayed(self):
        store = MemoryStore()
        state, revision = store.load()
        sender = Mock(side_effect=OSError("lost connection"))
        with self.assertRaises(OSError):
            delivery.send_once(store, state, revision, "brief", self.now, sender, lambda: self.now)
        self.assertEqual(store.state["days"]["2026-12-19"]["status"], "sending")
        self.assertFalse(delivery.pending(store.state, self.now + timedelta(hours=1)))

    def test_scheduled_deliveries_cannot_replay_or_run_after_cutoff(self):
        self.assertTrue(delivery.eligible(self.now, "2026-12-19"))
        self.assertTrue(delivery.eligible(self.now, "schedule"))
        self.assertFalse(delivery.eligible(self.now, "2026-12-18"))
        self.assertFalse(delivery.eligible(self.now - timedelta(seconds=1), "schedule"))
        self.assertFalse(delivery.eligible(self.now.replace(hour=10, minute=0), "schedule"))

    def test_dedicated_brief_requires_matching_bot_and_reachable_chat(self):
        with (
            patch.dict("os.environ", {"BRIEF_DEDICATED_BOT": "true", "TELEGRAM_BOT_TOKEN": "test",
                                      "TELEGRAM_CHAT_ID": "123"}, clear=True),
            patch.object(daily_brief.requests, "get") as identity,
            patch.object(daily_brief.requests, "post") as chat,
        ):
            identity.return_value.json.return_value = {"ok": True, "result": {"username": "other_bot"}}
            with self.assertRaises(RuntimeError):
                daily_brief.verify_brief_destination()
            chat.assert_not_called()
            identity.return_value.json.return_value["result"]["username"] = "MorningBrief_Ck_bot"
            chat.return_value.json.return_value = {"ok": False}
            with self.assertRaises(RuntimeError):
                daily_brief.verify_brief_destination()
            chat.return_value.json.return_value = {"ok": True}
            daily_brief.verify_brief_destination()
            chat.assert_called_with("https://api.telegram.org/bottest/getChat", json={"chat_id": "123"}, timeout=10)

    def test_managed_workflow_generates_and_sends_only_before_acknowledgement(self):
        store = MemoryStore()
        with (
            patch.dict("os.environ", {"DAILY_BRIEF_MANAGED": "true", "DAILY_BRIEF_SCHEDULED_DAY": "2026-12-19"}, clear=True),
            patch.object(daily_brief, "datetime") as brief_datetime,
            patch.object(delivery, "BriefStore", return_value=store),
            patch.object(daily_brief, "prepare_brief", return_value=("brief", {"news": []}, True)) as prepare,
            patch.object(daily_brief, "send", return_value={"status": "sent", "message_id": 82}) as send,
        ):
            brief_datetime.now.return_value = self.now
            self.assertEqual(daily_brief.main(), 0)
            self.assertEqual(daily_brief.main(), 0)
        prepare.assert_called_once()
        send.assert_called_once()
