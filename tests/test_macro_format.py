from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

import main


class MacroFormatTests(TestCase):
    def test_summary_uses_compact_usdz26_line_and_shows_spot_conflict(self):
        score = {
            "score": -39.5, "bias": "weak", "factor_state": "agreed", "confirmation": "conflict",
            "spot": 33.4, "direction": "strong", "move": -0.009,
            "factors": {"DXY": {"change": 0.026}, "USD/CNH": {"change": 0.015}},
            "bar_start": datetime(2026, 10, 7, 21, 45),
        }
        futures = {
            "price": 33.4100,
            "pct": -0.03,
        }
        with (
            patch.object(main, "format_th_timestamp", return_value="07/10/2026 21:49"),
            patch.object(main, "fetch_thb_score", return_value=score),
            patch.object(main, "format_daily_macro_score", return_value="Macro Score (−100 ถึง +100): +42.00 · แรงกดดันให้บาทแข็ง"),
            patch.object(
                main,
                "compute_cip_fair_fixed",
                side_effect=[{"fair": 33.4910}, {"fair": 33.2684}],
            ),
            patch.object(main, "fetch_tfex_usd_futures_dated", return_value=futures),
            patch.object(main, "format_trend_line", return_value="Trend"),
            patch.object(main, "format_macro_validation", return_value="Macro Score · WAIT"),
            patch.object(main, "fetch_calendar", return_value=[]),
        ):
            message = main.format_message({}, None)

        self.assertIn("USDZ26 (Real/Fair): 33.4100 / 33.4910 🔴▼-0.03%", message)
        self.assertIn("USDH27 (Real/Fair): 33.4100 / 33.2684 🟢▲premium 0.14", message)
        self.assertNotIn("มูลค่ายุติธรรม:", message)
        self.assertIn("USD/THB 15 นาที · บาทแข็ง · 33.400 (-0.009 บาท) · แท่งเริ่ม 21:45 น.", message)
        self.assertIn("สองปัจจัยสวนทางกับ Spot · DXY +0.026% · USD/CNH +0.015%", message)
        self.assertNotIn("-39.5", message)
        self.assertIn("Macro Score (−100 ถึง +100): +42.00 · แรงกดดันให้บาทแข็ง", message)

    def test_usdh27_comparison_uses_price_gap_not_daily_change(self):
        for fair, expected in (
            ({"fair": 33.2215}, "33.2215 🔴▼discount 0.13"),
            ({"fair": 33.0900}, "33.0900 ⚪ fair 0.00"),
            (None, "N/A ⚠️"),
        ):
            with (
                self.subTest(fair=fair),
                patch.object(main, "fetch_thb_score", return_value=None),
                patch.object(main, "format_daily_macro_score", return_value="Macro Score: N/A"),
                patch.object(main, "compute_cip_fair_fixed", side_effect=[None, fair]),
                patch.object(main, "fetch_tfex_usd_futures_dated", return_value={"price": 33.09, "pct": 0.15}),
                patch.object(main, "format_macro_validation", return_value="Macro Score · WAIT"),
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
