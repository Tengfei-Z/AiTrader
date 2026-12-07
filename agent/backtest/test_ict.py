"""Regression cases for conditions that may be rare in real BTC history."""

from dataclasses import replace
from decimal import Decimal
import unittest
from unittest.mock import patch

from .ict import (
    DAY, FIVE, FIFTEEN, H4, LONG, MINUTE, SHORT, Bar, IntradayLiquidity,
    LiquidityLevel, Rules, Swings,
)
from .replay import Contract, Costs, CrossMarginSizing, Replay


class ICTTests(unittest.TestCase):
    def setUp(self) -> None:
        contract = Contract(Decimal(1), Decimal("0.01"), Decimal("0.01"), Decimal("0.01"))
        self.replay = Replay(contract, Costs(), Decimal(10_000))
        self.time = DAY + 24 * FIVE

    def signal(self, side=LONG):
        strategy = self.replay.strategy
        pivot = 108 if side == LONG else 122
        if side == LONG:
            strategy.swings.highs.append(pivot)
        else:
            strategy.swings.lows.append(pivot)
        day = Bar(0, 110, 130, 100, 110)
        strategy.recent.extend(
            Bar(self.time - index * FIVE, 110, 112, 109, 111) for index in range(20, 0, -1)
        )

        def observe(bar):
            return strategy.on_bar(bar, prior_day=day, open_bias=side, close_bias=side,
                                   enabled=True, busy=False)

        if side == LONG:
            prices = [(102, 104, 98, 101), (102, 113, 101, 111), (112, 115, 109, 114)]
        else:
            prices = [(128, 132, 126, 129), (128, 129, 117, 119), (118, 121, 115, 116)]
        self.assertIsNone(observe(Bar(self.time, *prices[0])))
        self.assertIsNone(observe(Bar(self.time + FIVE, *prices[1])))
        signal = observe(Bar(self.time + 2 * FIVE, *prices[2]))
        self.assertEqual(signal.setup.pivot, pivot)
        self.assertEqual(signal.confirmed, self.time + 3 * FIVE)
        return signal

    def test_daily_equity_includes_flat_days(self):
        bars = [Bar(ts, 100, 100, 100, 100) for ts in range(0, 3 * DAY, MINUTE)]

        def settle(bar, funding, *, flatten=False):
            if bar.ts in (0, 2 * DAY):
                self.replay.cash *= Decimal("1.3")

        with patch.object(self.replay, "execute_minute", side_effect=settle):
            stats = self.replay.run(bars, {}, 0, 0, 3 * DAY)
        self.assertEqual(stats["utc_days_with_valid_return"], 3)
        self.assertEqual(stats["average_daily_net_return"], Decimal("0.20"))

    def test_daily_average_requires_full_coverage(self):
        bars = [Bar(ts, 100, 100, 100, 100) for ts in range(DAY, 3 * DAY, MINUTE)]
        stats = self.replay.run(bars, {}, 0, 0, 3 * DAY)
        self.assertEqual(stats["full_utc_days"], 3)
        self.assertEqual(stats["utc_days_with_valid_return"], 1)
        self.assertIsNone(stats["average_daily_net_return"])

    def test_swing_available_only_after_two_right_bars(self):
        swings = Swings()
        for index, high in enumerate((8, 9, 12, 10)):
            swings.push(Bar(index * FIVE, 5, high, 4, 6))
        self.assertFalse(swings.highs)
        swings.push(Bar(4 * FIVE, 5, 9, 4, 6))
        self.assertEqual(list(swings.highs), [12])

    def test_fifteen_minute_level_is_available_at_confirmation_close(self):
        liquidity = IntradayLiquidity()
        for index, high in enumerate((115, 116, 130, 121, 120)):
            opening = index * FIFTEEN
            quarter = Bar(opening, 111, high, 105, 112)
            last_five = replace(quarter, ts=opening + 2 * FIVE)
            self.assertIsNone(liquidity.nearest_target(LONG, 112, last_five.ts))
            self.assertEqual(liquidity.update(last_five, quarter), [])
        target = liquidity.nearest_target(LONG, 112, 5 * FIFTEEN)
        self.assertEqual((target.price, target.confirmed_ms), (130, 5 * FIFTEEN))
        equality = Bar(5 * FIFTEEN, 121, 130, 119, 126)
        self.assertEqual(liquidity.update(equality, None), [])
        self.assertIsNone(liquidity.nearest_target(LONG, 112, equality.ts + FIVE))
        strict = Bar(5 * FIFTEEN + FIVE, 126, 131, 120, 129)
        self.assertEqual(liquidity.update(strict, None), [target])
        self.assertEqual(liquidity.update(replace(strict, ts=strict.ts + FIVE), None), [])

    def test_swing_sweep_inside_prior_range_uses_first_price_crossed(self):
        replay = Replay(self.replay.contract, Costs(), Decimal(10_000), Rules(swing_sweep=True))
        strategy = replay.strategy
        strategy.swings.highs.append(117)
        strategy.liquidity.levels.extend(
            LiquidityLevel(LONG, price, self.time - H4, self.time - FIFTEEN)
            for price in (110, 108)
        )
        prior = Bar(0, 110, 130, 100, 110)
        sweep = Bar(self.time, 112, 115, 107, 111)
        params = dict(prior_day=prior, open_bias=LONG, close_bias=LONG, enabled=True, busy=False)
        strategy.on_bar(sweep, **params)
        self.assertEqual(strategy.active.sweep_level.price, 110)
        strategy.cancel(self.time + FIVE, "test")
        strategy.on_bar(replace(sweep, ts=self.time + FIVE), **params)
        self.assertIsNone(strategy.active)

    def test_nearest_target_is_filtered_below_two_r_without_fallback(self):
        signal = self.signal()
        replay = Replay(self.replay.contract, Costs(), Decimal(10_000), Rules(swing_target=True))
        replay.make_order(signal)
        self.assertEqual(replay.events[-1]["reason"], "no_swing_target")
        level = LiquidityLevel(SHORT, 110, self.time - H4, self.time - FIFTEEN)
        replay.make_order(replace(signal, target_level=level))
        self.assertEqual(replay.events[-1]["reason"], "reward_risk")
        self.assertIsNone(replay.order)

    def test_cash_cap_reduces_quantity_in_whole_lots(self):
        signal = self.signal()
        setup = replace(signal.setup, stop=99_999, target=101_000)
        signal = replace(signal, setup=setup, entry=100_000)
        self.replay.make_order(signal)
        order = self.replay.order
        self.assertIsNotNone(order)
        self.assertEqual(order.quantity, Decimal("9.99"))
        details = self.replay.events[-1]
        self.assertTrue(details["size_capped_by_cash"])
        self.assertLess(order.expected_risk, details["risk_budget_usdt"])
        self.assertLessEqual(details["entry_notional_and_fee_usdt"], self.replay.cash)
        self.assertLess(self.replay.cash, details["entry_notional_and_fee_usdt"] + Decimal("10.002"))

    def test_cross_margin_uses_all_available_cash_after_fees_and_rounding(self):
        signal = self.signal()
        margin = CrossMarginSizing(Decimal(10), Decimal(100_000))
        replay = Replay(self.replay.contract, Costs(), Decimal(10_000), cross_margin=margin)
        replay.make_order(signal)
        event = replay.events[-1]
        self.assertEqual(event["reason"], "order_placed")
        self.assertEqual(event["cross_leverage"], Decimal(10))
        reserved = event["initial_margin_and_reserved_fees_usdt"]
        one_lot = Decimal(signal.entry) * Decimal(".1007") * Decimal(".01") * Decimal(".01")
        self.assertLessEqual(reserved, replay.cash)
        self.assertGreater(reserved + one_lot, replay.cash)
        self.assertGreater(replay.order.expected_risk, replay.risk_budget())

    def test_cross_margin_refuses_full_order_above_requested_leverage_tier(self):
        signal = self.signal()
        tiers = [
            {"maxSz": "12", "maxLever": "10", "imr": "0.10"},
            {"maxSz": "24", "maxLever": "9", "imr": "0.11"},
        ]
        margin = CrossMarginSizing.from_position_tiers(Decimal(10), tiers)
        replay = Replay(self.replay.contract, Costs(), Decimal(10_000), cross_margin=margin)
        replay.make_order(signal)
        self.assertIsNone(replay.order)
        event = replay.events[-1]
        self.assertEqual(event["reason"], "leverage_tier_limit")
        self.assertEqual(event["max_contracts_at_leverage"], Decimal(12))
        self.assertGreater(event["requested_contracts"], Decimal(12))

    def test_cross_margin_stop_risk_cap_sizes_before_checking_the_tier(self):
        margin = CrossMarginSizing(Decimal(10), Decimal(2000), Decimal("0.02"))
        for side in (LONG, SHORT):
            with self.subTest(side=side):
                self.replay.reset_structure()
                signal = self.signal(side)
                setup = replace(signal.setup, target=signal.entry + side * 40)
                replay = Replay(self.replay.contract, Costs(), Decimal(10_000), cross_margin=margin)
                replay.make_order(replace(signal, setup=setup))
                order = replay.order
                detail = replay.events[-1]
                self.assertEqual(detail["reason"], "order_placed")
                self.assertTrue(detail["size_capped_by_risk"])
                self.assertEqual(detail["risk_budget_usdt"], Decimal(200))
                self.assertLessEqual(order.expected_risk, detail["risk_budget_usdt"])
                risk_per_lot = order.expected_risk * replay.contract.lot / order.quantity
                self.assertGreater(order.expected_risk + risk_per_lot, detail["risk_budget_usdt"])
                self.assertLessEqual(order.quantity, margin.max_contracts)
                self.assertLessEqual(detail["initial_margin_and_reserved_fees_usdt"], replay.cash)

    def test_cross_margin_stop_risk_cap_must_be_a_positive_finite_fraction(self):
        for fraction in ("0", "-0.01", "1.01", "NaN", "Infinity"):
            with self.subTest(fraction=fraction), self.assertRaises(ValueError):
                CrossMarginSizing(Decimal(10), Decimal(1000), Decimal(fraction))

    def test_cross_margin_below_minimum_reports_required_cash_and_rounded_lot(self):
        contract = replace(self.replay.contract, minimum=Decimal("0.025"))
        costs = Costs()
        entry = Decimal(10_000)
        maker_fee = entry * Decimal("0.0002")
        risk_per_contract = Decimal(2)
        for fraction, threshold in ((None, Decimal("0.3021")), (Decimal("0.1"), Decimal("0.6"))):
            with self.subTest(fraction=fraction):
                sizing = CrossMarginSizing(Decimal(10), Decimal(1000), fraction)
                cash = threshold - Decimal("0.00001")
                replay = Replay(contract, costs, cash, cross_margin=sizing)
                contracts, reason, details = replay.size_order(entry, maker_fee, risk_per_contract)
                self.assertEqual((contracts, reason), (Decimal("0.02"), "below_minimum_size"))
                self.assertEqual(details["requested_contracts"], contracts)
                self.assertEqual(details["minimum_contracts"], Decimal("0.03"))
                self.assertEqual(details["available_cash_usdt"], cash)
                self.assertEqual(details["minimum_cash_for_entry_usdt"], threshold)
                replay.cash = threshold
                contracts, reason, _ = replay.size_order(entry, maker_fee, risk_per_contract)
                self.assertEqual((contracts, reason), (Decimal("0.03"), None))

    def test_cash_constraint_rejects_if_minimum_contract_does_not_fit(self):
        signal = self.signal()
        setup = replace(signal.setup, stop=99_999, target=101_000)
        contract = replace(self.replay.contract, minimum=Decimal(1))
        replay = Replay(contract, Costs(), Decimal(600))
        replay.make_order(replace(signal, setup=setup, entry=100_000))
        self.assertIsNone(replay.order)
        self.assertEqual(replay.events[-1]["reason"], "insufficient_margin")

    def test_position_closed_inside_signal_bar_still_blocks_new_setup(self):
        signal = self.signal()
        self.replay.make_order(signal)
        self.replay.execute(Bar(signal.confirmed, 107, 109, 105, 108), None)
        start = signal.confirmed + FIVE
        bars = [Bar(ts, 107, 109 if ts != start + MINUTE else 131, 105, 108)
                for ts in range(start, start + FIVE, MINUTE)]
        with patch.object(self.replay.strategy, "on_bar", wraps=self.replay.strategy.on_bar) as on_bar:
            self.replay.run(bars, {}, start, start, start + FIVE)
        self.assertEqual(self.replay.trades[0]["exit_reason"], "target")
        self.assertTrue(on_bar.call_args.kwargs["busy"])

    def test_swing_target_is_used_by_execution(self):
        self.replay = Replay(self.replay.contract, Costs(), Decimal(10_000), Rules(swing_target=True))
        level = LiquidityLevel(SHORT, 129, self.time - H4, self.time - FIFTEEN)
        self.replay.strategy.liquidity.levels.append(level)
        signal = self.signal()
        self.assertEqual(signal.target, 129)
        self.replay.make_order(signal)
        self.replay.execute(Bar(signal.confirmed, 107, 109, 105, 108), None)
        self.replay.execute(Bar(signal.confirmed + MINUTE, 120, 130, 120, 128), None)
        self.assertEqual(self.replay.trades[0]["exit_reason"], "target")
        self.assertEqual(self.replay.trades[0]["exit_price"], Decimal(129))

    def test_long_and_short_fvg_rounding(self):
        long = self.signal()
        self.assertEqual((long.fvg_low, long.fvg_high, long.entry), (104, 109, 106))
        self.replay.reset_structure()
        short = self.signal(SHORT)
        self.assertEqual((short.fvg_low, short.fvg_high, short.entry), (121, 126, 124))
        self.replay.make_order(short)
        self.replay.execute(Bar(short.confirmed, 122, 125, 119, 120), None)
        self.replay.execute(Bar(short.confirmed + MINUTE, 120, 123, 99, 101), None)
        self.assertEqual(self.replay.trades[0]["exit_reason"], "target")
        self.assertGreater(self.replay.trades[0]["net_r"], 0)

    def test_entry_requires_trade_through_and_ignores_same_minute_target(self):
        signal = self.signal()
        self.replay.make_order(signal)
        self.replay.execute(Bar(signal.confirmed - MINUTE, 107, 108, 104, 105), None)
        self.assertIsNone(self.replay.position)
        self.replay.execute(Bar(signal.confirmed, 107, 108, 106, 106), None)
        self.assertIsNone(self.replay.position)
        self.replay.execute(Bar(signal.confirmed + MINUTE, 107, 131, 105, 128), None)
        self.assertIsNotNone(self.replay.position)
        self.replay.execute(Bar(signal.confirmed + 2 * MINUTE, 128, 131, 120, 130),
                            (Decimal("0.001"), Decimal(128)))
        trade = self.replay.trades[0]
        self.assertEqual(trade["exit_reason"], "target")
        self.assertEqual(trade["funding_usdt"], -Decimal("0.128") * trade["contracts"] * Decimal("0.01"))

    def test_opening_fill_can_reach_target_in_the_same_minute(self):
        for side, prices in ((LONG, (105, 132, 104, 127)), (SHORT, (125, 126, 98, 105))):
            with self.subTest(side=side):
                self.setUp()
                signal = self.signal(side)
                self.replay.make_order(signal)
                self.replay.execute(Bar(signal.confirmed, *prices), None)
                trade = self.replay.trades[0]
                self.assertEqual(trade["filled_at_ms"], signal.confirmed)
                self.assertEqual(trade["exit_reason"], "target")
                self.assertEqual(trade["exit_price"], Decimal(signal.target))

    def test_entry_touch_override_does_not_allow_target_touch_to_fill(self):
        signal = self.signal()
        replay = Replay(self.replay.contract, Costs(entry_through_ticks=0), Decimal(10_000))
        replay.make_order(signal)
        replay.execute(Bar(signal.confirmed, signal.entry, signal.target, signal.entry, signal.target), None)
        self.assertEqual(replay.position.filled_at, signal.confirmed)
        self.assertFalse(replay.trades)
        replay.execute(Bar(signal.confirmed + MINUTE, signal.target, signal.target + 1,
                           signal.entry, signal.target), None)
        self.assertEqual(replay.trades[0]["exit_reason"], "target")

    def test_target_at_open_invalidates_order_before_a_later_fill(self):
        for side, prices in ((LONG, (130, 132, 105, 127)), (SHORT, (100, 125, 98, 105))):
            with self.subTest(side=side):
                self.setUp()
                signal = self.signal(side)
                self.replay.make_order(signal)
                self.replay.execute(Bar(signal.confirmed, *prices), None)
                self.assertIsNone(self.replay.order)
                self.assertIsNone(self.replay.position)
                self.assertEqual(self.replay.events[-1]["reason"], "price_invalidation")
                self.assertEqual(self.replay.events[-1]["time_ms"], signal.confirmed)

    def test_close_past_target_proves_target_after_intraminute_fill(self):
        for side, prices in ((LONG, (107, 132, 105, 131)), (SHORT, (123, 125, 98, 99))):
            with self.subTest(side=side):
                self.setUp()
                signal = self.signal(side)
                self.replay.make_order(signal)
                self.replay.execute(Bar(signal.confirmed, *prices), None)
                trade = self.replay.trades[0]
                self.assertEqual(trade["filled_at_ms"], signal.confirmed + MINUTE)
                self.assertEqual(trade["exit_reason"], "target")

    def test_entry_gap_stop_uses_unfavorable_open(self):
        signal = self.signal()
        self.replay.make_order(signal)
        self.replay.execute(Bar(signal.confirmed, 96, 132, 95, 120), None)
        trade = self.replay.trades[0]
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertEqual(trade["exit_price"], Decimal(95))
        self.assertLess(trade["net_r"], -1)

    def test_existing_position_stop_wins_when_open_between_levels(self):
        signal = self.signal()
        self.replay.make_order(signal)
        self.replay.execute(Bar(signal.confirmed, 107, 109, 105, 108), None)
        self.replay.execute(Bar(signal.confirmed + MINUTE, 108, 132, 96, 129), None)
        self.assertEqual(self.replay.trades[0]["exit_reason"], "stop")

    def test_first_target_at_open_executes_before_an_intraminute_stop(self):
        signal = self.signal()
        second = LiquidityLevel(SHORT, 140, 0, 0)
        self.replay.make_order(replace(signal, second_target_level=second))
        self.replay.execute(Bar(signal.confirmed, 107, 109, 105, 108), None)
        self.replay.execute(Bar(signal.confirmed + MINUTE, 131, 132, 96, 105), None)
        trade = self.replay.trades[0]
        self.assertEqual(trade["first_exit_price"], Decimal(130))
        self.assertEqual(trade["first_exit_ms"], signal.confirmed + MINUTE)
        self.assertEqual(trade["exit_reason"], "stop")
        self.assertEqual(trade["first_exit_contracts"] + trade["final_exit_contracts"], trade["contracts"])
        self.assertEqual(self.replay.cash - self.replay.initial, trade["net_pnl_usdt"])

    def test_funding_after_first_target_applies_only_to_remaining_quantity(self):
        signal = self.signal(SHORT)
        second = LiquidityLevel(LONG, 90, 0, 0)
        self.replay.make_order(replace(signal, second_target_level=second))
        self.replay.execute(Bar(signal.confirmed, 122, 125, 119, 120), None)
        self.replay.execute(Bar(signal.confirmed + MINUTE, 108, 110, 98, 102), None)
        self.assertIsNotNone(self.replay.position)
        self.assertEqual(self.replay.position.target, second.price)
        remaining = self.replay.position.remaining
        rate, mark = Decimal("0.001"), Decimal(100)
        self.replay.execute(Bar(signal.confirmed + 2 * MINUTE, 99, 100, 89, 91), (rate, mark))
        trade = self.replay.trades[0]
        self.assertEqual(trade["first_exit_price"], Decimal(100))
        self.assertEqual(trade["exit_price"], Decimal(90))
        self.assertEqual(trade["funding_usdt"], rate * mark * remaining * self.replay.contract.btc_per_contract)
        self.assertEqual(self.replay.cash - self.replay.initial, trade["net_pnl_usdt"])

    def test_window_censor_keeps_realized_partial_profit_and_fees(self):
        signal = self.signal()
        second = LiquidityLevel(SHORT, 140, 0, 0)
        self.replay.make_order(replace(signal, second_target_level=second))
        self.replay.execute(Bar(signal.confirmed, 107, 109, 105, 108), None)
        self.replay.execute(Bar(signal.confirmed + MINUTE, 128, 132, 125, 128), None)
        start = signal.confirmed + 2 * MINUTE
        stats = self.replay.run([Bar(start, 128, 129, 125, 128)], {}, start, start, start + MINUTE)
        censored = self.replay.events[-1]
        self.assertEqual(stats["closed_trades"], 0)
        self.assertEqual(censored["event"], "position_censored")
        self.assertEqual(stats["net_pnl_usdt"], censored["realized_partial_pnl_usdt"])
        self.assertEqual(stats["total_fees_usdt"], censored["realized_partial_fees_usdt"])
        self.assertGreater(stats["net_pnl_usdt"], 0)
        self.assertGreater(stats["total_fees_usdt"], 0)

    def test_time_exit_uses_open_even_if_target_is_reached_later(self):
        signal = self.signal()
        self.replay.make_order(signal)
        self.replay.execute(Bar(signal.confirmed, 107, 109, 105, 108), None)
        due = signal.confirmed + MINUTE + H4
        self.replay.execute(Bar(due, 110, 132, 100, 129), None)
        trade = self.replay.trades[0]
        self.assertEqual(trade["exit_reason"], "time")
        self.assertEqual(trade["exit_ms"], due)
        self.assertEqual(trade["exit_price"], Decimal(109))


if __name__ == "__main__":
    unittest.main()
