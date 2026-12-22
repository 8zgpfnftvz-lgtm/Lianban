#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build recent 1-5 board tracking data for main-board stocks priced <= 20."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import html
import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "tracking_data.json"
PAGE = "https://www.dabanke.com/index-{date}.html"
UA = "Tiantianban-PWA/1.0 (+https://www.dabanke.com/)"


def clean_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def request_text(url: str, timeout: int = 30) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json",
            "Accept-Language": "zh-CN,zh;q=0.9",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        charset = response.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, "replace")


def retry_text(url: str, attempts: int = 3) -> str:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            return request_text(url)
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {url}: {last_error}")


def is_main_board(symbol: str) -> bool:
    return symbol.startswith(("sh600", "sh601", "sh603", "sh605", "sz000", "sz001", "sz002", "sz003"))


def source_symbol(value: str) -> str:
    match = re.fullmatch(r"(\d{6})\.(SH|SZ|BJ)", value.strip(), re.I)
    return match.group(2).lower() + match.group(1) if match else ""


def market_dates(count: int = 60) -> list[str]:
    query = urllib.parse.urlencode({"param": f"sh000001,day,,,{count}"})
    payload = json.loads(retry_text(
        "https://web.ifzq.gtimg.cn/appstock/app/kline/kline?" + query
    ))
    item = (payload.get("data") or {}).get("sh000001") or {}
    bars = item.get("day") or item.get("qfqday") or []
    return [str(row[0]) for row in bars]


def parse_ladder_tier(value: str) -> int:
    if value == "首板":
        return 1
    match = re.match(r"\d+进(\d+)", value)
    return int(match.group(1)) if match else 0


def parse_samples(date: str, source: str) -> list[dict]:
    samples = []
    for section in source.split('<section class="ladder-view-tier"')[1:]:
        section = section.split("</section>", 1)[0]
        heading = re.search(r"<h3>([^<]+)</h3>", section)
        if not heading:
            continue
        boards = parse_ladder_tier(clean_text(heading.group(1)))
        if boards < 1 or boards > 5:
            continue
        for part in section.split('<div class="stock-line ')[1:]:
            header = re.match(r'([a-z-]+)"\s+data-symbol="([^"]+)"', part)
            if not header or header.group(1) != "status-success":
                continue
            symbol = source_symbol(header.group(2))
            if not symbol or not is_main_board(symbol):
                continue
            name_match = re.search(
                r'class="stock-detail-link"[^>]*>(.*?)</a>',
                part,
                re.S,
            )
            change_match = re.search(
                r'<span class="stock-change[^"]*">(.*?)</span>',
                part,
                re.S,
            )
            performance = re.search(
                r'class="ladder-tag ladder-performance[^"]*"[^>]*>(.*?)</span>',
                part,
                re.S,
            )
            performance_title = ""
            performance_text = ""
            if performance:
                chunk = part[performance.start():performance.end() + 1]
                title_match = re.search(r'title="([^"]*)"', chunk)
                performance_title = clean_text(title_match.group(1)) if title_match else ""
                performance_text = clean_text(performance.group(1))
            first_time = re.search(r"首封\s*(\d{2}:\d{2}:\d{2})", performance_title)
            opens = re.search(r"开板\s*(\d+)\s*次", performance_title)
            reason_match = re.search(
                r'<details class="ladder-stock-reason">\s*<summary[^>]*>(.*?)</summary>\s*<p>(.*?)</p>',
                part,
                re.S,
            )
            theme = clean_text(reason_match.group(1)) if reason_match else ""
            reason = clean_text(re.sub(
                r"<small.*?</small>",
                " ",
                reason_match.group(2) if reason_match else "",
                flags=re.S,
            ))
            samples.append({
                "eventDate": date,
                "boards": boards,
                "tier": "首板" if boards == 1 else str(boards) + "板",
                "sym": symbol,
                "code": symbol[2:],
                "name": clean_text(name_match.group(1)) if name_match else symbol[2:],
                "change": clean_text(change_match.group(1)) if change_match else "",
                "theme": theme,
                "reason": reason or theme,
                "firstTime": first_time.group(1) if first_time else "",
                "opens": int(opens.group(1)) if opens else 0,
                "statusText": performance_text or "封板",
            })
    return samples


def fetch_page(date: str) -> tuple[str, list[dict]]:
    source = retry_text(PAGE.format(date=date.replace("-", "")))
    return date, parse_samples(date, source)


