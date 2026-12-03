"""Snapshot the system's maintained BTC minute candles for the ICT replay."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from decimal import Decimal
from itertools import groupby
import json
from pathlib import Path
import subprocess

import httpx

from .ict import DAY, MINUTE
from .okx import INSTRUMENT, PublicMarket, save_json, utc_day


def system_days(database: str, start: int, end: int):
    query = f"""
        COPY (
            SELECT (extract(epoch FROM ts) * 1000)::bigint, open, high, low, close
            FROM aitrader.klines
            WHERE inst_id = '{INSTRUMENT}' AND bar = '1m'
              AND ts >= to_timestamp({start} / 1000)
              AND ts < LEAST(to_timestamp({end} / 1000),
                             date_trunc('minute', statement_timestamp()))
            ORDER BY ts
        ) TO STDOUT WITH CSV
    """
    with subprocess.Popen(
        ["psql", "-Xq", "-v", "ON_ERROR_STOP=1", "--dbname", database,
         "-c", "BEGIN READ ONLY", "-c", query, "-c", "COMMIT"],
        stdout=subprocess.PIPE, text=True,
    ) as process:
        assert process.stdout is not None
        for day, rows in groupby(csv.reader(process.stdout), key=lambda row: int(row[0]) // DAY * DAY):
            yield day, list(rows)
        if process.wait():
            raise RuntimeError("Failed to read aitrader.klines")


def snapshot(database: str, directory: Path, warmup: int, start: int, end: int) -> None:
    if not warmup < start < end:
        raise ValueError("Expected warmup < start < end")
    candles = directory / "candles"
    candles.mkdir(parents=True, exist_ok=True)
    metadata = directory / "market.json"
    metadata.unlink(missing_ok=True)

    with httpx.Client(
        base_url="https://www.okx.com", timeout=18,
        headers={"User-Agent": "Mozilla/5.0"},
    ) as client, ThreadPoolExecutor(max_workers=8) as workers:
        market = PublicMarket(client)
        rates = workers.submit(market.funding, start, end, include_archive=True)
        specs = workers.submit(market.get, "/api/v5/public/instruments", instType="SWAP")
        path = "/api/v5/market/history-candles"

        def complete_day(day: int, rows: list) -> tuple[int, int]:
            existing = {int(row[0]): row for row in rows}
            if len(existing) != len(rows) or any(ts % MINUTE for ts in existing):
                raise ValueError(f"Duplicate or unaligned PostgreSQL rows on {day}")
            source_count = len(existing)
            if source_count < DAY // MINUTE:
                for row in market.history(path, day, day + DAY, "1m"):
                    existing.setdefault(int(row[0]), row)
            save_json(candles / f"{day}.json", [existing[ts] for ts in sorted(existing)])
            return source_count, len(existing) - source_count

        system_rows, supplemented_rows = 0, 0
        partial = []
        source = system_days(database, warmup, end)
        current_day, current_rows = next(source, (None, []))
        for day in range(warmup, end, DAY):
            if day == current_day:
                rows = current_rows
                current_day, current_rows = next(source, (None, []))
            else:
                rows = []
            if len(rows) == DAY // MINUTE:
                stored, added = complete_day(day, rows)
                system_rows += stored
                supplemented_rows += added
            else:
                partial.append(workers.submit(complete_day, day, rows))
        for future in partial:
            stored, added = future.result()
            system_rows += stored
            supplemented_rows += added

        # The PostgreSQL schema omits OKX confirm; validate the latest closed sample.
        last_day = json.loads((candles / f"{end - DAY}.json").read_text())
        source_tail = market.history(path, end - 300 * MINUTE, end, "1m")
        if len(source_tail) != 300 or any(
            tuple(map(Decimal, a)) != tuple(map(Decimal, b))
            for a, b in zip(last_day[-300:], source_tail, strict=True)
        ):
            raise ValueError("Latest closed PostgreSQL candle sample disagrees with OKX")

        contracts = specs.result()
        if len(contracts) != 1 or contracts[0]["ctType"] != "linear" or contracts[0]["ctValCcy"] != "BTC":
            raise ValueError("Unexpected BTC-USDT-SWAP contract specification")
        funding = rates.result()
        keys = ("instId", "tickSz", "lotSz", "minSz", "ctVal", "ctMult")
        save_json(metadata, {
            "warmup": warmup, "start": start, "end": end,
            "source": "postgres",
            "postgres_rows": system_rows, "supplemented_rows": supplemented_rows,
            "okx_tail_verified_rows": len(source_tail),
            "instrument": {key: contracts[0][key] for key in keys},
            "funding": funding, "funding_source": "okx_archive_and_api",
        })
    print(f"Snapshot: {system_rows:,} PostgreSQL rows, {supplemented_rows:,} OKX supplements")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, help="PostgreSQL database name or libpq conninfo")
    parser.add_argument("--start", required=True, type=utc_day)
    parser.add_argument("--end", required=True, type=utc_day, help="Exclusive UTC date")
    parser.add_argument("--data", required=True, type=Path)
    args = parser.parse_args()
    snapshot(args.database, args.data, args.start - 14 * DAY, args.start, args.end)


if __name__ == "__main__":
    main()
