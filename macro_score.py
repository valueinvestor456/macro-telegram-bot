"""Daily USD/THB macro score from the walk-forward model in the reference backtest."""
from __future__ import annotations

import math
from datetime import date, timedelta

import numpy as np
import pandas as pd
import requests
import yfinance as yf


TICKERS = {"USDTHB": "THB=X", "DXY": "DX-Y.NYB", "US10Y": "^TNX", "GOLD": "GC=F", "OIL": "BZ=F"}
FEATURES = ["DXY", "US10Y", "GOLD", "OIL"]
EXPECTED_SIGNS = np.array([-1.0, -1.0, 1.0, -1.0])
INITIAL_WEIGHTS = np.array([0.35, 0.25, 0.25, 0.15])
HISTORY_DAYS = 730 + 160
Z_WINDOW = 20
RIDGE_WINDOW = 90
TARGET_HORIZON = 5
TANH_K = 1.8
THRESHOLD = 25.0
SCORE_URL = "https://raw.githubusercontent.com/valueinvestor456/macro-telegram-bot/usd-daily-news/latest.json"


def fetch_market_history(as_of: date) -> pd.DataFrame:
    quotes = yf.download(
        list(TICKERS.values()), start=as_of - timedelta(days=HISTORY_DAYS), end=as_of,
        auto_adjust=True, progress=False, threads=False, timeout=8,
    )
    if quotes is None or quotes.empty or "Close" not in quotes:
        raise ValueError("Yahoo Finance returned no daily closes")
    close = quotes.loc[quotes.index.date < as_of, "Close"].reindex(columns=list(TICKERS.values())).sort_index()
    close = close.where(np.isfinite(close) & (close > 0))
    # Forward-fill exchange holidays as in the backtest, but reject stale feeds.
    for symbol in TICKERS.values():
        last = close[symbol].last_valid_index()
        if last is None or not 1 <= (as_of - last.date()).days <= 5:
            raise ValueError(f"No recent daily close for {symbol}")
    return close.rename(columns={symbol: name for name, symbol in TICKERS.items()}).ffill().dropna()


def latest_score(history: pd.DataFrame) -> float:
    """Fit only on returns whose five-session outcomes precede the scoring row."""
    values = history[FEATURES]
    window = values.rolling(Z_WINDOW)
    z_scores = ((values - window.mean()) / window.std().replace(0, np.nan)).to_numpy()
    returns = history["USDTHB"].pct_change(TARGET_HORIZON).shift(-TARGET_HORIZON).to_numpy()
    first_row = RIDGE_WINDOW + Z_WINDOW + TARGET_HORIZON
    if len(z_scores) <= first_row or not np.isfinite(z_scores[-1]).all():
        raise ValueError("Insufficient daily market history for Macro Score")

    weights = INITIAL_WEIGHTS.copy()
    penalty = 10.0 * np.eye(len(FEATURES))
    for i in range(first_row, len(z_scores)):
        end = i - TARGET_HORIZON
        x = z_scores[end - RIDGE_WINDOW:end]
        y = returns[end - RIDGE_WINDOW:end]
        valid = np.isfinite(x).all(axis=1) & np.isfinite(y)
        if valid.sum() < 30:
            continue
        # Centering gives Ridge(alpha=10) an unpenalized intercept.
        x, y = x[valid], y[valid]
        x = x - x.mean(axis=0)
        coefficients = np.linalg.solve(x.T @ x + penalty, x.T @ (y - y.mean()))
        aligned = np.maximum(0.0, -coefficients * EXPECTED_SIGNS)
        if aligned.sum() > 0:
            weights = 0.70 * weights + 0.30 * aligned / aligned.sum()
            weights /= weights.sum()

    return 100.0 * math.tanh(float(z_scores[-1] @ (weights * EXPECTED_SIGNS)) / TANH_K)


def score_snapshot(as_of: date) -> dict:
    history = fetch_market_history(as_of)
    score = round(latest_score(history), 2) or 0.0
    if score == 0:
        direction = "เป็นกลาง"
    elif abs(score) < THRESHOLD:
        direction = f"เอนทาง{'บาทแข็ง' if score > 0 else 'บาทอ่อน'} · แรงยังไม่ชัด"
    else:
        direction = f"แรงกดดันให้{'บาทแข็ง' if score > 0 else 'บาทอ่อน'}"
    return {"schema": 1, "as_of": as_of.isoformat(), "data_through": history.index[-1].date().isoformat(),
            "score": score, "direction": direction}


def fetch_daily_macro_score(as_of: date) -> float | None:
    try:
        response = requests.get(SCORE_URL, timeout=(3, 5))
        response.raise_for_status()
        report = response.json()["macro_score"]
        score = report["score"]
        close_date = date.fromisoformat(report["data_through"])
        published = date.fromisoformat(report["as_of"])
        if (report["schema"] != 1 or type(score) not in (int, float) or not -100 <= score <= 100
                or not 0 <= (as_of - published).days <= 5 or not 1 <= (as_of - close_date).days <= 5
                or close_date >= published):
            raise ValueError("Invalid or stale Macro Score")
    except (requests.RequestException, KeyError, TypeError, ValueError):
        return None
    return score


def format_daily_macro_score(score: float | None) -> str:
    label = "🌐 Macro Score"
    if score is None:
        return f"{label}: N/A · รอข้อมูลรายวัน"
    direction = "บาทแข็ง" if score > 0 else "บาทอ่อน"
    if score == 0:
        direction = "เป็นกลาง"
    elif abs(score) < THRESHOLD:
        direction = f"เอนทาง{direction}"
    return f"{label}: {score:+.2f} · {direction} (5 วันทำการ)"
