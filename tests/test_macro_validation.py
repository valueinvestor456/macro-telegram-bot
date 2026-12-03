from datetime import datetime, timedelta
from unittest import TestCase
from unittest.mock import Mock, patch

import main
from macro_validation import BKK, STEP, closed_setup, evaluate


class ValidationTests(TestCase):
    def test_only_adjacent_closed_prices_determine_side(self):
        start = int(datetime(2026, 12, 3, 10, tzinfo=BKK).timestamp() * 1000)
        bar = {"barStart": start, "previousStart": start - 900000, "previousOpen": 100, "previous": 100.02}
        bars = [{**bar, "current": 1} for _ in range(3)]
        self.assertEqual(closed_setup(bars, start, start), "LONG")
        self.assertIsNone(closed_setup(bars, start, start + 900000))
        bars[1]["previousStart"] -= 900000
        self.assertIsNone(closed_setup(bars, start, start))

    def test_next_open_not_signal_close_and_no_gaps_or_current_day(self):
        spot, dxy, cnh = {}, {}, {}
        origin = datetime(2026, 9, 1, 10, tzinfo=BKK)
        for i in range(65):
            ts = int((origin + timedelta(days=i)).timestamp())
            for series in (spot, dxy, cnh):
                series[ts] = (100, 100.05)
            spot[ts + STEP] = (90, 89.99)
            spot[ts + 3 * STEP] = (1, 100)
        report = evaluate((spot, dxy, cnh), (origin + timedelta(days=64)).date())
        holdout = report["holdout"]
        self.assertLess(holdout["to"], report["as_of"])
        self.assertLess(report["prior"]["to"], holdout["from"])
        self.assertEqual(holdout["macro"]["n"], 20)
        self.assertEqual(holdout["macro_LONG"]["net"], -2)
        self.assertEqual(holdout["macro_SHORT"]["n"], 0)

    def test_trade_readout_uses_closed_side_and_date(self):
        today = datetime.now(BKK).date()
        report = {"schema": 1, "target": "USDTHB_SPOT_NEXT_15M", "as_of": str(today), "summary": "overall",
                  "decision": "WAIT", "holdout": {"to": str(today - timedelta(days=1)),
                  "macro_LONG": {"net": -1.09, "n": 64}, "macro_SHORT": {"net": .9, "n": 60}}}
        response = Mock()
        response.json.return_value = {"macro_validation": report}
        with patch.object(main.requests, "get", return_value=response):
            self.assertIn("LONG · WAIT · สุทธิ -1.09 tick/ครั้ง (64 ครั้ง)", main.format_macro_validation({"setup": "LONG"}))
            self.assertIn("SHORT · บัญชีจำลอง · สุทธิ +0.90 tick/ครั้ง (60 ครั้ง)", main.format_macro_validation({"setup": "SHORT"}))
            self.assertIn("WAIT · รอแท่งปิดยืนยัน", main.format_macro_validation(None))
            report["as_of"] = str(today - timedelta(days=6))
            self.assertIn("รอผลทดสอบ", main.format_macro_validation({"setup": "LONG"}))
