"""Macro summary -> Telegram bot, with Bangkok bank-day and overnight schedules.

Fetches DXY / GOLD / US10Y / TH10Y / USDTHB / BDI, formats a summary message,
and sends it via the Telegram Bot API at the configured Asia/Bangkok times.

Per-asset failures degrade to "N/A" — one blocked source never kills the message.

Usage:
    python main.py --once    # fetch + send immediately (for testing)
    python main.py           # run the scheduler loop forever
"""
from __future__ import annotations

import argparse
import calendar
import json
import math
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import schedule
import yfinance as yf
from macro_validation import REPORT_URL, closed_setup
from bs4 import BeautifulSoup
from schedule_policy import (
    ALL_SLOTS, HOLIDAYS, SCHEDULE_CONFIG, TIMEZONE, bank_business_day,
    day_start, due_context, policy_for_day, trading_day,
)

# Windows consoles often default to a legacy codepage (cp874 on Thai systems)
# that can't print emoji — force UTF-8 so --once test output doesn't crash.
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")


def _load_dotenv(path: Path = Path(__file__).with_name(".env")) -> None:
    """Minimal KEY=VALUE loader — avoids adding python-dotenv as a dependency.
    Never overrides a variable already set in the real environment."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


_load_dotenv()

# ---------------------------------------------------------------------------
# CONFIG — set env vars TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID, or paste here
# ---------------------------------------------------------------------------
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "PASTE_YOUR_BOT_TOKEN_HERE")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

# If CHAT_ID not set, auto-detect from first message
AUTO_DETECT_CHAT_ID_PATH = Path(__file__).with_name("telegram_chat_id.json")

# Shared with the independent Cloudflare clock; deploy both after calendar edits.
SEND_TIMES = policy_for_day(datetime.now(ZoneInfo(TIMEZONE)).date())["send_times"]
SEND_TIME_TOLERANCE_MINUTES = 10
SEND_LATE_TOLERANCE_MINUTES = 30

# Bank holidays published by the Bank of Thailand for Buddhist years 2569-2570
# (2026-2027), including the special Bangkok holiday on 16 October 2026.
# Update this set when BOT publishes the next year's calendar.
THAI_BANK_HOLIDAYS = HOLIDAYS

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0 Safari/537.36"
    )
}


def format_th_timestamp(now: datetime | None = None) -> str:
    """Format a timestamp in Thailand time, regardless of the runner timezone."""
    now = now or datetime.now(ZoneInfo(TIMEZONE))
    return now.astimezone(ZoneInfo(TIMEZONE)).strftime("%d/%m/%Y %H:%M")


def is_thai_bank_business_day(now: datetime | None = None) -> bool:
    """Return whether *now* is a Thai bank business day in Bangkok time."""
    now = now or datetime.now(ZoneInfo(TIMEZONE))
    local_date = now.astimezone(ZoneInfo(TIMEZONE)).date()
    return bank_business_day(local_date)


def is_expected_scheduled_macro_time(now: datetime | None = None) -> bool:
    """Reject stale GitHub schedule runs that arrive outside a configured slot."""
    # Manual workflow_dispatch runs and the local always-on scheduler are allowed
    # to run on demand; this gate only protects GitHub's scheduled event.
    if os.environ.get("GITHUB_EVENT_NAME") != "schedule":
        return True

    now = now or datetime.now(ZoneInfo(TIMEZONE))
    local_now = now.astimezone(ZoneInfo(TIMEZONE))
    policy = policy_for_day(trading_day(local_now))
    if policy["day_rollover"] != "00:00":
        return due_context(local_now)[1] is not None
    current_minutes = local_now.hour * 60 + local_now.minute
    scheduled_minutes = [
        int(hour) * 60 + int(minute)
        for hour, minute in (slot.split(":") for slot in policy["send_times"])
    ]
    return any(
        -SEND_TIME_TOLERANCE_MINUTES <= current_minutes - slot <= SEND_LATE_TOLERANCE_MINUTES
        for slot in scheduled_minutes
    )


# Auto-detect chat ID from first message if not configured
def get_auto_chat_id() -> str:
    """Load auto-detected chat ID from file if available."""
    if AUTO_DETECT_CHAT_ID_PATH.exists():
        try:
            data = json.loads(AUTO_DETECT_CHAT_ID_PATH.read_text(encoding="utf-8"))
            return str(data.get("chat_id", ""))
        except Exception:
            pass
    return ""


def save_auto_chat_id(chat_id: int) -> None:
    """Save auto-detected chat ID to file."""
    try:
        AUTO_DETECT_CHAT_ID_PATH.write_text(json.dumps({"chat_id": chat_id}), encoding="utf-8")
    except Exception as e:
        print(f"[telegram] failed to save auto-detect chat_id: {e}", file=sys.stderr)


# Use configured CHAT_ID or fall back to auto-detected one
_CONFIGURED_CHAT_ID = TELEGRAM_CHAT_ID
_AUTO_CHAT_ID = get_auto_chat_id()


# ---------------------------------------------------------------------------
# 1) DATA FETCHING
# ---------------------------------------------------------------------------
def fetch_yfinance(ticker: str) -> tuple[float, float]:
    """Return (last_price, pct_change_vs_prev_close). Raises on failure."""
    hist = yf.Ticker(ticker).history(period="5d")
    if len(hist) < 2:
        raise ValueError(f"{ticker}: got {len(hist)} rows, need >= 2")
    last = float(hist["Close"].iloc[-1])
    prev = float(hist["Close"].iloc[-2])
    return last, (last / prev - 1.0) * 100.0


def scrape_tradingeconomics(url: str) -> tuple[float, float | None]:
    """Scrape latest value (+ %change when present) from a TradingEconomics page.

    TE renders the headline quote server-side in elements with id="p" (last)
    and id="pch" (percent change) — verified against the live pages. Needs a
    browser User-Agent or TE returns a bot-block page.
    """
    resp = requests.get(url, headers=BROWSER_HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    last_el = soup.find(id="p")
    if last_el is None or not last_el.get_text(strip=True):
        raise ValueError(f"could not find id='p' value on {url}")
    last = float(last_el.get_text(strip=True).replace(",", ""))

    pct = None
    pch_el = soup.find(id="pch")
    if pch_el is not None:
        txt = pch_el.get_text(strip=True).replace("%", "").replace(",", "")
        try:
            pct = float(txt)
        except ValueError:
            pct = None
    return last, pct


def scrape_bond10y_forecasts(countries: dict[str, str] | None = None) -> dict:
    """Scrape TE's 10Y bond forecast table (tradingeconomics.com/forecast/government-bond-10y).

    `countries` maps output key -> TE URL slug, e.g. {"US": "united-states"}.
    Matching is done on the row link's href slug, NOT the display text (the US
    row is labeled just "US" on the page). Returns
    {key: {"last": float, "quarters": [(label, value), ...]}}.
    Row layout verified against the live page: country link, <td id="p"> last
    yield, a signal cell, then one centered <td> per forecast quarter; quarter
    labels (e.g. Q3/26) come from the table's <thead>.
    """
    countries = countries or {"US": "united-states", "TH": "thailand"}
    url = "https://tradingeconomics.com/forecast/government-bond-10y"
    resp = requests.get(url, headers=BROWSER_HEADERS, timeout=30)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    import re
    slug_to_key = {slug: key for key, slug in countries.items()}
    out = {}
    for table in soup.find_all("table"):
        q_labels = [th.get_text(strip=True) for th in table.find_all("th")
                    if re.fullmatch(r"Q\d/\d\d", th.get_text(strip=True))]
        for row in table.find_all("tr"):
            link = row.find("a", href=re.compile(r"/government-bond-yield$"))
            if link is None:
                continue
            m = re.match(r"^/([^/]+)/government-bond-yield$", link["href"])
            if m is None or m.group(1) not in slug_to_key:
                continue
            country = slug_to_key[m.group(1)]
            last_td = row.find("td", id="p")
            if last_td is None:
                continue
            forecasts = []
            for td in row.find_all("td"):
                if td.get("id") == "p":
                    continue
                txt = td.get_text(strip=True).replace(",", "")
                if re.fullmatch(r"-?\d+(\.\d+)?", txt):
                    forecasts.append(float(txt))
            out[country] = {
                "last": float(last_td.get_text(strip=True).replace(",", "")),
                "quarters": list(zip(q_labels, forecasts)) if q_labels else
                            [(f"Q+{i+1}", v) for i, v in enumerate(forecasts)],
            }
    missing = [key for key in countries if key not in out]
    if missing:
        raise ValueError(f"countries not found in forecast table: {missing}")
    return out


FETCHERS = {
    # name: (callable, kwargs, unit, decimals)
    "DXY":    (fetch_yfinance, {"ticker": "DX-Y.NYB"}, "", 2),
    "GOLD":   (fetch_yfinance, {"ticker": "GC=F"}, " $", 1),
    "USOIL":  (fetch_yfinance, {"ticker": "CL=F"}, " $", 2),
    "US10Y":  (fetch_yfinance, {"ticker": "^TNX"}, "%", 3),
    "USDTHB": (fetch_yfinance, {"ticker": "THB=X"}, "", 3),
    "TH10Y":  (scrape_tradingeconomics,
               {"url": "https://tradingeconomics.com/thailand/government-bond-yield"}, "%", 3),
    "BDI":    (scrape_tradingeconomics,
               {"url": "https://tradingeconomics.com/commodity/baltic"}, "", 0),
}


def fetch_calendar() -> list | None:
    """Forex Factory weekly calendar, relayed same-origin as usd/calendar.json
    by the deepsleep456.com project (refreshed every 6h, see its
    ff-calendar.yml workflow) -- read here to surface the next high-impact
    event as a catalyst line instead of duplicating that scrape."""
    try:
        resp = requests.get("https://usd.deepsleep456.com/calendar.json", timeout=15)
        resp.raise_for_status()
        return resp.json().get("events") or []
    except Exception as e:
        print(f"  [FAIL -> omit catalyst] calendar.json: {type(e).__name__}: {e}", file=sys.stderr)
        return None


# Short, generic directional read for USD data surprises -- strong USD data
# historically pushes DXY up, which (same logic as compute_thb_score's DXY
# factor) weakens THB; weak data does the opposite. Good enough as a
# one-line heads-up, not a precise per-event call.
CATALYST_DIRECTION_HINT = "👉 แข็งแกร่ง/Hawkish → บาทอ่อน (USD/THB ขึ้น) | อ่อนแอ/Dovish → บาทแข็ง (USD/THB ลง)"


def format_catalyst_line(events: list | None) -> str | None:
    """Nearest upcoming High-impact USD event (the biggest USD/THB movers --
    FOMC, CPI, NFP, GDP, etc.), with a countdown and a generic hawkish/dovish
    -> baht direction hint appended per the user's request. Returns None if
    there's no such event in the feed (short lookahead window) or the feed
    is unreachable."""
    if not events:
        return None
    now = datetime.now(timezone.utc)
    upcoming = []
    for e in events:
        if e.get("impact") != "High" or e.get("country") != "USD":
            continue
        try:
            when = datetime.fromisoformat(e["date"])
        except Exception:
            continue
        if when > now:
            upcoming.append((when, e["title"]))
    if not upcoming:
        return None
    when, title = min(upcoming, key=lambda x: x[0])
    delta = when - now
    hours = delta.total_seconds() / 3600
    countdown = f"{delta.days}d {hours % 24:.0f}h" if delta.days else f"{hours:.0f}h"
    when_th = when.astimezone(ZoneInfo("Asia/Bangkok")).strftime("%d %b %H:%M")
    return f"🗞 Catalyst: {title} ในอีก {countdown} ({when_th} TH)\n   {CATALYST_DIRECTION_HINT}"


MARKET_DATA_URLS = (
    "https://raw.githubusercontent.com/valueinvestor456/deepsleep456/main/usd/market-data.json",
    "https://usd.deepsleep456.com/market-data.json",
)
MARKET_DATA_MAX_AGE = timedelta(hours=6)
INTRADAY_MARKET_URL = "https://usd.deepsleep456.com/api/market-context"
DAILY_CONTEXT_MAX_AGE_HOURS = 96


def _market_data_is_fresh(payload: object, now: datetime | None = None) -> bool:
    """Never calculate a fair price from an undated or stale market snapshot."""
    if not isinstance(payload, dict) or not isinstance(payload.get("updated"), str):
        return False
    try:
        updated = datetime.fromisoformat(payload["updated"].replace("Z", "+00:00"))
    except ValueError:
        return False
    if updated.tzinfo is None:
        return False
    age = (now or datetime.now(timezone.utc)) - updated
    return -timedelta(minutes=5) <= age <= MARKET_DATA_MAX_AGE


def fetch_dashboard_valuation_context() -> dict | None:
    """Recover the dashboard's CIP and daily EMA when the market snapshot is stale."""
    try:
        response = requests.get(INTRADAY_MARKET_URL, timeout=(4, 8), headers={"Cache-Control": "no-cache"})
        response.raise_for_status()
        context = response.json()["context"]
        checked = datetime.fromisoformat(context["fetched_at"])
        if checked.tzinfo is None:
            return None
        age = datetime.now(timezone.utc) - checked
        slow_age = context["freshness"]["slow_snapshot_hours"]
        if (not -timedelta(seconds=15) <= age < timedelta(minutes=2)
                or type(slow_age) not in (int, float) or not 0 <= slow_age <= DAILY_CONTEXT_MAX_AGE_HOURS):
            return None
        fair_by_series = {}
        for contract in context.get("comparison") or []:
            if not isinstance(contract, dict):
                continue
            series, fair = contract.get("label"), contract.get("fair")
            if isinstance(series, str) and type(fair) in (int, float) and math.isfinite(fair) and fair > 0:
                fair_by_series[series] = fair
        market = {"usdthb_trend": context.get("trend"), "cip_fair_by_series": fair_by_series}
        return market if trend_emas(market) is not None or fair_by_series else None
    except (requests.RequestException, KeyError, TypeError, ValueError) as error:
        print(f"  [N/A] dashboard CIP/Trend: {type(error).__name__}", file=sys.stderr)
        return None


