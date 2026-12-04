from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

import main


class MacroFormatTests(TestCase):
    def test_summary_uses_compact_futures_lines_and_closes_with_the_agreed_signal(self):
        market = {"usdthb_trend": {"ema20": 33.7, "ema50": 33.5}}
        futures = {
            "price": 33.4100,
            "pct": -0.03,
        }
        with (
            patch.object(main, "format_th_timestamp", return_value="07/10/2026 21:49"),
            patch.object(main, "fetch_thb_score", return_value={
                "score": -63.542, "bias": "weak", "confirmation": "aligned",
            }) as fetch_score,
            patch.object(
                main,
                "compute_cip_fair_fixed",
                side_effect=[{"fair": 33.4910}, {"fair": 33.2684}],
            ),
            patch.object(main, "fetch_tfex_usd_futures_dated", return_value=futures),
            patch.object(main, "fetch_calendar", return_value=[]),
        ):
            spot = {"USDTHB": {"last": 33.923, "dp": 3, "unit": "", "pct": -0.03}}
            message = main.format_message(spot, market)
            fetch_score.assert_called_once()

        self.assertIn("USDZ26 (Real/Fair): 33.41 / 33.49 🔴▼-0.03%", message)
        self.assertIn("USDH27 (Real/Fair): 33.41 / 33.27 🟢▲premium 0.14", message)
        self.assertIn("Basis: -0.08 THB", message)
        self.assertIn("USD/THB: 33.92 ", message)
        self.assertIn("EMA20 33.70 > EMA50 33.50", message)
        self.assertNotIn("มูลค่ายุติธรรม:", message)
        self.assertNotIn("USD/THB 15 นาที", message)
        self.assertNotIn("Spot 15m", message)
        self.assertEqual(message.splitlines()[1], "🌐 Macro Score · แบบจำลองเสริม: -63.54 · บาทอ่อน · สูตรอยู่ระหว่างทดสอบ")
        self.assertEqual(message.splitlines()[-2], "📌 สัญญาณ: 🟢 LONG USD/THB (เห็นตรงกัน 2/2: Score LONG, Trend LONG)")

    def test_trade_signal_supports_short_and_requires_two_directional_votes(self):
        up = {"usdthb_trend": {"ema20": 33.7, "ema50": 33.5}}
        down = {"usdthb_trend": {"ema20": 33.5, "ema50": 33.7}}
        flat = {"usdthb_trend": {"ema20": 33.5, "ema50": 33.5}}
        short = {"score": 25, "bias": "strong", "confirmation": "aligned"}
        long = {"score": -63.54, "bias": "weak", "confirmation": "aligned"}
        conflict = {**long, "confirmation": "conflict"}
        quiet = {"score": -12.1, "bias": "flat", "confirmation": "none"}
        self.assertIn("🔴 SHORT USD/THB (เห็นตรงกัน 2/2: Score SHORT, Trend SHORT)",
                      main.format_trade_signal(short, down))
        for reading, market in ((short, up), (conflict, up), (quiet, up), (None, up), (long, None), (long, flat)):
            with self.subTest(reading=reading, market=market):
                self.assertIn("⚪ WAIT", main.format_trade_signal(reading, market))

    def test_usdh27_comparison_uses_price_gap_not_daily_change(self):
        for fair, expected in (
            ({"fair": 33.2215}, "33.22 🔴▼discount 0.13"),
            ({"fair": 33.0900}, "33.09 ⚪ fair 0.00"),
            (None, "N/A ⚠️"),
        ):
            with (
                self.subTest(fair=fair),
                patch.object(main, "fetch_thb_score", return_value=None),
                patch.object(main, "compute_cip_fair_fixed", side_effect=[None, fair]),
                patch.object(main, "fetch_tfex_usd_futures_dated", return_value={"price": 33.09, "pct": 0.15}),
                patch.object(main, "fetch_calendar", return_value=[]),
            ):
                message = main.format_message({}, None)
                line = next(line for line in message.splitlines() if line.startswith("USDH27"))
                self.assertEqual(line, f"USDH27 (Real/Fair): 33.09 / {expected}")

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
