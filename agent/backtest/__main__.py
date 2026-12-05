"""Replay the ICT strategy from cached, confirmed OKX data."""

import argparse
from bisect import bisect_left
from collections import Counter
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from statistics import mean, median

from .cross_margin import CrossMarginAudit, load_mark_extrema, monthly_compounding_capacity
from .ict import Bar, DAY, MINUTE, Rules
from .mentorship import (
    DEFAULT_MENTORSHIP_PROFILE, EQUAL_TOLERANCE_TICKS, LOCAL_LEVEL_LIFETIME, NEW_YORK_FLAT_HOUR,
    STRUCTURAL_LEVEL_LIFETIME, SWEEP_SOURCES, TWO, MentorshipProfile, MentorshipReplay,
)
from .okx import INSTRUMENT, utc_day
from .smt import REFERENCE_INSTRUMENT, SMT_VALID_FOR, load_reference
from .replay import RISK_FRACTION, Contract, Costs, CrossMarginSizing, Replay, monthly_segments
from .silver_bullet import (
    DEFAULT_SILVER_BULLET_PROFILE, ENTRY_WINDOWS, ENTRY_WINDOW_NAMES, EXIT_STRUCTURE_MINUTES, LIQUIDITY_DRAW_RULES,
    MIN_MONTHLY_FLOOR_RETURN, MIN_MONTHLY_NET_RETURN, MIN_MONTHLY_OPENINGS, MONTHLY_GROWTH_RULES,
    MONTHLY_PROTECTION_RULES,
    MONTHLY_RETENTION_RULES, KNOWN_DRAW_SOURCES, SESSION_FVG_RULES,
    STRUCTURAL_STOP_10X_LEVERAGE, STRUCTURAL_STOP_10X_PROFILE, STRUCTURAL_STOP_10X_RULES, STRUCTURAL_STOP_RULES,
    ICT_TIDE_PROFILE, ICT_TIDE_RULES,
    ICT_TIDE_PLUS_PROFILE, MANFAN_PROFILE, MANFAN_RULES, NEON_STAR_GUARDED_PROFILE,
    NEON_STAR_GUARDED_RULES, NEON_STAR_PROFILE, NEON_STAR_RULES,
    SWEEP_DRAW_RULES, SilverBulletReplay, SilverBulletRules, monthly_targets,
)

MATRIX = {
    "A": ("基线", Rules()),
    "B": ("只改扫荡价位", Rules(swing_sweep=True)),
    "C": ("只改挂单目标", Rules(swing_target=True)),
    "D": ("两项都改", Rules(swing_sweep=True, swing_target=True)),
}
SILVER_BULLET_PROFILES = {
    "sweep-draw": SWEEP_DRAW_RULES,
    "liquidity-draw": LIQUIDITY_DRAW_RULES,
    **{f"session-fvg-{minutes}m": replace(SESSION_FVG_RULES, signal_minutes=minutes) for minutes in (1, 3, 5)},
    **{f"session-ifvg-{minutes}m": replace(SESSION_FVG_RULES, signal_minutes=minutes, inversion_mode="only")
       for minutes in (1, 3, 5)},
    "session-fvg-ifvg-5m": replace(SESSION_FVG_RULES, signal_minutes=5, inversion_mode="with-fvg"),
    "session-ny-open-breakout-5m": replace(SESSION_FVG_RULES, signal_minutes=5,
                                          opening_range_mode="ny-am-breakout"),
    "session-single-sided-range-5m": replace(SESSION_FVG_RULES, signal_minutes=5,
                                            opening_range_mode="avoid-two-sided"),
    **{f"session-midpoint-{minutes}m": replace(SESSION_FVG_RULES, signal_minutes=minutes, midpoint_entry=True)
       for minutes in (1, 5)},
    "session-daily-bias-1m": replace(SESSION_FVG_RULES, signal_minutes=1, align_prior_day=True),
    "session-daily-midpoint-1m": replace(SESSION_FVG_RULES, signal_minutes=1, align_prior_day=True, midpoint_entry=True),
    "session-sweep-1m": replace(SESSION_FVG_RULES, signal_minutes=1, sweep_lookback_bars=15),
    "session-reclaim-1m": replace(SESSION_FVG_RULES, signal_minutes=1,
                                  sweep_lookback_bars=15, sweep_reclaim_bars=5),
    **{f"session-mss-{minutes}m": replace(SESSION_FVG_RULES, signal_minutes=minutes, local_mss=True)
       for minutes in (1, 3)},
    "session-reclaim-mss-1m": replace(SESSION_FVG_RULES, signal_minutes=1, local_mss=True,
                                      sweep_lookback_bars=15, sweep_reclaim_bars=5),
    "session-dealing-range-1m": replace(SESSION_FVG_RULES, signal_minutes=1, prior_day_dealing_range=True),
    "session-mss-dealing-range-1m": replace(SESSION_FVG_RULES, signal_minutes=1, local_mss=True,
                                            prior_day_dealing_range=True),
    "session-external-1m": replace(SESSION_FVG_RULES, signal_minutes=1, draw_mode="external"),
    "session-mss-external-3m": replace(SESSION_FVG_RULES, signal_minutes=3, local_mss=True, draw_mode="external"),
    "session-window-draw-1m": replace(SESSION_FVG_RULES, signal_minutes=1, draw_mode="window-external"),
    "session-smt-1m": replace(SESSION_FVG_RULES, signal_minutes=1, smt_mode="required"),
    "session-smt-veto-1m": replace(SESSION_FVG_RULES, signal_minutes=1, smt_mode="veto"),
    "session-mss-smt-3m": replace(SESSION_FVG_RULES, signal_minutes=3, local_mss=True, smt_mode="required"),
    "session-mss-smt-veto-3m": replace(SESSION_FVG_RULES, signal_minutes=3, local_mss=True, smt_mode="veto"),
    "structural-stop": STRUCTURAL_STOP_RULES,
    STRUCTURAL_STOP_10X_PROFILE: STRUCTURAL_STOP_10X_RULES,
    ICT_TIDE_PROFILE: ICT_TIDE_RULES,
    NEON_STAR_PROFILE: NEON_STAR_RULES,
    NEON_STAR_GUARDED_PROFILE: NEON_STAR_GUARDED_RULES,
    ICT_TIDE_PLUS_PROFILE: MANFAN_RULES,
    MANFAN_PROFILE: MANFAN_RULES,
    "retention": MONTHLY_RETENTION_RULES,
    "growth": MONTHLY_GROWTH_RULES,
    "monthly": MONTHLY_PROTECTION_RULES,
    "baseline": SilverBulletRules(),
}
MENTORSHIP_RULES = {
    "model": "ict_2022_btc_structural_liquidity",
    "timezone": "America/New_York",
    "entry_session": "08:30-11:00 weekdays",
    "position_deadline": f"{NEW_YORK_FLAT_HOUR}:00",
    "signal_minutes": TWO // MINUTE,
    "local_level_lifetime_minutes": LOCAL_LEVEL_LIFETIME // MINUTE,
    "equal_tolerance_ticks": EQUAL_TOLERANCE_TICKS,
    "structural_level_lifetime_minutes": STRUCTURAL_LEVEL_LIFETIME // MINUTE,
    "sweep_sources": sorted(SWEEP_SOURCES),
}


def mentorship_rules(profile: MentorshipProfile) -> dict:
    daily = profile is not MentorshipProfile.STRUCTURE
    scale_out = profile in (MentorshipProfile.STRUCTURE, MentorshipProfile.DAILY_PARTIAL)
    return {
        **MENTORSHIP_RULES,
        "profile": profile.value,
        "entry_sweep_sources": sorted(profile.entry_sweep_sources),
        "draw": "prior_daily_expansion_to_untouched_day_or_week_level" if daily
                else "completed_day_and_week_midpoints_with_intraday_reassessment",
        "stop": "outside_sweep_to_displacement_range" if daily else "outside_fvg_structure",
        "mss_fvg_same_impulse": profile is MentorshipProfile.DAILY_DISPLACEMENT,
        "fvg_entry": "midpoint_rounded_away_from_market" if profile is MentorshipProfile.DAILY_MIDPOINT else "near_edge",
        "first_take_fraction_with_second_target": "0.5" if scale_out else None,
        **({"first_target_minimum_gross_r": 1} if profile is MentorshipProfile.DAILY_PARTIAL else {}),
    }


def load(directory: Path) -> tuple[dict, Contract, list[Bar], dict]:
    market = json.loads((directory / "market.json").read_text())
    instrument = market["instrument"]
    if instrument["instId"] != INSTRUMENT:
        raise ValueError("This replay expects BTC-USDT-SWAP")
    contract = Contract(
        Decimal(instrument["tickSz"]), Decimal(instrument["lotSz"]),
        Decimal(instrument["minSz"]), Decimal(instrument["ctVal"]) * Decimal(instrument["ctMult"]),
    )
    bars = []
    for day in range(market["warmup"], market["end"], DAY):
        rows = json.loads((directory / "candles" / f"{day}.json").read_text())
        for ts, *prices in rows:
            ts = int(ts)
            if (not day <= ts < day + DAY or ts % MINUTE
                    or (bars and ts <= bars[-1].ts)):
                raise ValueError(f"Unordered, duplicated or unaligned candle at {ts}")
            ticks = [Decimal(price) / contract.tick for price in prices]
            if any(not price.is_finite() or price <= 0 or price != price.to_integral_value()
                   for price in ticks):
                raise ValueError(f"Invalid tick price at {ts}")
            bar = Bar(ts, *map(int, ticks))
            if not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high:
                raise ValueError(f"Invalid OHLC at {ts}")
            bars.append(bar)
    funding = {}
    for ts, rate, mark in market["funding"]:
        ts, rate, mark = int(ts), Decimal(rate), Decimal(mark)
        if ts % MINUTE or ts in funding or not rate.is_finite() or not mark.is_finite() or mark <= 0:
            raise ValueError(f"Invalid or duplicate funding event at {ts}")
        funding[ts] = (rate, mark)
    return market, contract, bars, funding


def encode(value) -> str:
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"Cannot encode {type(value).__name__}")


def json_lines(path: Path, records: list[dict]) -> None:
    with path.open("w") as output:
        for record in records:
            output.write(json.dumps(record, default=encode) + "\n")


def date_text(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, timezone.utc).date().isoformat()


def table_row(name: str, stats: dict) -> str:
    win_rate = "—" if stats["win_rate"] is None else f'{stats["win_rate"]:.1%}'
    net_r = "—" if stats["average_net_r"] is None else f'{stats["average_net_r"]:.3f}'
    return (
        f'| {name} | {stats["fvg_signals"]} | {stats["orders"]} | {stats["fills"]} '
        f'| {stats["closed_trades"]} | {win_rate} | {net_r} | {stats["net_pnl_usdt"]:+.2f} '
        f'| {stats["net_return"]:+.3%} | {stats["max_minute_close_drawdown"]:.3%} |'
    )


def write_report(path: Path, results: dict, market: dict, split: int, initial: Decimal) -> None:
    source = "OKX 已确认的 1 分钟 K 线"
    if market.get("source") == "postgres":
        source = (
            f'系统 PostgreSQL 中的 {market["postgres_rows"]:,} 根 1 分钟 K 线'
            f'，另从 OKX 补齐 {market["supplemented_rows"]:,} 根'
            f'，并核对最近 {market["okx_tail_verified_rows"]:,} 根已收线数据'
        )
    lines = [
        "# ICT 回测 · BTC-USDT-SWAP", "",
        f'- 数据采用{source}。预热从 {date_text(market["warmup"])} 开始。'
        f'前段为 {date_text(market["start"])} 至 {date_text(split)}，'
        f'样本外为 {date_text(split)} 至 {date_text(market["end"])}，均按 UTC，结束日不含。',
        f"- 各窗口独立以 {initial:,.2f} USDT 起算，空仓开始，结构指标保留窗口开始前的数据。",
        "- 基线假设挂单费率为 2 bps，市价费率为 5 bps，"
        "止损及到时退出滑点为 2 bps，入场前的资金费预算为 3 bps。",
        f"- 按 {RISK_FRACTION:.2%} 风险预算计算仓位，同时以包含入场手续费的可用现金限制数量。",
    ]
    funding_source = "OKX 历史接口"
    if market.get("funding_source") == "okx_archive_and_api":
        funding_source += "和月度归档"
    lines += [
        f'- 资金费使用{funding_source}的 {len(market["funding"]):,} 条已实现费率。'
        "结算标记价用结算边界前一根已确认标记价 K 线的收盘价近似。",
        "- 最大回撤按每分钟收盘权益计算，含持仓浮动盈亏。净收益、胜率和平均净 R 以平仓交易计算。",
        "",
        "| 场景 | FVG 信号 | 挂单 | 成交 | 平仓 | 胜率 | 平均净 R | 净盈亏 USDT | 净收益率 | 最大回撤 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    names = {
        "full_period": "全区间 · 基线",
        "first_period": "前段 · 基线", "out_of_sample": "样本外 · 基线",
        "out_of_sample_stop_slippage": "样本外 · 止损滑点 5 bps",
        "out_of_sample_higher_fees": "样本外 · 挂单 4 / 市价 8 bps",
        "out_of_sample_touch_fill": "样本外 · 限价触及成交",
    }
    lines.extend(table_row(names[key], result) for key, result in results.items())
    lines += ["", "## 数据完整性", ""]
    for key in ("full_period", "first_period", "out_of_sample"):
        if key not in results:
            continue
        result = results[key]
        censored = sum(n for k, n in result["event_counts"].items()
                       if k.startswith("position_censored."))
        lines.append(
            f'- {names[key]}包含 {result["minutes"]:,} 个分钟，'
            f'缺失 {result["missing_minutes"]:,} 个分钟，'
            f'无法结算的持仓 {censored} 笔。'
        )
    lines += ["", "各窗口的交易、筛选过程和退出原因见同目录下的 JSONL 文件。", ""]
    path.write_text("\n".join(lines))


