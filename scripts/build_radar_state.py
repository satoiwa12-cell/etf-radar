#!/usr/bin/env python3
"""Build data/radar_state.json from config/radar_symbols.json and Yahoo Finance Chart API."""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

JST = timezone(timedelta(hours=9))
ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config" / "radar_symbols.json"
OUTPUT_PATH = ROOT_DIR / "data" / "radar_state.json"
CAL_CACHE_PATH = ROOT_DIR / "data" / "jp_trading_calendar.json"

JQUANTS_CALENDAR_URL = "https://api.jquants.com/v2/markets/calendar"
HOLIDAYS_JP_URL = "https://holidays-jp.github.io/api/v1/date.json"

VALID_ROLES = {
    "index_bull",
    "index_bear",
    "hedge_commodity",
    "defensive",
    "real_estate",
    "sector_cycle",
}
ROLE_ALIASES = {
    "hedge": "hedge_commodity",
    "commodity": "hedge_commodity",
    "gold": "hedge_commodity",
    "bull": "index_bull",
    "bear": "index_bear",
    "reit": "real_estate",
}
VALID_LEVERAGE_TYPES = {"spot_1x", "leveraged_2x", "inverse_2x"}

USER_AGENT = "Mozilla/5.0 (compatible; etf-radar-bot/1.0)"
MAX_RETRIES = 3
RETRY_BACKOFF_SEC = 2.0
REQUEST_TIMEOUT_SEC = 15


def normalize_role(raw_role: str | None, default_role: str = "sector_cycle") -> str:
    raw = str(raw_role or "").strip()
    if raw in VALID_ROLES:
        return raw
    return ROLE_ALIASES.get(raw.lower(), default_role)


def normalize_leverage_type(item: dict[str, Any], default_lev: str = "spot_1x") -> str:
    for key in ("leverage_type", "instrument_type"):
        val = str(item.get(key) or "").strip()
        if val in VALID_LEVERAGE_TYPES:
            return val
    return default_lev


def load_calendar_cache(path: Path) -> dict[str, int]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        days = data.get("days") or {}
        return {
            str(k): int(v)
            for k, v in days.items()
            if isinstance(v, (int, float, str)) and str(v).lstrip("-").isdigit()
        }
    except Exception:
        return {}


def save_calendar_cache(path: Path, days: dict[str, int], source: str, from_str: str, to_str: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0.0",
        "source": source,
        "range": {"from": from_str, "to": to_str},
        "updated_at": datetime.now(tz=JST).isoformat(timespec="seconds"),
        "days": dict(sorted(days.items())),
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def fetch_jquants_calendar(api_key: str, from_date: date, to_date: date) -> dict[str, int]:
    params = urllib.parse.urlencode({"from": from_date.isoformat(), "to": to_date.isoformat()})
    url = f"{JQUANTS_CALENDAR_URL}?{params}"
    req = urllib.request.Request(
        url,
        headers={
            "x-api-key": api_key,
            "User-Agent": USER_AGENT,
        },
    )

    last_err: Exception | None = None
    data: dict[str, Any] | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
                if resp.status != 200:
                    body = resp.read().decode("utf-8", errors="replace")[:300]
                    raise RuntimeError(f"HTTP {resp.status} | body={body}")
                data = json.loads(resp.read().decode("utf-8"))
            break
        except urllib.error.HTTPError as err:
            body = ""
            try:
                body = err.read().decode("utf-8", errors="replace")[:300]
            except Exception:
                pass
            last_err = RuntimeError(f"HTTP {err.code}: {err.reason} | body={body}")
            if err.code == 400:
                break
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SEC * attempt)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, RuntimeError) as err:
            last_err = err
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SEC * attempt)

    if data is None:
        raise RuntimeError(f"J-Quants calendar fetch failed: {last_err}")

    rows = data.get("calendar") or data.get("data") or []
    if not isinstance(rows, list):
        raise RuntimeError("Unexpected J-Quants calendar response shape")

    days: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        dt_str = str(row.get("Date") or row.get("date") or "").strip()
        if len(dt_str) == 8 and dt_str.isdigit():
            dt_str = f"{dt_str[:4]}-{dt_str[4:6]}-{dt_str[6:8]}"
        hol_raw = row.get("HolidayDivision")
        if hol_raw is None:
            hol_raw = row.get("hol_div")
        if hol_raw is None:
            hol_raw = row.get("HolDiv")
        if not dt_str:
            continue
        try:
            days[dt_str] = int(hol_raw)
        except (TypeError, ValueError):
            continue

    if not days:
        raise RuntimeError("Empty J-Quants calendar rows")
    return days


