from datetime import date
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import pandas as pd

from macro_score import TICKERS, fetch_daily_macro_score, fetch_market_history, format_daily_macro_score, latest_score, score_snapshot


class MacroScoreTests(TestCase):
    def test_latest_usdthb_close_does_not_leak_into_weights(self):
        rng = np.random.default_rng(12)
        history = pd.DataFrame({
            field: 100 + rng.normal(size=150).cumsum() for field in TICKERS
        })
        score = latest_score(history)
        self.assertLessEqual(abs(score), 100)
        history.loc[history.index[-1], "USDTHB"] *= 2
        self.assertEqual(latest_score(history), score)

    def test_history_uses_brent_and_end_date_excludes_today(self):
        index = pd.to_datetime(["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03"])
        as_of = date(2026, 12, 3)
        closes = pd.DataFrame(10.0, index=index, columns=list(TICKERS.values()))
        closes.loc[index[-2]:, "BZ=F"] = np.nan
        with patch("macro_score.yf.download", return_value=pd.concat({"Close": closes}, axis=1)) as download:
            history = fetch_market_history(as_of)
            self.assertEqual(history.index[-1], index[-2])
            self.assertEqual(history.loc[index[-2], "OIL"], 10.0)
            tickers, = download.call_args.args
            self.assertIn("BZ=F", tickers)
            self.assertEqual(download.call_args.kwargs["end"], as_of)

        with patch("macro_score.yf.download", return_value=pd.concat({"Close": closes}, axis=1)):
            with self.assertRaises(ValueError):
                fetch_market_history(date(2026, 12, 7))

    def test_message_shows_sign_direction_threshold_and_missing_data(self):
        as_of = date(2026, 12, 3)
        history = pd.DataFrame(index=pd.to_datetime(["2026-12-02"]))
        with (
            patch("macro_score.fetch_market_history", return_value=history),
            patch("macro_score.requests.get") as get,
        ):
            for score, expected in [
                (25.0, "+25.00 · บาทแข็ง"),
                (-25.0, "-25.00 · บาทอ่อน"),
                (-24.0, "-24.00 · เอนทางบาทอ่อน"),
                (0.0, "+0.00 · เป็นกลาง"),
            ]:
                with self.subTest(score=score), patch("macro_score.latest_score", return_value=score):
                    get.return_value.json.return_value = {"macro_score": score_snapshot(as_of)}
                    message = format_daily_macro_score(fetch_daily_macro_score(as_of))
                    self.assertEqual(message, f"🌐 Macro Score: {expected} (5 วันทำการ)")
            stale = date(2026, 12, 8)
            self.assertIn("N/A", format_daily_macro_score(fetch_daily_macro_score(stale)))

        with patch("macro_score.requests.get") as get:
            get.return_value.json.return_value = {"macro_score": {"schema": 1}}
            self.assertIn("N/A", format_daily_macro_score(fetch_daily_macro_score(as_of)))
