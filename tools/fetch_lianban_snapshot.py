#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Fetch recent 3+ board ladders from Dabanke daily pages."""

from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
OUTPUT = ROOT / "lianban_snapshot.json"
HOME = "https://www.dabanke.com/"
PAGE = "https://www.dabanke.com/index-{date}.html"
UA = "Tiantianban-PWA/1.0 (+https://www.dabanke.com/)"
THS_API_BASE = "https://fuyao.aicubes.cn"
THS_SOURCE = "hithink-financial-api"
THS_POOL_API = "/api/a-share/special-data/limit-up-pool"
THS_LADDER_API = "/api/a-share/special-data/limit-up-ladder"


def clean_text(value: str) -> str:
    value = re.sub(r"<[^>]+>", " ", value or "")
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def request_text(url: str, timeout: int = 35) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml",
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
                time.sleep(1.2 * (attempt + 1))
    raise RuntimeError(f"fetch failed: {url}: {last_error}")


def ths_api_get(path: str, key: str, attempts: int = 4) -> dict:
    """Call THS from GitHub Actions. The API key is never printed."""
    url = THS_API_BASE + path
    last_error: Exception | None = None
    for attempt in range(attempts):
        request = urllib.request.Request(
            url,
            headers={
                "X-api-key": key,
                "Accept": "application/json",
                "User-Agent": "tiantianban-lianban-relay/1.0",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = json.load(response)
            if int(payload.get("code", -1)) != 0:
                raise RuntimeError(
                    "同花顺业务错误 code=%s message=%s"
                    % (payload.get("code"), payload.get("message"))
                )
            return payload
        except urllib.error.HTTPError as exc:
            last_error = exc
            if exc.code == 429 and attempt + 1 < attempts:
                retry_after = exc.headers.get("Retry-After")
                try:
                    wait = float(retry_after) if retry_after else 2 * (attempt + 1)
                except ValueError:
                    wait = 2 * (attempt + 1)
                time.sleep(min(max(wait, 1.0), 30.0))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(1.5 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"同花顺请求失败: {url}: {last_error}")


def normalize_date(value: str) -> str:
    raw = str(value or "").strip()
    if re.fullmatch(r"\d{8}", raw):
        return raw[:4] + "-" + raw[4:6] + "-" + raw[6:8]
    return raw


def ths_ladder_dates(key: str) -> list[str]:
    payload = ths_api_get(THS_LADDER_API, key)
    data = payload.get("data") or {}
    window = data.get("window") or {}
    dates = [normalize_date(item) for item in (window.get("date_list") or [])]
    return sorted({item for item in dates if re.fullmatch(r"\d{4}-\d{2}-\d{2}", item)})


def ths_date_ms(date: str) -> int:
    value = dt.date.fromisoformat(date)
    shanghai = dt.timezone(dt.timedelta(hours=8))
    midnight = dt.datetime(value.year, value.month, value.day, tzinfo=shanghai)
    return int(midnight.timestamp() * 1000)


def ths_limit_up_pool(date: str, key: str) -> list[dict]:
    items: list[dict] = []
    page = 1
    while page <= 20:
        query = urllib.parse.urlencode({
            "date_ms": ths_date_ms(date),
            "page": page,
            "size": 200,
            "sort_field": "continue_day_cnt",
            "sort_dir": "desc",
        })
        payload = ths_api_get(THS_POOL_API + "?" + query, key)
        data = payload.get("data") or {}
        page_items = data.get("item") or []
        items.extend(page_items)
        pagination = data.get("pagination") or {}
        pages = int(pagination.get("pages") or 1)
        if page >= pages or not page_items:
            break
        page += 1
        time.sleep(0.25)
    return items


def parse_ths_boards(item: dict) -> int:
    text = clean_text(item.get("continue_day_text") or "")
    multi_day = re.fullmatch(r"(\d+)天(\d+)板", text)
    if multi_day:
        days = int(multi_day.group(1))
        boards = int(multi_day.group(2))
        return boards if days == boards else 0
    consecutive = re.fullmatch(r"(\d+)连板", text)
    if consecutive:
        return int(consecutive.group(1))
    if text == "首板":
        return 1
    try:
        return max(0, int(item.get("continue_day_cnt") or 0))
    except (TypeError, ValueError):
        return 0


def ths_symbol(item: dict) -> str:
    raw = str(item.get("thscode") or "").strip().upper()
    match = re.fullmatch(r"(\d{6})\.(SH|SZ|BJ)", raw)
    if match:
        return match.group(2).lower() + match.group(1)
    ticker = str(item.get("ticker") or "").strip()
    if not re.fullmatch(r"\d{6}", ticker):
        return ""
    if ticker.startswith(("6", "5")):
        return "sh" + ticker
    if ticker.startswith(("4", "8", "9")):
        return "bj" + ticker
    return "sz" + ticker


def ths_theme(reason: str) -> str:
    text = clean_text(reason)
    if not text:
        return "其他"
    first = re.split(r"[+＋、,，/]", text, maxsplit=1)[0].strip()
    return first[:40] or text[:40]


def fetch_ths_record(date: str, key: str) -> dict:
    stocks = []
    for item in ths_limit_up_pool(date, key):
        boards = parse_ths_boards(item)
        if boards < 3:
            continue
        name = clean_text(item.get("name") or "")
        # 与同花顺连板天梯及历史连板统计口径一致：排除 ST 股票。
        if item.get("is_st") or re.match(r"^\*?ST", name, re.I):
            continue
        symbol = ths_symbol(item)
        if not symbol:
            continue
        reason = clean_text(item.get("limit_up_reason") or "")
        theme = ths_theme(reason)
        stocks.append({
            "sym": symbol,
            "name": name or symbol,
            "boards": boards,
            "theme": theme,
            "reason": reason or theme,
            "firstTime": str(item.get("limit_up_time") or ""),
            "opens": item.get("open_times"),
            "fund": item.get("seal_money"),
            "change": item.get("price_change_ratio_pct"),
        })
    stocks.sort(key=lambda row: (-int(row.get("boards") or 0), row.get("sym") or ""))
    return {
        "date": date,
        "source": "同花顺 Financial-API · limit-up-pool",
        "fetchedAt": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
        "stocks": stocks,
    }


def source_symbol(value: str) -> str:
    match = re.fullmatch(r"(\d{6})\.(SH|SZ|BJ)", value.strip(), re.I)
    if not match:
        return ""
    return match.group(2).lower() + match.group(1)


def parse_ladders(source: str) -> list[dict]:
    stocks = []
    for section in source.split('<section class="ladder-view-tier"')[1:]:
        section = section.split("</section>", 1)[0]
        heading = re.search(r"<h3>(\d+)进(\d+)</h3>", section)
        if not heading:
            continue
        boards = int(heading.group(2))
        if boards < 3:
            continue
        for part in section.split('<div class="stock-line ')[1:]:
            header = re.match(r'([a-z-]+)"\s+data-symbol="([^"]+)"', part)
            if not header or header.group(1) != "status-success":
                continue
            symbol = source_symbol(header.group(2))
            if not symbol:
                continue
            name_match = re.search(
                r'class="stock-detail-link"[^>]*>(.*?)</a>',
                part,
                re.S,
            )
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
            stocks.append({
                "sym": symbol,
                "name": clean_text(name_match.group(1)) if name_match else header.group(2),
                "boards": boards,
                "theme": theme,
                "reason": reason or theme,
            })
    return stocks


def latest_market_date() -> str:
    source = retry_text(HOME)
    match = re.search(
        r'<p class="home-market-meta">\s*<span>(\d{4}-\d{2}-\d{2})</span>',
        source,
        re.S,
    )
    if not match:
        raise RuntimeError("cannot find latest market date on homepage")
    return match.group(1)


def recent_trade_dates(count: int) -> list[str]:
    query = urllib.parse.urlencode({
        "param": "sh000001,day,,,%d,qfq" % max(count + 5, 15),
    })
    url = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?" + query
    request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = json.loads(response.read().decode("utf-8", "replace"))
    item = (payload.get("data") or {}).get("sh000001") or {}
    bars = item.get("qfqday") or item.get("day") or []
    return [str(row[0]) for row in bars[-count:]]


def load_output() -> dict:
    if not OUTPUT.exists():
        return {"generatedAt": "", "source": HOME, "days": {}}
    try:
        value = json.loads(OUTPUT.read_text(encoding="utf-8"))
        if isinstance(value, dict) and isinstance(value.get("days"), dict):
            return value
    except (OSError, json.JSONDecodeError):
        pass
    return {"generatedAt": "", "source": HOME, "days": {}}


def save_output(data: dict) -> None:
    data["generatedAt"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
    data["days"] = dict(sorted(data["days"].items()))
    temporary = OUTPUT.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, OUTPUT)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--latest", action="store_true", help="fetch the latest market date")
    parser.add_argument("--recent", type=int, default=0, help="backfill the latest N trading dates")
    parser.add_argument("--date", action="append", default=[], help="fetch YYYY-MM-DD")
    parser.add_argument("--refresh", action="store_true", help="replace existing day records")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    dates = set(args.date)
    api_key = os.environ.get("HITHINK_FINANCE_API_KEY", "").strip()
    use_ths = bool(api_key)
    if use_ths:
        try:
            ths_dates = ths_ladder_dates(api_key)
            if not ths_dates:
                raise RuntimeError("同花顺连板天梯未返回交易日")
            if args.latest or not dates:
                dates.add(ths_dates[-1])
            if args.recent > 0:
                dates.update(ths_dates[-args.recent:])
            print(f"  using 同花顺 GitHub relay · latest {ths_dates[-1]}")
        except Exception as exc:
            use_ths = False
            print(f"  同花顺交易日获取失败，回退打板客：{exc}", file=sys.stderr)
    if not dates and (args.latest or not dates):
        dates.add(latest_market_date())
    if not use_ths and args.recent > 0:
        dates.update(recent_trade_dates(args.recent))
    data = load_output()
    days = data.setdefault("days", {})
    failures = False
    for date in sorted(dates):
        existing = days.get(date) or {}
        source = str(existing.get("source") or "")
        if existing.get("stocks") and not args.refresh:
            if not use_ths or source.startswith("同花顺"):
                print(f"  skip {date}: already up to date ({source or 'existing'})")
                continue
        if use_ths:
            try:
                record = fetch_ths_record(date, api_key)
                days[date] = record
                print(f"  ok {date}: {len(record['stocks'])} 同花顺 3+ board stock(s)")
                time.sleep(0.35)
                continue
            except Exception as exc:
                use_ths = False
                print(f"  fail 同花顺 {date}: {exc}", file=sys.stderr)
                if existing.get("stocks") and not args.refresh:
                    print(f"  keep existing {date}", file=sys.stderr)
                    continue
        try:
            source = retry_text(PAGE.format(date=date.replace("-", "")))
            record = {
                "date": date,
                "url": PAGE.format(date=date.replace("-", "")),
                "fetchedAt": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
                "stocks": parse_ladders(source),
            }
            days[date] = record
            print(f"  ok {date}: {len(record['stocks'])} ladder stock(s)")
        except Exception as exc:
            failures = True
            print(f"  fail {date}: {exc}", file=sys.stderr)
    if days:
        latest_record = days[sorted(days)[-1]]
        if str(latest_record.get("source") or "").startswith("同花顺"):
            data["source"] = THS_SOURCE
        else:
            data["source"] = HOME
        save_output(data)
        print(f"Wrote {OUTPUT} ({len(days)} day(s)).")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
