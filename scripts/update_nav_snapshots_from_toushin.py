#!/usr/bin/env python3
"""Fetch NAV CSVs from toushin-lib using session cookies + Referer and update data/nav_snapshots.json."""

from __future__ import annotations

import csv
import datetime as dt
import http.cookiejar
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BASE_URL = "https://toushin-lib.fwg.ne.jp/FdsWeb/FDST030000"
CSV_ENDPOINT = f"{BASE_URL}/csv-file-download"
ROOT = Path(__file__).resolve().parent.parent
OUT_PATH = ROOT / "data" / "nav_snapshots.json"
JST = dt.timezone(dt.timedelta(hours=9))

DEFAULT_POLICY: dict[str, Any] = {
    "default_max_age_days": 3,
    "require_per_1_unit": True,
}

# Verify each code against actual HTTP 200 CSV responses before enabling in bulk.
ETF_MASTER: dict[str, dict[str, Any]] = {
    "1306": {"isin": "JP3027630007", "assoc": "01312017", "unit": 100, "max_age_days": 3},
    "1489": {"isin": "JP3048390003", "assoc": "01314172", "unit": 100, "max_age_days": 3},
    "1615": {"isin": "JP3040170007", "assoc": "01315024", "unit": 100, "max_age_days": 3},
    "200A": {"isin": "JP3050420003", "assoc": "01311246", "unit": 100, "max_age_days": 3},
    "2644": {"isin": "JP3049360005", "assoc": "B5311219", "unit": 100, "max_age_days": 3},
    "2243": {"isin": "JP3049860004", "assoc": "B5311234", "unit": 100, "max_age_days": 3},
    "1357": {"isin": "JP3047780006", "assoc": "01313147", "unit": 100, "max_age_days": 3},
    "1570": {"isin": "JP3047460005", "assoc": "01315124", "unit": 100, "max_age_days": 3},
    "1343": {"isin": "JP3047010008", "assoc": "01314089", "unit": 100, "max_age_days": 3},
}

_ISIN_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{10}$")
_ASSOC_RE = re.compile(r"^[A-Z0-9]{8}$")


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


def _validate_master_cfg(ticker: str, cfg: dict[str, Any]) -> tuple[str, str, float, int] | None:
    isin = str(cfg.get("isin") or "").strip().upper()
    assoc = str(cfg.get("assoc") or "").strip().upper()
    try:
        unit = float(cfg.get("unit"))
    except (TypeError, ValueError):
        unit = 0.0
    try:
        max_age_days = int(cfg.get("max_age_days", DEFAULT_POLICY["default_max_age_days"]))
    except (TypeError, ValueError):
        max_age_days = int(DEFAULT_POLICY["default_max_age_days"])

    if not _ISIN_RE.match(isin):
        print(f"[SKIP] {ticker}: invalid isin '{isin}'")
        return None
    if not _ASSOC_RE.match(assoc):
        print(f"[SKIP] {ticker}: invalid assoc '{assoc}'")
        return None
    if unit <= 0:
        print(f"[SKIP] {ticker}: invalid unit '{unit}'")
        return None
    return isin, assoc, unit, max(1, max_age_days)


def _build_opener() -> urllib.request.OpenerDirector:
    cj = http.cookiejar.CookieJar()
    return urllib.request.build_opener(urllib.request.HTTPCookieProcessor(cj))


