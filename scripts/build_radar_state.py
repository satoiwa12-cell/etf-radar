#!/usr/bin/env python3
"""Build data/radar_state.json from config/radar_symbols.json, Yahoo Finance, and NAV snapshots."""

from __future__ import annotations

import datetime as dt
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from fetch_nav_gap import resolve_nav_from_snapshot, resolve_nav_gap

ROOT = Path(__file__).resolve().parent.parent
SYMBOLS_PATH = ROOT / "config" / "radar_symbols.json"
NAV_FEEDS_PATH = ROOT / "data" / "nav_feeds.json"
NAV_SNAPSHOTS_PATH = ROOT / "data" / "nav_snapshots.json"
OUT_PATH = ROOT / "data" / "radar_state.json"

JST = dt.timezone(dt.timedelta(hours=9))
USER_AGENT = "Mozilla/5.0 (compatible; etf-radar-bot/1.0)"
YEAR_END_CLOSED = {
    "2025-12-31",
    "2026-01-01",
    "2026-01-02",
    "2026-12-31",
    "2027-01-01",
}


def _http_get_json(url: str, timeout: int = 12) -> dict[str, Any]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _load_json_if_exists(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _load_prev_watchlist_map(path: Path) -> dict[str, dict[str, Any]]:
    data = _load_json_if_exists(path, {})
    rows = data.get("watchlist")
    if not isinstance(rows, list):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("ticker"):
            out[str(row["ticker"]).strip().upper()] = row
    return out


def _should_inherit_flow_flags(enabled: bool, prev_row: dict[str, Any]) -> list[str]:
    if not enabled or not prev_row:
        return []
    flags = prev_row.get("flow_flags")
    if not isinstance(flags, list):
        return []
    return [str(f) for f in flags if isinstance(f, str)]


def _normalize_code_key(raw_code: Any) -> str:
    s = str(raw_code or "").strip().upper()
    if len(s) == 5 and s.endswith("0"):
        return s[:4]
    return s


def _fetch_jquants_name_map(tickers: list[str], timeout: int = 10) -> dict[str, str]:
    api_key = (os.environ.get("JQUANTS_API_KEY") or "").strip()
    if not api_key or not tickers:
        return {}
    wanted = {_normalize_code_key(t) for t in tickers if str(t).strip()}
    if not wanted:
        return {}

    url = "https://api.jquants.com/v2/equities/master"
    try:
        req = urllib.request.Request(url, headers={"x-api-key": api_key})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = payload.get("data") or payload.get("info") or []
        if not isinstance(rows, list):
            return {}
        out: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            raw_code = row.get("Code") or row.get("code") or row.get("LocalCode") or ""
            key = _normalize_code_key(raw_code)
            if key not in wanted:
                continue
            name = (
                row.get("CompanyName")
                or row.get("CoName")
                or row.get("Name")
                or row.get("CompanyNameEnglish")
                or ""
            )
            cleaned = str(name).strip()
            if cleaned:
                out[key] = cleaned
        return out
    except Exception:
        return {}


def _resolve_symbol_name(
    ticker: str,
    sym: dict[str, Any],
    raw_prev: dict[str, Any],
    jq_names: dict[str, str],
    yf_res: dict[str, Any],
) -> str:
    sym_name = str(sym.get("name") or "").strip()
    if sym_name and sym_name.upper() != ticker:
        return sym_name

    jq_name = str(jq_names.get(_normalize_code_key(ticker)) or "").strip()
    if jq_name:
        return jq_name

    yf_name = str(yf_res.get("meta_name") or "").strip()
    if yf_name:
        return yf_name

    prev_name = str(raw_prev.get("name") or "").strip()
    if prev_name and prev_name.upper() != ticker:
        return prev_name

    return ticker


def _resolve_calendar_context(today_jst: dt.date) -> dict[str, Any]:
    iso = today_jst.isoformat()
    source = "weekday_fallback"
    is_trading_day = today_jst.weekday() < 5

    if iso in YEAR_END_CLOSED:
        is_trading_day = False
        source = "year_end_table"

    holidays_obj = _load_json_if_exists(ROOT / "data" / "holidays_jp_v1.json", {})
    holiday_dates = set(holidays_obj.get("dates") or [])
    if is_trading_day and iso in holiday_dates:
        is_trading_day = False
        source = "holidays_jp_v1"

    cal_obj = _load_json_if_exists(ROOT / "data" / "jp_trading_calendar.json", {})
    days_map = cal_obj.get("days") if isinstance(cal_obj.get("days"), dict) else {}
    if iso in days_map and str(days_map[iso]) == "0":
        is_trading_day = False
        source = "jp_trading_calendar"

    jquants_key = (os.environ.get("JQUANTS_API_KEY") or "").strip()
    if jquants_key:
        try:
            url = f"https://api.jquants.com/v1/markets/trading_calendar?from={iso}&to={iso}"
            req = urllib.request.Request(url, headers={"x-api-key": jquants_key})
            with urllib.request.urlopen(req, timeout=8) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            cal = payload.get("trading_calendar") or []
            if cal:
                code = str(cal[0].get("HolidayDivision", "1"))
                is_trading_day = code == "1"
                source = "jquants_v1"
        except Exception:
            pass

    return {
        "as_of_date": iso,
        "is_trading_day": is_trading_day,
        "calendar_source": source,
    }


def _compute_atr(candles: list[dict[str, float]], period: int = 14) -> float | None:
    if len(candles) < period + 1:
        return None
    trs: list[float] = []
    for i in range(1, len(candles)):
        prev_close = candles[i - 1]["close"]
        high = candles[i]["high"]
        low = candles[i]["low"]
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        trs.append(tr)
    if len(trs) < period:
        return None
    return round(sum(trs[-period:]) / period, 4)


def _fetch_yahoo_metrics(yf_ticker: str) -> dict[str, Any]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(yf_ticker)}?range=3mo&interval=1d"
    try:
        data = _http_get_json(url, timeout=12)
        result = ((data.get("chart") or {}).get("result") or [None])[0]
        if not result:
            return {"ok": False, "error": "empty chart result", "meta_name": None}
        meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
        meta_name = str(meta.get("longName") or meta.get("shortName") or "").strip() or None

        timestamps = result.get("timestamp") or []
        quote = (((result.get("indicators") or {}).get("quote")) or [{}])[0]
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []

        candles: list[dict[str, float]] = []
        last_date = ""
        for ts, h, l, c in zip(timestamps, highs, lows, closes):
            if h is None or l is None or c is None:
                continue
            candles.append({"high": float(h), "low": float(l), "close": float(c)})
            last_date = dt.datetime.fromtimestamp(int(ts), tz=JST).date().isoformat()

        if not candles:
            return {"ok": False, "error": "no valid candles", "meta_name": meta_name}

        atr_recent = _compute_atr(candles, 14)
        atr_20d = _compute_atr(candles[-21:], 14) if len(candles) >= 22 else atr_recent
        last_close = round(candles[-1]["close"], 4)
        return {
            "ok": True,
            "observed_at": last_date,
            "last_close": last_close,
            "atr_recent": atr_recent,
            "atr_20d": atr_20d,
            "meta_name": meta_name,
        }
    except (urllib.error.URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError) as err:
        return {"ok": False, "error": str(err), "meta_name": None}


