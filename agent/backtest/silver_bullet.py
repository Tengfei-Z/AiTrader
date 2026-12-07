"""ICT Silver Bullet entry windows with a BTC liquidity and execution model."""

from collections import Counter, deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from math import ceil
from statistics import mean
from typing import Literal

from .ict import DAY, FIFTEEN, LONG, MINUTE, SHORT, Aggregate, Bar, Setup, Signal, Swings, fvg_entry
from .mentorship import NEW_YORK, Pool, PriceRange, Window, local_ms
from .replay import DEFAULT_FIRST_TAKE_PCT, Contract, Costs, CrossMarginSizing, Position, Replay
from .replay import monthly_segments as monthly_segments
from .smt import IntermarketDivergence, Reference

# (window, opening reference, entry start, entry end), all in New York time.
ENTRY_WINDOWS = (
    ("london", (2, 0), (3, 0), (4, 0)),
    ("new_york_am", (8, 30), (10, 0), (11, 0)),
    ("new_york_pm", (13, 30), (14, 0), (15, 0)),
)
ENTRY_WINDOW_NAMES = tuple(source for source, *_ in ENTRY_WINDOWS)
LOOKBACK_DAYS = 20
BASIS_POINTS = 10_000
DEFAULT_EXIT_STRUCTURE_MINUTES = 3
EXIT_STRUCTURE_MINUTES = (1, 3, 5, 15)
EQUAL_DRAW_TOLERANCE_BPS = 3
EXTERNAL_DRAW_SOURCES = frozenset({"prior_day", "prior_week", "asia", "london", "new_york_am"})
KNOWN_DRAW_SOURCES = EXTERNAL_DRAW_SOURCES | {"swing_15m", "relative_equal"}
MIN_MONTHLY_OPENINGS = 30
# 平均每月收益目标；也作为当月开仓达标且空仓后的锁定触发线。
MIN_MONTHLY_NET_RETURN = Decimal("0.30")
# 每月收益下限：任何完整月都不得低于该值。
MIN_MONTHLY_FLOOR_RETURN = Decimal("0.15")


def monthly_targets(rows: list[dict]) -> dict:
    months = [row for row in rows if row["full_month"]]
    rates = [row["net_return"] for row in months if row["net_return"] is not None]
    openings = sum(row["openings"] >= MIN_MONTHLY_OPENINGS for row in months)
    returns = sum(row["net_return"] is not None and row["net_return"] >= MIN_MONTHLY_NET_RETURN for row in months)
    both = sum(row["openings"] >= MIN_MONTHLY_OPENINGS
               and row["net_return"] is not None and row["net_return"] >= MIN_MONTHLY_NET_RETURN for row in months)
    floor = sum(row["net_return"] is not None and row["net_return"] >= MIN_MONTHLY_FLOOR_RETURN for row in months)
    average = mean(rates) if rates else None
    minimum = min(rates) if rates else None
    complete = bool(months) and len(rates) == len(months)
    all_full_months_met = complete and both == len(months) and floor == len(months)
    average_target_met = rates != [] and average >= MIN_MONTHLY_NET_RETURN
    floor_target_met = complete and floor == len(months)
    # 验收只要求平均收益与逐月下限；开仓次数单独统计，不作为验收条件。
    acceptance = average_target_met and floor_target_met
    return {
        "minimum_openings": MIN_MONTHLY_OPENINGS,
        "minimum_net_return": MIN_MONTHLY_NET_RETURN,
        "floor_net_return": MIN_MONTHLY_FLOOR_RETURN,
        "full_months": len(months),
        "months_meeting_openings": openings,
        "months_meeting_net_return": returns,
        "months_meeting_both": both,
        "months_meeting_floor": floor,
        "average_net_return": average,
        "minimum_net_return_observed": minimum,
        "average_target_met": average_target_met,
        "floor_target_met": floor_target_met,
        "all_full_months_met": all_full_months_met,
        "all_acceptance_targets_met": acceptance,
    }


@dataclass(frozen=True, slots=True)
class FVGStopRules:
    wide_stop_bps: int
    minimum_bps: int
    buffer_bps: int
    include_sweep: bool = False
    hour_range_pct: int = 0
    hour_range_cap_bps: int | None = None

    def __post_init__(self) -> None:
        if self.wide_stop_bps < 0 or self.minimum_bps <= 0 or self.buffer_bps < 0:
            raise ValueError("FVG stop switch and buffer must be nonnegative and minimum distance positive")
        if self.hour_range_cap_bps is None:
            if self.hour_range_pct != 0:
                raise ValueError("FVG stop hour range percent requires a cap")
        elif self.hour_range_pct <= 0 or self.hour_range_cap_bps < self.minimum_bps:
            raise ValueError("FVG stop hour range percent must be positive and the cap at least the minimum stop")