def fetch_market_data_json() -> dict | None:
    """Get a fresh market snapshot for the score and CIP fair-price inputs.

    GitHub is the source updated by the market-data workflow. The dashboard's
    static Cloudflare copy must pass the same age check. The dashboard context
    can supply CIP and daily EMA independently of that snapshot.
    """
    for url in MARKET_DATA_URLS:
        try:
            resp = requests.get(url, timeout=15, headers={"Cache-Control": "no-cache"})
            resp.raise_for_status()
            payload = resp.json()
            if _market_data_is_fresh(payload):
                print(f"  [ok] market-data.json: {payload['updated']} from {url}")
                return payload
            updated = payload.get("updated") if isinstance(payload, dict) else None
            print(f"  [stale -> skip] market-data.json: {updated!r} from {url}", file=sys.stderr)
        except Exception as e:
            print(f"  [FAIL -> try next] market-data.json from {url}: {type(e).__name__}: {e}", file=sys.stderr)
    return fetch_dashboard_valuation_context()


def fetch_all() -> dict:
    """Fetch every asset; failures become None (rendered as N/A) instead of crashing."""
    out = {}
    for name, (fn, kwargs, unit, dp) in FETCHERS.items():
        try:
            last, pct = fn(**kwargs)
            out[name] = {"last": last, "pct": pct, "unit": unit, "dp": dp}
            print(f"  [ok] {name}: {last:.{dp}f} ({'n/a' if pct is None else f'{pct:+.2f}%'})")
        except Exception as e:
            out[name] = None
            print(f"  [FAIL -> N/A] {name}: {type(e).__name__}: {e}", file=sys.stderr)
    return out