def write_matrix_report(path: Path, results: dict, windows: dict, initial: Decimal) -> None:
    lines = [
        "# ICT 流动性 2×2 回测 · BTC-USDT-SWAP", "",
        f"各组各窗口以 {initial:,.2f} USDT 起算。使用相同分钟行情、资金费、"
        "4 小时方向、MSS、FVG 中点入场、30 分钟挂单时限及 4 小时持仓上限。"
        "净盈亏比门槛为 2R。日期按 UTC，右端日期不含。", "",
        "| 组别 | 扫荡价位 | 挂单目标 |",
        "| --- | --- | --- |",
        "| A | 前日高低 | 前日另一端 |",
        "| B | 前日区间内的 15 分钟摆动位 | 前日另一端 |",
        "| C | 前日高低 | 方向上最近的未触及 15 分钟摆动位 |",
        "| D | 前日区间内的 15 分钟摆动位 | 方向上最近的未触及 15 分钟摆动位 |", "",
        "15 分钟摆动位左右各需两根 K 线确认，从枢轴 K 线开盘起保留 24 小时。"
        "扫荡只使用该 5 分钟 K 线开盘时已确认的价位，每个价位仅评估首次严格穿越。"
        "同方向一根 K 线穿越多个价位时，多头用最高低点，空头用最低高点。"
        "近目标在 FVG 确认时锁定，挂单和持仓均使用该目标。"
        "四组的形态形成阶段均保留前日另一端的检验，用来隔离挂单目标变化。", "",
        "成交按 1 分钟 K 线推断先后。开盘已达目标的挂单先取消。"
        "能确定限价成交在先、止盈在后且没有触及止损时，允许在同一分钟止盈。", "",
        f"仓位同时受 {RISK_FRACTION:.2%} 风险预算和可用现金约束，"
        "现金不足以承担风险预算对应的仓位时，按合约步进缩量。", "",
        "前段和后段用于历史诊断。两段均已用于本轮研究。", "",
    ]
    for window, (title, begin, end) in windows.items():
        lines += [
            f"## {title} · {date_text(begin)} 至 {date_text(end)}", "",
            "| 组别 | FVG | 无近目标 | 低于 2R | 其他拒单 | 挂单 | 其中缩量 | 成交 | 止盈 / 止损 / 到时（占平仓） | 平均净 R | 净盈亏 USDT | 最大回撤 |",
            "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: |",
        ]
        for group, (label, _) in MATRIX.items():
            stats = results[f"{window}_{group}"]
            counts = stats["event_counts"]
            closed = stats["closed_trades"]
            exits = [counts.get(f"exit.{reason}", 0) for reason in ("target", "stop", "time")]
            exit_summary = (
                " / ".join(f"{n} ({n / closed:.0%})" for n in exits) if closed else "—"
            )
            net_r = "—" if stats["average_net_r"] is None else f'{stats["average_net_r"]:.3f}'
            other = sum(counts.get(f"fvg.{reason}", 0)
                        for reason in ("invalid_price_order", "below_minimum_size", "insufficient_margin"))
            lines.append(
                f'| {group} · {label} | {stats["fvg_signals"]} | {counts.get("fvg.no_swing_target", 0)} '
                f'| {counts.get("fvg.reward_risk", 0)} | {other} | {stats["orders"]} '
                f'| {stats["cash_capped_orders"]} | {stats["fills"]} '
                f'| {exit_summary} | {net_r} | {stats["net_pnl_usdt"]:+.2f} '
                f'| {stats["max_minute_close_drawdown"]:.3%} |'
            )
        lines.append("")
    path.write_text("\n".join(lines))


DAILY_PARTIAL_NOTE = (
    "若日线目标之前有未触及且距入场至少 1R（毛收益）的流动性，将最近的合格价位设为首目标。"
    "仓位可拆分时在首目标减约半仓，余仓保留原止损和日线目标。"
)
DAILY_MIDPOINT_NOTE = (
    "在未触及的 FVG 中点挂单。中点不在报价步进上时，多单向下、空单向上取整。"
)


DAILY_DISPLACEMENT_NOTE = (
    "扫荡后须收回流动性价位，并由新收盘突破确认 MSS。该突破 K 线须为同向 FVG 的中间一根，"
    "FVG 须落在截至突破 K 线收盘的位移区间内，第三根只确认缺口及突破是否守住。"
)
MONTHLY_RETURN_COLUMNS = (f"完整月有结果 | ≥{MIN_MONTHLY_OPENINGS} 笔 | ≥{MIN_MONTHLY_NET_RETURN:.0%} "
                          f"| ≥{MIN_MONTHLY_FLOOR_RETURN:.0%} 下限 | 双达标 "
                          "| 月收益中位数 | 最好月 | 最差月")


def fixed_equity_months(make_replay: Callable[[], Replay], bars: list[Bar], funding: dict[int, tuple[Decimal, Decimal]],
                        warmup: int, start: int, end: int, audit: CrossMarginAudit | None) -> dict:
    rows = []
    history = make_replay()
    index, expected = 0, warmup
    for _, begin, until, full in monthly_segments(start, end):
        if not full:
            continue
        month_start = bisect_left(bars, begin, lo=index, key=lambda bar: bar.ts)
        month_end = bisect_left(bars, until, lo=month_start, key=lambda bar: bar.ts)
        # Keep one trade-free history. Clone its exact state at each month boundary.
        while index < month_start:
            bar = bars[index]
            if bar.ts != expected:
                history.missing(expected, bar.ts, begin)
            history.update_strategy(bar, False, False)
            expected = bar.ts + MINUTE
            index += 1
        replay = deepcopy(history)
        stats = replay.run(bars[month_start:month_end], funding, expected, begin, until)
        month, = stats["monthly_equity"]
        verification = (audit.verify(replay.trades, replay.events, stats, replay.contract, replay.costs)
                        if audit is not None else {"status": "not_run"})
        rows.append({**month, "liquidation_audit": verification, "missing_minutes": stats["missing_minutes"],
                     "fees_usdt": stats["total_fees_usdt"], "funding_usdt": stats["total_funding_usdt"],
                     "minimum_size_rejections": stats["event_counts"].get("fvg.below_minimum_size", 0),
                     "position_tier_rejections": stats["event_counts"].get("fvg.leverage_tier_limit", 0)})
    targets = monthly_targets(rows)
    targets["all_full_months_verified"] = (targets["all_full_months_met"]
                                          and all(m["liquidation_audit"]["status"] == "verified" for m in rows))
    return {"monthly_equity": rows, "monthly_targets": targets}


def monthly_return_cells(stats: dict) -> str:
    months = [row for row in stats["monthly_equity"] if row["full_month"]]
    rates = [row["net_return"] for row in months if row["net_return"] is not None]
    distribution = (f"{median(rates):+.2%} | {max(rates):+.2%} | {min(rates):+.2%}" if rates
                    else "— | — | —")
    targets = stats["monthly_targets"]
    return (f'{len(rates)}/{len(months)} | {targets["months_meeting_openings"]} | '
            f'{targets["months_meeting_net_return"]} | {targets["months_meeting_floor"]} | '
            f'{targets["months_meeting_both"]} | {distribution}')


