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
            patch.object(main, "fetch_daily_macro_score", return_value=-63.54) as fetch_score,
            patch.object(main, "fetch_thb_score") as fetch_intraday,
            patch.object(
                main,
                "compute_cip_fair_fixed",
                side_effect=[{"fair": 33.4910}, {"fair": 33.2684}],
            ),
            patch.object(main, "fetch_tfex_usd_futures_dated", return_value=futures),
            patch.object(main, "fetch_calendar", return_value=[]),
        ):
            message = main.format_message({}, market)
            fetch_score.assert_called_once()
            fetch_intraday.assert_not_called()

        self.assertIn("USDZ26 (Real/Fair): 33.4100 / 33.4910 🔴▼-0.03%", message)
        self.assertIn("USDH27 (Real/Fair): 33.4100 / 33.2684 🟢▲premium 0.14", message)
        self.assertNotIn("มูลค่ายุติธรรม:", message)
        self.assertNotIn("USD/THB 15 นาที", message)
        self.assertNotIn("Spot 15m", message)
        self.assertEqual(message.splitlines()[1], "🌐 Macro Score: -63.54 · บาทอ่อน (5 วันทำการ)")
        self.assertEqual(message.splitlines()[-2], "📌 สัญญาณ: 🟢 LONG USD/THB (เห็นตรงกัน 2/2: Score LONG, Trend LONG)")

    def test_trade_signal_supports_short_and_requires_two_directional_votes(self):
        up = {"usdthb_trend": {"ema20": 33.7, "ema50": 33.5}}
        down = {"usdthb_trend": {"ema20": 33.5, "ema50": 33.7}}
        flat = {"usdthb_trend": {"ema20": 33.5, "ema50": 33.5}}
        self.assertIn("🔴 SHORT USD/THB (เห็นตรงกัน 2/2: Score SHORT, Trend SHORT)",
                      main.format_trade_signal(25, down))
        for score, market in ((25, up), (-24.99, up), (None, up), (-63.54, None), (-63.54, flat)):
            with self.subTest(score=score, market=market):
                self.assertIn("⚪ WAIT", main.format_trade_signal(score, market))

    def test_usdh27_comparison_uses_price_gap_not_daily_change(self):
        for fair, expected in (
            ({"fair": 33.2215}, "33.2215 🔴▼discount 0.13"),
            ({"fair": 33.0900}, "33.0900 ⚪ fair 0.00"),
            (None, "N/A ⚠️"),
        ):
            with (
                self.subTest(fair=fair),
                patch.object(main, "fetch_daily_macro_score", return_value=None),
                patch.object(main, "compute_cip_fair_fixed", side_effect=[None, fair]),
                patch.object(main, "fetch_tfex_usd_futures_dated", return_value={"price": 33.09, "pct": 0.15}),
                patch.object(main, "fetch_calendar", return_value=[]),
            ):
                message = main.format_message({}, None)
                line = next(line for line in message.splitlines() if line.startswith("USDH27"))
                self.assertEqual(line, f"USDH27 (Real/Fair): 33.0900 / {expected}")

    def test_score_excludes_mismatched_or_delayed_bars_and_abstains_with_one_factor(self):
        now = datetime(2026, 12, 3, 1, 3, tzinfo=timezone.utc)
        start = (now - timedelta(minutes=3)).timestamp() * 1000
        bar = {"current": 34.02, "open": 34, "barStart": start, "mode": "streaming"}
        data = {"fetched_at": now.isoformat(), "quotes": {
            "USDTHB": {"intraday": bar, "change": 0.9},
            "DXY": {"intraday": {**bar, "open": 100, "current": 100.05}},
            "USDCNH": {"intraday": {**bar, "barStart": start - 900000}},
            "USDSGD": {"intraday": {**bar, "current": 1.50, "open": 1.35}},
        }}
        reading = main.compute_thb_score(data, now)
        self.assertEqual(len(reading["factors"]), 1)
        self.assertIsNone(reading["score"])
        self.assertEqual(reading["move"], 0.020)
        self.assertIsNone(main.compute_thb_score(data, now + timedelta(minutes=2)))

        data["quotes"]["USDCNH"]["intraday"].update(barStart=start, current=34.017)
        reading = main.compute_thb_score(data, now)
        self.assertAlmostEqual(reading["score"], -76.159416, places=5)
        self.assertEqual(reading["confirmation"], "aligned")

        data["quotes"]["USDTHB"]["intraday"] = {**bar, "current": 33.98}
        reading = main.compute_thb_score(data, now)
        self.assertEqual(reading["confirmation"], "conflict")

        data["quotes"]["DXY"]["intraday"]["current"] = 99.7
        data["quotes"]["USDCNH"]["intraday"]["current"] = 34.0051
        reading = main.compute_thb_score(data, now)
        self.assertEqual(reading["bias"], "flat")
        self.assertGreater(reading["score"], 15)
        self.assertIn("สองปัจจัยไปคนละทาง", main.format_thb_score(reading)[1])

        data["quotes"]["DXY"]["intraday"]["current"] = 100.005
        reading = main.compute_thb_score(data, now)
        self.assertIn("ปัจจัยขยับไม่ครบตามเกณฑ์", main.format_thb_score(reading)[1])
        data["quotes"]["DXY"]["intraday"]["current"] = 100.05
        data["quotes"]["USDTHB"]["intraday"]["current"] = 34.003
        reading = main.compute_thb_score(data, now)
        self.assertIn("บาททรงตัว", main.format_thb_score(reading)[0])
        self.assertIn("สองปัจจัยเอนทางบาทอ่อน · รอ Spot ขยับ", main.format_thb_score(reading)[1])