def build_tse_year_end_holidays(start_year: int, end_year: int) -> dict[str, int]:
    """TSE year-end/new-year closures outside national holidays (Dec 31, Jan 2, Jan 3)."""
    days: dict[str, int] = {}
    for y in range(start_year, end_year + 1):
        for dt_str in (f"{y}-12-31", f"{y + 1}-01-02", f"{y + 1}-01-03"):
            days[dt_str] = 0
    return days


def fetch_holidays_jp(from_date: date, to_date: date) -> dict[str, int]:
    req = urllib.request.Request(HOLIDAYS_JP_URL, headers={"User-Agent": USER_AGENT})
    last_err: Exception | None = None
    payload: dict[str, Any] | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status}")
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, RuntimeError) as err:
            last_err = err
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SEC * attempt)

    if not isinstance(payload, dict) or not payload:
        raise RuntimeError(f"Holidays JP fetch failed: {last_err}")

    days: dict[str, int] = {}
    for dt_str in payload.keys():
        key = str(dt_str).strip()
        if len(key) == 10:
            days[key] = 0

    days.update(build_tse_year_end_holidays(from_date.year - 1, to_date.year + 1))
    return days


def resolve_trading_calendar(reference_date: date) -> tuple[dict[str, int], str]:
    cached = load_calendar_cache(CAL_CACHE_PATH)
    from_d = reference_date - timedelta(days=30)
    to_d = reference_date + timedelta(days=120)

    api_key = (os.environ.get("JQUANTS_API_KEY") or "").strip()
    if api_key:
        try:
            fetched = fetch_jquants_calendar(api_key, from_d, to_d)
            merged = dict(cached)
            merged.update(fetched)
            save_calendar_cache(CAL_CACHE_PATH, merged, "jquants_v2_markets_calendar", from_d.isoformat(), to_d.isoformat())
            return merged, "jquants_v2_markets_calendar"
        except Exception as err:
            print(f"[WARN] J-Quants calendar skipped/fallback: {err}", file=sys.stderr)

    try:
        holidays = fetch_holidays_jp(from_d, to_d)
        merged = dict(holidays)
        merged.update(cached)
        save_calendar_cache(CAL_CACHE_PATH, merged, "holidays_jp_v1", from_d.isoformat(), to_d.isoformat())
        return merged, "holidays_jp_v1"
    except Exception as err:
        print(f"[WARN] Holidays JP fallback: {err}", file=sys.stderr)
        if cached:
            return cached, "jp_calendar_cache_fallback"
        return build_tse_year_end_holidays(from_d.year - 1, to_d.year + 1), "weekday_only_v1"


def is_business_day(d: date, cal_days: dict[str, int]) -> bool:
    """0=non-trading/holiday, 1=trading day, 2=TSE half day. Fallback: Mon-Fri excluding mapped closures."""
    if d.weekday() >= 5:
        return False
    div = cal_days.get(d.isoformat())
    if div is not None:
        return div in (1, 2)
    return True


def count_business_days_between(earlier_str: str | None, later_str: str, cal_days: dict[str, int]) -> int | None:
    if not earlier_str:
        return None
    try:
        earlier = date.fromisoformat(earlier_str)
        later = date.fromisoformat(later_str)
    except ValueError:
        return None
    if earlier >= later:
        return 0
    days = 0
    cur = earlier + timedelta(days=1)
    while cur <= later:
        if is_business_day(cur, cal_days):
            days += 1
        cur += timedelta(days=1)
    return days


