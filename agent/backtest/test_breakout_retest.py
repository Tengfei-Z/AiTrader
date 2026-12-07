from decimal import Decimal

from .breakout_retest import BreakoutRetestReplay, BreakoutRules
from .ict import FIVE, MINUTE, Bar
from .replay import Contract, Costs, CrossMarginSizing


def test_retest_fills_only_after_breakout_candle_closes():
    contract = Contract(Decimal(1), Decimal(1), Decimal(1), Decimal(1))
    rules = BreakoutRules(range_bars=2, volatility_bars=2)
    margin = CrossMarginSizing(Decimal(7), Decimal(500))
    replay = BreakoutRetestReplay(contract, Costs(), Decimal(10_000), rules, cross_margin=margin)
    bars = [Bar(ts, 1001, 1002, 1000, 1001) for ts in range(0, 3 * FIVE, MINUTE)]
    bars[-1] = Bar(3 * FIVE - MINUTE, 1001, 1006, 1001, 1005)
    bars.append(Bar(3 * FIVE, 1004, 1005, 1001, 1003))

    stats = replay.run(bars, {}, 0, 0, 3 * FIVE + MINUTE)

    assert stats["fills"] == 1
    entry = next(event for event in replay.events if event["event"] == "entry")
    assert entry["signal_ms"] == entry["bar_open_ms"] == 3 * FIVE
    assert replay.trades[0]["entry_price"] == 1002
    assert replay.trades[0]["stop_price"] == 998
