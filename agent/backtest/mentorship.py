"""A BTC replay of the sweep, displacement and FVG model taught in ICT 2022."""

from collections import deque
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from enum import Enum
from zoneinfo import ZoneInfo

from .ict import DAY, FIFTEEN, LONG, MINUTE, SHORT, Aggregate, Bar, LiquidityLevel, Rules, Setup, Signal, Swings, fvg_entry
from .replay import BPS, Contract, Costs, CrossMarginSizing, Replay

TWO = 2 * MINUTE
LOCAL_LEVEL_LIFETIME = 120 * MINUTE
EQUAL_TOLERANCE_TICKS = 2
STRUCTURAL_LEVEL_LIFETIME = DAY
NEW_YORK_FLAT_HOUR = 16
SWEEP_SOURCES = frozenset({"prior_day", "prior_week", "london", "asia", "new_york",
                           "relative_equal", "swing_15m"})
NEW_YORK = ZoneInfo("America/New_York")


class MentorshipProfile(Enum):
    STRUCTURE = "structure"
    DAILY_DRAW = "daily-draw"
    DAILY_PARTIAL = "daily-partial"
    DAILY_MIDPOINT = "daily-midpoint"
    DAILY_SWING = "daily-swing"
    DAILY_DISPLACEMENT = "daily-displacement"

    @property
    def entry_sweep_sources(self) -> frozenset[str]:
        return frozenset({"swing_15m"}) if self is MentorshipProfile.DAILY_SWING else SWEEP_SOURCES


DEFAULT_MENTORSHIP_PROFILE = MentorshipProfile.DAILY_DISPLACEMENT


def local_ms(day: date, hour: int = 0, minute: int = 0) -> int:
    return int(datetime(day.year, day.month, day.day, hour, minute, tzinfo=NEW_YORK).timestamp()) * 1000


@dataclass(frozen=True, slots=True)
class Window:
    source: str
    start: int
    end: int


@dataclass(slots=True)
class PriceRange:
    window: Window
    high: int
    low: int
    next_ms: int
    continuous: bool
    opening: int | None = None
    closing: int | None = None
    duration: int = TWO

    @classmethod
    def start(cls, window: Window, bar: Bar, duration: int = TWO) -> "PriceRange":
        return cls(window, bar.high, bar.low, bar.ts + duration, bar.ts == window.start,
                   bar.open, bar.close, duration)

    def update(self, bar: Bar) -> None:
        self.continuous &= bar.ts == self.next_ms
        self.next_ms = bar.ts + self.duration
        self.high = max(self.high, bar.high)
        self.low = min(self.low, bar.low)
        self.closing = bar.close

    @property
    def complete(self) -> bool:
        return self.continuous and self.next_ms == self.window.end

    @property
    def expansion_side(self) -> int:
        if not self.complete or self.opening is None or self.closing is None:
            return 0
        if self.closing > self.opening and 2 * self.closing > self.high + self.low:
            return LONG
        if self.closing < self.opening and 2 * self.closing < self.high + self.low:
            return SHORT
        return 0

    def levels(self, expires: int) -> list["Pool"]:
        if not self.complete:
            return []
        return [Pool(side, price, self.window.start, self.window.end, expires, self.window.source)
                for side, price in ((LONG, self.low), (SHORT, self.high))]


@dataclass(slots=True)
class Pool:
    side: int
    price: int
    pivot: int
    confirmed: int
    expires: int
    source: str
    touched: bool = False
    swept: bool = False

    def level(self) -> LiquidityLevel:
        return LiquidityLevel(self.side, self.price, self.pivot, self.confirmed, self.touched)


