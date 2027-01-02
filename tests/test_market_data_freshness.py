from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import Mock, patch

import main


class MarketDataFreshnessTests(TestCase):
    def setUp(self):
        self.now = datetime.now(timezone.utc)

    def payload(self, age):
        return {"updated": (self.now - age).isoformat(), "th_rate": {"last": 1.0}}

    def response(self, payload):
        return Mock(json=Mock(return_value=payload))

    def test_age_boundary_and_invalid_timestamps(self):
        self.assertTrue(main._market_data_is_fresh(self.payload(timedelta(hours=5)), self.now))
        self.assertFalse(main._market_data_is_fresh(self.payload(timedelta(hours=7)), self.now))
        self.assertFalse(main._market_data_is_fresh({"updated": "2026-10-25T11:00:00"}, self.now))
        self.assertFalse(main._market_data_is_fresh({"updated": "invalid"}, self.now))
        self.assertFalse(main._market_data_is_fresh({}, self.now))
        self.assertFalse(main._market_data_is_fresh(self.payload(-timedelta(hours=1)), self.now))

    @patch.object(main.requests, "get")
    def test_prefers_fresh_github_snapshot(self, get):
        fresh = self.payload(timedelta(minutes=20))
        get.return_value = self.response(fresh)

        self.assertEqual(main.fetch_market_data_json(), fresh)
        self.assertEqual(get.call_count, 1)
        self.assertEqual(get.call_args.args[0], main.MARKET_DATA_URLS[0])

    @patch.object(main.requests, "get")
    def test_stale_github_uses_only_fresh_fallback(self, get):
        fresh = self.payload(timedelta(minutes=30))
        get.side_effect = [self.response(self.payload(timedelta(days=2))), self.response(fresh)]

        self.assertEqual(main.fetch_market_data_json(), fresh)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.args[0], main.MARKET_DATA_URLS[1])

    @patch.object(main.requests, "get")
    def test_all_stale_returns_none(self, get):
        get.side_effect = [
            self.response(self.payload(timedelta(days=1))),
            self.response(self.payload(timedelta(days=9))),
            self.response({"context": {"fetched_at": (self.now - timedelta(minutes=3)).isoformat()}}),
        ]

        self.assertIsNone(main.fetch_market_data_json())

    @patch.object(main.requests, "get")
    def test_stale_snapshots_recover_cip_and_trend_from_fresh_dashboard(self, get):
        today = self.now.astimezone(main.ZoneInfo(main.TIMEZONE)).date()
        (series, settlement), _ = main.quarterly_tfex_contracts(self.now)
        get.side_effect = [
            self.response(self.payload(timedelta(hours=7))),
            self.response(self.payload(timedelta(days=30))),
            self.response({"context": {
                "fetched_at": self.now.isoformat(),
                "freshness": {"slow_snapshot_hours": 7.4},
                "trend": {"ema20": 33.87, "ema50": 33.69},
                "comparison": [{"label": series, "fair": 33.6366}, {"label": "USDZ99", "fair": -1}],
            }}),
        ]

        market = main.fetch_market_data_json()
        self.assertEqual(market["cip_fair_by_series"], {series: 33.6366})
        self.assertEqual(main.compute_cip_fair_for_contract({}, market, series, settlement, today),
                         {"series": series, "fair": 33.6366})
        self.assertIn("Uptrend", main.format_trend_line(market))
        reading = {"score": -63.54, "bias": "weak", "confirmation": "aligned"}
        self.assertIn("🟢 LONG", main.format_trade_signal(reading, market))
        self.assertEqual(get.call_args.args[0], main.INTRADAY_MARKET_URL)

    @patch.object(main.requests, "get")
    def test_current_dashboard_snapshot_does_not_reuse_old_ema_and_rates(self, get):
        get.return_value = self.response({"context": {
            "fetched_at": self.now.isoformat(),
            "freshness": {"slow_snapshot_hours": main.DAILY_CONTEXT_MAX_AGE_HOURS + 1},
            "trend": {"ema20": 33.87, "ema50": 33.69},
        }})
        self.assertIsNone(main.fetch_dashboard_valuation_context())

    @patch.object(main.requests, "get")
    def test_primary_failure_can_use_fresh_fallback(self, get):
        fresh = self.payload(timedelta(minutes=30))
        get.side_effect = [TimeoutError("upstream unavailable"), self.response(fresh)]

        self.assertEqual(main.fetch_market_data_json(), fresh)