def fetch_kline(symbol: str) -> tuple[str, list[list]]:
    query = urllib.parse.urlencode({"param": f"{symbol},day,,,120"})
    payload = json.loads(retry_text(
        "https://web.ifzq.gtimg.cn/appstock/app/kline/kline?" + query
    ))
    item = (payload.get("data") or {}).get(symbol) or {}
    bars = item.get("day") or item.get("qfqday") or []
    return symbol, [
        [row[0], float(row[1]), float(row[2]), float(row[3]), float(row[4]), float(row[5])]
        for row in bars
    ]


def pct(value: float, base: float) -> float | None:
    if value is None or base is None or base == 0 or not math.isfinite(value):
        return None
    return round((value / base - 1) * 100, 2)


def compute_tracked(sample: dict, bars: list[list], calendar: list[str]) -> dict | None:
    bar_map = {bar[0]: bar for bar in bars}
    event_bar = bar_map.get(sample["eventDate"])
    if not event_bar:
        return None
    price = event_bar[2]
    if price > 20:
        return None
    if sample["eventDate"] not in calendar:
        return None
    event_index = calendar.index(sample["eventDate"])
    future_dates = calendar[event_index + 1:event_index + 6]
    future_bars = [(date, bar_map.get(date)) for date in future_dates]
    available = [(date, bar) for date, bar in future_bars if bar]
    next_date, next_bar = next(((date, bar) for date, bar in future_bars if bar), (None, None))
    result = {
        **sample,
        "price": round(price, 2),
        "nextDate": next_date,
        "nextOpen": None,
        "nextClose": None,
        "nextHigh": None,
        "nextLow": None,
        "result": "跟踪中",
        "sealedNext": False,
        "hitLimitNext": False,
        "max3": None,
        "max5": None,
        "min5": None,
        "final5": None,
        "trackDays": len(available),
    }
    if next_bar:
        result["nextOpen"] = pct(next_bar[1], price)
        result["nextClose"] = pct(next_bar[2], price)
        result["nextHigh"] = pct(next_bar[3], price)
        result["nextLow"] = pct(next_bar[4], price)
        rate = 0.05 if "ST" in sample["name"].upper() else 0.10
        limit_price = math.floor(price * (1 + rate) * 100 + 0.5) / 100
        hit = next_bar[3] >= limit_price - 0.01
        sealed = abs(next_bar[2] - limit_price) <= 0.02
        result["hitLimitNext"] = hit
        result["sealedNext"] = sealed
        result["result"] = "晋级封板" if sealed else ("冲板未封" if hit else "未晋级")
    if available:
        highs3 = [bar[3] for _, bar in available[:3]]
        highs5 = [bar[3] for _, bar in available[:5]]
        lows5 = [bar[4] for _, bar in available[:5]]
        result["max3"] = pct(max(highs3), price)
        result["max5"] = pct(max(highs5), price)
        result["min5"] = pct(min(lows5), price)
        result["final5"] = pct(available[min(4, len(available) - 1)][1][2], price)
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--recent", type=int, default=22)
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()

    calendar = market_dates(60)
    event_dates = calendar[-args.recent:]
    print(f"Track {len(event_dates)} trading dates: {event_dates[0]} .. {event_dates[-1]}")
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        pages = list(pool.map(fetch_page, event_dates))

    samples = []
    for _, rows in pages:
        samples.extend(rows)
    symbols = sorted({row["sym"] for row in samples})
    print(f"Found {len(samples)} main-board samples across {len(symbols)} symbols")

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        kline_results = list(pool.map(fetch_kline, symbols))
    kline_map = {symbol: bars for symbol, bars in kline_results}

    tracked = []
    for sample in samples:
        value = compute_tracked(sample, kline_map.get(sample["sym"], []), calendar)
        if value is not None:
            tracked.append(value)
    tracked.sort(key=lambda row: (row["eventDate"], row["boards"], row["name"]), reverse=True)
    output = {
        "generatedAt": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "source": "打板客涨停梯队 + 腾讯不复权日K",
        "from": event_dates[0],
        "to": event_dates[-1],
        "tradingDays": len(event_dates),
        "priceLimit": 20,
        "samples": tracked,
    }
    temporary = OUTPUT.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(output, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    os.replace(temporary, OUTPUT)
    print(f"Wrote {OUTPUT}: {len(tracked)} tracked sample(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
