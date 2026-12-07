"""Replay the fourth-strategy candidates and report the two acceptance metrics."""

import argparse
import json
from dataclasses import asdict, replace
from decimal import Decimal
from itertools import product
from pathlib import Path

from .__main__ import encode, json_lines, load
from .breakout_retest import BreakoutRetestReplay, BreakoutRules
from .cross_margin import CrossMarginAudit, load_mark_extrema
from .ict import DAY
from .okx import utc_day
from .replay import Costs, CrossMarginSizing
from .silver_bullet import (
    ICT_TIDE_RULES,
    MANFAN_RULES,
    NEON_STAR_GUARDED_RULES,
    SilverBulletReplay,
)

DAILY_TARGET = Decimal("0.10")
DRAWDOWN_LIMIT = Decimal("0.50")
METRICS = (
    "start_ms", "end_exclusive_ms", "full_utc_days", "utc_days_with_valid_return",
    "average_daily_net_return", "median_daily_net_return", "best_daily_net_return", "worst_daily_net_return",
    "max_minute_close_drawdown", "net_return", "ending_equity_usdt", "fills", "closed_trades", "missing_minutes",
    "total_fees_usdt", "total_funding_usdt",
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--position-tiers", required=True, type=Path)
    parser.add_argument("--mark-4h", required=True, type=Path)
    parser.add_argument("--split", required=True, type=utc_day)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--baselines", action="store_true")
    args = parser.parse_args()

    market, contract, bars, funding = load(args.data)
    start, end, warmup = (market[key] for key in ("start", "end", "warmup"))
    if not start < args.split < end or start % DAY or end % DAY:
        parser.error("The replay must contain two nonempty UTC calendar-day windows")
    args.out.mkdir(parents=True, exist_ok=True)
    tiers = json.loads(args.position_tiers.read_text())
    if isinstance(tiers, dict):
        tiers = tiers["data"]
    audit = CrossMarginAudit(tiers, load_mark_extrema(args.mark_4h))
    initial = Decimal(10_000)
    costs = Costs()
    stress = replace(costs, maker_bps=Decimal(4), taker_bps=Decimal(8), stop_slippage_bps=Decimal(5),
                     time_slippage_bps=Decimal(5))

    def run(replay, begin, until, *, export=None):
        stats = replay.run(bars, funding, warmup, begin, until)
        verification = audit.verify(replay.trades, replay.events, stats, contract, replay.costs)
        result = {key: stats[key] for key in METRICS}
        result.update(costs=asdict(replay.costs), liquidation_audit=verification)
        daily_return = result["average_daily_net_return"]
        result["metrics_pass"] = (daily_return is not None and daily_return > DAILY_TARGET
                                  and result["max_minute_close_drawdown"] <= DRAWDOWN_LIMIT)
        result["pass"] = result["metrics_pass"] and verification["status"] == "verified"
        if export is not None:
            json_lines(args.out / f"{export}.trades.jsonl", replay.trades)
            json_lines(args.out / f"{export}.events.jsonl", replay.events)
        return result

    if args.baselines:
        results = {}
        for name, rules, leverage in (("ict-tide", ICT_TIDE_RULES, 10),
                                      ("neon-star-guarded", NEON_STAR_GUARDED_RULES, 10),
                                      ("manfan", MANFAN_RULES, 7)):
            margin = CrossMarginSizing.from_position_tiers(Decimal(leverage), tiers)
            replay = SilverBulletReplay(contract, costs, initial, rules, cross_margin=margin)
            results[name] = run(replay, start, end)
            print(name, json.dumps(results[name], default=encode), flush=True)
        (args.out / "baselines.json").write_text(json.dumps(results, indent=2, default=encode) + "\n")
        return

    margin = CrossMarginSizing.from_position_tiers(Decimal(7), tiers)
    training = []
    for fade, (range_bars, width), reward_multiple in product(
        (False, True), ((6, 4), (12, 5), (24, 7)), (2, 3),
    ):
        rules = BreakoutRules(range_bars=range_bars, max_range_atr=width, reward_multiple=reward_multiple, fade=fade)
        replay = BreakoutRetestReplay(contract, costs, initial, rules, cross_margin=margin)
        result = run(replay, start, args.split)
        training.append((rules, result))
        print(asdict(rules), result["average_daily_net_return"], result["max_minute_close_drawdown"],
              result["fills"], result["liquidation_audit"]["status"], flush=True)

    eligible = [(rules, result) for rules, result in training
                if result["max_minute_close_drawdown"] <= DRAWDOWN_LIMIT
                and result["average_daily_net_return"] is not None and result["fills"] > 0
                and result["liquidation_audit"]["status"] == "verified"]
    summary = {
        "training": [{"rules": asdict(rules), **result} for rules, result in training],
        "selection": None, "validation": {},
        "daily_target_exclusive": DAILY_TARGET, "drawdown_limit_inclusive": DRAWDOWN_LIMIT,
        "notional_leverage_cap": margin.leverage,
    }
    if eligible:
        selected, _ = max(eligible, key=lambda row: row[1]["average_daily_net_return"])
        summary["selection"] = asdict(selected)
        for name, begin, until, fees in (("later", args.split, end, costs), ("full", start, end, costs),
                                         ("later_stress", args.split, end, stress),
                                         ("full_stress", start, end, stress)):
            replay = BreakoutRetestReplay(contract, fees, initial, selected, cross_margin=margin)
            summary["validation"][name] = run(replay, begin, until, export=name)
            print(name, json.dumps(summary["validation"][name], default=encode), flush=True)
    (args.out / "breakout-retest.json").write_text(json.dumps(summary, indent=2, default=encode) + "\n")


if __name__ == "__main__":
    main()