# ---------------------------------------------------------------------------
# 1b) THB MARKET PRESSURE + CIP FUTURES FAIR VALUE
# ---------------------------------------------------------------------------
def compute_thb_score(context: dict, now: datetime | None = None) -> dict | None:
    """Match the dashboard's intradayPressure calculation in signal-score.js."""
    try:
        checked = datetime.fromisoformat(context["fetched_at"])
        quotes = context["quotes"]
        now = (now or datetime.now(timezone.utc)).timestamp() * 1000
        fetched = checked.timestamp() * 1000
    except (KeyError, TypeError, ValueError):
        return None
    if not isinstance(quotes, dict) or checked.tzinfo is None or not -15000 <= now - fetched < 120000:
        return None

    def recent_bar(symbol: str) -> dict | None:
        quote = quotes.get(symbol)
        bar = quote.get("intraday") if isinstance(quote, dict) else None
        if not isinstance(bar, dict) or bar.get("mode") != "streaming":
            return None
        close, opened, start = (bar.get(key) for key in ("current", "open", "barStart"))
        if not all(type(value) in (int, float) and math.isfinite(value) for value in (close, opened, start)):
            return None
        return bar if close > 0 and opened > 0 and -15000 <= now - start < 20 * 60000 else None

    spot = recent_bar("USDTHB")
    if spot is None:
        return None
    move = math.floor((spot["current"] - spot["open"]) * 1000 + 0.5) / 1000
    direction = "flat" if abs(move) < 0.005 else "weak" if move > 0 else "strong"
    factors = {}
    for symbol, label in (("DXY", "DXY"), ("USDCNH", "USD/CNH")):
        bar = recent_bar(symbol)
        if bar is not None and bar["barStart"] == spot["barStart"]:
            change = (bar["current"] / bar["open"] - 1) * 100
            factors[label] = {"change": change, "points": -50 * math.tanh(change / 0.05)}

    score = sum(factor["points"] for factor in factors.values()) if len(factors) == 2 else None
    sides = ["strong" if f["change"] <= -0.01 else "weak" if f["change"] >= 0.01 else "flat" for f in factors.values()]
    both_moving = len(sides) == 2 and "flat" not in sides
    bias = "missing" if len(sides) != 2 else sides[0] if both_moving and sides[0] == sides[1] else "flat"
    factor_state = "missing" if bias == "missing" else "quiet" if not both_moving else "mixed" if bias == "flat" else "agreed"
    confirmation = ("none" if bias in {"flat", "missing"} else "pending" if direction == "flat"
                    else "aligned" if direction == bias else "conflict")
    setup = closed_setup([spot, recent_bar("DXY"), recent_bar("USDCNH")], spot["barStart"], now)
    return {"score": score, "setup": setup, "bias": bias, "factor_state": factor_state, "confirmation": confirmation,
            "spot": spot["current"], "direction": direction, "move": move, "factors": factors,
            "bar_start": datetime.fromtimestamp(spot["barStart"] / 1000, ZoneInfo(TIMEZONE))}


def fetch_thb_score() -> dict | None:
    try:
        response = requests.get(INTRADAY_MARKET_URL, timeout=(4, 8), headers={"Cache-Control": "no-cache"})
        response.raise_for_status()
        return compute_thb_score(response.json()["context"])
    except (requests.RequestException, KeyError, TypeError, ValueError) as error:
        print(f"  [N/A] intraday THB score: {type(error).__name__}", file=sys.stderr)
        return None


def format_thb_score(reading: dict | None) -> list[str]:
    if reading is None:
        return ["💱 USD/THB 15 นาที: รอข้อมูล Spot สด"]
    factors = reading["factors"]
    direction = {"strong": "บาทแข็ง", "weak": "บาทอ่อน", "flat": "บาททรงตัว"}[reading["direction"]]
    line = (f"💱 USD/THB 15 นาที · {direction} · {reading['spot']:.3f} "
            f"({reading['move']:+.3f} บาท) · แท่งเริ่ม {reading['bar_start']:%H:%M} น.")
    confirmation = reading["confirmation"]
    if confirmation == "pending":
        toward = "บาทแข็ง" if reading["bias"] == "strong" else "บาทอ่อน"
        context = f"สองปัจจัยเอนทาง{toward} · รอ Spot ขยับ"
    elif confirmation in {"aligned", "conflict"}:
        context = "สองปัจจัยสอดคล้องกับ Spot" if confirmation == "aligned" else "สองปัจจัยสวนทางกับ Spot"
    else:
        context = {"missing": f"ปัจจัยสด {len(factors)}/2", "quiet": "ปัจจัยขยับไม่ครบตามเกณฑ์",
                   "mixed": "สองปัจจัยไปคนละทาง"}[reading["factor_state"]]
    detail = " · ".join(f"{label} {factor['change']:+.3f}%" for label, factor in factors.items())
    return [line, "   ⤷ " + " · ".join(filter(None, (context, detail)))]


# TFEX USD futures list quarterly (Mar/Jun/Sep/Dec) -- same approximation as
# usd/index.html's updateSettlementFromSeries(): last calendar day of the
# contract month minus 2 days (no Thai holiday calendar), so treat "days" as
# approximate, not exact.
TFEX_QUARTER_MONTHS = [3, 6, 9, 12]
MONTH_CODE_BY_IDX = {0: "F", 1: "G", 2: "H", 3: "J", 4: "K", 5: "M",
                      6: "N", 7: "Q", 8: "U", 9: "V", 10: "X", 11: "Z"}

# Front-month rolls to the next quarterly contract once within ~2 months of
# the current one's settlement -- liquidity shifts to the next quarter well
# before expiry in practice, so treating the current quarter as "front" all
# the way to its settlement date overstates how long it stays the active one.
TFEX_ROLL_BUFFER_DAYS = 60


def next_tfex_settlement(today: date | None = None) -> tuple[date, int, int]:
    today = today or date.today()
    y = today.year
    while True:
        for m in TFEX_QUARTER_MONTHS:
            if y == today.year and m < today.month:
                continue
            last_day = calendar.monthrange(y, m)[1]
            settlement = date(y, m, last_day) - timedelta(days=2)
            if settlement - timedelta(days=TFEX_ROLL_BUFFER_DAYS) >= today:
                return settlement, y, m
        y += 1


def trend_emas(market: dict | None) -> tuple[float, float] | None:
    trend = (market or {}).get("usdthb_trend")
    if not isinstance(trend, dict):
        return None
    ema20, ema50 = trend.get("ema20"), trend.get("ema50")
    if any(type(value) not in (int, float) or not math.isfinite(value) or value <= 0
           for value in (ema20, ema50)):
        return None
    return ema20, ema50


def format_trend_line(market: dict | None) -> str:
    """EMA(20)/EMA(50) trend filter, as a USD1! (TFEX USD futures) proxy -- no
    free API for the actual futures series, but it tracks USD/THB spot
    closely via CIP arbitrage. Computed server-side (THB=X via yfinance) in
    the dashboard project's scripts/fetch_market_data.py and read here from
    the same published usd/market-data.json rather than re-scraping it.
    Direction is the comparison of EMA20 and EMA50."""
    emas = trend_emas(market)
    if emas is None:
        return "Trend (EMA20/50): N/A ⚠️"
    ema20, ema50 = emas
    if ema20 == ema50:
        return f"⚪ Trend เป็นกลาง (EMA20 {ema20:.2f} = EMA50 {ema50:.2f})"
    up = ema20 > ema50
    arrow = "🟢 Uptrend" if up else "🔴 Downtrend"
    sign = ">" if up else "<"
    return f"{arrow} (EMA20 {ema20:.2f} {sign} EMA50 {ema50:.2f})"


