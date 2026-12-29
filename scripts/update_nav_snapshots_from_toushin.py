#!/usr/bin/env python3
"""Fetch NAV CSVs from toushin-lib and update data/nav_snapshots.json (detached lane)."""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ENDPOINT = "https://toushin-lib.fwg.ne.jp/FdsWeb/FDST030000/csv-file-download"
ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "nav_snapshots.json"
JST = dt.timezone(dt.timedelta(hours=9))

# Note: verify ISIN / assoc fund codes / unit divisors before enabling additional tickers.
# 1306 assoc is intentionally empty until confirmed; skipped while keeping any existing entry.
ETF_MASTER: dict[str, dict[str, Any]] = {
    "1306": {"isin": "JP3027630007", "assoc": "", "unit": 100, "max_age_days": 3},
    "1489": {"isin": "JP3047540001", "assoc": "01311142", "unit": 100, "max_age_days": 3},
    "1615": {"isin": "JP3046460003", "assoc": "01312063", "unit": 100, "max_age_days": 3},
    "200A": {"isin": "JP3050360008", "assoc": "01311243", "unit": 100, "max_age_days": 3},
}


def _decode_bytes(raw: bytes) -> tuple[str, str]:
    for enc in ("cp932", "utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("cp932", errors="replace"), "cp932(replace)"


def _parse_date(raw_date: str) -> dt.date | None:
    cleaned = (raw_date or "").strip().replace("/", "-")
    for fmt in ("%Y-%m-%d", "%Y年%m月%d日"):
        try:
            return dt.datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _parse_float(raw_val: str | None) -> float | None:
    if raw_val is None:
        return None
    s = str(raw_val).replace(",", "").replace("円", "").strip()
    if not s:
        return None
    try:
        val = float(s)
        return val if val > 0 else None
    except ValueError:
        return None


def _fetch_csv_with_retry(url: str, retries: int = 2, timeout: int = 15) -> tuple[str, str]:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; etf-nav-snapshot/1.0)",
        "Accept": "text/csv,text/plain,*/*",
    }
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                status = getattr(resp, "status", resp.getcode())
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                return _decode_bytes(resp.read())
        except (urllib.error.URLError, TimeoutError, RuntimeError, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {last_err}")


def _load_existing_snapshots(path: Path) -> dict[str, Any]:
    default_doc: dict[str, Any] = {
        "schema_version": "1.1.0",
        "policy": {"default_max_age_days": 3, "require_per_1_unit": True},
        "entries": {},
    }
    if not path.exists():
        return default_doc
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("root is not object")
        if not isinstance(parsed.get("entries"), dict):
            parsed["entries"] = {}
        return parsed
    except Exception as exc:
        backup = path.with_suffix(".json.corrupt.bak")
        try:
            backup.write_text(path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
        except Exception:
            pass
        print(f"[WARN] existing {path.name} invalid ({exc}); backed up and starting fresh")
        return default_doc


def fetch_latest_nav(ticker: str, cfg: dict[str, Any]) -> dict[str, Any] | None:
    isin = str(cfg.get("isin") or "").strip()
    assoc = str(cfg.get("assoc") or "").strip()
    unit = float(cfg.get("unit") or 1.0)
    if not isin or not assoc or unit <= 0:
        return None
    query = urllib.parse.urlencode({"isinCd": isin, "associFundCd": assoc})
    text, enc = _fetch_csv_with_retry(f"{ENDPOINT}?{query}")
    reader = csv.DictReader(io.StringIO(text))
    best_date: dt.date | None = None
    best_nav: float | None = None
    for row in reader:
        date_str = (row.get("年月日") or "").strip()
        nav_raw = row.get("基準価額(円)") or row.get("基準価額")
        d = _parse_date(date_str)
        nav_total = _parse_float(nav_raw)
        if d is None or nav_total is None:
            continue
        if best_date is None or d >= best_date:
            best_date = d
            best_nav = nav_total / unit
    if best_date is None or best_nav is None:
        raise ValueError(f"{ticker}: no valid data rows in CSV (encoding={enc})")
    return {
        "nav_value": round(best_nav, 4),
        "as_of": best_date.isoformat(),
        "source_type": "toushin_csv",
        "unit_basis": "per_1_unit",
        "max_age_days": int(cfg.get("max_age_days", 3)),
        "updated_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "notes": f"toushin-lib CSV ({enc}), divided by unit={unit:g}",
    }


def main() -> int:
    doc = _load_existing_snapshots(OUT_PATH)
    entries = doc.setdefault("entries", {})
    updated_count = 0

    for ticker, cfg in ETF_MASTER.items():
        if not str(cfg.get("assoc") or "").strip():
            print(f"[SKIP] {ticker}: assoc fund code not configured")
            continue
        try:
            entry = fetch_latest_nav(ticker, cfg)
            if entry:
                entries[ticker] = entry
                updated_count += 1
                print(f"[OK] {ticker}: nav={entry['nav_value']} as_of={entry['as_of']}")
        except Exception as exc:
            print(f"[WARN] {ticker}: {exc} (keep existing snapshot)")

    doc["updated_at"] = dt.datetime.now(JST).isoformat(timespec="seconds")
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[DONE] updated={updated_count} entries={len(entries)} path={OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

