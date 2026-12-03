"""ICT sweep, displacement and FVG signals. Prices are integer contract ticks."""

from collections import deque
from dataclasses import dataclass
from statistics import median

MINUTE = 60_000
FIVE = 5 * MINUTE
FIFTEEN = 15 * MINUTE
H4 = 240 * MINUTE
DAY = 1440 * MINUTE
LONG, SHORT = 1, -1


def fvg_entry(side: int, low: int, high: int, *, midpoint: bool = False) -> int:
    if midpoint:
        return (low + high + int(side == SHORT)) // 2
    inside_tick = int(high - low > 1)
    return high - inside_tick if side == LONG else low + inside_tick


@dataclass(frozen=True, slots=True)
class Bar:
    ts: int
    open: int
    high: int
    low: int
    close: int

    @property
    def body(self) -> int:
        return abs(self.close - self.open)


class Aggregate:
    def __init__(self, duration: int) -> None:
        self.duration = duration
        self.bar: Bar | None = None

    def push(self, minute: Bar) -> Bar | None:
        if minute.ts % self.duration == 0:
            self.bar = minute
        elif self.bar is not None:
            old = self.bar
            self.bar = Bar(
                old.ts, old.open, max(old.high, minute.high),
                min(old.low, minute.low), minute.close,
            )
        if (minute.ts + MINUTE) % self.duration == 0:
            finished, self.bar = self.bar, None
            return finished
        return None


class Swings:
    def __init__(self) -> None:
        self.bars: deque[Bar] = deque(maxlen=5)
        self.highs: deque[int] = deque(maxlen=2)
        self.lows: deque[int] = deque(maxlen=2)

    def push(self, bar: Bar) -> tuple[Bar, bool, bool] | None:
        self.bars.append(bar)
        if len(self.bars) == 5:
            a, b, center, d, e = self.bars
            high = center.high > max(a.high, b.high, d.high, e.high)
            low = center.low < min(a.low, b.low, d.low, e.low)
            if high:
                self.highs.append(center.high)
            if low:
                self.lows.append(center.low)
            return center, high, low
        return None

    @property
    def bias(self) -> int:
        if len(self.highs) == len(self.lows) == 2:
            if self.highs[1] > self.highs[0] and self.lows[1] > self.lows[0]:
                return LONG
            if self.highs[1] < self.highs[0] and self.lows[1] < self.lows[0]:
                return SHORT
        return 0


@dataclass(frozen=True, slots=True)
class Rules:
    swing_sweep: bool = False
    swing_target: bool = False


@dataclass(slots=True)
class LiquidityLevel:
    side: int
    price: int
    pivot_ms: int
    confirmed_ms: int
    touched: bool = False


class IntradayLiquidity:
    """Track confirmed swing levels for up to 24 hours from the pivot's open."""

    def __init__(self) -> None:
        self.swings = Swings()
        self.levels: list[LiquidityLevel] = []

    def update(self, bar: Bar, quarter_hour: Bar | None) -> list[LiquidityLevel]:
        crossed = []
        remaining = []
        for level in self.levels:
            if bar.ts - level.pivot_ms >= DAY:
                continue
            extreme = bar.low if level.side == LONG else bar.high
            distance = level.side * (extreme - level.price)
            if distance < 0:
                crossed.append(level)
            else:
                level.touched |= distance == 0
                remaining.append(level)
        self.levels = remaining

        # Confirm after processing this 5m candle against the levels available at its open.
        if quarter_hour is not None:
            pivot = self.swings.push(quarter_hour)
            if pivot is not None:
                center, high, low = pivot
                confirmed = quarter_hour.ts + FIFTEEN
                if high:
                    self.levels.append(LiquidityLevel(SHORT, center.high, center.ts, confirmed))
                if low:
                    self.levels.append(LiquidityLevel(LONG, center.low, center.ts, confirmed))
        return crossed

    def nearest_target(self, side: int, entry: int, now: int) -> LiquidityLevel | None:
        return min(
            (level for level in self.levels if level.side == -side and not level.touched
             and now - level.pivot_ms < DAY and side * (level.price - entry) > 0),
            key=lambda level: (side * level.price, -level.confirmed_ms),
            default=None,
        )