def compute_cip_fair(d: dict, market: dict | None) -> dict | None:
    usdthb = d.get("USDTHB")
    if not usdthb or not market:
        return None
    i_th = (market.get("th_rate") or {}).get("last")
    i_us = (market.get("us_rate") or {}).get("last")
    if i_th is None or i_us is None:
        return None
    settlement, y, m = next_tfex_settlement()
    days = max((settlement - date.today()).days, 1)
    t = days / 365.0
    cip_fair = usdthb["last"] * (1 + i_th / 100 * t) / (1 + i_us / 100 * t)
    series = f"USD{MONTH_CODE_BY_IDX[m - 1]}{y % 100:02d}"
    return {"fair": cip_fair, "series": series}


def compute_cip_fair_fixed(d: dict, market: dict | None, month: int) -> dict | None:
    """CIP fair value for a fixed TFEX USD contract (e.g., Mar=3, Dec=12)."""
    today = datetime.now(ZoneInfo(TIMEZONE)).date()
    year = today.year + (month < today.month)
    series = f"USD{MONTH_CODE_BY_IDX[month - 1]}{year % 100:02d}"
    published_fair = ((market or {}).get("cip_fair_by_series") or {}).get(series)
    if published_fair is not None:
        return {"fair": published_fair, "series": series}

    usdthb = d.get("USDTHB")
    if not usdthb or not market:
        return None
    i_th = (market.get("th_rate") or {}).get("last")
    i_us = (market.get("us_rate") or {}).get("last")
    if i_th is None or i_us is None:
        return None

    last_day = calendar.monthrange(year, month)[1]
    settlement = date(year, month, last_day) - timedelta(days=2)

    days = max((settlement - today).days, 1)
    t = days / 365.0
    cip_fair = usdthb["last"] * (1 + i_th / 100 * t) / (1 + i_us / 100 * t)
    return {"fair": cip_fair, "series": series}


MANUAL_FUT_STALE_HOURS = 48