def write_mentorship_report(path: Path, results: dict, windows: dict, initial: Decimal,
                            profile: MentorshipProfile) -> None:
    daily = profile is not MentorshipProfile.STRUCTURE
    direction = (
        "- 用上一根完整纽约日线定方向。收涨且收在日内区间上半部时看多，收跌且收在下半部时看空。"
        "同方向有未触及的前日或前周高低点时，选最近者作为流动性目标。"
        if daily else
        "- 以前日和前周完整区间的中点判断方向，折价看向未触及的高点，溢价看向未触及的低点。"
        "方向冲突时等待。"
    )
    exit_rule = (
        "止损放在扫荡至位移区间的外侧，保留更远的 FVG 结构止损。"
        "最终止盈使用形态确认时的日线或周线流动性目标。"
        if daily else
        "止损放在位移 K 线极值外 1 tick，价格关系不满足时改用 FVG 第一根 K 线。"
        "首目标取区间另一半最近的未触及价位。有更远的结构目标且两份仓位均满足交易最小量时，"
        "首目标减约半仓，余仓继续挂第二目标并保留原止损。"
    )
    if profile is MentorshipProfile.DAILY_PARTIAL:
        exit_rule += DAILY_PARTIAL_NOTE
    entry_rule = (DAILY_MIDPOINT_NOTE if profile is MentorshipProfile.DAILY_MIDPOINT
                  else "在 FVG 近缘最多深入 1 tick 挂单。")
    configured_rules = results["full"]["rules"]
    protect = configured_rules["protect_entry_at_gross_r"]
    minimum_net_r = configured_rules["minimum_net_r"]
    reward_rule = ("到达目标后的估算净收益须为正。" if minimum_net_r is None
                   else f"到达目标后的估算净收益须达到计划净风险的 {minimum_net_r} 倍。")
    protection = [] if protect is None else [
        f"- 1 分钟收盘达到 {protect}R 后，从下一根起使用覆盖估算手续费与滑点的保护止损。",
    ]
    entry_sweeps = [] if profile is not MentorshipProfile.DAILY_SWING else [
        "- 仅已确认的 15 分钟摆动位扫荡可触发入场形态。反向扫荡失效规则仍使用全部流动性来源。",
    ]
    displacement = (["- " + DAILY_DISPLACEMENT_NOTE]
                    if profile is MentorshipProfile.DAILY_DISPLACEMENT else [])
    lines = [
        "# ICT 2022 课程对照回测 · BTC-USDT-SWAP", "",
        f"规则版本为 `{profile.value}`。"
        "以 ICT 2022 Mentorship 的方向、流动性、MSS 和 FVG 示例为依据，将课程判断写为 BTC 可回放规则。"
        "课程主要以指数期货举例，以下数值是本回测的实现选择。", "",
        "- 纽约本地时间周一至周五 08:30–11:00 寻找入场，随夏令时切换。"
        f"11:00 取消挂单，已有持仓继续按止损和止盈管理，最晚于 {NEW_YORK_FLAT_HOUR}:00 开盘处理。"
        "价格区间使用全天 BTC 数据。",
        direction + "空闲时，以及原目标已触及或出现反向结构扫荡回收时，在 2 分钟收盘重新评估，"
        "新方向从下一根起生效。有效形态和挂单沿用原方向，直到结构失效。",
        "- 扫荡使用前日／前周高低、亚洲／伦敦／纽约已完成时段的高低、相对等高低，"
        "以及左右各两根确认的 15 分钟摆动。普通 2 分钟摆动供 MSS 和找目标使用。"
        f"15 分钟摆动从确认起保留 {STRUCTURAL_LEVEL_LIFETIME // MINUTE} 分钟，"
        "只有信号 K 线开盘时已确认的价位才能成为扫荡位。",
        *entry_sweeps,
        f"- 短线摆动和目标 FVG 保留 {LOCAL_LEVEL_LIFETIME // MINUTE} 分钟，相对等高低容差 {EQUAL_TOLERANCE_TICKS} ticks。"
        "扫荡回收后用 2 分钟有方向的收盘突破判 MSS，并要求该段走势形成可用 FVG。"
        "在扫荡至位移的区间内选第一个仍未触及、位于折价区（多头）或溢价区（空头）的 FVG。",
        *displacement,
        "- " + entry_rule + exit_rule,
        *protection,
        f"- {reward_rule}估算计入手续费、止损滑点和资金费预算。"
        f"仓位取 {RISK_FRACTION:.2%} 风险预算与可用现金（含入场手续费）允许的较小数量，按合约步进向下取整。",
        "- 信号 K 线开盘时已有挂单或持仓，该根 K 线不会触发新形态。",
        f"- 各窗口以 {initial:,.2f} USDT 空仓起算，沿用同一份 1 分钟行情快照。"
        "日期按 UTC，右端不含。前后两段均用于历史诊断。",
        "",
        "退出原因按整笔交易的最后一笔平仓记录。", "",
        "| 窗口 | FVG | 挂单 | 其中缩量 | 成交 | 首目标减仓 | 最后止盈 / 止损 / 到时 | 胜率 | 平均净 R | 净盈亏 USDT | 最大回撤 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | --- | ---: | ---: | ---: | ---: |",
    ]
    for key, (title, begin, end) in windows.items():
        stats = results[key]
        counts = stats["event_counts"]
        exits = " / ".join(str(counts.get(f"exit.{reason}", 0)) for reason in ("target", "stop", "time"))
        win_rate = "—" if stats["win_rate"] is None else f'{stats["win_rate"]:.1%}'
        net_r = "—" if stats["average_net_r"] is None else f'{stats["average_net_r"]:.3f}'
        lines.append(
            f'| {title} · {date_text(begin)} 至 {date_text(end)} | {stats["fvg_signals"]} '
            f'| {stats["orders"]} | {stats["cash_capped_orders"]} | {stats["fills"]} '
            f'| {counts.get("partial_exit.target", 0)} '
            f'| {exits} | {win_rate} | {net_r} '
            f'| {stats["net_pnl_usdt"]:+.2f} | {stats["max_minute_close_drawdown"]:.3%} |'
        )
    lines += [
        "", "## 完整 UTC 月净收益", "",
        "用每月首尾权益计算净收益，计入手续费、滑点和资金费。费用压力使用 4 bps 挂单费、8 bps 吃单费。", "",
        f"| 窗口 | {MONTHLY_RETURN_COLUMNS} | 累计净收益 | 最大回撤 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, stats in results.items():
        lines.append(f'| {name} | {monthly_return_cells(stats)} | {stats["net_return"]:+.2%} '
                     f'| {stats["max_minute_close_drawdown"]:.2%} |')
    sweep_names = {
        "prior_day": "前日高低", "prior_week": "前周高低", "london": "伦敦时段",
        "asia": "亚洲时段", "new_york": "纽约时段", "relative_equal": "相对等高低",
        "swing_15m": "15 分钟摆动",
    }
    lines += ["", "## 全区间成交的扫荡来源", ""]
    for source, count in sorted(results["full"]["fill_sweep_sources"].items()):
        lines.append(f"- {sweep_names[source]} {count} 笔")
    lines += ["", "## 数据完整性", ""]
    for key, (title, _, _) in windows.items():
        stats = results[key]
        unclosed = stats["fills"] - stats["closed_trades"]
        lines.append(f'- {title}缺失 {stats["missing_minutes"]:,} 根分钟线，未结算持仓 {unclosed} 笔。')
    lines += ["", "## 原课程", "",
              "- [2022 Mentorship 第 2 集](https://www.youtube.com/watch?v=tmeCWULSTHc)",
              "- [2022 Mentorship 第 3 集](https://www.youtube.com/watch?v=nQfHZ2DEJ8c)",
              "- [2022 Mentorship 第 6 集](https://www.youtube.com/watch?v=Bkt8B3kLATQ)",
              "- [2022 Mentorship 第 7 集 · 日线方向](https://www.youtube.com/watch?v=G8-z91acgG4&t=375s)",
              "- [2022 Mentorship 第 12 集 · 高周期结构与目标](https://www.youtube.com/watch?v=8GkQfdAXZP0&t=3050s)", ""]
    path.write_text("\n".join(lines))


def structural_exit_notes(rules: SilverBulletRules) -> list[str]:
    if not rules.structural_exits:
        return []
    target_r = ("新目标的整笔预计净收益须为正，并覆盖当前止损对应的整笔预计净亏损。"
                if rules.target_uses_current_risk else "扣费后仍须达到计划初始风险的 1 倍。")
    return [
        f"- 持仓期间用 {rules.exit_structure_minutes} 分钟 K 线确认摆动。枢轴左右各需两根 K 线。"
        "止损沿有利摆动收紧至极值外 1 跳。止盈可移到更近、未触及的对侧摆动，"
        f"{target_r}摆动须形成于开仓后，更新从确认后的下一分钟生效。",
        *(["- 分批止盈时首个限价固定于原流动性位，成交后才用新形成的摆动调整余仓止盈。"
           "新的余仓目标须在首个止盈位之外。"] if rules.scale_out else []),
        *([f"- 收紧止损还须等待 {rules.exit_structure_minutes} 分钟收盘突破前一对侧枢轴。"
           "候选止损位先被触及时作废。"] if rules.confirmed_structure_stop else []),
        *(["- 突破参考可使用开仓前 60 分钟内已确认、尚未被收盘突破且处于入场价有利一侧的对侧枢轴。"
           "实际止损枢轴仍须形成于开仓后。"] if rules.seed_stop_reference else []),
        *(["- 允许候选枢轴右侧首根 K 线收盘突破前一对侧枢轴。"
           "第二根亦须收在突破一侧，止损从确认后的下一分钟生效。"]
          if rules.stop_break_during_confirmation else []),
        *(["- 枢轴确认期间发生突破时，新止损估算的整笔净损益须达到零。"]
          if rules.stop_break_during_confirmation == "protected" else []),
        *(["- 动态止盈移向较近结构前，按当前止损估算的整笔净损益须达到零。"
           "估算计入已实现首批收益、已结算资金费、手续费和止损滑点。"]
          if rules.target_requires_protected_stop else []),
        *([f"- 缩近止盈后，整笔预计净收益仍须达到计划初始风险的 {rules.target_min_initial_r} 倍。"]
          if rules.target_min_initial_r is not None else []),
    ]


def order_lifetime_notes(rules: SilverBulletRules) -> list[str]:
    if rules.order_ttl_minutes is None:
        return []
    return [f"- 未成交挂单最迟在信号确认后 {rules.order_ttl_minutes} 分钟撤销。"
            "入场窗口或所选流动性目标更早到期时，按较早的期限撤单。"]


def entry_windows_note(rules: SilverBulletRules) -> str:
    windows = "、".join(f"{start[0]:02d}:{start[1]:02d}–{end[0]:02d}:{end[1]:02d}"
                       for name, _, start, end in ENTRY_WINDOWS if name in rules.entry_windows)
    days = "周一至周五" if rules.liquidity_draw or rules.weekdays_only else "每日"
    return f"- 纽约时间{days} {windows} 允许确认信号和限价成交。"


def entry_cap_note(rules: SilverBulletRules) -> str:
    cap = f"- 每个 UTC 日最多开仓 {rules.daily_cap} 次，每个窗口最多 {rules.max_entries_per_window} 次。"
    if rules.max_entries_per_window > 1:
        cap += "同一窗口再次入场时，FVG 的三根 K 线均须在上一笔全平后开始。"
    return cap


def overnight_notes(rules: SilverBulletRules) -> list[str]:
    if rules.overnight_policy == "flat":
        return ["- 纽约当日 16:00 的开盘执行到时平仓。该分钟开盘已经触发的止盈止损优先。"]
    if rules.overnight_policy == "protected":
        return ["- 纽约当日 16:00 前，按当前止损执行价估算整笔交易净损益，计入首批已实现收益、"
                "已结算资金费、手续费和止损滑点。估算净损益达到零才可持仓至次日，最晚纽约次日 16:00 平仓。"]
    return []


def next_window_notes(rules: SilverBulletRules) -> list[str]:
    if rules.next_window_policy is None:
        return []
    action = ("在下一启用的入场窗口开盘平仓。" if rules.next_window_policy == "flat" else
              "在下一启用的入场窗口开盘检查，按当前止损估算整笔净损益低于零时平仓。")
    return [f"- 到时平仓期限前，{action}开盘已触发的止盈止损优先。"]


def fvg_failure_notes(rules: SilverBulletRules) -> list[str]:
    if rules.fvg_origin_structure_exit:
        return [
            f"- 首批止盈前，使用 {rules.signal_minutes} 分钟 K 线确认开仓后的支撑或阻力枢轴。"
            "反向 K 线收盘同时穿过仍有效的枢轴与 FVG 前两根 K 线的保护极值时，下一分钟开盘平仓。",
        ]
    if not rules.fvg_failure_closes:
        return []
    minutes = rules.signal_minutes if rules.fvg_failure_on_signal else 1
    boundary = "FVG 前两根 K 线的保护极值" if rules.fvg_failure_at_origin else "入场 FVG 的远端"
    return [
        f"- 入场后连续 {rules.fvg_failure_closes} 根 {minutes} 分钟 K 线收在{boundary}之外，"
        "下一分钟开盘按市价退出。开盘已触发的止盈止损仍优先执行。"
    ]


def sweep_entry_notes(rules: SilverBulletRules) -> list[str]:
    if not rules.sweep_lookback_bars:
        return []
    note = (f"位移前 {rules.sweep_lookback_bars * rules.signal_minutes} 分钟内，"
            "价格须刺穿事前确认的反向流动性。")
    if rules.sweep_reclaim_bars == 1:
        note += "同一根 K 线须收回该价位。"
    else:
        note += (f"最迟于刺穿后第 {rules.sweep_reclaim_bars} 根信号 K 线收回，计入刺穿 K 线。"
                 "位移及 FVG 确认收盘都须守住收回价。")
    if rules.sweep_entry == "sweep-ote":
        return [
            "- 有有效扫荡时，用扫荡至 FVG 确认的高低区间寻找与 FVG 重合的 62%–79% 回撤区。"
            "将 70.5% 向更深回撤取整并限制在重合区内。无重合用 FVG 中点，无有效扫荡用近缘。",
            f"- 判定为有效扫荡时，{note}",
        ]
    if rules.sweep_entry is not None:
        near, midpoint = ("有", "无") if rules.sweep_entry == "sweep-near" else ("无", "有")
        return [f"- {near}有效扫荡时在 FVG 近缘挂单，{midpoint}有效扫荡时在中点挂单。",
                f"- 判定为有效扫荡时，{note}"]
    return [f"- {note}"]


def displacement_body_notes(rules: SilverBulletRules) -> list[str]:
    notes = []
    if rules.minimum_impulse_body_pct:
        notes.append(f"- 位移 K 线实体须达到其开盘前 60 分钟同周期实体中位数的 {rules.minimum_impulse_body_pct}%。")
    if rules.ny_am_max_impulse_body_pct is not None:
        notes.append(f"- 纽约上午入场时，位移 K 线实体最多为其开盘前 60 分钟同周期实体中位数的 "
                     f"{rules.ny_am_max_impulse_body_pct}%。")
    return notes


def morning_range_notes(rules: SilverBulletRules) -> list[str]:
    if rules.ny_pm_morning_range == "opposed":
        return ["- 纽约下午只开与当天 08:30–11:00 完整区间扩张相反的仓位。"
                "扩张要求区间收盘与开盘方向一致，且收盘落在该方向的半区间。"]
    if rules.ny_pm_morning_range == "reclaimed":
        return ["- 纽约下午的位移开始前，价格须越过当天 08:30–11:00 完整区间的对侧边界。"
                "FVG 确认收盘须回到该边界的交易方向一侧。"]
    return []


def legacy_entry_notes(rules: SilverBulletRules) -> list[str]:
    notes = sweep_entry_notes(rules)
    unsplit_target = "第二个目标" if rules.unsplit_uses_second_target else "首个目标"
    if rules.daily_expansion_bias is not None:
        note = "- 按上一根完整纽约日线定方向。收涨且收在日内区间上半部才看多，收跌且收在下半部才看空。"
        if rules.daily_expansion_bias == "hour-and-daily":
            note += "最近 60 分钟的方向须与日线一致。"
        notes.append(note)
    if rules.neutral_day_draw:
        sweep = "还须有逆向扫荡并收回。" if rules.neutral_day_draw == "external-sweep" else ""
        notes.append("- 上一纽约日完整但未形成扩张时，使用窗口开盘已确认且未触及的外部流动性定方向。"
                     "位移须发生在窗口内，流动性价位在信号确认时仍须有效。"
                     "启用分批且该价位比最终目标更靠近入场时，以它作为首个止盈。" + sweep)
        if rules.neutral_day_minimum_gap_bps:
            notes.append(f"- 前日无明确扩张时，FVG 宽度须至少为计划入场价的 {rules.neutral_day_minimum_gap_bps} bps。")
    notes.extend(displacement_body_notes(rules))
    notes.extend(morning_range_notes(rules))
    if rules.midpoint_entry and rules.sweep_entry is None:
        notes.append("- 在 FVG 中点挂限价。半跳取整时，多单向下，空单向上。")
    if rules.minimum_entry_net_r is not None:
        notes.append(
            f"- 预估净收益须至少达到初始净风险的 {rules.minimum_entry_net_r} 倍。"
            f"可分批时按可成交合约张数加权两个目标，不可分批时按{unsplit_target}全仓退出估算。"
        )
    if rules.adjust_first_take_for_entry:
        notes.append("- 为达到入场净收益风险比，可按合约步进减少首批止盈张数，两批仍各自满足最小下单量。")
    if rules.liquidity_ladder:
        notes.append(
            "- 两批初始止盈均来自位移开始前已确认、FVG 形成时仍未触及的流动性。"
            f"首个目标取最近的合格价位，余仓目标取达到基准止损距离 {rules.final_target_r} 倍的最近价位。"
            "首个目标已达到该距离或缺少第二个合格价位时，在首个流动性位全仓退出。"
        )
    if (extension := rules.final_draw_extension_bps) is not None:
        notes.append(
            f"- 若原最终目标至向外 {extension} bps 范围内有合格流动性，用该流动性位作为最终目标。"
            "该流动性须在位移开始前已确认，FVG 完成时仍未触及。"
        )
    if rules.scale_out:
        notes.append(
            f"- 有两个独立目标时，首个流动性目标减仓 {rules.first_take_pct}%，按合约步进向下取整。"
            f"两批均须达到最小下单量，无法拆分时用{unsplit_target}作为全仓初始止盈。"
        )
        if rules.unsplit_uses_second_target:
            notes.append("- 入场限价未成交时，首个目标仍是挂单失效价。")
    return notes


def fvg_stop_notes(rules: SilverBulletRules) -> list[str]:
    if (stop := rules.fvg_stop) is None:
        return []
    source = (f"当 60 分钟基准止损距入场至少 {stop.wide_stop_bps} bps 时，"
              if stop.wide_stop_bps else "所有信号均使用 FVG 结构止损。")
    sweep = "有有效扫荡时，同时纳入从扫荡至位移的 K 线，采用保护侧更外的极值。" if stop.include_sweep else ""
    adaptive = (f"浮动下限等于位移前一小时高低差的 {stop.hour_range_pct}%，"
                f"并限制在距入场 {stop.minimum_bps}–{stop.hour_range_cap_bps} bps。"
                if stop.hour_range_cap_bps is not None else "")
    return [
        "- " + source + f"多单取 FVG 第一、二根 K 线的较低低点，空单取较高高点。{sweep}"
        f"止损留一跳及 {stop.buffer_bps} bps 缓冲，且距入场至少 {stop.minimum_bps} bps。{adaptive}"
    ]


def liquidity_draw_notes(rules: SilverBulletRules) -> list[str]:
    stop = "止损置于 FVG 前两根 K 线结构之外"
    entry = "FVG 中点，半跳取整时多单向下、空单向上" if rules.midpoint_entry else "FVG 近缘"
    if rules.sweep_lookback_bars:
        stop = "止损置于扫荡至位移段的极值之外"
    displacement = (
        "中间位移 K 线须收盘穿过形态开始前已确认的 15 分钟摆动位，第三根收盘须守住突破。"
        if rules.require_structure_break else
        "FVG 中间位移 K 线须从窗口内开始，止盈流动性须在位移开始前已确认，且至 FVG 确认仍未触及。"
        "按目标优先级查找满足计划净 1R 的价位。"
    )
    if rules.local_mss:
        displacement += (
            "使用信号周期枢轴，左右各两根 K 线确认。FVG 中间 K 线须首次收盘突破已确认的枢轴，"
            "第三根收盘须守住突破。"
        )
        if rules.sweep_lookback_bars:
            displacement += "结构枢轴须在扫荡开始前已确认。"
    draw_notes = []
    if rules.equal_draw:
        selection = "优先选择相对等高／等低，普通流动性目标可作备选" if rules.equal_draw == "prefer" else "仅选择相对等高／等低"
        draw_notes.append(
            f"- {selection}。用同侧相邻的已确认 15 分钟摆动构成价格簇，价差最多为较低价格的 3 bps。"
            "第二次摆动须落在首个极值的内侧或同价。以首个极值为目标，"
            "整组须在位移开盘或反转 FVG 回踩开盘时已确认，且确认后未经触及。距首个枢轴 24 小时到期。"
        )
    if rules.draw_mode != "any":
        draw_notes.append("- 外部目标限于此前已确认的日线、周线和已结束时段的高低点。")
    if rules.draw_mode == "window-external":
        draw_notes.append(
            "- 窗口开盘时锁定距离至少达到最小空间要求的最近外部目标。"
            "两侧等距则等待下一窗口。方向由锁定目标决定，目标触及或到期后本窗口停止新入场。"
        )
    if rules.smt_mode is not None:
        decision = "必须有同向 SMT" if rules.smt_mode == "required" else "有反向 SMT 时跳过入场"
        draw_notes.append(
            f"- 使用 OKX BTC/ETH 已收盘的 15 分钟行情判断 SMT。BTC 刺穿并收回已确认摆动位，"
            f"ETH 尚未刺穿同时间枢轴 K 线的对应极值。位移前 {SMT_VALID_FOR // MINUTE} 分钟内{decision}。"
        )
    if rules.opening_range_mode == "ny-am-breakout":
        draw_notes.append("- 纽约上午使用 09:30–10:00 区间。位移与确认 K 线均须收在同向边界之外，"
                          "且 10:00 至确认期间未刺穿反向边界。")
    if rules.opening_range_mode == "avoid-two-sided":
        draw_notes.append("- 以各入场窗口开始前 30 分钟为参考区间。若确认 K 线收在同向边界之外，"
                          "且窗口内已刺穿反向边界，则跳过入场。")
    return [
        entry_windows_note(rules) +
        f"使用 {rules.signal_minutes} 分钟信号。",
        *([f"- {displacement}限价在{entry}，{stop}，初始止盈选自合格且尚未触及的流动性。"]
          if rules.inversion_mode != "only" else []),
        *(["- 反转 FVG 的形成、收穿和首次有效反向回踩须在同一窗口。首次回踩收回反转方向近缘后，"
           f"在{entry}挂限价等下一次回踩，止损在远缘外一跳，止盈为回踩前已知且仍有效的最近净 1R 流动性。"
           + ("同一信号柱优先使用反转 FVG。" if rules.inversion_mode == "with-fvg" else "")]
          if rules.inversion_mode is not None else []),
        *(["- 上一个完整纽约交易日收涨且收在日内区间上半部时只看多，"
           "收跌且收在下半部时只看空。日线方向须在位移前已确认。"] if rules.align_prior_day else []),
        *(["- 入场限价须在上一完整纽约日线内。多单须低于区间中点，空单须高于区间中点。"
           "区间须在位移前已收盘。"] if rules.prior_day_dealing_range else []),
        *structural_exit_notes(rules),
        *fvg_failure_notes(rules),
        *([f"- FVG 高低价差须至少为计划入场价的 {rules.minimum_gap_bps} bps。"]
          if rules.minimum_gap_bps else []),
        *displacement_body_notes(rules),
        *morning_range_notes(rules),
        *sweep_entry_notes(rules),
        *draw_notes,
        f"- {rules.minimum_stop_bps} bps 最小止损、从形态保护极值到流动性目标的 {rules.minimum_draw_bps} bps 最小空间、"
        "1R 净收益门槛是 BTC 回放参数。未成交挂单到期撤销，当天纽约 16:00 到时平仓。",
        entry_cap_note(rules),
    ]


def write_silver_bullet_report(path: Path, results: dict, windows: dict, initial: Decimal,
                               rules: SilverBulletRules, profile: str) -> None:
    windows = {**windows, "higher_fees": ("全区间 · 费用压力", *windows["full"][1:])}
    bias = ("用上一根完整纽约日线的收盘价相对开盘价定方向。"
            if rules.align_prior_day else "以 02:00、08:30、13:30 的开盘价为对应窗口的方向参考。")
    if rules.align_recent_hour:
        bias = "用截至信号确认时最近 60 分钟的首根开盘价和末根收盘价定方向。"
    stop_notes = fvg_stop_notes(rules)
    target_reference = "止损距离"
    if rules.fvg_stop is not None:
        adjusted = results["full"]["adjusted_stops"]
        stop_notes.append(
            f"- 全区间有 {adjusted:,} 笔成交采用 FVG 结构止损，风险预算按实际止损计算。"
        )
        target_reference = "调整前的 60 分钟保护距离"
    take_profit = f"- 最终止盈距入场 {rules.final_target_r} 倍{target_reference}。"
    if not rules.scale_out:
        take_profit += "流动性用于确认方向上的价格空间，最终目标全仓退出。"
    holding = ("持仓最迟于纽约次日 16:00 平仓。" if rules.hold_minutes is None
               else f"到 FVG 确认后 {rules.hold_minutes // 60} 小时仍有持仓时，按市价平仓。")
    monthly_risk = []
    if (trigger := rules.monthly_profit_trigger) is not None:
        monthly_risk.append(
            f"- 当平仓权益相对月初权益的收益达到 {trigger:.2%}，将当月平仓收益峰值的 "
            f"{rules.monthly_retained_gain:.0%} 作为利润保留线。后续每笔的风险预算再受限于"
            f"平仓权益超出保留线的 {rules.monthly_buffer_risk:.0%}。每个 UTC 月重置，"
            "价格跳过止损时实际损失仍可能超出预算。"
        )
    entry_exit_notes = liquidity_draw_notes(rules) if rules.liquidity_draw else [
        entry_windows_note(rules) + "到期撤销挂单，同时最多一笔持仓。",
        "- " + (bias if rules.daily_expansion_bias is None else "")
        + f"用已收盘 {rules.signal_minutes} 分钟 K 线确认同向位移与三根 K 线的 FVG。"
        + ("" if rules.midpoint_entry else "在缺口近缘挂限价。"),
        *legacy_entry_notes(rules),
        f"- 流动性取尚未触及的近 20 个纽约日高低、上周高低、隔夜亚洲／伦敦／纽约上午时段高低，"
        f"以及确认后的 15 分钟摆动。合格目标距入场至少 {rules.minimum_draw_bps} bps。"
        f"基准止损在过去 60 分钟极值以外一跳，且距入场至少 {rules.minimum_stop_bps} bps。",
        *stop_notes,
        *([] if rules.liquidity_ladder else [take_profit]),
        *structural_exit_notes(rules),
        *fvg_failure_notes(rules),
        *(["- 每过一个 UTC 日获得一次开仓额度，第一天即有额度，未用额度可累计，已成交才扣额度。"]
          if rules.accrue_daily_quota else []),
        entry_cap_note(rules) + "日均以全部 UTC 日历日为分母。",
        *(overnight_notes(rules) or ["- " + holding]),
    ]
    lines = [
        "# ICT Silver Bullet 回测 · BTC-USDT-SWAP", "",
        f"规则版本为 `{profile}`。以 ICT 原课的限时入场、方向判断、FVG 和流动性为依据。", "",
        *entry_exit_notes,
        *order_lifetime_notes(rules),
        *next_window_notes(rules),
        "- 回测分段结束时用最后一分钟收盘价计滑点平仓。",
        *monthly_risk,
        f"- 各窗口以 {initial:,.2f} USDT 独立空仓起算，每笔风险预算上限 {RISK_FRACTION:.2%}，"
        "使用现金及最小下单步进约束。基线挂单费率 2 bps、吃单 5 bps，"
        "止损和到时退出滑点 2 bps，计入 OKX 已实现历史资金费。费用压力用挂单 4 bps、吃单 8 bps。",
        "- 日期按 UTC，右端日期不含。前后两段均用于历史研究。", "",
        "| 窗口 | 日历日 | 挂单 | 开仓 | 日均开仓 | 有开仓的日数 | 胜率 | 净盈亏 USDT | 净收益率 | 最大回撤 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, (title, begin, end) in windows.items():
        stats = results[name]
        win = "—" if stats["win_rate"] is None else f'{stats["win_rate"]:.1%}'
        lines.append(
            f'| {title} · {date_text(begin)} 至 {date_text(end)} | {stats["calendar_days"]} '
            f'| {stats["orders"]} | {stats["fills"]} | {stats["average_daily_openings"]:.4f} '
            f'| {stats["days_with_openings"]} | {win} | {stats["net_pnl_usdt"]:+.2f} '
            f'| {stats["net_return"]:+.3%} | {stats["max_minute_close_drawdown"]:.3%} |'
        )
    base = results["full"]
    targets = base["monthly_targets"]
    months = base["monthly_equity"]
    complete = [month for month in months if month["full_month"]]
    rates = [month["net_return"] for month in complete if month["net_return"] is not None]
    positive = sum(month["net_pnl_usdt"] is not None and month["net_pnl_usdt"] > 0 for month in complete)
    stress_positive = sum(month["full_month"] and month["net_pnl_usdt"] is not None and month["net_pnl_usdt"] > 0
                          for month in results["higher_fees"]["monthly_equity"])
    lines += [
        "", "## 月度净收益", "",
        f"基线费用下有 {positive} / {len(complete)} 个完整 UTC 日历月净收益为正，"
        f"费用压力下为 {stress_positive} / {len(complete)}。"
        "按连续回放的月初、月末权益差计算，跨月持仓按月末最后一分钟收盘估值。"
        "首尾不足整月的记录单列。缺失分钟线或边界权益的月份显示为 —。", "",
        f'至少 {targets["minimum_openings"]} 次开仓的完整月有 {targets["months_meeting_openings"]} 个，'
        f'净收益至少 {targets["minimum_net_return"]:.0%} 的完整月有 {targets["months_meeting_net_return"]} 个，'
        f'不低于 {targets["floor_net_return"]:.0%} 下限的完整月有 {targets["months_meeting_floor"]} 个，'
        f'同时达到开仓与 {targets["minimum_net_return"]:.0%} 的完整月有 {targets["months_meeting_both"]} 个。'
        f'平均月收益目标（≥{targets["minimum_net_return"]:.0%}）{"已达成" if targets["average_target_met"] else "未达成"}，'
        f'逐月下限目标（≥{targets["floor_net_return"]:.0%}）{"已达成" if targets["floor_target_met"] else "未达成"}。', "",
    ]
    if rates:
        lines += [f"有完整数据的月份中，月净收益率平均 {mean(rates):+.3%}，"
                  f"中位数 {median(rates):+.3%}，最低 {min(rates):+.3%}。", ""]
    lines += [
        "| UTC 月份 | 范围 | 开仓 | 月初权益 | 月末权益 | 净盈亏 USDT | 净收益率 |",
        "| --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ]
    for month in months:
        status = "完整" if month["full_month"] else "部分"
        opening = month["opening_equity_usdt"]
        closing = month["closing_equity_usdt"]
        net = month["net_pnl_usdt"]
        percent = month["net_return"]
        opening_text = "—" if opening is None else f"{opening:,.2f}"
        closing_text = "—" if closing is None else f"{closing:,.2f}"
        net_text = "—" if net is None else f"{net:+,.2f}"
        return_text = "—" if percent is None else f"{percent:+.3%}"
        lines.append(f'| {month["month"]} | {status} | {month["openings"]} | {opening_text} '
                     f'| {closing_text} | {net_text} | {return_text} |')
    lines += [
        "", "## 数据完整性", "",
        f'- 全区间缺失 {base["missing_minutes"]:,} 根分钟线，'
        f'开仓后未结算 {base["fills"] - base["closed_trades"]:,} 笔。',
        "- 逐笔成交及流动性来源见同目录下的交易和事件 JSONL。", "",
        "## 原课程", "",
        "- [2023 ICT Mentorship · Silver Bullet](https://www.youtube.com/watch?v=tRq1hyGGtl4)",
        "- [2022 ICT Mentorship 第 6 集 · FVG 保护位](https://www.youtube.com/watch?v=Bkt8B3kLATQ&t=2166s)",
        "- [2022 ICT Mentorship 第 7 集 · 日线方向](https://www.youtube.com/watch?v=G8-z91acgG4&t=375s)", "",
    ]
    path.write_text("\n".join(lines))


def write_cross_report(path: Path, results: dict, margin: CrossMarginSizing, profile: str, *,
                       silver_rules: SilverBulletRules | None = None, capacity: dict | None = None,
                       fixed_months: dict | None = None, fixed_months_higher_fees: dict | None = None) -> None:
    risk_limit = (f"计划止损净风险同时受权益的 {margin.risk_fraction:.2%} 上限约束。"
                  if margin.risk_fraction is not None else "")
    lines = [
        "# ICT 全仓杠杆回测 · BTC-USDT-SWAP", "",
        f"策略为 `{profile}`。每笔根据可用权益、{margin.leverage} 倍名义杠杆和"
        f"预留的开平仓手续费计算仓位上限。{risk_limit}"
        f"按合约步进向下取整，超过 {margin.max_contracts:,} 张的订单拒绝。",
        "基线挂单／吃单费率为 2／5 bps，费用压力为 4／8 bps，止损与到时退出滑点基线为 2 bps。"
        "计入快照内的历史资金费。仓位档位固定为输入快照。",
        "各窗口独立起算，窗口内连续复利，月末按最后一分钟收盘权益估值，窗口最终平仓。"
        "日期按 UTC，结束日不含。已复盘的历史后段用于复测。",
        "",
    ]
    costs = next(iter(results.values()))["costs"]
    if (entry_through := costs.get("entry_through_ticks")) is not None:
        lines += [f"限价开仓要求穿过 {entry_through} 跳，限价止盈要求穿过 {costs['limit_through_ticks']} 跳。", ""]
    if profile.startswith("silver-bullet/"):
        assert silver_rules is not None
        if silver_rules.post_only_entry:
            lines += ["- 开仓按 Post Only 模拟。生效分钟的开盘成交价严格穿过新限价时撤单。", ""]
        if silver_rules.lock_monthly_targets:
            lines += [f"- UTC 月内开仓达到 {MIN_MONTHLY_OPENINGS} 次且空仓时的净收益达到 "
                      f"{MIN_MONTHLY_NET_RETURN:.0%}，暂停新挂单直至下个月。", ""]
        if silver_rules.liquidity_draw:
            lines += [*liquidity_draw_notes(silver_rules), ""]
        else:
            lines += [entry_windows_note(silver_rules), *legacy_entry_notes(silver_rules), *fvg_stop_notes(silver_rules),
                      *structural_exit_notes(silver_rules), *fvg_failure_notes(silver_rules), ""]
        if notes := order_lifetime_notes(silver_rules):
            lines += [*notes, ""]
        if notes := overnight_notes(silver_rules):
            lines += [*notes, ""]
        if notes := next_window_notes(silver_rules):
            lines += [*notes, ""]
        if not silver_rules.liquidity_draw:
            lines += [entry_cap_note(silver_rules), ""]
    elif profile.startswith("mentorship-2022/"):
        lines += ["原目标触及或发生反向结构扫荡回收时，于 2 分钟 K 线确认后撤销挂单。", ""]
        if profile == "mentorship-2022/daily-partial":
            lines += [DAILY_PARTIAL_NOTE, ""]
        elif profile == "mentorship-2022/daily-midpoint":
            lines += [DAILY_MIDPOINT_NOTE, ""]
        elif profile == "mentorship-2022/daily-swing":
            lines += ["仅已确认的 15 分钟摆动位扫荡可触发入场形态。", ""]
        elif profile == "mentorship-2022/daily-displacement":
            lines += [DAILY_DISPLACEMENT_NOTE, ""]
        configured_rules = results["full"]["rules"]
        protect = configured_rules["protect_entry_at_gross_r"]
        if protect is not None:
            lines += [f"1 分钟收盘达到 {protect}R 后，从下一根 K 线起使用覆盖估算手续费与滑点的保护止损。", ""]
        if (minimum_net_r := configured_rules["minimum_net_r"]) is not None:
            lines += [f"挂单前要求估算净收益／净风险至少为 {minimum_net_r}，计入手续费、止损滑点和资金费预算。", ""]
    if capacity is not None:
        lines += ["## 连续复利容量", ""]
        by_month = {row["month"]: row for row in capacity["months"]}
        if (month := capacity.get("first_entry_infeasible_month")) is not None:
            bound = by_month[month]
            lines += [
                f"从月初空仓继续复利至 {month}，此前各月均达到目标所需的月初权益至少为 "
                f"{bound['required_opening_equity_usdt']:,.2f} USDT。"
                f"即使用当月最高价计算仓位，全额下第一笔新仓也要求权益低于 "
                f"{bound['optimistic_first_entry_equity_limit_usdt']:,.2f} USDT。", "",
            ]
        if (month := capacity["first_infeasible_month"]) is not None:
            bound = by_month[month]
            lines += [
                f"若每个完整月有开仓且净收益至少 {capacity['target_monthly_net_return']:.0%}，"
                f"{month} 月末所需权益至少为 {bound['required_closing_equity_usdt']:,.2f} USDT。"
                f"按固定仓位档位、单持仓和全权益下单，该月的乐观上界为 "
                f"{bound['optimistic_closing_equity_limit_usdt']:,.2f} USDT。",
                "上界把最后一笔新仓前可能拥有的最高权益、持仓期限内最大的顺向价差和整月可能的资金费收入相加。",
            ]
        if (initial_limit := capacity.get("optimistic_initial_equity_limit_usdt")) is not None:
            lines += [
                f"按 {capacity['max_holding_minutes']:,} 分钟的保守持仓期限计算，"
                f"完成所列月份连续复利的起始权益上界为 {initial_limit:,.2f} USDT，"
                f"约束最紧的月份为 {capacity['initial_equity_limiting_month']}。", "",
            ]
        lines += [
            "逐月金额见 summary.json 的 monthly_capacity。", "",
        ]
    lines += [
        f"| 窗口 | 开仓 | {MONTHLY_RETURN_COLUMNS} | 累计净收益 | 最大回撤 | 强平核验 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ]
    audit_status = {"verified": "通过", "indeterminate": "未能确认", "not_run": "未核验"}
    for name, stats in results.items():
        status = stats["liquidation_audit"]["status"]
        lines.append(
            f'| {name} | {stats["fills"]} | {monthly_return_cells(stats)} '
            f'| {stats["net_return"]:+.2%} | {stats["max_minute_close_drawdown"]:.2%} | {audit_status[status]} |'
        )
    lines += [
        "", "强平核验用持仓重叠的 OKX 4 小时标记价高低点覆盖全部可能价格。"
        "若所有价格下权益都高于维持保证金与强平吃单费之和，则该段通过。"
        "未通过核验的收益及达标月统计使用未模拟强平的回放值。", "", "## 逐月净收益", "",
    ]
    if fixed_months is not None:
        lines += ["### 每月独立本金诊断", "",
                  "每个完整 UTC 月以同一笔初始本金独立回放，月前行情仅预热指标。主验收仍使用连续复利。", "",
                  f"| 口径 | {MONTHLY_RETURN_COLUMNS} |",
                  "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                  f"| 独立本金，基准费用 | {monthly_return_cells(fixed_months)} |"]
        if fixed_months_higher_fees is not None:
            lines.append(f"| 独立本金，高费用 | {monthly_return_cells(fixed_months_higher_fees)} |")
        lines += ["", "逐月数据及保证金核验见 summary.json 的 fixed_equity_months。"]
        if fixed_months_higher_fees is not None:
            lines.append("高费用对应 fixed_equity_months_higher_fees。")
        lines.append("")
    for name, stats in results.items():
        counts = stats["event_counts"]
        audit = stats["liquidation_audit"]
        lines += [
            f"### {name} · {date_text(stats['start_ms'])} 至 {date_text(stats['end_exclusive_ms'])}", "",
            f'缺失分钟线 {stats["missing_minutes"]:,} 根。'
            f'未结算 {stats["fills"] - stats["closed_trades"]:,} 笔。'
            f'超仓位档位拒单 {counts.get("fvg.leverage_tier_limit", 0):,} 笔。', "",
        ]
        if audit["status"] != "not_run":
            surplus = audit["min_equity_surplus_share_of_notional"]
            bound = "—" if surplus is None else f"{surplus:.3%}"
            lines += [
                f'最小保证金余量下界为名义仓位的 {bound}，'
                f'待细查逐分钟标记价的信号 {len(audit["possible_liquidation_signal_ms"]):,} 个，'
                f'缺失的持仓相关标记价 K 线 {len(audit["missing_mark_candle_open_ms"]):,} 根。', "",
            ]
        lines += [
            "| 月份 | 范围 | 开仓 | 月初权益 | 月末权益 | 净收益率 |",
            "| --- | --- | ---: | ---: | ---: | ---: |",
        ]
        for month in stats["monthly_equity"]:
            status = "完整" if month["full_month"] else "部分"
            opening, closing, rate = (month[key] for key in
                                      ("opening_equity_usdt", "closing_equity_usdt", "net_return"))
            opening_text = f"{opening:,.2f}" if opening is not None else "—"
            closing_text = f"{closing:,.2f}" if closing is not None else "—"
            rate_text = f"{rate:+.2%}" if rate is not None else "—"
            lines.append(f'| {month["month"]} | {status} | {month["openings"]} '
                         f'| {opening_text} | {closing_text} | {rate_text} |')
        lines.append("")
    lines += [
        "[ICT Silver Bullet 原课](https://www.youtube.com/watch?v=tRq1hyGGtl4) · "
        "[ICT 2022 Mentorship 第 6 集](https://www.youtube.com/watch?v=Bkt8B3kLATQ) · "
        "[OKX 仓位档位](https://www.okx.com/docs-v5/en/#public-data-rest-api-get-position-tiers) · "
        "[OKX 阶梯维持保证金](https://www.okx.com/help/v-tiered-maintenance-margin-ratio-rules)", "",
    ]
    path.write_text("\n".join(lines))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--split", required=True, type=utc_day,
                        help="First day of the later evaluation window (UTC)")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--initial-equity", type=Decimal, default=Decimal(10_000))
    parser.add_argument("--maker-bps", type=Decimal, help="Override the baseline maker fee (bps)")
    parser.add_argument("--taker-bps", type=Decimal, help="Override the baseline taker fee (bps)")
    parser.add_argument("--entry-through-ticks", type=int,
                        help="Override entry limit trade-through ticks while preserving the target fill rule")
    parser.add_argument("--cross-leverage", type=Decimal, help="Use all available equity at this cross leverage")
    parser.add_argument("--position-tiers", type=Path, help="Saved OKX cross position tier response or data list")
    parser.add_argument("--mark-4h", type=Path, help="Saved confirmed OKX 4H mark-price OHLC for liquidation audit")
    parser.add_argument("--cross-risk-fraction", type=Decimal,
                        help="Cap estimated stop risk to this fraction of equity when using cross margin")
    parser.add_argument("--fixed-equity-months", action="store_true",
                        help="Also replay each complete UTC month from the same initial equity at baseline costs")
    parser.add_argument("--fixed-equity-months-higher-fees", action="store_true",
                        help="Also run the independent-month diagnostic with 4/8 bps maker/taker fees")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--liquidity-matrix", action="store_true", help="Compare sweep and target sources")
    mode.add_argument("--mentorship-2022", action="store_true", help="Replay the ICT 2022 BTC adaptation")
    mode.add_argument("--silver-bullet", action="store_true", help="Replay the ICT Silver Bullet BTC adaptation")
    parser.add_argument("--silver-bullet-profile", choices=SILVER_BULLET_PROFILES,
                        default=DEFAULT_SILVER_BULLET_PROFILE,
                        help=f"Silver Bullet rule profile (default: {DEFAULT_SILVER_BULLET_PROFILE})")
    parser.add_argument("--silver-bullet-structural-exits", action="store_true",
                        help="Update stop and target from confirmed post-entry swings")
    parser.add_argument("--silver-bullet-lock-monthly-targets", action="store_true",
                        help="Suspend new orders until the next UTC month once flat with 15 fills and a 30% net return")
    parser.add_argument("--silver-bullet-disable-calendar-quota", action="store_true",
                        help="Allow legacy Silver Bullet profiles to use the per-day limit without accumulating a trade per day")
    parser.add_argument("--silver-bullet-entry-windows", choices=ENTRY_WINDOW_NAMES, nargs="+",
                        help="Limit entries to the selected New York-time Silver Bullet windows")
    parser.add_argument("--silver-bullet-weekdays-only", action="store_true",
                        help="Permit new orders only Monday through Friday in New York time")
    parser.add_argument("--silver-bullet-daily-cap", type=int,
                        help="Maximum filled entries in one UTC day")
    parser.add_argument("--silver-bullet-max-entries-per-window", type=int,
                        help="Allow the selected number of fills per window using fresh FVGs after each close")
    parser.add_argument("--silver-bullet-order-ttl-minutes", type=int,
                        help="Cancel an unfilled Silver Bullet limit this many minutes after signal confirmation")
    parser.add_argument("--silver-bullet-overnight", choices=("flat", "protected"),
                        help="Flatten at the New York close or carry only positions whose effective stop protects net PnL")
    parser.add_argument("--silver-bullet-next-window-exit", choices=("flat", "protected"),
                        help="At the next enabled session, flatten or carry only positions protected at net breakeven")
    parser.add_argument("--silver-bullet-exit-structure-minutes", type=int, choices=EXIT_STRUCTURE_MINUTES,
                        help="Candle duration for structural exit swing and break confirmation (default: 3)")
    parser.add_argument("--silver-bullet-confirmed-structure-stop", action="store_true",
                        help="With structural exits, require a directional close beyond the preceding swing before moving a stop")
    parser.add_argument("--silver-bullet-seed-stop-reference", action="store_true",
                        help="Use a recently confirmed unbroken pre-entry pivot as the initial stop-break reference")
    parser.add_argument("--silver-bullet-stop-break-during-confirmation", nargs="?", const="held",
                        choices=("held", "protected"),
                        help="Count a first right-side break that holds through confirmation, optionally requiring net protection")
    parser.add_argument("--silver-bullet-protect-stop-before-target-move", action="store_true",
                        help="Shorten structural targets only when the current stop protects estimated whole-trade net PnL")
    parser.add_argument("--silver-bullet-target-current-risk", action="store_true",
                        help="Measure a new structural target against whole-trade net downside at the current stop")
    parser.add_argument("--silver-bullet-target-min-initial-r", type=Decimal,
                        help="Require the new structural target to earn at least this multiple of initial net risk")
    parser.add_argument("--silver-bullet-fvg-failure-closes", type=int, choices=(1, 2),
                        help="Exit at the next open after this many consecutive closes beyond the entry FVG")
    parser.add_argument("--silver-bullet-fvg-failure-on-signal", action="store_true",
                        help="Use fully post-entry signal candles for FVG failure, instead of minute closes")
    parser.add_argument("--silver-bullet-fvg-failure-at-origin", action="store_true",
                        help="Use the protective extreme of the first two FVG candles as the failure boundary")
    parser.add_argument("--silver-bullet-fvg-origin-structure-exit", action="store_true",
                        help="Exit before the first partial when an adverse signal candle breaks the FVG origin and a confirmed swing")
    parser.add_argument("--silver-bullet-min-gap-bps", type=int,
                        help="Require the FVG width to be at least this many basis points of the planned entry")
    parser.add_argument("--silver-bullet-min-impulse-body-pct", type=int,
                        help="Require the displacement body to be at least this percent of the prior hour's median body")
    parser.add_argument("--silver-bullet-ny-am-max-impulse-body-pct", type=int,
                        help="Limit New York morning displacement bodies to this percent of their prior-hour median")
    parser.add_argument("--silver-bullet-ny-pm-morning-range", choices=("opposed", "reclaimed"),
                        help="Gate afternoon FVGs on opposing morning expansion or a reclaimed morning range edge")
    parser.add_argument("--silver-bullet-equal-draw", choices=("prefer", "only"),
                        help="Prefer or require confirmed relative equal highs or lows as the liquidity target")
    parser.add_argument("--silver-bullet-fvg-entry", choices=("near-edge", "midpoint"),
                        help="Override the profile's FVG limit entry price")
    parser.add_argument("--silver-bullet-expansion-bias", choices=("daily", "hour-and-daily"),
                        help="Use prior New York daily expansion alone or to confirm the legacy hourly direction")
    parser.add_argument("--silver-bullet-neutral-day-draw", choices=("external", "external-sweep"),
                        help="Use the window-open external draw when the completed New York day has no expansion")
    parser.add_argument("--silver-bullet-neutral-day-min-gap-bps", type=int,
                        help="Minimum FVG width versus limit price only for entries using the neutral day draw")
    parser.add_argument("--silver-bullet-signal-minutes", type=int, choices=(1, 3, 5),
                        help="Override the signal candle duration for the legacy daily expansion comparison")
    parser.add_argument("--silver-bullet-sweep-lookback-bars", type=int,
                        help="Look back this many pre-displacement signal candles for a sweep of known opposing liquidity")
    parser.add_argument("--silver-bullet-sweep-reclaim-bars", type=int,
                        help="Allow a reclaimed close within this many signal candles, including the sweep candle")
    parser.add_argument("--silver-bullet-sweep-entry", choices=("sweep-near", "sweep-midpoint", "sweep-ote"),
                        help="Select an FVG entry by confirmed sweep and optionally by overlap with OTE retracement")
    parser.add_argument("--silver-bullet-min-net-r", type=Decimal,
                        help="Require estimated net reward to risk, weighted by executable scale-out quantities")
    parser.add_argument("--silver-bullet-adaptive-first-take", action="store_true",
                        help="Reduce the first take by whole lots to satisfy the configured entry net R")
    parser.add_argument("--silver-bullet-liquidity-ladder", action="store_true",
                        help="Choose both initial exit levels from untouched liquidity confirmed before displacement")
    parser.add_argument("--silver-bullet-final-draw-extension-bps", type=int, metavar="BPS",
                        help="Use pre-displacement liquidity within this distance beyond the original final target")
    parser.add_argument("--silver-bullet-first-take-pct", type=int, metavar="PCT",
                        help="Percentage of contracts to close at the first target when scale-out is possible (1–99)")
    parser.add_argument("--silver-bullet-unsplit-second-target", action="store_true",
                        help="Use the second target for the whole position if the requested split cannot be placed")
    parser.add_argument("--silver-bullet-draw-sources", nargs="+",
                        choices=sorted(KNOWN_DRAW_SOURCES),
                        help="Restrict initial liquidity targets to these confirmed pool sources")
    parser.add_argument("--silver-bullet-protect-entry-at-net-r", type=Decimal,
                        help="Move the stop to the fee-adjusted entry once a close reaches this multiple of the initial risk")
    parser.add_argument("--silver-bullet-monthly-loss-cut", type=Decimal,
                        help="De-leverage the remaining orders of a UTC month once closed equity falls this fraction below the month's opening equity")
    parser.add_argument("--silver-bullet-monthly-cut-leverage", type=Decimal,
                        help="Cross leverage used after the monthly loss cut (default 1)")
    parser.add_argument("--silver-bullet-monthly-win-trigger", type=Decimal,
                        help="Re-leverage the remaining orders of a UTC month once closed equity rises this fraction above the month's opening equity")
    parser.add_argument("--silver-bullet-monthly-win-leverage", type=Decimal,
                        help="Cross leverage used after the monthly win trigger")
    parser.add_argument("--silver-bullet-monthly-halt", action="store_true",
                        help="Stop opening new orders for the rest of the UTC month once the monthly loss cut triggers")
    parser.add_argument("--silver-bullet-monthly-lock-trigger", type=Decimal,
                        help="Lock the remaining orders of a UTC month once closed equity rises this fraction above the month's opening equity (default: the 30%% average target line)")
    parser.add_argument("--silver-bullet-monthly-lock-min-openings", type=int,
                        help="Minimum month-to-date openings before the monthly lock may engage (default 30)")
    parser.add_argument("--silver-bullet-monthly-giveback", type=Decimal,
                        help="De-leverage the remaining orders of a UTC month once closed PnL falls this fraction below its month-to-date peak, after the peak passed the win trigger")
    parser.add_argument("--silver-bullet-equity-dd-cut", type=Decimal,
                        help="De-leverage all new orders to the cut leverage once closed equity falls this fraction below its all-time peak (spans months)")
    parser.add_argument("--silver-bullet-equity-dd-rearm", type=Decimal,
                        help="Release the account drawdown cut once closed equity recovers to this fraction of its all-time peak (default 0.8)")
    parser.add_argument("--silver-bullet-monthly-win-loss-rearm", action="store_true",
                        help="After a win-leverage trade closes at a net loss, stop re-levering for the rest of the UTC month (re-arms next month)")
    parser.add_argument("--silver-bullet-monthly-win-rearm-on-high", action="store_true",
                        help="With the win-loss rearm, restore the win tier as soon as month-to-date PnL makes a new high at base leverage")
    parser.add_argument("--silver-bullet-monthly-profit-trigger", type=Decimal,
                        help="Activate the monthly profit retention risk budget once month-to-date PnL passes this fraction of the opening equity")
    parser.add_argument("--silver-bullet-monthly-retained-gain", type=Decimal,
                        help="Fraction of the month-to-date PnL peak protected from new risk by the retention budget")
    parser.add_argument("--silver-bullet-monthly-buffer-risk", type=Decimal,
                        help="Fraction of the retention buffer usable as the risk budget for new orders")
    parser.add_argument("--silver-bullet-fvg-stop-switch-bps", type=int,
                        help="Switch from the hourly stop to the FVG stop at this baseline distance, or always with 0")
    parser.add_argument("--silver-bullet-fvg-stop-min-bps", type=int,
                        help="Set the minimum initial protection distance when the FVG stop is selected")
    parser.add_argument("--silver-bullet-fvg-stop-hour-range", type=int, nargs=2, metavar=("PCT", "CAP_BPS"),
                        help="Use this percent of the pre-displacement hourly range as the FVG stop floor, capped in bps")
    parser.add_argument("--silver-bullet-fvg-stop-include-sweep", action="store_true",
                        help="Include the confirmed sweep-to-displacement extreme in the protective FVG stop")
    parser.add_argument("--smt-reference", type=Path, help="Confirmed OKX ETH-USDT-SWAP 15-minute snapshot")
    parser.add_argument("--mentorship-profile", type=MentorshipProfile,
                        choices=list(MentorshipProfile), default=DEFAULT_MENTORSHIP_PROFILE,
                        metavar="{" + ",".join(profile.value for profile in MentorshipProfile) + "}",
                        help=f"ICT 2022 profile (default: {DEFAULT_MENTORSHIP_PROFILE.value})")
    parser.add_argument("--mentorship-protect-r", type=Decimal,
                        help="Move the stop to fee-adjusted entry after a confirmed bar reaches this gross R")
    parser.add_argument("--mentorship-min-net-r", type=Decimal,
                        help="Require at least this estimated net reward-to-risk ratio for a Mentorship order")
    args = parser.parse_args()
    silver_rules = SILVER_BULLET_PROFILES[args.silver_bullet_profile]
    if args.silver_bullet_profile in (STRUCTURAL_STOP_10X_PROFILE, ICT_TIDE_PROFILE,
                                     ICT_TIDE_PLUS_PROFILE, MANFAN_PROFILE,
                                     NEON_STAR_PROFILE, NEON_STAR_GUARDED_PROFILE):
        if not args.silver_bullet or args.position_tiers is None:
            parser.error(f"{args.silver_bullet_profile} requires --silver-bullet and --position-tiers")
        leverage = args.cross_leverage
        if args.cross_risk_fraction is not None or (
            leverage is not None and (not leverage.is_finite() or leverage < 1)
        ):
            parser.error(
                f"{args.silver_bullet_profile} uses full available equity at a fixed cross leverage"
                f" (default {STRUCTURAL_STOP_10X_LEVERAGE}x, override with --cross-leverage)"
            )
        if leverage is None:
            args.cross_leverage = STRUCTURAL_STOP_10X_LEVERAGE
    uses_smt = args.silver_bullet and silver_rules.smt_mode is not None
    if uses_smt != (args.smt_reference is not None):
        parser.error("--smt-reference is required by, and applies only to, Silver Bullet SMT profiles")
    if args.silver_bullet_disable_calendar_quota:
        if not args.silver_bullet or silver_rules.liquidity_draw:
            parser.error("--silver-bullet-disable-calendar-quota requires a legacy Silver Bullet profile")
        silver_rules = replace(silver_rules, accrue_daily_quota=False)
    if args.silver_bullet_lock_monthly_targets:
        if not args.silver_bullet:
            parser.error("--silver-bullet-lock-monthly-targets requires --silver-bullet")
        silver_rules = replace(silver_rules, lock_monthly_targets=True)
    if args.silver_bullet_entry_windows or args.silver_bullet_weekdays_only:
        if not args.silver_bullet:
            parser.error("Entry window and weekday filters require --silver-bullet")
        windows = tuple(args.silver_bullet_entry_windows or silver_rules.entry_windows)
        if len(set(windows)) != len(windows):
            parser.error("--silver-bullet-entry-windows requires distinct windows")
        silver_rules = replace(silver_rules, entry_windows=windows,
                               weekdays_only=args.silver_bullet_weekdays_only or silver_rules.weekdays_only)
    daily_cap, window_cap = args.silver_bullet_daily_cap, args.silver_bullet_max_entries_per_window
    if daily_cap is not None or window_cap is not None:
        if not args.silver_bullet:
            parser.error("Daily and window caps require --silver-bullet")
        try:
            silver_rules = replace(
                silver_rules, daily_cap=silver_rules.daily_cap if daily_cap is None else daily_cap,
                max_entries_per_window=silver_rules.max_entries_per_window if window_cap is None else window_cap,
            )
        except ValueError as error:
            parser.error(str(error))
    if (ttl := args.silver_bullet_order_ttl_minutes) is not None:
        if not args.silver_bullet or ttl <= 0:
            parser.error("--silver-bullet-order-ttl-minutes requires --silver-bullet and a positive minute count")
        silver_rules = replace(silver_rules, order_ttl_minutes=ttl)
    if args.silver_bullet_overnight is not None:
        if not args.silver_bullet or silver_rules.liquidity_draw or silver_rules.hold_minutes is not None:
            parser.error("--silver-bullet-overnight requires a Silver Bullet profile with a next-day deadline")
        silver_rules = replace(silver_rules, overnight_policy=args.silver_bullet_overnight)
    if args.silver_bullet_next_window_exit is not None:
        if not args.silver_bullet:
            parser.error("--silver-bullet-next-window-exit requires --silver-bullet")
        silver_rules = replace(silver_rules, next_window_policy=args.silver_bullet_next_window_exit)
    structural_exits = args.silver_bullet_structural_exits or silver_rules.structural_exits
    confirmed_stop = args.silver_bullet_confirmed_structure_stop or silver_rules.confirmed_structure_stop
    if confirmed_stop and not structural_exits:
        parser.error("--silver-bullet-confirmed-structure-stop requires --silver-bullet-structural-exits")
    if args.silver_bullet_seed_stop_reference and not confirmed_stop:
        parser.error("--silver-bullet-seed-stop-reference requires --silver-bullet-confirmed-structure-stop")
    if args.silver_bullet_stop_break_during_confirmation and not confirmed_stop:
        parser.error("--silver-bullet-stop-break-during-confirmation requires --silver-bullet-confirmed-structure-stop")
    if args.silver_bullet_protect_stop_before_target_move and not structural_exits:
        parser.error("--silver-bullet-protect-stop-before-target-move requires --silver-bullet-structural-exits")
    if args.silver_bullet_target_current_risk and not structural_exits:
        parser.error("--silver-bullet-target-current-risk requires --silver-bullet-structural-exits")
    if args.silver_bullet_exit_structure_minutes is not None and not structural_exits:
        parser.error("--silver-bullet-exit-structure-minutes requires --silver-bullet-structural-exits")
    if structural_exits:
        if not args.silver_bullet:
            parser.error("--silver-bullet-structural-exits requires --silver-bullet")
        silver_rules = replace(silver_rules, structural_exits=True,
                               exit_structure_minutes=(args.silver_bullet_exit_structure_minutes
                                                       or silver_rules.exit_structure_minutes),
                               confirmed_structure_stop=confirmed_stop,
                               seed_stop_reference=args.silver_bullet_seed_stop_reference or silver_rules.seed_stop_reference,
                               stop_break_during_confirmation=(args.silver_bullet_stop_break_during_confirmation
                                                               or silver_rules.stop_break_during_confirmation),
                               target_requires_protected_stop=(args.silver_bullet_protect_stop_before_target_move
                                                               or silver_rules.target_requires_protected_stop),
                               target_uses_current_risk=(args.silver_bullet_target_current_risk
                                                         or silver_rules.target_uses_current_risk))
    if args.silver_bullet_target_min_initial_r is not None:
        try:
            silver_rules = replace(silver_rules, target_min_initial_r=args.silver_bullet_target_min_initial_r)
        except ValueError as exc:
            parser.error(str(exc))
    if args.silver_bullet_fvg_failure_on_signal and args.silver_bullet_fvg_failure_closes is None:
        parser.error("--silver-bullet-fvg-failure-on-signal requires --silver-bullet-fvg-failure-closes")
    if args.silver_bullet_fvg_failure_at_origin and (
        silver_rules.fvg_stop is None or args.silver_bullet_fvg_failure_closes is None
    ):
        parser.error("--silver-bullet-fvg-failure-at-origin requires the structural FVG stop profile and a close count")
    if args.silver_bullet_fvg_failure_closes is not None:
        if not args.silver_bullet:
            parser.error("--silver-bullet-fvg-failure-closes requires --silver-bullet")
        try:
            silver_rules = replace(silver_rules, fvg_failure_closes=args.silver_bullet_fvg_failure_closes,
                                   fvg_failure_on_signal=args.silver_bullet_fvg_failure_on_signal,
                                   fvg_failure_at_origin=args.silver_bullet_fvg_failure_at_origin)
        except ValueError as exc:
            parser.error(str(exc))
    if args.silver_bullet_fvg_origin_structure_exit:
        try:
            silver_rules = replace(silver_rules, fvg_origin_structure_exit=True)
        except ValueError as exc:
            parser.error(str(exc))
    if args.silver_bullet_min_gap_bps is not None:
        if not args.silver_bullet or not silver_rules.liquidity_draw or args.silver_bullet_min_gap_bps < 0:
            parser.error("--silver-bullet-min-gap-bps requires a Silver Bullet liquidity draw profile and nonnegative bps")
        silver_rules = replace(silver_rules, minimum_gap_bps=args.silver_bullet_min_gap_bps)
    if args.silver_bullet_equal_draw is not None:
        if not args.silver_bullet or not silver_rules.liquidity_draw or silver_rules.draw_mode != "any":
            parser.error("--silver-bullet-equal-draw requires a Silver Bullet profile with unrestricted liquidity sources")
        silver_rules = replace(silver_rules, equal_draw=args.silver_bullet_equal_draw)
    if args.silver_bullet_fvg_entry is not None:
        if not args.silver_bullet:
            parser.error("--silver-bullet-fvg-entry requires --silver-bullet")
        silver_rules = replace(silver_rules, midpoint_entry=args.silver_bullet_fvg_entry == "midpoint")
    if args.silver_bullet_expansion_bias is not None:
        if not args.silver_bullet or silver_rules.liquidity_draw or not silver_rules.align_recent_hour:
            parser.error("--silver-bullet-expansion-bias requires a legacy Silver Bullet hourly-bias profile")
        silver_rules = replace(silver_rules, daily_expansion_bias=args.silver_bullet_expansion_bias)
    if args.silver_bullet_signal_minutes is not None:
        if silver_rules.daily_expansion_bias is None:
            parser.error("--silver-bullet-signal-minutes requires --silver-bullet-expansion-bias")
        silver_rules = replace(silver_rules, signal_minutes=args.silver_bullet_signal_minutes)
    sweep_window = args.silver_bullet_sweep_lookback_bars
    reclaim_window = args.silver_bullet_sweep_reclaim_bars
    if sweep_window is not None or reclaim_window is not None:
        if (not args.silver_bullet or silver_rules.inversion_mode
                or not (silver_rules.liquidity_draw or silver_rules.daily_expansion_bias)):
            parser.error("Sweep overrides require a regular Silver Bullet liquidity draw or daily expansion profile")
        lookback = silver_rules.sweep_lookback_bars if sweep_window is None else sweep_window
        reclaim = silver_rules.sweep_reclaim_bars if reclaim_window is None else reclaim_window
        if not 1 <= reclaim <= lookback:
            parser.error("The sweep reclaim window must be positive and fit within the sweep lookback")
        silver_rules = replace(silver_rules, sweep_lookback_bars=lookback, sweep_reclaim_bars=reclaim)
    if args.silver_bullet_sweep_entry is not None:
        if not silver_rules.daily_expansion_bias or not silver_rules.sweep_lookback_bars:
            parser.error("--silver-bullet-sweep-entry requires daily expansion bias and a sweep lookback")
        if args.silver_bullet_fvg_entry is not None:
            parser.error("Specify either --silver-bullet-sweep-entry or --silver-bullet-fvg-entry")
        silver_rules = replace(silver_rules, sweep_entry=args.silver_bullet_sweep_entry)
    neutral_minimum_gap = args.silver_bullet_neutral_day_min_gap_bps
    neutral_draw = args.silver_bullet_neutral_day_draw or silver_rules.neutral_day_draw
    if neutral_minimum_gap is not None and neutral_draw is None:
        parser.error("--silver-bullet-neutral-day-min-gap-bps requires --silver-bullet-neutral-day-draw")
    if args.silver_bullet_neutral_day_draw is not None or neutral_minimum_gap is not None:
        try:
            silver_rules = replace(silver_rules, neutral_day_draw=neutral_draw,
                                   neutral_day_minimum_gap_bps=(silver_rules.neutral_day_minimum_gap_bps
                                                               if neutral_minimum_gap is None else neutral_minimum_gap))
        except ValueError as exc:
            parser.error(str(exc))
    if args.silver_bullet_min_impulse_body_pct is not None:
        if (not args.silver_bullet or silver_rules.inversion_mode or args.silver_bullet_min_impulse_body_pct < 0
                or not (silver_rules.liquidity_draw or silver_rules.daily_expansion_bias)):
            parser.error("--silver-bullet-min-impulse-body-pct requires a regular liquidity draw or daily expansion profile")
        silver_rules = replace(silver_rules, minimum_impulse_body_pct=args.silver_bullet_min_impulse_body_pct)
    if (maximum := args.silver_bullet_ny_am_max_impulse_body_pct) is not None:
        if (not args.silver_bullet or silver_rules.inversion_mode
                or not (silver_rules.liquidity_draw or silver_rules.daily_expansion_bias)
                or maximum < max(1, silver_rules.minimum_impulse_body_pct)):
            parser.error("The New York morning displacement cap requires an eligible FVG profile and a valid percent")
        silver_rules = replace(silver_rules, ny_am_max_impulse_body_pct=maximum)
    if (mode := args.silver_bullet_ny_pm_morning_range) is not None:
        if not args.silver_bullet:
            parser.error("--silver-bullet-ny-pm-morning-range requires --silver-bullet")
        try:
            silver_rules = replace(silver_rules, ny_pm_morning_range=mode)
        except ValueError as exc:
            parser.error(str(exc))
    if (minimum := args.silver_bullet_min_net_r) is not None:
        if not args.silver_bullet or silver_rules.liquidity_draw or not minimum.is_finite() or minimum <= 0:
            parser.error("--silver-bullet-min-net-r requires a legacy Silver Bullet profile and a finite positive R")
        silver_rules = replace(silver_rules, minimum_entry_net_r=minimum)
    if args.silver_bullet_draw_sources is not None:
        if not args.silver_bullet:
            parser.error("--silver-bullet-draw-sources requires --silver-bullet")
        silver_rules = replace(silver_rules, draw_sources=tuple(args.silver_bullet_draw_sources))
    if (protect_r := args.silver_bullet_protect_entry_at_net_r) is not None:
        if not args.silver_bullet or not protect_r.is_finite() or protect_r <= 0:
            parser.error("--silver-bullet-protect-entry-at-net-r requires --silver-bullet and a finite positive R")
        silver_rules = replace(silver_rules, protect_entry_at_net_r=protect_r)
    schedule_args = (
        args.silver_bullet_monthly_loss_cut, args.silver_bullet_monthly_cut_leverage,
        args.silver_bullet_monthly_win_trigger, args.silver_bullet_monthly_win_leverage,
        args.silver_bullet_monthly_giveback,
        args.silver_bullet_equity_dd_cut,
        args.silver_bullet_monthly_profit_trigger,
        args.silver_bullet_monthly_retained_gain,
        args.silver_bullet_monthly_buffer_risk,
    )
    if any(value is not None for value in schedule_args) or args.silver_bullet_monthly_halt \
            or args.silver_bullet_monthly_win_loss_rearm:
        if not args.silver_bullet or args.cross_leverage is None:
            parser.error("Monthly leverage schedule options require --silver-bullet with cross margin")
        try:
            schedule_kwargs = {
                name: value for name, value in (
                    ("monthly_loss_cut", args.silver_bullet_monthly_loss_cut),
                    ("monthly_cut_leverage", args.silver_bullet_monthly_cut_leverage),
                    ("monthly_win_trigger", args.silver_bullet_monthly_win_trigger),
                    ("monthly_win_leverage", args.silver_bullet_monthly_win_leverage),
                    ("monthly_giveback", args.silver_bullet_monthly_giveback),
                    ("monthly_halt_after_loss_cut",
                     args.silver_bullet_monthly_halt or silver_rules.monthly_halt_after_loss_cut),
                    ("equity_dd_cut", args.silver_bullet_equity_dd_cut),
                    ("equity_dd_rearm", args.silver_bullet_equity_dd_rearm),
                    ("monthly_profit_trigger", args.silver_bullet_monthly_profit_trigger),
                    ("monthly_retained_gain", args.silver_bullet_monthly_retained_gain),
                    ("monthly_buffer_risk", args.silver_bullet_monthly_buffer_risk),
                ) if value is not None
            }
            if args.silver_bullet_monthly_win_loss_rearm:
                schedule_kwargs["monthly_win_loss_rearm"] = True
            if args.silver_bullet_monthly_win_rearm_on_high:
                schedule_kwargs["monthly_win_rearm_on_high"] = True
            if "monthly_cut_leverage" in schedule_kwargs and "monthly_loss_cut" not in schedule_kwargs:
                schedule_kwargs["monthly_loss_cut"] = silver_rules.monthly_loss_cut
            silver_rules = replace(silver_rules, **schedule_kwargs)
        except ValueError as exc:
            parser.error(str(exc))
    lock_args = (args.silver_bullet_monthly_lock_trigger, args.silver_bullet_monthly_lock_min_openings)
    if any(value is not None for value in lock_args):
        if not args.silver_bullet or not silver_rules.lock_monthly_targets:
            parser.error("Monthly lock options require --silver-bullet with monthly target locking enabled")
        try:
            silver_rules = replace(
                silver_rules,
                monthly_lock_trigger=args.silver_bullet_monthly_lock_trigger,
                monthly_lock_min_openings=(args.silver_bullet_monthly_lock_min_openings
                                           if args.silver_bullet_monthly_lock_min_openings is not None
                                           else silver_rules.monthly_lock_min_openings),
            )
        except ValueError as exc:
            parser.error(str(exc))
    if args.silver_bullet_adaptive_first_take:
        try:
            silver_rules = replace(silver_rules, adjust_first_take_for_entry=True)
        except ValueError as exc:
            parser.error(str(exc))
    if args.silver_bullet_liquidity_ladder:
        if not args.silver_bullet or silver_rules.liquidity_draw or not silver_rules.scale_out:
            parser.error("--silver-bullet-liquidity-ladder requires a legacy Silver Bullet scale-out profile")
        silver_rules = replace(silver_rules, liquidity_ladder=True)
    if (extension := args.silver_bullet_final_draw_extension_bps) is not None:
        if not args.silver_bullet or silver_rules.liquidity_draw or silver_rules.liquidity_ladder or extension <= 0:
            parser.error("--silver-bullet-final-draw-extension-bps requires a positive distance and a fixed target")
        silver_rules = replace(silver_rules, final_draw_extension_bps=extension)
    if (percent := args.silver_bullet_first_take_pct) is not None:
        if not args.silver_bullet or not silver_rules.scale_out or not 1 <= percent <= 99:
            parser.error("--silver-bullet-first-take-pct requires a scale-out profile and an integer from 1 to 99")
        silver_rules = replace(silver_rules, first_take_pct=percent)
    if args.silver_bullet_unsplit_second_target:
        if not args.silver_bullet or not silver_rules.scale_out:
            parser.error("--silver-bullet-unsplit-second-target requires a Silver Bullet scale-out profile")
        silver_rules = replace(silver_rules, unsplit_uses_second_target=True)
    stop_switch, stop_min = args.silver_bullet_fvg_stop_switch_bps, args.silver_bullet_fvg_stop_min_bps
    hour_range = args.silver_bullet_fvg_stop_hour_range
    include_sweep = args.silver_bullet_fvg_stop_include_sweep
    if stop_switch is not None or stop_min is not None or hour_range is not None or include_sweep:
        if not args.silver_bullet or (stop := silver_rules.fvg_stop) is None:
            parser.error("FVG stop overrides require a Silver Bullet profile with a structural FVG stop")
        if (stop_switch is not None and stop_switch < 0) or (stop_min is not None and stop_min <= 0):
            parser.error("FVG stop switch distance must be nonnegative and the minimum stop distance positive")
        if include_sweep and not silver_rules.sweep_lookback_bars:
            parser.error("--silver-bullet-fvg-stop-include-sweep requires a sweep lookback")
        hour_range_pct, hour_range_cap_bps = hour_range or (stop.hour_range_pct, stop.hour_range_cap_bps)
        try:
            stop = replace(stop, wide_stop_bps=stop_switch if stop_switch is not None else stop.wide_stop_bps,
                           minimum_bps=stop_min if stop_min is not None else stop.minimum_bps,
                           include_sweep=include_sweep or stop.include_sweep,
                           hour_range_pct=hour_range_pct, hour_range_cap_bps=hour_range_cap_bps)
        except ValueError as error:
            parser.error(str(error))
        silver_rules = replace(silver_rules, fvg_stop=stop)
    if not args.initial_equity.is_finite() or args.initial_equity <= 0:
        parser.error("--initial-equity must be finite and positive")
    if args.entry_through_ticks is not None and args.entry_through_ticks < 0:
        parser.error("--entry-through-ticks must be nonnegative")
    if args.mentorship_protect_r is not None and (
        not args.mentorship_2022 or not args.mentorship_protect_r.is_finite() or args.mentorship_protect_r <= 0
    ):
        parser.error("--mentorship-protect-r requires --mentorship-2022 and a finite positive R")
    if args.mentorship_min_net_r is not None and (
        not args.mentorship_2022 or not args.mentorship_min_net_r.is_finite() or args.mentorship_min_net_r <= 0
    ):
        parser.error("--mentorship-min-net-r requires --mentorship-2022 and a finite positive R")
    if (args.cross_leverage is None) != (args.position_tiers is None):
        parser.error("--cross-leverage and --position-tiers must be supplied together")
    if args.mark_4h is not None and args.cross_leverage is None:
        parser.error("--mark-4h requires --cross-leverage and --position-tiers")
    if args.cross_risk_fraction is not None and args.cross_leverage is None:
        parser.error("--cross-risk-fraction requires --cross-leverage and --position-tiers")
    if args.fixed_equity_months and (args.cross_leverage is None or args.liquidity_matrix):
        parser.error("--fixed-equity-months requires a single cross-margin strategy")
    if args.fixed_equity_months_higher_fees and not args.fixed_equity_months:
        parser.error("--fixed-equity-months-higher-fees requires --fixed-equity-months")
    margin = audit = None
    if args.cross_leverage is not None:
        try:
            response = json.loads(args.position_tiers.read_text())
            tiers = response["data"] if isinstance(response, dict) else response
            if not isinstance(tiers, list) or any(tier.get("instFamily", "BTC-USDT") != "BTC-USDT" for tier in tiers):
                raise ValueError("Expected BTC-USDT cross position tiers")
            margin = CrossMarginSizing.from_position_tiers(
                args.cross_leverage, tiers, risk_fraction=args.cross_risk_fraction,
            )
        except (ArithmeticError, AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            parser.error(f"Invalid --position-tiers or --cross-leverage: {exc}")
        if args.mark_4h is not None:
            try:
                audit = CrossMarginAudit(tiers, load_mark_extrema(args.mark_4h))
            except (ArithmeticError, IndexError, KeyError, OSError, TypeError, ValueError) as exc:
                parser.error(f"Invalid --mark-4h or maintenance tiers: {exc}")

    market, contract, bars, funding = load(args.data)
    warmup, start, end = (market[key] for key in ("warmup", "start", "end"))
    reference = None
    if uses_smt:
        try:
            reference = load_reference(args.smt_reference, warmup, end)
        except (ArithmeticError, KeyError, OSError, TypeError, ValueError) as exc:
            parser.error(f"Invalid --smt-reference: {exc}")
    if not warmup < start < args.split < end:
        parser.error("Expected warmup < start < split < end")
    args.out.mkdir(parents=True, exist_ok=True)
    baseline = Costs(entry_through_ticks=args.entry_through_ticks)
    if args.maker_bps is not None or args.taker_bps is not None:
        if not args.silver_bullet or args.cross_leverage is None:
            parser.error("--maker-bps/--taker-bps require --silver-bullet with cross margin")
        try:
            baseline = replace(
                baseline,
                maker_bps=args.maker_bps if args.maker_bps is not None else baseline.maker_bps,
                taker_bps=args.taker_bps if args.taker_bps is not None else baseline.taker_bps,
            )
        except ValueError as exc:
            parser.error(str(exc))
    windows = {
        "full": ("全区间", start, end),
        "early": ("前段", start, args.split),
        "late": ("后段", args.split, end),
    }
    runs = {
        "full_period": (start, end, baseline),
        "first_period": (start, args.split, baseline),
        "out_of_sample": (args.split, end, baseline),
        "out_of_sample_stop_slippage": (args.split, end, replace(baseline, stop_slippage_bps=Decimal(5))),
        "out_of_sample_higher_fees": (
            args.split, end, replace(baseline, maker_bps=Decimal(4), taker_bps=Decimal(8)),
        ),
        "out_of_sample_touch_fill": (
            args.split, end, replace(baseline, limit_through_ticks=0, entry_through_ticks=None),
        ),
    }
    run_cases = {name: (*spec, Rules()) for name, spec in runs.items()}
    if args.liquidity_matrix:
        run_cases = {
            f"{window}_{group}": (begin, until, baseline, rules)
            for window, (_, begin, until) in windows.items()
            for group, (_, rules) in MATRIX.items()
        }
    elif args.mentorship_2022:
        run_cases = {name: (begin, until, baseline, Rules()) for name, (_, begin, until) in windows.items()}
    elif args.silver_bullet:
        run_cases = {name: (begin, until, baseline, Rules()) for name, (_, begin, until) in windows.items()}
    higher_fees = replace(baseline, maker_bps=Decimal(4), taker_bps=Decimal(8))
    if args.silver_bullet or args.mentorship_2022:
        run_cases["higher_fees"] = (start, end, higher_fees, Rules())
        if margin is not None or args.mentorship_2022:
            run_cases["late_higher_fees"] = (args.split, end, higher_fees, Rules())
    def make_replay(costs: Costs, rules: Rules) -> Replay:
        if args.mentorship_2022:
            return MentorshipReplay(contract, costs, args.initial_equity, rules, profile=args.mentorship_profile,
                                    cross_margin=margin, protect_r=args.mentorship_protect_r,
                                    minimum_net_r=args.mentorship_min_net_r)
        if args.silver_bullet:
            return SilverBulletReplay(
                contract, costs, args.initial_equity, silver_rules, cross_margin=margin, reference=reference,
            )
        return Replay(contract, costs, args.initial_equity, rules, cross_margin=margin)

    results = {}
    for name, (begin, until, costs, rules) in run_cases.items():
        replay = make_replay(costs, rules)
        stats = replay.run(bars, funding, warmup, begin, until)
        results[name] = {"costs": asdict(costs), **stats}
        if "monthly_equity" in stats:
            results[name]["monthly_targets"] = monthly_targets(stats["monthly_equity"])
        if margin is not None:
            results[name]["liquidation_audit"] = (audit.verify(replay.trades, replay.events, stats, contract, costs)
                                                   if audit is not None else {"status": "not_run"})
            targets = results[name]["monthly_targets"]
            targets["all_full_months_verified"] = (targets["all_full_months_met"]
                                                  and results[name]["liquidation_audit"]["status"] == "verified")
        if args.liquidity_matrix:
            results[name]["rules"] = asdict(rules)
        elif args.mentorship_2022:
            results[name]["rules"] = {
                **mentorship_rules(args.mentorship_profile),
                "protect_entry_at_gross_r": args.mentorship_protect_r,
                "minimum_net_r": args.mentorship_min_net_r,
            }
            results[name]["fill_sweep_sources"] = dict(Counter(trade["sweep_source"] for trade in replay.trades))
        elif args.silver_bullet:
            results[name]["rules"] = {"profile": args.silver_bullet_profile, **asdict(silver_rules)}
            results[name]["fill_windows"] = dict(Counter(trade["entry_window"] for trade in replay.trades))
            if silver_rules.fvg_stop is not None:
                results[name]["adjusted_stops"] = sum(
                    contract.price(trade["baseline_stop_ticks"]) != trade["stop_price"] for trade in replay.trades
                )
        json_lines(args.out / f"{name}.events.jsonl", replay.events)
        json_lines(args.out / f"{name}.trades.jsonl", replay.trades)
        print(f'{name}: {stats["fills"]} fills, {stats["closed_trades"]} trades, '
              f'{stats["net_pnl_usdt"]:+.2f} USDT', flush=True)
    capacity = None
    if margin is not None and args.silver_bullet:
        # A filled Silver Bullet order is priced and opened on the same UTC date.
        capacity = monthly_compounding_capacity(bars, funding, start, end, args.initial_equity,
                                                MIN_MONTHLY_NET_RETURN, contract, margin, higher_fees,
                                                flat_at_month_start=(silver_rules.flat_at_ny_close
                                                                     and silver_rules.hold_minutes is None),
                                                max_holding_minutes=silver_rules.max_holding_minutes)
    fixed_months = None
    fixed_months_higher_fees = None
    if args.fixed_equity_months:
        fixed_months = fixed_equity_months(lambda: make_replay(baseline, Rules()), bars, funding,
                                          warmup, start, end, audit)
    if args.fixed_equity_months_higher_fees:
        fixed_months_higher_fees = fixed_equity_months(lambda: make_replay(higher_fees, Rules()), bars, funding,
                                                      warmup, start, end, audit)
    sizing = ({"mode": "cross", **asdict(margin), "reserve_entry_and_exit_fees": True} if margin is not None
              else {"risk_fraction": RISK_FRACTION, "cash_cap_includes_entry_fee": True})
    (args.out / "summary.json").write_text(json.dumps({
        "instrument": market["instrument"], "warmup_ms": warmup,
        "data_source": {key: value for key, value in market.items() if key not in ("instrument", "funding")},
        "position_sizing": sizing,
        **({"monthly_capacity": capacity} if capacity is not None else {}),
        **({"fixed_equity_months": fixed_months} if fixed_months is not None else {}),
        **({"fixed_equity_months_higher_fees": fixed_months_higher_fees} if fixed_months_higher_fees is not None else {}),
        **({"smt_reference": {"instrument": REFERENCE_INSTRUMENT, "bar": "15m", "rows": len(reference)}}
           if reference is not None else {}),
        "split_ms": args.split, "runs": results,
    }, indent=2, default=encode) + "\n")
    if margin is not None:
        profile = "liquidity-matrix" if args.liquidity_matrix else "ict"
        if args.mentorship_2022:
            profile = f"mentorship-2022/{args.mentorship_profile.value}"
        elif args.silver_bullet:
            profile = f"silver-bullet/{args.silver_bullet_profile}"
        write_cross_report(args.out / "report.md", results, margin, profile,
                           silver_rules=silver_rules if args.silver_bullet else None, capacity=capacity,
                           fixed_months=fixed_months, fixed_months_higher_fees=fixed_months_higher_fees)
    elif args.liquidity_matrix:
        write_matrix_report(args.out / "report.md", results, windows, args.initial_equity)
    elif args.mentorship_2022:
        write_mentorship_report(args.out / "report.md", results, windows, args.initial_equity,
                                args.mentorship_profile)
    elif args.silver_bullet:
        write_silver_bullet_report(args.out / "report.md", results, windows, args.initial_equity,
                                   silver_rules, args.silver_bullet_profile)
    else:
        write_report(args.out / "report.md", results, market, args.split, args.initial_equity)
    print(f'Report: {args.out / "report.md"}')


if __name__ == "__main__":
    main()