@dataclass(slots=True)
class Setup:
    side: int
    sweep: Bar | None
    previous_high: int
    previous_low: int
    pivot: int
    stop: int
    target: int
    sweep_level: LiquidityLevel | None = None
    mss_close: int | None = None
    gap_left: Bar | None = None

    def sweep_details(self) -> dict:
        sweep = self.sweep
        return {
            "sweep_open_ms": sweep.ts if sweep is not None else None,
            "sweep_low_ticks": sweep.low if sweep is not None else None,
            "sweep_high_ticks": sweep.high if sweep is not None else None,
        }


@dataclass(frozen=True, slots=True)
class Signal:
    setup: Setup
    confirmed: int
    fvg_low: int
    fvg_high: int
    entry: int
    target_level: LiquidityLevel | None = None
    model_details: dict | None = None
    second_target_level: LiquidityLevel | None = None
    second_target_ticks: int | None = None

    @property
    def target(self) -> int:
        return self.target_level.price if self.target_level is not None else self.setup.target

    @property
    def second_target(self) -> int | None:
        level = self.second_target_level
        return level.price if level is not None else self.second_target_ticks

    def liquidity_details(self) -> dict:
        details = dict(self.model_details or {})
        if (level := self.setup.sweep_level) is not None:
            details.update(sweep_level_ticks=level.price, sweep_pivot_ms=level.pivot_ms,
                           sweep_level_confirmed_ms=level.confirmed_ms)
        if (level := self.target_level) is not None:
            details.update(target_pivot_ms=level.pivot_ms, target_level_confirmed_ms=level.confirmed_ms)
        if (level := self.second_target_level) is not None:
            details.update(second_target_ticks=level.price, second_target_pivot_ms=level.pivot_ms,
                           second_target_confirmed_ms=level.confirmed_ms)
        elif self.second_target_ticks is not None:
            details["second_target_ticks"] = self.second_target_ticks
        return details


def touches_stop(bar: Bar, side: int, stop: int) -> bool:
    return bar.low <= stop if side == LONG else bar.high >= stop


def touches_target(bar: Bar, side: int, target: int, through: int = 0) -> bool:
    return bar.high >= target + through if side == LONG else bar.low <= target - through


