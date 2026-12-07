"""Minute-by-minute simulated execution for the ICT strategy."""

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from statistics import mean, median

from .ict import (
    DAY, FIVE, FIFTEEN, H4, LONG, MINUTE, Aggregate, Bar, ICTStrategy, Rules, Signal, Swings,
    touches_stop, touches_target,
)

BPS = Decimal(10_000)
RISK_FRACTION = Decimal("0.0025")
DEFAULT_FIRST_TAKE_PCT = 50


def monthly_segments(start: int, end: int):
    month = datetime.fromtimestamp(start // 1000, UTC).replace(day=1, hour=0, minute=0, second=0)
    while (month_start := int(month.timestamp()) * 1000) < end:
        next_month = (month + timedelta(days=32)).replace(day=1)
        month_end = int(next_month.timestamp()) * 1000
        yield month.strftime("%Y-%m"), max(start, month_start), min(end, month_end), (
            start <= month_start and month_end <= end
        )
        month = next_month


@dataclass(frozen=True, slots=True)
class Contract:
    tick: Decimal
    lot: Decimal
    minimum: Decimal
    btc_per_contract: Decimal

    def __post_init__(self) -> None:
        if not all(value.is_finite() and value > 0 for value in
                   (self.tick, self.lot, self.minimum, self.btc_per_contract)):
            raise ValueError("Invalid contract specification")

    def price(self, ticks: int) -> Decimal:
        return ticks * self.tick


@dataclass(frozen=True, slots=True)
class Costs:
    maker_bps: Decimal = Decimal(2)
    taker_bps: Decimal = Decimal(5)
    stop_slippage_bps: Decimal = Decimal(2)
    time_slippage_bps: Decimal = Decimal(2)
    funding_budget_bps: Decimal = Decimal(3)
    limit_through_ticks: int = 1
    entry_through_ticks: int | None = None

    def __post_init__(self) -> None:
        if self.limit_through_ticks < 0 or (self.entry_through_ticks is not None and self.entry_through_ticks < 0):
            raise ValueError("Limit fill thresholds must be nonnegative")


@dataclass(frozen=True, slots=True)
class CrossMarginSizing:
    leverage: Decimal
    max_contracts: Decimal
    risk_fraction: Decimal | None = None

    def __post_init__(self) -> None:
        if (not self.leverage.is_finite() or self.leverage < 1
                or not self.max_contracts.is_finite() or self.max_contracts <= 0):
            raise ValueError("Invalid cross-margin leverage or position limit")
        if self.risk_fraction is not None and (
            not self.risk_fraction.is_finite() or not 0 < self.risk_fraction <= 1
        ):
            raise ValueError("Cross-margin risk fraction must be in (0, 1]")

    @classmethod
    def from_position_tiers(cls, leverage: Decimal, tiers: list[dict], *,
                            risk_fraction: Decimal | None = None) -> "CrossMarginSizing":
        if not leverage.is_finite() or leverage < 1:
            raise ValueError("Cross-margin leverage must be at least 1")
        eligible = [
            Decimal(tier["maxSz"]) for tier in tiers
            if Decimal(tier["maxLever"]) >= leverage and Decimal(tier["imr"]) <= 1 / leverage
        ]
        if not eligible:
            raise ValueError("No position tier supports the requested cross-margin leverage")
        return cls(leverage, max(eligible), risk_fraction)


@dataclass(slots=True)
class Order:
    signal: Signal
    quantity: Decimal
    expected_risk: Decimal
    reward_risk: Decimal
    first_take_quantity: Decimal = Decimal(0)
    unsplit_target: int | None = None

    @property
    def initial_target(self) -> int:
        return self.signal.target if self.unsplit_target is None else self.unsplit_target


@dataclass(frozen=True, slots=True)
class PartialExit:
    time: int
    price: Decimal
    gross: Decimal
    fee: Decimal
    entry_fee: Decimal


@dataclass(slots=True)
class Position:
    order: Order
    filled_at: int
    entry_fee: Decimal
    funding: Decimal = Decimal(0)
    first_exit: PartialExit | None = None
    protection_stop: int | None = None
    target_override: int | None = None
    market_exit_on_open: str | None = None

    @property
    def remaining(self) -> Decimal:
        return self.order.quantity - (self.order.first_take_quantity if self.first_exit else 0)

    @property
    def stop(self) -> int:
        return self.order.signal.setup.stop if self.protection_stop is None else self.protection_stop

    @property
    def target(self) -> int:
        if self.target_override is not None:
            return self.target_override
        if self.first_exit is not None:
            target = self.order.signal.second_target
            assert target is not None
            return target
        return self.order.initial_target


def exit_ticks(
    position: Position, bar: Bar, through: int, deadline: int | None = None,
) -> tuple[int, str, int] | None:
    signal = position.order.signal
    side, target = signal.setup.side, position.target
    stop = position.stop
    if side * (bar.open - stop) <= 0:
        return bar.ts, "stop", bar.open
    if side * (bar.open - target) >= through:
        return bar.ts, "target", target
    if bar.ts >= (position.filled_at + H4 if deadline is None else deadline):
        return bar.ts, "time", bar.open
    if position.market_exit_on_open is not None:
        return bar.ts, position.market_exit_on_open, bar.open
    if touches_stop(bar, side, stop):
        return bar.ts + MINUTE, "stop", stop
    if touches_target(bar, side, target, through):
        return bar.ts + MINUTE, "target", target
    return None


class Replay:
    minimum_net_r: Decimal | None = Decimal(2)
    use_split_reward_for_entry = False
    adjust_first_take_for_entry = False
    missing_target_reason: str | None = None
    track_monthly = False
    first_take_pct = DEFAULT_FIRST_TAKE_PCT
    unsplit_uses_second_target = False

    def __init__(self, contract: Contract, costs: Costs, initial: Decimal, rules: Rules = Rules(),
                 *, cross_margin: CrossMarginSizing | None = None) -> None:
        self.contract, self.costs = contract, costs
        self.rules = rules
        self.cross_margin = cross_margin
        self.initial = self.cash = self.peak = initial
        self.max_drawdown = Decimal(0)
        self.events: list[dict] = []
        self.trades: list[dict] = []
        self.counts: Counter[str] = Counter()
        self.order: Order | None = None
        self.position: Position | None = None
        self.month_ends: set[int] = set()
        self.month_equity: dict[int, Decimal] = {}
        self.reset_structure()

    def reset_structure(self) -> None:
        self.five, self.four, self.daily = Aggregate(FIVE), Aggregate(H4), Aggregate(DAY)
        self.fifteen = Aggregate(FIFTEEN) if self.rules.swing_sweep or self.rules.swing_target else None
        self.five_busy_at_open = False
        self.higher_swings = Swings()
        self.prior_day: Bar | None = None
        self.strategy = ICTStrategy(self.record, self.rules)

    def record(self, stage: str, time: int, side: int | None, reason: str, details: dict) -> None:
        self.counts[f"{stage}.{reason}"] += 1
        self.events.append({
            "event": stage, "time_ms": time, "side": None if side is None else (
                "long" if side == LONG else "short"
            ), "reason": reason, **details,
        })

    def market_price(self, ticks: int, side: int, slippage_bps: Decimal) -> Decimal:
        adjusted = ticks * (1 - side * slippage_bps / BPS)
        rounding = ROUND_FLOOR if side == LONG else ROUND_CEILING
        return self.contract.price(int(adjusted.to_integral_value(rounding=rounding)))

    def risk_budget(self) -> Decimal:
        return max(self.cash, Decimal(0)) * RISK_FRACTION

    def planned_outcome(self, side: int, entry: Decimal, stop_ticks: int,
                        target: Decimal) -> tuple[Decimal, Decimal, Decimal]:
        stop = self.market_price(stop_ticks, side, self.costs.stop_slippage_bps)
        budget = entry * self.costs.funding_budget_bps / BPS
        entry_fee = entry * self.costs.maker_bps / BPS
        risk = abs(entry - stop) + entry_fee + stop * self.costs.taker_bps / BPS + budget
        reward = abs(target - entry) - entry_fee - target * self.costs.maker_bps / BPS - budget
        return risk, reward, entry_fee

    def size_order(self, entry: Decimal, entry_fee: Decimal,
                   risk_per_contract: Decimal) -> tuple[Decimal, str | None, dict]:
        lot = self.contract.lot
        cash = max(self.cash, Decimal(0))
        btc = self.contract.btc_per_contract
        if (margin := self.cross_margin) is not None:
            initial_margin = entry / margin.leverage
            exit_fee_buffer = entry * self.costs.taker_bps / BPS
            per_contract = (initial_margin + entry_fee + exit_fee_buffer) * btc
            contracts = (cash // (per_contract * lot)) * lot
            risk_details = {}
            if margin.risk_fraction is not None:
                risk_budget = cash * margin.risk_fraction
                risk_contracts = (risk_budget // (risk_per_contract * lot)) * lot
                risk_details = {"risk_budget_usdt": risk_budget, "size_capped_by_risk": risk_contracts < contracts}
                contracts = min(contracts, risk_contracts)
            if contracts > margin.max_contracts:
                return contracts, "leverage_tier_limit", {
                    "requested_contracts": contracts, "max_contracts_at_leverage": margin.max_contracts,
                    "cross_leverage": margin.leverage, **risk_details,
                }
            if contracts < self.contract.minimum:
                minimum = (self.contract.minimum / lot).to_integral_value(rounding=ROUND_CEILING) * lot
                required_cash = minimum * per_contract
                if margin.risk_fraction is not None:
                    required_cash = max(required_cash, minimum * risk_per_contract / margin.risk_fraction)
                return contracts, "below_minimum_size", {
                    "requested_contracts": contracts, "minimum_contracts": minimum,
                    "available_cash_usdt": self.cash, "minimum_cash_for_entry_usdt": required_cash, **risk_details,
                }
            return contracts, None, {
                "cross_leverage": margin.leverage, "available_cash_usdt": self.cash,
                "entry_notional_usdt": entry * btc * contracts,
                "initial_margin_and_reserved_fees_usdt": per_contract * contracts, **risk_details,
            }

        cost_per_contract = (entry + entry_fee) * btc
        risk_budget = self.risk_budget()
        risk_lots = risk_budget // (risk_per_contract * lot)
        cash_lots = cash // (cost_per_contract * lot)
        contracts = min(risk_lots, cash_lots) * lot
        if contracts < self.contract.minimum:
            reason = "insufficient_margin" if risk_lots * lot >= self.contract.minimum else "below_minimum_size"
            return contracts, reason, {}
        return contracts, None, {
            "risk_budget_usdt": risk_budget, "available_cash_usdt": self.cash,
            "entry_notional_and_fee_usdt": cost_per_contract * contracts, "size_capped_by_cash": cash_lots < risk_lots,
        }

    def make_order(self, signal: Signal) -> None:
        setup = signal.setup
        side = setup.side
        entry, target = map(self.contract.price, (signal.entry, signal.target))
        details = {
            **setup.sweep_details(), "previous_high_ticks": setup.previous_high,
            "previous_low_ticks": setup.previous_low, "mss_close_ms": setup.mss_close,
            "structure_ticks": setup.pivot, "fvg_low_ticks": signal.fvg_low,
            "fvg_high_ticks": signal.fvg_high, "entry_ticks": signal.entry,
            "stop_ticks": setup.stop, "target_ticks": signal.target,
            **signal.liquidity_details(),
        }
        missing_target_reason = self.missing_target_reason
        if self.rules.swing_target:
            missing_target_reason = "no_swing_target"
        if missing_target_reason is not None and signal.target_level is None:
            details["target_ticks"] = None
            self.record("fvg", signal.confirmed, side, missing_target_reason, details)
            return
        reason = "invalid_price_order"
        if setup.stop > 0 and side * (signal.entry - setup.stop) > 0 and side * (signal.target - signal.entry) > 0:
            risk, reward, entry_fee = self.planned_outcome(side, entry, setup.stop, target)
            reward_risk = reward / risk
            details["net_reward_risk"] = reward_risk
            minimum = self.minimum_net_r
            reason = "non_positive_reward" if minimum is None else "reward_risk"
            if reward > 0 and (minimum is None or self.use_split_reward_for_entry or reward_risk >= minimum):
                risk_per_contract = risk * self.contract.btc_per_contract
                contracts, rejection, sizing_details = self.size_order(entry, entry_fee, risk_per_contract)
                details.update(sizing_details)
                if rejection is not None:
                    reason = rejection
                else:
                    first_take = Decimal(0)
                    unsplit_target = None
                    second = signal.second_target
                    lot = self.contract.lot
                    if second is not None and side * (second - signal.target) > 0:
                        requested = (contracts // lot * self.first_take_pct // 100) * lot
                        proposed = requested
                        if self.adjust_first_take_for_entry:
                            min_lots = (self.contract.minimum / lot).to_integral_value(rounding=ROUND_CEILING)
                            proposed = min(proposed, contracts - min_lots * lot)
                        if min(proposed, contracts - proposed) >= self.contract.minimum:
                            first_take = proposed
                        elif self.unsplit_uses_second_target:
                            unsplit_target = second
                            _, reward, _ = self.planned_outcome(side, entry, setup.stop, self.contract.price(second))
                            reward_risk = reward / risk
                    if self.use_split_reward_for_entry:
                        if first_take and second is not None:
                            _, second_reward, _ = self.planned_outcome(
                                side, entry, setup.stop, self.contract.price(second),
                            )
                            planned_reward = first_take * reward + (contracts - first_take) * second_reward
                            planned_risk = contracts * risk
                            reward_risk = planned_reward / planned_risk
                            if (self.adjust_first_take_for_entry and minimum is not None
                                    and reward_risk < minimum and second_reward > reward):
                                # The first target consumes some of the reward available at the second target.
                                surplus = contracts * second_reward - minimum * planned_risk
                                reward_per_lot = (second_reward - reward) * lot
                                allowed = (surplus // reward_per_lot) * lot
                                if self.contract.minimum <= allowed < first_take:
                                    first_take = allowed
                                    planned_reward = first_take * reward + (contracts - first_take) * second_reward
                                    reward_risk = planned_reward / planned_risk
                            if first_take < requested:
                                details["requested_first_take_contracts"] = requested
                        details["weighted_net_reward_risk"] = reward_risk
                    if minimum is None or reward_risk >= minimum:
                        self.order = Order(signal, contracts, risk_per_contract * contracts, reward_risk,
                                           first_take, unsplit_target)
                        details.update(contracts=contracts, expected_risk_usdt=self.order.expected_risk)
                        if first_take:
                            details["first_take_contracts"] = first_take
                        if unsplit_target is not None:
                            details.update(unsplit_target_ticks=unsplit_target, unsplit_net_reward_risk=reward_risk)
                        reason = "order_placed"
        self.record("fvg", signal.confirmed, side, reason, details)

    def cancel_order(self, time: int, reason: str, **details: int) -> None:
        if self.order is not None:
            signal = self.order.signal
            self.record("order_cancelled", time, signal.setup.side, reason,
                        {"signal_ms": signal.confirmed, **details})
            self.order = None

    def censor(self, time: int, reason: str) -> None:
        self.strategy.cancel(time, reason)
        self.cancel_order(time, reason)
        if self.position is not None:
            signal = self.position.order.signal
            partial = self.position.first_exit
            details = {"signal_ms": signal.confirmed, "filled_at_ms": self.position.filled_at}
            if partial is not None:
                fees = partial.fee + partial.entry_fee
                details.update(realized_partial_pnl_usdt=partial.gross - fees,
                               realized_partial_fees_usdt=fees)
            self.record("position_censored", time, signal.setup.side, reason,
                        details)
            self.position = None

    def close(self, time: int, reason: str, ticks: int) -> None:
        position = self.position
        assert position is not None
        order = position.order
        signal, setup = order.signal, order.signal.setup
        side = setup.side
        base = position.remaining * self.contract.btc_per_contract
        entry = self.contract.price(signal.entry)
        if reason == "target":
            exit_price = self.contract.price(ticks)
            fee = self.costs.maker_bps
        else:
            slip = self.costs.stop_slippage_bps if reason == "stop" else self.costs.time_slippage_bps
            exit_price = self.market_price(ticks, side, slip)
            fee = self.costs.taker_bps
        exit_fee = base * exit_price * fee / BPS
        gross = side * base * (exit_price - entry)
        partial = position.first_exit
        remaining_entry_fee = position.entry_fee - (partial.entry_fee if partial else 0)
        self.cash += gross + position.funding - remaining_entry_fee - exit_fee
        if partial is not None:
            gross += partial.gross
            exit_fee += partial.fee
        pnl = gross + position.funding - position.entry_fee - exit_fee
        trade = {
            "side": "long" if side == LONG else "short", "signal_ms": signal.confirmed,
            "filled_at_ms": position.filled_at, "exit_ms": time, "exit_reason": reason,
            **setup.sweep_details(), "mss_close_ms": setup.mss_close,
            "state_pivot_ticks": setup.pivot, "previous_high_ticks": setup.previous_high,
            "previous_low_ticks": setup.previous_low, "fvg_low_ticks": signal.fvg_low,
            "fvg_high_ticks": signal.fvg_high, "entry_price": entry,
            "stop_price": self.contract.price(setup.stop), "target_price": self.contract.price(order.initial_target),
            "exit_price": exit_price, "contracts": order.quantity, "gross_pnl_usdt": gross,
            "entry_fee_usdt": position.entry_fee, "exit_fee_usdt": exit_fee,
            "funding_usdt": position.funding, "net_pnl_usdt": pnl,
            "expected_risk_usdt": order.expected_risk, "net_r": pnl / order.expected_risk,
            "planned_reward_risk": order.reward_risk, "equity_usdt": self.cash,
            **signal.liquidity_details(),
        }
        if partial is not None:
            trade.update(first_exit_ms=partial.time, first_exit_price=partial.price,
                         first_exit_contracts=order.first_take_quantity, final_exit_contracts=position.remaining)
        if order.unsplit_target is not None:
            trade["planned_first_target_ticks"] = signal.target
        if position.protection_stop is not None:
            trade["protection_stop_price"] = self.contract.price(position.protection_stop)
        if position.target_override is not None:
            trade["adjusted_target_price"] = self.contract.price(position.target_override)
        self.trades.append(trade)
        self.record("exit", time, side, reason, {
            "signal_ms": signal.confirmed, "net_pnl_usdt": pnl,
        })
        self.position = None

    def take_target(self, time: int, ticks: int) -> None:
        position = self.position
        assert position is not None
        order = position.order
        if position.first_exit is not None or not order.first_take_quantity:
            self.close(time, "target", ticks)
            return
        base = order.first_take_quantity * self.contract.btc_per_contract
        signal = order.signal
        price = self.contract.price(ticks)
        gross = signal.setup.side * base * self.contract.price(ticks - signal.entry)
        fee = base * price * self.costs.maker_bps / BPS
        entry_fee = base * self.contract.price(signal.entry) * self.costs.maker_bps / BPS
        self.cash += gross - fee - entry_fee
        position.first_exit = PartialExit(time, price, gross, fee, entry_fee)
        self.record("partial_exit", time, signal.setup.side, "target",
                    {"signal_ms": signal.confirmed, "contracts": order.first_take_quantity, "price": price})

    def execute(self, bar: Bar, funding: tuple[Decimal, Decimal] | None,
                *, deadline: int | None = None, order_deadline: int | None = None,
                post_only_entry: bool = False) -> None:
        through = self.costs.limit_through_ticks
        now = bar.ts + MINUTE
        if self.position is not None:
            position = self.position
            setup = position.order.signal.setup
            if funding is not None:
                rate, mark = funding
                cashflow = -setup.side * rate * mark * position.remaining * self.contract.btc_per_contract
                position.funding += cashflow
                self.record("funding", bar.ts, setup.side, "settled", {
                    "signal_ms": position.order.signal.confirmed, "realized_rate": rate,
                    "mark_price": mark, "cashflow_usdt": cashflow,
                })
            outcome = exit_ticks(position, bar, through, deadline)
            if outcome is not None:
                time, reason, ticks = outcome
                if reason != "target":
                    self.close(*outcome)
                else:
                    self.take_target(time, ticks)
                    if self.position is not None:
                        if time == bar.ts:
                            remainder = exit_ticks(position, bar, through, deadline)
                            if remainder is not None:
                                self.close(*remainder)
                        elif touches_target(bar, setup.side, position.target, through):
                            self.close(now, "target", position.target)
            return

        order = self.order
        if order is None:
            return
        signal = order.signal
        setup = signal.setup
        if bar.ts < signal.confirmed:
            return
        if order_deadline is not None and bar.ts >= order_deadline:
            self.cancel_order(bar.ts, "session_end")
            return
        side, invalidation_price = setup.side, signal.target
        if side * (bar.open - invalidation_price) >= 0:
            self.cancel_order(bar.ts, "price_invalidation")
            return
        if post_only_entry and bar.ts == signal.confirmed and side * (signal.entry - bar.open) > 0:
            # Minute OHLC lacks quotes. Use a strict opening trade through the new limit to model rejection.
            self.cancel_order(bar.ts, "post_only_cross", opening_ticks=bar.open, entry_ticks=signal.entry)
            return
        entry_through = self.costs.entry_through_ticks
        if entry_through is None:
            entry_through = through
        order_filled = (
            bar.low <= signal.entry - entry_through if side == LONG
            else bar.high >= signal.entry + entry_through
        )
        if order_filled:
            target = order.initial_target
            self.order = None
            base = order.quantity * self.contract.btc_per_contract
            fee = base * self.contract.price(signal.entry) * self.costs.maker_bps / BPS
            at_open = side * (signal.entry - bar.open) >= entry_through
            filled_at = bar.ts if at_open else now
            self.position = Position(order, filled_at, fee)
            self.record("entry", filled_at, side, "filled",
                        {"signal_ms": signal.confirmed, "bar_open_ms": bar.ts})
            if touches_stop(bar, side, setup.stop):
                stop_at_open = side * (bar.open - setup.stop) <= 0
                self.close(bar.ts if stop_at_open else now, "stop",
                           bar.open if stop_at_open else setup.stop)
            # A target at the close follows any intraminute fill. A wick alone needs an opening fill.
            elif (at_open and touches_target(bar, side, target, through)) or side * (bar.close - target) >= through:
                self.take_target(now, target)
                if self.position is not None:
                    remaining_target = self.position.target
                    if ((at_open and touches_target(bar, side, remaining_target, through))
                            or side * (bar.close - remaining_target) >= through):
                        self.close(now, "target", remaining_target)
        elif touches_target(bar, side, invalidation_price) or touches_stop(bar, side, setup.stop):
            self.cancel_order(now, "price_invalidation")

    def equity_at_close(self, close: int) -> Decimal:
        equity = self.cash
        if self.position is not None:
            order = self.position.order
            signal = order.signal
            base = self.position.remaining * self.contract.btc_per_contract
            partial = self.position.first_exit
            remaining_entry_fee = self.position.entry_fee - (partial.entry_fee if partial else 0)
            equity += (signal.setup.side * base * self.contract.price(close - signal.entry)
                       + self.position.funding - remaining_entry_fee)
        return equity

    def mark_equity(self, close: int) -> None:
        equity = self.equity_at_close(close)
        self.peak = max(self.peak, equity)
        self.max_drawdown = max(self.max_drawdown, (self.peak - equity) / self.peak)

    def mark_month_end(self, boundary: int, close: int) -> None:
        self.month_equity[boundary] = self.equity_at_close(close)

    def execute_minute(self, bar: Bar, funding: tuple[Decimal, Decimal] | None,
                       *, flatten: bool = False) -> None:
        self.execute(bar, funding)
        boundary = bar.ts + MINUTE
        if flatten and self.position is not None:
            self.close(boundary, "time", bar.close)
        self.mark_equity(bar.close)
        if boundary in self.month_ends:
            self.mark_month_end(boundary, bar.close)

    def monthly_equity_results(self, months: list[tuple[str, int, int, bool]]) -> list[dict]:
        openings = Counter(
            datetime.fromtimestamp(event["bar_open_ms"] // 1000, UTC).strftime("%Y-%m")
            for event in self.events if event["event"] == "entry"
        )
        gaps = [(event["time_ms"], event["until_ms"])
                for event in self.events if event["event"] == "data_gap"]
        results = []
        for month, begin, end, full in months:
            opening = self.month_equity.get(begin)
            closing = self.month_equity.get(end)
            valid = (opening is not None and closing is not None
                     and not any(begin < gap_end and gap_start < end for gap_start, gap_end in gaps))
            net = closing - opening if valid else None
            results.append({
                "month": month, "start_ms": begin, "end_exclusive_ms": end, "full_month": full,
                "openings": openings[month], "opening_equity_usdt": opening,
                "closing_equity_usdt": closing, "net_pnl_usdt": net,
                "net_return": net / opening if net is not None and opening > 0 else None,
            })
        return results

    def run(self, bars: list[Bar], funding: dict[int, tuple[Decimal, Decimal]],
            warmup: int, start: int, end: int, *, finalize: bool = True) -> dict:
        months = list(monthly_segments(start, end)) if self.track_monthly or self.cross_margin else []
        self.month_ends = {stop for _, _, stop, _ in months}
        self.month_equity = {start: self.initial}
        day_open_at, day_open = start, self.initial
        day_minutes = 0
        daily_returns = []
        expected = warmup
        replay_minutes = 0
        for bar in bars:
            if bar.ts >= end:
                break
            if bar.ts != expected:
                self.missing(expected, bar.ts, start)
            expected = bar.ts + MINUTE
            enabled = bar.ts >= start
            busy_at_open = self.order is not None or self.position is not None
            if enabled:
                replay_minutes += 1
                self.execute_minute(bar, funding.get(bar.ts), flatten=finalize and bool(months) and expected == end)
                day_minutes += 1
                if expected % DAY == 0:
                    day_close = self.equity_at_close(bar.close)
                    if day_minutes == DAY // MINUTE and day_open_at == expected - DAY and day_open > 0:
                        daily_returns.append(day_close / day_open - 1)
                    day_open_at, day_open = expected, day_close
                    day_minutes = 0

            self.update_strategy(bar, enabled and (not finalize or not months or expected < end), busy_at_open)

        if expected < end:
            self.missing(expected, end, start)
        if finalize:
            self.censor(end, "window_end")
        trades = len(self.trades)
        pnl = self.cash - self.initial
        wins = sum(trade["net_pnl_usdt"] > 0 for trade in self.trades)
        closed_fees = sum(trade["entry_fee_usdt"] + trade["exit_fee_usdt"] for trade in self.trades)
        censored_fees = sum(event.get("realized_partial_fees_usdt", 0) for event in self.events)
        full_days = max(0, end // DAY - (start + DAY - 1) // DAY)
        valid_daily_returns = daily_returns if len(daily_returns) == full_days else []
        return {
            "start_ms": start, "end_exclusive_ms": end, "minutes": replay_minutes,
            "missing_minutes": (end - start) // MINUTE - replay_minutes,
            "fvg_signals": sum(count for stage, count in self.counts.items() if stage.startswith("fvg.")),
            "orders": self.counts["fvg.order_placed"], "fills": self.counts["entry.filled"],
            "cash_capped_orders": sum(bool(event.get("size_capped_by_cash")) for event in self.events),
            "closed_trades": trades, "winning_trades": wins, "win_rate": wins / trades if trades else None,
            "average_net_r": sum(trade["net_r"] for trade in self.trades) / trades if trades else None,
            "initial_equity_usdt": self.initial, "ending_equity_usdt": self.cash,
            "net_pnl_usdt": pnl, "net_return": pnl / self.initial,
            "max_minute_close_drawdown": self.max_drawdown,
            "full_utc_days": full_days,
            "utc_days_with_valid_return": len(daily_returns),
            "average_daily_net_return": mean(valid_daily_returns) if valid_daily_returns else None,
            "median_daily_net_return": median(valid_daily_returns) if valid_daily_returns else None,
            "best_daily_net_return": max(valid_daily_returns, default=None),
            "worst_daily_net_return": min(valid_daily_returns, default=None),
            "total_fees_usdt": closed_fees + censored_fees,
            "total_funding_usdt": sum(trade["funding_usdt"] for trade in self.trades),
            "event_counts": dict(sorted(self.counts.items())),
            **({"monthly_equity": self.monthly_equity_results(months)} if months else {}),
        }

    def update_strategy(self, bar: Bar, enabled: bool, busy_at_open: bool) -> None:
        open_bias = self.higher_swings.bias
        higher = self.four.push(bar)
        if higher is not None:
            self.higher_swings.push(higher)
        close_bias = self.higher_swings.bias
        now = bar.ts + MINUTE
        if self.order is not None:
            signal = self.order.signal
            if now % DAY == 0:
                self.cancel_order(now, "utc_day_changed")
            elif close_bias != signal.setup.side:
                self.cancel_order(now, "bias_changed")
            elif now - signal.confirmed >= 30 * MINUTE:
                self.cancel_order(now, "order_timeout")

        if bar.ts % FIVE == 0:
            self.five_busy_at_open = busy_at_open
        five = self.five.push(bar)
        quarter_hour = self.fifteen.push(bar) if self.fifteen is not None else None
        if five is not None:
            signal = self.strategy.on_bar(
                five, prior_day=self.prior_day, open_bias=open_bias,
                close_bias=close_bias, enabled=enabled,
                busy=self.five_busy_at_open or self.order is not None or self.position is not None,
                quarter_hour=quarter_hour,
            )
            if signal is not None:
                self.make_order(signal)
        daily = self.daily.push(bar)
        if daily is not None:
            self.prior_day = daily

    def missing(self, first: int, next_available: int, start: int) -> None:
        self.censor(first, "data_gap")
        if next_available > start:
            self.record("data_gap", max(first, start), None, "missing_minutes",
                        {"until_ms": next_available})
        self.reset_structure()