@dataclass(frozen=True, slots=True)
class SilverBulletRules:
    minimum_stop_bps: int = 110
    minimum_draw_bps: int = 50
    final_target_r: Decimal = Decimal("1.25")
    daily_cap: int = 2
    accrue_daily_quota: bool = True
    entry_windows: tuple[str, ...] = ENTRY_WINDOW_NAMES
    weekdays_only: bool = False
    max_entries_per_window: int = 1
    align_prior_day: bool = False
    align_recent_hour: bool = False
    daily_expansion_bias: Literal["daily", "hour-and-daily"] | None = None
    neutral_day_draw: Literal["external", "external-sweep"] | None = None
    neutral_day_minimum_gap_bps: int = 0
    scale_out: bool = True
    first_take_pct: int = DEFAULT_FIRST_TAKE_PCT
    unsplit_uses_second_target: bool = False
    order_ttl_minutes: int | None = None
    hold_minutes: int | None = None
    overnight_policy: Literal["flat", "protected"] | None = None
    next_window_policy: Literal["flat", "protected"] | None = None
    monthly_profit_trigger: Decimal | None = None
    lock_monthly_targets: bool = False
    monthly_buffer_risk: Decimal = Decimal("0.20")
    monthly_retained_gain: Decimal = Decimal("0.40")
    # 月内动态杠杆：月度平仓权益跌破月初权益的该比例后，当月剩余挂单改用 cut 杠杆；
    # 升至 win 触发比例后改用 win 杠杆。None 表示不启用。
    monthly_loss_cut: Decimal | None = None
    monthly_cut_leverage: Decimal = Decimal(1)
    monthly_win_trigger: Decimal | None = None
    monthly_win_leverage: Decimal | None = None
    # 触发月度亏损熔断后，当月剩余时间不再开新仓（持仓照常按结构管理）。
    monthly_halt_after_loss_cut: bool = False
    # 月度目标锁定触发线：当月开仓达 monthly_lock_min_openings 且空仓时，
    # 平仓权益较月初升超该比例后锁定当月剩余交易。None 表示沿用
    # MIN_MONTHLY_NET_RETURN（平均收益目标线）。
    monthly_lock_trigger: Decimal | None = None
    monthly_lock_min_openings: int = MIN_MONTHLY_OPENINGS
    # 月内峰值回撤降档：当月平仓权益 PnL 峰值曾达 win 触发线后，若 PnL 自峰值
    # 回落该比例（如 0.3 = 回吐峰值的 30%），当月剩余挂单降为 cut 杠杆。
    # None 表示不启用。用于截断升档后的反转左尾。
    monthly_giveback: Decimal | None = None
    # 账户级回撤降档：平仓权益较全区间峰值回撤 equity_dd_cut 后，所有新挂单降为
    # cut 杠杆，直到权益回升至峰值的 equity_dd_rearm 比例以上。跨月持续，
    # 用于约束最大回撤。None 表示不启用。
    equity_dd_cut: Decimal | None = None
    equity_dd_rearm: Decimal = Decimal("0.8")
    # 满帆一击：当月以 win 杠杆开的仓一旦净亏损平仓，当月剩余时间不再升帆（下月重新武装）。
    # 截断 win 段内连续 30X 止损对峰值回吐闸门的瞬时穿透——2024-01 怪物月内
    # 峰值 102,221 → 谷底 46,156（−54.85%）即两笔连续 30X 止损所致。
    monthly_win_loss_rearm: bool = False
    # 创新高重新升帆：与满帆一击联用——解除 disarm 不必等到下个月，
    # 当月 PnL 创出新高（在基座杠杆上修复亏损）后立即恢复 win 档。
    monthly_win_rearm_on_high: bool = False
    fvg_stop: FVGStopRules | None = None
    liquidity_draw: bool = False
    sweep_lookback_bars: int = 0
    sweep_reclaim_bars: int = 1
    sweep_entry: Literal["sweep-near", "sweep-midpoint", "sweep-ote"] | None = None
    signal_minutes: int = 5
    require_structure_break: bool = True
    local_mss: bool = False
    prior_day_dealing_range: bool = False
    draw_mode: Literal["any", "external", "window-external"] = "any"
    equal_draw: Literal["prefer", "only"] | None = None
    smt_mode: Literal["required", "veto"] | None = None
    midpoint_entry: bool = False
    minimum_entry_net_r: Decimal | None = None
    # 信号收盘浮盈达到初始净风险的该倍数后，把止损移到计入手续费的保本位。
    protect_entry_at_net_r: Decimal | None = None
    # 限定止盈流动性来源；None 表示不过滤。外部日线级流动性对应官方 ICT 的 draw on liquidity。
    draw_sources: tuple[str, ...] | None = None
    liquidity_ladder: bool = False
    final_draw_extension_bps: int | None = None
    minimum_gap_bps: int = 0
    minimum_impulse_body_pct: int = 0
    ny_am_max_impulse_body_pct: int | None = None
    ny_pm_morning_range: Literal["opposed", "reclaimed"] | None = None
    structural_exits: bool = False
    exit_structure_minutes: int = DEFAULT_EXIT_STRUCTURE_MINUTES
    confirmed_structure_stop: bool = False
    stop_break_during_confirmation: Literal["held", "protected"] | None = None
    target_requires_protected_stop: bool = False
    target_uses_current_risk: bool = False
    target_min_initial_r: Decimal | None = None
    fvg_failure_closes: int = 0
    fvg_failure_on_signal: bool = False
    fvg_failure_at_origin: bool = False
    inversion_mode: Literal["only", "with-fvg"] | None = None
    opening_range_mode: Literal["ny-am-breakout", "avoid-two-sided"] | None = None
    adjust_first_take_for_entry: bool = False
    seed_stop_reference: bool = False
    fvg_origin_structure_exit: bool = False
    post_only_entry: bool = False

    def __post_init__(self) -> None:
        if (not self.entry_windows or len(set(self.entry_windows)) != len(self.entry_windows)
                or any(window not in ENTRY_WINDOW_NAMES for window in self.entry_windows)):
            raise ValueError("Silver Bullet entry windows must be known and unique")
        if self.daily_cap <= 0:
            raise ValueError("The daily entry cap must be positive")
        if not 1 <= self.max_entries_per_window <= self.daily_cap or (
            self.max_entries_per_window > 1 and self.inversion_mode is not None
        ):
            raise ValueError("Repeat entries require a regular FVG profile and must fit within the daily cap")
        if self.signal_minutes not in (1, 3, 5):
            raise ValueError("Silver Bullet signal candles must align with 15-minute liquidity bars")
        if self.order_ttl_minutes is not None and self.order_ttl_minutes <= 0:
            raise ValueError("An entry order lifetime must be positive")
        if self.minimum_gap_bps < 0 or (self.minimum_gap_bps and not self.liquidity_draw):
            raise ValueError("Minimum FVG width requires a liquidity draw profile and nonnegative basis points")
        if self.minimum_impulse_body_pct < 0 or (
            self.minimum_impulse_body_pct
            and (self.inversion_mode or not (self.liquidity_draw or self.daily_expansion_bias))
        ):
            raise ValueError("Minimum displacement body requires an eligible profile and nonnegative percent")
        if self.ny_am_max_impulse_body_pct is not None and (
            self.ny_am_max_impulse_body_pct < max(1, self.minimum_impulse_body_pct)
            or self.inversion_mode or not (self.liquidity_draw or self.daily_expansion_bias)
        ):
            raise ValueError("The New York morning displacement cap requires an eligible FVG profile and valid percent")
        if self.ny_pm_morning_range not in (None, "opposed", "reclaimed") or (
            self.ny_pm_morning_range is not None
            and (self.inversion_mode is not None or "new_york_pm" not in self.entry_windows)
        ):
            raise ValueError("The morning range filter requires regular FVG entries in the New York afternoon")
        if self.minimum_entry_net_r is not None and (
            not self.minimum_entry_net_r.is_finite() or self.minimum_entry_net_r <= 0 or self.liquidity_draw
        ):
            raise ValueError("An entry net reward-to-risk floor requires a legacy profile and a finite positive value")
        if self.adjust_first_take_for_entry and (self.minimum_entry_net_r is None or not self.scale_out):
            raise ValueError("An adaptive first take requires an entry net reward-to-risk floor and scale-out")
        if self.liquidity_ladder and (self.liquidity_draw or not self.scale_out):
            raise ValueError("The liquidity ladder requires a legacy scale-out profile")
        if self.final_draw_extension_bps is not None and (
            self.final_draw_extension_bps <= 0 or self.liquidity_draw or self.liquidity_ladder
        ):
            raise ValueError("Final draw extension requires a positive distance and a legacy fixed-distance target")
        if not 1 <= self.first_take_pct <= 99 or (
            not self.scale_out and self.first_take_pct != DEFAULT_FIRST_TAKE_PCT
        ):
            raise ValueError("First take percent must be between 1 and 99 and requires scale-out")
        if self.unsplit_uses_second_target and not self.scale_out:
            raise ValueError("A second target for an unsplittable position requires scale-out")
        if self.daily_expansion_bias is not None and (
            self.daily_expansion_bias not in ("daily", "hour-and-daily")
            or self.liquidity_draw or not self.align_recent_hour
        ):
            raise ValueError("Daily expansion bias requires a legacy profile with an hourly directional bias")
        if self.neutral_day_draw not in (None, "external", "external-sweep") or (
            self.neutral_day_draw is not None and self.daily_expansion_bias != "daily"
        ) or (self.neutral_day_draw == "external-sweep" and not self.sweep_lookback_bars):
            raise ValueError("The neutral day draw requires daily expansion bias and a lookback in sweep mode")
        if self.neutral_day_minimum_gap_bps < 0 or (
            self.neutral_day_minimum_gap_bps and self.neutral_day_draw is None
        ):
            raise ValueError("The neutral day FVG width requires a neutral day draw and a nonnegative threshold")
        if self.exit_structure_minutes not in EXIT_STRUCTURE_MINUTES or (
            not self.structural_exits and self.exit_structure_minutes != DEFAULT_EXIT_STRUCTURE_MINUTES
        ):
            raise ValueError("The exit structure interval requires structural exits and a supported duration")
        if self.confirmed_structure_stop and not self.structural_exits:
            raise ValueError("Confirmed structure stops require structural exits")
        if self.seed_stop_reference and not self.confirmed_structure_stop:
            raise ValueError("Seeding the stop reference requires a confirmed structure stop")
        if self.stop_break_during_confirmation not in (None, "held", "protected") or (
            self.stop_break_during_confirmation is not None and not self.confirmed_structure_stop
        ):
            raise ValueError("A break during pivot confirmation requires confirmed structure stops")
        if (self.target_requires_protected_stop or self.target_uses_current_risk) and not self.structural_exits:
            raise ValueError("Target risk settings require structural exits")
        if self.target_min_initial_r is not None and (
            not self.target_uses_current_risk or not self.target_min_initial_r.is_finite() or self.target_min_initial_r <= 0
        ):
            raise ValueError("An initial R floor requires current-risk targets and a finite positive multiple")
        if self.overnight_policy not in (None, "flat", "protected") or (
            self.overnight_policy is not None and (self.liquidity_draw or self.hold_minutes is not None)
        ):
            raise ValueError("Overnight policy requires a next-day Silver Bullet deadline")
        if self.next_window_policy not in (None, "flat", "protected"):
            raise ValueError("Unknown next-window exit policy")
        if self.fvg_failure_closes not in (0, 1, 2) or (self.fvg_failure_on_signal and not self.fvg_failure_closes):
            raise ValueError("FVG failure exits require one or two closes when enabled")
        if self.fvg_failure_at_origin and (not self.fvg_failure_closes or self.fvg_stop is None):
            raise ValueError("FVG origin failure exits require the structural FVG stop profile and a close count")
        if self.fvg_origin_structure_exit and (
            not self.structural_exits or self.inversion_mode is not None or self.fvg_failure_closes
        ):
            raise ValueError("FVG origin structure exits require regular FVGs and structural exits without a close count")
        if self.inversion_mode is not None and (
            self.inversion_mode not in ("only", "with-fvg") or not self.liquidity_draw or self.scale_out
            or self.require_structure_break or self.local_mss or self.sweep_lookback_bars or self.smt_mode
            or self.align_prior_day or self.prior_day_dealing_range or self.draw_mode == "window-external"
        ):
            raise ValueError("Inversion entries require an unfiltered single-target session FVG profile")
        if self.opening_range_mode not in (None, "ny-am-breakout", "avoid-two-sided") or (
            self.opening_range_mode and (not self.liquidity_draw or self.inversion_mode)
        ):
            raise ValueError("Opening ranges require a regular liquidity draw profile")
        if self.sweep_lookback_bars < 0 or not 1 <= self.sweep_reclaim_bars <= max(1, self.sweep_lookback_bars):
            raise ValueError("Sweep reclaim must fit inside the sweep lookback")
        if self.fvg_stop is not None and self.fvg_stop.include_sweep and not self.sweep_lookback_bars:
            raise ValueError("Including the sweep leg in the FVG stop requires a sweep lookback")
        if self.sweep_entry is not None and (
            self.sweep_entry not in ("sweep-near", "sweep-midpoint", "sweep-ote")
            or not self.daily_expansion_bias or not self.sweep_lookback_bars
        ):
            raise ValueError("Sweep-dependent entry requires a daily expansion bias and sweep lookback")
        if self.local_mss and (not self.liquidity_draw or self.require_structure_break):
            raise ValueError("Local MSS requires a liquidity draw profile without the 15-minute break filter")
        if self.prior_day_dealing_range and not self.liquidity_draw:
            raise ValueError("The prior-day dealing range requires a liquidity draw profile")
        if self.draw_mode not in ("any", "external", "window-external"):
            raise ValueError("Unknown Silver Bullet liquidity draw mode")
        if self.draw_mode != "any" and not self.liquidity_draw:
            raise ValueError("External targets require a liquidity draw profile")
        if self.equal_draw not in (None, "prefer", "only") or (
            self.equal_draw and (not self.liquidity_draw or self.draw_mode != "any")
        ):
            raise ValueError("Equal targets require a liquidity draw profile with general target selection")
        if self.smt_mode not in (None, "required", "veto") or (self.smt_mode and not self.liquidity_draw):
            raise ValueError("SMT requires a liquidity draw profile and a valid mode")
        if self.draw_sources is not None and (
            not self.draw_sources
            or len(set(self.draw_sources)) != len(self.draw_sources)
            or any(source not in KNOWN_DRAW_SOURCES for source in self.draw_sources)
        ):
            raise ValueError("Draw sources must be known, distinct and nonempty")
        if self.protect_entry_at_net_r is not None and (
            not self.protect_entry_at_net_r.is_finite() or self.protect_entry_at_net_r <= 0
        ):
            raise ValueError("The break-even protection trigger must be a finite positive R")
        for name, value in (("monthly loss cut", self.monthly_loss_cut),
                            ("monthly win trigger", self.monthly_win_trigger)):
            if value is not None and (not value.is_finite() or value <= 0):
                raise ValueError(f"The {name} must be a finite positive fraction")
        if self.monthly_loss_cut is None and (self.monthly_win_trigger is not None):
            raise ValueError("The monthly win trigger requires a monthly loss cut")
        for name, value in (("monthly cut leverage", self.monthly_cut_leverage),
                            ("monthly win leverage", self.monthly_win_leverage)):
            if value is not None and (not value.is_finite() or not 1 <= value <= 100):
                raise ValueError(f"The {name} must be between 1 and 100")
        if (self.monthly_win_trigger is not None) != (self.monthly_win_leverage is not None):
            raise ValueError("The monthly win trigger and leverage must be set together")
        if self.monthly_giveback is not None and self.monthly_win_trigger is None:
            raise ValueError("The monthly giveback requires a monthly win trigger to reference the peak")
        if self.equity_dd_cut is not None and (
            not self.equity_dd_cut.is_finite() or not 0 < self.equity_dd_cut < 1
        ):
            raise ValueError("The equity drawdown cut must be a finite fraction strictly between 0 and 1")
        if self.equity_dd_cut is not None and (
            not self.equity_dd_rearm.is_finite() or not self.equity_dd_cut < self.equity_dd_rearm <= 1
        ):
            raise ValueError(
                "The equity drawdown rearm must be finite and strictly greater than the cut"
            )
        if self.monthly_lock_trigger is not None and (
            not self.monthly_lock_trigger.is_finite() or self.monthly_lock_trigger <= 0
        ):
            raise ValueError("The monthly lock trigger must be a finite positive fraction")
        if not 1 <= self.monthly_lock_min_openings <= 1000:
            raise ValueError("The monthly lock minimum openings must be between 1 and 1000")
        if self.monthly_giveback is not None and (
            not self.monthly_giveback.is_finite() or not 0 < self.monthly_giveback < 1
        ):
            raise ValueError("The monthly giveback must be a finite fraction strictly between 0 and 1")
        if self.monthly_win_loss_rearm and self.monthly_win_trigger is None:
            raise ValueError("The monthly win-loss rearm requires a monthly win trigger")
        if self.monthly_win_rearm_on_high and not self.monthly_win_loss_rearm:
            raise ValueError("The rearm-on-new-high mode requires the monthly win-loss rearm")

    @property
    def flat_at_ny_close(self) -> bool:
        return self.liquidity_draw or self.overnight_policy == "flat"

    @property
    def max_holding_minutes(self) -> int:
        if self.hold_minutes is not None:
            return self.hold_minutes
        earliest_hour = min(begin[0] for source, _, begin, _ in ENTRY_WINDOWS if source in self.entry_windows)
        # A next-day deadline can span the extra hour when New York returns to standard time.
        return (16 - earliest_hour + (0 if self.flat_at_ny_close else 25)) * 60


MONTHLY_PROTECTION_RULES = SilverBulletRules(
    minimum_stop_bps=90, minimum_draw_bps=40, final_target_r=Decimal("1.50"),
    align_prior_day=True, scale_out=False, hold_minutes=1440,
    monthly_profit_trigger=Decimal("0.0005"),
)
MONTHLY_GROWTH_RULES = SilverBulletRules(
    minimum_stop_bps=110, minimum_draw_bps=95, final_target_r=Decimal("1.15"),
    align_recent_hour=True, monthly_profit_trigger=Decimal("0.0005"),
    monthly_retained_gain=Decimal("0.50"),
)
MONTHLY_RETENTION_RULES = replace(MONTHLY_GROWTH_RULES, monthly_retained_gain=Decimal("0.70"))
STRUCTURAL_STOP_RULES = replace(
    MONTHLY_RETENTION_RULES, fvg_stop=FVGStopRules(wide_stop_bps=180, minimum_bps=90, buffer_bps=10),
)
STRUCTURAL_STOP_10X_PROFILE = "structural-stop-10x"
STRUCTURAL_STOP_10X_LEVERAGE = Decimal(10)
STRUCTURAL_STOP_10X_RULES = replace(
    STRUCTURAL_STOP_RULES,
    accrue_daily_quota=False,
    confirmed_structure_stop=True,
    daily_expansion_bias="daily",
    exit_structure_minutes=15,
    first_take_pct=75,
    fvg_origin_structure_exit=True,
    fvg_stop=FVGStopRules(wide_stop_bps=0, minimum_bps=90, buffer_bps=10),
    lock_monthly_targets=True,
    minimum_impulse_body_pct=50,
    neutral_day_draw="external",
    neutral_day_minimum_gap_bps=2,
    ny_am_max_impulse_body_pct=300,
    order_ttl_minutes=24,
    post_only_entry=True,
    seed_stop_reference=True,
    signal_minutes=3,
    structural_exits=True,
    sweep_entry="sweep-midpoint",
    sweep_lookback_bars=20,
    sweep_reclaim_bars=3,
    target_uses_current_risk=True,
)
LIQUIDITY_DRAW_RULES = SilverBulletRules(
    minimum_stop_bps=45, minimum_draw_bps=55, scale_out=False, liquidity_draw=True,
)

