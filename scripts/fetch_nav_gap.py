#!/usr/bin/env python3
"""Fetch ETF NAV / indicative NAV sources and compute nav_gap_pct safely."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import re
import urllib.error
import urllib.request
from typing import Any

USER_AGENT = "Mozilla/5.0 (compatible; etf-radar-bot/1.0)"
TIMEOUT_SEC = 12
DEFAULT_MAX_ABS_GAP_PCT = 25.0


def _extract_by_path(obj: Any, dot_path: str | None) -> Any:
    if not dot_path:
        return None
    cur = obj
    for part in str(dot_path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if f == f and abs(f) != float("inf") else None
    cleaned = re.sub(r"[,円\s%]", "", str(val))
    if not cleaned:
        return None
    try:
        f = float(cleaned)
        return f if f == f and abs(f) != float("inf") else None
    except ValueError:
        return None


def _parse_iso_date(raw: Any) -> dt.date | None:
    if not raw:
        return None
    s = str(raw).strip()[:10]
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        return None


def _http_get_text(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=TIMEOUT_SEC) as resp:
        if resp.status != 200:
            raise RuntimeError(f"HTTP {resp.status}")
        raw = resp.read()
    for enc in ("cp932", "utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _parse_nav_from_source(source_cfg: dict[str, Any]) -> tuple[float | None, str | None, dict[str, Any]]:
    src_type = str(source_cfg.get("type") or "json").strip().lower()
    url = str(source_cfg.get("url") or "").strip()
    if not url or src_type not in {"json", "csv", "regex"}:
        return None, None, {}

    text = _http_get_text(url)
    scale = _to_float(source_cfg.get("nav_scale"))
    if scale is None or scale <= 0:
        scale = 1.0

    if src_type == "json":
        payload = json.loads(text)
        nav_raw = _extract_by_path(payload, source_cfg.get("nav_path") or "nav")
        as_of = _extract_by_path(payload, source_cfg.get("as_of_path") or "as_of")
        nav = _to_float(nav_raw)
        diag = {"src_type": "json", "raw_nav": nav, "scale": scale}
        return (nav * scale if nav is not None else None), (str(as_of) if as_of else None), diag

    if src_type == "csv":
        reader = csv.DictReader(io.StringIO(text))
        nav_col = str(source_cfg.get("csv_nav_col") or "nav")
        date_col = str(source_cfg.get("csv_date_col") or "date")
        last_row: dict[str, str] | None = None
        for row in reader:
            last_row = row
        if not last_row:
            return None, None, {"src_type": "csv", "raw_nav": None, "scale": scale}
        nav = _to_float(last_row.get(nav_col))
        as_of = (last_row.get(date_col) or "").strip() or None
        diag = {"src_type": "csv", "raw_nav": nav, "scale": scale}
        return (nav * scale if nav is not None else None), as_of, diag

    pattern = str(source_cfg.get("regex") or "").strip()
    if not pattern:
        return None, None, {"src_type": "regex", "raw_nav": None, "scale": scale}
    m = re.search(pattern, text)
    if not m:
        return None, None, {"src_type": "regex", "raw_nav": None, "scale": scale}
    nav = _to_float(m.group(1))
    diag = {"src_type": "regex", "raw_nav": nav, "scale": scale}
    return (nav * scale if nav is not None else None), None, diag


def resolve_nav_from_snapshot(
    symbol_cfg: dict[str, Any],
    market_close: float | None,
    as_of_date: str,
    snapshot_entry: dict[str, Any] | None,
    prev_row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate NAV snapshot against market_close and as_of_date with stale_nav awareness."""
    prev_nav = _to_float((prev_row or {}).get("nav_value"))
    prev_as_of = (prev_row or {}).get("nav_as_of")
    prev_gap = _to_float((prev_row or {}).get("nav_gap_pct"))

    source_cfg = symbol_cfg.get("nav_source") if isinstance(symbol_cfg.get("nav_source"), dict) else {}
    allow_prev = bool(source_cfg.get("allow_prev_fallback", True))
    max_abs_gap = _to_float(source_cfg.get("max_abs_gap_pct"))
    if max_abs_gap is None or max_abs_gap <= 0:
        max_abs_gap = DEFAULT_MAX_ABS_GAP_PCT

    snap_nav = _to_float((snapshot_entry or {}).get("nav_value"))
    snap_as_of = (snapshot_entry or {}).get("as_of")
    max_age_days = int(_to_float((snapshot_entry or {}).get("max_age_days")) or 3)

    if snap_nav is None or snap_nav <= 0:
        if allow_prev and prev_gap is not None:
            return {
                "nav_value": prev_nav,
                "nav_as_of": prev_as_of,
                "nav_gap_pct": prev_gap,
                "nav_source_status": "fallback_prev",
                "nav_stale_days": None,
            }
        return {
            "nav_value": None,
            "nav_as_of": None,
            "nav_gap_pct": None,
            "nav_source_status": "missing",
            "nav_stale_days": None,
        }

    ref_d = _parse_iso_date(as_of_date)
    nav_d = _parse_iso_date(snap_as_of)
    age_days = (ref_d - nav_d).days if (ref_d and nav_d) else None
    is_older_than_ref = age_days is not None and age_days > 0
    is_expired = age_days is not None and age_days > max_age_days

    if market_close is None or market_close <= 0:
        return {
            "nav_value": round(snap_nav, 4),
            "nav_as_of": snap_as_of,
            "nav_gap_pct": prev_gap if allow_prev else None,
            "nav_source_status": "stale_nav" if is_older_than_ref else "nav_only_no_close",
            "nav_stale_days": age_days,
        }

    ratio = market_close / snap_nav
    if not (0.5 <= ratio <= 2.0):
        err = f"scale mismatch (close={market_close}, nav={snap_nav:.4f}, ratio={ratio:.4f})"
        if allow_prev and prev_gap is not None:
            return {
                "nav_value": prev_nav,
                "nav_as_of": prev_as_of,
                "nav_gap_pct": prev_gap,
                "nav_source_status": "fallback_prev",
                "nav_stale_days": age_days,
                "nav_error": err,
            }
        return {
            "nav_value": None,
            "nav_as_of": snap_as_of,
            "nav_gap_pct": None,
            "nav_source_status": "error",
            "nav_stale_days": age_days,
            "nav_error": err,
        }

    gap_pct = round((market_close - snap_nav) / snap_nav * 100.0, 2)
    if abs(gap_pct) > max_abs_gap:
        err = f"gap exceeds cap ({gap_pct:.2f}% > {max_abs_gap}%)"
        if allow_prev and prev_gap is not None:
            return {
                "nav_value": prev_nav,
                "nav_as_of": prev_as_of,
                "nav_gap_pct": prev_gap,
                "nav_source_status": "fallback_prev",
                "nav_stale_days": age_days,
                "nav_error": err,
            }
        return {
            "nav_value": None,
            "nav_as_of": snap_as_of,
            "nav_gap_pct": None,
            "nav_source_status": "error",
            "nav_stale_days": age_days,
            "nav_error": err,
        }

    if is_older_than_ref:
        use_gap = prev_gap if (is_expired and allow_prev and prev_gap is not None) else gap_pct
        out: dict[str, Any] = {
            "nav_value": round(snap_nav, 4),
            "nav_as_of": snap_as_of,
            "nav_gap_pct": use_gap,
            "nav_source_status": "stale_nav",
            "nav_stale_days": age_days,
        }
        if is_expired:
            out["nav_error"] = f"NAV snapshot older than max_age_days ({age_days}d > {max_age_days}d)"
        return out

    return {
        "nav_value": round(snap_nav, 4),
        "nav_as_of": snap_as_of,
        "nav_gap_pct": gap_pct,
        "nav_source_status": "ok",
        "nav_stale_days": 0 if age_days == 0 else age_days,
    }