def fetch_tfex_usd_futures() -> dict | None:
    """Real, live-traded TFEX USD futures price (front-month, auto-rolling)
    via TradingView's public scanner API -- no auth, no desktop app/CDP
    needed, so it works from GitHub Actions runners even when the PC is off.
    (TFEX's own market-data page has no free API of its own: it's a Nuxt SSR
    app whose quote is fetched client-side from an internal endpoint behind
    Imperva bot protection -- not worth scraping. This sidesteps that by
    using TradingView's redistribution of the same feed instead.)"""
    try:
        resp = requests.post(
            "https://scanner.tradingview.com/global/scan",
            json={"symbols": {"tickers": ["TFEX:USD1!"]}, "columns": ["close", "change"]},
            timeout=15,
        )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if not rows:
            return None
        close, pct = rows[0]["d"]
        return {"price": close, "pct": pct}
    except Exception as e:
        print(f"  [FAIL -> fall back to manual futures price] scanner.tradingview.com: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def fetch_tfex_usd_futures_dated(series: str) -> dict | None:
    """Fetch live price for a specific TFEX USD futures contract (dated).
    series: e.g., "USDZ26" or "USDZ2026" for Dec 2026 contract."""
    try:
        match = re.fullmatch(r"(USD[FGHJKMNQUVXZ])(\d{2}|\d{4})", series.strip().upper())
        if not match:
            print(f"  [WARN -> omit {series} live price] invalid TFEX USD series", file=sys.stderr)
            return None
        prefix, year = match.groups()
        ticker = f"TFEX:{prefix}{'20' if len(year) == 2 else ''}{year}"
        resp = requests.post(
            "https://scanner.tradingview.com/global/scan",
            json={"symbols": {"tickers": [ticker]}, "columns": ["close", "change"]},
            timeout=15,
        )
        resp.raise_for_status()
        rows = resp.json().get("data") or []
        if not rows:
            return None
        close, pct = rows[0]["d"]
        return {"price": close, "pct": pct}
    except Exception as e:
        print(f"  [FAIL -> omit {series} live price] scanner.tradingview.com: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def fetch_manual_fut_price() -> dict | None:
    """Fallback only -- see fetch_tfex_usd_futures() for the live source now
    used first. Kept as a backstop for whenever TradingView's scanner API is
    unreachable: whenever you run "/fut <price>" on the DR bot it persists
    that submission to usd/manual-fut-price.json, published the same way as
    market-data.json -- read it here so the Macro Summary can still show the
    last price you actually reported, with its age."""
    try:
        resp = requests.get("https://usd.deepsleep456.com/manual-fut-price.json", timeout=15)
        resp.raise_for_status()
        return resp.json()
    except Exception as e:
        print(f"  [FAIL -> omit manual futures price] manual-fut-price.json: {type(e).__name__}: {e}", file=sys.stderr)
        return None


FUT_BASIS_THRESHOLD = 0.03  # THB, same RICH/CHEAP/FAIR band as telegram_dr_bot.py's cmd_fut


def format_fut_line(cip: dict | None, live: dict | None) -> str:
    """Compact line matching the other asset lines' style (label: value
    arrow %change) for the real, live-traded TFEX USD futures price. Falls
    back to the last manually-reported price (with its age) only if the
    live TradingView feed is unreachable."""
    series = cip["series"] if cip else "USD futures"
    if live:
        arrow = f"{'🟢▲' if live['pct'] >= 0 else '🔴▼'} {live['pct']:+.2f}%"
        return f"{series} จริง: {live['price']:.4f} {arrow}"

    manual = fetch_manual_fut_price()
    if not manual:
        return f"{series} จริง: N/A ⚠️"
    try:
        asof = datetime.fromisoformat(manual["asof"].replace("Z", "+00:00"))
    except Exception:
        asof = None
    age_hours = (datetime.now(timezone.utc) - asof).total_seconds() / 3600 if asof else None
    if age_hours is not None and age_hours > MANUAL_FUT_STALE_HOURS:
        return f"{manual['series']} จริง: ข้อมูลเก่า ({age_hours/24:.1f} วัน) — ส่ง /fut [ราคา] ใหม่"
    return f"{manual['series']} จริง: {manual['price']:.4f}"


def format_macro_validation(reading: dict | None) -> str:
    try:
        response = requests.get(REPORT_URL, timeout=(3, 5))
        response.raise_for_status()
        report = response.json()["macro_validation"]
        today = datetime.now(ZoneInfo(TIMEZONE)).date()
        age = (today - date.fromisoformat(report["as_of"])).days
        if (report["schema"] != 1 or report["target"] != "USDTHB_SPOT_NEXT_15M"
                or not 0 <= age <= 5 or not all(isinstance(report[key], str) for key in ("summary", "decision"))):
            raise ValueError("Invalid or stale validation")
        side = (reading or {}).get("setup")
        history = report["holdout"]
        if side in ("LONG", "SHORT"):
            group = history["macro_" + side]
            if group["n"]:
                net = group["net"]
                status = "WAIT" if net <= 0 else "บัญชีจำลอง"
                return f"📏 Spot 15m · {side} · {status} · สุทธิ {net:+.2f} tick/ครั้ง ({group['n']} ครั้ง)"
            return f"📏 Spot 15m · WAIT · รอตัวอย่างฝั่ง {side}"
        return "📏 Spot 15m · WAIT · รอแท่งปิดยืนยัน"
    except (requests.RequestException, KeyError, TypeError, ValueError):
        return "📏 Spot 15m · WAIT · รอผลทดสอบ"


# ---------------------------------------------------------------------------
# 2) MESSAGE FORMATTING + TELEGRAM
# ---------------------------------------------------------------------------
def _line(name: str, data: dict | None, label: str) -> str:
    if data is None:
        return f"{label}: N/A ⚠️"
    val = f"{data['last']:,.{min(data['dp'], 2)}f}{data['unit']}"
    if data["pct"] is None:
        return f"{label}: {val}"
    arrow = "🟢▲" if data["pct"] >= 0 else "🔴▼"
    return f"{label}: {val}  {arrow} {data['pct']:+.2f}%"


def intraday_score_side(reading: dict | None) -> str:
    if reading is None or reading.get("score") is None:
        return "N/A"
    if reading.get("confirmation") != "aligned":
        return "ยังไม่ยืนยัน"
    return {"weak": "LONG", "strong": "SHORT"}.get(reading.get("bias"), "ยังไม่ยืนยัน")


def format_intraday_macro_score(reading: dict | None) -> str:
    side = intraday_score_side(reading)
    if side == "N/A":
        return "🌐 Macro Score 15m: N/A · รอข้อมูลสด"
    return f"🌐 Macro Score 15m: {reading['score']:+z.2f} · {side}"


def format_trade_signal(reading: dict | None, market: dict | None) -> str:
    score_side = intraday_score_side(reading)

    emas = trend_emas(market)
    if emas is None:
        trend_side = "N/A"
    elif emas[0] == emas[1]:
        trend_side = "เป็นกลาง"
    else:
        trend_side = "LONG" if emas[0] > emas[1] else "SHORT"
    votes = f"Score {score_side}, Trend {trend_side}"
    if score_side == trend_side and score_side in ("LONG", "SHORT"):
        icon = "🟢" if score_side == "LONG" else "🔴"
        return f"📌 สัญญาณ: {icon} {score_side} USD/THB (เห็นตรงกัน 2/2: {votes})"
    return f"📌 สัญญาณ: ⚪ WAIT · รอการยืนยัน ({votes})"


def format_message(d: dict, market: dict | None) -> str:
    now = format_th_timestamp()
    score = fetch_thb_score()

    lines = [
        f"📊 Macro Summary — {now} (TH)",
        format_intraday_macro_score(score),
        _line("USDTHB", d.get("USDTHB"), "💱 USD/THB"),
    ]

    # USDZ26 (Dec 2026) — current contract
    cip_z = compute_cip_fair_fixed(d, market, 12)
    live_fut_z = fetch_tfex_usd_futures_dated("USDZ26")
    if live_fut_z and cip_z:
        arrow = f"{'🟢▲' if live_fut_z['pct'] >= 0 else '🔴▼'}{live_fut_z['pct']:+.2f}%"
        lines.append(f"USDZ26 (Real/Fair): {live_fut_z['price']:.2f} / {cip_z['fair']:.2f} {arrow}")
        basis = live_fut_z["price"] - cip_z["fair"]
        verdict = "🔴 RICH" if basis > FUT_BASIS_THRESHOLD else ("🟢 CHEAP" if basis < -FUT_BASIS_THRESHOLD else "⚪ FAIR")
        lines.append(f"Basis: {basis:+z.2f} THB {verdict}")
    elif live_fut_z and not cip_z:
        arrow = f"{'🟢▲' if live_fut_z['pct'] >= 0 else '🔴▼'}{live_fut_z['pct']:+.2f}%"
        lines.append(f"USDZ26 (Real/Fair): {live_fut_z['price']:.2f} / N/A ⚠️ {arrow}")
    elif cip_z and not live_fut_z:
        lines.append(f"USDZ26 (Real/Fair): N/A ⚠️ / {cip_z['fair']:.2f}")
    else:
        lines.append("USDZ26 (Real/Fair): N/A ⚠️ / N/A ⚠️")

    # USDH27 (Mar 2027) — next contract
    cip_h = compute_cip_fair_fixed(d, market, 3)
    live_fut_h = fetch_tfex_usd_futures_dated("USDH27")
    if live_fut_h and cip_h:
        basis = live_fut_h["price"] - cip_h["fair"]
        comparison = (f"🔴▼discount {abs(basis):.2f}" if basis < 0 else
                      f"🟢▲premium {basis:.2f}" if basis > 0 else "⚪ fair 0.00")
        lines.append(f"USDH27 (Real/Fair): {live_fut_h['price']:.2f} / {cip_h['fair']:.2f} {comparison}")
        verdict = "🔴 RICH" if basis > FUT_BASIS_THRESHOLD else ("🟢 CHEAP" if basis < -FUT_BASIS_THRESHOLD else "⚪ FAIR")
        lines.append(f"Basis: {basis:+z.2f} THB {verdict}")
    elif live_fut_h and not cip_h:
        lines.append(f"USDH27 (Real/Fair): {live_fut_h['price']:.2f} / N/A ⚠️")
    elif cip_h and not live_fut_h:
        lines.append(f"USDH27 (Real/Fair): N/A ⚠️ / {cip_h['fair']:.2f}")
    else:
        lines.append("USDH27 (Real/Fair): N/A ⚠️ / N/A ⚠️")

    lines.append(format_trend_line(market))
    lines += [
        _line("DXY", d.get("DXY"), "💵 DXY"),
        _line("GOLD", d.get("GOLD"), "🥇 Gold (GC=F)"),
        _line("US10Y", d.get("US10Y"), "🇺🇸 US10Y") + " · " + _line("TH10Y", d.get("TH10Y"), "🇹🇭 TH10Y"),
        _line("BDI", d.get("BDI"), "🚢 BDI"),
        _line("USOIL", d.get("USOIL"), "🛢️ US Oil"),
    ]
    us, th = d.get("US10Y"), d.get("TH10Y")
    if us and th:
        spread = us["last"] - th["last"]
        lines.append(f"↔️ Spread US−TH: {spread:+.2f}% {'🔴 (outflow risk)' if spread > 2.0 else ''}")

    lines.append(format_trade_signal(score, market))

    catalyst = format_catalyst_line(fetch_calendar())
    if catalyst:
        lines.append(catalyst)

    lines.append("ดูสด: https://usd.deepsleep456.com/")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 1c) BOND 10Y FORECAST -- alert-only (not in every Macro Summary anymore,
# since TE's forecast barely moves run to run). Baseline is the last snapshot
# that actually triggered an alert, persisted to bond10y_forecast_state.json
# and git-committed back to the repo so the next scheduled run (fresh
# checkout) can compare against it -- same pattern as the DR-scan project's
# telegram_dr_bot.py persisting its getUpdates offset.
# ---------------------------------------------------------------------------
FORECAST_STATE_PATH = Path(__file__).with_name("bond10y_forecast_state.json")
FORECAST_ALERT_THRESHOLD = 0.05  # percentage points, any single quarter


def _render_forecast_table(fc: dict) -> str:
    us, th = fc["US"], fc["TH"]
    n = min(len(us["quarters"]), len(th["quarters"]), 4)
    labels = [q[0] for q in us["quarters"][:n]]

    def row(name, last, vals):
        return name.ljust(7) + f"{last:5.2f}" + "".join(f"{v:7.2f}" for v in vals)

    head = "10Y".ljust(7) + " Last" + "".join(f"{q:>7}" for q in labels)
    us_vals = [q[1] for q in us["quarters"][:n]]
    th_vals = [q[1] for q in th["quarters"][:n]]
    sp_vals = [u - t for u, t in zip(us_vals, th_vals)]
    return "\n".join([
        head,
        row("US", us["last"], us_vals),
        row("TH", th["last"], th_vals),
        row("Spread", us["last"] - th["last"], sp_vals),
    ])


def _forecast_max_diff(current: dict, baseline: dict) -> float:
    """Max abs diff (percentage points) across quarters present in both
    snapshots -- quarters roll off/on over time as TE's window advances, so
    only overlapping quarter labels (e.g. "Q3/26") are compared."""
    max_diff = 0.0
    for country, cur in current.items():
        base = baseline.get(country)
        if not base:
            continue
        base_map = dict(base["quarters"])
        for label, val in cur["quarters"]:
            if label in base_map:
                max_diff = max(max_diff, abs(val - base_map[label]))
    return max_diff


def _git_commit_forecast_state():
    """`git diff --quiet` (unstaged) never flags a brand-new untracked file as
    changed, so the very first baseline would silently never get committed --
    stage first, then check the *staged* diff against HEAD instead."""
    repo_dir = Path(__file__).resolve().parent
    try:
        subprocess.run(["git", "add", str(FORECAST_STATE_PATH)], cwd=repo_dir, check=True)
        diff = subprocess.run(["git", "diff", "--cached", "--quiet", "--", str(FORECAST_STATE_PATH)], cwd=repo_dir)
        if diff.returncode == 0:
            return  # unchanged
        subprocess.run(["git", "commit", "-m", "Bond 10Y forecast: update alert baseline [skip ci]"],
                        cwd=repo_dir, check=True)
        subprocess.run(["git", "push"], cwd=repo_dir, check=True)
    except Exception as e:
        print("git_commit_forecast_state error:", e, file=sys.stderr)


def check_forecast_alert() -> str | None:
    """Returns a Telegram-ready alert string if the 10Y forecast moved >=
    FORECAST_ALERT_THRESHOLD pp on any quarter since the last alert baseline,
    else None. First-ever run (no baseline yet) just records one silently."""
    try:
        fc = scrape_bond10y_forecasts({"US": "united-states", "TH": "thailand"})
    except Exception as e:
        print(f"  [FAIL -> skip forecast alert check] {type(e).__name__}: {e}", file=sys.stderr)
        return None

    current = {country: {"last": v["last"], "quarters": v["quarters"]} for country, v in fc.items()}

    baseline = None
    if FORECAST_STATE_PATH.exists():
        try:
            baseline = json.loads(FORECAST_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            baseline = None

    if baseline is not None and _forecast_max_diff(current, baseline) < FORECAST_ALERT_THRESHOLD:
        return None

    FORECAST_STATE_PATH.write_text(json.dumps(current), encoding="utf-8")
    _git_commit_forecast_state()
    if baseline is None:
        return None  # nothing to compare against yet -- just established

    table = _render_forecast_table(fc)
    return f"⚠️ Bond 10Y Forecast เปลี่ยน ≥{FORECAST_ALERT_THRESHOLD:.2f}pp (TradingEconomics)\n<pre>{table}</pre>"


def send_telegram(text: str) -> bool:
    global _AUTO_CHAT_ID
    chat_id = _CONFIGURED_CHAT_ID or _AUTO_CHAT_ID
    if not chat_id or "PASTE_YOUR" in TELEGRAM_BOT_TOKEN:
        print("[telegram] ERROR: token/chat_id not configured", file=sys.stderr)
        print(f"[telegram] TELEGRAM_BOT_TOKEN exists: {bool(TELEGRAM_BOT_TOKEN and 'PASTE_YOUR' not in TELEGRAM_BOT_TOKEN)}")
        print(f"[telegram] TELEGRAM_CHAT_ID configured: {bool(_CONFIGURED_CHAT_ID)}")
        print(f"[telegram] auto-detected chat_id: {bool(_AUTO_CHAT_ID)}")
        print("[telegram] printing message instead:\n")
        print(text)
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        payload = {"chat_id": str(chat_id), "text": text}
        # only use HTML mode if message contains actual HTML tags (for <pre> forecast table)
        if "<pre>" in text:
            payload["parse_mode"] = "HTML"
        resp = requests.post(url, json=payload, timeout=30)
        resp.raise_for_status()
        if not resp.json().get("ok"):
            print("[telegram] API did not confirm delivery", file=sys.stderr)
            return False
        print("[telegram] sent OK")
        return True
    except Exception as e:
        print(f"[telegram] send FAILED to chat_id={chat_id}: {e}", file=sys.stderr)
        if isinstance(e, requests.exceptions.HTTPError) and e.response is not None:
            print(f"[telegram] response body: {e.response.text}", file=sys.stderr)
        return False


def record_macro_delivery(status: str, reason: str) -> None:
    """Make skipped runs and delivery failures visible in the Actions summary."""
    timestamp = format_th_timestamp()
    print(f"[delivery] {status} {timestamp} (TH) — {reason}", flush=True)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        try:
            with Path(summary_path).open("a", encoding="utf-8") as summary:
                summary.write(f"### Macro Telegram delivery\n\n{status} — {timestamp} (TH)\n\n{reason}\n")
        except OSError:
            print("[delivery] could not write Actions summary", file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        if status == "SKIPPED":
            print(f"::warning title=Macro summary not sent::{reason}", flush=True)
        elif status == "FAILED":
            print(f"::error title=Macro summary delivery failed::{reason}", flush=True)


def job() -> bool | None:
    now = datetime.now(ZoneInfo(TIMEZONE))
    if not is_thai_bank_business_day(day_start(trading_day(now))):
        record_macro_delivery("SKIPPED", "Thai bank holiday/weekend; no message sent")
        return None
    if not is_expected_scheduled_macro_time():
        record_macro_delivery("SKIPPED", "Outside configured macro slot and late grace period; no message sent")
        return None
    print(f"\n=== fetching @ {datetime.now(ZoneInfo(TIMEZONE)):%Y-%m-%d %H:%M:%S} ===")
    data = fetch_all()
    market = fetch_market_data_json()
    delivered = send_telegram(format_message(data, market))
    record_macro_delivery(
        "SENT" if delivered else "FAILED",
        "Telegram confirmed delivery" if delivered else "Telegram did not confirm delivery",
    )
    return delivered


def format_usdz26_message(d: dict, market: dict | None) -> str:
    """USDZ26-focused macro summary (Dec 2026 futures)."""
    now = format_th_timestamp()
    score = fetch_thb_score()

    lines = [
        f"📊 Macro Summary (USDZ26) — {now} (TH)",
        format_intraday_macro_score(score),
        _line("USDTHB", d.get("USDTHB"), "💱 USD/THB"),
    ]

    # USDZ26 (Dec 2026) - focus
    cip_z = compute_cip_fair_fixed(d, market, 12)
    live_fut_z = fetch_tfex_usd_futures_dated("USDZ26")
    if live_fut_z and cip_z:
        arrow = f"{'🟢▲' if live_fut_z['pct'] >= 0 else '🔴▼'} {live_fut_z['pct']:+.2f}%"
        lines.append(f"USDZ26 จริง: {live_fut_z['price']:.2f} {arrow}")
        lines.append(f"Futures ยุติธรรม: {cip_z['fair']:.2f}")
        basis = live_fut_z["price"] - cip_z["fair"]
        verdict = "🔴 RICH" if basis > FUT_BASIS_THRESHOLD else ("🟢 CHEAP" if basis < -FUT_BASIS_THRESHOLD else "⚪ FAIR")
        lines.append(f"Basis: {basis:+z.2f} THB {verdict}")
    elif live_fut_z or cip_z:
        price_str = f"{live_fut_z['price']:.2f}" if live_fut_z else "N/A"
        fair_str = f"{cip_z['fair']:.2f}" if cip_z else "N/A"
        lines.append(f"USDZ26 จริง: {price_str}")
        lines.append(f"Futures ยุติธรรม: {fair_str}")
    else:
        lines.append("USDZ26 จริง: N/A ⚠️")
        lines.append("Futures ยุติธรรม: N/A ⚠️")

    lines.append(format_trend_line(market))
    lines += [
        _line("DXY", d.get("DXY"), "💵 DXY"),
        _line("GOLD", d.get("GOLD"), "🥇 Gold Futures (GC=F)"),
        _line("US10Y", d.get("US10Y"), "🇺🇸 US10Y"),
        _line("TH10Y", d.get("TH10Y"), "🇹🇭 TH10Y"),
        _line("BDI", d.get("BDI"), "🚢 BDI"),
        _line("USOIL", d.get("USOIL"), "🛢️ US Oil"),
    ]
    us, th = d.get("US10Y"), d.get("TH10Y")
    if us and th:
        spread = us["last"] - th["last"]
        lines.append(f"↔️ Spread US−TH: {spread:+.2f}% {'🔴 (outflow risk)' if spread > 2.0 else ''}")

    lines.append(format_trade_signal(score, market))

    catalyst = format_catalyst_line(fetch_calendar())
    if catalyst:
        lines.append(catalyst)

    lines.append("ดูสด: https://usd.deepsleep456.com/")
    return "\n".join(lines)


def job_usdz26():
    print(f"\n=== fetching USDZ26 @ {datetime.now(ZoneInfo(TIMEZONE)):%Y-%m-%d %H:%M:%S} ===")
    data = fetch_all()
    market = fetch_market_data_json()
    send_telegram(format_usdz26_message(data, market))


def job_stocks(*, dry_run=False):
    if not is_thai_bank_business_day():
        print(f"[scheduler] skipped stock digest {format_th_timestamp()} — Thai bank holiday/weekend")
        return False
    from stock_digest import run_digest
    return run_digest(send_telegram, dry_run=dry_run)


# ---------------------------------------------------------------------------
# 3) COMMAND HANDLERS (POLLING)
# ---------------------------------------------------------------------------
UPDATE_OFFSET_PATH = Path(__file__).with_name("telegram_update_offset.json")
_POLL_CONFLICT_TIMES: list[float] = []
POLL_CONFLICT_WINDOW_SECONDS = 120
POLL_CONFLICT_EXIT_CODE = 78


def get_last_update_offset() -> int:
    """Load last processed update_id to avoid re-processing messages."""
    if UPDATE_OFFSET_PATH.exists():
        try:
            data = json.loads(UPDATE_OFFSET_PATH.read_text(encoding="utf-8"))
            return data.get("offset", 0)
        except Exception:
            pass
    return 0


def save_last_update_offset(offset: int) -> None:
    """Persist the last update_id so we only fetch new messages."""
    try:
        UPDATE_OFFSET_PATH.write_text(json.dumps({"offset": offset}), encoding="utf-8")
    except Exception as e:
        print(f"[telegram] failed to save offset: {e}", file=sys.stderr)


def format_usd_futures() -> str:
    """Format real-time USDZ26 and USDH27 prices + fair values + score."""
    try:
        print("[usd cmd] fetching market data...", file=sys.stdout, flush=True)
        # Fetch data
        data = fetch_all()
        market = fetch_market_data_json()

        print(f"[usd cmd] fetched {len([v for v in data.values() if v])} assets, market={'ok' if market else 'failed'}", file=sys.stdout, flush=True)

        # Calculate score
        score = fetch_thb_score()

        lines = [
            f"📊 USD Futures — {format_th_timestamp()} (TH)",
            _line("USDTHB", data.get("USDTHB"), "💱 USD/THB"),
            *format_thb_score(score),
        ]

        # USDZ26 (Dec 2026) - current contract
        cip_z = compute_cip_fair_fixed(data, market, 12)
        live_fut_z = fetch_tfex_usd_futures_dated("USDZ26")

        if live_fut_z and cip_z:
            arrow = f"{'🟢▲' if live_fut_z['pct'] >= 0 else '🔴▼'}{live_fut_z['pct']:+.2f}%"
            lines.append(f"USDZ26 (Real/Fair): {live_fut_z['price']:.4f} / {cip_z['fair']:.4f} {arrow}")
        elif live_fut_z or cip_z:
            price_str = f"{live_fut_z['price']:.4f}" if live_fut_z else "N/A"
            fair_str = f"{cip_z['fair']:.4f}" if cip_z else "N/A"
            lines.append(f"USDZ26 (Real/Fair): {price_str} / {fair_str}")
        else:
            lines.append("USDZ26 (Real/Fair): N/A / N/A")

        # USDH27 (Mar 2027) - next contract
        cip_h = compute_cip_fair_fixed(data, market, 3)
        live_fut_h = fetch_tfex_usd_futures_dated("USDH27")

        if live_fut_h and cip_h:
            arrow = f"{'🟢▲' if live_fut_h['pct'] >= 0 else '🔴▼'}{live_fut_h['pct']:+.2f}%"
            lines.append(f"USDH27 (Real/Fair): {live_fut_h['price']:.4f} / {cip_h['fair']:.4f} {arrow}")
        elif live_fut_h or cip_h:
            price_str = f"{live_fut_h['price']:.4f}" if live_fut_h else "N/A"
            fair_str = f"{cip_h['fair']:.4f}" if cip_h else "N/A"
            lines.append(f"USDH27 (Real/Fair): {price_str} / {fair_str}")
        else:
            lines.append("USDH27 (Real/Fair): N/A / N/A")

        print("[usd cmd] formatted successfully, returning message", file=sys.stdout, flush=True)
        return "\n".join(lines)
    except Exception as e:
        print(f"[usd cmd] ERROR: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        import traceback
        traceback.print_exc(file=sys.stderr)
        return f"❌ Error fetching USD futures: {type(e).__name__}: {str(e)[:150]}"


def get_telegram_updates() -> list:
    """Poll Telegram for new messages using getUpdates."""
    global _POLL_CONFLICT_TIMES
    if "PASTE_YOUR" in TELEGRAM_BOT_TOKEN:
        return []
    
    offset = get_last_update_offset()
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
    try:
        resp = requests.get(url, params={"offset": offset, "timeout": 30}, timeout=35)
        resp.raise_for_status()
        result = resp.json().get("result", [])
        # A successful request can occur between conflicts when two pollers
        # alternate. Only time, not one successful poll, clears that history.
        now = time.monotonic()
        _POLL_CONFLICT_TIMES = [t for t in _POLL_CONFLICT_TIMES
                                if now - t < POLL_CONFLICT_WINDOW_SECONDS]
        return result
    except requests.HTTPError as e:
        response = e.response
        if response is not None and response.status_code == 409:
            now = time.monotonic()
            _POLL_CONFLICT_TIMES = [t for t in _POLL_CONFLICT_TIMES
                                    if now - t < POLL_CONFLICT_WINDOW_SECONDS]
            _POLL_CONFLICT_TIMES.append(now)
            try:
                payload = response.json()
                description = payload.get("description", "") if isinstance(payload, dict) else ""
            except ValueError:
                description = ""
            print(
                "[telegram] getUpdates conflict (409): "
                f"{description or 'another poller may be active'}",
                file=sys.stderr,
            )
            if len(_POLL_CONFLICT_TIMES) >= 3:
                print(
                    "[telegram] stopping receiver: 3 conflicts within 120s. "
                    "Keep only one receiver for this bot before restarting. "
                    "No Telegram notification sent; scheduled sends are separate.",
                    file=sys.stderr,
                )
                # SystemExit propagates through poll_commands' Exception handler.
                raise SystemExit(POLL_CONFLICT_EXIT_CODE)
        else:
            status = response.status_code if response is not None else "unknown"
            print(f"[telegram] getUpdates failed: HTTPError (status {status})", file=sys.stderr)
        return []
    except requests.RequestException as e:
        print(f"[telegram] getUpdates failed: {type(e).__name__}", file=sys.stderr)
        return []


def check_telegram() -> bool:
    """Diagnose the configured bot without sending or acknowledging messages.

    Run only while the normal poller is stopped; the workflow uses the same
    concurrency group to enforce this. Never print credentials or messages.
    """
    if not TELEGRAM_BOT_TOKEN or "PASTE_YOUR" in TELEGRAM_BOT_TOKEN:
        print("[check] TELEGRAM_BOT_TOKEN is not configured", flush=True)
        return False
    base_url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}"
    try:
        response = requests.get(f"{base_url}/getMe", timeout=15)
        response.raise_for_status()
        identity = response.json()
        if not identity.get("ok"):
            print("[check] Telegram did not confirm bot identity", flush=True)
            return False
        bot = identity["result"]
        print(f"[check] bot: @{bot.get('username', '')} ({bot.get('first_name', '')})", flush=True)
        response = requests.get(f"{base_url}/getWebhookInfo", timeout=15)
        response.raise_for_status()
        webhook = response.json()
        if not webhook.get("ok"):
            return False
        if webhook["result"].get("url"):
            print("[check] webhook is enabled; polling cannot run alongside it", flush=True)
            return False
        print("[check] webhook disabled", flush=True)
        # Omitting offset avoids confirming/removing any pending messages.
        conflicts = 0
        for attempt in range(3):
            response = requests.get(
                f"{base_url}/getUpdates", params={"timeout": 10}, timeout=15
            )
            if response.status_code == 409:
                conflicts += 1
                print(f"[check] poll {attempt + 1}/3: HTTP 409, another receiver is active", flush=True)
            else:
                response.raise_for_status()
                if not response.json().get("ok"):
                    return False
                print(f"[check] poll {attempt + 1}/3: OK", flush=True)
            if attempt < 2:
                time.sleep(2)
        print(f"[check] result: {'CONFLICT' if conflicts else 'OK'}", flush=True)
        return conflicts == 0
    except requests.RequestException as error:
        status = error.response.status_code if error.response is not None else "network"
        print(f"[check] failed: {type(error).__name__} ({status})", flush=True)
        return False


def handle_command(chat_id: str, command: str) -> None:
    """Handle incoming Telegram commands."""
    try:
        print(f"[telegram] handling command: {command} from {chat_id}", file=sys.stdout, flush=True)
        if command in ("/u", "/usd"):
            print(f"[telegram] fetching USD futures data...", file=sys.stdout, flush=True)
            text = format_usd_futures()
            print(f"[telegram] formatted message, sending reply...", file=sys.stdout, flush=True)
            send_telegram_reply(chat_id, text)
        elif command in ["/start", "/help"]:
            help_text = "📌 Available commands:\n/u — Check USD/THB, USDZ26 & USDH27 prices, fair values & score\n/usd — Same as /u\n/help — Show this message"
            send_telegram_reply(chat_id, help_text)
        else:
            print(f"[telegram] unknown command: {command} from {chat_id}", file=sys.stdout, flush=True)
    except Exception as e:
        print(f"[telegram] handle_command error: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
        send_telegram_reply(chat_id, f"Error: {type(e).__name__}: {str(e)[:100]}")


def send_telegram_reply(chat_id: str, text: str) -> bool:
    """Send a reply to a specific chat_id."""
    print(f"[reply] attempting to send to {chat_id}...", file=sys.stdout, flush=True)
    if "PASTE_YOUR" in TELEGRAM_BOT_TOKEN:
        print(f"[reply] token not configured, printing instead:\n{text[:100]}...", file=sys.stdout, flush=True)
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        print("[reply] POST sendMessage", file=sys.stdout, flush=True)
        payload = {"chat_id": chat_id, "text": text}
        if "<pre>" in text:
            payload["parse_mode"] = "HTML"
        resp = requests.post(url, json=payload, timeout=30)
        print(f"[reply] status code: {resp.status_code}", file=sys.stdout, flush=True)
        resp.raise_for_status()
        print(f"[reply] ✓ sent to {chat_id} successfully", file=sys.stdout, flush=True)
        return True
    except Exception as e:
        print(f"[reply] ✗ FAILED: {type(e).__name__}", file=sys.stderr, flush=True)
        return False


def poll_commands() -> None:
    """Poll and process incoming Telegram messages/commands."""
    global _AUTO_CHAT_ID
    try:
        updates = get_telegram_updates()
        if not updates:
            print(f"[poll] no updates (offset: {get_last_update_offset()})", flush=True)
            return

        print(f"[poll] got {len(updates)} update(s)", flush=True)
        for update in updates:
            offset = update.get("update_id", 0)
            message = update.get("message", {})
            text = message.get("text", "").strip()
            chat_id = message.get("chat", {}).get("id")
            
            # Auto-detect chat ID from first message if not configured
            if chat_id and not _CONFIGURED_CHAT_ID and not _AUTO_CHAT_ID:
                print(f"[telegram] auto-detected chat_id: {chat_id}")
                save_auto_chat_id(chat_id)
                _AUTO_CHAT_ID = str(chat_id)
            
            if text and chat_id:
                print(f"[msg] received: '{text}' from chat_id: {chat_id}", flush=True)
                if text.startswith("/"):
                    print(f"[msg] command detected, handling...", flush=True)
                    handle_command(str(chat_id), text)
                else:
                    print(f"[msg] not a command, ignoring", flush=True)
            else:
                print(f"[telegram] no text or chat_id: text='{text}', chat_id={chat_id}")
            
            # Always save the offset, even if we didn't process a command
            if offset:
                save_last_update_offset(offset + 1)
    except Exception as e:
        print(f"[telegram] poll_commands error: {type(e).__name__}: {e}", file=sys.stderr)


# ---------------------------------------------------------------------------
# 4) SCHEDULER
# ---------------------------------------------------------------------------
def scheduled_macro_job(slot):
    # Register the union of policy times so a long-running local process can
    # switch policies without restarting. Retired slots never trigger a send.
    if due_context(datetime.now(ZoneInfo(TIMEZONE)))[1] == slot:
        return job()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--once", action="store_true", help="run one fetch+send now, then exit")
    parser.add_argument("--stocks", action="store_true", help="run Thai Stock Updates only")
    parser.add_argument("--dry-run", action="store_true", help="preview stocks without sending or saving state")
    parser.add_argument("--telegram-check", action="store_true", help="diagnose Telegram while the normal poller is stopped")
    parser.add_argument("--poll-only", action="store_true", help="receive commands without running scheduled sends")
    args = parser.parse_args()

    if args.telegram_check:
        raise SystemExit(0 if check_telegram() else 1)
    if args.stocks:
        job_stocks(dry_run=args.dry_run)
        return
    if args.dry_run:
        parser.error("--dry-run requires --stocks")

    if args.once:
        if job() is False:
            raise SystemExit(1)
        return

    if not args.poll_only:
        for t in sorted(ALL_SLOTS):
            schedule.every().day.at(t, TIMEZONE).do(scheduled_macro_job, t)
    # GitHub has a dedicated daily stock workflow with persistent dedup state.
    # Local installations use the same two stock rounds as GitHub.
    if not args.poll_only and os.environ.get("GITHUB_ACTIONS") != "true":
        for stock_time in ("09:00", "14:00"):
            schedule.every().day.at(stock_time, TIMEZONE).do(job_stocks)
    print("Command receiver only" if args.poll_only else f"scheduled daily at {', '.join(SEND_TIMES)} ({TIMEZONE})")
    print(f"  — USD macro summary (USDZ26 + USDH27)")
    print("  — Thai Stock Updates: material disclosures, daily 09:00 / 14:00 TH")
    print(f"  — polling for /u and /usd commands")
    print(f"  — Ctrl+C to stop")

    print("[bot] starting polling loop — waiting for /u and /usd commands...", flush=True)
    while True:
        schedule.run_pending()
        poll_commands()
        time.sleep(5)  # poll every 5 seconds for commands


if __name__ == "__main__":
    main()
