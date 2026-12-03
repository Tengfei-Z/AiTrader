"""Check margin and compounding capacity for single-position cross-margin replays."""

from bisect import bisect_left
from collections import defaultdict, deque
from decimal import Decimal
import json
from pathlib import Path

from .ict import H4, MINUTE, Bar
from .replay import BPS, Contract, Costs, CrossMarginSizing, monthly_segments


def load_mark_extrema(path: Path) -> dict[int, tuple[Decimal, Decimal]]:
    marks = {}
    for row in json.loads(path.read_text()):
        ts, opening, high, low, close = row[:5]
        when = int(ts)
        opening, high, low, close = map(Decimal, (opening, high, low, close))
        if (when % H4 or when in marks or (len(row) > 5 and row[-1] != "1")
                or not all(price.is_finite() and price > 0 for price in (low, opening, close, high))
                or not low <= min(opening, close) <= max(opening, close) <= high):
            raise ValueError(f"Invalid confirmed 4-hour mark candle at {ts}")
        marks[when] = (low, high)
    if not marks:
        raise ValueError("No 4-hour mark candles")
    return marks


def maximum_trade_range(bars: list[Bar], holding_minutes: int) -> int:
    """Allow either side and every favorable price from entry through its deadline."""
    highs, lows = deque(), deque()
    distance = 0
    for index in range(len(bars) - 1, -1, -1):
        bar = bars[index]
        end = index + holding_minutes
        while highs and highs[0] > end:
            highs.popleft()
        while lows and lows[0] > end:
            lows.popleft()
        while highs and bars[highs[-1]].high <= bar.high:
            highs.pop()
        while lows and bars[lows[-1]].low >= bar.low:
            lows.pop()
        highs.append(index)
        lows.append(index)
        distance = max(distance, bars[highs[0]].high - bar.low, bar.high - bars[lows[0]].low)
    return distance


def monthly_compounding_capacity(
    bars: list[Bar], funding: dict[int, tuple[Decimal, Decimal]], start: int, end: int,
    initial: Decimal, monthly_return: Decimal, contract: Contract, margin: CrossMarginSizing, costs: Costs,
    *, flat_at_month_start: bool = False, max_holding_minutes: int | None = None,
) -> dict | None:
    """Bound each month with at least one entry at its own prices and full-equity sizing."""
    segments = list(monthly_segments(start, end))
    if (not segments or not segments[0][3] or margin.risk_fraction is not None
            or min(costs.maker_bps, costs.taker_bps, costs.stop_slippage_bps, costs.time_slippage_bps) < 0):
        return None
    if max_holding_minutes is not None and max_holding_minutes <= 0:
        raise ValueError("Maximum holding minutes must be positive")
    reserve = 1 / margin.leverage + (costs.maker_bps + costs.taker_bps) / BPS
    size = margin.max_contracts * contract.btc_per_contract
    size_with_step = (margin.max_contracts + contract.lot) * contract.btc_per_contract
    rows = []
    required = initial
    growth = Decimal(1)
    first_infeasible = None
    first_entry_infeasible = None
    initial_limit = limiting_month = None
    for month, begin, until, full in segments:
        if not full:
            break
        opening_required = required
        required *= 1 + monthly_return
        growth *= 1 + monthly_return
        left = bisect_left(bars, begin, key=lambda bar: bar.ts)
        right = bisect_left(bars, until, lo=left, key=lambda bar: bar.ts)
        upper = opening_upper = price_range = None
        if right - left == (until - begin) // MINUTE:
            window = bars[left:right]
            high = contract.price(max(bar.high for bar in window))
            price_range = (
                high - contract.price(min(bar.low for bar in window)) if max_holding_minutes is None
                else contract.price(maximum_trade_range(window, max_holding_minutes))
            )
            funding_bound = sum(abs(rate) * mark for time, (rate, mark) in funding.items() if begin <= time < until)
            # A larger balance would request more than the allowed size before the last entry.
            # Keep the most favorable trade and every possible funding credit on that position.
            opening_upper = size_with_step * high * reserve
            upper = opening_upper + size * (price_range + funding_bound)
            if first_infeasible is None and required > upper:
                first_infeasible = month
            if max_holding_minutes is not None:
                candidate = upper / growth
                if initial_limit is None or candidate < initial_limit:
                    initial_limit, limiting_month = candidate, month
        row = {"month": month, "required_closing_equity_usdt": required,
               "optimistic_closing_equity_limit_usdt": upper}
        if max_holding_minutes is not None:
            row["maximum_trade_price_range_usdt"] = price_range
        if flat_at_month_start:
            row.update(required_opening_equity_usdt=opening_required,
                       optimistic_first_entry_equity_limit_usdt=opening_upper)
            # Before the first fill, a flat account still has its opening equity.
            # The bound is exclusive because another lot would exceed the tier.
            if first_entry_infeasible is None and opening_upper is not None and opening_required >= opening_upper:
                first_entry_infeasible = month
        rows.append(row)
    return {"reserve_fraction": reserve, "max_position_btc": size, "target_monthly_net_return": monthly_return,
            "first_infeasible_month": first_infeasible, "months": rows,
            **({"max_holding_minutes": max_holding_minutes, "optimistic_initial_equity_limit_usdt": initial_limit,
                "initial_equity_limiting_month": limiting_month} if max_holding_minutes is not None else {}),
            **({"first_entry_infeasible_month": first_entry_infeasible} if flat_at_month_start else {})}