# ICT Tide（潮汐）：structural-stop-10x 全仓 10X 基座 + 月内动态杠杆调度 + 亏损熔断。
# 亏损退潮（月度权益较月初 -10%）时降帆至 1X 并当月停止开新仓（截断左尾），
# 盈利涨潮（+20%）时满帆至 20X 放大右尾。2023-12→2026-11 验收：
# 平均月收益 +38.69%，最差月 -25.4%，连续复利 +1546.7%，月度粒度最大回撤 82.0%，
# 1 分钟标记价强平核验通过。月均开仓 13.5 次。
ICT_TIDE_PROFILE = "ict-tide"
ICT_TIDE_RULES = replace(
    STRUCTURAL_STOP_10X_RULES,
    monthly_loss_cut=Decimal("0.10"),
    monthly_cut_leverage=Decimal(1),
    monthly_win_trigger=Decimal("0.20"),
    monthly_win_leverage=Decimal(20),
    monthly_halt_after_loss_cut=True,
)
# 满帆（Man Fan）v2——本策略族的正式交付版，profile `manfan`。
# 构成：structural-stop-10x 基座 + 基座 7X（CLI --cross-leverage 7）+ 满帆 22X
#（月内浮盈 +8% 触发升帆）+ 亏损 −7% 降帆 1X 并当月熔断（不再开新仓）
# + 满帆一击（当月 win 仓净亏损后本月不再升帆，下月重新武装）。
# v2 改良（2026-12-07）：v1（−10% 降帆无熔断，win30）亏损月降帆后仍以 1X 失血
#（月均 37~49 笔），并入熔断后开仓 1,346→524 笔；同时按 1 分钟标记价逐笔强平复核
# 把满帆档从 30X 收敛到 22X——30X 在 v2 路径上 10/17 笔真实强平（强平边界是路径
# 依赖的：v1 路径恰好避开插针分钟，v2 未避开），28X 6 笔强平，25X 通过但余量仅
# +0.11%，22X 余量 +2.97% 为稳健选择。
# 最终实测（log/manfan-v2-win22-acceptance）：三年复利 +25,455.67%
#（10,000 → 2,555,567 USDT），平均月收益 +31.9%（中位数 −8.35%），最差月 −14.91%，
# 最大回撤 75.94%，高费率 4/8bps 复利 +361.4%，1 分钟核验 VERIFIED。
MANFAN_PROFILE = "manfan"
MANFAN_RULES = replace(
    STRUCTURAL_STOP_10X_RULES,
    monthly_loss_cut=Decimal("0.07"),
    monthly_cut_leverage=Decimal(1),
    monthly_win_trigger=Decimal("0.08"),
    monthly_win_leverage=Decimal(22),
    monthly_win_loss_rearm=True,
    monthly_halt_after_loss_cut=True,
)
ICT_TIDE_PLUS_PROFILE = "ict-tide-plus"
ICT_TIDE_PLUS_RULES = MANFAN_RULES
# Neon Star：structural-stop-10x 基座 + 三层回撤防御 + 30X win 档杠杆。
# 1）月度调度：月权益 −10%→1X 截断亏损月；+15%→30X 放大强势月；
# 2）月内峰值回撤降档（monthly_giveback 50%）：win 段自峰值回吐 50% 即降回 1X，
#    PnL 创当月新高前保持 1X，截断升档后的反转左尾；
# 3）账户级回撤降档（equity_dd_cut 45% / rearm 75%）：平仓权益较全区间峰值回撤 45%
#    即全局降为 1X，回升到峰值 75% 以上才恢复，跨月持续，把三年最大回撤压到 ≤60%。
# win 档杠杆经 OKX 1 分钟标记价逐笔强平核验收敛到 30X：30x 全部安全（最差盈余 +2.29%），
# 35x 出现 1 笔强平、40x 出现 2 笔（真实环境会被强平）。
# 2023-12→2026-11 验收（连续复利）：平均月收益 +69.5%，最差月 −20.8%，
# 最大回撤 58.2%，连续复利 +2,161%。
NEON_STAR_PROFILE = "neon-star"
NEON_STAR_RULES = replace(
    STRUCTURAL_STOP_10X_RULES,
    monthly_loss_cut=Decimal("0.10"),
    monthly_cut_leverage=Decimal(1),
    monthly_win_trigger=Decimal("0.15"),
    monthly_win_leverage=Decimal(30),
    monthly_giveback=Decimal("0.5"),
    equity_dd_cut=Decimal("0.45"),
    equity_dd_rearm=Decimal("0.75"),
    # 月度亏损熔断（与 ICT Tide 规格对齐）：触发 loss_cut 后当月不再开新仓。
    # 相比 1X 继续交易，截断了熔断月的持续失血：最差月 −20.8%→−16.3%，
    # 回撤 58.2%→54.8%，高费复利 +742%→+976%（2026-12-04 数据）。
    monthly_halt_after_loss_cut=True,
)
# Neon Star Guarded（潮闸·守）：潮闸 + 满帆一击 + 深熔断 + 紧账户闸门。
# 在潮闸的三层防御之上新增第四层——满帆一击（monthly_win_loss_rearm）：当月 win 杠杆的仓
# 净亏损平仓后当月不再升帆，截断连续 30X 止损对峰值回吐闸门的瞬时穿透
# （2024-01 怪物月内峰值 102,221 → 谷底 46,156（−54.85%）即两笔连续 30X 止损所致——
# 回撤峰谷逐分钟定位见 log/neon_dd_locate.py）。同时把月度熔断线加深到 −7%、
# 账户闸门提前到 −35%（恢复线 85%）。
# 2023-12→2026-11 连续复利验收：平均月收益 +23.1%，最差月 −12.3%，
# 最大回撤 46.8%（≤50%），连续复利 +1,150.2%。代价：平均月收益从 +68.1% 降至 +23.1%
# ——回撤闸门截断爆炸月中段的 30X 连续盈亏骑乘（avg/dd 前沿的实测代价）。
NEON_STAR_GUARDED_PROFILE = "neon-star-guarded"
NEON_STAR_GUARDED_RULES = replace(
    NEON_STAR_RULES,
    monthly_loss_cut=Decimal("0.07"),
    monthly_win_loss_rearm=True,
    equity_dd_cut=Decimal("0.35"),
    equity_dd_rearm=Decimal("0.85"),
)
SWEEP_DRAW_RULES = replace(LIQUIDITY_DRAW_RULES, sweep_lookback_bars=12)
SESSION_FVG_RULES = replace(
    LIQUIDITY_DRAW_RULES, minimum_stop_bps=0, daily_cap=3, require_structure_break=False,
)
DEFAULT_SILVER_BULLET_PROFILE = "liquidity-draw"


def ticks_for_bps(price: int, bps: int) -> int:
    return (price * bps + BASIS_POINTS - 1) // BASIS_POINTS


@dataclass(slots=True)
class Opening:
    window: Window
    reference_ms: int
    price: int | None = None
    draw: Pool | None = None
    draw_open_price: int | None = None
    prewindow_range: PriceRange | None = None
    window_high: int | None = None
    window_low: int | None = None

    def observe_range(self, bar: Bar, duration: int) -> None:
        begin = self.window.start - 30 * MINUTE
        if bar.ts == begin:
            reference = Window(self.window.source, begin, self.window.start)
            self.prewindow_range = PriceRange.start(reference, bar, duration)
        elif begin < bar.ts < self.window.start and self.prewindow_range is not None:
            self.prewindow_range.update(bar)
        elif self.window.start <= bar.ts < self.window.end:
            self.window_high = bar.high if self.window_high is None else max(self.window_high, bar.high)
            self.window_low = bar.low if self.window_low is None else min(self.window_low, bar.low)

    def range_context(self, side: int, impulse: Bar, right: Bar, mode: str) -> dict | None:
        if mode == "ny-am-breakout" and self.window.source != "new_york_am":
            return {}
        reference = self.prewindow_range
        if (reference is None or not reference.complete or reference.window.end > impulse.ts
                or self.window_high is None or self.window_low is None):
            return None
        edge, opposite = (reference.high, reference.low) if side == LONG else (reference.low, reference.high)
        extreme = self.window_low if side == LONG else self.window_high
        adverse = side * (extreme - opposite) < 0
        confirms = side * (right.close - edge) > 0
        if mode == "ny-am-breakout" and (not confirms or adverse or side * (impulse.close - edge) <= 0):
            return None
        if mode == "avoid-two-sided" and confirms and adverse:
            return None
        return {"opening_range_start_ms": reference.window.start, "opening_range_end_ms": reference.window.end,
                "opening_range_high_ticks": reference.high, "opening_range_low_ticks": reference.low,
                "opening_range_impulse_close_ticks": impulse.close, "opening_range_signal_close_ticks": right.close,
                "opening_range_window_extreme_ticks": extreme}


@dataclass(frozen=True, slots=True)
class Sweep:
    penetration: Bar
    pool: Pool
    reclaimed_at: int


@dataclass(frozen=True, slots=True)
class StructurePivot:
    price: int
    opened_at: int
    confirmed_at: int


@dataclass(slots=True, kw_only=True)
class EqualDraw(Pool):
    peer: Pool
    second_price: int

    def audit_details(self) -> dict:
        return {"equal_peer_pivot_ms": self.peer.pivot, "equal_peer_confirmed_ms": self.peer.confirmed,
                "equal_peer_price_ticks": self.peer.price, "equal_second_price_ticks": self.second_price}


@dataclass(frozen=True, slots=True)
class StopAfterBreak:
    stop: StructurePivot
    reference: StructurePivot


@dataclass(frozen=True, slots=True)
class StructureBreak:
    reference: StructurePivot
    candle: Bar


@dataclass(slots=True)
class InversionGap:
    side: int
    low: int
    high: int
    impulse_ms: int
    formed_at: int
    inverted_at: int | None = None


