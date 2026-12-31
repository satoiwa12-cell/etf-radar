#!/usr/bin/env python3
"""Fetch ETF NAV snapshots from minkabu and MUFG Gold into data/nav_snapshots.json."""

from __future__ import annotations

import datetime as dt
import json
import re
import time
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

TARGET_ETFS: list[dict[str, str]] = [
    {"code": "1489", "name": "NEXT FUNDS 日経平均高配当株50指数連動型上場投信", "source": "minkabu"},
    {"code": "1615", "name": "NEXT FUNDS 東証銀行業株価指数連動型上場投信", "source": "minkabu"},
    {"code": "200A", "name": "NEXT FUNDS 日経半導体株指数連動型上場投信", "source": "minkabu"},
    {"code": "1540", "name": "純金上場信託（現物国内保管型）", "source": "mufg_gold"},
]


def _load_existing_entries(path: Path) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}

    raw_entries = data.get("entries")
    out: dict[str, dict[str, Any]] = {}
    if isinstance(raw_entries, dict):
        for k, v in raw_entries.items():
            if isinstance(v, dict):
                code = str(v.get("code") or k).strip().upper()
                if code:
                    out[code] = dict(v)
    elif isinstance(raw_entries, list):
        for v in raw_entries:
            if isinstance(v, dict):
                code = str(v.get("code") or v.get("ticker") or "").strip().upper()
                if code:
                    out[code] = dict(v)
    return out


def fetch_from_minkabu(code: str) -> dict[str, Any] | None:
    url = f"https://minkabu.jp/stock/{code}"
    res = requests.get(url, headers=HEADERS, timeout=15)
    res.raise_for_status()
    soup = BeautifulSoup(res.text, "html.parser")

    as_of: str | None = None
    nav_val: float | None = None
    gap_pct: float | None = None

    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["th", "td"])]
        if len(cells) < 2:
            continue
        label, val = cells[0], cells[1]
        if "基準価額" in label:
            d_m = re.search(r"(\d{4})\.(\d{1,2})\.(\d{1,2})", label)
            if d_m:
                as_of = f"{int(d_m.group(1)):04d}-{int(d_m.group(2)):02d}-{int(d_m.group(3)):02d}"
            p_m = re.search(r"([\d,]+(?:\.\d+)?)", val)
            if p_m:
                nav_val = float(p_m.group(1).replace(",", ""))
        elif "乖離率" in label:
            g_m = re.search(r"([+-]?\d+(?:\.\d+)?)\s*%", val)
            if g_m:
                gap_pct = float(g_m.group(1))

    if nav_val is None or nav_val <= 0 or as_of is None:
        return None
    if gap_pct is not None and abs(gap_pct) > MAX_ABS_GAP_PCT:
        print(f"[{code}] 異常値キャップ超過のため破棄: gap={gap_pct}%")
        return None

    return {
        "code": code,
        "as_of": as_of,
        "nav": nav_val,
        "nav_gap_pct": gap_pct,
        "source": "minkabu",
    }


def fetch_from_mufg_gold(code: str) -> dict[str, Any] | None:
    host = "https://kikinzoku.tr.mufg.jp"
    url = f"{host}/ja/index.html"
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

    for tr in soup.find_all("tr"):
        cells = [c.get_text(strip=True) for c in tr.find_all(["td", "th"])]
        if not (cells and any(code == c for c in cells)):
            continue

        official_gap: float | None = None
        for c in cells:
            clean_pct = c.replace("＋", "+").replace("－", "-").replace("▲", "-")
            m_pct = re.match(r"^([+-]?\d+(?:\.\d+)?)\s*%$", clean_pct)
            if m_pct:
                official_gap = float(m_pct.group(1))
                break

        prices: list[float] = []
        for c in cells:
            if c == code or c.startswith(("+", "-", "＋", "－", "▲")) or "%" in c:
                continue
            clean_num = c.replace(",", "").replace("円", "")
            if re.match(r"^\d+(?:\.\d+)?$", clean_num):
                val = float(clean_num)
                if val > 3000:
                    prices.append(val)

        if len(prices) >= 2 and official_gap is not None and as_of is not None:
            market_p, nav_p = prices[0], prices[1]
            if nav_p <= 0:
                continue
            calc_gap = round((market_p - nav_p) / nav_p * 100, 2)
            if abs(calc_gap - official_gap) <= 0.05 and abs(official_gap) <= MAX_ABS_GAP_PCT:
                return {
                    "code": code,
                    "as_of": as_of,
                    "nav": nav_p,
                    "market_price": market_p,
                    "nav_gap_pct": official_gap,
                    "source": "mufg_gold",
                }
            print(
                f"[{code}] 二重検証不一致のため破棄: "
                f"calc={calc_gap}%, official={official_gap}%, prices={prices}"
            )
            return None

    return None


def main() -> None:
    entries = _load_existing_entries(SNAPSHOT_PATH)
    updated_count = 0

    for item in TARGET_ETFS:
        code = item["code"].upper()
        try:
            rec = (
                fetch_from_minkabu(code)
                if item["source"] == "minkabu"
                else fetch_from_mufg_gold(code)
            )
            if rec:
                prev = entries.get(code) or {}
                entries[code] = {**prev, **rec, "name": item["name"]}
                updated_count += 1
                print(f"[{code}] 更新成功: {rec}")
            else:
                print(f"[{code}] 取得失敗・異常値のため既存データを温存")
        except Exception as err:
            print(f"[{code}] 通信エラー（既存温存）: {err}")
        time.sleep(2)

    if updated_count == 0:
        print("有効な更新データが0件のため、既存ファイルを変更せず終了します。")
        return

    SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": "1.0.0",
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