class ICTStrategy:
    def __init__(self, record, rules: Rules = Rules()) -> None:
        self.record = record
        self.rules = rules
        self.liquidity = IntradayLiquidity() if rules.swing_sweep or rules.swing_target else None
        self.swings = Swings()
        self.recent: deque[Bar] = deque(maxlen=20)
        self.active: Setup | None = None
        self.day: int | None = None
        self.day_high = self.day_low = 0
        self.seen_low = self.seen_high = False

    def on_bar(
        self, bar: Bar, *, prior_day: Bar | None, open_bias: int,
        close_bias: int, enabled: bool, busy: bool, quarter_hour: Bar | None = None,
    ) -> Signal | None:
        """Consume a closed 5m bar and optionally confirm an executable FVG."""
        day = bar.ts // DAY
        if self.day != day:
            self.day = day
            self.day_high, self.day_low = bar.high, bar.low
            self.seen_low = self.seen_high = False

        self.day_high = max(self.day_high, bar.high)
        self.day_low = min(self.day_low, bar.low)

        crossed = self.liquidity.update(bar, quarter_hour) if self.liquidity is not None else []
        existing_setup = self.active is not None
        signal = self.advance(bar, close_bias)
        if prior_day is not None:
            self.observe_sweep(
                bar, prior_day, open_bias, close_bias, enabled, busy or existing_setup, crossed,
            )

        self.swings.push(bar)
        self.recent.append(bar)
        return signal

    def observe_sweep(
        self, bar: Bar, prior: Bar, open_bias: int, close_bias: int,
        enabled: bool, busy: bool, crossed: list[LiquidityLevel],
    ) -> None:
        candidates: list[tuple[int, LiquidityLevel | None]] = []
        if self.rules.swing_sweep:
            for side in (LONG, SHORT):
                level = max(
                    (item for item in crossed if item.side == side and prior.low < item.price < prior.high),
                    key=lambda item: (side * item.price, item.confirmed_ms),
                    default=None,
                )
                if level is not None:
                    candidates.append((side, level))
            both = len(candidates) == 2
        else:
            below, above = bar.low < prior.low, bar.high > prior.high
            if below and not self.seen_low:
                candidates.append((LONG, None))
            if above and not self.seen_high:
                candidates.append((SHORT, None))
            self.seen_low |= below
            self.seen_high |= above
            both = below and above
        if not enabled:
            return
        for side, level in candidates:
            reason = self.start_setup(bar, prior, side, open_bias, close_bias, busy, both, level)
            details = {
                "sweep_open_ms": bar.ts, "sweep_low_ticks": bar.low, "sweep_high_ticks": bar.high,
                "previous_high_ticks": prior.high, "previous_low_ticks": prior.low,
                "structure_ticks": self.active.pivot if reason == "accepted" else None,
            }
            if level is not None:
                details.update(sweep_level_ticks=level.price, sweep_pivot_ms=level.pivot_ms,
                               sweep_level_confirmed_ms=level.confirmed_ms)
            self.record("first_sweep", bar.ts + FIVE, side, reason, details)

    def start_setup(
        self, bar: Bar, prior: Bar, side: int, open_bias: int, close_bias: int,
        busy: bool, both: bool, level: LiquidityLevel | None,
    ) -> str:
        if both:
            return "both_sides_crossed"
        if busy:
            return "busy"
        if open_bias != side or close_bias != side:
            return "bias"
        if (bar.ts + FIVE) % DAY == 0:
            return "utc_day_changed"

        if side == LONG:
            reclaimed = bar.close > (level.price if level is not None else prior.low)
            target_seen = self.day_high >= prior.high
            pivots, stop, target = self.swings.highs, bar.low - 1, prior.high
        else:
            reclaimed = bar.close < (level.price if level is not None else prior.high)
            target_seen = self.day_low <= prior.low
            pivots, stop, target = self.swings.lows, bar.high + 1, prior.low

        if not reclaimed:
            return "no_close_back_inside"
        if target_seen:
            return "target_already_touched"
        if not pivots:
            return "missing_structure"
        pivot = pivots[-1]
        if side * (bar.close - pivot) > 0:
            return "sweep_closed_through_structure"
        self.active = Setup(side, bar, prior.high, prior.low, pivot, stop, target, sweep_level=level)
        return "accepted"

    def cancel(self, time: int, reason: str) -> None:
        if self.active is not None:
            self.record("setup_cancelled", time, self.active.side, reason,
                        {"sweep_open_ms": self.active.sweep.ts})
            self.active = None

    def advance(self, bar: Bar, bias: int) -> Signal | None:
        setup = self.active
        if setup is None:
            return None
        now = bar.ts + FIVE
        if bias != setup.side:
            self.cancel(now, "bias_changed")
        elif now // DAY != setup.sweep.ts // DAY:
            self.cancel(now, "utc_day_changed")
        elif touches_stop(bar, setup.side, setup.stop) or touches_target(bar, setup.side, setup.target):
            self.cancel(now, "price_invalidation")
        elif setup.gap_left is not None:
            self.active = None
            left = setup.gap_left
            low, high = (left.high, bar.low) if setup.side == LONG else (bar.high, left.low)
            if low >= high:
                self.record("setup_cancelled", now, setup.side, "no_fvg",
                            {"sweep_open_ms": setup.sweep.ts})
                return None
            entry = (low + high + (setup.side == SHORT)) // 2
            target_level = None
            if self.rules.swing_target:
                assert self.liquidity is not None
                target_level = self.liquidity.nearest_target(setup.side, entry, now)
            return Signal(setup, now, low, high, entry, target_level)
        elif setup.side * (bar.close - setup.pivot) > 0:
            baseline = median(item.body for item in self.recent) if len(self.recent) == 20 else 0
            if not baseline or setup.side * (bar.close - bar.open) <= 0 or bar.body < 1.5 * baseline:
                self.cancel(now, "no_displacement")
            else:
                setup.gap_left = self.recent[-1]
                setup.mss_close = now
                self.record("mss", now, setup.side, "confirmed",
                            {"sweep_open_ms": setup.sweep.ts, "structure_ticks": setup.pivot})
        elif bar.ts - setup.sweep.ts >= 6 * FIVE:
            self.cancel(now, "mss_timeout")
        return None