def resolve_nav_gap(
    symbol_cfg: dict[str, Any],
    market_close: float | None,
    prev_row: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return nav_value, nav_as_of, nav_gap_pct, nav_source_status, and optional nav_error."""
    prev_nav = _to_float((prev_row or {}).get("nav_value"))
    prev_as_of = (prev_row or {}).get("nav_as_of")
    prev_gap = _to_float((prev_row or {}).get("nav_gap_pct"))

    source_cfg = symbol_cfg.get("nav_source")
    enabled = bool(
        isinstance(source_cfg, dict)
        and source_cfg.get("enabled", True)
        and str(source_cfg.get("url") or "").strip()
    )
    allow_prev = True if not isinstance(source_cfg, dict) else bool(source_cfg.get("allow_prev_fallback", True))
    max_abs_gap = _to_float((source_cfg or {}).get("max_abs_gap_pct")) if isinstance(source_cfg, dict) else None
    if max_abs_gap is None or max_abs_gap <= 0:
        max_abs_gap = DEFAULT_MAX_ABS_GAP_PCT

    if enabled:
        try:
            nav_val, nav_as_of, diag = _parse_nav_from_source(source_cfg)
            if nav_val is None or nav_val <= 0:
                raise ValueError(f"parsed NAV is missing or non-positive (diag={diag})")
            if market_close is None or market_close <= 0:
                return {
                    "nav_value": round(nav_val, 4),
                    "nav_as_of": nav_as_of,
                    "nav_gap_pct": prev_gap if allow_prev else None,
                    "nav_source_status": "nav_only_no_close",
                    "nav_stale_days": None,
                }
            ratio = market_close / nav_val
            if not (0.5 <= ratio <= 2.0):
                raise ValueError(
                    f"scale mismatch suspected (close={market_close}, nav={nav_val:.4f}, "
                    f"ratio={ratio:.4f}, raw_nav={diag.get('raw_nav')}, scale={diag.get('scale')})"
                )
            gap_pct = (market_close - nav_val) / nav_val * 100.0
            if abs(gap_pct) > max_abs_gap:
                raise ValueError(
                    f"gap exceeds sanity cap ({gap_pct:.2f}% > {max_abs_gap}%, "
                    f"close={market_close}, nav={nav_val:.4f}, ratio={ratio:.4f})"
                )
            return {
                "nav_value": round(nav_val, 4),
                "nav_as_of": nav_as_of,
                "nav_gap_pct": round(gap_pct, 2),
                "nav_source_status": "ok",
                "nav_stale_days": None,
            }
        except (urllib.error.URLError, TimeoutError, ValueError, KeyError, json.JSONDecodeError, RuntimeError) as err:
            if allow_prev and prev_gap is not None:
                return {
                    "nav_value": prev_nav,
                    "nav_as_of": prev_as_of,
                    "nav_gap_pct": prev_gap,
                    "nav_source_status": "fallback_prev",
                    "nav_stale_days": None,
                    "nav_error": str(err),
                }
            return {
                "nav_value": None,
                "nav_as_of": None,
                "nav_gap_pct": None,
                "nav_source_status": "error",
                "nav_stale_days": None,
                "nav_error": str(err),
            }

    if allow_prev and prev_gap is not None:
        return {
            "nav_value": prev_nav,
            "nav_as_of": prev_as_of,
            "nav_gap_pct": prev_gap,
            "nav_source_status": "fallback_prev",
            "nav_stale_days": None,
        }

    return {
        "nav_value": None,
        "nav_as_of": None,
        "nav_gap_pct": None,
        "nav_source_status": "missing",
        "nav_stale_days": None,
    }