class SilverBulletStrategy:
    def __init__(self, rules: SilverBulletRules, *,
                 target_has_net_r: Callable[[int, int, int, int], bool] | None = None,
                 reference: Reference | None = None) -> None:
        self.rules = rules
        if rules.smt_mode is not None and reference is None:
            raise ValueError("SMT profiles require synchronized reference data")
        self.smt = IntermarketDivergence(reference) if rules.smt_mode is not None and reference is not None else None
        self.signal_duration = rules.signal_minutes * MINUTE
        self.hour_bars = 60 // rules.signal_minutes
        self.target_has_net_r = target_has_net_r
        self.local_end = 0
        self.position_end = 0
        self.overnight_review: int | None = None
        self.next_window_reviews: dict[str, int] = {}
        self.openings: tuple[Opening, ...] = ()
        self.range_starts: dict[int, tuple[tuple[Window, int], ...]] = {}
        self.ranges: list[tuple[PriceRange, int]] = []
        self.pools: list[Pool] = []
        self.equal_anchors: dict[int, Pool] = {}
        self.sweeps: dict[int, deque[Sweep]] = {
            side: deque(maxlen=rules.sweep_lookback_bars + 2) for side in (LONG, SHORT)
        }
        self.pending_sweeps: dict[int, list[tuple[Bar, Pool]]] = {LONG: [], SHORT: []}
        needs_body_reference = rules.minimum_impulse_body_pct > 0 or rules.ny_am_max_impulse_body_pct is not None
        adaptive_stop = rules.fvg_stop is not None and rules.fvg_stop.hour_range_cap_bps is not None
        impulse_history = self.hour_bars + 2 if needs_body_reference or adaptive_stop else self.hour_bars
        self.recent: deque[Bar] = deque(maxlen=max(impulse_history, rules.sweep_lookback_bars + 2))
        self.swings = Swings()
        self.known_swings: deque[tuple[int | None, int | None]] = deque(maxlen=3)
        self.local_swings = Swings() if rules.local_mss else None
        self.local_pivots: dict[int, StructurePivot] = {}
        self.local_breaks: deque[dict[int, StructurePivot]] = deque(maxlen=2)
        self.prior_day: PriceRange | None = None
        self.prior_day_side = 0
        self.morning_range: PriceRange | None = None
        self.morning_penetrations: dict[int, int] = {}
        self.trade_day = False
        self.inversions: list[InversionGap] = []

    def begin_day(self, day: date) -> None:
        next_day = day + timedelta(days=1)
        start, self.local_end = local_ms(day), local_ms(next_day)
        self.trade_day = day.weekday() < 5
        self.inversions.clear()
        self.morning_range = None
        self.morning_penetrations.clear()
        self.position_end = local_ms(day if self.rules.flat_at_ny_close else next_day, 16)
        self.overnight_review = local_ms(day, 16) if self.rules.overnight_policy == "protected" else None
        self.openings = tuple(
            Opening(Window(source, local_ms(day, *begin), local_ms(day, *end)),
                    local_ms(day, *reference))
            for source, reference, begin, end in ENTRY_WINDOWS
        )
        if self.rules.next_window_policy is not None:
            enabled = [o.window for o in self.openings if o.window.source in self.rules.entry_windows]
            review_day = next_day
            if (self.rules.weekdays_only or self.rules.liquidity_draw) and review_day.weekday() >= 5:
                review_day += timedelta(days=7 - review_day.weekday())
            first_open = next(begin for name, _, begin, _ in ENTRY_WINDOWS if name == enabled[0].source)
            next_opens = [window.start for window in enabled[1:]] + [local_ms(review_day, *first_open)]
            self.next_window_reviews = {window.source: review for window, review in zip(enabled, next_opens)}
        self.range_starts.clear()

        spans = [
            (Window("prior_day", start, self.local_end), local_ms(day + timedelta(days=LOOKBACK_DAYS + 1))),
            (Window("asia", local_ms(day, 19), local_ms(next_day, 3)), local_ms(next_day + timedelta(days=1))),
            (Window("london", local_ms(day, 2), local_ms(day, 5)), self.local_end),
            (Window("new_york_am", local_ms(day, 8, 30), local_ms(day, 11)), self.local_end),
        ]
        if day.weekday() == 0:
            end = local_ms(day + timedelta(days=7))
            spans.append((Window("prior_week", start, end), local_ms(day + timedelta(days=14))))
        for window, expiry in spans:
            self.range_starts[window.start] = (*self.range_starts.get(window.start, ()), (window, expiry))

    def update_sweeps(self, bar: Bar) -> None:
        now = bar.ts + self.signal_duration
        timeout = self.rules.sweep_reclaim_bars * self.signal_duration
        for side in (LONG, SHORT):
            extreme = bar.low if side == LONG else bar.high
            candidates = self.pending_sweeps[side]
            candidates.extend(
                (bar, pool) for pool in self.pools
                if pool.side == side and pool.expires > bar.ts
                and pool.source != "relative_equal"
                and pool.confirmed <= bar.ts and side * (extreme - pool.price) < 0
            )
            pending, reclaimed = [], []
            for penetration, pool in candidates:
                deadline = penetration.ts + timeout
                if bar.ts >= min(deadline, pool.expires):
                    continue
                if side * (bar.close - pool.price) > 0:
                    reclaimed.append(Sweep(penetration, pool, now))
                elif now < min(deadline, pool.expires):
                    pending.append((penetration, pool))
            self.pending_sweeps[side] = pending
            if reclaimed:
                self.sweeps[side].append(max(
                    reclaimed, key=lambda item: (-side * item.pool.price, item.pool.confirmed),
                ))

    def update_liquidity(self, bar: Bar, quarter_hour: Bar | None) -> None:
        now = bar.ts + self.signal_duration
        if quarter_hour is not None and self.smt is not None:
            self.smt.update(quarter_hour)
        if self.rules.sweep_lookback_bars:
            self.update_sweeps(bar)
        self.pools = [
            pool for pool in self.pools
            if pool.expires > now and (bar.low > pool.price if pool.side == LONG else bar.high < pool.price)
        ]
        if self.rules.ny_pm_morning_range == "reclaimed" and self.morning_range is not None:
            if bar.low < self.morning_range.low:
                self.morning_penetrations.setdefault(LONG, bar.ts)
            if bar.high > self.morning_range.high:
                self.morning_penetrations.setdefault(SHORT, bar.ts)
        continuing = []
        for observed, expiry in self.ranges:
            observed.update(bar)
            if now == observed.window.end:
                self.pools.extend(observed.levels(expiry))
                if observed.window.source == "prior_day":
                    self.prior_day = observed if observed.complete else None
                    self.prior_day_side = 0
                    if observed.complete and observed.opening is not None and observed.closing is not None:
                        if observed.closing != observed.opening:
                            self.prior_day_side = LONG if observed.closing > observed.opening else SHORT
                elif observed.window.source == "new_york_am" and self.rules.ny_pm_morning_range and observed.complete:
                    self.morning_range = observed
            elif now < observed.window.end:
                continuing.append((observed, expiry))
        for window, expiry in self.range_starts.pop(bar.ts, ()):
            continuing.append((PriceRange.start(window, bar, self.signal_duration), expiry))
        self.ranges = continuing
        if self.rules.equal_draw:
            for side, extreme in ((LONG, bar.low), (SHORT, bar.high)):
                anchor = self.equal_anchors.get(side)
                if anchor is not None and (anchor.expires <= now or side * (extreme - anchor.price) < 0):
                    del self.equal_anchors[side]
        if quarter_hour is not None and (pivot := self.swings.push(quarter_hour)) is not None:
            center, high, low = pivot
            for side, price, known in ((LONG, center.low, low), (SHORT, center.high, high)):
                if known:
                    swing = Pool(side, price, center.ts, now, center.ts + DAY, "swing_15m")
                    self.pools.append(swing)
                    if self.rules.equal_draw:
                        prior = self.equal_anchors.get(side)
                        if (prior is not None and prior.confirmed <= center.ts
                                and 0 <= side * (price - prior.price) * BASIS_POINTS
                                <= EQUAL_DRAW_TOLERANCE_BPS * min(price, prior.price)):
                            self.pools.append(EqualDraw(side, prior.price, center.ts, now, prior.expires,
                                                        "relative_equal", peer=prior, second_price=price))
                        self.equal_anchors[side] = swing

    def update_local_structure(self, bar: Bar, swings: Swings) -> None:
        # Consume each known pivot on its first close through the level.
        broken = {side: pivot for side, pivot in self.local_pivots.items()
                  if side * (bar.close - pivot.price) > 0}
        self.local_breaks.append(broken)
        for side in broken:
            del self.local_pivots[side]
        if (swing := swings.push(bar)) is not None:
            center, high, low = swing
            confirmed = bar.ts + self.signal_duration
            if high:
                self.local_pivots[LONG] = StructurePivot(center.high, center.ts, confirmed)
            if low:
                self.local_pivots[SHORT] = StructurePivot(center.low, center.ts, confirmed)

    def select_window_draw(self, bar: Bar) -> Pool | None:
        nearest: dict[int, Pool] = {}
        for pool in self.pools:
            distance = pool.side * (bar.open - pool.price)
            if (pool.source not in EXTERNAL_DRAW_SOURCES or not pool.confirmed <= bar.ts < pool.expires
                    or distance <= 0 or BASIS_POINTS * distance < bar.open * self.rules.minimum_draw_bps):
                continue
            current = nearest.get(pool.side)
            if current is None or distance < abs(current.price - bar.open):
                nearest[pool.side] = pool
        if len(nearest) == 2 and bar.open - nearest[LONG].price == nearest[SHORT].price - bar.open:
            return None
        return min(nearest.values(), key=lambda pool: abs(pool.price - bar.open), default=None)

    def select_draw(self, side: int, entry: int, stop: int, anchor: int, close: int, cutoff: int,
                    now: int, opening: Opening, *, displacement_open: int | None = None,
                    at_or_beyond: int | None = None, at_or_before: int | None = None,
                    frozen_window: bool = False) -> Pool | None:
        draw_mode = "window-external" if frozen_window else self.rules.draw_mode
        equal_draw = self.rules.equal_draw
        draws = (
            pool for pool in self.pools
            if pool.side == -side and pool.confirmed <= cutoff and now < pool.expires
            and (draw_mode == "any" or pool.source in EXTERNAL_DRAW_SOURCES)
            and (self.rules.draw_sources is None or pool.source in self.rules.draw_sources)
            and (draw_mode != "window-external" or pool is opening.draw)
            and (equal_draw != "only" or isinstance(pool, EqualDraw))
            and (displacement_open is None or not isinstance(pool, EqualDraw)
                 or pool.confirmed <= displacement_open)
            and side * (pool.price - close) > 0
            and BASIS_POINTS * side * (pool.price - anchor) >= entry * self.rules.minimum_draw_bps
            and (at_or_beyond is None or side * (pool.price - at_or_beyond) >= 0)
            and (at_or_before is None or side * (pool.price - at_or_before) <= 0)
        )

        def rank(pool: Pool) -> tuple[bool, int]:
            return equal_draw == "prefer" and not isinstance(pool, EqualDraw), side * pool.price

        if self.target_has_net_r is None:
            return min(draws, key=rank, default=None)
        ordered = sorted(draws, key=rank)
        # Keep the first candidate if all fail so Replay records the cost rejection.
        return next((pool for pool in ordered if self.target_has_net_r(side, entry, stop, pool.price)),
                    ordered[0] if ordered else None)

    def gap_has_minimum_width(self, low: int, high: int, entry: int, *, neutral_day: bool = False) -> bool:
        minimum = self.rules.neutral_day_minimum_gap_bps if neutral_day else self.rules.minimum_gap_bps
        return BASIS_POINTS * (high - low) >= entry * minimum

    def sweep_ote_entry(self, side: int, penetration: Bar, low: int, high: int) -> tuple[int, int, int] | None:
        leg = [bar for bar in self.recent if bar.ts >= penetration.ts]
        leg_high, leg_low = max(bar.high for bar in leg), min(bar.low for bar in leg)
        span = leg_high - leg_low
        favorable, near, far = (leg_high, high, low) if side == LONG else (leg_low, low, high)
        minimum = max((span * 620 + 999) // 1000, side * (favorable - near))
        maximum = min(span * 790 // 1000, side * (favorable - far))
        if minimum > maximum:
            return None
        depth = max(minimum, min(maximum, (span * 705 + 999) // 1000))
        return favorable - side * depth, leg_low, leg_high

    def morning_range_context(self, side: int, impulse: Bar, right: Bar) -> dict | None:
        morning = self.morning_range
        if morning is None or morning.window.end > impulse.ts:
            return None
        mode = self.rules.ny_pm_morning_range
        expansion = morning.expansion_side
        context = {"morning_range_filter": mode, "morning_range_end_ms": morning.window.end,
                   "morning_range_high_ticks": morning.high, "morning_range_low_ticks": morning.low,
                   "morning_range_expansion_side": expansion}
        if mode == "opposed":
            return context if expansion == -side else None
        penetration = self.morning_penetrations.get(side)
        edge = morning.low if side == LONG else morning.high
        if penetration is None or penetration >= impulse.ts or side * (right.close - edge) <= 0:
            return None
        context.update(morning_range_penetration_open_ms=penetration, morning_range_reclaim_close_ticks=right.close)
        return context

    def next_window_details(self, opening: Opening, deadline: int) -> dict[str, int]:
        review = self.next_window_reviews.get(opening.window.source)
        return {"next_window_review_ms": review} if review is not None and review < deadline else {}

    def update_inversions(self, bar: Bar, now: int, opening: Opening, eligible: bool) -> Signal | None:
        ready: list[InversionGap] = []
        remaining: list[InversionGap] = []
        for gap in self.inversions:
            edge = gap.high if gap.side == LONG else gap.low
            if gap.inverted_at is None:
                if gap.side * (bar.close - edge) > 0:
                    gap.inverted_at = now
                remaining.append(gap)
                continue
            extreme = bar.low if gap.side == LONG else bar.high
            if gap.side * (extreme - edge) > 0:
                remaining.append(gap)
                continue
            far = gap.low if gap.side == LONG else gap.high
            if gap.side * (extreme - far) > 0 and gap.side * (bar.close - edge) > 0:
                ready.append(gap)
        self.inversions = remaining

        left, impulse, right = self.recent[-3], self.recent[-2], self.recent[-1]
        if impulse.ts >= opening.window.start:
            if (impulse.close > impulse.open and impulse.low <= left.high < right.low <= impulse.high):
                self.inversions.append(InversionGap(SHORT, left.high, right.low, impulse.ts, now))
            elif (impulse.close < impulse.open and impulse.low <= right.high < left.low <= impulse.high):
                self.inversions.append(InversionGap(LONG, right.high, left.low, impulse.ts, now))
        if not eligible:
            return None

        for gap in reversed(ready):
            side = gap.side
            entry = fvg_entry(side, gap.low, gap.high, midpoint=self.rules.midpoint_entry)
            if not self.gap_has_minimum_width(gap.low, gap.high, entry):
                continue
            anchor = gap.low if side == LONG else gap.high
            stop = entry - side * max(ticks_for_bps(entry, self.rules.minimum_stop_bps), side * (entry - anchor) + 1)
            draw = self.select_draw(side, entry, stop, anchor, bar.close, bar.ts, now, opening)
            if draw is None or (self.target_has_net_r is not None
                                and not self.target_has_net_r(side, entry, stop, draw.price)):
                continue
            setup = Setup(side, None, bar.high, bar.low, anchor, stop, draw.price)
            return Signal(setup, now, gap.low, gap.high, entry, draw.level(), {
                "entry_window": opening.window.source,
                "entry_deadline_ms": min(opening.window.end, draw.expires),
                "position_deadline_ms": self.position_end,
                **self.next_window_details(opening, self.position_end),
                "reference_open_ms": opening.reference_ms, "reference_open_ticks": opening.price,
                "displacement_open_ms": gap.impulse_ms,
                "draw_source": draw.source, "draw_ticks": draw.price, "draw_pivot_ms": draw.pivot,
                "draw_confirmed_ms": draw.confirmed, "final_target_ticks": draw.price,
                **(draw.audit_details() if isinstance(draw, EqualDraw) else {}),
                "ifvg_formed_ms": gap.formed_at, "ifvg_inverted_ms": gap.inverted_at,
                "ifvg_retest_open_ms": bar.ts,
            })
        return None

    def on_bar(self, bar: Bar, quarter_hour: Bar | None, *, eligible: bool,
               filled_windows: set[str], prior_window_exits: Mapping[str, int] | None = None) -> Signal | None:
        if bar.ts >= self.local_end:
            self.begin_day(datetime.fromtimestamp(bar.ts // 1000, NEW_YORK).date())

        draw_mode = self.rules.draw_mode
        neutral_day = (self.rules.neutral_day_draw is not None and self.prior_day is not None
                       and self.prior_day.complete and self.prior_day.expansion_side == 0)
        if draw_mode == "window-external" or neutral_day:
            for opening in self.openings:
                if bar.ts == opening.window.start:
                    opening.draw = self.select_window_draw(bar)
                    opening.draw_open_price = bar.open
                    break
        requires_break = self.rules.liquidity_draw and self.rules.require_structure_break
        if requires_break:
            self.known_swings.append((
                self.swings.highs[-1] if self.swings.highs else None,
                self.swings.lows[-1] if self.swings.lows else None,
            ))
        if self.local_swings is not None:
            self.update_local_structure(bar, self.local_swings)
        self.update_liquidity(bar, quarter_hour)
        self.recent.append(bar)
        for opening in self.openings:
            if bar.ts == opening.reference_ms:
                opening.price = bar.open
            if self.rules.opening_range_mode is not None:
                opening.observe_range(bar, self.signal_duration)

        required_bars = 3 if self.rules.liquidity_draw else self.hour_bars
        if len(self.recent) < required_bars or (not eligible and self.rules.inversion_mode is None):
            return None
        if self.rules.weekdays_only and not self.trade_day:
            return None
        now = bar.ts + self.signal_duration
        opening = next((item for item in self.openings
                        if item.window.start <= bar.ts and now < item.window.end
                        and item.window.source in self.rules.entry_windows), None)
        if self.rules.inversion_mode is not None:
            if opening is None or not self.trade_day:
                self.inversions.clear()
            else:
                inverted = self.update_inversions(bar, now, opening, eligible and opening.window.source not in filled_windows)
                if inverted is not None or self.rules.inversion_mode == "only":
                    return inverted
        if not eligible or opening is None or opening.window.source in filled_windows:
            return None
        if not self.rules.liquidity_draw and opening.price is None:
            return None

        left, impulse, right = self.recent[-3], self.recent[-2], self.recent[-1]
        reentry_after = prior_window_exits.get(opening.window.source) if prior_window_exits is not None else None
        if reentry_after is not None and left.ts < reentry_after:
            return None
        if left.high < right.low:
            side, low, high = LONG, left.high, right.low
        elif right.high < left.low:
            side, low, high = SHORT, right.high, left.low
        else:
            return None
        morning_context = {}
        if self.rules.ny_pm_morning_range is not None and opening.window.source == "new_york_pm":
            morning_context = self.morning_range_context(side, impulse, right)
            if morning_context is None:
                return None
        range_context = {}
        if self.rules.opening_range_mode is not None:
            range_context = opening.range_context(side, impulse, right, self.rules.opening_range_mode)
            if range_context is None:
                return None
        if draw_mode == "window-external" and (opening.draw is None or opening.draw.side != -side):
            return None
        divergence = self.smt.latest_at(impulse.ts) if self.smt is not None else None
        if divergence is not None and divergence.side != side:
            return None
        if self.rules.smt_mode == "required" and divergence is None:
            return None
        pivot = None
        local_pivot = None
        sweep_bar = sweep_level = sweep = None
        if self.rules.liquidity_draw:
            # In the session FVG profile, displacement starts with the middle candle.
            first = left if requires_break else impulse
            if (not self.trade_day or first.ts < opening.window.start
                    or not impulse.low <= low < high <= impulse.high):
                return None
            if requires_break:
                high_pivot, low_pivot = self.known_swings[0]
                pivot = high_pivot if side == LONG else low_pivot
                if (pivot is None or side * (left.close - pivot) > 0 or side * (impulse.close - pivot) <= 0
                        or side * (right.close - pivot) <= 0):
                    return None
            elif self.rules.local_mss:
                local_pivot = self.local_breaks[0].get(side)
                if local_pivot is None or side * (right.close - local_pivot.price) <= 0:
                    return None
                pivot = local_pivot.price
            bias = side
        elif self.rules.daily_expansion_bias == "daily":
            bias = side
        elif self.rules.align_recent_hour:
            bias = right.close - self.recent[-self.hour_bars].open
        elif self.rules.align_prior_day:
            bias = self.prior_day_side
        else:
            bias = right.close - opening.price
        if side * (impulse.close - impulse.open) <= 0 or side * bias <= 0:
            return None
        prior_day = None
        if self.rules.daily_expansion_bias is not None or (self.rules.liquidity_draw and self.rules.align_prior_day):
            prior_day = self.prior_day
            if prior_day is None or prior_day.window.end > impulse.ts:
                return None
            if neutral_day:
                if opening.draw is None or opening.draw.side != -side or impulse.ts < opening.window.start:
                    return None
            elif prior_day.expansion_side != side:
                return None
        body_context = {}
        prior_hour = ()
        minimum_body = self.rules.minimum_impulse_body_pct
        maximum_body = self.rules.ny_am_max_impulse_body_pct if opening.window.source == "new_york_am" else None
        if minimum_body or maximum_body is not None:
            if len(self.recent) < self.hour_bars + 2:
                return None
            # Exclude both the displacement candle and the FVG confirmation candle.
            prior_hour = tuple(self.recent)[-self.hour_bars - 2:-2]
            reference_bodies = sorted(item.body for item in prior_hour)
            middle = self.hour_bars // 2
            twice_median = reference_bodies[middle - 1] + reference_bodies[middle]
            if impulse.body * 200 < twice_median * minimum_body:
                return None
            if maximum_body is not None and impulse.body * 200 > twice_median * maximum_body:
                return None
            body_context = {"displacement_body_ticks": impulse.body,
                            "displacement_reference_median_twice_ticks": twice_median}
            if maximum_body is not None:
                body_context["displacement_max_body_pct"] = maximum_body
        if lookback := self.rules.sweep_lookback_bars:
            delayed = self.rules.sweep_reclaim_bars > 1
            sweep = next((
                item for item in reversed(self.sweeps[side])
                if 0 < impulse.ts - item.penetration.ts <= lookback * self.signal_duration
                and item.reclaimed_at <= impulse.ts + (self.signal_duration if delayed else 0)
                and (not delayed or (side * (impulse.close - item.pool.price) > 0
                                     and side * (right.close - item.pool.price) > 0))
                and (local_pivot is None or local_pivot.confirmed_at <= item.penetration.ts)
            ), None)
            if sweep is None and (self.rules.sweep_entry is None
                                  or (neutral_day and self.rules.neutral_day_draw == "external-sweep")):
                return None
            if sweep is not None:
                sweep_bar, sweep_level = sweep.penetration, sweep.pool

        midpoint = self.rules.midpoint_entry
        if self.rules.sweep_entry == "sweep-near":
            midpoint = sweep is None
        elif self.rules.sweep_entry in ("sweep-midpoint", "sweep-ote"):
            midpoint = sweep is not None
        entry = fvg_entry(side, low, high, midpoint=midpoint)
        entry_mode = "midpoint" if midpoint else "near-edge"
        ote_context = {}
        if self.rules.sweep_entry == "sweep-ote" and sweep_bar is not None:
            if (ote := self.sweep_ote_entry(side, sweep_bar, low, high)) is not None:
                entry, leg_low, leg_high = ote
                entry_mode = "ote"
                ote_context = {"ote_leg_low_ticks": leg_low, "ote_leg_high_ticks": leg_high}
        if side * (right.close - entry) <= 0 or not self.gap_has_minimum_width(low, high, entry, neutral_day=neutral_day):
            return None
        dealing_range = self.prior_day if self.rules.prior_day_dealing_range else None
        if self.rules.prior_day_dealing_range and (
            dealing_range is None or dealing_range.window.end > impulse.ts
            or not dealing_range.low <= entry <= dealing_range.high
            or side * (2 * entry - dealing_range.high - dealing_range.low) >= 0
        ):
            return None

        hour = tuple(self.recent)[-self.hour_bars:]
        high_60m = max(item.high for item in hour)
        low_60m = min(item.low for item in hour)
        fvg_origin = min(left.low, impulse.low) if side == LONG else max(left.high, impulse.high)
        fvg_stop = self.rules.fvg_stop
        sweep_anchor = None
        if sweep_bar is not None and (self.rules.liquidity_draw or (fvg_stop is not None and fvg_stop.include_sweep)):
            leg = (item for item in self.recent if sweep_bar.ts <= item.ts <= impulse.ts)
            sweep_anchor = min(item.low for item in leg) if side == LONG else max(item.high for item in leg)
        if self.rules.liquidity_draw:
            range_anchor = fvg_origin if sweep_anchor is None else sweep_anchor
        else:
            range_anchor = low_60m if side == LONG else high_60m
        range_distance = max(ticks_for_bps(entry, self.rules.minimum_stop_bps),
                             side * (entry - range_anchor) + 1)
        range_stop = entry - side * range_distance
        framework_start = range_anchor if self.rules.liquidity_draw else entry
        requires_prior_draw = neutral_day or self.rules.liquidity_ladder or (
            self.rules.liquidity_draw and (not requires_break or draw_mode != "any")
        )
        level_cutoff = impulse.ts if requires_prior_draw else now
        draw = self.select_draw(side, entry, range_stop, framework_start, right.close, level_cutoff, now, opening,
                                displacement_open=impulse.ts, frozen_window=neutral_day)
        if draw is None:
            return None

        # Keep the target reference independent of the protective stop.
        reference_target = (draw.price if self.rules.liquidity_draw
                            else entry + side * ceil(range_distance * self.rules.final_target_r))
        final_target = reference_target
        second_draw = final_draw = None
        if self.rules.liquidity_ladder:
            if side * (reference_target - draw.price) > 0:
                second_draw = self.select_draw(
                    side, entry, range_stop, framework_start, right.close, level_cutoff, now, opening,
                    at_or_beyond=reference_target,
                )
            final_target = (second_draw or draw).price
        elif (extension := self.rules.final_draw_extension_bps) is not None:
            end = reference_target + side * (entry * extension // BASIS_POINTS)
            final_draw = self.select_draw(
                side, entry, range_stop, framework_start, right.close, impulse.ts, now, opening,
                at_or_beyond=reference_target, at_or_before=end,
            )
            if final_draw is not None:
                final_target = final_draw.price
        stop, stop_details = range_stop, {}
        if fvg_stop is not None:
            anchor, source = range_anchor, "hourly_range"
            if range_distance >= ticks_for_bps(entry, fvg_stop.wide_stop_bps):
                anchor, source = fvg_origin, "fvg"
                if fvg_stop.include_sweep and sweep_anchor is not None and side * (fvg_origin - sweep_anchor) > 0:
                    anchor, source = sweep_anchor, "sweep_leg"
                structural_distance = side * (entry - anchor) + 1 + ticks_for_bps(entry, fvg_stop.buffer_bps)
                floor = ticks_for_bps(entry, fvg_stop.minimum_bps)
                if (cap := fvg_stop.hour_range_cap_bps) is not None:
                    if not prior_hour:
                        if len(self.recent) < self.hour_bars + 2:
                            return None
                        prior_hour = tuple(self.recent)[-self.hour_bars - 2:-2]
                    prior_range = max(item.high for item in prior_hour) - min(item.low for item in prior_hour)
                    scaled_range = (prior_range * fvg_stop.hour_range_pct + 99) // 100
                    floor = max(floor, min(scaled_range, ticks_for_bps(entry, cap)))
                    stop_details.update(stop_prior_hour_range_ticks=prior_range, stop_floor_ticks=floor)
                stop = entry - side * max(structural_distance, floor)
            stop_details.update(stop_source=source, stop_anchor_ticks=anchor, baseline_stop_ticks=range_stop)
            if fvg_stop.include_sweep:
                stop_details.update(fvg_stop_origin_ticks=fvg_origin, sweep_leg_stop_anchor_ticks=sweep_anchor)
        if self.rules.fvg_failure_at_origin or self.rules.fvg_origin_structure_exit:
            stop_details["fvg_origin_ticks"] = fvg_origin
        partial = self.rules.scale_out and side * (final_target - draw.price) > 0
        target = draw.price if partial else final_target
        target_pool = final_draw if final_draw is not None and not partial else draw
        target_level = target_pool.level() if target == target_pool.price else None
        second_pool = second_draw or (final_draw if partial else None)
        setup = Setup(side, sweep_bar, high_60m, low_60m, pivot if pivot is not None else opening.price,
                      stop, target, sweep_level=sweep_level.level() if sweep_level is not None else None,
                      mss_close=impulse.ts + self.signal_duration if pivot is not None else None)
        deadline = self.position_end if self.rules.hold_minutes is None else now + self.rules.hold_minutes * MINUTE
        order_deadline = opening.window.end
        if (neutral_day or self.rules.liquidity_ladder or draw_mode != "any" or isinstance(draw, EqualDraw)
                or (target_pool is draw and target_level is not None)):
            order_deadline = min(order_deadline, draw.expires)
        if second_draw is not None:
            order_deadline = min(order_deadline, second_draw.expires)
        if final_draw is not None:
            order_deadline = min(order_deadline, final_draw.expires)
            if partial:
                order_deadline = min(order_deadline, draw.expires)
        return Signal(
            setup, now, low, high, entry, target_level,
            {
                "entry_window": opening.window.source,
                "entry_deadline_ms": order_deadline,
                "position_deadline_ms": deadline,
                **self.next_window_details(opening, deadline),
                **({"prior_window_exit_ms": reentry_after} if reentry_after is not None else {}),
                **({"overnight_review_ms": self.overnight_review} if self.overnight_review is not None else {}),
                "reference_open_ms": opening.reference_ms,
                "reference_open_ticks": opening.price,
                "displacement_open_ms": impulse.ts,
                **body_context,
                "draw_source": draw.source,
                "draw_ticks": draw.price,
                "draw_pivot_ms": draw.pivot,
                "draw_confirmed_ms": draw.confirmed,
                **(draw.audit_details() if isinstance(draw, EqualDraw) else {}),
                **range_context,
                **morning_context,
                **({"draw_selected_ms": opening.window.start, "draw_selection_open_ticks": opening.draw_open_price}
                   if neutral_day or draw_mode == "window-external" else {}),
                "final_target_ticks": final_target,
                **({"target_reference_ticks": reference_target, "draw_expires_ms": draw.expires}
                   if self.rules.liquidity_ladder else {}),
                **({"second_target_source": second_draw.source, "second_target_expires_ms": second_draw.expires}
                   if second_draw is not None else {}),
                **({"target_reference_ticks": reference_target, "final_target_source": final_draw.source,
                    "final_target_pivot_ms": final_draw.pivot, "final_target_confirmed_ms": final_draw.confirmed,
                    "final_target_expires_ms": final_draw.expires}
                   if final_draw is not None else {}),
                **({"smt_pivot_ms": divergence.pivot_ms, "smt_sweep_ms": divergence.sweep_ms,
                    "smt_confirmed_ms": divergence.confirmed_ms, "smt_btc_level_ticks": divergence.btc_level,
                    "smt_reference_level": divergence.reference_level,
                    "smt_reference_extreme": divergence.reference_extreme}
                   if divergence is not None else {}),
                **({"mss_pivot_open_ms": local_pivot.opened_at,
                    "mss_pivot_confirmed_ms": local_pivot.confirmed_at}
                   if local_pivot is not None else {}),
                **({"dealing_range_high_ticks": dealing_range.high,
                    "dealing_range_low_ticks": dealing_range.low,
                    "dealing_range_confirmed_ms": dealing_range.window.end}
                   if dealing_range is not None else {}),
                **({"bias_source": "neutral_day_window_draw" if neutral_day else "prior_day_expansion",
                    "bias_confirmed_ms": prior_day.window.end,
                    "bias_open_ticks": prior_day.opening, "bias_close_ticks": prior_day.closing,
                    "bias_high_ticks": prior_day.high, "bias_low_ticks": prior_day.low}
                   if prior_day is not None else {}),
                **({"draw_framework_ticks": side * (draw.price - framework_start)}
                   if self.rules.liquidity_draw else {}),
                **({"sweep_source": sweep.pool.source, "sweep_reclaimed_ms": sweep.reclaimed_at}
                   if sweep is not None else {}),
                **({"entry_fvg_mode": entry_mode} if self.rules.sweep_entry is not None else {}),
                **ote_context,
                **stop_details,
            },
            second_target_level=second_pool.level() if second_pool is not None else None,
            second_target_ticks=final_target if partial and second_pool is None else None,
        )

    def cancel(self, now: int, reason: str) -> None:
        # Setups are emitted atomically at the FVG close. Replay owns any pending order.
        pass


class SilverBulletReplay(Replay):
    minimum_net_r = None
    track_monthly = True

    def __init__(self, contract: Contract, costs: Costs, initial: Decimal,
                 silver_rules: SilverBulletRules = LIQUIDITY_DRAW_RULES, *,
                 cross_margin: CrossMarginSizing | None = None, reference: Reference | None = None) -> None:
        self.silver_rules = silver_rules
        self.protect_r = silver_rules.protect_entry_at_net_r
        self.first_take_pct = silver_rules.first_take_pct
        self.adjust_first_take_for_entry = silver_rules.adjust_first_take_for_entry
        self.unsplit_uses_second_target = silver_rules.unsplit_uses_second_target
        self.exit_structure_duration = silver_rules.exit_structure_minutes * MINUTE
        self.reference = reference
        if silver_rules.liquidity_draw:
            self.minimum_net_r = Decimal(1)
        elif silver_rules.minimum_entry_net_r is not None:
            self.minimum_net_r = silver_rules.minimum_entry_net_r
            self.use_split_reward_for_entry = True
        self.first_day = 0
        self.begin_risk_month(None)
        self.month_leverage_state: str | None = None
        self.run_peak_equity: Decimal | None = None
        self.account_dd_tripped = False
        self.account_dd_rearmed_at: Decimal | None = None
        self.fill_day: int | None = None
        self.window_fills: Counter[str] = Counter()
        self.window_exits: dict[str, int] = {}
        self.fvg_failure_streak = 0
        super().__init__(contract, costs, initial, cross_margin=cross_margin)

    def reset_structure(self) -> None:
        duration = self.silver_rules.signal_minutes * MINUTE
        self.signal_bars, self.fifteen = Aggregate(duration), Aggregate(FIFTEEN)
        self.signal_busy_at_open = False
        self.exit_bars = Aggregate(self.exit_structure_duration) if self.silver_rules.structural_exits else None
        self.exit_swings = Swings() if self.exit_bars is not None else None
        self.protection_position: Position | None = None
        self.protection_reference: StructurePivot | None = None
        self.entry_structure_references: dict[int, StructurePivot] = {}
        self.pending_structure_stop: StopAfterBreak | None = None
        self.previous_structure_break: StructureBreak | None = None
        self.fvg_failure_swings = Swings() if self.silver_rules.fvg_origin_structure_exit else None
        self.fvg_failure_position: Position | None = None
        self.fvg_failure_pivot: StructurePivot | None = None
        target_filter = (self.target_has_net_r
                         if self.silver_rules.liquidity_draw and not self.silver_rules.require_structure_break else None)
        self.strategy = SilverBulletStrategy(
            self.silver_rules, target_has_net_r=target_filter, reference=self.reference,
        )

    def target_has_net_r(self, side: int, entry: int, stop: int, target: int) -> bool:
        if stop <= 0:
            return False
        risk, reward, _ = self.planned_outcome(side, self.contract.price(entry), stop, self.contract.price(target))
        return reward > 0 and reward >= risk

    def run(self, bars: list[Bar], funding: dict[int, tuple[Decimal, Decimal]],
            warmup: int, start: int, end: int, *, finalize: bool = True) -> dict:
        self.first_day = start // DAY
        self.begin_risk_month(start)
        stats = super().run(bars, funding, warmup, start, end, finalize=finalize)
        calendar_days = (end - 1) // DAY - self.first_day + 1
        daily_openings = Counter(event["bar_open_ms"] // DAY for event in self.events if event["event"] == "entry")
        return {
            **stats,
            "calendar_days": calendar_days,
            "average_daily_openings": Decimal(stats["fills"]) / calendar_days,
            "days_with_openings": len(daily_openings),
            "max_daily_openings": max(daily_openings.values(), default=0),
        }

    def begin_risk_month(self, start: int | None) -> None:
        self.risk_month_start = start
        self.month_peak_pnl = Decimal(0)
        self.month_openings = 0
        self.month_target_locked = False
        self.month_leverage_state = None
        self.month_halted = False
        self.month_giveback_tripped = False
        self.month_win_disarmed = False
        self.pending_order_win_leveraged = False
        self.position_win_leveraged = False

    def scheduled_leverage(self) -> Decimal | None:
        """Month-to-date equity schedule for the cross-margin leverage (1-100x allowed)."""
        rules = self.silver_rules
        if (rules.monthly_loss_cut is None and rules.monthly_win_trigger is None) or (
            self.cross_margin is None
        ):
            return None
        opening = self.month_equity.get(self.risk_month_start)
        if opening is None or opening <= 0:
            return None
        pnl = self.cash - opening
        new_high = pnl > self.month_peak_pnl
        self.month_peak_pnl = max(self.month_peak_pnl, pnl)
        # 创新高重新升帆：亏损解除 disarm 后在基座杠杆修复至 PnL 新高，恢复 win 档。
        if (self.month_win_disarmed and self.silver_rules.monthly_win_rearm_on_high
                and new_high):
            self.month_win_disarmed = False
        # 账户级回撤降档：跨月持续，优先于月度调度。
        if rules.equity_dd_cut is not None:
            self.run_peak_equity = (self.cash if self.run_peak_equity is None
                                    else max(self.run_peak_equity, self.cash))
            if self.account_dd_tripped:
                if self.cash >= self.run_peak_equity * rules.equity_dd_rearm:
                    self.account_dd_tripped = False
                    self.account_dd_rearmed_at = self.cash
            elif self.cash <= self.run_peak_equity * (1 - rules.equity_dd_cut):
                self.account_dd_tripped = True
            if self.account_dd_tripped:
                return rules.monthly_cut_leverage
        pnl_fraction = pnl / opening
        if rules.monthly_loss_cut is not None and pnl_fraction <= -rules.monthly_loss_cut:
            return rules.monthly_cut_leverage
        # 峰值回撤降档：峰值曾升破 win 触发线后，自峰值回吐 monthly_giveback 比例即降档，
        # 且在 PnL 重新升破原峰值（新高）前保持降档，优先于 win 重新升档。
        if (rules.monthly_giveback is not None
                and self.month_peak_pnl >= opening * rules.monthly_win_trigger):
            if self.month_giveback_tripped or pnl <= self.month_peak_pnl * (1 - rules.monthly_giveback):
                self.month_giveback_tripped = True
                if not new_high:
                    return rules.monthly_cut_leverage
            self.month_giveback_tripped = False
        if (rules.monthly_win_trigger is not None and rules.monthly_win_leverage is not None
                and not self.month_win_disarmed
                and pnl_fraction >= rules.monthly_win_trigger):
            return rules.monthly_win_leverage
        return None

    def settle_win_leverage_rearm(self, trade: dict | None) -> None:
        """满帆一击：win 杠杆的仓净亏损平仓后，当月剩余时间不再升帆。"""
        if (self.silver_rules.monthly_win_loss_rearm and trade is not None
                and self.position_win_leveraged
                and trade.get("net_pnl_usdt") is not None and trade["net_pnl_usdt"] < 0
                and not self.month_win_disarmed):
            self.month_win_disarmed = True
            self.record("win_leverage_disarmed", trade.get("exit_ms", 0), trade.get("side"),
                        "win_loss_rearm", {
                            "signal_ms": trade.get("signal_ms"), "net_pnl_usdt": trade["net_pnl_usdt"],
                            "exit_reason": trade.get("exit_reason"),
                        })
        self.position_win_leveraged = False

    def apply_leverage_schedule(self) -> CrossMarginSizing | None:
        leverage = self.scheduled_leverage()
        if leverage is None or leverage == self.cross_margin.leverage:
            return None
        if self.account_dd_tripped:
            state = "dd_cut"
        elif leverage == self.silver_rules.monthly_cut_leverage:
            state = "cut"
        else:
            state = "win"
        if state != self.month_leverage_state:
            opening = self.month_equity.get(self.risk_month_start)
            self.record("leverage_scaled", getattr(self, "pending_order_ts", 0) or 0,
                        None, state, {
                            "month_start_ms": self.risk_month_start,
                            "opening_equity_usdt": opening, "cash_usdt": self.cash,
                            "leverage": leverage,
                        })
            self.month_leverage_state = state
        return replace(self.cross_margin, leverage=leverage)

    def make_order(self, signal: Signal) -> None:
        self.pending_order_ts = signal.confirmed
        super().make_order(signal)

    def size_order(self, entry: Decimal, entry_fee: Decimal,
                   risk_per_contract: Decimal) -> tuple[Decimal, str | None, dict]:
        margin = self.apply_leverage_schedule()
        effective = margin if margin is not None else self.cross_margin
        self.pending_order_win_leveraged = (
            self.silver_rules.monthly_win_leverage is not None
            and effective.leverage == self.silver_rules.monthly_win_leverage
        )
        if margin is None:
            return super().size_order(entry, entry_fee, risk_per_contract)
        original = self.cross_margin
        self.cross_margin = margin
        try:
            return super().size_order(entry, entry_fee, risk_per_contract)
        finally:
            self.cross_margin = original

    def mark_month_end(self, boundary: int, close: int) -> None:
        super().mark_month_end(boundary, close)
        if boundary % DAY == 0 and datetime.fromtimestamp(boundary // 1000, UTC).day == 1:
            self.begin_risk_month(boundary)

    def lock_month_if_met(self, now: int) -> None:
        rules = self.silver_rules
        trigger = (rules.monthly_lock_trigger if rules.monthly_lock_trigger is not None
                   else MIN_MONTHLY_NET_RETURN)
        if (self.month_target_locked or self.month_openings < rules.monthly_lock_min_openings
                or self.order is not None or self.position is not None):
            return
        opening_equity = self.month_equity.get(self.risk_month_start)
        if (opening_equity is not None and opening_equity > 0
                and self.cash - opening_equity >= opening_equity * trigger):
            self.month_target_locked = True
            self.record("month_locked", now, None, "performance_targets", {
                "month_start_ms": self.risk_month_start, "openings": self.month_openings,
                "opening_equity_usdt": opening_equity, "cash_usdt": self.cash,
                "trigger": trigger,
            })

    def risk_budget(self) -> Decimal:
        budget = super().risk_budget()
        trigger = self.silver_rules.monthly_profit_trigger
        opening_equity = self.month_equity.get(self.risk_month_start)
        if trigger is None or opening_equity is None:
            return budget
        pnl = self.cash - opening_equity
        self.month_peak_pnl = max(self.month_peak_pnl, pnl)
        if self.month_peak_pnl < opening_equity * trigger:
            return budget
        buffer = max(Decimal(0), pnl - self.month_peak_pnl * self.silver_rules.monthly_retained_gain)
        return min(budget, buffer * self.silver_rules.monthly_buffer_risk)

    def missing(self, first: int, next_available: int, start: int) -> None:
        super().missing(first, next_available, start)
        missed = [cut for cut in self.month_ends if first < cut <= next_available]
        if missed:
            self.begin_risk_month(max(missed))

    def execute(self, bar: Bar, funding: tuple[Decimal, Decimal] | None) -> None:
        order = self.order
        position = self.position
        position_order = position.order if position is not None else None
        pending = order or position_order
        details = pending.signal.model_details if pending is not None else None
        deadline = details["position_deadline_ms"] if details else None
        entry_deadline = details["entry_deadline_ms"] if details else None
        ttl = self.silver_rules.order_ttl_minutes
        if order is not None and ttl is not None:
            expires = order.signal.confirmed + ttl * MINUTE
            if bar.ts >= expires and (entry_deadline is None or expires < entry_deadline):
                self.cancel_order(bar.ts, "entry_expired")
                return
        if position is not None and details:
            review, policy = None, None
            if bar.ts == details.get("overnight_review_ms"):
                review, policy = "overnight_review", "protected"
            elif bar.ts == details.get("next_window_review_ms"):
                review, policy = "next_window_review", self.silver_rules.next_window_policy
            if review is not None:
                pnl = self.pnl_at_stop(position)
                flatten = policy == "flat" or pnl < 0
                self.record(review, bar.ts, position.order.signal.setup.side, "flatten" if flatten else "eligible", {
                    "signal_ms": position.order.signal.confirmed, "stop_ticks": position.stop,
                    "net_pnl_at_stop_usdt": pnl,
                })
                if flatten:
                    deadline = bar.ts
        count = self.counts["entry.filled"]
        super().execute(
            bar, funding,
            order_deadline=entry_deadline,
            deadline=deadline,
            post_only_entry=self.silver_rules.post_only_entry,
        )
        if order is not None and self.counts["entry.filled"] > count:
            self.month_openings += 1
            self.position_win_leveraged = self.pending_order_win_leveraged
            if details:
                if self.fill_day != bar.ts // DAY:
                    self.fill_day = bar.ts // DAY
                    self.window_fills.clear()
                window = details["entry_window"]
                self.window_fills[window] += 1
                if self.position is not None:
                    self.window_exits.pop(window, None)
        if (self.silver_rules.monthly_win_loss_rearm and self.position_win_leveraged
                and self.position is None):
            self.settle_win_leverage_rearm(self.trades[-1] if self.trades else None)
        if self.silver_rules.fvg_failure_closes:
            if self.position is not position:
                self.fvg_failure_streak = 0
            if self.position is not None and not self.silver_rules.fvg_failure_on_signal:
                self.check_fvg_failure(self.position, bar, MINUTE)
        if self.protect_r is not None and self.position is not None:
            self.protect_position(bar, self.protect_r)

    def protect_position(self, bar: Bar, trigger_r: Decimal) -> None:
        position = self.position
        assert position is not None
        signal = position.order.signal
        side, entry = signal.setup.side, signal.entry
        stop = position.stop
        if side * (bar.close - entry) < trigger_r * abs(entry - signal.setup.stop):
            return
        direction = ROUND_CEILING if side == LONG else ROUND_FLOOR
        maker, taker = self.costs.maker_bps / BASIS_POINTS, self.costs.taker_bps / BASIS_POINTS
        slip = self.costs.stop_slippage_bps / BASIS_POINTS
        fill = (entry * (1 + side * maker) / (1 - side * taker)).to_integral_value(rounding=direction)
        breakeven = int((fill / (1 - side * slip)).to_integral_value(rounding=direction))
        if side * (breakeven - stop) > 0:
            position.protection_stop = breakeven
            self.record("stop_moved", bar.ts + MINUTE, side, "protect_entry",
                        {"signal_ms": signal.confirmed, "stop_ticks": breakeven, "close_ticks": bar.close})

    def close(self, time: int, reason: str, ticks: int) -> None:
        super().close(time, reason, ticks)
        if self.silver_rules.max_entries_per_window > 1 and (window := self.trades[-1].get("entry_window")) is not None:
            self.window_exits[window] = time

    def pnl_at_stop(self, position: Position) -> Decimal:
        side = position.order.signal.setup.side
        stop = self.market_price(position.stop, side, self.costs.stop_slippage_bps)
        return self.pnl_at_exit_price(position, stop, self.costs.taker_bps)

    def pnl_at_exit_price(self, position: Position, exit_price: Decimal, fee_bps: Decimal) -> Decimal:
        signal = position.order.signal
        quantity = position.remaining * self.contract.btc_per_contract
        exit_fee = quantity * exit_price * fee_bps / BASIS_POINTS
        realized = position.first_exit
        realized_pnl = realized.gross - realized.fee if realized is not None else Decimal(0)
        gross = signal.setup.side * quantity * (exit_price - self.contract.price(signal.entry))
        return gross + realized_pnl + position.funding - position.entry_fee - exit_fee

    def check_fvg_failure(self, position: Position, bar: Bar, duration: int) -> None:
        signal = position.order.signal
        side = signal.setup.side
        if self.silver_rules.fvg_failure_at_origin:
            assert signal.model_details is not None
            boundary = signal.model_details["fvg_origin_ticks"]
        else:
            boundary = signal.fvg_low if side == LONG else signal.fvg_high
        if side * (bar.close - boundary) >= 0:
            self.fvg_failure_streak = 0
            return
        self.fvg_failure_streak += 1
        if self.fvg_failure_streak == self.silver_rules.fvg_failure_closes:
            position.market_exit_on_open = "fvg_failure"
            self.record("exit_scheduled", bar.ts + duration, side, "fvg_failure", {
                "signal_ms": signal.confirmed, "bar_open_ms": bar.ts, "fvg_boundary_ticks": boundary,
                "bar_duration_ms": duration, "close_ticks": bar.close, "consecutive_closes": self.fvg_failure_streak,
                "boundary_source": "origin" if self.silver_rules.fvg_failure_at_origin else "gap",
            })

    def check_fvg_origin_structure_exit(self, candle: Bar, swings: Swings) -> None:
        swing = swings.push(candle)
        position = self.position
        if position is not self.fvg_failure_position:
            self.fvg_failure_position = position
            self.fvg_failure_pivot = None
        if position is None or position.first_exit is not None or candle.ts < position.filled_at:
            return
        signal = position.order.signal
        side = signal.setup.side
        far = signal.fvg_low if side == LONG else signal.fvg_high
        assert signal.model_details is not None
        origin = signal.model_details["fvg_origin_ticks"]
        duration = self.signal_bars.duration
        now = candle.ts + duration
        pivot = self.fvg_failure_pivot
        if pivot is not None and side * (candle.close - pivot.price) < 0:
            self.fvg_failure_pivot = None
            if (side * (candle.close - origin) < 0 and side * (candle.close - candle.open) < 0
                    and position.market_exit_on_open is None):
                position.market_exit_on_open = "fast_fvg_failure"
                self.record("exit_scheduled", now, side, "fast_fvg_failure", {
                    "signal_ms": signal.confirmed, "fill_ms": position.filled_at,
                    "failure_pivot_open_ms": pivot.opened_at, "failure_pivot_confirmed_ms": pivot.confirmed_at,
                    "failure_pivot_ticks": pivot.price, "failure_boundary_ticks": origin,
                    "bar_open_ms": candle.ts, "bar_duration_ms": duration,
                    "open_ticks": candle.open, "close_ticks": candle.close,
                })
        if swing is not None:
            center, high, low = swing
            if center.ts >= position.filled_at and (low if side == LONG else high):
                level = center.low if side == LONG else center.high
                if side * (level - far) >= 0:
                    self.fvg_failure_pivot = StructurePivot(level, center.ts, now)

    def move_structure_stop(self, position: Position, stop: StructurePivot, candle: Bar,
                            reference: StructurePivot | None = None, break_candle: Bar | None = None) -> None:
        signal = position.order.signal
        side = signal.setup.side
        if stop.price <= 0 or side * (stop.price - position.stop) <= 0 or side * (candle.close - stop.price) <= 0:
            return
        details = {"signal_ms": signal.confirmed, "pivot_open_ms": stop.opened_at, "close_ticks": candle.close,
                   "pivot_confirmed_ms": stop.confirmed_at, "previous_stop_ticks": position.stop,
                   "stop_ticks": stop.price}
        if reference is not None:
            details.update(break_pivot_open_ms=reference.opened_at,
                           break_pivot_confirmed_ms=reference.confirmed_at, break_level_ticks=reference.price,
                           break_open_ms=candle.ts if break_candle is None else break_candle.ts)
            if self.silver_rules.seed_stop_reference and reference.confirmed_at <= position.filled_at:
                details["entry_structure_reference"] = True
        if break_candle is not None:
            details["break_close_ticks"] = break_candle.close
            if self.silver_rules.stop_break_during_confirmation == "protected":
                exit_price = self.market_price(stop.price, side, self.costs.stop_slippage_bps)
                net_at_stop = self.pnl_at_exit_price(position, exit_price, self.costs.taker_bps)
                if net_at_stop < 0:
                    return
                details["net_pnl_at_new_stop_usdt"] = net_at_stop
        position.protection_stop = stop.price
        self.record("stop_moved", candle.ts + self.exit_structure_duration, side,
                    "structure_break" if reference is not None else "structure", details)

    def update_confirmed_stop(self, candle: Bar, stop: StructurePivot | None,
                              opposing: StructurePivot | None) -> None:
        position = self.position
        if position is not self.protection_position:
            self.protection_position = position
            self.protection_reference = None
            self.pending_structure_stop = None
            self.previous_structure_break = None
            if self.silver_rules.seed_stop_reference and position is not None:
                signal = position.order.signal
                side = signal.setup.side
                latest = self.entry_structure_references.get(side)
                if (latest is not None and 0 <= position.filled_at - latest.confirmed_at <= 60 * MINUTE
                        and side * (latest.price - signal.entry) > 0):
                    self.protection_reference = latest
        if position is None:
            return
        side = position.order.signal.setup.side
        prior = self.protection_reference
        if stop is not None and prior is not None and prior.opened_at < stop.opened_at:
            self.pending_structure_stop = StopAfterBreak(stop, prior) if side * (stop.price - position.stop) > 0 else None

        if (stop is not None and prior is None and (broken := self.previous_structure_break) is not None
                and broken.candle.ts + self.exit_structure_duration == candle.ts
                and broken.reference.opened_at < stop.opened_at < broken.candle.ts
                and side * (candle.close - broken.reference.price) > 0):
            self.move_structure_stop(position, stop, candle, broken.reference, broken.candle)

        if (pending := self.pending_structure_stop) is not None:
            extreme = candle.low if side == LONG else candle.high
            if side * (extreme - pending.stop.price) <= 0:
                self.pending_structure_stop = None
            elif side * (candle.close - pending.reference.price) > 0:
                self.move_structure_stop(position, pending.stop, candle, pending.reference)
                self.pending_structure_stop = None

        self.previous_structure_break = None
        if prior is not None and side * (candle.close - prior.price) > 0:
            if self.silver_rules.stop_break_during_confirmation:
                self.previous_structure_break = StructureBreak(prior, candle)
            self.protection_reference = None
        if opposing is not None:
            self.protection_reference = opposing

    def update_structural_exits(self, bar: Bar) -> None:
        assert self.exit_bars is not None and self.exit_swings is not None
        candle = self.exit_bars.push(bar)
        if candle is None:
            return
        swing = self.exit_swings.push(candle)
        # A new position can only seed from references known at the preceding close.
        self.on_exit_structure(candle, swing)
        if self.silver_rules.seed_stop_reference:
            self.update_entry_references(candle, swing)

    def on_exit_structure(self, candle: Bar, swing: tuple[Bar, bool, bool] | None) -> None:
        position = self.position
        if swing is None or position is None or swing[0].ts < position.filled_at:
            if self.silver_rules.confirmed_structure_stop:
                self.update_confirmed_stop(candle, None, None)
            return
        center, high, low = swing
        signal = position.order.signal
        side = signal.setup.side
        now = candle.ts + self.exit_structure_duration
        details = {"signal_ms": signal.confirmed, "pivot_open_ms": center.ts, "pivot_confirmed_ms": now,
                   "close_ticks": candle.close}
        stop_swing, target_swing = (low, high) if side == LONG else (high, low)
        stop = StructurePivot((center.low if side == LONG else center.high) - side, center.ts, now) if stop_swing else None
        target = center.high if side == LONG else center.low
        if self.silver_rules.confirmed_structure_stop:
            opposing = StructurePivot(target, center.ts, now) if target_swing else None
            self.update_confirmed_stop(candle, stop, opposing)
        elif stop is not None:
            self.move_structure_stop(position, stop, candle)

        if not target_swing:
            return
        if position.order.first_take_quantity:
            # The first limit stays at the original liquidity level. Only subsequent pivots can move the remainder.
            first_exit = position.first_exit
            if first_exit is None or center.ts < first_exit.time or side * (target - signal.target) <= 0:
                return
            details["partial_exit_ms"] = first_exit.time
        # Both right-side candles have stayed short of this swing by strict pivot confirmation.
        previous = position.target
        if (side * (target - candle.close) <= 0 or side * (previous - target) <= 0
                or side * (target - signal.entry) <= 0):
            return
        details.update(previous_target_ticks=previous, target_ticks=target)
        pnl_at_stop = None
        if self.silver_rules.target_uses_current_risk:
            pnl_at_stop = self.pnl_at_stop(position)
            pnl_at_target = self.pnl_at_exit_price(position, self.contract.price(target), self.costs.maker_bps)
            details.update(stop_ticks=position.stop, net_pnl_at_stop_usdt=pnl_at_stop,
                           net_pnl_at_target_usdt=pnl_at_target)
            if pnl_at_target <= 0 or pnl_at_target < -pnl_at_stop:
                self.record("target_kept", now, side, "current_net_risk", details)
                return
            if (initial_r := self.silver_rules.target_min_initial_r) is not None:
                floor = position.order.expected_risk * initial_r
                details["min_net_pnl_at_target_usdt"] = floor
                if pnl_at_target < floor:
                    self.record("target_kept", now, side, "initial_r_floor", details)
                    return
        elif not self.target_has_net_r(side, signal.entry, signal.setup.stop, target):
            return
        if self.silver_rules.target_requires_protected_stop:
            if pnl_at_stop is None:
                pnl_at_stop = self.pnl_at_stop(position)
            details.update(stop_ticks=position.stop, net_pnl_at_stop_usdt=pnl_at_stop)
            if pnl_at_stop < 0:
                self.record("target_kept", now, side, "stop_not_protected", details)
                return
        position.target_override = target
        self.record("target_moved", now, side, "structure", details)

    def update_entry_references(self, candle: Bar, swing: tuple[Bar, bool, bool] | None) -> None:
        refs = self.entry_structure_references
        for side, pivot in tuple(refs.items()):
            if side * (candle.close - pivot.price) > 0:
                del refs[side]
        if swing is not None:
            center, high, low = swing
            confirmed = candle.ts + self.exit_structure_duration
            if high:
                refs[LONG] = StructurePivot(center.high, center.ts, confirmed)
            if low:
                refs[SHORT] = StructurePivot(center.low, center.ts, confirmed)

    def update_strategy(self, bar: Bar, enabled: bool, busy_at_open: bool) -> None:
        if enabled and self.silver_rules.lock_monthly_targets:
            self.lock_month_if_met(bar.ts + MINUTE)
        if self.exit_bars is not None:
            self.update_structural_exits(bar)
        if bar.ts % self.signal_bars.duration == 0:
            self.signal_busy_at_open = busy_at_open
        higher = self.fifteen.push(bar)
        signal_bar = self.signal_bars.push(bar)
        if signal_bar is None:
            return
        if self.fvg_failure_swings is not None:
            self.check_fvg_origin_structure_exit(signal_bar, self.fvg_failure_swings)
        if (self.silver_rules.fvg_failure_on_signal and (position := self.position) is not None
                and signal_bar.ts >= position.filled_at):
            self.check_fvg_failure(position, signal_bar, self.signal_bars.duration)

        day = signal_bar.ts // DAY
        if self.fill_day != day:
            self.fill_day = day
            self.window_fills.clear()
        quota = day - self.first_day + 1
        quota_applies = self.silver_rules.accrue_daily_quota and not self.silver_rules.liquidity_draw
        if (self.silver_rules.monthly_loss_cut is not None
                and self.silver_rules.monthly_halt_after_loss_cut and not self.month_halted):
            opening = self.month_equity.get(self.risk_month_start)
            if opening and opening > 0 and self.cash - opening <= -opening * self.silver_rules.monthly_loss_cut:
                self.month_halted = True
                self.record("month_halted", signal_bar.ts + self.signal_bars.duration, None,
                            "loss_cut", {"month_start_ms": self.risk_month_start,
                                         "opening_equity_usdt": opening, "cash_usdt": self.cash})
        eligible = (enabled and not self.month_target_locked and not self.month_halted
                    and not self.signal_busy_at_open
                    and self.order is None and self.position is None
                    and (not quota_applies or self.counts["entry.filled"] < quota)
                    and self.window_fills.total() < self.silver_rules.daily_cap)
        cap = self.silver_rules.max_entries_per_window
        filled = {name for name, count in self.window_fills.items() if count >= cap}
        previous_exits = None
        if cap > 1 and self.window_fills:
            previous_exits = {name: self.window_exits[name] for name in self.window_fills if name in self.window_exits}
            filled.update(self.window_fills.keys() - previous_exits.keys())
        signal = self.strategy.on_bar(signal_bar, higher, eligible=eligible, filled_windows=filled,
                                      prior_window_exits=previous_exits)
        if signal is not None:
            self.make_order(signal)
