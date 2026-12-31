#!/usr/bin/env python3
"""Fetch 1540-1543 ETF NAV snapshots from MUFG Gold into data/nav_snapshots.json."""

from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
SNAPSHOT_PATH = ROOT / "data" / "nav_snapshots.json"

JST = dt.timezone(dt.timedelta(hours=9))
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
    )
}
MAX_ABS_GAP_PCT = 15.0
MAX_GAP_DIFF_PCT = 0.05
DEFAULT_POLICY: dict[str, Any] = {
    "default_max_age_days": 3,
    "require_per_1_unit": True,
}

TARGET_ETFS: list[dict[str, str]] = [
    {"code": "1540", "name": "純金上場信託（現物国内保管型）", "source": "mufg_gold"},
    {"code": "1541", "name": "純プラチナ上場信託（現物国内保管型）", "source": "mufg_gold"},
    {"code": "1542", "name": "純銀上場信託（現物国内保管型）", "source": "mufg_gold"},
    {"code": "1543", "name": "純パラジウム上場信託（現物国内保管型）", "source": "mufg_gold"},
]


def _load_snapshot_doc(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "schema_version": "1.1.0",
            "policy": dict(DEFAULT_POLICY),
            "entries": {},
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {
            "schema_version": "1.1.0",
            "policy": dict(DEFAULT_POLICY),
            "entries": {},
        }

    schema_version = str(data.get("schema_version") or "1.1.0").strip()
    if schema_version == "1.0.0":
        schema_version = "1.1.0"

    raw_policy = data.get("policy")
    policy = dict(DEFAULT_POLICY)
    if isinstance(raw_policy, dict):
        policy.update(raw_policy)

    raw_entries = data.get("entries")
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

    return {
        "schema_version": schema_version,
        "policy": policy,
        "entries": entries,
    }


def _parse_mufg_gold_page() -> tuple[str | None, dict[str, dict[str, Any]]]:
    """三菱UFJ信託（金の果実）一覧から 1540〜1543 を一括抽出し、二重検証した辞書を返す。"""
    url = "https://kikinzoku.tr.mufg.jp/ja/index.html"
    res = requests.get(url, headers=HEADERS, timeout=15)
    res.raise_for_status()
    res.encoding = res.apparent_encoding
    soup = BeautifulSoup(res.text, "html.parser")

    full_text = soup.get_text(" ", strip=True)
    d_m = re.search(r"(\d{4})年(\d{1,2})月(\d{1,2})日", full_text)
    as_of = (
        f"{int(d_m.group(1)):04d}-{int(d_m.group(2)):02d}-{int(d_m.group(3)):02d}"
        if d_m
        else None
    )

    wanted_codes = {item["code"].upper() for item in TARGET_ETFS}
    parsed: dict[str, dict[str, Any]] = {}

    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        matched_code = next((c.strip().upper() for c in cells if c.strip().upper() in wanted_codes), None)
        if not matched_code:
            continue

        official_gap: float | None = None
        for c in cells:
            clean_pct = c.replace("＋", "+").replace("－", "-").replace("▲", "-")
            m_pct = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*%$", clean_pct)
            if m_pct:
                official_gap = float(m_pct.group(1))
                break

        # 1口あたりグラム数表記（例: 1口=0.93g）を除外し、価格候補を抽出
        prices: list[float] = []
        for c in cells:
            compact = c.replace(" ", "")
            if compact.upper() == matched_code:
                continue
            if "1口=" in compact or "g)" in compact or "%" in compact:
                continue
            if compact.startswith(("+", "-", "＋", "－", "▲")):
                continue
            clean_num = compact.replace(",", "").replace("円", "")
            if re.match(r"^\d+(?:\.\d+)?$", clean_num):
                val = float(clean_num)
                if val > 0:
                    prices.append(val)

        if len(prices) < 2 or official_gap is None or as_of is None:
            print(f"[{matched_code}] 要素不足のためスキップ: prices={prices}, gap={official_gap}, as_of={as_of}")
            continue

        market_p, nav_p = prices[0], prices[1]
        if nav_p <= 0:
            print(f"[{matched_code}] NAV不正のためスキップ: nav={nav_p}")
            continue

        calc_gap = round((market_p - nav_p) / nav_p * 100, 2)
        if abs(calc_gap - official_gap) <= MAX_GAP_DIFF_PCT and abs(official_gap) <= MAX_ABS_GAP_PCT:
            parsed[matched_code] = {
                "code": matched_code,
                "as_of": as_of,
                "nav": nav_p,
                "nav_value": nav_p,
                "market_price": market_p,
                "nav_gap_pct": official_gap,
                "source": "mufg_gold",
                "per_1_unit": True,
            }
        else:
            print(
                f"[{matched_code}] 二重検証不一致のため破棄: "
                f"calc={calc_gap}%, official={official_gap}%, prices={prices}"
            )

    return as_of, parsed


def main() -> None:
    doc = _load_snapshot_doc(SNAPSHOT_PATH)
    entries: dict[str, dict[str, Any]] = doc["entries"]
    updated_count = 0

    try:
        _, parsed_map = _parse_mufg_gold_page()
    except Exception as err:
        print(f"[mufg_gold] 一括取得エラー（既存温存）: {err}")
        return

    for item in TARGET_ETFS:
        code = item["code"].upper()
        rec = parsed_map.get(code)
        if rec:
            prev = entries.get(code) or {}
            merged = {**prev, **rec, "name": item["name"]}
            if "max_age_days" not in merged:
                merged["max_age_days"] = doc["policy"].get("default_max_age_days", 3)
            merged["updated_at"] = dt.datetime.now(JST).isoformat()
            entries[code] = merged
            updated_count += 1
            print(f"[{code}] 更新成功: {rec}")
        else:
            print(f"[{code}] 未取得・異常値のため既存データを温存")

    if updated_count == 0:
        print("有効な更新データが0件のため、既存ファイルを変更せず終了します。")
        return

    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": doc["schema_version"],
        "policy": doc["policy"],
        "updated_at": dt.datetime.now(JST).isoformat(),
        "entries": entries,
    }
    SNAPSHOT_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"完了: {updated_count}銘柄を更新し {SNAPSHOT_PATH} に保存しました。")


if __name__ == "__main__":
    main()
