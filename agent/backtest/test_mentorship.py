import unittest
from datetime import date
from decimal import Decimal

from .ict import LONG, MINUTE, SHORT, Bar, LiquidityLevel, Setup, Signal
from .mentorship import (
    TWO, Gap, Leg, MarketRanges, MentorshipProfile, MentorshipReplay, MentorshipStrategy,
    Pool, PriceRange, Window, local_ms,
)
from .replay import Contract, Costs


class MentorshipTests(unittest.TestCase):
    def test_new_york_window_follows_daylight_saving(self):
        winter, summer = date(2026, 1, 6), date(2026, 7, 6)
        utc_day = 1440 * MINUTE
        self.assertEqual(local_ms(winter, 8, 30) % utc_day, 810 * MINUTE)
        self.assertEqual(local_ms(summer, 8, 30) % utc_day, 750 * MINUTE)

    def test_incomplete_day_is_not_published_as_a_prior_range(self):
        ranges = MarketRanges()
        day = date(2026, 7, 6)
        first = local_ms(day, 8, 30)
        self.assertEqual(ranges.update(Bar(first, 110, 140, 90, 110)), [])
        following = local_ms(date(2026, 7, 7))
        self.assertEqual(ranges.update(Bar(following, 105, 109, 101, 107)), [])
        self.assertIsNone(ranges.prior_day)

    def test_daily_draw_uses_the_completed_direction_and_skips_touched_levels(self):
        strategy = MentorshipStrategy(lambda *_: None, MentorshipProfile.DAILY_DRAW)
        day = Window("prior_day", 0, TWO)
        strategy.ranges.prior_day = PriceRange.start(day, Bar(0, 110, 150, 90, 140))
        day_high = Pool(SHORT, 150, 0, TWO, 20 * TWO, "prior_day", touched=True)
        week_high = Pool(SHORT, 170, 0, TWO, 20 * TWO, "prior_week")
        low = Pool(LONG, 90, 0, TWO, 20 * TWO, "prior_day")
        strategy.pools.extend((day_high, week_high, low))
        self.assertIs(strategy.session_context(135), week_high)
        strategy.ranges.prior_day.continuous = False
        self.assertIsNone(strategy.session_context(135))

    def test_daily_swing_only_starts_from_a_confirmed_fifteen_minute_sweep(self):
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                strategy = MentorshipStrategy(lambda *_: None, MentorshipProfile.DAILY_SWING)
                sweep = Bar(2 * TWO, 120, 125, 115, 120)
                pivot = Pool(-side, 120 + side * 10, 0, TWO, 10 * TWO, "swing")
                strategy.pools = [
                    Pool(side, 120 - side * 2, 0, TWO, 10 * TWO, "prior_day"),
                    Pool(side, 120 - side * 3, 0, 3 * TWO, 10 * TWO, "swing_15m"),
                ]
                strategy.start_leg(sweep, strategy.crossed_pools(sweep), pivot, side)
                self.assertIsNone(strategy.active)

                confirmed = Pool(side, 120 - side * 3, 0, TWO, 10 * TWO, "swing_15m")
                strategy.pools = [confirmed, Pool(side, 120 - side * 2, 0, TWO, 10 * TWO, "prior_day")]
                strategy.start_leg(sweep, strategy.crossed_pools(sweep), pivot, side)
                self.assertIs(strategy.active.pool, confirmed)

    def test_daily_draw_protects_the_swept_extreme_and_uses_the_context_target(self):
        cases = (
            (LONG, (100, 160), (116, 121), Bar(TWO, 115, 135, 112, 130), 144, 180, 99),
            (SHORT, (80, 140), (118, 123), Bar(TWO, 127, 128, 114, 116), 95, 60, 141),
        )
        for side, (low, high), (gap_low, gap_high), impulse, near, objective, stop in cases:
            with self.subTest(side=side):
                strategy = MentorshipStrategy(lambda *_: None, MentorshipProfile.DAILY_DRAW)
                strategy.ranges.prior_day = PriceRange.start(
                    Window("prior_day", 0, TWO), Bar(0, 110, 190, 55, 130))
                sweep = Bar(TWO, 115, high, low, 116)
                trigger = Pool(side, 112, 0, TWO, 20 * TWO, "relative_equal")
                strategy.context = Pool(-side, objective, 0, TWO, 20 * TWO, "prior_day")
                strategy.pools.extend((Pool(-side, near, 0, TWO, 20 * TWO, "swing"),
                                       strategy.context))
                gap = Gap(side, sweep, impulse, gap_low, gap_high, 4 * TWO)
                leg = Leg(side, sweep, trigger, 124, low, high, True, 3 * TWO, [gap])
                signal = strategy.select_signal(leg, 4 * TWO)
                self.assertEqual(signal.setup.stop, stop)
                self.assertEqual(signal.target, objective)
                self.assertEqual(signal.model_details["target_source"], "prior_day")
                self.assertIsNone(signal.second_target_level)

    def test_daily_partial_uses_nearest_untouched_one_r_target_on_both_sides(self):
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                def price(ticks):
                    return 120 + side * (ticks - 120)

                strategy = MentorshipStrategy(lambda *_: None, MentorshipProfile.DAILY_PARTIAL)
                window = Window("prior_day", 0, TWO)
                strategy.ranges.prior_day = PriceRange(window, 190, 50, TWO, True)
                now = 5 * TWO
                context = Pool(-side, price(180), 0, TWO, now + TWO, "prior_week")
                strategy.context = context
                strategy.pools.extend((
                    context,
                    Pool(-side, price(136), 0, TWO, now + TWO, "swing"),
                    Pool(-side, price(141), 0, now + TWO, now + 2 * TWO, "swing"),
                    Pool(-side, price(142), 0, TWO, now + TWO, "swing", touched=True),
                    Pool(-side, price(143), 0, TWO, now, "swing"),
                    Pool(-side, price(145), 0, TWO, now + TWO, "swing"),
                    Pool(-side, price(155), 0, TWO, now + TWO, "london"),
                ))
                leg_low, leg_high = sorted(map(price, (100, 160)))
                gap_low, gap_high = sorted(map(price, (116, 121)))
                sweep = Bar(TWO, price(115), leg_high, leg_low, price(116))
                lo, hi = sorted(map(price, (112, 135)))
                impulse = Bar(2 * TWO, price(115), hi, lo, price(130))
                gap = Gap(side, sweep, impulse, gap_low, gap_high, 4 * TWO)
                swept = Pool(side, price(112), 0, TWO, now + TWO, "relative_equal")
                leg = Leg(side, sweep, swept, price(124), leg_low, leg_high, True, 4 * TWO, [gap])
                signal = strategy.select_signal(leg, now)
                self.assertEqual((signal.entry, signal.setup.stop), (120, price(99)))
                self.assertEqual((signal.target, signal.second_target), (price(145), price(180)))
                strategy.pools = [context]
                signal = strategy.select_signal(leg, now)
                self.assertEqual((signal.target, signal.second_target), (price(180), None))

    def test_daily_midpoint_rounds_away_from_market_and_checks_the_actual_entry(self):
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                def price(ticks):
                    return 120 + side * (ticks - 120)

                def bar(ts, opening, high, low, close):
                    lo, hi = sorted(map(price, (low, high)))
                    return Bar(ts, price(opening), hi, lo, price(close))

                window = Window("prior_day", 0, TWO)
                prior = PriceRange(window, 190, 50, TWO, True)
                sweep = bar(TWO, 112, 116, 100, 115)
                impulse = bar(2 * TWO, 115, 142, 111, 130)
                low, high = sorted(map(price, (116, 125)))
                leg_low, leg_high = sorted(map(price, (100, 142)))
                trigger = Pool(side, price(112), 0, TWO, 10 * TWO, "relative_equal")
                objective = Pool(-side, price(180), 0, TWO, 10 * TWO, "prior_day")
                gap = Gap(side, sweep, impulse, low, high, 4 * TWO)
                leg = Leg(side, sweep, trigger, price(124), leg_low, leg_high, True, 4 * TWO, [gap])

                edge = MentorshipStrategy(lambda *_: None, MentorshipProfile.DAILY_DRAW)
                edge.ranges.prior_day, edge.context = prior, objective
                self.assertIsNone(edge.select_signal(leg, 4 * TWO))

                midpoint = MentorshipStrategy(lambda *_: None, MentorshipProfile.DAILY_MIDPOINT)
                midpoint.ranges.prior_day, midpoint.context = prior, objective
                signal = midpoint.select_signal(leg, 4 * TWO)
                self.assertEqual(signal.entry, price(120))
                self.assertEqual(signal.setup.stop, price(99))
                self.assertEqual(signal.target, price(180))
                self.assertIsNone(signal.second_target)

    def test_uses_gap_inside_displacement_even_if_mss_is_not_its_middle_bar(self):
        events = []
        strategy = MentorshipStrategy(lambda *event: events.append(event))
        start = local_ms(date(2026, 1, 5))
        opening = local_ms(date(2026, 1, 6), 8, 30)
        changes = {
            start: (122, 150, 96, 122),
            opening - 10 * MINUTE: (121, 124, 119, 123),
            opening - 8 * MINUTE: (123, 128, 121, 124),
            opening - 6 * MINUTE: (123, 125, 114, 119),
            opening - 4 * MINUTE: (120, 126, 118, 124),
            opening - 2 * MINUTE: (124, 127, 121, 125),
            opening: (122, 124, 102, 112),
            opening + TWO: (114, 126, 114, 124),
            opening + 2 * TWO: (126, 149, 125, 145),
        }
        for ts in range(start, opening + 3 * TWO, TWO):
            if ts == opening:
                strategy.pools.append(Pool(LONG, 112, ts - 3 * TWO, ts - TWO,
                                           ts + 60 * MINUTE, "relative_equal"))
            prices = changes.get(ts, (122, 125, 118, 122))
            signal = strategy.on_bar(Bar(ts, *prices), enabled=ts >= opening, busy=False)
            if ts < opening + 2 * TWO:
                self.assertIsNone(signal)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.setup.side, LONG)
        self.assertEqual(signal.setup.mss_close, opening + 3 * TWO)
        self.assertEqual((signal.fvg_low, signal.fvg_high, signal.entry), (124, 125, 125))
        self.assertEqual(signal.setup.stop, 113)
        self.assertEqual(signal.target, 150)
        self.assertEqual(signal.model_details["target_source"], "prior_day")

    def test_a_structure_pivot_breached_before_the_sweep_is_ineligible(self):
        events = []
        strategy = MentorshipStrategy(lambda *event: events.append(event))
        opening = local_ms(date(2026, 1, 6), 8, 30)
        expiry = opening + 60 * MINUTE
        old_high = Pool(SHORT, 128, opening - 10 * MINUTE, opening - 8 * MINUTE, expiry, "swing")
        strategy.pivots[SHORT] = old_high
        previous = Window("prior_day", opening - 1440 * MINUTE, opening - 40 * MINUTE)
        strategy.pools.extend((
            old_high,
            Pool(SHORT, 150, opening - 60 * MINUTE, opening - 40 * MINUTE, expiry, "prior_day"),
            Pool(LONG, 114, opening - 10 * MINUTE, opening - 8 * MINUTE, expiry, "swing"),
        ))
        strategy.on_bar(Bar(opening - TWO, 126, 130, 125, 129), enabled=True, busy=False)
        strategy.ranges.prior_day = PriceRange(previous, 150, 108, previous.end, True)
        strategy.on_bar(Bar(opening, 125, 126, 110, 112), enabled=True, busy=False)
        self.assertEqual(strategy.context.price, 150)
        self.assertIsNone(strategy.active)
        self.assertFalse(any(stage == "first_sweep" for stage, *_ in events))

    def test_conflicting_draw_waits_for_close_and_then_can_be_reassessed(self):
        events = []
        strategy = MentorshipStrategy(lambda *event: events.append(event))
        opening = local_ms(date(2026, 1, 6), 8, 30)
        strategy.ranges.update(Bar(opening - TWO, 125, 126, 123, 125))
        for source, high, low in (("prior_day", 150, 90), ("prior_week", 180, 80)):
            window = Window(source, opening - 200 * MINUTE, opening - 100 * MINUTE)
            price_range = PriceRange(window, high, low, window.end, True)
            setattr(strategy.ranges, source, price_range)
            strategy.pools.extend(price_range.levels(opening + 60 * MINUTE))
        local_high = Pool(SHORT, 130, opening - 12 * MINUTE, opening - 10 * MINUTE,
                          opening + 60 * MINUTE, "swing")
        local_low = Pool(LONG, 114, opening - 10 * MINUTE, opening - 8 * MINUTE,
                         opening + 60 * MINUTE, "swing")
        strategy.pools.extend((local_high, local_low))
        strategy.on_bar(Bar(opening, 125, 127, 112, 118), enabled=True, busy=False)
        self.assertEqual([(stage, time, reason) for stage, time, _, reason, _ in events],
                         [("session", opening, "no_draw"), ("context", opening + TWO, "draw_selected")])
        self.assertEqual(strategy.context.price, 150)
        self.assertIsNone(strategy.active)

    def test_flat_context_is_updated_even_while_previous_draw_is_untouched(self):
        events = []
        strategy = MentorshipStrategy(lambda *event: events.append(event))
        opening = local_ms(date(2026, 1, 6), 8, 30)
        strategy.ranges.update(Bar(opening - TWO, 115, 117, 110, 115))
        window = Window("prior_day", opening - 200 * MINUTE, opening - 100 * MINUTE)
        price_range = PriceRange(window, 150, 90, window.end, True)
        strategy.ranges.prior_day = price_range
        strategy.pools.extend(price_range.levels(opening + 60 * MINUTE))
        strategy.on_bar(Bar(opening, 115, 129, 113, 125), enabled=True, busy=False)
        self.assertEqual([(e[0], e[2]) for e in events], [("session", LONG), ("context", SHORT)])
        self.assertEqual(strategy.context.price, 90)
        self.assertIsNone(strategy.active)

    def test_only_structural_levels_known_at_bar_open_can_trigger_sweeps(self):
        strategy = MentorshipStrategy(lambda *_: None)
        ts = 4 * TWO
        ordinary = Pool(LONG, 116, 0, TWO, 10 * TWO, "swing")
        known = Pool(LONG, 114, 0, ts, 10 * TWO, "swing_15m")
        late_hit = Pool(LONG, 112, 0, ts + MINUTE, 10 * TWO, "swing_15m")
        late_touch = Pool(LONG, 111, 0, ts + MINUTE, 10 * TWO, "swing_15m")
        late_intact = Pool(LONG, 110, 0, ts + MINUTE, 10 * TWO, "swing_15m")
        close_confirmed = Pool(LONG, 115, 0, ts + TWO, 10 * TWO, "swing_15m")
        strategy.pools.extend((ordinary, known, late_hit, late_touch, late_intact, close_confirmed))
        self.assertEqual(strategy.crossed_pools(Bar(ts, 119, 120, 109, 117),
                                                Bar(ts + MINUTE, 119, 120, 111, 117)), [known])
        self.assertTrue(late_hit.swept)
        self.assertTrue(late_touch.touched)
        self.assertFalse(late_touch.swept)
        self.assertFalse(late_intact.touched)
        self.assertFalse(close_confirmed.touched)
        self.assertEqual(strategy.crossed_pools(Bar(ts + TWO, 117, 120, 114, 119)), [close_confirmed])
        self.assertNotIn(late_hit, strategy.pools)

    def test_displacement_requires_a_fresh_break_and_its_own_gap_on_both_sides(self):
        for side in (LONG, SHORT):
            for scenario in ("valid", "already_beyond", "different_gap", "lost_break",
                             "confirmation_expands_zone", "impulse_skips_gap"):
                with self.subTest(side=side, scenario=scenario):
                    def price(ticks):
                        return 120 + side * (ticks - 120)

                    def bar(ts, opening, high, low, close):
                        lo, hi = sorted(map(price, (low, high)))
                        return Bar(ts, price(opening), hi, lo, price(close))

                    strategy = MentorshipStrategy(lambda *_: None, MentorshipProfile.DAILY_DISPLACEMENT)
                    strategy.ranges.prior_day = PriceRange.start(
                        Window("prior_day", 0, TWO), Bar(0, 116, 180, 70, 125))
                    strategy.context = Pool(-side, price(180), 0, TWO, 10 * TWO, "prior_day")
                    sweep = bar(TWO, 115, 118, 100, 116)
                    swept = Pool(side, price(112), 0, TWO, 10 * TWO, "asia")
                    strategy.active = Leg(side, sweep, swept, price(126), sweep.low, sweep.high)
                    self.assertIsNone(strategy.advance_leg(sweep, None, price(115)))
                    impulse = (bar(2 * TWO, 125, 145, 122, 139) if scenario == "impulse_skips_gap"
                               else bar(2 * TWO, 116, 145, 113, 139))
                    previous_close = price(129 if scenario == "already_beyond" else 116)
                    self.assertIsNone(strategy.advance_leg(impulse, None, previous_close))
                    if scenario == "already_beyond":
                        self.assertIsNone(strategy.active.mss)
                        continue
                    self.assertEqual(strategy.active.mss, 3 * TWO)
                    right_low = 125 if scenario == "confirmation_expands_zone" else 121
                    right_high = 160 if scenario == "confirmation_expands_zone" else 149
                    right = bar(3 * TWO, 138, right_high, right_low,
                                125 if scenario == "lost_break" else 137)
                    low, high = sorted(map(price, (118, right_low)))
                    middle = sweep if scenario == "different_gap" else impulse
                    gap = Gap(side, sweep, middle, low, high, 4 * TWO)
                    signal = strategy.advance_leg(right, gap, impulse.close)
                    self.assertIsNone(strategy.active)
                    if scenario == "valid":
                        self.assertEqual((signal.confirmed, signal.entry, signal.target),
                                         (4 * TWO, price(120), price(180)))
                        self.assertEqual(
                            (signal.model_details["displacement_low_ticks"],
                             signal.model_details["displacement_high_ticks"]),
                            tuple(sorted(map(price, (100, 145)))),
                        )
                    else:
                        self.assertIsNone(signal)

    def test_session_liquidity_takes_priority_if_swept_with_a_local_swing(self):
        strategy = MentorshipStrategy(lambda *_: None)
        local_swing = Pool(LONG, 114, 0, TWO, 20 * TWO, "swing")
        session_low = Pool(LONG, 110, 0, TWO, 20 * TWO, "london")
        pivot = Pool(SHORT, 130, 0, TWO, 20 * TWO, "swing")
        strategy.start_leg(Bar(2 * TWO, 120, 126, 105, 118), [local_swing, session_low], pivot, LONG)
        self.assertIs(strategy.active.pool, session_low)

    def test_a_swept_swing_cannot_create_a_new_relative_equal_level(self):
        strategy = MentorshipStrategy(lambda *_: None)
        previous = Pool(SHORT, 130, 0, TWO, 20 * TWO, "swing")
        strategy.pools.append(previous)
        strategy.pivots[SHORT] = previous
        strategy.crossed_pools(Bar(TWO, 124, 131, 123, 125))
        strategy.recent.extend((Bar(2 * TWO, 123, 125, 122, 124),
                                Bar(3 * TWO, 124, 129, 123, 126)))
        strategy.confirm_local_structure(Bar(4 * TWO, 126, 128, 124, 127))
        self.assertEqual([pool.source for pool in strategy.pools], ["swing"])

    def test_session_deadline_cancels_pending_and_active_can_use_afternoon(self):
        contract = Contract(Decimal(1), Decimal("0.01"), Decimal("0.01"), Decimal("0.01"))
        end = local_ms(date(2026, 1, 6), 11)
        for fill_early in (False, True):
            with self.subTest(fill_early=fill_early):
                replay = MentorshipReplay(contract, Costs(), Decimal(10_000))
                bar = Bar(end - TWO, 111, 112, 110, 111)
                replay.strategy.ranges.update(bar)
                sweep = Bar(end - 3 * TWO, 105, 108, 98, 104)
                setup = Setup(LONG, sweep, 140, 100, 108, 97, 140)
                target = LiquidityLevel(SHORT, 119, end - 60 * MINUTE, end - 55 * MINUTE)
                signal = Signal(setup, bar.ts, 104, 109, 106, target)
                replay.make_order(signal)
                self.assertIsNotNone(replay.order)
                self.assertLess(replay.order.reward_risk, 2)
                if fill_early:
                    replay.execute(Bar(end - MINUTE, 108, 109, 105, 106), None)
                replay.execute(Bar(end, 105, 112, 102, 110), None)
                self.assertIsNone(replay.order)
                if fill_early:
                    self.assertIsNotNone(replay.position)
                    flat = local_ms(date(2026, 1, 6), 16)
                    replay.execute(Bar(flat, 105, 120, 102, 110), None)
                    self.assertIsNone(replay.position)
                    self.assertEqual(replay.trades[0]["exit_reason"], "time")
                    self.assertEqual(replay.trades[0]["exit_ms"], flat)
                else:
                    self.assertIsNone(replay.position)
                    self.assertEqual(replay.events[-1]["reason"], "session_end")
                    self.assertFalse(replay.trades)

    def test_minimum_net_r_applies_costs_before_accepting_the_order(self):
        contract = Contract(Decimal(1), Decimal(1), Decimal(1), Decimal("0.01"))
        setup = Setup(LONG, None, 11_000, 9_000, 10_025, 9_900, 10_300)
        target = LiquidityLevel(SHORT, 10_300, 0, TWO)
        signal = Signal(setup, 2 * TWO, 9_998, 10_002, 10_000, target)
        threshold = Decimal("2.5")
        for costs, expected in ((Costs(), "order_placed"),
                                (Costs(maker_bps=Decimal(4), taker_bps=Decimal(8)), "reward_risk")):
            with self.subTest(costs=costs):
                replay = MentorshipReplay(contract, costs, Decimal(10_000), minimum_net_r=threshold)
                replay.make_order(signal)
                self.assertEqual(replay.events[-1]["reason"], expected)
                self.assertEqual(replay.order is not None, expected == "order_placed")

    def test_counter_sweep_cancels_pending_order_even_if_daily_draw_is_reselected(self):
        unit = Decimal(1)
        contract = Contract(unit, unit, unit, Decimal("0.01"))
        replay = MentorshipReplay(contract, Costs(), Decimal(10_000))
        opening = local_ms(date(2026, 1, 6), 9, 30)
        replay.strategy.ranges.update(Bar(opening - TWO, 125, 129, 122, 126))
        day = Window("prior_day", opening - 1440 * MINUTE, opening - 12 * TWO)
        replay.strategy.ranges.prior_day = PriceRange(day, 170, 95, day.end, True, 100, 145)
        context = Pool(SHORT, 170, day.start, day.end, opening + 60 * MINUTE, "prior_day")
        replay.strategy.context = context
        counter = Pool(SHORT, 133, opening - 10 * TWO, opening - TWO, opening + 30 * TWO, "swing_15m")
        replay.strategy.pools.extend((context, counter))
        setup = Setup(LONG, None, 170, 95, 125, 105, 170)
        replay.make_order(Signal(setup, opening - TWO, 116, 120, 119, context.level()))
        replay.update_strategy(Bar(opening, 126, 130, 124, 129), True, True)
        replay.update_strategy(Bar(opening + MINUTE, 129, 130, 125, 126), True, True)
        self.assertIsNotNone(replay.order)
        replay.update_strategy(Bar(opening + TWO, 126, 135, 124, 129), True, True)
        replay.update_strategy(Bar(opening + TWO + MINUTE, 129, 130, 125, 126), True, True)
        self.assertIs(replay.strategy.context, context)
        self.assertIsNone(replay.order)
        self.assertEqual(replay.counts["order_cancelled.opposite_sweep"], 1)

    def test_expired_draw_cancels_before_the_pending_entry_can_fill(self):
        unit = Decimal(1)
        replay = MentorshipReplay(Contract(unit, unit, unit, Decimal("0.01")), Costs(), Decimal(10_000))
        opening = local_ms(date(2026, 1, 6), 9, 30)
        replay.strategy.ranges.update(Bar(opening - TWO, 125, 129, 122, 126))
        context = Pool(SHORT, 170, opening - 60 * MINUTE, opening - TWO, opening, "prior_day")
        replay.strategy.context = context
        setup = Setup(LONG, None, 170, 95, 125, 105, 170)
        replay.make_order(Signal(setup, opening - TWO, 116, 120, 119, context.level()))
        self.assertIsNotNone(replay.order)
        replay.execute(Bar(opening, 125, 129, 115, 126), None)
        self.assertIsNone(replay.order)
        self.assertIsNone(replay.position)
        self.assertEqual(replay.counts["order_cancelled.draw_expired"], 1)

    def test_protection_uses_a_closed_bar_and_accounts_for_fees_on_both_sides(self):
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                def price(ticks):
                    return 10_000 + side * (ticks - 10_000)

                def bar(ts, opening, high, low, close):
                    lo, hi = sorted(map(price, (low, high)))
                    return Bar(ts, price(opening), hi, lo, price(close))

                unit = Decimal(1)
                contract = Contract(unit, unit, unit, Decimal("0.01"))
                replay = MentorshipReplay(contract, Costs(), Decimal(10_000), protect_r=unit)
                opening = local_ms(date(2026, 1, 6), 9, 30)
                setup = Setup(side, None, 11_000, 9_000, price(10_025), price(9_900), price(10_500))
                target = LiquidityLevel(-side, price(10_500), opening - 4 * TWO, opening - TWO)
                signal = Signal(setup, opening, 9_998, 10_002, 10_000, target)
                replay.make_order(signal)
                replay.execute(bar(opening, 10_012, 10_145, 9_998, 10_080), None)
                self.assertIsNone(replay.position.protection_stop)
                replay.execute(bar(opening + MINUTE, 10_080, 10_160, 10_001, 10_125), None)
                stop = replay.position.protection_stop
                self.assertGreater(side * (stop - 10_000), 0)
                self.assertEqual(replay.events[-1]["time_ms"], opening + TWO)
                replay.execute(bar(opening + TWO, 10_125, 10_135, price(stop), 10_065), None)
                self.assertIsNone(replay.position)
                self.assertGreaterEqual(replay.trades[0]["net_pnl_usdt"], 0)


if __name__ == "__main__":
    unittest.main()
