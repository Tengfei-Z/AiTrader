"""Read-only OKX inputs for the ICT replay."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import csv
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import sys
from threading import Lock
from time import monotonic, sleep
from zipfile import ZipFile

import httpx

from .ict import DAY, H4, MINUTE

INSTRUMENT = "BTC-USDT-SWAP"
EPOCH = date(1970, 1, 1)


def utc_day(value: str) -> int:
    return (date.fromisoformat(value) - EPOCH).days * DAY


def save_json(path: Path, value: object) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n")
    temporary.replace(path)


class PublicMarket:
    def __init__(self, client: httpx.Client, instrument: str = INSTRUMENT) -> None:
        self.client = client
        self.instrument = instrument
        self.lock = Lock()
        self.next_request = 0.0

    def get(self, path: str, **params) -> list:
        for attempt in range(6):
            with self.lock:
                sleep(max(0, self.next_request - monotonic()))
                self.next_request = monotonic() + 0.15
            try:
                response = self.client.get(path, params={"instId": self.instrument, **params})
                response.raise_for_status()
                body = response.json()
                if body["code"] == "0":
                    return body["data"]
                if body["code"] not in {"50011", "50013", "50026"}:
                    raise RuntimeError(f"{path}: {body['code']} {body['msg']}")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 429 and exc.response.status_code < 500:
                    raise
            except (httpx.TransportError, ValueError):
                pass
            sleep(min(12, 2 ** attempt))
        raise RuntimeError(f"{path} failed after retries ({params})")

    def history(self, path: str, start: int, end: int, bar: str) -> list:
        rows = {}
        cursor = end
        while cursor > start:
            page = self.get(path, bar=bar, limit=300, after=cursor)
            if not page:
                break
            oldest = min(int(row[0]) for row in page)
            if oldest >= cursor:
                raise RuntimeError(f"{path}: pagination did not advance at {cursor}")
            for row in page:
                timestamp = int(row[0])
                if start <= timestamp < end and row[-1] == "1":
                    if timestamp in rows and rows[timestamp] != row[:5]:
                        raise ValueError(f"{path}: conflicting candles at {timestamp}")
                    rows[timestamp] = row[:5]
            cursor = oldest
        return [rows[ts] for ts in sorted(rows)]

    def archive_funding(self, start: int, until: int) -> dict[int, str]:
        month = (EPOCH + timedelta(days=start // DAY)).replace(day=1)
        last = (EPOCH + timedelta(days=until // DAY)).replace(day=1)
        months = []
        while month <= last:
            months.append(month)
            month = date(month.year + (month.month == 12), month.month % 12 + 1, 1)

        def read_month(month: date) -> list[dict]:
            name = f"{self.instrument}-fundingrates-{month:%Y-%m}"
            url = ("https://static.okx.com/cdn/okex/traderecords/swaprates/monthly/"
                   f"{month:%Y%m}/{name}.zip?v=1001")
            response = self.client.get(url)
            response.raise_for_status()
            with ZipFile(BytesIO(response.content)) as archive:
                content = archive.read(f"{name}.csv").decode("utf-8-sig")
            return list(csv.DictReader(content.splitlines()))

        rates: dict[int, str] = {}
        with ThreadPoolExecutor(max_workers=6) as workers:
            for rows in workers.map(read_month, months):
                for row in rows:
                    if row["instrument_name"] != self.instrument:
                        raise ValueError("Unexpected instrument in OKX funding archive")
                    when, rate = int(row["funding_time"]), row["funding_rate"]
                    if when in rates and Decimal(rate) != Decimal(rates[when]):
                        raise ValueError(f"Conflicting archived funding rates at {when}")
                    rates[when] = rate
        return rates

    def funding(self, start: int, end: int, *, include_archive: bool = False) -> list:
        path = "/api/v5/public/funding-rate-history"
        recent = self.get(path, limit=400)
        rates = {int(row["fundingTime"]): row["realizedRate"] for row in recent}
        if len(rates) != len(recent):
            raise ValueError("Duplicate recent OKX funding times")
        if include_archive and rates and start < min(rates):
            archived = self.archive_funding(start, min(end, min(rates) + DAY))
            for when in rates.keys() & archived.keys():
                if Decimal(rates[when]) != Decimal(archived[when]):
                    raise ValueError(f"OKX archive and API funding rates disagree at {when}")
            rates = {**archived, **rates}
        dates = sorted(rates)
        if (not dates or dates[0] > start or dates[-1] < end - 2 * H4
                or any(b - a > 2 * H4 for a, b in zip(dates, dates[1:])
                       if a < end and b > start)):
            raise ValueError("OKX funding rates do not cover the replay window")
        mark_path = "/api/v5/market/history-mark-price-candles"
        marks = {int(row[0]) + H4: row[4]
                 for row in self.history(mark_path, start - H4, end, "4H")}
        events = []
        for time in dates:
            if not start <= time < end:
                continue
            mark = marks.get(time)
            if mark is None:
                candles = self.history(mark_path, time - MINUTE, time, "1m")
                if not candles:
                    raise ValueError(f"No confirmed funding mark candle at {time}")
                mark = candles[0][4]
            events.append([time, rates[time], mark])
        if any(time % MINUTE or not Decimal(rate).is_finite() or
               not Decimal(mark).is_finite() or Decimal(mark) <= 0
               for time, rate, mark in events):
            raise ValueError("Invalid realized funding rate, timestamp, or mark price")
        return events


def download(directory: Path, warmup: int, start: int, end: int) -> None:
    if not warmup < start < end:
        raise ValueError("Expected warmup < start < end")
    directory.mkdir(parents=True, exist_ok=True)
    day_paths = directory / "candles"
    day_paths.mkdir(exist_ok=True)

    with httpx.Client(
        base_url="https://www.okx.com", timeout=18,
        headers={"User-Agent": "Mozilla/5.0"},
    ) as client:
        market = PublicMarket(client)

        def day_candles(day: int) -> None:
            path = day_paths / f"{day}.json"
            if path.exists():
                return
            rows = market.history(
                "/api/v5/market/history-candles", day, day + DAY, "1m",
            )
            if not rows:
                raise ValueError(f"OKX returned no confirmed candles for UTC day {day}")
            expected = range(day, day + DAY, MINUTE)
            present = {int(row[0]) for row in rows}
            if len(present) != len(expected):
                for ts in sorted(set(expected) - present):
                    rows.extend(market.history(
                        "/api/v5/market/history-candles", ts, ts + MINUTE, "1m",
                    ))
                rows.sort(key=lambda row: int(row[0]))
            save_json(path, rows)

        with ThreadPoolExecutor(max_workers=10) as workers:
            funds = workers.submit(market.funding, start, end)
            instrument = workers.submit(market.get, "/api/v5/public/instruments", instType="SWAP")
            days = range(warmup, end, DAY)
            for count, _ in enumerate(workers.map(day_candles, days), start=1):
                if count % 10 == 0 or count == len(days):
                    print(f"Confirmed UTC candle days cached: {count}/{len(days)}", file=sys.stderr)

        rows = instrument.result()
        if len(rows) != 1 or rows[0]["ctType"] != "linear" or rows[0]["ctValCcy"] != "BTC":
            raise ValueError("Unexpected BTC-USDT-SWAP contract specification")
        keys = ("instId", "tickSz", "lotSz", "minSz", "ctVal", "ctMult")
        save_json(directory / "market.json", {
            "warmup": warmup, "start": start, "end": end,
            "instrument": {key: rows[0][key] for key in keys},
            "funding": funds.result(),
        })


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--warmup", required=True, type=utc_day)
    parser.add_argument("--start", required=True, type=utc_day)
    parser.add_argument("--end", required=True, type=utc_day, help="Exclusive UTC date")
    parser.add_argument("--data", required=True, type=Path)
    args = parser.parse_args()
    download(args.data, args.warmup, args.start, args.end)


if __name__ == "__main__":
    main()