class CrossMarginAudit:
    def __init__(self, tiers: list[dict], marks: dict[int, tuple[Decimal, Decimal]]) -> None:
        rows = sorted((Decimal(row["maxSz"]), Decimal(row["mmr"])) for row in tiers)
        self.limits, self.rates = zip(*rows)
        if (any(not cap.is_finite() or cap <= 0 or not rate.is_finite() or not 0 < rate < 1
                for cap, rate in rows) or len(set(self.limits)) != len(self.limits)
                or any(a > b for a, b in zip(self.rates, self.rates[1:]))):
            raise ValueError("Invalid maintenance margin tiers")
        self.marks = marks

    def verify(self, trades: list[dict], events: list[dict], stats: dict,
               contract: Contract, costs: Costs) -> dict:
        opening_minutes = {}
        funding_debits = defaultdict(Decimal)
        cash = {}
        for event in events:
            if event["event"] == "fvg" and event["reason"] == "order_placed":
                cash[event["time_ms"]] = event["available_cash_usdt"]
            elif event["event"] == "entry":
                signal = event["signal_ms"]
                opening_minutes[signal] = event["bar_open_ms"]
            elif event["event"] == "funding":
                # Move all actual debits to entry and omit credits for a lower equity bound.
                funding_debits[event["signal_ms"]] += min(Decimal(0), event["cashflow_usdt"])

        taker = costs.taker_bps / BPS
        tightest = None
        max_tier = None
        missing = set()
        possible = set()
        for trade in trades:
            signal = trade["signal_ms"]
            entry = trade["entry_price"]
            side = 1 if trade["side"] == "long" else -1
            quantity = trade["contracts"]
            collateral = cash[signal] - trade["entry_fee_usdt"] + funding_debits[signal]
            begin = opening_minutes[signal]
            end = min(stats["end_exclusive_ms"], trade["exit_ms"] + MINUTE)
            legs = [(begin, end, quantity, collateral)]
            if (partial := trade.get("first_exit_ms")) is not None:
                taken = trade["first_exit_contracts"]
                price = trade["first_exit_price"]
                proceeds = taken * contract.btc_per_contract * (
                    side * (price - entry) - costs.maker_bps / BPS * price
                )
                # Both legs include the ambiguous execution minute.
                legs = [
                    (begin, min(end, partial + MINUTE), quantity, collateral),
                    (max(begin, partial - MINUTE), end, quantity - taken, collateral + proceeds),
                ]
            for start, stop, remaining, equity in legs:
                tier = bisect_left(self.limits, remaining)
                max_tier = max(max_tier or 0, tier + 1)
                maintenance = self.rates[tier] + taker
                units = remaining * contract.btc_per_contract
                for when in range(start // H4 * H4, stop, H4):
                    if (extrema := self.marks.get(when)) is None:
                        missing.add(when)
                        continue
                    # Equity minus maintenance and liquidation fees is linear in the mark.
                    for mark in extrema:
                        notional = units * mark
                        surplus = (equity + side * units * (mark - entry)) / notional - maintenance
                        tightest = surplus if tightest is None else min(tightest, surplus)
                        if surplus <= 0:
                            possible.add(signal)
        open_trades = stats["fills"] - len(trades)
        verified = not (possible or missing or open_trades or stats["missing_minutes"])
        return {
            "status": "verified" if verified else "indeterminate",
            "max_tier": max_tier,
            "min_equity_surplus_share_of_notional": tightest,
            "missing_mark_candle_open_ms": sorted(missing),
            "possible_liquidation_signal_ms": sorted(possible),
            "unsettled_trades": open_trades,
        }
