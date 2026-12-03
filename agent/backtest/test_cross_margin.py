from datetime import UTC, datetime
from decimal import Decimal
import unittest

from .__main__ import fixed_equity_months
from .cross_margin import CrossMarginAudit, maximum_trade_range, monthly_compounding_capacity
from .ict import H4, LONG, MINUTE, Bar, Setup, Signal
from .replay import Contract, Costs, CrossMarginSizing, Replay


class CrossMarginAuditTests(unittest.TestCase):
    def test_fixed_equity_months_start_fresh_and_omit_a_partial_month(self):
        start, second, end = (int(datetime(2026, month, 1, tzinfo=UTC).timestamp()) * 1000
                              for month in (1, 2, 3))
        initial = Decimal(1000)
        unit = Decimal(1)
        contract = Contract(unit, unit, unit, unit)
        margin = CrossMarginSizing(unit, Decimal(1000))
        target_bars = {start + 2 * MINUTE, second + 2 * MINUTE}
        preceding_bars = {start - MINUTE, second - MINUTE}

        class ScheduledReplay(Replay):
            def reset_structure(self):
                super().reset_structure()
                self.previous_close = None

            def update_strategy(self, bar, enabled, busy_at_open):
                if enabled and bar.ts in (start, second) and self.previous_close == 102:
                    setup = Setup(LONG, None, 160, 90, None, 90, 160)
                    self.make_order(Signal(setup, bar.ts + MINUTE, 99, 101, 100))
                self.previous_close = bar.close

        bars = [Bar(ts, 161, 161, 161, 161) if ts in target_bars else Bar(ts, 100, 101, 99, 100)
                for ts in range(start - MINUTE, end + MINUTE, MINUTE)]
        bars = [Bar(bar.ts, 100, 102, 99, 102) if bar.ts in preceding_bars else bar for bar in bars]

        def make_replay():
            return ScheduledReplay(contract, Costs(), initial, cross_margin=margin)

        result = fixed_equity_months(make_replay, bars, {}, start - MINUTE, start, end + MINUTE, None)
        rows = result["monthly_equity"]
        self.assertEqual([row["month"] for row in rows], ["2026-01", "2026-02"])
        self.assertEqual([row["opening_equity_usdt"] for row in rows], [initial, initial])
        self.assertEqual([row["openings"] for row in rows], [1, 1])
        self.assertGreater(rows[0]["net_return"], Decimal("0.50"))
        self.assertEqual(rows[0]["net_return"], rows[1]["net_return"])
        self.assertEqual(result["monthly_targets"]["months_meeting_net_return"], 2)
        self.assertFalse(result["monthly_targets"]["all_full_months_verified"])

        gap_bars = [bar for bar in bars if not second - MINUTE <= bar.ts <= second]
        gap_result = fixed_equity_months(make_replay, gap_bars, {}, start - MINUTE, start, end, None)
        for actual, begin, until in zip(gap_result["monthly_equity"], (start, second), (second, end)):
            expected = make_replay().run(gap_bars, {}, start - MINUTE, begin, until)
            self.assertEqual(actual["missing_minutes"], expected["missing_minutes"])
            self.assertEqual({key: actual[key] for key in expected["monthly_equity"][0]},
                             expected["monthly_equity"][0])

    def verify(self, marks, *, side="long", debit="0", fills=1, first_exit=False):
        signal = H4 + MINUTE
        stats = {"fills": fills, "missing_minutes": 0, "end_exclusive_ms": 3 * H4}
        events = [
            {"event": "fvg", "reason": "order_placed", "time_ms": signal,
             "available_cash_usdt": Decimal(100)},
            {"event": "entry", "signal_ms": signal, "bar_open_ms": signal},
            {"event": "funding", "signal_ms": signal, "cashflow_usdt": Decimal(debit)},
            {"event": "funding", "signal_ms": signal, "cashflow_usdt": Decimal(10)},
        ]
        trade = {
            "signal_ms": signal, "entry_price": Decimal(100), "entry_fee_usdt": Decimal("0.2"),
            "side": side, "contracts": Decimal(10), "exit_ms": 2 * H4 + MINUTE,
        }
        if first_exit:
            trade.update(first_exit_ms=H4 + 10 * MINUTE, first_exit_contracts=Decimal(5),
                         first_exit_price=Decimal(104))
        tiers = [{"maxSz": "5", "mmr": "0.004"}, {"maxSz": "10", "mmr": "0.005"}]
        unit = Decimal(1)
        contract = Contract(unit, unit, unit, unit)
        return CrossMarginAudit(tiers, marks).verify([trade], events, stats, contract, Costs())

    def test_requires_coverage_and_checks_adverse_mark_in_both_directions(self):
        for side, failing in (("long", ("90", "101")), ("short", ("99", "110"))):
            with self.subTest(side=side):
                marks = {H4: (Decimal(95), Decimal(105))}
                missing = self.verify(marks, side=side)
                self.assertEqual(missing["missing_mark_candle_open_ms"], [2 * H4])
                self.assertEqual(missing["status"], "indeterminate")
                marks[2 * H4] = tuple(map(Decimal, failing))
                hits = self.verify(marks, side=side)
                self.assertEqual(hits["possible_liquidation_signal_ms"], [H4 + MINUTE])
                self.assertEqual(hits["status"], "indeterminate")
                marks[2 * H4] = marks[H4]
                self.assertEqual(self.verify(marks, side=side)["status"], "verified")
                self.assertEqual(self.verify(marks, side=side, fills=2)["status"], "indeterminate")

    def test_partial_exit_reduces_exposure_and_funding_debits_count(self):
        marks = {H4: (Decimal(97), Decimal(105)), 2 * H4: (Decimal(90), Decimal(100))}
        self.assertEqual(self.verify(marks)["status"], "indeterminate")
        self.assertEqual(self.verify(marks, first_exit=True)["status"], "verified")
        self.assertEqual(self.verify(marks, first_exit=True, debit="-80")["status"], "indeterminate")

    def test_capacity_compounds_from_initial_equity_but_omits_incomplete_price_bounds(self):
        start, february, end = (int(datetime(2024, month, 1, tzinfo=UTC).timestamp()) * 1000
                                for month in (1, 2, 3))
        bars = [Bar(ts, 100, 120, 80, 100) for ts in range(february, end, MINUTE)]
        unit = Decimal(1)
        contract = Contract(unit, unit, unit, unit)
        costs = Costs(maker_bps=Decimal(4), taker_bps=Decimal(8))
        funding = {february: (Decimal("0.01"), Decimal(100)),
                   february + MINUTE: (Decimal("-0.02"), Decimal(100)),
                   end: (Decimal("0.50"), Decimal(100))}
        margin = CrossMarginSizing(unit, Decimal(10))
        result = monthly_compounding_capacity(bars, funding, start, end, Decimal(1500), Decimal("0.5"),
                                              contract, margin, costs)
        self.assertEqual(result["first_infeasible_month"], "2024-02")
        self.assertEqual(result["months"], [
            {"month": "2024-01", "required_closing_equity_usdt": Decimal(2250),
             "optimistic_closing_equity_limit_usdt": None},
            {"month": "2024-02", "required_closing_equity_usdt": Decimal(3375),
             "optimistic_closing_equity_limit_usdt": Decimal("1751.584")},
        ])
        for initial, rejected in (("881.056", "2024-02"), ("881.055", None)):
            with self.subTest(opening_equity=initial):
                flat = monthly_compounding_capacity(bars, funding, start, end, Decimal(initial), Decimal("0.5"),
                                                    contract, margin, costs, flat_at_month_start=True)
                self.assertEqual(flat["first_entry_infeasible_month"], rejected)
                self.assertIsNone(flat["months"][0]["optimistic_first_entry_equity_limit_usdt"])
                self.assertEqual(flat["months"][1]["required_opening_equity_usdt"], Decimal(initial) * Decimal("1.5"))
                self.assertEqual(flat["months"][1]["optimistic_first_entry_equity_limit_usdt"], Decimal("1321.584"))
        for begin, sizing in ((start + MINUTE, margin), (start, CrossMarginSizing(unit, Decimal(10), Decimal("0.1")))):
            with self.subTest(begin=begin, risk=sizing.risk_fraction):
                self.assertIsNone(monthly_compounding_capacity(bars, funding, begin, end, Decimal(1500), Decimal("0.5"),
                                                               contract, sizing, costs))

    def test_capacity_only_allows_price_changes_inside_the_holding_deadline(self):
        start, end = (int(datetime(2024, month, 1, tzinfo=UTC).timestamp()) * 1000 for month in (2, 3))
        bars = [Bar(ts, 100, 100, 100, 100) for ts in range(start, end, MINUTE)]
        bars[0] = Bar(start, 100, 100, 20, 100)
        bars[3] = Bar(start + 3 * MINUTE, 100, 160, 100, 100)
        bars[4] = Bar(start + 4 * MINUTE, 100, 100, 70, 100)
        self.assertEqual(maximum_trade_range(bars[:5], 1), 90)
        self.assertEqual(maximum_trade_range(bars[:5], 3), 140)

        unit = Decimal(1)
        contract = Contract(unit, unit, unit, unit)
        margin = CrossMarginSizing(Decimal(10), Decimal(10))
        costs = Costs(maker_bps=Decimal(0), taker_bps=Decimal(0))
        result = monthly_compounding_capacity(bars, {}, start, end, Decimal(800), Decimal("0.5"),
                                              contract, margin, costs, max_holding_minutes=1)
        month, = result["months"]
        self.assertEqual(month["maximum_trade_price_range_usdt"], Decimal(90))
        self.assertEqual(month["optimistic_closing_equity_limit_usdt"], Decimal(1076))
        self.assertEqual(result["first_infeasible_month"], "2024-02")
        self.assertEqual(result["initial_equity_limiting_month"], "2024-02")
        self.assertEqual(result["optimistic_initial_equity_limit_usdt"], Decimal(1076) / Decimal("1.5"))