def _fetch_csv_with_session(
    opener: urllib.request.OpenerDirector,
    isin: str,
    assoc: str,
    retries: int = 2,
    timeout: int = 15,
) -> tuple[str, str]:
    query = urllib.parse.urlencode({"isinCd": isin, "associFundCd": assoc})
    detail_url = f"{BASE_URL}?{query}"
    csv_url = f"{CSV_ENDPOINT}?{query}"
    base_headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept-Language": "ja,en-US;q=0.9,en;q=0.8",
    }

    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            detail_req = urllib.request.Request(detail_url, headers=base_headers, method="GET")
            try:
                with opener.open(detail_req, timeout=timeout):
                    pass
            except Exception:
                pass

            csv_headers = {
                **base_headers,
                "Accept": "text/csv,text/plain,*/*",
                "Referer": detail_url,
            }
            csv_req = urllib.request.Request(csv_url, headers=csv_headers, method="GET")
            with opener.open(csv_req, timeout=timeout) as resp:
                status = getattr(resp, "status", resp.getcode())
                if status != 200:
                    raise RuntimeError(f"HTTP {status}")
                raw = resp.read()
                text, enc = _decode_bytes(raw)
                if "基準価額" not in text and "," not in text:
                    raise RuntimeError(f"unexpected response body (len={len(raw)})")
                return text, enc
        except (urllib.error.URLError, TimeoutError, RuntimeError, OSError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {last_err}")


def _normalize_schema_version(raw_version: Any) -> str:
    ver = str(raw_version or "1.1.0").strip()
    if ver in ("", "1.0.0"):
        return "1.1.0"
    return ver


def _load_existing_snapshots(path: Path) -> dict[str, Any]:
    default_doc: dict[str, Any] = {
        "schema_version": "1.1.0",
        "policy": dict(DEFAULT_POLICY),
        "entries": {},
    }
    if not path.exists():
        return default_doc
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("root is not object")

        policy = dict(DEFAULT_POLICY)
        if isinstance(parsed.get("policy"), dict):
            policy.update(parsed["policy"])

        raw_entries = parsed.get("entries")
        entries: dict[str, dict[str, Any]] = {}
        if isinstance(raw_entries, dict):
            for k, v in raw_entries.items():
                if isinstance(v, dict):
                    code = str(v.get("code") or k).strip().upper()
                    if code:
                        entries[code] = dict(v)
        elif isinstance(raw_entries, list):
            for v in raw_entries:
                if isinstance(v, dict):
                    code = str(v.get("code") or v.get("ticker") or "").strip().upper()
                    if code:
                        entries[code] = dict(v)

        parsed["schema_version"] = _normalize_schema_version(parsed.get("schema_version"))
        parsed["policy"] = policy
        parsed["entries"] = entries
        return parsed
    except Exception as exc:
        backup = path.with_suffix(".json.corrupt.bak")
        try:
            backup.write_text(path.read_text(encoding="utf-8", errors="replace"), encoding="utf-8")
        except Exception:
            pass
        print(f"[WARN] existing {path.name} invalid ({exc}); backed up and starting fresh")
        return default_doc


def fetch_latest_nav(
    opener: urllib.request.OpenerDirector,
    ticker: str,
    validated: tuple[str, str, float, int],
) -> dict[str, Any]:
    isin, assoc, unit, max_age_days = validated
    text, enc = _fetch_csv_with_session(opener, isin, assoc)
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
        "code": ticker,
        "nav_value": round(best_nav, 4),
        "as_of": best_date.isoformat(),
        "source_type": "toushin_csv",
        "unit_basis": "per_1_unit",
        "per_1_unit": True,
        "max_age_days": max_age_days,
        "updated_at": dt.datetime.now(JST).isoformat(timespec="seconds"),
        "notes": f"toushin-lib CSV ({enc}, session+referer), divided by unit={unit:g}",
    }


def main() -> int:
    doc = _load_existing_snapshots(OUT_PATH)
    entries: dict[str, dict[str, Any]] = doc["entries"]
    opener = _build_opener()
    updated_count = 0

    for raw_ticker, cfg in ETF_MASTER.items():
        ticker = str(raw_ticker).strip().upper()
        validated = _validate_master_cfg(ticker, cfg)
        if validated is None:
            continue
        try:
            entry = fetch_latest_nav(opener, ticker, validated)
            prev = entries.get(ticker) if isinstance(entries.get(ticker), dict) else {}
            merged = {**prev, **entry}
            entries[ticker] = merged
            updated_count += 1
            print(f"[OK] {ticker}: nav={entry['nav_value']} as_of={entry['as_of']}")
        except Exception as exc:
            print(f"[WARN] {ticker}: {exc} (keep existing snapshot)")

    if updated_count == 0:
        print("[INFO] no snapshots updated; keeping existing data/nav_snapshots.json untouched")
        return 0

    doc["schema_version"] = "1.1.0"
    doc["policy"] = {**DEFAULT_POLICY, **(doc.get("policy") or {})}
    doc["updated_at"] = dt.datetime.now(JST).isoformat(timespec="seconds")
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[DONE] updated={updated_count} entries={len(entries)} path={OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
