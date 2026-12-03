"""Evaluate the fixed 15-minute USD/THB rule on the following Spot candle."""
import argparse
import json
import math
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import mean


BKK = timezone(timedelta(hours=7))
SYMBOLS = ("THB=X", "DX-Y.NYB", "CNH=X")
REPORT_URL = "https://raw.githubusercontent.com/valueinvestor456/macro-telegram-bot/usd-daily-news/latest.json"
STEP = 900
COST_TICKS = 1


def setup_side(spot_move, dxy_pct, cnh_pct):
    if spot_move >= 0.005 and min(dxy_pct, cnh_pct) >= 0.01:
        return "LONG"
    if spot_move <= -0.005 and max(dxy_pct, cnh_pct) <= -0.01:
        return "SHORT"
    return None


def closed_setup(bars, start_ms, now_ms):
    if start_ms % (STEP * 1000) or not 0 <= now_ms - start_ms < STEP * 1000:
        return None
    day = datetime.fromtimestamp(start_ms / 1000 - STEP, BKK).date()
    if day.weekday() >= 5 or day != datetime.fromtimestamp(start_ms / 1000 + STEP, BKK).date():
        return None
    for bar in bars:
        if not bar or bar["barStart"] != start_ms or bar.get("previousStart") != start_ms - STEP * 1000:
            return None
        if not all(type(bar.get(k)) in (float, int) and math.isfinite(bar[k]) and bar[k] > 0
                   for k in ("previous", "previousOpen")):
            return None
    spot, dxy, cnh = bars
    move = math.floor((spot["previous"] - spot["previousOpen"]) * 1000 + .5) / 1000
    return setup_side(move, *((b["previous"] / b["previousOpen"] - 1) * 100 for b in (dxy, cnh)))


def load_bars(symbol, cache):
    if cache:
        data = json.loads((cache / f"macro-test-{symbol}.json").read_text(encoding="utf-8-sig"))
    else:
        for host in ("query1", "query2"):
            url = f"https://{host}.finance.yahoo.com/v8/finance/chart/{symbol}?range=60d&interval=15m"
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    data = json.load(response)["chart"]["result"][0]
                break
            except (urllib.error.URLError, TimeoutError):
                if host == "query2":
                    raise
    if data["meta"]["symbol"] != symbol or data["meta"]["dataGranularity"] != "15m":
        raise ValueError(f"Unexpected chart for {symbol}")
    quote = data["indicators"]["quote"][0]
    return {ts: (o, c) for ts, o, c in zip(data["timestamp"], quote["open"], quote["close"], strict=True)
            if ts % STEP == 0 and all(isinstance(x, (int, float)) and math.isfinite(x) and x > 0 for x in (o, c))}


def stats(values):
    if not values:
        return {"n": 0, "gross": None, "net": None}
    net = [v - COST_TICKS for v in values]
    return {"n": len(values), "gross": round(mean(values), 3), "net": round(mean(net), 3),
            "net_win_pct": round(100 * sum(x > 0 for x in net) / len(net), 1)}


def evaluate(series, as_of):
    spot, dxy, cnh = series
    days = defaultdict(list)
    for ts in sorted(spot.keys() & dxy.keys() & cnh.keys()):
        day = datetime.fromtimestamp(ts, BKK).date()
        end_day = datetime.fromtimestamp(ts + 2 * STEP, BKK).date()
        if day != end_day or day >= as_of or day.weekday() >= 5 or ts + STEP not in spot:
            continue
        opened, close = spot[ts]
        move = math.floor((close - opened) * 1000 + .5) / 1000
        changes = [(q[ts][1] / q[ts][0] - 1) * 100 for q in (dxy, cnh)]
        side = setup_side(move, *changes)
        baseline = "LONG" if move >= .005 else "SHORT" if move <= -.005 else None
        entry, exit_price = spot[ts + STEP]
        ticks = round((exit_price - entry) * 100, 3)
        days[day].append((side, baseline, ticks))
    dates = sorted(days)
    if len(dates) < 30 or (as_of - dates[-1]).days > 5:
        raise ValueError("Insufficient recent synchronized Spot, DXY and CNH history")

    def summarize(period):
        groups = defaultdict(list)
        for day in period:
            for side, baseline, ticks in days[day]:
                for method, direction in (("macro", side), ("spot", baseline)):
                    if direction:
                        pnl = ticks if direction == "LONG" else -ticks
                        groups[method].append(pnl)
                        groups[method + "_" + direction].append(pnl)
        keys = ("macro", "macro_LONG", "macro_SHORT", "spot", "spot_LONG", "spot_SHORT")
        return {"from": str(period[0]), "to": str(period[-1]), "days": len(period),
                "bars": sum(len(days[d]) for d in period), **{k: stats(groups[k]) for k in keys}}

    prior, holdout = summarize(dates[:-20]), summarize(dates[-20:])
    metric = holdout["macro"]
    summary = "Macro Score · รอตัวอย่างสัญญาณ"
    if metric["n"]:
        summary = (f"Macro Score · {metric['net']:+.2f} tick/ครั้ง · {metric['n']} สัญญาณ"
                   f" · หักต้นทุนสมมติ {COST_TICKS} tick ไปกลับ")
    if metric["n"] and metric["net"] <= 0:
        decision = "WAIT · ผลเฉลี่ยหลังต้นทุนของกติกาตามทิศติดลบหรือเท่าทุน"
    elif metric["n"]:
        decision = "ทดสอบในบัญชีจำลอง · ผล Spot เป็นบวก ยังต้องวัดราคาเข้าออกของสัญญาจริง"
    else:
        decision = "WAIT · ตัวอย่างยังไม่พอ"
    return {"schema": 1, "as_of": str(as_of), "cost_ticks": COST_TICKS, "target": "USDTHB_SPOT_NEXT_15M",
            "prior": prior, "holdout": holdout, "summary": summary, "decision": decision}


def daily_report(as_of):
    return evaluate([load_bars(s, None) for s in SYMBOLS], as_of)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--as-of", type=date.fromisoformat, default=datetime.now(BKK).date())
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = evaluate([load_bars(s, args.cache) for s in SYMBOLS], args.as_of)
    args.output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
