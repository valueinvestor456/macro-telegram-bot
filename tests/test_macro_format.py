from datetime import date, datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

import main


class MacroFormatTests(TestCase):
    def test_fx_and_yield_changes_use_price_points_and_bp(self):
        def quote(last, pct, unit=""):
            return {"last": last, "pct": pct, "unit": unit, "dp": 3}
        self.assertEqual(main._line("USDTHB", quote(34.04, .09), "USD/THB"),
                         "USD/THB: 34.04  🟢 +0.03 บาท")
        self.assertEqual(main._line("US10Y", quote(5.08, (5.08 / 5.05 - 1) * 100, "%"), "US10Y"),
                         "US10Y: 5.08%  🟢 +3.0 bp")
        self.assertEqual(main._line("TH10Y", quote(1.91, .01, "%"), "TH10Y"),
                         "TH10Y: 1.91%  🟢 +1.0 bp")
        self.assertIn("⚪ +0.0 bp", main._line("TH10Y", quote(1.91, 0, "%"), "TH10Y"))
        self.assertIn("🔴 -1.0 bp", main._line("TH10Y", quote(1.91, -.01, "%"), "TH10Y"))
        self.assertEqual(main._line("US10Y", quote(5.08, None, "%"), "US10Y"), "US10Y: 5.08%")

    def test_summary_uses_compact_futures_lines_and_closes_with_the_agreed_signal(self):
        market = {"usdthb_trend": {"ema20": 33.7, "ema50": 33.5}}
        futures = {
            "price": 33.4100,
            "pct": -0.03,
        }
        with (
            patch.object(main, "fetch_thb_score", return_value={
                "score": -63.542, "bias": "weak", "confirmation": "aligned",
            }) as fetch_score,
            patch.object(
                main,
                "compute_cip_fair_for_contract",
                side_effect=[{"fair": 33.4910}, {"fair": 33.2684}],
            ),
            patch.object(main, "fetch_tfex_usd_futures_dated", return_value=futures),
            patch.object(main, "fetch_calendar", return_value=[]),
        ):
            spot = {"USDTHB": {"last": 33.923, "dp": 3, "unit": "", "pct": -0.03}}
            message = main.format_message(spot, market, now=datetime(2026, 10, 7, 14, 49, tzinfo=timezone.utc))
            fetch_score.assert_called_once()

        self.assertIn("📄 USDZ26\nจริง 33.41\nยุติธรรม 33.49", message)
        self.assertNotIn("(-0.03%)", message)
        self.assertIn("📄 USDH27\nจริง 33.41\nยุติธรรม 33.27", message)
        self.assertIn("ส่วนต่าง -0.08 · 🟢 ถูกกว่า", message)
        self.assertIn("USD/THB: 33.92 ", message)
        self.assertIn("EMA20 33.70 > EMA50 33.50", message)
        self.assertNotIn("มูลค่ายุติธรรม:", message)
        self.assertNotIn("USD/THB 15 นาที", message)
        self.assertNotIn("Spot 15m", message)
        self.assertEqual(message.splitlines()[1], "🌐 Macro Score: -63.54 · บาทอ่อน")
        self.assertIn("📌 🟢 LONG USD/THB\nScore LONG · Trend LONG", message)
        self.assertNotIn("เห็นตรงกัน 2/2", message)

    def test_trade_signal_supports_short_and_requires_two_directional_votes(self):
        up = {"usdthb_trend": {"ema20": 33.7, "ema50": 33.5}}
        down = {"usdthb_trend": {"ema20": 33.5, "ema50": 33.7}}
        flat = {"usdthb_trend": {"ema20": 33.5, "ema50": 33.5}}
        short = {"score": 25, "bias": "strong", "confirmation": "aligned"}
        long = {"score": -63.54, "bias": "weak", "confirmation": "aligned"}
        conflict = {**long, "confirmation": "conflict"}
        quiet = {"score": -12.1, "bias": "flat", "confirmation": "none"}
        self.assertIn("🔴 SHORT USD/THB\nScore SHORT · Trend SHORT",
                      main.format_trade_signal(short, down))
        for reading, market in ((short, up), (conflict, up), (quiet, up), (None, up), (long, None), (long, flat)):
            with self.subTest(reading=reading, market=market):
                self.assertIn("⚪ WAIT", main.format_trade_signal(reading, market))

    def test_usdh27_comparison_uses_price_gap_not_daily_change(self):
        for fair, expected in (
            ({"fair": 33.2215}, "ยุติธรรม 33.22\nส่วนต่าง -0.13 · 🟢 ถูกกว่า"),
            ({"fair": 33.0900}, "ยุติธรรม 33.09\nส่วนต่าง +0.00 · ⚪ ใกล้เคียง"),
            (None, "ยุติธรรม N/A"),
        ):
            with (
                self.subTest(fair=fair),
                patch.object(main, "fetch_thb_score", return_value=None),
                patch.object(main, "compute_cip_fair_for_contract", side_effect=[None, fair]),
                patch.object(main, "fetch_tfex_usd_futures_dated", return_value={"price": 33.09, "pct": 0.15}),
                patch.object(main, "fetch_calendar", return_value=[]),
            ):
                now = datetime(2026, 12, 28, tzinfo=timezone.utc)
                message = main.format_message({}, None, now=now)
                self.assertIn(f"📄 USDH27\nจริง 33.09\n{expected}", message)
                self.assertNotIn("(+0.15%)", message)

    def test_quarterly_rollover_on_last_trading_day_in_bangkok(self):
        cutoff = datetime(2026, 12, 29, 4, tzinfo=timezone.utc)
        before = main.quarterly_tfex_contracts(cutoff - timedelta(minutes=1))
        after = main.quarterly_tfex_contracts(cutoff)
        self.assertEqual(before, [("USDZ26", date(2026, 12, 29)), ("USDH27", date(2027, 3, 30))])
        self.assertEqual(after, [("USDH27", date(2027, 3, 30)), ("USDM27", date(2027, 6, 29))])
        march = datetime(2027, 3, 30, 4, tzinfo=timezone.utc)
        self.assertEqual([series for series, _ in main.quarterly_tfex_contracts(march)], ["USDM27", "USDU27"])

    def test_overnight_summary_uses_matching_quotes_and_fair_values_after_rollover(self):
        now = datetime(2026, 12, 30, 20, tzinfo=timezone.utc)
        market = {"cip_fair_by_series": {"USDZ26": 33.99, "USDH27": 33.73, "USDM27": 33.52}}
        quotes = {"USDH27": {"price": 33.72}, "USDM27": {"price": 33.48}}
        with (
            patch.object(main, "fetch_thb_score", return_value=None),
            patch.object(main, "fetch_tfex_usd_futures_dated", side_effect=quotes.__getitem__) as fetch_quote,
            patch.object(main, "fetch_calendar", return_value=[]),
        ):
            message = main.format_message({}, market, now=now)

        self.assertEqual([call.args[0] for call in fetch_quote.call_args_list], ["USDH27", "USDM27"])
        self.assertIn("31/12/2026 03:00", message)
        self.assertIn("📄 USDH27\nจริง 33.72\nยุติธรรม 33.73", message)
        self.assertIn("📄 USDM27\nจริง 33.48\nยุติธรรม 33.52", message)
        self.assertNotIn("USDZ26", message)

    def test_supplement_uses_five_factors_and_checks_feed_age(self):
        import math
        now = datetime(2026, 12, 4, 6, 0, tzinfo=timezone.utc)
        data = {"fetched_at": now.isoformat(), "quotes": {"OIL": {"change": -4}},
                "macro": {"contributions": {"DXY": 99, "Gold": -.37, "Spread": -.49,
                                             "BDI": .14, "PMI": .09}}}
        reading = main.compute_thb_score(data, now)
        self.assertAlmostEqual(reading["score"], 100 * math.tanh(-.43))
        self.assertEqual(len(reading["factors"]), 5)
        self.assertEqual(reading["bias"], "weak")
        self.assertEqual(len(main.format_thb_score(reading)), 2)
        self.assertIsNone(main.compute_thb_score(data, now + timedelta(minutes=2)))
        del data["macro"]["contributions"]["PMI"]
        self.assertIsNone(main.compute_thb_score(data, now))