def _merge_nav_source(sym_cfg: dict[str, Any], feeds_obj: dict[str, Any]) -> dict[str, Any]:
    ticker = str(sym_cfg.get("ticker") or "").strip().upper()
    defaults = feeds_obj.get("defaults") if isinstance(feeds_obj.get("defaults"), dict) else {}
    feeds_map = feeds_obj.get("feeds") if isinstance(feeds_obj.get("feeds"), dict) else {}
    feed = feeds_map.get(ticker) if isinstance(feeds_map.get(ticker), dict) else {}
    sym_nav = sym_cfg.get("nav_source") if isinstance(sym_cfg.get("nav_source"), dict) else {}

    merged = dict(sym_cfg)
    if feed or sym_nav:
        merged_nav = {**defaults, **feed, **sym_nav}
        url = str(sym_nav.get("url") or feed.get("url") or "").strip()
        merged_nav["url"] = url
        if "enabled" not in sym_nav and "enabled" in feed:
            merged_nav["enabled"] = bool(feed["enabled"])
        merged["nav_source"] = merged_nav
    return merged


def main() -> None:
    now_jst = dt.datetime.now(JST)
    cal_ctx = _resolve_calendar_context(now_jst.date())

    symbols_cfg = _load_json_if_exists(SYMBOLS_PATH, {"symbols": []})
    raw_symbols = symbols_cfg.get("symbols") or []
    nav_feeds_obj = _load_json_if_exists(NAV_FEEDS_PATH, {})
    snapshots_obj = _load_json_if_exists(NAV_SNAPSHOTS_PATH, {"entries": {}})
    snapshot_entries = snapshots_obj.get("entries") if isinstance(snapshots_obj.get("entries"), dict) else {}

    prev_doc = _load_json_if_exists(OUT_PATH, {})
    prev_meta = prev_doc.get("meta") if isinstance(prev_doc.get("meta"), dict) else {}
    prev_active_tickers = {
        str(t).strip().upper()
        for t in (prev_meta.get("active_tickers") or [])
        if isinstance(t, str) and t.strip()
    }
    prev_map = _load_prev_watchlist_map(OUT_PATH)

    candidate_tickers = [
        str(sym.get("ticker") or "").strip().upper()
        for sym in raw_symbols
        if isinstance(sym, dict) and sym.get("ticker")
    ]
    jq_names = _fetch_jquants_name_map(candidate_tickers)

    watchlist: list[dict[str, Any]] = []
    active_tickers: list[str] = []
    disabled_count = 0
    nav_counts = {
        "ok": 0,
        "stale_nav": 0,
        "fallback_prev": 0,
        "error": 0,
        "missing": 0,
        "nav_only_no_close": 0,
    }

    for sym in raw_symbols:
        if not isinstance(sym, dict):
            continue
        ticker = str(sym.get("ticker") or "").strip().upper()
        if not ticker:
            continue
        enabled = sym.get("enabled", True) is not False
        if not enabled:
            disabled_count += 1
        yf_ticker = str(sym.get("yf") or f"{ticker}.T").strip()

        raw_prev = prev_map.get(ticker) or {}
        is_readded = bool(prev_active_tickers) and (ticker not in prev_active_tickers)
        prev_row = {} if is_readded else raw_prev

        yf_res = _fetch_yahoo_metrics(yf_ticker) if enabled else {"ok": False, "error": "disabled", "meta_name": None}
        last_close = yf_res.get("last_close") if yf_res.get("ok") else None

        snap_entry = snapshot_entries.get(ticker) if isinstance(snapshot_entries.get(ticker), dict) else None
        merged_cfg = _merge_nav_source(sym, nav_feeds_obj)
        if enabled and snap_entry:
            nav_res = resolve_nav_from_snapshot(
                merged_cfg,
                last_close,
                cal_ctx["as_of_date"],
                snap_entry,
                prev_row,
            )
        elif enabled:
            nav_res = resolve_nav_gap(merged_cfg, last_close, prev_row)
        else:
            nav_res = {
                "nav_value": None,
                "nav_as_of": None,
                "nav_gap_pct": None,
                "nav_source_status": "missing",
                "nav_stale_days": None,
            }

        status_key = str(nav_res.get("nav_source_status") or "missing")
        nav_counts[status_key] = nav_counts.get(status_key, 0) + 1

        resolved_name = _resolve_symbol_name(ticker, sym, raw_prev, jq_names, yf_res)

        row: dict[str, Any] = {
            "ticker": ticker,
            "yf": yf_ticker,
            "name": resolved_name,
            "role": sym.get("role") or raw_prev.get("role") or "sector_cycle",
            "leverage_type": sym.get("leverage_type") or raw_prev.get("leverage_type") or "spot_1x",
            "group": sym.get("group") or raw_prev.get("group") or "core_etf",
            "priority": sym.get("priority", raw_prev.get("priority", 50)),
            "disabled": not enabled,
            "observed_at": yf_res.get("observed_at") or (prev_row.get("observed_at") if enabled else None) or cal_ctx["as_of_date"],
            "last_close": last_close if last_close is not None else (prev_row.get("last_close") if enabled else None),
            "atr_recent": yf_res.get("atr_recent") if yf_res.get("ok") else (prev_row.get("atr_recent") if enabled else None),
            "atr_20d": yf_res.get("atr_20d") if yf_res.get("ok") else (prev_row.get("atr_20d") if enabled else None),
            "nav_value": nav_res.get("nav_value"),
            "nav_as_of": nav_res.get("nav_as_of"),
            "nav_gap_pct": nav_res.get("nav_gap_pct"),
            "nav_source_status": nav_res.get("nav_source_status"),
            "nav_stale_days": nav_res.get("nav_stale_days"),
            "nav_gap_threshold_pct": sym.get("nav_gap_threshold_pct", raw_prev.get("nav_gap_threshold_pct", 1.0)),
            "flow_flags": _should_inherit_flow_flags(enabled, prev_row),
            "source_status": "disabled" if not enabled else ("gh_actions_yahoo_chart" if yf_res.get("ok") else "yahoo_fallback_prev"),
        }
        if nav_res.get("nav_error"):
            row["nav_error"] = nav_res["nav_error"]
        watchlist.append(row)
        if enabled:
            active_tickers.append(ticker)

    state = {
        "schema_version": "1.0.0",
        "mode": "radar_alert_only",
        "meta": {
            "as_of_date": cal_ctx["as_of_date"],
            "is_trading_day": cal_ctx["is_trading_day"],
            "calendar_source": cal_ctx["calendar_source"],
            "source": "gh_actions_yahoo_chart",
            "active_tickers": active_tickers,
            "disabled_count": disabled_count,
            "nav_counts": nav_counts,
            "updated_at": now_jst.isoformat(),
        },
        "thresholds": {
            "atr_high_ratio": 1.5,
            "atr_elevated_ratio": 1.2,
            "stale_days_warn": 1,
        },
        "watchlist": watchlist,
        "evaluations": [],
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {OUT_PATH} ({len(watchlist)} symbols, disabled={disabled_count}, nav_counts={nav_counts})")


if __name__ == "__main__":
    main()