def fetch_yahoo_chart(yf_symbol: str) -> tuple[list[dict[str, float]], str]:
    encoded = urllib.parse.quote(yf_symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}?range=3mo&interval=1d"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})

    last_err: Exception | None = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT_SEC) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"HTTP {resp.status} for {yf_symbol}")
                data = json.loads(resp.read().decode("utf-8"))
            break
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, json.JSONDecodeError, RuntimeError) as err:
            last_err = err
            if attempt < MAX_RETRIES:
                time.sleep(RETRY_BACKOFF_SEC * attempt)
    else:
        raise RuntimeError(f"Failed after {MAX_RETRIES} attempts for {yf_symbol}: {last_err}")

    result = (data.get("chart") or {}).get("result") or []
    if not result:
        raise RuntimeError(f"Empty chart result for {yf_symbol}")

    node = result[0]
    timestamps = node.get("timestamp") or []
    quote = ((node.get("indicators") or {}).get("quote") or [{}])[0] or {}
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []

    candles: list[dict[str, float]] = []
    for i, ts in enumerate(timestamps):
        if i >= len(highs) or i >= len(lows) or i >= len(closes):
            continue
        h, l, c = highs[i], lows[i], closes[i]
        if isinstance(h, (int, float)) and isinstance(l, (int, float)) and isinstance(c, (int, float)):
            candles.append({"ts": float(ts), "high": float(h), "low": float(l), "close": float(c)})

    if len(candles) < 22:
        raise RuntimeError(f"Insufficient candles ({len(candles)}) for {yf_symbol}")

    last_dt = datetime.fromtimestamp(candles[-1]["ts"], tz=JST)
    return candles, last_dt.strftime("%Y-%m-%d")


def calc_atr_metrics(candles: list[dict[str, float]]) -> tuple[float, float, float | None]:
    trs: list[float] = []
    for i in range(1, len(candles)):
        cur = candles[i]
        prev_close = candles[i - 1]["close"]
        tr = max(
            cur["high"] - cur["low"],
            abs(cur["high"] - prev_close),
            abs(cur["low"] - prev_close),
        )
        trs.append(tr)

    atr5 = round(sum(trs[-5:]) / 5.0, 2)
    atr20 = round(sum(trs[-20:]) / 20.0, 2)
    atr_ratio = round(atr5 / atr20, 2) if atr20 > 0 else None
    return atr5, atr20, atr_ratio


def compute_regime_from_watchlist(watchlist: list[dict[str, Any]]) -> dict[str, Any]:
    ratios: list[float] = []
    for w in watchlist:
        r = w.get("atr_ratio")
        if isinstance(r, (int, float)):
            ratios.append(float(r))
            continue
        atr_r, atr_20 = w.get("atr_recent"), w.get("atr_20d")
        if isinstance(atr_r, (int, float)) and isinstance(atr_20, (int, float)) and atr_20 > 0:
            ratios.append(float(atr_r) / float(atr_20))

    if not ratios:
        return {
            "regime": "Range_Chop",
            "regime_source": "gh_actions_yahoo_chart_fallback",
            "avg_atr_ratio": None,
            "max_atr_ratio": None,
        }

    avg_val = sum(ratios) / len(ratios)
    max_val = max(ratios)

    if max_val >= 1.5 or avg_val >= 1.25:
        regime = "HighVol_Stress"
    elif avg_val <= 0.85 and max_val < 1.15:
        regime = "Trend_Calm"
    else:
        regime = "Range_Chop"

    return {
        "regime": regime,
        "regime_source": "gh_actions_yahoo_chart_atr_v1",
        "avg_atr_ratio": round(avg_val, 3),
        "max_atr_ratio": round(max_val, 3),
    }


