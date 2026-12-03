"""Confirmed BTC/ETH intermarket divergence for the Silver Bullet replay."""

import argparse
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal
import json
from pathlib import Path

import httpx

from .ict import DAY, FIFTEEN, LONG, SHORT, Bar, Swings
from .okx import PublicMarket, save_json, utc_day

REFERENCE_INSTRUMENT = "ETH-USDT-SWAP"
SMT_VALID_FOR = 2 * FIFTEEN
Reference = dict[int, tuple[Decimal, Decimal]]


def load_reference(path: Path, start: int, end: int) -> Reference:
    snapshot = json.loads(path.read_text())
    if snapshot["instrument"] != REFERENCE_INSTRUMENT or snapshot["bar"] != "15m":
        raise ValueError("The SMT reference must be ETH-USDT-SWAP 15-minute candles")
    reference = {}
    for ts, opening, high, low, closing in snapshot["rows"]:
        ts = int(ts)
        o, h, l, c = map(Decimal, (opening, high, low, closing))
        if (ts % FIFTEEN or ts in reference or not all(p.is_finite() and p > 0 for p in (o, h, l, c))
                or not l <= min(o, c) <= max(o, c) <= h):
            raise ValueError(f"Invalid SMT reference candle at {ts}")
        reference[ts] = (h, l)
    missing = next((ts for ts in range(start, end, FIFTEEN) if ts not in reference), None)
    if missing is not None:
        raise ValueError(f"Missing SMT reference candle at {missing}")
    return reference


def download_reference(path: Path, start: int, end: int) -> None:
    if start >= end:
        raise ValueError("Expected SMT reference start before end")
    with httpx.Client(base_url="https://www.okx.com", timeout=18,
                      headers={"User-Agent": "Mozilla/5.0"}) as client, ThreadPoolExecutor(max_workers=12) as workers:
        market = PublicMarket(client, REFERENCE_INSTRUMENT)

        def chunk(begin: int) -> list:
            until = min(begin + 30 * DAY, end)
            rows = market.history("/api/v5/market/history-candles", begin, until, "15m")
            if [int(row[0]) for row in rows] != list(range(begin, until, FIFTEEN)):
                raise ValueError(f"Incomplete ETH 15-minute block at {begin}")
            print(f"Validated ETH 15m block {begin} to {until}: {len(rows)} candles", flush=True)
            return rows

        rows = [row for group in workers.map(chunk, range(start, end, 30 * DAY)) for row in group]
    path.parent.mkdir(parents=True, exist_ok=True)
    save_json(path, {"instrument": REFERENCE_INSTRUMENT, "bar": "15m", "rows": rows})


@dataclass(frozen=True, slots=True)
class Divergence:
    side: int
    pivot_ms: int
    sweep_ms: int
    confirmed_ms: int
    btc_level: int
    reference_level: Decimal
    reference_extreme: Decimal


@dataclass(frozen=True, slots=True)
class PairedPivot:
    time_ms: int
    btc_level: int
    reference_level: Decimal


class IntermarketDivergence:
    def __init__(self, reference: Reference) -> None:
        self.reference = reference
        self.swings = Swings()
        self.pivots: dict[int, PairedPivot] = {}
        self.recent: deque[Divergence] = deque(maxlen=6)

    def update(self, bar: Bar) -> None:
        confirmed = bar.ts + FIFTEEN
        eth_high, eth_low = self.reference[bar.ts]
        for side, btc, eth in ((LONG, bar.low, eth_low), (SHORT, bar.high, eth_high)):
            pivot = self.pivots.get(side)
            if pivot is None:
                continue
            btc_broke = side * (btc - pivot.btc_level) < 0
            eth_broke = side * (eth - pivot.reference_level) < 0
            if btc_broke or eth_broke:
                del self.pivots[side]
                if btc_broke and not eth_broke and side * (bar.close - pivot.btc_level) > 0:
                    self.recent.append(Divergence(side, pivot.time_ms, bar.ts, confirmed, pivot.btc_level,
                                                  pivot.reference_level, eth))
        if (swing := self.swings.push(bar)) is None:
            return
        center, high, low = swing
        for side, found, btc, idx in ((LONG, low, center.low, 1), (SHORT, high, center.high, 0)):
            if found:
                level = self.reference[center.ts][idx]
                right = range(center.ts + FIFTEEN, confirmed, FIFTEEN)
                if all(side * (self.reference[ts][idx] - level) >= 0 for ts in right):
                    self.pivots[side] = PairedPivot(center.ts, btc, level)

    def latest_at(self, timestamp: int) -> Divergence | None:
        active = [item for item in self.recent
                  if 0 <= timestamp - item.confirmed_ms < SMT_VALID_FOR]
        if not active:
            return None
        latest = active[-1]
        if any(item.confirmed_ms == latest.confirmed_ms and item.side != latest.side for item in active):
            return None
        return latest


def main() -> None:
    parser = argparse.ArgumentParser(description="Download confirmed OKX ETH candles for the ICT SMT replay")
    parser.add_argument("--start", type=utc_day, required=True, help="First UTC day, including BTC warmup")
    parser.add_argument("--end", type=utc_day, required=True, help="Exclusive UTC end day")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    download_reference(args.out, args.start, args.end)


if __name__ == "__main__":
    main()
