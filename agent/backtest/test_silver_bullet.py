import unittest
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from itertools import product
from unittest.mock import patch

from .ict import DAY, FIFTEEN, FIVE, LONG, MINUTE, SHORT, Bar, Setup, Signal, fvg_entry
from .mentorship import Pool, PriceRange, Window, local_ms
from .replay import Contract, Costs, CrossMarginSizing, monthly_segments
from .silver_bullet import (
    EXIT_STRUCTURE_MINUTES, LIQUIDITY_DRAW_RULES, MONTHLY_GROWTH_RULES, MONTHLY_PROTECTION_RULES,
    SESSION_FVG_RULES, STRUCTURAL_STOP_10X_RULES, STRUCTURAL_STOP_RULES, SWEEP_DRAW_RULES, EqualDraw, SilverBulletReplay,
    SilverBulletRules, SilverBulletStrategy, Sweep, monthly_targets,
)
from .smt import Divergence, IntermarketDivergence, SMT_VALID_FOR


class SilverBulletTests(unittest.TestCase):
    def setUp(self):
        self.day = date(2026, 1, 10)
        self.start = local_ms(self.day, 10)
        self.strategy = SilverBulletStrategy(SilverBulletRules())
        self.strategy.begin_day(self.day)
        self.strategy.openings[1].price = 100_000

    def test_draw_sources_skip_unlisted_liquidity(self):
        rules = replace(SilverBulletRules(), draw_sources=("prior_day", "prior_week", "asia"))
        strategy = SilverBulletStrategy(rules)
        strategy.begin_day(self.day)
        strategy.openings[1].price = 100_000
        pivot = self.start - DAY
        expiry = self.start + 60 * MINUTE
        strategy.pools.append(Pool(LONG, 99_600, pivot, pivot + 15 * MINUTE, expiry, "swing_15m"))
        strategy.pools.append(Pool(LONG, 99_000, pivot, pivot + 15 * MINUTE, expiry, "prior_day"))
        now = self.start + FIVE
        opening = strategy.openings[1]
        got = strategy.select_draw(SHORT, 100_050, 100_200, 100_050, 100_060, pivot + 15 * MINUTE, now, opening)
        self.assertEqual(got.price, 99_000)

        only_swing = replace(rules, draw_sources=("swing_15m",))
        strategy_swing = SilverBulletStrategy(only_swing)
        strategy_swing.begin_day(self.day)
        strategy_swing.openings[1].price = 100_000
        strategy_swing.pools.extend(strategy.pools)
        self.assertIsNone(
            strategy_swing.select_draw(SHORT, 100_050, 100_200, 100_050, 100_060, pivot + 15 * MINUTE, now, opening)
        )

        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), draw_sources=("moon",))
    def signal(self, liquidity, *, history_open=100_000, prior_window_exits=None, draw_expiry_minutes=60):
        strategy = self.strategy
        pivot = self.start - DAY
        strategy.pools.append(Pool(SHORT, liquidity, pivot, pivot + 15 * MINUTE,
                                   self.start + draw_expiry_minutes * MINUTE, "swing_15m"))
        strategy.recent.extend(
            Bar(ts, history_open, max(history_open, 100_100), 99_800, 100_050)
            for ts in range(self.start - 11 * FIVE, self.start - FIVE, FIVE)
        )
        strategy.recent.append(Bar(self.start - FIVE, 100_050, 100_300, 100_000, 100_240))
        return strategy.on_bar(Bar(self.start, 100_235, 100_300, 100_201, 100_260),
                               None, eligible=True, filled_windows=set(), prior_window_exits=prior_window_exits)

    def replay(self, rules=SilverBulletRules()):
        contract = Contract(Decimal("0.1"), Decimal("0.01"), Decimal("0.01"), Decimal("0.01"))
        return SilverBulletReplay(contract, Costs(), Decimal(10_000), rules)

    def test_first_target_uses_untouched_liquidity_and_final_target_uses_stop_distance(self):
        signal = self.signal(101_100)
        self.assertEqual((signal.setup.side, signal.confirmed), (LONG, self.start + FIVE))
        self.assertEqual((signal.entry, signal.setup.stop), (100_200, 99_097))
        self.assertEqual((signal.target, signal.second_target), (101_100, 101_579))
        self.assertEqual(signal.model_details["entry_deadline_ms"], self.start + 60 * MINUTE)
        self.assertEqual(signal.model_details["position_deadline_ms"], local_ms(date(2026, 1, 11), 16))

        replay = self.replay()
        replay.make_order(signal)
        opening = signal.confirmed
        replay.execute(Bar(opening, 100_199, 100_250, 100_100, 100_200), None)
        replay.execute(Bar(opening + MINUTE, 100_900, 101_101, 100_850, 101_100), None)
        self.assertEqual(replay.position.target, signal.second_target)
        self.assertGreater(replay.position.order.first_take_quantity, 0)
        replay.execute(Bar(opening + 2 * MINUTE, 101_450, 101_580, 101_400, 101_570), None)
        self.assertIsNone(replay.position)
        self.assertEqual(replay.trades[0]["first_exit_price"], Decimal("10110.0"))
        self.assertEqual(replay.trades[0]["exit_price"], Decimal("10157.9"))

    def test_post_only_rejects_crossed_new_limit_but_executes_resting_limit(self):
        original = self.signal(103_000)
        entry, opening = original.entry, original.confirmed
        for side in (LONG, SHORT):
            signal = replace(original, target_level=None, second_target_ticks=None, setup=replace(
                original.setup, side=side, stop=entry - side * 1000, target=entry + side * 2000,
            ))
            for new in (True, False):
                with self.subTest(side=side, new=new):
                    replay = self.replay(STRUCTURAL_STOP_10X_RULES)
                    replay.make_order(signal)
                    time = opening
                    if not new:
                        # Equality at the opening trade alone leaves an order pending.
                        replay.execute(Bar(time, entry, entry, entry, entry), None)
                        self.assertIsNotNone(replay.order)
                        time += MINUTE
                    crossed = entry - side
                    replay.execute(Bar(time, crossed, crossed, crossed, crossed), None)
                    self.assertIsNone(replay.order)
                    event = replay.events[-1]
                    if new:
                        self.assertIsNone(replay.position)
                        self.assertEqual(replay.month_openings, 0)
                        self.assertEqual((event["event"], event["reason"]), ("order_cancelled", "post_only_cross"))
                        self.assertEqual((event["opening_ticks"], event["entry_ticks"]), (crossed, entry))
                    else:
                        self.assertEqual(replay.position.filled_at, time)
                        self.assertEqual(replay.month_openings, 1)
                        self.assertEqual((event["event"], event["reason"]), ("entry", "filled"))

    def test_entry_windows_and_weekdays_gate_signals_while_tracking_prices(self):
        cases = (
            (date(2026, 1, 10), ("new_york_am",), False, True),
            (date(2026, 1, 10), ("new_york_am",), True, False),
            (date(2026, 1, 12), ("new_york_am",), True, True),
            (date(2026, 1, 12), ("london", "new_york_pm"), True, False),
        )
        for day, windows, weekdays_only, allowed in cases:
            with self.subTest(day=day, windows=windows, weekdays_only=weekdays_only):
                self.start = local_ms(day, 10)
                rules = replace(SilverBulletRules(), entry_windows=windows, weekdays_only=weekdays_only)
                self.strategy = SilverBulletStrategy(rules)
                self.strategy.begin_day(day)
                self.strategy.openings[1].price = 100_000
                signal = self.signal(101_100)
                self.assertEqual(signal is not None, allowed)
                self.assertEqual(self.strategy.recent[-1].ts, self.start)

    def test_afternoon_range_filter_uses_a_complete_morning_and_only_pre_impulse_penetrations(self):
        cases = (
            ("opposed", 99_700, None, True, True),
            ("opposed", 100_240, None, True, False),
            ("opposed", 99_700, None, False, False),
            ("reclaimed", 99_700, "before", True, True),
            ("reclaimed", 99_700, "impulse", True, False),
            ("reclaimed", 99_700, None, True, False),
            ("reclaimed", 99_700, "before", False, False),
        )
        for side, (mode, morning_close, penetration, complete, accepted) in product((LONG, SHORT), cases):
            with self.subTest(side=side, mode=mode, penetration=penetration, complete=complete):
                rules = replace(SilverBulletRules(), ny_pm_morning_range=mode)
                strategy = SilverBulletStrategy(rules)
                start, end = local_ms(self.day, 8, 30), local_ms(self.day, 11)
                first_pm, afternoon = local_ms(self.day, 14), local_ms(self.day, 14) + FIVE

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def push(ts, opening, high, low, close, *, eligible=False):
                    lo, hi = sorted((price(low), price(high)))
                    bar = Bar(ts, price(opening), hi, lo, price(close))
                    return strategy.on_bar(bar, None, eligible=eligible, filled_windows=set())

                for ts in range(start, end, FIVE):
                    if complete or ts != start + FIVE:
                        close = morning_close if ts == end - FIVE else 100_000
                        push(ts, 100_000, 100_300, 99_500, close)
                for ts in range(end, first_pm, FIVE):
                    low = 99_499 if penetration == "before" and ts == end else 99_500
                    push(ts, 100_000, 100_100, low, 100_050)
                strategy.pools.append(Pool(-side, price(101_500), start, end, afternoon + FIVE * 2, "prior_week"))
                push(first_pm, 100_050, 100_300, 99_499 if penetration == "impulse" else 100_000, 100_240)
                signal = push(afternoon, 100_235, 100_300, 100_201, 100_260, eligible=True)
                self.assertEqual(signal is not None, accepted)
                if signal is not None:
                    details = signal.model_details
                    self.assertEqual(details["morning_range_end_ms"], end)
                    self.assertEqual(details["morning_range_expansion_side"], -side)
                    if mode == "reclaimed":
                        self.assertEqual(details["morning_range_penetration_open_ms"], end)
                        self.assertEqual(details["morning_range_reclaim_close_ticks"], price(100_260))

    def test_only_an_fvg_wholly_formed_after_exit_can_reenter_the_same_window(self):
        rules = replace(SilverBulletRules(), max_entries_per_window=2)
        for offset, allowed in ((-2 * FIVE, True), (-2 * FIVE + MINUTE, False)):
            with self.subTest(offset=offset):
                self.strategy = SilverBulletStrategy(rules)
                self.strategy.begin_day(self.day)
                self.strategy.openings[1].price = 100_000
                prior_exit = self.start + offset
                signal = self.signal(101_100, prior_window_exits={"new_york_am": prior_exit})
                self.assertEqual(signal is not None, allowed)
                if allowed:
                    self.assertEqual(signal.model_details["prior_window_exit_ms"], prior_exit)

    def test_two_fills_in_one_window_consume_the_entire_daily_cap(self):
        rules = replace(SilverBulletRules(), max_entries_per_window=2, accrue_daily_quota=False)
        replay = self.replay(rules)
        signal = self.signal(103_000)
        for count in (1, 2):
            opening = signal.confirmed + (count - 1) * 20 * MINUTE
            replay.make_order(replace(signal, confirmed=opening))
            replay.execute(Bar(opening, 100_199, 100_250, 100_100, 100_200), None)
            self.assertIsNotNone(replay.position)
            self.assertEqual(replay.window_fills["new_york_am"], count)
            if count == 1:
                self.assertNotIn("new_york_am", replay.window_exits)
            replay.execute(Bar(opening + MINUTE, 98_900, 99_000, 98_800, 98_950), None)
            self.assertIsNone(replay.position)
            self.assertEqual(replay.window_exits["new_york_am"], opening + MINUTE)
            pending_time = opening + FIVE
            with patch.object(replay.strategy, "on_bar", return_value=None) as on_bar:
                for ts in range(pending_time, pending_time + FIVE, MINUTE):
                    replay.update_strategy(Bar(ts, 100_000, 100_020, 99_990, 100_010), True, False)
            self.assertEqual(on_bar.call_args.kwargs["eligible"], count == 1)
            self.assertEqual(on_bar.call_args.kwargs["filled_windows"], set() if count == 1 else {"new_york_am"})
            self.assertEqual(on_bar.call_args.kwargs["prior_window_exits"], {"new_york_am": opening + MINUTE})

    def test_data_gap_cannot_supply_a_confirmed_exit_for_reentry(self):
        rules = replace(SilverBulletRules(), max_entries_per_window=2, accrue_daily_quota=False)
        replay = self.replay(rules)
        signal = self.signal(103_000)
        opening = signal.confirmed
        replay.window_exits["new_york_am"] = opening - DAY
        replay.make_order(signal)
        replay.execute(Bar(opening, 100_199, 100_250, 100_100, 100_200), None)
        self.assertIsNotNone(replay.position)
        replay.missing(opening + MINUTE, opening + FIVE, opening)
        self.assertIsNone(replay.position)
        self.assertFalse(replay.trades)
        with patch.object(replay.strategy, "on_bar", return_value=None) as on_bar:
            for ts in range(opening + FIVE, opening + 2 * FIVE, MINUTE):
                replay.update_strategy(Bar(ts, 100_000, 100_020, 99_990, 100_010), True, False)
        self.assertEqual(on_bar.call_args.kwargs["filled_windows"], {"new_york_am"})

    def test_daily_cap_allows_a_third_window_only_after_previous_positions_have_closed(self):
        signal = self.signal(103_000)
        for limit in (2, 3):
            with self.subTest(limit=limit):
                replay = self.replay(replace(SilverBulletRules(), daily_cap=limit, accrue_daily_quota=False))
                completed = set()
                for hour, window in ((3, "london"), (10, "new_york_am")):
                    goes_live = local_ms(self.day, hour) + FIVE
                    details = {**signal.model_details,
                               "entry_window": window, "entry_deadline_ms": local_ms(self.day, hour + 1)}
                    replay.make_order(replace(signal, confirmed=goes_live, model_details=details))
                    replay.execute(Bar(goes_live, 100_199, 100_250, 100_100, 100_200), None)
                    self.assertIsNotNone(replay.position)
                    completed.add(window)
                    self.assertEqual(set(replay.window_fills), completed)
                    if hour == 3:
                        replay.execute(Bar(goes_live + MINUTE, 98_900, 99_000, 98_800, 98_950), None)
                afternoon = local_ms(self.day, 14)
                with patch.object(replay.strategy, "on_bar", return_value=None) as on_bar:
                    for ts in range(afternoon, afternoon + FIVE, MINUTE):
                        replay.update_strategy(Bar(ts, 100_000, 100_020, 99_990, 100_010), True, False)
                    self.assertFalse(on_bar.call_args.kwargs["eligible"])
                    replay.execute(Bar(afternoon + FIVE, 98_900, 99_000, 98_800, 98_950), None)
                    for ts in range(afternoon + FIVE, afternoon + 2 * FIVE, MINUTE):
                        replay.update_strategy(Bar(ts, 100_000, 100_020, 99_990, 100_010), True, False)
                    self.assertEqual(on_bar.call_args.kwargs["eligible"], limit == 3)
                    self.assertEqual(on_bar.call_args.kwargs["filled_windows"], completed)
        self.assertFalse(on_bar.call_args.kwargs["prior_window_exits"])

    def test_net_entry_filter_uses_the_executable_split_and_single_lot_fallback(self):
        rules = replace(STRUCTURAL_STOP_RULES, minimum_entry_net_r=Decimal(1))
        for side, lot_count in product((LONG, SHORT), (1, 3)):
            with self.subTest(side=side, lot_count=lot_count):
                replay = self.replay(rules)
                setup = Setup(side, None, 102_000, 98_000, None,
                              100_000 - side * 1_000, 100_000 + side * 950)
                signal = Signal(setup, self.start, 99_990, 100_010, 100_000,
                                second_target_ticks=100_000 + side * 2_000)
                quantity = replay.contract.lot * lot_count
                with patch.object(replay, "size_order", return_value=(quantity, None, {})):
                    replay.make_order(signal)

                event, = replay.events
                self.assertLess(event["net_reward_risk"], Decimal(1))
                if lot_count == 1:
                    self.assertIsNone(replay.order)
                    self.assertEqual(event["reason"], "reward_risk")
                    self.assertEqual(event["weighted_net_reward_risk"], event["net_reward_risk"])
                else:
                    entry = replay.contract.price(signal.entry)
                    risk, first_reward, _ = replay.planned_outcome(
                        side, entry, setup.stop, replay.contract.price(signal.target),
                    )
                    _, second_reward, _ = replay.planned_outcome(
                        side, entry, setup.stop, replay.contract.price(signal.second_target),
                    )
                    expected = (first_reward + 2 * second_reward) / (3 * risk)
                    self.assertEqual(event["reason"], "order_placed")
                    self.assertEqual(replay.order.first_take_quantity, replay.contract.lot)
                    self.assertEqual(replay.order.reward_risk, expected)
                    self.assertEqual(event["weighted_net_reward_risk"], expected)

    def test_adaptive_first_take_keeps_the_largest_split_that_meets_net_r(self):
        cases = ((10, 1, "1", 3, False), (3, 1, "1", 1, False),
                 (10, 1, "0.60", 7, False), (2, 1, "1", None, False),
                 (1, 1, "1", None, False), (1, 1, "1", 0, True),
                 (10, 4, "0.60", 6, False))
        for side, (lot_count, minimum_lots, floor, first_lots, use_second) in product((LONG, SHORT), cases):
            with self.subTest(side=side, lot_count=lot_count, minimum_lots=minimum_lots,
                              floor=floor, use_second=use_second):
                rules = replace(STRUCTURAL_STOP_RULES, minimum_entry_net_r=Decimal(floor),
                                first_take_pct=75, adjust_first_take_for_entry=True,
                                unsplit_uses_second_target=use_second)
                replay = self.replay(rules)
                entry = 100_000
                first, second = entry + side * 650, entry + side * 1_500
                setup = Setup(side, None, 102_000, 98_000, None, entry - side * 1_000, first)
                signal = Signal(setup, self.start, 99_990, 100_010, entry, second_target_ticks=second)
                lot = replay.contract.lot
                replay.contract = replace(replay.contract, minimum=minimum_lots * lot)
                total = lot_count * lot
                with patch.object(replay, "size_order", return_value=(total, None, {})):
                    replay.make_order(signal)
                event, = replay.events
                if first_lots is None:
                    self.assertIsNone(replay.order)
                    self.assertEqual(event["reason"], "reward_risk")
                    continue

                self.assertEqual(event["reason"], "order_placed")
                self.assertEqual(replay.order.quantity, total)
                self.assertEqual(replay.order.first_take_quantity, first_lots * lot)
                self.assertEqual(replay.order.initial_target, second if use_second else first)
                self.assertGreaterEqual(replay.order.reward_risk, Decimal(floor))
                original = lot_count * 75 // 100
                if 0 < first_lots < original:
                    self.assertEqual(event["requested_first_take_contracts"], original * lot)
                    risk, first_net, _ = replay.planned_outcome(
                        side, replay.contract.price(entry), setup.stop, replay.contract.price(first),
                    )
                    _, second_net, _ = replay.planned_outcome(
                        side, replay.contract.price(entry), setup.stop, replay.contract.price(second),
                    )
                    more = first_lots + 1
                    next_r = (more * first_net + (lot_count - more) * second_net) / (lot_count * risk)
                    self.assertTrue(next_r < Decimal(floor) or lot_count - more < minimum_lots)
                else:
                    self.assertNotIn("requested_first_take_contracts", event)

    def test_unsplittable_position_uses_the_second_target_only_after_entry(self):
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                replay = self.replay(replace(STRUCTURAL_STOP_RULES, unsplit_uses_second_target=True,
                                             minimum_entry_net_r=Decimal(1)))
                entry = 100_000
                first, second = entry + side * 950, entry + side * 2_000
                setup = Setup(side, None, 102_000, 98_000, None, entry - side * 1_000, first)
                signal = Signal(setup, self.start, 99_990, 100_010, entry,
                                model_details={"entry_window": "new_york_am",
                                               "entry_deadline_ms": self.start + 60 * MINUTE,
                                               "position_deadline_ms": self.start + DAY},
                                second_target_ticks=second)

                def place():
                    with patch.object(replay, "size_order", return_value=(replay.contract.lot, None, {})):
                        replay.make_order(signal)

                place()
                self.assertEqual(replay.order.first_take_quantity, 0)
                self.assertEqual(replay.order.initial_target, second)
                self.assertLess(replay.events[-1]["net_reward_risk"], 1)
                self.assertGreater(replay.order.reward_risk, 1)
                self.assertEqual(replay.events[-1]["unsplit_target_ticks"], second)
                lo, hi = sorted((entry - side, first))
                replay.execute(Bar(self.start, first, hi, lo, first), None)
                self.assertIsNone(replay.order)
                self.assertEqual(replay.events[-1]["reason"], "price_invalidation")

                place()
                lo, hi = sorted((entry - side, first + side))
                replay.execute(Bar(self.start, entry - side, hi, lo, first + side), None)
                self.assertIsNotNone(replay.position)
                self.assertIsNone(replay.position.first_exit)
                self.assertEqual(replay.position.target, second)
                lo, hi = sorted((first, second + side))
                replay.execute(Bar(self.start + MINUTE, first, hi, lo, second + side), None)
                trade, = replay.trades
                self.assertEqual(trade["target_price"], replay.contract.price(second))
                self.assertEqual(trade["planned_first_target_ticks"], first)
                self.assertEqual(trade["exit_price"], replay.contract.price(second))
                self.assertNotIn("first_exit_ms", trade)

    def test_liquidity_ladder_uses_only_levels_known_at_displacement_and_can_exit_in_one_fill(self):
        rules = replace(STRUCTURAL_STOP_RULES, liquidity_ladder=True)
        for side, case in product((LONG, SHORT), ("two_targets", "missing_second", "first_reaches_reference")):
            with self.subTest(side=side, case=case):
                strategy = SilverBulletStrategy(rules)
                strategy.begin_day(self.day)
                strategy.openings[1].price = 100_000
                candle = self.start - FIVE

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def bar(ts, opening, high, low, close):
                    low, high = sorted((price(low), price(high)))
                    return Bar(ts, price(opening), high, low, price(close))

                def pool(ticks, confirmed, expires):
                    return Pool(-side, price(ticks), self.start - DAY, confirmed, expires, "swing_15m")

                expires = self.start + 20 * MINUTE
                nearest = 101_550 if case == "first_reaches_reference" else 101_200
                strategy.pools.append(pool(nearest, candle, self.start + 40 * MINUTE))
                if nearest == 101_200:
                    strategy.pools.extend((
                        pool(101_420, candle, self.start + 40 * MINUTE),
                        pool(101_490, candle, self.start + FIVE),
                        pool(101_500, candle + 1, self.start + 40 * MINUTE),
                    ))
                if case != "missing_second":
                    strategy.pools.append(pool(101_600, candle, expires))
                strategy.recent.extend(
                    bar(ts, 100_000, 100_100, 99_800, 100_050)
                    for ts in range(self.start - 11 * FIVE, candle, FIVE)
                )
                strategy.recent.append(bar(candle, 100_050, 100_300, 100_000, 100_240))
                signal = strategy.on_bar(bar(self.start, 100_235, 100_300, 100_201, 100_260),
                                         None, eligible=True, filled_windows=set())

                self.assertEqual(signal.setup.side, side)
                self.assertEqual(signal.target, price(nearest))
                self.assertEqual(signal.target_level.confirmed_ms, candle)
                replay = self.replay(rules)
                replay.make_order(signal)
                if case == "two_targets":
                    self.assertEqual(signal.second_target, price(101_600))
                    self.assertEqual(signal.second_target_level.confirmed_ms, candle)
                    self.assertEqual(signal.model_details["entry_deadline_ms"], expires)
                    self.assertGreater(replay.order.first_take_quantity, 0)
                else:
                    self.assertIsNone(signal.second_target)
                    self.assertEqual(signal.model_details["entry_deadline_ms"], self.start + 40 * MINUTE)
                    self.assertEqual(replay.order.first_take_quantity, 0)

    def test_configured_partial_size_requires_an_executable_first_and_remaining_quantity(self):
        lot = Decimal("0.01")
        contract = Contract(Decimal("0.1"), lot, 2 * lot, Decimal("0.01"))
        signal = self.signal(101_100)
        cases = ((25, 4, 0), (50, 4, 2), (75, 4, 0), (75, 5, 3))
        for pct, lots, split_lots in cases:
            with self.subTest(pct=pct, lots=lots):
                rules = replace(STRUCTURAL_STOP_RULES, first_take_pct=pct)
                replay = SilverBulletReplay(contract, Costs(), Decimal(10_000), rules)
                with patch.object(replay, "size_order", return_value=(lots * lot, None, {})):
                    replay.make_order(signal)
                self.assertEqual(replay.order.first_take_quantity, split_lots * lot)
                opening = signal.confirmed
                replay.execute(Bar(opening, 100_199, 100_250, 100_100, 100_200), None)
                replay.execute(Bar(opening + MINUTE, 100_900, 101_101, 100_850, 101_100), None)
                if split_lots:
                    self.assertEqual(replay.position.remaining, (lots - split_lots) * lot)
                    self.assertEqual(replay.position.target, signal.second_target)
                else:
                    self.assertIsNone(replay.position)
                    self.assertEqual(replay.trades[0]["exit_price"], contract.price(signal.target))

    def test_daily_expansion_requires_a_finished_directional_day_and_optionally_hour_agreement(self):
        cases = (
            ("daily", "expanding", False, True),
            ("hour-and-daily", "expanding", False, False),
            ("hour-and-daily", "expanding", True, True),
            ("daily", "inside_half", True, False),
            ("daily", "opposing", True, False),
            ("daily", "incomplete", True, False),
            ("daily", "unfinished", True, False),
        )
        windows = [(10, None, *case) for case in cases] + [
            (10, 379, "daily", "expanding", True, False),
            (10, 380, "daily", "expanding", True, True),
            (14, 379, "daily", "expanding", True, True),
            (3, 379, "daily", "expanding", True, True),
        ]
        for side, body_floor, (hour, body_cap, bias, day_state, agrees, accepted) in product(
            (LONG, SHORT), (0, 100), windows,
        ):
            with self.subTest(side=side, hour=hour, bias=bias, day_state=day_state, agrees=agrees,
                              body_floor=body_floor, body_cap=body_cap):
                start = local_ms(self.day, hour)
                rules = replace(STRUCTURAL_STOP_RULES, daily_expansion_bias=bias, minimum_impulse_body_pct=body_floor,
                                ny_am_max_impulse_body_pct=body_cap)
                strategy = SilverBulletStrategy(rules)
                strategy.begin_day(self.day)
                opening = next(o for o in strategy.openings if o.window.start == start)
                opening.price = 100_000

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def bar(ts, opening, high, low, close):
                    low, high = sorted((price(low), price(high)))
                    return Bar(ts, price(opening), high, low, price(close))

                end = start if day_state == "unfinished" else local_ms(self.day)
                session = Window("prior_day", local_ms(self.day - timedelta(days=1)), end)
                low, high = sorted((price(99_000), price(103_000)))
                close = {"inside_half": 100_100, "opposing": 99_100}.get(day_state, 102_000)
                strategy.prior_day = PriceRange(session, high, low, end, day_state != "incomplete",
                                                price(100_000), price(close), FIVE)
                strategy.pools.append(Pool(-side, price(101_500), end - DAY, end,
                                           start + 20 * MINUTE, "prior_week"))
                hour_open = 100_000 if agrees else 100_350
                if body_floor or body_cap is not None:
                    earlier_open = 100_350 if agrees else 100_000
                    strategy.recent.extend(
                        bar(start - offset * FIVE, earlier_open, 100_400, 99_800, 100_050)
                        for offset in (13, 12)
                    )
                strategy.recent.append(bar(start - 11 * FIVE, hour_open, 100_400, 99_800, 100_050))
                strategy.recent.extend(
                    bar(ts, 100_000, 100_100, 99_800, 100_050)
                    for ts in range(start - 10 * FIVE, start - FIVE, FIVE)
                )
                strategy.recent.append(bar(start - FIVE, 100_050, 100_300, 100_000, 100_240))
                signal = strategy.on_bar(bar(start, 100_235, 100_300, 100_201, 100_260),
                                         None, eligible=True, filled_windows=set())
                self.assertEqual(signal is not None, accepted)
                if signal is not None:
                    self.assertEqual(signal.setup.side, side)
                    self.assertEqual(signal.model_details["bias_confirmed_ms"], end)
                    self.assertEqual(signal.model_details["bias_close_ticks"], price(close))
                    active_cap = body_cap if hour == 10 else None
                    self.assertEqual(signal.model_details.get("displacement_max_body_pct"), active_cap)
                    if body_floor or active_cap is not None:
                        self.assertEqual(signal.model_details["displacement_body_ticks"], 190)
                        self.assertEqual(signal.model_details["displacement_reference_median_twice_ticks"], 100)

    def test_neutral_day_requires_a_frozen_untouched_draw_and_optional_reclaimed_sweep(self):
        cases = (
            ("external", "neutral", None, 0, True),
            ("external", "neutral", None, 10, True),
            ("external", "neutral", None, 11, False),
            ("external", "directional", None, 11, True),
            ("external", "incomplete", None, 0, False),
            ("external", "opposing", None, 0, False),
            ("external", "touched", None, 0, False),
            ("external", "late", None, 0, False),
            ("external-sweep", "neutral", None, 0, False),
            ("external-sweep", "neutral", "after", 0, False),
            ("external-sweep", "neutral", "before", 0, True),
        )
        for side, (mode, case, reclaim, minimum_gap, accepted) in product((LONG, SHORT), cases):
            with self.subTest(side=side, mode=mode, case=case, reclaim=reclaim, minimum_gap=minimum_gap):
                rules = replace(STRUCTURAL_STOP_RULES, daily_expansion_bias="daily", neutral_day_draw=mode,
                                neutral_day_minimum_gap_bps=minimum_gap,
                                sweep_lookback_bars=12, sweep_entry="sweep-midpoint")
                strategy = SilverBulletStrategy(rules)
                strategy.begin_day(self.day)
                strategy.openings[1].price = 100_000

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def bar(ts, opening, high, low, close):
                    low, high = sorted((price(low), price(high)))
                    return Bar(ts, price(opening), high, low, price(close))

                end = local_ms(self.day)
                prior = Window("prior_day", local_ms(self.day - timedelta(days=1)), end)
                low, high = sorted((price(99_000), price(103_000)))
                prior_close = {"opposing": 99_100, "directional": 102_000}.get(case, 100_100)
                strategy.prior_day = PriceRange(prior, high, low, end, case != "incomplete", price(100_000),
                                                price(prior_close), FIVE)
                target = Pool(-side, price(101_300), end - DAY, end, self.start + 40 * MINUTE, "prior_week")
                if case != "late":
                    strategy.pools.append(target)
                strategy.recent.extend(bar(ts, 100_000, 100_100, 99_850, 100_050)
                                       for ts in range(self.start - 12 * FIVE, self.start, FIVE))
                if reclaim is not None:
                    opposing = Pool(side, price(99_850), end - DAY, end, self.start + DAY, "prior_day")
                    penetration = bar(self.start - FIVE, 100_000, 100_100, 99_800, 99_830)
                    reclaimed_at = self.start if reclaim == "before" else self.start + 2 * FIVE
                    strategy.sweeps[side].append(Sweep(penetration, opposing, reclaimed_at))

                def observe(candle):
                    return strategy.on_bar(candle, None, eligible=True, filled_windows=set())

                self.assertIsNone(observe(bar(self.start, 100_000, 100_100, 99_800, 100_050)))
                strategy.pools.append(Pool(-side, price(101_200), end - DAY, self.start + FIVE,
                                           self.start + DAY, "asia"))
                impulse_high = 101_301 if case == "touched" else 100_300
                self.assertIsNone(observe(bar(self.start + FIVE, 100_050, impulse_high, 100_000, 100_240)))
                signal = observe(bar(self.start + 2 * FIVE, 100_235, 100_300, 100_201, 100_260))
                self.assertEqual(signal is not None, accepted)
                if accepted:
                    self.assertEqual(signal.setup.side, side)
                    if case == "directional":
                        self.assertEqual(signal.model_details["bias_source"], "prior_day_expansion")
                        self.assertNotIn("draw_selected_ms", signal.model_details)
                        continue
                    self.assertEqual(signal.target, target.price)
                    self.assertEqual(signal.model_details["bias_source"], "neutral_day_window_draw")
                    self.assertEqual(signal.model_details["draw_selected_ms"], self.start)
                    self.assertEqual(signal.model_details["entry_deadline_ms"], target.expires)

    def test_equal_draw_uses_confirmed_unpierced_swings_on_both_sides(self):
        start = self.start - 9 * FIFTEEN
        for side in (LONG, SHORT):
            for second, eligible in ((101_985, True), (102_000, True), (102_001, False), (101_960, False)):
                with self.subTest(side=side, second=second):
                    strategy = SilverBulletStrategy(replace(SESSION_FVG_RULES, equal_draw="prefer"))
                    strategy.begin_day(self.day)

                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    def observe(ts, extreme):
                        low, high = sorted((price(99_800), price(extreme)))
                        for offset in (0, FIVE, 2 * FIVE):
                            bar = Bar(ts + offset, 100_000, high, low, 100_000)
                            quarter = Bar(ts, 100_000, high, low, 100_000) if offset == 2 * FIVE else None
                            strategy.update_liquidity(bar, quarter)

                    highs = (100_950, 101_050, 102_000, 101_250, 101_400, 101_300, second, 101_200, 101_350)
                    for index, high in enumerate(highs):
                        observe(start + index * FIFTEEN, high)
                        self.assertEqual(sum(isinstance(pool, EqualDraw) for pool in strategy.pools),
                                         int(eligible and index == 8))
                    if not eligible:
                        continue
                    strategy.pools.append(Pool(-side, price(102_400), start, start, start + DAY, "prior_day"))

                    def select(cutoff):
                        return strategy.select_draw(side, 100_000, price(99_800), price(99_800), price(100_100),
                                                    self.start, self.start, strategy.openings[1],
                                                    displacement_open=cutoff)

                    target = select(self.start)
                    self.assertIsInstance(target, EqualDraw)
                    self.assertEqual((target.price, target.confirmed, target.expires),
                                     (price(102_000), self.start, start + 2 * FIFTEEN + DAY))
                    self.assertEqual(target.audit_details(), {
                        "equal_peer_pivot_ms": start + 2 * FIFTEEN,
                        "equal_peer_confirmed_ms": start + 5 * FIFTEEN,
                        "equal_peer_price_ticks": price(102_000),
                        "equal_second_price_ticks": price(second),
                    })
                    self.assertNotIsInstance(select(self.start - FIVE), EqualDraw)
                    strategy.target_has_net_r = lambda _side, _entry, _stop, target: target != price(102_000)
                    self.assertNotIsInstance(select(self.start), EqualDraw)
                    strategy.rules = replace(strategy.rules, equal_draw="only")
                    self.assertIs(select(self.start), target)
                    observe(self.start, 102_000)
                    self.assertIsNone(select(self.start))

    def test_inverted_gap_requires_a_new_retest_after_the_crossing_close(self):
        start = local_ms(date(2026, 7, 13), 10)
        for side in (LONG, SHORT):
            for far_edge_touched in (False, True):
                with self.subTest(side=side, far_edge_touched=far_edge_touched):
                    strategy = SilverBulletStrategy(replace(SESSION_FVG_RULES, signal_minutes=1,
                                                            inversion_mode="only"))

                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    shape = (
                        (100_400, 100_480, 100_300, 100_400),
                        (100_400, 100_450, 99_930, 100_080),
                        (100_060, 100_100, 99_980, 100_030),
                        (100_030, 100_470, 100_020, 100_450),
                        (100_450, 100_480, 100_310, 100_350),
                        (100_350, 100_390, 100_100 if far_edge_touched else 100_250, 100_380),
                    )
                    strategy.pools.append(Pool(-side, price(102_000), start - DAY, start - DAY,
                                               start + 30 * MINUTE, "prior_day"))
                    for index, (op, high, low, close) in enumerate(shape):
                        low, high = sorted((price(low), price(high)))
                        bar = Bar(start + index * MINUTE, price(op), high, low, price(close))
                        # Structural observations continue while another order blocks entry.
                        signal = strategy.on_bar(bar, None, eligible=index >= 3, filled_windows=set())
                        if index < 5 or far_edge_touched:
                            self.assertIsNone(signal)
                    if not far_edge_touched:
                        self.assertIsNotNone(signal)
                        self.assertEqual(signal.confirmed, start + 6 * MINUTE)
                        self.assertEqual(signal.entry, price(100_299))
                        self.assertEqual(signal.setup.stop, price(100_099))
                        self.assertEqual(signal.model_details["ifvg_formed_ms"], start + 3 * MINUTE)
                        self.assertEqual(signal.model_details["ifvg_inverted_ms"], start + 4 * MINUTE)
                        self.assertEqual(signal.model_details["ifvg_retest_open_ms"], start + 5 * MINUTE)

    def test_opening_range_filters_use_complete_pre_window_bars_and_observed_extremes(self):
        day = date(2026, 7, 13)
        for side in (LONG, SHORT):
            for swept, missing in ((False, False), (True, False), (False, True)):
                with self.subTest(side=side, swept=swept, missing=missing):
                    strategy = SilverBulletStrategy(replace(SESSION_FVG_RULES, opening_range_mode="ny-am-breakout"))
                    strategy.begin_day(day)
                    london, opening, _ = strategy.openings
                    start = opening.window.start

                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    def candle(ts, high, low, close):
                        low, high = sorted((price(low), price(high)))
                        return Bar(ts, price(close), high, low, price(close))

                    for offset in range(-30, 0, 5):
                        if missing and offset == -15:
                            continue
                        opening.observe_range(candle(start + offset * MINUTE, 100_100, 99_900, 100_000), FIVE)
                    observed_low = 99_899 if swept else 99_900
                    impulse = candle(start, 100_400, observed_low, 100_300)
                    right = candle(start + FIVE, 100_500, 100_250, 100_450)
                    opening.observe_range(impulse, FIVE)
                    opening.observe_range(right, FIVE)
                    self.assertEqual(london.range_context(side, impulse, right, "ny-am-breakout"), {})
                    for mode in ("ny-am-breakout", "avoid-two-sided"):
                        context = opening.range_context(side, impulse, right, mode)
                        if swept or missing:
                            self.assertIsNone(context)
                        else:
                            self.assertEqual(context["opening_range_end_ms"], start)
                            self.assertEqual(context["opening_range_window_extreme_ticks"], price(observed_low))
                    if not swept and not missing:
                        inside = replace(impulse, close=price(100_100))
                        self.assertIsNone(opening.range_context(side, inside, right, "ny-am-breakout"))
                        self.assertIsNotNone(opening.range_context(side, inside, right, "avoid-two-sided"))

    def test_already_touched_liquidity_cannot_confirm_a_trade(self):
        self.assertIsNone(self.signal(100_280))
        self.assertEqual(self.strategy.pools, [])

    def test_session_fvg_targets_the_nearest_preexisting_level_with_enough_net_reward(self):
        day = date(2026, 7, 13)
        start = local_ms(day, 10)
        for minutes in (1, 3, 5):
            with self.subTest(minutes=minutes):
                duration = minutes * MINUTE
                replay = self.replay(replace(SESSION_FVG_RULES, signal_minutes=minutes))
                strategy = replay.strategy
                strategy.begin_day(day)
                strategy.pools.extend(
                    Pool(SHORT, price, start - DAY, confirmed, start + DAY, "prior_day")
                    for price, confirmed in (
                        (100_510, start),  # Too close after costs.
                        (101_100, start + duration),  # Confirmed after displacement began.
                        (101_200, start),
                        (101_300, start),
                    )
                )
                for candle in (
                    Bar(start - duration, 100_000, 100_100, 99_900, 100_050),
                    Bar(start, 100_050, 100_450, 100_030, 100_420),
                    Bar(start + duration, 100_420, 100_500, 100_300, 100_450),
                ):
                    signal = strategy.on_bar(candle, None, eligible=True, filled_windows=set())
                self.assertIsNotNone(signal)
                self.assertEqual(signal.confirmed, start + 2 * duration)
                self.assertEqual(signal.target, 101_200)
                self.assertEqual(signal.setup.stop, 99_899)
                self.assertIsNone(signal.setup.mss_close)
                replay.make_order(signal)
                self.assertIsNotNone(replay.order)

    def test_minimum_gap_width_includes_the_exact_basis_point_boundary(self):
        start = local_ms(date(2026, 7, 13), 10)
        for side in (LONG, SHORT):
            for width in (29, 30):
                with self.subTest(side=side, width=width):
                    rules = replace(SESSION_FVG_RULES, signal_minutes=1, minimum_gap_bps=3)
                    strategy = self.replay(rules).strategy

                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    strategy.pools.append(Pool(-side, price(101_200), start - DAY, start, start + DAY, "prior_day"))
                    shapes = (
                        (99_920, 100_001 - width, 99_900, 99_950),
                        (99_950, 100_230, 99_930, 100_200),
                        (100_200, 100_300, 100_001, 100_250),
                    )
                    for offset, (opening, high, low, close) in enumerate(shapes, -1):
                        low, high = sorted((price(high), price(low)))
                        bar = Bar(start + offset * MINUTE, price(opening), high, low, price(close))
                        signal = strategy.on_bar(bar, None, eligible=True, filled_windows=set())
                    if width == 30:
                        self.assertIsNotNone(signal)
                        self.assertEqual(signal.entry, 100_000)
                    else:
                        self.assertIsNone(signal)

    def test_displacement_body_uses_only_the_prior_hour_and_keeps_half_ticks(self):
        start = local_ms(date(2026, 7, 13), 10)
        for side in (LONG, SHORT):
            for body, has_history in ((100, True), (101, True), (101, False)):
                with self.subTest(side=side, body=body, has_history=has_history):
                    rules = replace(SESSION_FVG_RULES, minimum_impulse_body_pct=100)
                    strategy = self.replay(rules).strategy

                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    def candle(ts, opening, high, low, close):
                        low, high = sorted((price(low), price(high)))
                        return Bar(ts, price(opening), high, low, price(close))

                    strategy.pools.append(Pool(-side, price(102_000), start - DAY, start, start + DAY, "prior_day"))
                    for offset in range(-12 if has_history else -11, 0):
                        prior_body = 100 if offset < -6 else 101
                        history = candle(start + offset * FIVE, 100_050 - prior_body, 100_100, 99_900, 100_050)
                        strategy.on_bar(history, None, eligible=False, filled_windows=set())
                    impulse = candle(start, 100_050, 100_450, 99_990, 100_050 + body)
                    right = candle(start + FIVE, 100_350, 100_550, 100_300, 100_500)
                    strategy.on_bar(impulse, None, eligible=True, filled_windows=set())
                    signal = strategy.on_bar(right, None, eligible=True, filled_windows=set())
                    if body == 101 and has_history:
                        self.assertIsNotNone(signal)
                        self.assertEqual(signal.model_details["displacement_body_ticks"], 101)
                        self.assertEqual(signal.model_details["displacement_reference_median_twice_ticks"], 201)
                    else:
                        self.assertIsNone(signal)

    def test_break_even_protection_triggers_on_a_closed_bar_for_both_sides(self):
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                def price(ticks):
                    return 10_000 + side * (ticks - 10_000)

                def bar(ts, opening, high, low, close):
                    lo, hi = sorted(map(price, (low, high)))
                    return Bar(ts, price(opening), hi, lo, price(close))

                unit = Decimal(1)
                contract = Contract(unit, unit, unit, Decimal("0.01"))
                rules = replace(SilverBulletRules(), protect_entry_at_net_r=unit)
                replay = SilverBulletReplay(contract, Costs(), Decimal(10_000), rules)
                opening = local_ms(date(2026, 1, 6), 10)
                setup = Setup(side, None, 11_000, 9_000, price(10_025), price(9_900), price(10_500))
                signal = Signal(setup, opening, 9_998, 10_002, 10_000)
                replay.make_order(signal)
                replay.execute(bar(opening, 10_012, 10_145, 9_998, 10_080), None)
                # +80 ticks is below the 100-tick trigger: no protection yet.
                self.assertIsNone(replay.position.protection_stop)
                replay.execute(bar(opening + MINUTE, 10_080, 10_160, 10_001, 10_125), None)
                stop = replay.position.protection_stop
                self.assertGreater(side * (stop - 10_000), 0)
                # A later structural stop beyond entry must still be able to tighten.
                replay.execute(bar(opening + 2 * MINUTE, 10_125, 10_135, price(stop), 10_065), None)
                self.assertIsNone(replay.position)
                self.assertEqual(replay.trades[0]["exit_reason"], "stop")
                self.assertGreaterEqual(replay.trades[0]["net_pnl_usdt"], 0)

    def test_monthly_leverage_schedule_de_leverages_after_losses(self):
        unit = Decimal(1)
        contract = Contract(unit, unit, unit, Decimal("0.01"))
        tiers = [{"instFamily": "BTC-USDT", "maxSz": "340000", "maxLever": "100", "imr": "0.01"}]
        margin = CrossMarginSizing.from_position_tiers(Decimal(10), tiers)
        rules = replace(SilverBulletRules(), monthly_loss_cut=Decimal("0.10"),
                        monthly_win_trigger=Decimal("0.20"), monthly_win_leverage=Decimal(20))
        replay = SilverBulletReplay(contract, Costs(), Decimal(10_000), rules, cross_margin=margin)
        start = int(datetime(2026, 3, 1, tzinfo=UTC).timestamp()) * 1000
        replay.begin_risk_month(start)
        replay.month_equity[start] = Decimal(10_000)
        setup = Setup(LONG, None, 108_000, 98_000, None, 99_000, 108_000)
        signal = Signal(setup, start, 99_990, 100_010, 100_000)
        # Flat: base leverage.
        self.assertIsNone(replay.scheduled_leverage())
        # Down 10%: cut to 1x.
        replay.cash = Decimal(9_000)
        self.assertEqual(replay.scheduled_leverage(), Decimal(1))
        sized = replay.size_order(Decimal(100_000), Decimal(0), Decimal(1))
        self.assertLess(sized[0], margin.max_contracts)
        self.assertEqual(replay.counts["leverage_scaled.cut"], 1)
        # Recovered past the win trigger: scale to 20x.
        replay.cash = Decimal(12_500)
        self.assertEqual(replay.scheduled_leverage(), Decimal(20))
        replay.size_order(Decimal(100_000), Decimal(0), Decimal(1))
        self.assertEqual(replay.counts["leverage_scaled.win"], 1)
        # No tier change leaks into the configured margin.
        self.assertEqual(replay.cross_margin.leverage, Decimal(10))

    def test_monthly_leverage_schedule_de_leverages_on_peak_giveback(self):
        unit = Decimal(1)
        contract = Contract(unit, unit, unit, Decimal("0.01"))
        tiers = [{"instFamily": "BTC-USDT", "maxSz": "340000", "maxLever": "100", "imr": "0.01"}]
        margin = CrossMarginSizing.from_position_tiers(Decimal(10), tiers)
        rules = replace(SilverBulletRules(), monthly_loss_cut=Decimal("0.10"),
                        monthly_win_trigger=Decimal("0.20"), monthly_win_leverage=Decimal(20),
                        monthly_giveback=Decimal("0.30"))
        replay = SilverBulletReplay(contract, Costs(), Decimal(10_000), rules, cross_margin=margin)
        start = int(datetime(2026, 3, 1, tzinfo=UTC).timestamp()) * 1000
        replay.begin_risk_month(start)
        replay.month_equity[start] = Decimal(10_000)
        # Peak of +30% passes the win trigger, then PnL gives back 30% of the peak.
        replay.cash = Decimal(13_000)
        self.assertEqual(replay.scheduled_leverage(), Decimal(20))
        self.assertEqual(replay.month_peak_pnl, Decimal(3_000))
        replay.cash = Decimal(12_100)  # +21% overall, but -30% from the +30% peak
        self.assertEqual(replay.scheduled_leverage(), Decimal(1))
        # A partial recovery below the win trigger stays de-leveraged.
        replay.cash = Decimal(11_500)
        self.assertEqual(replay.scheduled_leverage(), Decimal(1))
        # So does a recovery that passes the trigger but stays below the peak.
        replay.cash = Decimal(12_800)
        self.assertEqual(replay.scheduled_leverage(), Decimal(1))
        # A new PnL high releases the giveback and returns to win leverage.
        replay.cash = Decimal(13_100)
        self.assertEqual(replay.scheduled_leverage(), Decimal(20))
        # A peak below the win trigger never engages the giveback.
        replay.begin_risk_month(start)
        replay.month_equity[start] = Decimal(10_000)
        replay.cash = Decimal(11_500)
        replay.scheduled_leverage()
        replay.cash = Decimal(10_400)  # gives back most of a sub-trigger peak
        self.assertIsNone(replay.scheduled_leverage())

    def test_monthly_giveback_rule_validation(self):
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), monthly_giveback=Decimal(0))
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), monthly_giveback=Decimal(1))
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), monthly_giveback=Decimal("0.30"))

    def test_monthly_win_loss_rearm_disables_the_win_leverage_after_a_loss(self):
        unit = Decimal(1)
        contract = Contract(unit, unit, unit, Decimal("0.01"))
        tiers = [{"instFamily": "BTC-USDT", "maxSz": "340000", "maxLever": "100", "imr": "0.01"}]
        margin = CrossMarginSizing.from_position_tiers(Decimal(10), tiers)
        rules = replace(SilverBulletRules(), monthly_loss_cut=Decimal("0.10"),
                        monthly_win_trigger=Decimal("0.20"), monthly_win_leverage=Decimal(20),
                        monthly_win_loss_rearm=True)
        replay = SilverBulletReplay(contract, Costs(), Decimal(10_000), rules, cross_margin=margin)
        start = int(datetime(2026, 3, 1, tzinfo=UTC).timestamp()) * 1000
        replay.begin_risk_month(start)
        replay.month_equity[start] = Decimal(10_000)
        # Above the win trigger: 20x.
        replay.cash = Decimal(12_500)
        self.assertEqual(replay.scheduled_leverage(), Decimal(20))
        # A win-leverage trade that closes at a net loss disarms the month.
        replay.position_win_leveraged = True
        replay.settle_win_leverage_rearm({"net_pnl_usdt": Decimal("-1800"), "side": "long",
                                          "signal_ms": start, "exit_reason": "stop",
                                          "entry_window": "new_york_am", "exit_ms": start + MINUTE})
        self.assertTrue(replay.month_win_disarmed)
        event, = (event for event in replay.events if event["event"] == "win_leverage_disarmed")
        self.assertEqual(event["net_pnl_usdt"], Decimal("-1800"))
        # Still above the win trigger, but disarmed: base leverage for the rest of the month.
        self.assertIsNone(replay.scheduled_leverage())
        # A new month re-arms the win tier.
        next_month = int(datetime(2026, 4, 1, tzinfo=UTC).timestamp()) * 1000
        replay.mark_month_end(next_month, 100_000)
        replay.month_equity[next_month] = Decimal(10_000)
        self.assertFalse(replay.month_win_disarmed)
        replay.cash = Decimal(12_500)
        self.assertEqual(replay.scheduled_leverage(), Decimal(20))
        # A winning win-leverage trade does not disarm.
        replay.position_win_leveraged = True
        replay.settle_win_leverage_rearm({"net_pnl_usdt": Decimal("3500"), "side": "long",
                                          "signal_ms": next_month, "exit_reason": "target",
                                          "entry_window": "new_york_am", "exit_ms": next_month + MINUTE})
        self.assertFalse(replay.month_win_disarmed)
        self.assertEqual(replay.counts["win_leverage_disarmed.win_loss_rearm"], 1)
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), monthly_win_loss_rearm=True)
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), monthly_win_loss_rearm=True, monthly_win_rearm_on_high=True)

    def test_equity_drawdown_cut_spans_months_until_rearm(self):
        unit = Decimal(1)
        contract = Contract(unit, unit, unit, Decimal("0.01"))
        tiers = [{"instFamily": "BTC-USDT", "maxSz": "340000", "maxLever": "100", "imr": "0.01"}]
        margin = CrossMarginSizing.from_position_tiers(Decimal(10), tiers)
        rules = replace(SilverBulletRules(), monthly_loss_cut=Decimal("0.10"),
                        monthly_win_trigger=Decimal("0.20"), monthly_win_leverage=Decimal(25),
                        equity_dd_cut=Decimal("0.45"), equity_dd_rearm=Decimal("0.8"))
        replay = SilverBulletReplay(contract, Costs(), Decimal(10_000), rules, cross_margin=margin)
        start = int(datetime(2026, 3, 1, tzinfo=UTC).timestamp()) * 1000
        replay.begin_risk_month(start)
        replay.month_equity[start] = Decimal(10_000)
        # A modest equity high raises the peak and stays at base leverage.
        replay.cash = Decimal(11_500)
        self.assertIsNone(replay.scheduled_leverage())
        self.assertEqual(replay.run_peak_equity, Decimal(11_500))
        # Below the cut line: still base leverage.
        replay.cash = Decimal(10_500)
        self.assertIsNone(replay.scheduled_leverage())
        # A 45% drawdown from the peak trips the account cut.
        replay.cash = Decimal(6_000)
        self.assertEqual(replay.scheduled_leverage(), Decimal(1))
        # Recovery to 80% of the peak releases the cut (month PnL is negative here,
        # so no monthly tier applies and base leverage resumes).
        replay.cash = Decimal(9_200)
        self.assertIsNone(replay.scheduled_leverage())
        self.assertFalse(replay.account_dd_tripped)
        # Between the cut line and the rearm line it trips again.
        replay.cash = Decimal(6_200)
        self.assertEqual(replay.scheduled_leverage(), Decimal(1))
        # A new all-time high also releases the cut (and passes the win trigger).
        replay.cash = Decimal(12_000)
        self.assertEqual(replay.scheduled_leverage(), Decimal(25))
        self.assertFalse(replay.account_dd_tripped)
        # The trip survives a month boundary.
        replay.cash = Decimal(6_500)
        self.assertEqual(replay.scheduled_leverage(), Decimal(1))
        replay.mark_month_end(start + 31 * 24 * 60 * 60 * 1000, 6_500)
        self.assertEqual(replay.scheduled_leverage(), Decimal(1))

    def test_equity_drawdown_rule_validation(self):
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), equity_dd_cut=Decimal(0))
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), equity_dd_cut=Decimal(1))
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), equity_dd_cut=Decimal("0.45"), equity_dd_rearm=Decimal("0.4"))

    def test_monthly_targets_require_both_thresholds_in_the_same_complete_month(self):
        def month(openings, rate, *, full=True):
            return {"full_month": full, "openings": openings,
                    "net_return": Decimal(rate) if rate is not None else None}

        result = monthly_targets([
            month(30, "0.50"), month(50, "0.25"), month(29, "1"), month(100, None),
            month(100, "2", full=False),
        ])
        self.assertEqual(result["full_months"], 4)
        self.assertEqual(result["months_meeting_openings"], 3)
        self.assertEqual(result["months_meeting_net_return"], 2)
        self.assertEqual(result["months_meeting_floor"], 3)
        self.assertEqual(result["months_meeting_both"], 1)
        self.assertTrue(result["average_target_met"])
        self.assertFalse(result["floor_target_met"])
        self.assertFalse(result["all_full_months_met"])
        self.assertTrue(monthly_targets([month(30, "0.50")])["all_full_months_met"])
        self.assertTrue(monthly_targets([
            month(30, "0.50"), month(40, "0.21"),
        ])["floor_target_met"])
        self.assertTrue(monthly_targets([
            month(10, "0.50"), month(40, "0.21"),
        ])["all_acceptance_targets_met"])
        self.assertFalse(monthly_targets([
            month(30, "0.50"), month(40, "0.11"),
        ])["all_acceptance_targets_met"])
        self.assertFalse(monthly_targets([])["all_full_months_met"])

    def test_smt_requires_a_reclaimed_btc_sweep_without_prior_or_concurrent_eth_break(self):
        for side in (LONG, SHORT):
            for eth_break in (None, 4, 5):
                with self.subTest(side=side, eth_break=eth_break):
                    def price(ticks):
                        return 100 + side * (ticks - 100)

                    btc, reference = [], {}
                    for i in range(6):
                        when = i * FIFTEEN
                        b = 90 if i == 2 else 89 if i == 5 else 94
                        e = 89 if i == eth_break else 90 if i == 2 else 94
                        lo, hi = sorted((price(b), price(105)))
                        e_lo, e_hi = sorted((price(e), price(105)))
                        btc.append(Bar(when, price(98), hi, lo, price(97)))
                        reference[when] = (Decimal(e_hi), Decimal(e_lo))
                    smt = IntermarketDivergence(reference)
                    for bar in btc:
                        smt.update(bar)
                    confirmed = 6 * FIFTEEN
                    self.assertIsNone(smt.latest_at(confirmed - MINUTE))
                    self.assertIsNone(smt.latest_at(confirmed + SMT_VALID_FOR))
                    if eth_break is None:
                        result = smt.latest_at(confirmed)
                        self.assertEqual(result.side, side)
                        self.assertEqual(result.pivot_ms, 2 * FIFTEEN)
                        self.assertEqual(result.sweep_ms, 5 * FIFTEEN)
                        self.assertEqual(result.reference_level, Decimal(price(90)))
                    else:
                        self.assertIsNone(smt.latest_at(confirmed))

    def test_smt_gate_uses_only_divergence_known_before_displacement(self):
        start = local_ms(date(2026, 7, 13), 10)
        cases = (
            ("required", LONG, start, True),
            ("required", LONG, start + MINUTE, False),
            ("required", SHORT, start, False),
            ("veto", SHORT, start, False),
            ("veto", SHORT, start + MINUTE, True),
        )
        for mode, side, confirmed, expected in cases:
            with self.subTest(mode=mode, side=side, confirmed=confirmed):
                rules = replace(SESSION_FVG_RULES, signal_minutes=1, smt_mode=mode)
                strategy = SilverBulletStrategy(rules, reference={})
                strategy.smt.recent.append(Divergence(
                    side, start - DAY, confirmed - FIFTEEN, confirmed, 99_950, Decimal(100), Decimal(101),
                ))
                strategy.pools.append(Pool(SHORT, 102_000, start - DAY, start, start + DAY, "prior_day"))
                for bar in (
                    Bar(start - MINUTE, 100_000, 100_100, 99_950, 100_050),
                    Bar(start, 100_050, 100_450, 100_030, 100_420),
                    Bar(start + MINUTE, 100_420, 100_500, 100_300, 100_450),
                ):
                    signal = strategy.on_bar(bar, None, eligible=True, filled_windows=set())
                self.assertEqual(signal is not None, expected)
                if expected:
                    self.assertEqual(signal.model_details.get("smt_confirmed_ms"),
                                     start if mode == "required" else None)

    def test_external_draw_ignores_internal_and_late_confirmed_levels(self):
        start = local_ms(date(2026, 7, 13), 10)
        rules = replace(SESSION_FVG_RULES, signal_minutes=1, draw_mode="external")
        replay = self.replay(rules)
        strategy = replay.strategy
        expires = start + 12 * MINUTE
        strategy.pools.extend((
            Pool(SHORT, 101_200, start - DAY, start, expires, "swing_15m"),
            Pool(SHORT, 101_400, start - DAY, start + MINUTE, expires, "prior_day"),
            Pool(SHORT, 102_000, start - DAY, start, expires, "prior_week"),
        ))
        for bar in (
            Bar(start - MINUTE, 100_000, 100_100, 99_950, 100_050),
            Bar(start, 100_050, 100_450, 100_030, 100_420),
            Bar(start + MINUTE, 100_420, 100_500, 100_300, 100_450),
        ):
            signal = strategy.on_bar(bar, None, eligible=True, filled_windows=set())
        self.assertIsNotNone(signal)
        self.assertEqual(signal.target, 102_000)
        self.assertEqual(signal.model_details["draw_source"], "prior_week")
        self.assertEqual(signal.model_details["entry_deadline_ms"], expires)

    def test_window_draw_is_locked_from_the_open_and_cannot_be_replaced(self):
        start = local_ms(date(2026, 7, 13), 10)
        rules = replace(SESSION_FVG_RULES, signal_minutes=1, draw_mode="window-external")
        for case in ("upper", "touched", "tie", "lower"):
            with self.subTest(case=case):
                replay = self.replay(rules)
                strategy = replay.strategy
                lower = {"upper": 98_800, "touched": 98_800, "tie": 99_100, "lower": 99_300}[case]
                selected = Pool(SHORT, 101_000, start - DAY, start, start + DAY, "prior_day")
                strategy.pools.extend((
                    selected,
                    Pool(LONG, lower, start - DAY, start, start + DAY, "asia"),
                    Pool(SHORT, 100_900, start - DAY, start + MINUTE, start + DAY, "prior_day"),
                    Pool(SHORT, 102_500, start - DAY, start, start + DAY, "prior_week"),
                    Pool(SHORT, 100_850, start - DAY, start, start + DAY, "swing_15m"),
                ))
                for bar in (
                    Bar(start - MINUTE, 100_050, 100_120, 99_950, 100_100),
                    Bar(start, 100_050, 100_450, 100_030, 100_420),
                    Bar(start + MINUTE, 100_420, 101_000 if case == "touched" else 100_500, 100_300, 100_450),
                ):
                    signal = strategy.on_bar(bar, None, eligible=True, filled_windows=set())
                if case == "upper":
                    self.assertIsNotNone(signal)
                    self.assertEqual(signal.target, selected.price)
                    self.assertEqual(signal.model_details["draw_selected_ms"], start)
                    self.assertEqual(signal.model_details["draw_selection_open_ticks"], 100_050)
                else:
                    self.assertIsNone(signal)

    def test_fvg_midpoint_rounds_toward_a_deeper_retrace(self):
        self.assertEqual(fvg_entry(LONG, 100_100, 100_301, midpoint=True), 100_200)
        self.assertEqual(fvg_entry(SHORT, 100_100, 100_301, midpoint=True), 100_201)

    def test_local_mss_requires_the_first_break_and_holds_it_at_fvg_confirmation(self):
        start = local_ms(date(2026, 7, 13), 10)
        for side in (LONG, SHORT):
            for case in ("first_break", "already_broken", "break_failed"):
                with self.subTest(side=side, case=case):
                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    def candle(offset, opening, high, low, close):
                        low, high = sorted((price(low), price(high)))
                        return Bar(start + offset * MINUTE, price(opening), high, low, price(close))

                    strategy = SilverBulletStrategy(replace(SESSION_FVG_RULES, signal_minutes=1, local_mss=True))
                    strategy.pools.append(Pool(-side, price(102_000), start - DAY, start - DAY, start + DAY, "prior_day"))
                    for off in range(-6, -1):
                        bar = candle(off, 100_050, 100_250 if off == -4 else 100_180, 99_970, 100_060)
                        strategy.on_bar(bar, None, eligible=False, filled_windows=set())
                    failed = case == "break_failed"
                    broken = case == "already_broken"
                    sequence = (
                        candle(-1, 100_050, 100_270 if broken else 100_160, 99_960, 100_260 if broken else 100_100),
                        candle(0, 100_110, 100_500, 100_090, 100_440),
                        candle(1, 100_220 if failed else 100_350, 100_510,
                               100_180 if failed else 100_300, 100_230 if failed else 100_450),
                    )
                    for bar in sequence:
                        signal = strategy.on_bar(bar, None, eligible=True, filled_windows=set())
                    if case == "first_break":
                        self.assertIsNotNone(signal)
                        self.assertEqual(signal.setup.pivot, price(100_250))
                        self.assertEqual(signal.model_details["mss_pivot_open_ms"], start - 4 * MINUTE)
                        self.assertEqual(signal.model_details["mss_pivot_confirmed_ms"], start - MINUTE)
                        self.assertEqual(signal.setup.mss_close, start + MINUTE)
                        self.assertEqual(signal.confirmed, start + 2 * MINUTE)
                    else:
                        self.assertIsNone(signal)

    def test_prior_day_dealing_range_checks_entry_side_and_confirmation_time(self):
        start = local_ms(date(2026, 7, 13), 10)
        rules = replace(SESSION_FVG_RULES, signal_minutes=1, prior_day_dealing_range=True)
        for side in (LONG, SHORT):
            for upper, delay, accepted in ((102_000, 0, True), (101_598, 0, False), (102_000, MINUTE, False)):
                with self.subTest(side=side, upper=upper, delay=delay):
                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    strategy = SilverBulletStrategy(rules)
                    confirmed = start + delay
                    low, high = sorted((price(99_000), price(upper)))
                    strategy.prior_day = PriceRange(
                        Window("prior_day", confirmed - DAY, confirmed), high, low, confirmed, True,
                    )
                    strategy.pools.append(Pool(-side, price(103_000), start - DAY, start - DAY, start + DAY, "prior_day"))
                    for i, (opening, high, low, close) in enumerate((
                        (100_000, 100_100, 99_950, 100_050),
                        (100_050, 100_450, 100_030, 100_420),
                        (100_420, 100_500, 100_300, 100_450),
                    ), start=-1):
                        low, high = sorted((price(low), price(high)))
                        signal = strategy.on_bar(
                            Bar(start + i * MINUTE, price(opening), high, low, price(close)),
                            None, eligible=True, filled_windows=set(),
                        )
                    if accepted:
                        self.assertIsNotNone(signal)
                        self.assertEqual(signal.entry, price(100_299))
                        self.assertEqual(signal.model_details["dealing_range_confirmed_ms"], start)
                    else:
                        self.assertIsNone(signal)

    def test_reclaim_mss_pivot_must_be_confirmed_at_sweep_open(self):
        start = local_ms(date(2026, 7, 13), 10)
        rules = replace(SESSION_FVG_RULES, signal_minutes=1, local_mss=True,
                        sweep_lookback_bars=15, sweep_reclaim_bars=5)
        for breach_offset in (-2, -1):
            with self.subTest(breach_offset=breach_offset):
                strategy = SilverBulletStrategy(rules)
                strategy.pools.extend((
                    Pool(LONG, 99_950, start - DAY, start - DAY, start + DAY, "prior_day"),
                    Pool(SHORT, 102_000, start - DAY, start - DAY, start + DAY, "prior_day"),
                ))
                for off in range(-6, 0):
                    high = 100_250 if off == -4 else 100_180
                    low = 99_800 if off == breach_offset else 99_970
                    strategy.on_bar(Bar(start + off * MINUTE, 100_050, high, low, 100_060),
                                    None, eligible=False, filled_windows=set())
                strategy.on_bar(Bar(start, 100_110, 100_500, 100_090, 100_440),
                                None, eligible=True, filled_windows=set())
                signal = strategy.on_bar(Bar(start + MINUTE, 100_350, 100_510, 100_300, 100_450),
                                         None, eligible=True, filled_windows=set())
                if breach_offset == -1:
                    self.assertIsNotNone(signal)
                    self.assertEqual(signal.setup.sweep.ts, signal.model_details["mss_pivot_confirmed_ms"])
                else:
                    self.assertIsNone(signal)

    def test_structure_exits_apply_after_two_right_candles_on_both_sides(self):
        for side, minutes in product((LONG, SHORT), EXIT_STRUCTURE_MINUTES):
            with self.subTest(side=side, minutes=minutes):
                rules = replace(SESSION_FVG_RULES, signal_minutes=1, structural_exits=True,
                                exit_structure_minutes=minutes)
                replay = self.replay(rules)

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def candle(ts, opening, high, low, close):
                    low, high = sorted((price(low), price(high)))
                    return Bar(ts, price(opening), high, low, price(close))

                setup = Setup(side, None, 108_000, 98_000, None, price(98_000), price(108_000))
                replay.make_order(Signal(setup, self.start, 99_990, 100_010, 100_000))
                replay.execute(candle(self.start, 99_999, 100_200, 99_900, 100_100), None)
                self.assertIsNotNone(replay.position)

                duration = minutes * MINUTE
                first = self.start + duration
                last_minute = 5 * minutes - 1
                for i in range(last_minute + 1):
                    now = first + i * MINUTE
                    is_pivot = i // minutes == 2
                    bar = candle(now, 101_300, 104_000 if is_pivot else 102_500,
                                 100_500 if is_pivot else 101_100, 101_400)
                    replay.execute(bar, None)
                    replay.update_strategy(bar, True, True)
                    if i < last_minute:
                        self.assertEqual(replay.position.stop, price(98_000))
                        self.assertEqual(replay.position.target, price(108_000))

                self.assertEqual(replay.position.stop, price(100_499))
                self.assertEqual(replay.position.target, price(104_000))
                effective = first + 5 * duration
                moves = [event for event in replay.events if event["event"] in ("stop_moved", "target_moved")]
                self.assertEqual([event["time_ms"] for event in moves], [effective, effective])
                self.assertTrue(all(event["pivot_open_ms"] == first + 2 * duration
                                    and event["pivot_confirmed_ms"] == effective for event in moves))
                replay.execute(candle(effective, 101_400, 104_001, 101_200, 102_000), None)
                self.assertIsNone(replay.position)
                trade, = replay.trades
                self.assertEqual(trade["exit_reason"], "target")
                self.assertEqual(trade["exit_price"], replay.contract.price(price(104_000)))

    def test_scheduled_reviews_use_net_stop_and_honor_opening_protective_orders(self):
        cases = (
            (100_050, False, False, False, "flatten", "time"),
            (100_250, False, False, False, "eligible", "stop"),
            (100_250, False, False, True, "flatten", "time"),
            (98_000, True, False, False, "eligible", "stop"),
            (100_050, False, True, False, "flatten", "stop"),
        )
        policies = (("overnight_review", "protected"), ("next_window_review", "protected"),
                    ("next_window_review", "flat"))
        for side, (stage, policy), (stop, partial, gap, funding_debit, decision, reason) in product(
            (LONG, SHORT), policies, cases,
        ):
            with self.subTest(side=side, stage=stage, policy=policy, stop=stop,
                              partial=partial, gap=gap, funding_debit=funding_debit):
                overnight = stage == "overnight_review"
                rules = replace(STRUCTURAL_STOP_RULES, overnight_policy=policy if overnight else None,
                                next_window_policy=None if overnight else policy)
                replay = self.replay(rules)
                replay.strategy.begin_day(self.day)
                cutoff = local_ms(self.day, 16 if overnight else 14)
                actual = (replay.strategy.overnight_review if overnight else
                          replay.strategy.next_window_reviews["new_york_am"])
                self.assertEqual(actual, cutoff)
                self.assertEqual(replay.strategy.position_end, local_ms(date(2026, 1, 11), 16))
                if policy == "flat":
                    decision, reason = "flatten", "stop" if gap else "time"

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def run_minute(ts, opening, high, low, close, funding=None):
                    low, high = sorted((price(low), price(high)))
                    replay.execute(Bar(ts, price(opening), high, low, price(close)), funding)

                target = price(103_000)
                setup = Setup(side, None, 108_000, 98_000, None, price(98_000), target)
                replay.make_order(Signal(setup, self.start, 99_990, 100_010, 100_000, model_details={
                    "entry_window": "new_york_am", "entry_deadline_ms": self.start + 5 * MINUTE,
                    "position_deadline_ms": replay.strategy.position_end, f"{stage}_ms": cutoff,
                }, second_target_ticks=price(108_000) if partial else None))
                run_minute(self.start, 99_999, 100_200, 99_900, 100_100)
                if partial:
                    run_minute(self.start + MINUTE, 100_200, 103_001, 100_100, 102_000)
                    self.assertIsNotNone(replay.position.first_exit)
                if funding_debit:
                    run_minute(cutoff - MINUTE, 102_000, 102_050, 101_950, 102_010,
                               (side * Decimal("0.002"), replay.contract.price(100_000)))
                replay.position.protection_stop = price(stop)

                if gap:
                    run_minute(cutoff, stop - 2, stop + 1, stop - 10, stop - 2)
                else:
                    run_minute(cutoff, 102_000, 102_050, 101_950, 102_010)
                review, = [e for e in replay.events if e["event"] == stage]
                self.assertEqual(review["reason"], decision)
                if decision == "eligible":
                    self.assertIsNotNone(replay.position)
                    run_minute(cutoff + MINUTE, 102_000, 102_050, stop, 102_010)
                    self.assertEqual(replay.trades[-1]["net_pnl_usdt"], review["net_pnl_at_stop_usdt"])
                self.assertIsNone(replay.position)
                self.assertEqual(replay.trades[-1]["exit_reason"], reason)

    def test_next_window_review_uses_enabled_windows_and_local_calendar(self):
        rules = replace(STRUCTURAL_STOP_RULES, next_window_policy="protected",
                        entry_windows=("london", "new_york_pm"))
        strategy = SilverBulletStrategy(rules)
        strategy.begin_day(date(2026, 3, 7))
        london, _, pm = strategy.openings
        self.assertEqual(strategy.next_window_details(london, strategy.position_end), {
            "next_window_review_ms": local_ms(date(2026, 3, 7), 14),
        })
        summer_open = int(datetime(2026, 3, 8, 7, tzinfo=UTC).timestamp() * 1000)
        self.assertEqual(strategy.next_window_details(pm, strategy.position_end), {"next_window_review_ms": summer_open})
        self.assertEqual(strategy.next_window_details(pm, summer_open), {})

        strategy = SilverBulletStrategy(replace(rules, weekdays_only=True))
        strategy.begin_day(date(2026, 3, 6))
        self.assertEqual(strategy.next_window_reviews["new_york_pm"], local_ms(date(2026, 3, 9), 3))
        self.assertEqual(strategy.next_window_details(strategy.openings[-1], strategy.position_end), {})

    def test_same_day_overnight_policy_sets_the_deadline_in_new_york_time(self):
        strategy = SilverBulletStrategy(replace(STRUCTURAL_STOP_RULES, overnight_policy="flat"))
        for day, utc_hour in ((date(2026, 1, 10), 21), (date(2026, 7, 10), 20)):
            with self.subTest(day=day):
                strategy.begin_day(day)
                expected = datetime(day.year, day.month, day.day, utc_hour, tzinfo=UTC)
                self.assertEqual(strategy.position_end, int(expected.timestamp()) * 1000)
                self.assertIsNone(strategy.overnight_review)

    def test_legacy_calendar_quota_can_be_disabled_without_lifting_the_daily_cap(self):
        for accrue, windows_filled, expected in ((True, 0, False), (False, 0, True), (False, 2, False)):
            with self.subTest(accrue=accrue, windows_filled=windows_filled):
                replay = self.replay(replace(STRUCTURAL_STOP_RULES, accrue_daily_quota=accrue))
                replay.first_day = replay.fill_day = self.start // DAY
                replay.counts["entry.filled"] = 1
                if windows_filled:
                    replay.window_fills.update(("london", "new_york_am"))
                with patch.object(replay.strategy, "on_bar", return_value=None) as on_bar:
                    for offset in range(5):
                        bar = Bar(self.start + offset * MINUTE, 100_000, 100_100, 99_900, 100_000)
                        replay.update_strategy(bar, enabled=True, busy_at_open=False)
                self.assertEqual(on_bar.call_count, 1)
                self.assertEqual(on_bar.call_args.kwargs["eligible"], expected)

    def test_structure_exits_adjust_the_remainder_after_the_first_liquidity_fill(self):
        cases = ((False, False, False), (True, False, False), (True, True, False), (False, False, True))
        for side, (requires_protection, funding_debit, current_risk) in product((LONG, SHORT), cases):
            with self.subTest(side=side, requires_protection=requires_protection,
                              funding_debit=funding_debit, current_risk=current_risk):
                rules = replace(STRUCTURAL_STOP_RULES, structural_exits=True, exit_structure_minutes=1,
                                target_requires_protected_stop=requires_protection,
                                target_uses_current_risk=current_risk)
                replay = self.replay(rules)

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def minute(offset, opening, high, low, close, funding=None):
                    low, high = sorted((price(low), price(high)))
                    bar = Bar(self.start + offset * MINUTE, price(opening), high, low, price(close))
                    replay.execute(bar, funding)
                    replay.update_structural_exits(bar)

                setup = Setup(side, None, 112_000, 98_000, None, price(98_000), price(103_000))
                replay.make_order(Signal(setup, self.start, 99_990, 100_010, 100_000,
                                         second_target_ticks=price(112_000)))
                minute(0, 99_999, 100_200, 99_900, 100_100)
                quantity = replay.position.order.quantity
                for offset in range(1, 6):
                    minute(offset, 101_000, 102_700 if offset == 3 else 102_200,
                           100_200 if offset == 3 else 100_400, 101_500)
                self.assertEqual(replay.position.target, price(103_000))
                self.assertEqual(replay.position.stop, price(100_199))

                minute(6, 101_800, 103_001, 101_200, 102_500)
                self.assertEqual(replay.position.first_exit.price, replay.contract.price(price(103_000)))
                self.assertLess(replay.position.remaining, quantity)
                self.assertEqual(replay.position.target, price(112_000))
                funding = (side * Decimal("0.04"), replay.contract.price(100_000))
                for offset in range(7, 12):
                    minute(offset, 103_600, 106_000 if offset == 9 else 104_200, 103_500, 103_900,
                           funding if funding_debit and offset == 7 else None)
                    if offset < 11:
                        self.assertEqual(replay.position.target, price(112_000))
                if funding_debit:
                    self.assertEqual(replay.position.target, price(112_000))
                    kept, = [event for event in replay.events if event["event"] == "target_kept"]
                    self.assertEqual(kept["reason"], "stop_not_protected")
                    self.assertEqual(kept["target_ticks"], price(106_000))
                    self.assertLess(kept["net_pnl_at_stop_usdt"], 0)
                    continue
                self.assertEqual(replay.position.target, price(106_000))
                move, = [event for event in replay.events if event["event"] == "target_moved"]
                self.assertEqual(move["partial_exit_ms"], self.start + 7 * MINUTE)
                self.assertEqual(move["time_ms"], self.start + 12 * MINUTE)
                if requires_protection:
                    self.assertGreaterEqual(move["net_pnl_at_stop_usdt"], 0)

                minute(12, 104_000, 106_001, 103_500, 105_900)
                trade, = replay.trades
                self.assertEqual(trade["first_exit_price"], replay.contract.price(price(103_000)))
                self.assertEqual(trade["exit_price"], replay.contract.price(price(106_000)))
                self.assertEqual(trade["first_exit_contracts"] + trade["final_exit_contracts"], quantity)
                if current_risk:
                    self.assertEqual(move["net_pnl_at_target_usdt"], trade["net_pnl_usdt"])

    def test_dynamic_target_requires_profit_and_coverage_of_current_net_risk(self):
        rules = replace(STRUCTURAL_STOP_RULES, structural_exits=True, exit_structure_minutes=1,
                        target_uses_current_risk=True, confirmed_structure_stop=True)
        cases = ((False, False, None, False), (True, False, None, True), (True, True, None, False),
                 (True, False, Decimal("0.25"), True), (True, False, Decimal("0.5"), False))
        for side, (stop_advanced, funding_debit, floor, move_target) in product((LONG, SHORT), cases):
            with self.subTest(side=side, stop_advanced=stop_advanced, funding_debit=funding_debit, floor=floor):
                replay = self.replay(replace(rules, target_min_initial_r=floor))

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def minute(offset, opening, high, low, close, funding=None):
                    low, high = sorted((price(low), price(high)))
                    bar = Bar(self.start + offset * MINUTE, price(opening), high, low, price(close))
                    replay.execute(bar, funding)
                    replay.update_structural_exits(bar)

                old_stop, target = price(98_000), price(104_000)
                setup = Setup(side, None, 104_000, 96_000, None, old_stop, target)
                replay.make_order(Signal(setup, self.start, 99_990, 100_010, 100_000))
                minute(0, 99_999, 100_200, 99_900, 100_100)
                if stop_advanced:
                    replay.position.protection_stop = price(100_199)
                funding = (side * Decimal("0.0075"), Decimal(10_000))
                for offset in range(1, 6):
                    minute(offset, 100_350, 100_700 if offset == 3 else 100_550, 100_300, 100_450,
                           funding if funding_debit and offset == 1 else None)
                    if offset < 5:
                        self.assertEqual(replay.position.target, target)

                new_target = price(100_700)
                self.assertFalse(replay.target_has_net_r(side, 100_000, old_stop, new_target))
                decision, = [e for e in replay.events if e["event"] in ("target_moved", "target_kept")]
                self.assertEqual(decision["event"], "target_moved" if move_target else "target_kept")
                self.assertEqual(replay.position.target, new_target if move_target else target)
                if floor is not None:
                    self.assertEqual(decision["min_net_pnl_at_target_usdt"], replay.position.order.expected_risk * floor)
                if move_target:
                    minute(6, 100_400, 100_701, 100_300, 100_650)
                    self.assertEqual(replay.trades[0]["net_pnl_usdt"], decision["net_pnl_at_target_usdt"])
                elif floor is not None:
                    self.assertEqual(decision["reason"], "initial_r_floor")
                    self.assertLess(decision["net_pnl_at_target_usdt"], decision["min_net_pnl_at_target_usdt"])
                    self.assertGreater(decision["net_pnl_at_target_usdt"], -decision["net_pnl_at_stop_usdt"])
                elif funding_debit:
                    self.assertLess(decision["net_pnl_at_target_usdt"], 0)
                else:
                    self.assertGreater(decision["net_pnl_at_target_usdt"], 0)
                    self.assertLess(decision["net_pnl_at_target_usdt"], -decision["net_pnl_at_stop_usdt"])

    def test_confirmed_structure_stop_requires_a_close_beyond_the_preceding_swing(self):
        for side, minutes in product((LONG, SHORT), EXIT_STRUCTURE_MINUTES):
            for swept in (False, True):
                with self.subTest(side=side, minutes=minutes, swept=swept):
                    rules = replace(SESSION_FVG_RULES, signal_minutes=1, structural_exits=True,
                                    exit_structure_minutes=minutes, confirmed_structure_stop=True)
                    replay = self.replay(rules)

                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    def candle(ts, opening, high, low, close):
                        low, high = sorted((price(low), price(high)))
                        return Bar(ts, price(opening), high, low, price(close))

                    entry = self.start
                    setup = Setup(side, None, 108_000, 98_000, None, price(98_000), price(108_000))
                    replay.make_order(Signal(setup, entry, 99_990, 100_010, 100_000))
                    replay.execute(candle(entry, 99_999, 100_200, 99_900, 100_100), None)
                    duration = minutes * MINUTE
                    first = entry + duration
                    last_minute = 10 * minutes - 1
                    for i in range(last_minute + 1):
                        group = i // minutes
                        high = {2: 101_500, 8: 101_650, 9: 101_700}.get(group, 101_450)
                        low = 100_400 if group == 5 else 100_399 if swept and group == 8 else 100_600
                        close = 101_600 if i == last_minute else 101_400
                        bar = candle(first + i * MINUTE, 101_300, high, low, close)
                        replay.execute(bar, None)
                        self.assertEqual(replay.position.stop, price(98_000))
                        replay.update_strategy(bar, True, True)
                    moves = [event for event in replay.events if event["event"] == "stop_moved"]
                    if swept:
                        self.assertEqual(moves, [])
                        self.assertEqual(replay.position.stop, price(98_000))
                    else:
                        moved, = moves
                        self.assertEqual(moved["reason"], "structure_break")
                        self.assertEqual(moved["break_pivot_open_ms"], first + 2 * duration)
                        self.assertEqual(moved["pivot_confirmed_ms"], first + 8 * duration)
                        self.assertEqual(moved["time_ms"], first + 10 * duration)
                        self.assertEqual(replay.position.stop, price(100_399))
                        replay.execute(candle(first + 10 * duration, 101_300, 101_700, 100_399, 100_800), None)
                        self.assertEqual(replay.trades[-1]["exit_reason"], "stop")

    def test_fvg_origin_structure_exit_waits_for_a_confirmed_swing_and_the_next_open(self):
        cases = ("break", "wick", "far_edge", "spent_pivot", "partial")
        for side, case in product((LONG, SHORT), cases):
            with self.subTest(side=side, case=case):
                rules = replace(STRUCTURAL_STOP_RULES, signal_minutes=1, structural_exits=True,
                                fvg_origin_structure_exit=True)
                replay = self.replay(rules)
                entry = 100_000

                def price(ticks):
                    return entry + side * (ticks - entry)

                def observe(step, opening, high, low, close):
                    low, high = sorted((price(low), price(high)))
                    bar = Bar(self.start + step * MINUTE, price(opening), high, low, price(close))
                    replay.execute(bar, None)
                    replay.update_strategy(bar, False, True)

                target = price(101_200 if case == "partial" else 108_000)
                setup = Setup(side, None, 108_000, 98_000, None, price(98_000), target)
                low, high = sorted((price(99_950), price(100_150)))
                details = {"entry_window": "new_york_am", "fvg_origin_ticks": price(99_900),
                           "entry_deadline_ms": self.start + 60 * MINUTE, "position_deadline_ms": self.start + DAY}
                signal = Signal(setup, self.start, low, high, entry, model_details=details,
                                second_target_ticks=price(108_000) if case == "partial" else None)
                replay.make_order(signal)
                observe(0, 99_999, 100_900, 99_800, 100_650)
                for step in range(1, 6):
                    high = 101_300 if case == "partial" and step == 4 else 101_000
                    observe(step, 100_750, high, 100_200 if step == 3 else 100_400, 100_800)
                    self.assertIsNone(replay.position.market_exit_on_open)
                close = {"wick": 100_250, "far_edge": 99_930, "spent_pivot": 99_930}.get(case, 99_800)
                observe(6, 100_800, 101_000, 99_700, close)
                if case == "spent_pivot":
                    observe(7, 100_100, 100_200, 99_750, 99_820)
                scheduled = [event for event in replay.events if event["event"] == "exit_scheduled"]
                if case != "break":
                    self.assertEqual(scheduled, [])
                    if case == "partial":
                        self.assertIsNotNone(replay.position.first_exit)
                    continue
                event, = scheduled
                exit_time = self.start + 7 * MINUTE
                self.assertEqual(event["failure_pivot_confirmed_ms"], self.start + 6 * MINUTE)
                self.assertEqual(event["failure_pivot_ticks"], price(100_200))
                self.assertEqual(event["time_ms"], exit_time)
                self.assertEqual(replay.trades, [])
                observe(7, 99_810, 100_100, 99_750, 99_900)
                trade, = replay.trades
                self.assertEqual((trade["exit_ms"], trade["exit_reason"]), (exit_time, "fast_fvg_failure"))
                self.assertEqual(trade["exit_price"], replay.market_price(price(99_810), side,
                                                                          replay.costs.time_slippage_bps))

    def test_confirmed_stop_can_use_a_recent_unbroken_reference_from_before_entry(self):
        for side, case in product((LONG, SHORT), ("fresh", "broken", "stale", "disabled")):
            with self.subTest(side=side, case=case):
                rules = replace(STRUCTURAL_STOP_RULES, structural_exits=True, exit_structure_minutes=1,
                                confirmed_structure_stop=True, seed_stop_reference=case != "disabled")
                replay = self.replay(rules)

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def bar(offset, opening, high, low, close):
                    low, high = sorted((price(low), price(high)))
                    return Bar(self.start + offset * MINUTE, price(opening), high, low, price(close))

                age = 60 if case == "stale" else 0
                for i in range(-6 - age, 0):
                    high = 101_500 if i == -4 - age else 101_600 if i == -1 and case == "broken" else 101_200
                    close = 101_520 if i == -1 and case == "broken" else 100_800
                    replay.update_structural_exits(bar(i, 100_700, high, 99_900, close))

                setup = Setup(side, None, 108_000, 98_000, None, price(98_000), price(108_000))
                replay.make_order(Signal(setup, self.start, 99_990, 100_010, 100_000))
                entry = bar(0, 99_999, 101_300, 99_900, 100_600)
                replay.execute(entry, None)
                replay.update_structural_exits(entry)
                for i in range(1, 7):
                    item = bar(i, 100_900, 101_700 if i == 6 else 101_300,
                               100_350 if i == 3 else 100_500, 101_600 if i == 6 else 101_100)
                    replay.execute(item, None)
                    self.assertEqual(replay.position.stop, price(98_000))
                    replay.update_structural_exits(item)

                moves = [event for event in replay.events if event["event"] == "stop_moved"]
                if case != "fresh":
                    self.assertEqual(moves, [])
                    continue
                moved, = moves
                self.assertTrue(moved["entry_structure_reference"])
                self.assertEqual(moved["break_pivot_confirmed_ms"], self.start - MINUTE)
                self.assertEqual(moved["pivot_open_ms"], self.start + 3 * MINUTE)
                self.assertEqual(moved["time_ms"], self.start + 7 * MINUTE)
                self.assertEqual(replay.position.stop, price(100_349))

    def test_month_lock_waits_for_both_target_thresholds_and_a_flat_account(self):
        rules = replace(SilverBulletRules(), signal_minutes=1, lock_monthly_targets=True)
        replay = self.replay(rules)
        start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 1000
        next_month = int(datetime(2026, 2, 1, tzinfo=UTC).timestamp()) * 1000
        replay.begin_risk_month(start)
        replay.month_equity[start] = Decimal(10_000)
        replay.month_openings = 29
        replay.cash = Decimal(15_000)
        open_time = self.start + MINUTE
        setup = Setup(LONG, None, 108_000, 98_000, None, 98_000, 108_000)
        with patch.object(replay.strategy, "on_bar", return_value=None) as observe:
            replay.update_strategy(Bar(self.start, 100_000, 100_100, 99_900, 100_000), True, False)
            self.assertTrue(observe.call_args.kwargs["eligible"])
            replay.make_order(Signal(setup, open_time, 99_990, 100_010, 100_000))
            bar = Bar(open_time, 99_999, 100_100, 99_900, 100_000)
            replay.execute(bar, None)
            replay.update_strategy(bar, True, True)
            self.assertEqual(replay.month_openings, 30)
            self.assertIsNotNone(replay.position)
            self.assertFalse(replay.month_target_locked)

            bar = Bar(open_time + MINUTE, 108_050, 108_100, 108_000, 108_050)
            replay.execute(bar, None)
            self.assertIsNone(replay.position)
            reached_cash = replay.cash
            replay.cash = Decimal("12999.99")
            replay.update_strategy(bar, True, False)
            self.assertFalse(replay.month_target_locked)
            replay.cash = reached_cash
            bar = Bar(open_time + 2 * MINUTE, 108_050, 108_100, 108_000, 108_050)
            replay.update_strategy(bar, True, False)
            self.assertTrue(replay.month_target_locked)
            self.assertFalse(observe.call_args.kwargs["eligible"])
            event, = (event for event in replay.events if event["event"] == "month_locked")
            self.assertEqual((event["openings"], event["month_start_ms"], event["cash_usdt"]), (30, start, reached_cash))

            replay.mark_month_end(next_month, 108_050)
            replay.update_strategy(Bar(next_month, 108_050, 108_100, 108_000, 108_050), True, False)
            self.assertEqual(replay.month_openings, 0)
            self.assertFalse(replay.month_target_locked)
            self.assertTrue(observe.call_args.kwargs["eligible"])

    def test_month_lock_uses_configured_trigger_and_min_openings(self):
        rules = replace(SilverBulletRules(), signal_minutes=1, lock_monthly_targets=True,
                        monthly_lock_trigger=Decimal("0.50"), monthly_lock_min_openings=5)
        replay = self.replay(rules)
        start = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 1000
        replay.begin_risk_month(start)
        replay.month_equity[start] = Decimal(10_000)
        setup = Setup(LONG, None, 108_000, 98_000, None, 98_000, 108_000)
        signal = Signal(setup, self.start + MINUTE, 99_990, 100_010, 100_000)

        # +30% with five openings: below the configured 50% trigger, so no lock.
        replay.month_openings = 5
        replay.cash = Decimal(13_000)
        replay.update_strategy(Bar(self.start, 100_000, 100_100, 99_900, 100_000), True, False)
        self.assertFalse(replay.month_target_locked)

        # +60% but only four openings: still no lock until the minimum is reached.
        replay.cash = Decimal(16_000)
        replay.month_openings = 4
        replay.update_strategy(Bar(self.start + MINUTE, 100_000, 100_100, 99_900, 100_000), True, False)
        self.assertFalse(replay.month_target_locked)

        replay.month_openings = 5
        replay.update_strategy(Bar(self.start + 2 * MINUTE, 100_000, 100_100, 99_900, 100_000), True, False)
        self.assertTrue(replay.month_target_locked)
        event, = (event for event in replay.events if event["event"] == "month_locked")
        self.assertEqual(event["trigger"], Decimal("0.50"))

    def test_month_lock_rule_validation(self):
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), monthly_lock_trigger=Decimal(0))
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), monthly_lock_trigger=Decimal("-0.5"))
        with self.assertRaises(ValueError):
            replace(SilverBulletRules(), monthly_lock_min_openings=0)

    def test_paper_cutoff_preserves_month_state_and_checks_the_last_close(self):
        rules = replace(SilverBulletRules(), signal_minutes=1, lock_monthly_targets=True)
        replay = self.replay(rules)
        cutoff = self.start + MINUTE
        bar = Bar(self.start, 100_000, 100_100, 99_900, 100_000)

        def close_thirtieth_trade(*_):
            replay.month_openings = 30
            replay.cash = Decimal(15_000)

        with patch.object(replay, "execute", side_effect=close_thirtieth_trade):
            stats = replay.run([bar], {}, self.start, self.start, cutoff, finalize=False)

        self.assertTrue(replay.month_target_locked)
        self.assertEqual(replay.risk_month_start, self.start)
        self.assertEqual(replay.month_openings, 30)
        self.assertEqual(stats["monthly_equity"][0]["closing_equity_usdt"], Decimal(15_000))
        locked, = (event for event in replay.events if event["event"] == "month_locked")
        self.assertEqual(locked["time_ms"], cutoff)

    def test_structure_stop_can_use_a_break_during_confirmation_on_both_sides(self):
        cases = (
            ("held", "held", True),
            ("held", None, False),
            ("held", "protected", True),
            ("fee", "held", True),
            ("fee", "protected", False),
            ("failed", "held", False),
            ("wick", "held", False),
            ("center", "held", False),
            ("same_close", "held", True),
            ("swept", "held", False),
        )
        for side, (case, mode, moves) in product((LONG, SHORT), cases):
            with self.subTest(side=side, case=case, mode=mode):
                rules = replace(SESSION_FVG_RULES, structural_exits=True, exit_structure_minutes=15,
                                confirmed_structure_stop=True, stop_break_during_confirmation=mode)
                replay = self.replay(rules)

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def candle(ts, opening, high, low, close):
                    low, high = sorted((price(low), price(high)))
                    return Bar(ts, price(opening), high, low, price(close))

                setup = Setup(side, None, 108_000, 98_000, None, price(98_000), price(108_000))
                replay.make_order(Signal(setup, self.start, 99_990, 100_010, 100_000))
                replay.execute(candle(self.start, 100_000, 100_200, 99_900, 100_100), None)

                first = self.start + FIFTEEN
                break_group = 5 if case == "center" else 7 if case == "same_close" else 6
                pivot_low = 100_030 if case == "fee" else 100_400
                for i in range(8 * 15):
                    group = i // 15
                    high = {2: 101_500, break_group: 101_650}.get(group, 101_450)
                    low = pivot_low if group == 5 else 100_399 if group == 7 and case == "swept" else 100_600
                    close = 101_400
                    if i % 15 == 14 and (
                        (group == break_group and case != "wick")
                        or (group == 7 and case in ("held", "fee", "center", "swept"))
                    ):
                        high, close = max(high, 101_700), 101_620
                    bar = candle(first + i * MINUTE, 101_300, high, low, close)
                    replay.execute(bar, None)
                    self.assertEqual(replay.position.stop, price(98_000))
                    replay.update_strategy(bar, True, True)

                events = [event for event in replay.events if event["event"] == "stop_moved"]
                if not moves:
                    self.assertEqual(events, [])
                    self.assertEqual(replay.position.stop, price(98_000))
                    continue
                event, = events
                self.assertEqual(event["time_ms"], first + 8 * FIFTEEN)
                self.assertEqual(event["break_open_ms"], first + break_group * FIFTEEN)
                self.assertEqual(event["pivot_open_ms"], first + 5 * FIFTEEN)
                self.assertEqual(event["pivot_confirmed_ms"], event["time_ms"])
                if case != "same_close":
                    self.assertEqual(event["break_close_ticks"], price(101_620))
                else:
                    self.assertNotIn("break_close_ticks", event)
                if mode == "protected":
                    self.assertGreaterEqual(event["net_pnl_at_new_stop_usdt"], 0)
                self.assertEqual(replay.position.stop, price(pivot_low - 1))
                replay.execute(candle(event["time_ms"], 101_210, 101_320, pivot_low - 2, 100_800), None)
                self.assertEqual(replay.trades[-1]["exit_reason"], "stop")

    def test_fvg_failure_waits_for_consecutive_closed_minutes_and_exits_at_next_open(self):
        for side in (LONG, SHORT):
            for closes, gap_stop in ((1, False), (2, False), (2, True)):
                with self.subTest(side=side, closes=closes, gap_stop=gap_stop):
                    replay = self.replay(replace(SESSION_FVG_RULES, fvg_failure_closes=closes))

                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    def candle(offset, opening, high, low, close):
                        low, high = sorted((price(low), price(high)))
                        return Bar(self.start + offset * MINUTE, price(opening), high, low, price(close))

                    setup = Setup(side, None, 108_000, 98_000, None, price(98_000), price(108_000))
                    replay.make_order(Signal(setup, self.start, 99_990, 100_010, 100_000))
                    replay.execute(candle(0, 100_020, 100_025, 99_970, 99_975), None)
                    self.assertEqual(replay.position.filled_at, self.start + MINUTE)
                    if closes == 2:
                        self.assertIsNone(replay.position.market_exit_on_open)
                        replay.execute(candle(1, 99_980, 100_030, 99_975, 99_990), None)
                        replay.execute(candle(2, 99_985, 100_000, 99_965, 99_980), None)
                        self.assertIsNone(replay.position.market_exit_on_open)
                        replay.execute(candle(3, 99_980, 100_000, 99_965, 99_975), None)

                    exit_offset = 1 if closes == 1 else 4
                    when = self.start + exit_offset * MINUTE
                    scheduled, = [event for event in replay.events if event["event"] == "exit_scheduled"]
                    self.assertEqual((scheduled["time_ms"], scheduled["fvg_boundary_ticks"]), (when, price(99_990)))
                    self.assertEqual(replay.trades, [])
                    opening = 97_990 if gap_stop else 99_940
                    replay.execute(candle(exit_offset, opening, 100_000, opening - 20, opening), None)
                    trade, = replay.trades
                    self.assertEqual(trade["exit_ms"], when)
                    self.assertEqual(trade["exit_reason"], "stop" if gap_stop else "fvg_failure")
                    self.assertEqual(trade["exit_price"], replay.market_price(price(opening), side, Decimal(2)))

    def test_signal_fvg_failure_requires_full_post_entry_candles_and_resets_on_a_reclaim(self):
        for side, at_origin in product((LONG, SHORT), (False, True)):
            with self.subTest(side=side, at_origin=at_origin):
                rules = replace(STRUCTURAL_STOP_RULES, signal_minutes=3, fvg_failure_closes=2,
                                fvg_failure_on_signal=True, fvg_failure_at_origin=at_origin)
                replay = self.replay(rules)

                def price(ticks):
                    return 100_000 + side * (ticks - 100_000)

                def minute(offset, opening, close):
                    low, high = sorted((price(min(opening, close) - 10), price(max(opening, close) + 10)))
                    bar = Bar(self.start + offset * MINUTE, price(opening), high, low, price(close))
                    busy = replay.position is not None or replay.order is not None
                    replay.execute(bar, None)
                    replay.update_strategy(bar, enabled=False, busy_at_open=busy)

                setup = Setup(side, None, 108_000, 98_000, None, price(98_000), price(108_000))
                boundary = 99_960 if at_origin else 99_990
                replay.make_order(Signal(setup, self.start, 99_990, 100_010, 100_000,
                                         model_details={
                                             "position_deadline_ms": self.start + DAY,
                                             "entry_deadline_ms": self.start + 60 * MINUTE,
                                             "entry_window": "new_york_am", "fvg_origin_ticks": price(99_960),
                                         }))
                for offset in range(15):
                    close = boundary if offset == 8 else boundary - 15
                    minute(offset, 100_025 if offset == 0 else 99_970, close)
                    if offset in (2, 5, 8, 11, 14):
                        expected = {2: 0, 5: 1, 8: 0, 11: 1, 14: 2}
                        self.assertEqual(replay.fvg_failure_streak, expected[offset])
                        self.assertEqual(replay.position.market_exit_on_open is not None, offset == 14)
                self.assertEqual(replay.position.filled_at, self.start + MINUTE)
                scheduled, = [e for e in replay.events if e["event"] == "exit_scheduled"]
                self.assertEqual(scheduled["bar_duration_ms"], 3 * MINUTE)
                self.assertEqual(scheduled["fvg_boundary_ticks"], price(boundary))
                self.assertEqual(scheduled["time_ms"], self.start + 15 * MINUTE)
                minute(15, 99_950, 99_980)
                trade, = replay.trades
                self.assertEqual((trade["exit_reason"], trade["exit_ms"]), ("fvg_failure", self.start + 15 * MINUTE))
                self.assertEqual(trade["exit_price"], replay.market_price(price(99_950), side, Decimal(2)))

    def test_liquidity_draw_uses_the_swing_known_before_fvg_and_exits_at_the_draw(self):
        day = date(2026, 1, 12)
        start = local_ms(day, 10)
        for confirmed_before_fvg in (True, False):
            with self.subTest(confirmed_before_fvg=confirmed_before_fvg):
                strategy = SilverBulletStrategy(LIQUIDITY_DRAW_RULES)
                strategy.begin_day(day)
                strategy.openings[1].price = 100_000
                strategy.pools.append(Pool(SHORT, 101_600, start - DAY, start - DAY,
                                           start + DAY, "prior_day"))
                strategy.recent.extend(Bar(ts, 100_000, 100_100, 99_800, 100_000)
                                       for ts in range(start - 9 * FIVE, start, FIVE))
                if confirmed_before_fvg:
                    strategy.swings.highs.append(100_180)
                strategy.on_bar(Bar(start, 100_000, 100_100, 99_900, 100_050), None,
                                eligible=True, filled_windows=set())
                if not confirmed_before_fvg:
                    strategy.swings.highs.append(100_180)
                strategy.on_bar(Bar(start + FIVE, 100_050, 100_450, 100_030, 100_420), None,
                                eligible=True, filled_windows=set())
                signal = strategy.on_bar(Bar(start + 2 * FIVE, 100_420, 100_500, 100_300, 100_450), None,
                                         eligible=True, filled_windows=set())
                if not confirmed_before_fvg:
                    self.assertIsNone(signal)
                    continue
                self.assertIsNotNone(signal)
                self.assertEqual(signal.setup.pivot, 100_180)
                self.assertEqual(signal.target, 101_600)
                self.assertIsNone(signal.second_target)

    def test_liquidity_draw_requires_a_confirmed_break_and_projected_move(self):
        day = date(2026, 7, 13)
        start = local_ms(day, 10)
        self.assertEqual(datetime.fromtimestamp(start // 1000, UTC).hour, 14)
        cases = (
            ("draw_in_range", 100_450, 100_050, 100_510, 0, True),
            ("break_lost", 100_340, 100_050, 100_510, 0, False),
            ("impulse_skips_gap", 100_450, 100_150, 100_510, 0, False),
            ("draw_too_close", 100_450, 100_050, 100_490, 0, False),
            ("pattern_starts_before_window", 100_450, 100_050, 100_510, -FIVE, False),
            ("confirmation_at_cutoff", 100_450, 100_050, 100_510, 9 * FIVE, False),
        )
        for side in (LONG, SHORT):
            for name, close, impulse_low, target, offset, expected in cases:
                with self.subTest(side=side, case=name):
                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    def bar(ts, opening, high, low, closing):
                        lo, hi = sorted(map(price, (low, high)))
                        return Bar(ts, price(opening), hi, lo, price(closing))

                    strategy = SilverBulletStrategy(LIQUIDITY_DRAW_RULES)
                    strategy.begin_day(day)
                    strategy.pools.append(Pool(-side, price(target), start - DAY, start - DAY,
                                               start + DAY, "prior_day"))
                    swings = strategy.swings.highs if side == LONG else strategy.swings.lows
                    swings.append(price(100_350))
                    left = start + offset
                    params = dict(eligible=True, filled_windows=set())
                    strategy.on_bar(bar(left, 100_000, 100_100, 99_950, 100_050), None, **params)
                    strategy.on_bar(bar(left + FIVE, impulse_low, 100_445, impulse_low, 100_420), None, **params)
                    signal = strategy.on_bar(bar(left + 2 * FIVE, 100_330, 100_470, 100_300, close), None, **params)
                    if expected:
                        # The structural move qualifies even though the entry-to-target leg is shorter.
                        self.assertEqual(signal.target, price(target))
                        self.assertEqual(signal.model_details["draw_framework_ticks"], 560)
                        self.assertIsNone(signal.model_details["reference_open_ticks"])
                    else:
                        self.assertIsNone(signal)

    def test_growth_direction_uses_the_last_closed_hour(self):
        for history_open in (100_000, 100_300):
            with self.subTest(history_open=history_open):
                self.strategy = SilverBulletStrategy(MONTHLY_GROWTH_RULES)
                self.strategy.begin_day(self.day)
                self.strategy.openings[1].price = 100_300
                self.strategy.prior_day_side = SHORT
                signal = self.signal(101_250, history_open=history_open)
                if history_open == 100_000:
                    self.assertEqual(signal.setup.side, LONG)
                    self.assertEqual(signal.target, 101_250)
                    self.assertEqual(signal.second_target, 101_469)
                else:
                    self.assertIsNone(signal)

    def test_delayed_sweep_requires_a_timely_reclaim_by_the_displacement_close(self):
        day = date(2026, 7, 13)
        start = local_ms(day, 10)
        profiles = ((False, None, False), (True, None, False), (True, "sweep-near", False),
                    (True, "sweep-midpoint", False), (True, "sweep-midpoint", True), (True, "sweep-ote", False))
        for side, (legacy, sweep_entry, include_sweep) in product((LONG, SHORT), profiles):
            for delay, by_impulse, accepted in ((4, True, True), (5, True, False), (3, False, False)):
                with self.subTest(side=side, legacy=legacy, sweep_entry=sweep_entry, include_sweep=include_sweep,
                                  delay=delay, by_impulse=by_impulse):
                    def price(ticks):
                        return 100_000 + side * (ticks - 100_000)

                    def candle(ts, opening, high, low, close):
                        low, high = sorted((price(low), price(high)))
                        return Bar(ts, price(opening), high, low, price(close))

                    profile = (replace(STRUCTURAL_STOP_RULES, daily_expansion_bias="hour-and-daily")
                               if legacy else SESSION_FVG_RULES)
                    rules = replace(profile, signal_minutes=1, sweep_lookback_bars=15, sweep_reclaim_bars=5,
                                    sweep_entry=sweep_entry)
                    if include_sweep:
                        stop = replace(rules.fvg_stop, wide_stop_bps=0, minimum_bps=20, include_sweep=True)
                        rules = replace(rules, fvg_stop=stop)
                    strategy = SilverBulletStrategy(rules)
                    strategy.begin_day(day)
                    strategy.openings[1].price = 100_000
                    if legacy:
                        midnight = local_ms(day)
                        prior = Window("prior_day", local_ms(day - timedelta(days=1)), midnight)
                        low, high = sorted((price(99_000), price(101_500)))
                        strategy.prior_day = PriceRange(prior, high, low, midnight, True,
                                                        price(100_000), price(101_000), MINUTE)
                    strategy.pools.extend((
                        Pool(side, price(99_950), start - DAY, start - 30 * MINUTE, start + DAY, "prior_day"),
                        Pool(-side, price(102_000), start - DAY, start - 30 * MINUTE, start + DAY, "prior_day"),
                    ))
                    breach = start - delay * MINUTE
                    previous = [candle(ts, 100_000, 100_075, 99_970, 100_005)
                                for ts in range(start - 60 * MINUTE, breach, MINUTE)] if legacy else []
                    previous.append(candle(breach, 100_000, 100_060, 99_800, 99_850))
                    previous.extend(
                        candle(ts, 99_850, 100_000,
                               99_775 if include_sweep and ts == breach + MINUTE else 99_810, 99_920)
                        for ts in range(breach + MINUTE, start, MINUTE)
                    )
                    impulse = candle(start, 99_900, 100_450, 99_880, 100_420 if by_impulse else 99_940)
                    right = candle(start + MINUTE, 100_420, 100_510, 100_200, 100_430)
                    for bar in (*previous, impulse):
                        self.assertIsNone(strategy.on_bar(bar, None, eligible=True, filled_windows=set()))
                    signal = strategy.on_bar(right, None, eligible=True, filled_windows=set())
                    if accepted:
                        self.assertIsNotNone(signal)
                        self.assertEqual(signal.setup.sweep.ts, breach)
                        self.assertEqual(signal.setup.sweep_level.price, price(99_950))
                        if not legacy:
                            self.assertEqual(signal.setup.stop, price(99_799))
                        self.assertEqual(signal.model_details["sweep_reclaimed_ms"], start + MINUTE)
                    elif sweep_entry is None:
                        self.assertIsNone(signal)
                    else:
                        self.assertIsNotNone(signal)
                        self.assertIsNone(signal.setup.sweep)
                        self.assertNotIn("sweep_reclaimed_ms", signal.model_details)
                    if sweep_entry == "sweep-ote" and accepted:
                        self.assertEqual(signal.entry, price(100_009))
                        self.assertEqual(signal.model_details["entry_fvg_mode"], "ote")
                        self.assertEqual(
                            (signal.model_details["ote_leg_low_ticks"], signal.model_details["ote_leg_high_ticks"]),
                            tuple(sorted((price(99_800), price(100_510)))),
                        )
                    elif sweep_entry is not None:
                        midpoint = accepted == (sweep_entry != "sweep-near")
                        self.assertEqual(signal.entry, fvg_entry(side, signal.fvg_low, signal.fvg_high,
                                                                 midpoint=midpoint))
                        self.assertEqual(signal.model_details["entry_fvg_mode"],
                                         "midpoint" if midpoint else "near-edge")
                    if include_sweep:
                        anchor = price(99_775 if accepted else 99_810)
                        self.assertEqual(signal.model_details["stop_source"], "sweep_leg" if accepted else "fvg")
                        self.assertEqual(signal.model_details["stop_anchor_ticks"], anchor)
                        self.assertEqual(signal.model_details["fvg_stop_origin_ticks"], price(99_810))
                        self.assertEqual(signal.model_details["sweep_leg_stop_anchor_ticks"], anchor if accepted else None)
                        buffer = (signal.entry + 999) // 1000
                        self.assertEqual(signal.setup.stop, anchor - side * (1 + buffer))

    def test_sweep_ote_clips_to_the_gap_after_intersecting_the_exact_retracement_band(self):
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                strategy = SilverBulletStrategy(STRUCTURAL_STOP_RULES)

                def price(value):
                    return 100_000 + side * (value - 100_000)

                leg_low, leg_high = sorted((price(99_499), price(100_500)))
                penetration = Bar(self.start, 100_000, leg_high, leg_low, 100_000)
                strategy.recent.append(penetration)
                gap_low, gap_high = sorted((price(99_851), price(99_860)))
                self.assertEqual(strategy.sweep_ote_entry(side, penetration, gap_low, gap_high),
                                 (price(99_851), leg_low, leg_high))
                gap_low, gap_high = sorted((price(99_880), price(99_900)))
                self.assertIsNone(strategy.sweep_ote_entry(side, penetration, gap_low, gap_high))

    def test_sweep_draw_requires_a_known_reclaimed_level_before_displacement(self):
        day = date(2026, 1, 12)
        start = local_ms(day, 10)
        cases = (
            (start - DAY, start, 99_935, 100_400, True),
            (start + FIVE, start, 99_935, 100_400, False),
            (start - DAY, start + 2 * FIVE, 99_935, 100_400, False),
            (start - DAY, start, 99_950, 100_400, False),
            (start - DAY, start, 99_935, 100_160, False),
        )
        for side in (LONG, SHORT):
            for known, sweep_time, sweep_extreme, confirmation, expected in cases:
                with self.subTest(side=side, known=known, sweep=sweep_time,
                                  extreme=sweep_extreme, close=confirmation):
                    def price(value):
                        return 100_000 + side * (value - 100_000)

                    def bar(ts, opening, high, low, close):
                        extremes = sorted((price(high), price(low)))
                        return Bar(ts, price(opening), extremes[1], extremes[0], price(close))

                    strategy = SilverBulletStrategy(SWEEP_DRAW_RULES)
                    strategy.begin_day(day)
                    strategy.openings[1].price = 100_000
                    strategy.pools.extend((
                        Pool(side, price(99_950), start - DAY, known, start + DAY, "asia"),
                        Pool(-side, price(101_600), start - DAY, start - DAY, start + DAY, "prior_day"),
                    ))
                    swings = strategy.swings.highs if side == LONG else strategy.swings.lows
                    swings.append(price(100_180))
                    params = dict(eligible=True, filled_windows=set())
                    for ts in range(start - 12 * FIVE, start, FIVE):
                        strategy.on_bar(bar(ts, 100_000, 100_100, 99_960, 100_000), None, **params)
                    candles = (
                        (100_000, 100_100, sweep_extreme if sweep_time == start else 99_960, 100_025),
                        (100_025, 100_100, 99_600, 99_940) if sweep_time == start
                        else (100_025, 100_100, 99_960, 100_035),
                        (100_035, 100_450, sweep_extreme if sweep_time != start else 99_960, 100_420),
                        (100_150, 100_500, 100_130, confirmation),
                    )
                    for index, candle in enumerate(candles):
                        signal = strategy.on_bar(bar(start + index * FIVE, *candle), None, **params)
                    if expected:
                        self.assertIsNotNone(signal)
                        self.assertEqual(signal.setup.sweep.ts, start)
                        self.assertEqual(signal.setup.sweep_level.price, price(99_950))
                        self.assertEqual(signal.setup.stop, price(99_599))
                        self.assertEqual(signal.target, price(101_600))
                    else:
                        self.assertIsNone(signal)

    def structural_signal(self, side, hour_extreme, fvg_extreme, rules=STRUCTURAL_STOP_RULES, *,
                          draws=None, confirmation_high=100_300):
        strategy = SilverBulletStrategy(rules)
        strategy.begin_day(self.day)
        strategy.openings[1].price = 100_000
        entry = 100_200

        def price(value):
            return entry + side * (value - entry)

        def bar(ts, opening, high, low, close):
            extremes = sorted((price(high), price(low)))
            return Bar(ts, price(opening), extremes[1], extremes[0], price(close))

        pivot = self.start - DAY
        if draws is None:
            draws = [(101_250, pivot + 15 * MINUTE, self.start + 2 * FIVE)]
        strategy.pools.extend(Pool(-side, price(level), pivot, confirmed, expires, "swing_15m")
                              for level, confirmed, expires in draws)
        for ts in range(self.start - 13 * FIVE, self.start - 2 * FIVE, FIVE):
            strategy.recent.append(bar(ts, 100_000, 100_100, hour_extreme, 100_050))
        strategy.recent.append(bar(self.start - 2 * FIVE, 100_000, 100_100, fvg_extreme, 100_050))
        strategy.recent.append(bar(self.start - FIVE, 100_050, 100_300, 100_000, 100_240))
        return strategy.on_bar(bar(self.start, 100_235, confirmation_high, 100_201, 100_260),
                               None, eligible=True, filled_windows=set())

    def test_final_target_uses_pre_displacement_untouched_draw_within_extension_limit(self):
        rules = replace(STRUCTURAL_STOP_RULES, final_draw_extension_bps=10)
        before = self.start - FIVE
        expiry = self.start + 3 * FIVE
        for side in (LONG, SHORT):
            for mode in ("split", "single", "fallback"):
                with self.subTest(side=side, mode=mode):
                    draws = [(101_495, before + 1, expiry), (101_570, before, expiry)]
                    confirmation_high = 100_300
                    if mode == "split":
                        draws = [(101_250, before, expiry - FIVE), (101_569, before, expiry), *draws]
                    elif mode == "single":
                        draws = [(101_490, before, expiry), (101_520, before, expiry), *draws]
                        confirmation_high = 101_500
                    signal = self.structural_signal(side, 99_300, 99_850, rules, draws=draws,
                                                    confirmation_high=confirmation_high)

                    def price(value):
                        return signal.entry + side * (value - signal.entry)

                    self.assertEqual(signal.setup.stop, self.structural_signal(side, 99_300, 99_850).setup.stop)
                    if mode == "fallback":
                        self.assertEqual(signal.target, price(101_469))
                        self.assertNotIn("final_target_source", signal.model_details)
                        self.assertIsNone(signal.second_target)
                        continue
                    self.assertEqual(signal.model_details["target_reference_ticks"], price(101_469))
                    self.assertEqual(signal.model_details["final_target_confirmed_ms"], before)
                    if mode == "split":
                        self.assertEqual(signal.model_details["entry_deadline_ms"], expiry - FIVE)
                        self.assertEqual(signal.target, price(101_250))
                        self.assertEqual(signal.second_target_level.price, price(101_569))
                    else:
                        self.assertEqual(signal.model_details["entry_deadline_ms"], expiry)
                        self.assertEqual(signal.target_level.price, price(101_520))
                        self.assertIsNone(signal.second_target)

    def test_fvg_protective_stop_respects_structure_and_minimum_distance_on_both_sides(self):
        for side in (LONG, SHORT):
            for extreme, expected_distance in ((98_900, 1_402), (99_800, 902)):
                with self.subTest(side=side, fvg_extreme=extreme):
                    signal = self.structural_signal(side, 97_000, extreme)
                    entry = signal.entry
                    self.assertEqual(signal.setup.side, side)
                    self.assertEqual(signal.setup.stop, entry - side * expected_distance)
                    self.assertEqual(signal.model_details["stop_anchor_ticks"], entry + side * (extreme - entry))
                    self.assertEqual(signal.model_details["baseline_stop_ticks"], entry - side * 3_201)
                    self.assertEqual(signal.model_details["stop_source"], "fvg")
                    self.assertEqual(signal.target, entry + side * 1_050)
                    self.assertEqual(signal.second_target, entry + side * 3_682)

    def test_fvg_stop_switches_at_the_rounded_wide_range_threshold(self):
        below = self.structural_signal(LONG, 98_398, 99_800)
        at_threshold = self.structural_signal(LONG, 98_397, 99_800)
        self.assertEqual(below.model_details["stop_source"], "hourly_range")
        self.assertEqual(below.setup.stop, 98_397)
        self.assertEqual(at_threshold.model_details["stop_source"], "fvg")
        self.assertEqual(at_threshold.model_details["baseline_stop_ticks"], 98_396)
        self.assertEqual(at_threshold.setup.stop, 99_298)

    def test_fvg_stop_override_changes_the_initial_stop_but_not_the_initial_target(self):
        stop_rules = replace(STRUCTURAL_STOP_RULES.fvg_stop, wide_stop_bps=0, minimum_bps=60)
        rules = replace(STRUCTURAL_STOP_RULES, fvg_stop=stop_rules)
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                original = self.structural_signal(side, 99_300, 99_850)
                adjusted = self.structural_signal(side, 99_300, 99_850, rules)
                self.assertEqual(original.model_details["stop_source"], "hourly_range")
                self.assertEqual(adjusted.model_details["stop_source"], "fvg")
                self.assertEqual(adjusted.model_details["baseline_stop_ticks"], original.setup.stop)
                self.assertEqual(adjusted.setup.stop, adjusted.entry - side * 602)
                self.assertEqual(adjusted.target, original.target)
                self.assertEqual(adjusted.second_target, original.second_target)

    def test_fvg_stop_floor_uses_the_range_before_displacement_and_respects_structure(self):
        fixed_stop = replace(STRUCTURAL_STOP_RULES.fvg_stop, wide_stop_bps=0, minimum_bps=60)
        fixed_rules = replace(STRUCTURAL_STOP_RULES, fvg_stop=fixed_stop)
        adaptive_stop = replace(fixed_stop, hour_range_pct=75, hour_range_cap_bps=120)
        adaptive_rules = replace(fixed_rules, fvg_stop=adaptive_stop)
        cases = (
            (99_433, 99_850, 667, 602, 602),
            (99_099, 99_850, 1_001, 751, 751),
            (97_000, 99_850, 3_100, 1_203, 1_203),
            (97_000, 98_900, 3_100, 1_203, 1_402),
        )
        for side in (LONG, SHORT):
            for hour_extreme, fvg_extreme, prior_range, floor, distance in cases:
                with self.subTest(side=side, hour_extreme=hour_extreme, fvg_extreme=fvg_extreme):
                    fixed = self.structural_signal(side, hour_extreme, fvg_extreme, fixed_rules)
                    adaptive = self.structural_signal(side, hour_extreme, fvg_extreme, adaptive_rules)
                    self.assertEqual(adaptive.model_details["stop_prior_hour_range_ticks"], prior_range)
                    self.assertEqual(adaptive.model_details["stop_floor_ticks"], floor)
                    self.assertEqual(adaptive.setup.stop, adaptive.entry - side * distance)
                    self.assertEqual(adaptive.target, fixed.target)
                    self.assertEqual(adaptive.second_target, fixed.second_target)

    def test_order_cannot_fill_at_the_entry_window_deadline(self):
        signal = self.signal(101_100)
        replay = self.replay()
        replay.make_order(signal)
        deadline = signal.model_details["entry_deadline_ms"]
        replay.execute(Bar(deadline, 100_199, 100_250, 100_100, 100_200), None)
        self.assertEqual(replay.counts["order_cancelled.session_end"], 1)
        self.assertEqual(replay.counts["entry.filled"], 0)

    def test_order_for_a_liquidity_target_expires_before_it_can_fill(self):
        expires = self.start + 10 * MINUTE
        signal = self.signal(101_100, draw_expiry_minutes=10)
        self.assertEqual(signal.model_details["entry_deadline_ms"], expires)

        for ts in (expires - MINUTE, expires):
            with self.subTest(ts=ts):
                replay = self.replay()
                replay.make_order(signal)
                replay.execute(Bar(ts, 100_199, 100_250, 100_100, 100_200), None)
                self.assertIsNone(replay.order)
                if ts == expires:
                    self.assertIsNone(replay.position)
                    self.assertEqual(replay.counts["entry.filled"], 0)
                else:
                    replay.execute(Bar(expires, 100_200, 100_250, 100_100, 100_200), None)
                    self.assertIsNotNone(replay.position)
                    self.assertEqual(replay.position.target, signal.target)

    def test_reference_liquidity_expiry_does_not_shorten_fixed_target_order(self):
        signal = self.signal(102_000, draw_expiry_minutes=10)
        self.assertIsNone(signal.target_level)
        self.assertEqual(signal.model_details["entry_deadline_ms"], self.start + 60 * MINUTE)

    def test_entry_lifetime_precedes_touch_at_expiry_and_keeps_existing_positions(self):
        rules = replace(SilverBulletRules(), order_ttl_minutes=6)
        signal = self.signal(101_100)
        expires = signal.confirmed + 6 * MINUTE
        for ts, can_fill in ((expires - MINUTE, True), (expires, False)):
            with self.subTest(ts=ts):
                replay = self.replay(rules)
                replay.make_order(signal)
                replay.execute(Bar(ts, 100_230, 100_250, 100_100, 100_200), None)
                self.assertIsNone(replay.order)
                if can_fill:
                    self.assertEqual(replay.position.filled_at, expires)
                    replay.execute(Bar(expires, 100_200, 100_250, 100_100, 100_200), None)
                    self.assertIsNotNone(replay.position)
                    self.assertEqual(replay.counts["order_cancelled.entry_expired"], 0)
                else:
                    self.assertIsNone(replay.position)
                    self.assertEqual(replay.counts["order_cancelled.entry_expired"], 1)

    def test_entry_lifetime_keeps_an_earlier_or_equal_market_deadline(self):
        rules = replace(SilverBulletRules(), order_ttl_minutes=6)
        signal = self.signal(101_100)
        for minutes in (3, 6):
            with self.subTest(minutes=minutes):
                replay = self.replay(rules)
                deadline = signal.confirmed + minutes * MINUTE
                replay.make_order(replace(signal, model_details={**signal.model_details, "entry_deadline_ms": deadline}))
                replay.execute(Bar(deadline, 100_199, 100_250, 100_100, 100_200), None)
                self.assertEqual(replay.counts["order_cancelled.session_end"], 1)
                self.assertEqual(replay.counts["entry.filled"], 0)

    def test_quota_uses_elapsed_days_and_limits_catch_up_to_two_fills(self):
        replay = self.replay()
        replay.first_day = self.start // DAY

        def check_eligibility(ts, expected):
            with patch.object(replay.strategy, "on_bar", return_value=None) as on_bar:
                for minute in range(ts, ts + FIVE, MINUTE):
                    replay.update_strategy(Bar(minute, 100, 101, 99, 100), True, False)
            self.assertEqual(on_bar.call_args.kwargs["eligible"], expected)

        replay.counts["entry.filled"] = 1
        check_eligibility(self.start, False)
        check_eligibility(self.start + 2 * DAY, True)

        replay.window_fills.update(("london", "new_york_am"))
        replay.counts["entry.filled"] = 2
        check_eligibility(self.start + 2 * DAY + FIVE, False)

    def test_month_end_marks_an_open_position_without_closing_it(self):
        cut = int(datetime(2026, 2, 1, tzinfo=UTC).timestamp()) * 1000
        replay = self.replay()
        replay.month_ends = {cut}
        replay.month_equity = {cut - DAY: replay.initial}
        signal = self.signal(101_100)
        details = {**signal.model_details, "entry_deadline_ms": cut,
                   "position_deadline_ms": cut + DAY}
        replay.make_order(replace(signal, confirmed=cut - MINUTE, model_details=details))
        replay.execute_minute(Bar(cut - MINUTE, 100_200, 100_450, 100_185, 100_400), None)

        self.assertIsNotNone(replay.position)
        self.assertEqual(replay.cash, replay.initial)
        position = replay.position
        units = position.order.quantity * replay.contract.btc_per_contract
        expected = 20 * units - position.entry_fee
        month, = replay.monthly_equity_results(list(monthly_segments(cut - DAY, cut)))
        self.assertFalse(month["full_month"])
        self.assertEqual(month["openings"], 1)
        self.assertEqual(month["net_pnl_usdt"], expected)

    def test_window_end_books_market_exit_before_monthly_mark(self):
        cut = int(datetime(2026, 2, 1, tzinfo=UTC).timestamp()) * 1000
        replay = self.replay()
        replay.month_ends = {cut}
        replay.month_equity = {cut - DAY: replay.initial}
        signal = self.signal(101_100)
        details = {**signal.model_details, "entry_deadline_ms": cut,
                   "position_deadline_ms": cut + DAY}
        replay.make_order(replace(signal, confirmed=cut - MINUTE, model_details=details))
        replay.execute_minute(Bar(cut - MINUTE, 100_200, 100_450, 100_185, 100_400), None,
                              flatten=True)

        self.assertIsNone(replay.position)
        self.assertEqual(replay.trades[0]["exit_reason"], "time")
        month, = replay.monthly_equity_results(list(monthly_segments(cut - DAY, cut)))
        self.assertEqual(month["openings"], 1)
        self.assertEqual(month["closing_equity_usdt"], replay.trades[0]["equity_usdt"])

    def test_month_with_missing_prices_has_no_pnl(self):
        cut = int(datetime(2026, 2, 1, tzinfo=UTC).timestamp()) * 1000
        replay = self.replay()
        replay.month_equity = {cut - DAY: replay.initial, cut: replay.initial}
        replay.record("data_gap", cut - 2 * MINUTE, None, "missing_minutes", {"until_ms": cut - MINUTE})
        month, = replay.monthly_equity_results(list(monthly_segments(cut - DAY, cut)))
        self.assertIsNone(month["net_pnl_usdt"])

    def test_profit_protection_reduces_risk_and_resets_at_utc_month_end(self):
        replay = self.replay(MONTHLY_PROTECTION_RULES)
        begin = int(datetime(2026, 1, 1, tzinfo=UTC).timestamp()) * 1000
        end = int(datetime(2026, 2, 1, tzinfo=UTC).timestamp()) * 1000
        replay.month_equity = {begin: replay.initial}
        replay.risk_month_start = begin
        replay.month_ends = {end}

        replay.cash = Decimal(10_004)
        self.assertEqual(replay.risk_budget(), Decimal("25.01"))
        replay.cash = Decimal(10_015)
        self.assertEqual(replay.risk_budget(), Decimal("1.80"))
        replay.cash = Decimal(10_011)
        self.assertEqual(replay.risk_budget(), Decimal("1.00"))
        self.assertEqual(replay.month_peak_pnl, 15)

        replay.execute_minute(Bar(end - MINUTE, 100, 110, 90, 100), None)
        self.assertEqual(replay.month_peak_pnl, 0)
        self.assertEqual(replay.risk_budget(), Decimal("25.0275"))