class MarketRanges:
    def __init__(self) -> None:
        self.day: PriceRange | None = None
        self.week: PriceRange | None = None
        self.session: PriceRange | None = None
        self.prior_day: PriceRange | None = None
        self.prior_week: PriceRange | None = None
        self.windows: tuple[Window, ...] = ()
        self.trade_window: Window | None = None
        self.position_end: int | None = None
        self.trade_day = False

    def update(self, bar: Bar) -> list[Pool]:
        ts = bar.ts
        new_levels = []
        if self.day is None or ts >= self.day.window.end:
            day = datetime.fromtimestamp(ts // 1000, NEW_YORK).date()
            monday = day - timedelta(days=day.weekday())
            day_window = Window("prior_day", local_ms(day), local_ms(day + timedelta(days=1)))
            week_window = Window("prior_week", local_ms(monday), local_ms(monday + timedelta(days=7)))
            if self.day is not None:
                self.prior_day = self.day if self.day.complete else None
                new_levels.extend(self.day.levels(day_window.end))
            if self.week is None or ts >= self.week.window.end:
                if self.week is not None:
                    self.prior_week = self.week if self.week.complete else None
                    new_levels.extend(self.week.levels(week_window.end))
                self.week = PriceRange.start(week_window, bar)
            else:
                self.week.update(bar)
            self.day = PriceRange.start(day_window, bar)
            self.trade_day = day.weekday() < 5
            self.trade_window = Window("new_york", local_ms(day, 8, 30), local_ms(day, 11))
            self.position_end = local_ms(day, NEW_YORK_FLAT_HOUR)
            self.windows = (
                Window("london", local_ms(day, 2), local_ms(day, 5)),
                self.trade_window,
                Window("asia", local_ms(day, 19), local_ms(day, 21)),
            )
        else:
            self.day.update(bar)
            assert self.week is not None
            self.week.update(bar)

        if self.session is not None and ts >= self.session.window.end:
            new_levels.extend(self.session.levels(self.session.window.end + DAY))
            self.session = None
        if self.session is not None:
            self.session.update(bar)
        else:
            for window in self.windows:
                if ts == window.start:
                    self.session = PriceRange.start(window, bar)
                    break
        return new_levels


@dataclass(frozen=True, slots=True)
class Gap:
    side: int
    left: Bar
    impulse: Bar
    low: int
    high: int
    confirmed: int

    def entry_and_stop(self, *, midpoint: bool = False) -> tuple[int, int]:
        entry = fvg_entry(self.side, self.low, self.high, midpoint=midpoint)
        if self.side == LONG:
            anchor = self.impulse.low if self.impulse.low < entry else self.left.low
        else:
            anchor = self.impulse.high if self.impulse.high > entry else self.left.high
        return entry, anchor - self.side

    def touched(self, bar: Bar) -> bool:
        return bar.low <= self.high if self.side == LONG else bar.high >= self.low

    def target_pool(self) -> Pool:
        price = self.high if self.side == LONG else self.low
        return Pool(self.side, price, self.impulse.ts, self.confirmed,
                    self.confirmed + LOCAL_LEVEL_LIFETIME, "fvg")


@dataclass(slots=True)
class Leg:
    side: int
    sweep: Bar
    pool: Pool
    pivot: int
    low: int
    high: int
    reclaimed: bool = False
    mss: int | None = None
    gaps: list[Gap] = field(default_factory=list)

    def observe(self, bar: Bar) -> None:
        self.low = min(self.low, bar.low)
        self.high = max(self.high, bar.high)
        self.reclaimed |= self.side * (bar.close - self.pool.price) > 0


class MentorshipStrategy:
    def __init__(self, record, profile: MentorshipProfile = MentorshipProfile.STRUCTURE) -> None:
        self.record = record
        self.profile = profile
        self.ranges = MarketRanges()
        self.pools: list[Pool] = []
        self.recent: deque[Bar] = deque(maxlen=2)
        self.pivots: dict[int, Pool] = {}
        self.context: Pool | None = None
        self.draw_invalidation: str | None = None
        self.active: Leg | None = None

    @property
    def session_end(self) -> int | None:
        window = self.ranges.trade_window
        return window.end if window is not None else None

    def cancel(self, now: int, reason: str) -> None:
        if self.active is not None:
            self.record("setup_cancelled", now, self.active.side, reason,
                        {"sweep_open_ms": self.active.sweep.ts})
            self.active = None

    def session_context(self, price: int) -> Pool | None:
        if self.profile is not MentorshipProfile.STRUCTURE:
            prior = self.ranges.prior_day
            side = prior.expansion_side if prior is not None else 0
            if side == 0:
                return None
            return min((pool for pool in self.pools
                        if pool.side == -side and pool.source in ("prior_day", "prior_week")
                        and not pool.touched and side * (pool.price - price) > 0),
                       key=lambda pool: abs(pool.price - price), default=None)
        candidates = []
        for price_range in (self.ranges.prior_day, self.ranges.prior_week):
            if price_range is None:
                continue
            distance_from_midpoint = 2 * price - price_range.high - price_range.low
            if distance_from_midpoint == 0:
                continue
            side = LONG if distance_from_midpoint > 0 else SHORT
            candidates.extend(pool for pool in self.pools
                              if pool.source == price_range.window.source and pool.side == side
                              and not pool.touched and side * (price - pool.price) > 0)
        if len({pool.side for pool in candidates}) > 1:
            return None
        return min(candidates, key=lambda pool: abs(pool.price - price), default=None)

    def record_context(self, stage: str, now: int) -> None:
        context = self.context
        self.record(stage, now, -context.side if context else None,
                    "draw_selected" if context else "no_draw",
                    {"target_ticks": context.price if context else None,
                     "source": context.source if context else None})

    def crossed_pools(self, bar: Bar, last_minute: Bar | None = None) -> list[Pool]:
        remaining, crossed = [], []
        for pool in self.pools:
            if bar.ts >= pool.expires:
                continue
            observed = bar
            if pool.confirmed > bar.ts:
                # A 15m close can fall between the two minutes of this candle.
                if last_minute is None or pool.confirmed > last_minute.ts:
                    remaining.append(pool)
                    continue
                observed = last_minute
            extreme = observed.low if pool.side == LONG else observed.high
            distance = pool.side * (extreme - pool.price)
            pool.touched |= distance <= 0
            if distance < 0 and pool.source != "fvg":
                pool.swept = True
                if pool.confirmed <= bar.ts and pool.source in SWEEP_SOURCES:
                    crossed.append(pool)
            elif distance > 0 or pool.source != "fvg":
                remaining.append(pool)
        self.pools = remaining
        return crossed

    def confirm_local_structure(self, bar: Bar) -> Gap | None:
        if len(self.recent) < 2:
            return None
        left, center = self.recent
        now = bar.ts + TWO
        for side, price, swing in (
            (LONG, center.low, center.low < min(left.low, bar.low)),
            (SHORT, center.high, center.high > max(left.high, bar.high)),
        ):
            if swing:
                previous = self.pivots.get(side)
                pivot = Pool(side, price, center.ts, now, now + LOCAL_LEVEL_LIFETIME, "swing")
                self.pivots[side] = pivot
                self.pools.append(pivot)
                if (previous is not None and not previous.swept and previous.expires > now
                        and abs(previous.price - price) <= EQUAL_TOLERANCE_TICKS):
                    outer = min(previous.price, price) if side == LONG else max(previous.price, price)
                    self.pools.append(Pool(side, outer, center.ts, now, pivot.expires, "relative_equal"))
        if left.high < bar.low:
            return Gap(LONG, left, center, left.high, bar.low, now)
        if bar.high < left.low:
            return Gap(SHORT, left, center, bar.high, left.low, now)
        return None

    def on_bar(self, bar: Bar, *, enabled: bool, busy: bool,
               last_minute: Bar | None = None) -> Signal | None:
        self.draw_invalidation = None
        self.pools.extend(self.ranges.update(bar))
        window = self.ranges.trade_window
        assert window is not None
        now = bar.ts + TWO
        if self.ranges.trade_day and bar.ts == window.start:
            self.pools = [pool for pool in self.pools if pool.expires > bar.ts]
            self.context = self.session_context(bar.open)
            if enabled:
                self.record_context("session", bar.ts)

        eligible = enabled and self.ranges.trade_day and window.start <= bar.ts < now < window.end
        context = self.context
        pivot = None
        if eligible and not busy and self.active is None and context is not None:
            pivot = next((pool for pool in reversed(self.pools) if pool.source == "swing"
                          and pool.side == context.side and pool.expires > bar.ts), None)
        crossed = self.crossed_pools(bar, last_minute)
        gap = self.confirm_local_structure(bar)
        if gap is not None:
            self.pools.append(gap.target_pool())
        previous_close = self.recent[-1].close if self.recent else bar.open
        self.recent.append(bar)

        if not eligible:
            self.cancel(now, "session_end")
            return None
        if context is not None:
            counter_sweep = any(pool.side == context.side and pool.side * (bar.close - pool.price) > 0
                                for pool in crossed)
            if context.expires <= now:
                self.draw_invalidation = "draw_expired"
                self.pools = [pool for pool in self.pools if pool.expires > now]
            elif context.touched:
                self.draw_invalidation = "draw_reached"
            elif counter_sweep:
                self.draw_invalidation = "opposite_sweep"
            if self.draw_invalidation is not None:
                self.cancel(now, self.draw_invalidation)
            else:
                if busy:
                    return None
                if self.active is None:
                    self.start_leg(bar, crossed, pivot, -context.side)
                if self.active is not None:
                    return self.advance_leg(bar, gap, previous_close)

        # A draw selected at the close is first eligible on the following candle.
        self.context = self.session_context(bar.close)
        if self.context is not context:
            self.record_context("context", now)
        return None

    def start_leg(self, bar: Bar, crossed: list[Pool], pivot: Pool | None, side: int) -> None:
        sources = self.profile.entry_sweep_sources
        pool = min((pool for pool in crossed if pool.side == side and pool.source in sources),
                   key=lambda item: (item.source == "swing_15m", -side * item.price, -item.confirmed),
                   default=None)
        if pool is not None and pivot is not None:
            self.active = Leg(side, bar, pool, pivot.price, bar.low, bar.high)
            self.record("first_sweep", bar.ts + TWO, side, "accepted",
                        {"sweep_open_ms": bar.ts, "sweep_level_ticks": pool.price,
                         "sweep_source": pool.source, "structure_ticks": pivot.price})

    def advance_leg(self, bar: Bar, gap: Gap | None, previous_close: int) -> Signal | None:
        leg = self.active
        assert leg is not None
        side, now = leg.side, bar.ts + TWO
        if leg.mss is not None and (bar.low < leg.low if side == LONG else bar.high > leg.high):
            self.cancel(now, "price_invalidation")
            return None
        if self.profile is MentorshipProfile.DAILY_DISPLACEMENT:
            return self.advance_displacement(leg, bar, gap, previous_close, now)
        leg.observe(bar)
        leg.gaps = [candidate for candidate in leg.gaps if not candidate.touched(bar)]
        if gap is not None and gap.side == side and gap.impulse.ts >= leg.sweep.ts:
            leg.gaps.append(gap)
        if leg.mss is None:
            if (leg.reclaimed and side * (bar.close - leg.pivot) > 0
                    and side * (bar.close - bar.open) > 0):
                self.confirm_mss(leg, now)
        if leg.mss is not None:
            return self.select_signal(leg, now)
        return None

    def confirm_mss(self, leg: Leg, now: int) -> None:
        leg.mss = now
        self.record("mss", now, leg.side, "confirmed",
                    {"sweep_open_ms": leg.sweep.ts, "structure_ticks": leg.pivot})

    def advance_displacement(self, leg: Leg, bar: Bar, gap: Gap | None,
                             previous_close: int, now: int) -> Signal | None:
        side, pivot = leg.side, leg.pivot
        if leg.mss is None:
            leg.observe(bar)
            if (bar.ts > leg.sweep.ts and leg.reclaimed
                    and side * (previous_close - pivot) <= 0 < side * (bar.close - pivot)
                    and side * (bar.close - bar.open) > 0):
                self.confirm_mss(leg, now)
            return None
        if (gap is None or gap.side != side or gap.impulse.ts + TWO != leg.mss
                or not gap.impulse.low <= gap.low < gap.high <= gap.impulse.high
                or not leg.low <= gap.low < gap.high <= leg.high
                or side * (bar.close - pivot) <= 0):
            self.cancel(now, "displacement_fvg_unconfirmed")
            return None
        leg.gaps.append(gap)
        signal = self.select_signal(leg, now)
        if signal is None:
            self.cancel(now, "fvg_outside_entry_zone")
        return signal

    def select_signal(self, leg: Leg, now: int) -> Signal | None:
        prior = self.ranges.prior_day
        context = self.context
        if prior is None or context is None:
            return None
        side = leg.side
        midpoint_twice = leg.low + leg.high
        for gap in leg.gaps:
            entry, stop = gap.entry_and_stop(midpoint=self.profile is MentorshipProfile.DAILY_MIDPOINT)
            if side * (2 * entry - midpoint_twice) >= 0:
                continue
            if self.profile is not MentorshipProfile.STRUCTURE:
                stop = min(stop, leg.low - 1) if side == LONG else max(stop, leg.high + 1)
                target, second = context, None
                if self.profile is MentorshipProfile.DAILY_PARTIAL:
                    internal = min(
                        (pool for pool in self.pools if pool.side == -side and not pool.touched
                         and pool.expires > now and pool.confirmed <= now
                         and side * (context.price - pool.price) > 0
                         and side * (pool.price - entry) >= abs(entry - stop)),
                        key=lambda pool: side * pool.price, default=None,
                    )
                    if internal is not None:
                        target, second = internal, context
            else:
                candidates = sorted(
                    (pool for pool in self.pools if pool.side == -side and not pool.touched
                     and pool.expires > now and side * (2 * pool.price - midpoint_twice) > 0
                     and side * (pool.price - entry) > 0),
                    key=lambda pool: (side * pool.price, pool.source),
                )
                target = candidates[0] if candidates else None
                second = next((pool for pool in candidates[1:] if pool.source in SWEEP_SOURCES
                               and target is not None and side * (pool.price - target.price) > 0), None)
            setup = Setup(side, leg.sweep, prior.high, prior.low, leg.pivot, stop,
                          context.price, sweep_level=leg.pool.level(), mss_close=leg.mss)
            details = {"sweep_source": leg.pool.source, "context_source": context.source,
                       "context_target_ticks": context.price, "target_source": target.source if target else None,
                       "second_target_source": second.source if second else None,
                       "displacement_low_ticks": leg.low, "displacement_high_ticks": leg.high,
                       "gap_confirmed_ms": gap.confirmed}
            self.active = None
            return Signal(setup, now, gap.low, gap.high, entry, target.level() if target else None,
                          details, second_target_level=second.level() if second else None)
        return None


class MentorshipReplay(Replay):
    minimum_net_r = None
    missing_target_reason = "no_liquidity_target"
    track_monthly = True

    def __init__(self, contract: Contract, costs: Costs, initial: Decimal, rules: Rules = Rules(),
                 *, profile: MentorshipProfile = DEFAULT_MENTORSHIP_PROFILE,
                 cross_margin: CrossMarginSizing | None = None,
                 protect_r: Decimal | None = None,
                 minimum_net_r: Decimal | None = None) -> None:
        if protect_r is not None and (not protect_r.is_finite() or protect_r <= 0):
            raise ValueError("Protection trigger must be a finite positive R")
        if minimum_net_r is not None and (not minimum_net_r.is_finite() or minimum_net_r <= 0):
            raise ValueError("Minimum net reward-to-risk ratio must be finite and positive")
        self.profile = profile
        self.protect_r = protect_r
        self.minimum_net_r = minimum_net_r
        super().__init__(contract, costs, initial, rules, cross_margin=cross_margin)

    def reset_structure(self) -> None:
        self.two = Aggregate(TWO)
        self.fifteen = Aggregate(FIFTEEN)
        self.structural_swings = Swings()
        self.two_busy_at_open = False
        self.strategy = MentorshipStrategy(self.record, self.profile)

    def execute(self, bar: Bar, funding: tuple[Decimal, Decimal] | None) -> None:
        session_end = self.strategy.session_end
        context = self.strategy.context
        if (self.order is not None and context is not None and context.expires <= bar.ts
                and (session_end is None or bar.ts < session_end)):
            self.cancel_order(bar.ts, "draw_expired")
        super().execute(bar, funding, order_deadline=session_end,
                        deadline=self.strategy.ranges.position_end)
        if self.protect_r is not None and self.position is not None:
            self.protect_position(bar, self.protect_r)

    def protect_position(self, bar: Bar, trigger_r: Decimal) -> None:
        position = self.position
        assert position is not None
        if position.protection_stop is not None:
            return
        signal = position.order.signal
        entry, side = signal.entry, signal.setup.side
        if side * (bar.close - entry) < trigger_r * abs(entry - signal.setup.stop):
            return
        direction = ROUND_CEILING if side == LONG else ROUND_FLOOR
        maker, taker = self.costs.maker_bps / BPS, self.costs.taker_bps / BPS
        slip = self.costs.stop_slippage_bps / BPS
        fill = (entry * (1 + side * maker) / (1 - side * taker)).to_integral_value(rounding=direction)
        stop = int((fill / (1 - side * slip)).to_integral_value(rounding=direction))
        if side * (bar.close - stop) > 0:
            position.protection_stop = stop
            self.record("stop_moved", bar.ts + MINUTE, side, "protect_entry",
                        {"signal_ms": signal.confirmed, "stop_ticks": stop, "close_ticks": bar.close})

    def update_strategy(self, bar: Bar, enabled: bool, busy_at_open: bool) -> None:
        if bar.ts % TWO == 0:
            self.two_busy_at_open = busy_at_open
        higher = self.fifteen.push(bar)
        if higher is not None and (pivot := self.structural_swings.push(higher)) is not None:
            center, high, low = pivot
            confirmed = higher.ts + FIFTEEN
            for side, price, known in ((LONG, center.low, low), (SHORT, center.high, high)):
                if known:
                    self.strategy.pools.append(Pool(side, price, center.ts, confirmed,
                                                    confirmed + STRUCTURAL_LEVEL_LIFETIME, "swing_15m"))
        two = self.two.push(bar)
        if two is not None:
            busy = self.two_busy_at_open or self.order is not None or self.position is not None
            previous = self.strategy.context
            signal = self.strategy.on_bar(two, enabled=enabled, busy=busy, last_minute=bar)
            if self.order is not None:
                invalidation = self.strategy.draw_invalidation
                if invalidation is not None:
                    self.cancel_order(two.ts + TWO, invalidation)
                elif self.strategy.context is not previous:
                    self.cancel_order(two.ts + TWO, "draw_changed")
            if signal is not None:
                self.make_order(signal)
