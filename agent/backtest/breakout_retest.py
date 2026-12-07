"""Research replay for volatility compression followed by a range retest."""

from collections import deque
from dataclasses import dataclass, replace
from decimal import Decimal

from .ict import LONG, MINUTE, SHORT, Bar, Setup, Signal
from .replay import Contract, Costs, CrossMarginSizing, Replay


@dataclass(frozen=True, slots=True)
class BreakoutRules:
    range_bars: int = 12
    volatility_bars: int = 96
    max_range_atr: int = 5
    reward_multiple: int = 3
    fade: bool = False
    risk_fraction: Decimal = Decimal("0.01")
    drawdown_budget: Decimal = Decimal("0.40")

    def __post_init__(self) -> None:
        if not 2 <= self.range_bars <= self.volatility_bars:
            raise ValueError("The range must fit inside the volatility lookback")
        if min(self.max_range_atr, self.reward_multiple) < 1:
            raise ValueError("The range and reward multiples must be positive")
        if not (self.risk_fraction.is_finite() and self.drawdown_budget.is_finite()
                and 0 < self.risk_fraction < self.drawdown_budget < 1):
            raise ValueError("Invalid risk or drawdown budget")


class BreakoutRetestReplay(Replay):
    minimum_net_r = None

    def __init__(self, contract: Contract, costs: Costs, initial: Decimal, rules: BreakoutRules,
                 *, cross_margin: CrossMarginSizing) -> None:
        self.breakout = rules
        super().__init__(contract, costs, initial, cross_margin=cross_margin)

    def reset_structure(self) -> None:
        super().reset_structure()
        self.candles: deque[Bar] = deque(maxlen=self.breakout.range_bars)
        self.ranges: deque[int] = deque(maxlen=self.breakout.volatility_bars)
        self.range_sum = 0

    def detect(self, bar: Bar, now: int) -> Signal | None:
        rules = self.breakout
        high = max(candle.high for candle in self.candles)
        low = min(candle.low for candle in self.candles)
        count = rules.volatility_bars
        if (high - low) * count > rules.max_range_atr * self.range_sum:
            return None
        # Use fully closed reference candles. The setup candle is excluded from ATR and the range.
        atr = (self.range_sum + count - 1) // count
        if atr == 0 or bar.high - bar.low > 3 * atr:
            return None
        if rules.fade:
            if bar.high > high and low < bar.close < high and bar.close < bar.open and bar.low >= low:
                side, entry, stop = SHORT, high, bar.high + atr
            elif bar.low < low < bar.close < high and bar.close > bar.open and bar.high <= high:
                side, entry, stop = LONG, low, bar.low - atr
            else:
                return None
        elif bar.close > high and bar.close - bar.open >= max(1, atr // 2):
            side, entry, stop = LONG, high, high - 2 * atr
        elif bar.close < low and bar.open - bar.close >= max(1, atr // 2):
            side, entry, stop = SHORT, low, low + 2 * atr
        else:
            return None
        target = entry + rules.reward_multiple * (entry - stop)
        if min(stop, target) <= 0:
            return None
        setup = Setup(side, None, high, low, entry, stop, target)
        return Signal(setup, now, low, high, entry, model_details={"prior_atr_ticks": atr})

    def update_strategy(self, bar: Bar, enabled: bool, busy_at_open: bool) -> None:
        now = bar.ts + MINUTE
        if self.order is not None and now >= self.order.signal.confirmed + 30 * MINUTE:
            self.cancel_order(now, "order_timeout")
        candle = self.five.push(bar)
        if candle is None:
            return
        if enabled and not (busy_at_open or self.order or self.position) and len(self.ranges) == self.ranges.maxlen:
            signal = self.detect(candle, now)
            if signal is not None:
                self.make_order(signal)
        previous = self.candles[-1].close if self.candles else candle.open
        true_range = max(candle.high, previous) - min(candle.low, previous)
        if len(self.ranges) == self.ranges.maxlen:
            self.range_sum -= self.ranges[0]
        self.ranges.append(true_range)
        self.range_sum += true_range
        self.candles.append(candle)

    def execute(self, bar: Bar, funding: tuple[Decimal, Decimal] | None) -> None:
        super().execute(bar, funding, post_only_entry=True)
        if self.position is not None and self.equity_at_close(bar.close) <= self.drawdown_floor():
            self.position.market_exit_on_open = "drawdown_exit"

    def drawdown_floor(self) -> Decimal:
        return self.peak * (1 - self.breakout.drawdown_budget)

    def size_order(self, entry: Decimal, entry_fee: Decimal,
                   risk_per_contract: Decimal) -> tuple[Decimal, str | None, dict]:
        remaining_budget = self.cash - self.drawdown_floor()
        if remaining_budget <= 0:
            return Decimal(0), "drawdown_budget_exhausted", {"available_cash_usdt": self.cash}
        margin = self.cross_margin
        assert margin is not None
        risk_fraction = min(self.breakout.risk_fraction, remaining_budget / self.cash)
        self.cross_margin = replace(margin, risk_fraction=risk_fraction)
        try:
            return super().size_order(entry, entry_fee, risk_per_contract)
        finally:
            self.cross_margin = margin