def load_previous_by_ticker(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        rows = data.get("watchlist") or []
        return {str(r.get("ticker") or "").strip(): r for r in rows if r.get("ticker")}
    except Exception:
        return {}


def build_radar_state() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Config not found: {CONFIG_PATH}")

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    defaults = config.get("defaults") or {}
    symbols = [s for s in (config.get("symbols") or []) if s.get("enabled", defaults.get("enabled", True))]
    symbols.sort(key=lambda s: int(s.get("priority", defaults.get("priority", 50))))

    prev_map = load_previous_by_ticker(OUTPUT_PATH)
    watchlist: list[dict[str, Any]] = []
    errors: list[str] = []

    for sym in symbols:
        ticker = str(sym.get("ticker") or "").strip()
        if not ticker:
            continue
        yf_symbol = str(sym.get("yf") or f"{ticker}.T").strip()
        role = normalize_role(sym.get("role"), defaults.get("role", "sector_cycle"))
        lev_type = normalize_leverage_type(sym, defaults.get("leverage_type", "spot_1x"))
        nav_th = float(sym.get("nav_gap_threshold_pct", defaults.get("nav_gap_threshold_pct", 1.0)))
        group = str(sym.get("group") or defaults.get("group", "core_etf"))

        try:
            candles, observed_at = fetch_yahoo_chart(yf_symbol)
            atr5, atr20, atr_ratio = calc_atr_metrics(candles)
            watchlist.append(
                {
                    "ticker": ticker,
                    "name": sym.get("name") or ticker,
                    "role": role,
                    "leverage_type": lev_type,
                    "group": group,
                    "observed_at": observed_at,
                    "atr_recent": atr5,
                    "atr_20d": atr20,
                    "atr_ratio": atr_ratio,
                    "atr_basis": "true_range_sma5_sma20",
                    "nav_gap_pct": None,
                    "nav_gap_threshold_pct": nav_th,
                    "flow_flags": [],
                    "source_status": "ok",
                }
            )
        except Exception as err:
            err_msg = f"{ticker}: {err}"
            errors.append(err_msg)
            prev = prev_map.get(ticker)
            if prev:
                fallback_row = dict(prev)
                fallback_row.update(
                    {
                        "name": sym.get("name") or prev.get("name") or ticker,
                        "role": role,
                        "leverage_type": lev_type,
                        "group": group,
                        "nav_gap_threshold_pct": nav_th,
                        "source_status": "fallback_prev",
                        "error": str(err),
                    }
                )
                watchlist.append(fallback_row)
            else:
                watchlist.append(
                    {
                        "ticker": ticker,
                        "name": sym.get("name") or ticker,
                        "role": role,
                        "leverage_type": lev_type,
                        "group": group,
                        "observed_at": None,
                        "atr_recent": None,
                        "atr_20d": None,
                        "atr_ratio": None,
                        "nav_gap_pct": None,
                        "nav_gap_threshold_pct": nav_th,
                        "flow_flags": [],
                        "source_status": "error",
                        "error": str(err),
                    }
                )

    valid_dates = sorted(str(w["observed_at"]) for w in watchlist if w.get("observed_at"))
    as_of_date = valid_dates[-1] if valid_dates else datetime.now(tz=JST).strftime("%Y-%m-%d")
    ref_date = date.fromisoformat(as_of_date)

    cal_days, cal_source = resolve_trading_calendar(ref_date)

    for w in watchlist:
        w["stale_bdays"] = count_business_days_between(w.get("observed_at"), as_of_date, cal_days)

    regime_info = compute_regime_from_watchlist(watchlist)

    return {
        "schema_version": "1.0.0",
        "mode": "radar_alert_only",
        "meta": {
            "as_of_date": as_of_date,
            "source": "gh_actions_yahoo_chart",
            "generated_at": datetime.now(tz=JST).isoformat(timespec="seconds"),
            "regime": regime_info["regime"],
            "regime_source": regime_info["regime_source"],
            "regime_metrics": {
                "avg_atr_ratio": regime_info["avg_atr_ratio"],
                "max_atr_ratio": regime_info["max_atr_ratio"],
            },
            "stale_calendar": cal_source,
            "total_symbols": len(watchlist),
            "error_count": len(errors),
        },
        "thresholds": {
            "atr_high_ratio": 1.5,
            "atr_elevated_ratio": 1.2,
            "stale_days_warn": 1,
        },
        "watchlist": watchlist,
        "evaluations": [],
    }


def main() -> int:
    payload = build_radar_state()
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    meta = payload["meta"]
    print(
        f"Generated {OUTPUT_PATH} | as_of={meta['as_of_date']} | "
        f"regime={meta['regime']} | cal={meta['stale_calendar']} | "
        f"symbols={meta['total_symbols']} | errors={meta['error_count']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
