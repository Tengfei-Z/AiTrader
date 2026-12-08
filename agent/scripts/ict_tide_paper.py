"""ICT Tide 实时模拟盘 runner。

用 OKX 已确认 1 分钟 K 线驱动常驻 SilverBulletReplay（默认满帆规则），
把策略事件镜像到 OKX 模拟盘（OKX_USE_SIMULATED=true，需在 .env 配置模拟盘 API）：
- fvg.order_placed   -> Post Only 限价挂单 + 独立止损触发单（reduce-only）
- order_cancelled.*  -> 撤销挂单
- entry.filled       -> 确认成交
- stop_moved         -> 撤旧止损、按新止损重挂
- target_moved       -> 撤旧止盈、按新目标重挂（reduce-only 限价）
- exit.*             -> 清理算法单
- leverage_scaled    -> 记录月内杠杆调度

状态可重启：重启后按 last_bar_ms 增量重放分钟线，replay 状态确定性重建。

用法：
  agent/.venv/bin/python -m agent.scripts.ict_tide_paper                 # 下单到模拟盘
  agent/.venv/bin/python -m agent.scripts.ict_tide_paper --no-orders     # 试运行，只记录信号
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
from decimal import Decimal
import json
import os
from pathlib import Path

import httpx

from ..backtest.ict import MINUTE, Bar
from ..backtest.replay import Contract, Costs, CrossMarginSizing
from ..backtest.silver_bullet import (
    ICT_TIDE_RULES, MANFAN_RULES, NEON_STAR_GUARDED_RULES, SilverBulletReplay,
)
from ..core.config import get_settings
from ..core.okx_client import OKXClient

# 国际链路不稳：读取 .env 的 PROXY_URL（本机代理），所有 OKX 请求走代理隧道。
# httpx trust_env 默认开启，环境变量需在创建 client 前写入。
from dotenv import load_dotenv as _load_dotenv
_load_dotenv(Path(__file__).resolve().parents[2] / ".env")
_proxy = os.environ.get("PROXY_URL") or os.environ.get("HTTPS_PROXY")
if _proxy:
    os.environ["HTTPS_PROXY"] = _proxy
    os.environ["HTTP_PROXY"] = _proxy
from .ict_tide_alert import alert as tide_alert

BASE_URL = os.environ.get("OKX_BASE_URL", "https://www.okx.com")
# OKX 官方备用域名：主域名不可达时自动切换（行情接口无需鉴权，域名间数据一致）。
FALLBACK_URLS = [
    BASE_URL,
    "https://aws.okx.com",
    "https://www.okx.cn",
    "https://app.okx.com",
]
STATE_PATH = Path("log/ict-tide-paper/state.json")
EVENT_LOG = Path("log/ict-tide-paper/events.jsonl")
INST_ID = "BTC-USDT-SWAP"


def utc_ms() -> int:
    return int(datetime.now(tz=UTC).timestamp() * 1000)


def iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=UTC).isoformat()


async def fetch_confirmed_candles(client: httpx.AsyncClient, begin: int) -> list[list]:
    """自 begin（含）至今的全部已确认 1 分钟 K 线，升序。

    路径容灾：代理客户端的 4 个域名全部失败后，自动改用直连重试一轮
    （TUN 模式下直连流量会被透明接管；系统代理模式下直连 OKX 不可达则留待下轮）。
    """
    rows: dict[int, list] = {}
    cursor = utc_ms() + MINUTE
    domains = list(dict.fromkeys(FALLBACK_URLS))

    async def try_domains(http: httpx.AsyncClient) -> list | None:
        nonlocal cursor
        while cursor > begin and len(rows) < 60_000:
            page = None
            for domain in domains:
                try:
                    response = (await http.get(f"{domain}/api/v5/market/history-candles", params={
                        "instId": INST_ID, "bar": "1m", "limit": 300, "after": cursor,
                    }, timeout=8)).json()
                except (httpx.HTTPError, OSError):
                    continue
                if response.get("code") == "0" and response.get("data"):
                    page = response["data"]
                    break
            if not page:
                return None
            for row in page:
                ts = int(row[0])
                if begin <= ts < cursor and row[-1] == "1":
                    rows[ts] = row
            oldest = min(int(row[0]) for row in page)
            if oldest >= cursor:
                return None
            cursor = oldest
        return rows

    result = await try_domains(client)
    if result is None or len(result) == 0:
        # 代理路径全失败 → 直连重试（绕过 HTTPS_PROXY，TUN 模式下透明接管）
        async with httpx.AsyncClient(timeout=12, headers={"User-Agent": "Mozilla/5.0"},
                                     trust_env=False) as direct:
            result = await try_domains(direct)
    return [result[ts] for ts in sorted(result)] if result else []


def bar_from_row(row: list, tick: Decimal) -> Bar:
    ts = int(row[0])
    ticks = [int(Decimal(price) / tick) for price in row[1:5]]
    return Bar(ts, *ticks)


def ticks_to_price(ticks: int, tick_sz: Decimal) -> str:
    return format((Decimal(ticks) * tick_sz).normalize(), "f")


def paper_exposure(replay: SilverBulletReplay) -> dict:
    position = replay.position
    order = position.order if position is not None else replay.order
    if order is None:
        return {"kind": "flat"}
    signal = order.signal
    tick = replay.contract.tick
    return {
        "kind": "position" if position is not None else "order",
        "side": "long" if signal.setup.side == 1 else "short",
        "contracts": str(position.remaining if position is not None else order.quantity),
        "entry_price": ticks_to_price(signal.entry, tick),
        "stop_price": ticks_to_price(position.stop if position is not None else signal.setup.stop, tick),
        "target_price": ticks_to_price(position.target if position is not None else order.initial_target, tick),
    }


class TideMirror:
    """把 replay 事件镜像到 OKX 模拟盘。"""

    def __init__(self, okx: OKXClient, contract: dict, *, place_orders: bool, pos_mode: str,
                 mirror_start_ts: int, profile: str = "ict-tide") -> None:
        self.okx = okx
        self.contract = contract
        self.place_orders = place_orders
        self.pos_mode = pos_mode  # net_mode / long_short_mode
        self.mirror_start_ts = mirror_start_ts
        self.tick_sz = Decimal(contract["tickSz"])
        self.pending: int | None = None
        self.demo_order_id: str | None = None
        self.sl_algo_id: str | None = None
        self.profile = profile
        self.lever = None  # 运行时由 runner 注入当前基座杠杆
        self.log = EVENT_LOG.open("a")

    def record(self, payload: dict) -> None:
        payload["ts_ms"] = utc_ms()
        payload["profile"] = self.profile
        line = json.dumps(payload, ensure_ascii=False, default=str)
        self.log.write(line + "\n")
        self.log.flush()
        print(line, flush=True)

    async def _place(self, body: dict) -> str | None:
        if not self.place_orders:
            return None
        try:
            response = await self.okx.place_order(body)
        except Exception as error:  # noqa: BLE001 -- 镜像失败需留痕并继续仿真
            self.record({"mirror": "order_rejected", "error": str(error), "body": body})
            return None
        rows = response.get("data") or []
        return rows[0].get("ordId") if rows else None

    async def _cancel_order(self) -> None:
        if self.place_orders and self.demo_order_id:
            try:
                await self.okx.cancel_order(inst_id=INST_ID, order_id=self.demo_order_id)
            except Exception as error:  # noqa: BLE001
                self.record({"mirror": "cancel_failed", "error": str(error)})
        self.demo_order_id = None

    async def _cancel_sl(self) -> None:
        if self.place_orders and self.sl_algo_id:
            body = [{"instId": INST_ID, "algoId": self.sl_algo_id}]
            try:
                await self.okx._request("POST", "/api/v5/trade/cancel-algos", body=body)  # noqa: SLF001
            except Exception as error:  # noqa: BLE001
                self.record({"mirror": "cancel_sl_failed", "error": str(error)})
        self.sl_algo_id = None

    def _pos_side(self, replay: SilverBulletReplay) -> tuple[str, str]:
        """返回 (side, pos_side|None)：净持仓模式省略 posSide。"""
        side = replay.position.order.signal.setup.side
        order_side = "sell" if side == 1 else "buy"
        if self.pos_mode == "long_short_mode":
            return order_side, ("long" if side == 1 else "short")
        return order_side, None

    async def _replace_sl(self, replay: SilverBulletReplay) -> None:
        await self._cancel_sl()
        position = replay.position
        if position is None or not self.place_orders:
            return
        side, pos_side = self._pos_side(replay)
        body = [{
            "instId": INST_ID, "tdMode": "cross", "side": side,
            "ordType": "trigger", "sz": str(position.remaining),
            "triggerPx": ticks_to_price(position.stop, self.tick_sz),
            "orderPx": "-1", "reduceOnly": True,
        }]
        if pos_side:
            body[0]["posSide"] = pos_side
        try:
            response = await self.okx._request("POST", "/api/v5/trade/order-algo", body=body)  # noqa: SLF001
        except Exception as error:  # noqa: BLE001
            self.record({"mirror": "sl_failed", "error": str(error)})
            return
        data = response.get("data") or []
        if response.get("code") == "0" and data and data[0].get("sCode") in ("0", 0):
            self.sl_algo_id = data[0]["algoId"]
        self.record({"mirror": "sl_placed", "stop": ticks_to_price(position.stop, self.tick_sz),
                     "algoId": self.sl_algo_id})

    async def handle_events(self, replay: SilverBulletReplay, start_index: int) -> None:
        for index, event in enumerate(replay.events[start_index:], start=start_index):
            kind, reason = event["event"], event["reason"]
            try:
                # 重启重建产生的历史事件只留痕，不镜像下单（窗口已过，价格已失效）。
                if event.get("time_ms", 0) and event["time_ms"] < self.mirror_start_ts - 60_000:
                    self.record({"mirror": "stale_skipped", "event": kind, "reason": reason,
                                 "event_time": event.get("time_ms")})
                    continue
                await self._handle_event(replay, index, event, kind, reason)
            except Exception as error:  # noqa: BLE001 -- 单个事件镜像失败不中断实测
                self.record({"mirror": "event_failed", "event": kind, "reason": reason,
                             "error": str(error)})

    def _entry_sides(self, event_side: str) -> tuple[str, str | None]:
        pos_side = "long" if event_side == "long" else "short"
        side = "buy" if pos_side == "long" else "sell"
        if self.pos_mode == "long_short_mode":
            return side, pos_side
        return side, None

    async def _handle_event(self, replay: SilverBulletReplay, index: int,
                            event: dict, kind: str, reason: str) -> None:
        if kind == "fvg" and reason == "order_placed":
            await self._cancel_order()
            await self._cancel_sl()
            self.pending = None
            contracts = Decimal(event["contracts"])
            if event.get("first_take_contracts"):
                contracts -= Decimal(event["first_take_contracts"])
            side, pos_side = self._entry_sides(event["side"])
            entry_px = ticks_to_price(event["entry_ticks"], self.tick_sz)
            body = {
                "instId": INST_ID, "tdMode": "cross", "side": side,
                "ordType": "post_only",
                "sz": str(contracts), "px": entry_px,
            }
            if pos_side:
                body["posSide"] = pos_side
            self.demo_order_id = await self._place(body)
            self.pending = event["time_ms"]
            self.record({"mirror": "entry_order", "signal_ms": event["time_ms"], "side": event["side"],
                         "ordId": self.demo_order_id, "px": entry_px, "sz": str(contracts),
                         "paper_contracts": str(event["contracts"]),
                         "stop_ticks": event["stop_ticks"], "target_ticks": event.get("target_ticks")})
        elif kind == "order_cancelled" and self.pending == event.get("signal_ms"):
            await self._cancel_order()
            self.pending = None
            self.record({"mirror": "entry_cancelled", "signal_ms": event.get("signal_ms"),
                         "reason": reason})
        elif kind == "entry" and reason == "filled":
            self.pending = None
            self.demo_order_id = None
            await self._replace_sl(replay)
            self.record({"mirror": "entry_filled", "signal_ms": event["signal_ms"]})
        elif kind == "stop_moved":
            await self._replace_sl(replay)
        elif kind == "exit":
            await self._cancel_sl()
            self.record({"mirror": "exit", "reason": reason,
                         "net_pnl_usdt": str(event.get("net_pnl_usdt", ""))})
        elif kind == "leverage_scaled":
            self.record({"mirror": "leverage_scaled", "reason": reason,
                         "leverage": str(event.get("leverage", ""))})
        elif kind in ("win_leverage_disarmed", "month_locked", "month_halted"):
            self.record({"mirror": kind, "reason": reason})
        elif kind == "position_censored":
            await self._cancel_order()
            await self._cancel_sl()
            self.record({"mirror": "censored", "reason": reason})


STRATEGY_PROFILES = {
    "ict-tide": (ICT_TIDE_RULES, Decimal(10)),
    "manfan": (MANFAN_RULES, Decimal(7)),
    "neon-star-guarded": (NEON_STAR_GUARDED_RULES, Decimal(10)),
}


def run_replay(replay: SilverBulletReplay, bars: list[Bar], enabled_from: int) -> None:
    for bar in bars:
        busy = replay.order is not None or replay.position is not None
        replay.execute_minute(bar, None)
        replay.update_strategy(bar, bar.ts >= enabled_from, busy)

async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", choices=sorted(STRATEGY_PROFILES), default=None,
                        help="策略档位（缺省读取 desired_profile.json，再缺省 manfan）")
    parser.add_argument("--paper-equity", type=Decimal, default=Decimal(10_000))
    parser.add_argument("--warmup-days", type=int, default=21)
    parser.add_argument("--leverage", type=Decimal, default=None,
                        help="覆盖策略默认基座杠杆（manfan=7X，ict-tide/neon-star-guarded=10X）")
    parser.add_argument("--no-orders", action="store_true", help="试运行：只记录信号，不向模拟盘下单")
    parser.add_argument("--poll-seconds", type=float, default=15.0)
    args = parser.parse_args()

    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    EVENT_LOG.parent.mkdir(parents=True, exist_ok=True)
    state = json.loads(STATE_PATH.read_text()) if STATE_PATH.exists() else {}
    if args.profile is None:
        # 后端/前端切换策略时写入 desired_profile.json，launchd 重启后生效。
        desired = STATE_PATH.parent / "desired_profile.json"
        args.profile = "manfan"
        if desired.exists():
            try:
                wanted = json.loads(desired.read_text()).get("profile")
                if wanted in STRATEGY_PROFILES:
                    args.profile = wanted
            except json.JSONDecodeError:
                pass
    last_ts: int | None = state.get("last_bar_ms")
    warmup_begin = utc_ms() - args.warmup_days * 86_400_000
    warmup_begin -= warmup_begin % MINUTE

    async with httpx.AsyncClient(base_url=BASE_URL, timeout=20,
                                 headers={"User-Agent": "Mozilla/5.0"}) as public:
        spec_response = (await public.get("/api/v5/public/instruments",
                                          params={"instType": "SWAP", "instId": INST_ID})).json()
        contract = spec_response["data"][0]
        tiers = (await public.get("/api/v5/public/position-tiers", params={
            "instType": "SWAP", "tdMode": "cross", "instFamily": "BTC-USDT"})).json()["data"]

    tick = Decimal(contract["tickSz"])
    contract_spec = Contract(tick, Decimal(contract["lotSz"]), Decimal(contract["minSz"]),
                             Decimal(contract["ctVal"]) * Decimal(contract["ctMult"]))
    default_lever = STRATEGY_PROFILES[args.profile][1]
    base_lever = args.leverage if args.leverage is not None else default_lever
    profile_rules = STRATEGY_PROFILES[args.profile][0]
    margin = CrossMarginSizing.from_position_tiers(base_lever, tiers)
    replay = SilverBulletReplay(contract_spec, Costs(), args.paper_equity, profile_rules,
                                cross_margin=margin)

    settings = get_settings()
    execution_mode = "paper" if args.no_orders else "demo" if settings.okx_use_simulated else "live"
    runner_pid = os.getpid()
    state_tmp = STATE_PATH.with_suffix(f".{runner_pid}.tmp")
    print(f"OKX simulated={settings.okx_use_simulated} orders={'OFF(试运行)' if args.no_orders else 'ON'}",
          flush=True)
    # 服务启动系统通知（launchd 启动/重启时用户可见）。
    try:
        from .ict_tide_alert import notify_macos
        notify_macos("ICT Tide 模拟盘已启动",
                     f"策略 {args.profile} · 基座 {base_lever}X · 纸面权益 {args.paper_equity} USDT")
    except Exception as error:  # noqa: BLE001 -- 通知失败不阻断交易
        print(f"启动通知失败: {error}", flush=True)
    okx = OKXClient()
    mirror_start_ts = utc_ms()
    pos_mode = "net_mode"
    if not args.no_orders:
        try:
            config = await okx._request("GET", "/api/v5/account/config")  # noqa: SLF001
            pos_mode = (config.get("data") or [{}])[0].get("posMode", "net_mode")
        except Exception as error:  # noqa: BLE001
            print(f"警告：无法读取账户模式（{error}），按净持仓处理", flush=True)
    mirror = TideMirror(okx, contract, place_orders=not args.no_orders, pos_mode=pos_mode,
                        mirror_start_ts=mirror_start_ts, profile=args.profile)
    # 跨重启连续性：恢复上次纸面权益（连续复利不断裂）。
    restored_equity = state.get("equity")
    persisted_month = None
    if restored_equity is not None and state.get("risk_month_start") is not None:
        replay.cash = Decimal(str(restored_equity))
        persisted_month = {
            "risk_month_start": int(state["risk_month_start"]),
            "month_opening_equity": state.get("month_opening_equity"),
            "month_openings": int(state.get("month_openings", 0)),
            "month_halted": bool(state.get("month_halted", False)),
            "month_target_locked": bool(state.get("month_target_locked", False)),
            "month_leverage_state": state.get("month_leverage_state"),
            "month_peak_pnl": state.get("month_peak_pnl", "0"),
        }
        print(f"已恢复上次纸面权益 {restored_equity} USDT（月度状态一并恢复）", flush=True)
    if not args.no_orders:
        try:
            await okx.set_leverage(lever=str(base_lever), mgn_mode="cross", inst_id=INST_ID)
            mirror.lever = str(base_lever)
            mirror.record({"mirror": "set_leverage", "lever": str(base_lever)})
        except Exception as error:  # noqa: BLE001 -- 白名单/凭证问题不阻断纸面实测
            mirror.record({"mirror": "set_leverage_failed", "error": str(error)})
            print(f"警告：模拟盘杠杆设置失败（{error}）；继续以纸面模式运行", flush=True)

    net_fail_count = 0          # 连续网络异常轮数
    outage_start_ms = 0         # 本次网络异常开始时刻
    outage_alerted = False      # 本次中断是否已发过告警
    last_outage_alert_ms = 0    # 上次告警时间（30 分钟重复提醒）
    month_restored = [False]    # 持久化月度状态是否已回填
    OUTAGE_ALERT_AFTER_MS = 5 * 60 * 1000   # 中断持续超过 5 分钟才提醒
    OUTAGE_RE_ALERT_MS = 30 * 60 * 1000     # 持续中断每 30 分钟重复提醒

    # 主循环：每轮拉取「预热窗（首轮）或自上次进度（后续）」的已确认分钟线，
    # 处理、镜像、持久化。重启时总是重建 21 天结构，仅对超出 last_bar_ms 的分钟启用。
    # 网络异常不终止 runner（下一轮重试）；启动前发生的历史事件不镜像下单。
    mirror_start_ts = utc_ms()
    poll_begin = warmup_begin if last_ts is None else last_ts + MINUTE
    while True:
        try:
            async with httpx.AsyncClient(base_url=BASE_URL, timeout=20,
                                         headers={"User-Agent": "Mozilla/5.0"}) as public:
                rows = await fetch_confirmed_candles(public, poll_begin)
            if rows:
                bars = [bar_from_row(row, tick) for row in rows]
                new_bar = last_ts is None or bars[-1].ts > last_ts
                if new_bar:
                    first_day = bars[0].ts // 86_400_000 * 86_400_000
                    if replay.month_equity.get(first_day) is None:
                        replay.begin_risk_month(first_day)
                        replay.month_equity[first_day] = args.paper_equity
                    enabled_from = last_ts if last_ts is not None else bars[-1].ts
                    start_index = len(replay.events)
                    run_replay(replay, bars, enabled_from=enabled_from)
                    await mirror.handle_events(replay, start_index)
                    last_ts = bars[-1].ts
                    equity = replay.equity_at_close(bars[-1].close)
                    state_tmp.write_text(json.dumps({
                        "last_bar_ms": last_ts,
                        "equity": str(equity),
                        "snapshot_ms": utc_ms(),
                        "runner_pid": runner_pid,
                        "profile": args.profile,
                        "execution_mode": execution_mode,
                        "base_leverage": str(base_lever),
                        "exposure": paper_exposure(replay),
                        # 月度状态持久化：跨重启保持熔断/升帆/锁定与连续复利
                        "risk_month_start": replay.risk_month_start,
                        "month_opening_equity": str(replay.month_equity.get(replay.risk_month_start, "")),
                        "month_openings": replay.month_openings,
                        "month_halted": replay.month_halted,
                        "month_target_locked": replay.month_target_locked,
                        "month_leverage_state": replay.month_leverage_state,
                        "month_peak_pnl": str(replay.month_peak_pnl),
                    }))
                    state_tmp.replace(STATE_PATH)
                    print(f"[{datetime.now(tz=UTC).isoformat()}] +{len(bars)} 分钟  权益 {equity}  "
                          f"持仓 {'OPEN' if replay.position else 'flat'}  "
                          f"挂单 {'PENDING' if replay.order else '-'}", flush=True)
                    if outage_alerted:
                        tide_alert(
                            "行情已恢复",
                            f"OKX 行情恢复并追平至 {datetime.fromtimestamp(last_ts / 1000, tz=UTC).isoformat()}，"
                            f"共断网约 {(time.time() * 1000 - outage_start_ms) / 60000:.0f} 分钟；"
                            "错过窗口的信号已按过期跳过。",
                            email=True,
                        )
                    net_fail_count = 0
                    outage_start_ms = 0
                    outage_alerted = False
                    if persisted_month is not None and not month_restored[0]:
                        rms = persisted_month["risk_month_start"]
                        if replay.month_equity.get(rms) is None:
                            replay.month_equity[rms] = Decimal(
                                str(persisted_month["month_opening_equity"] or args.paper_equity))
                        replay.risk_month_start = rms
                        replay.month_openings = persisted_month["month_openings"]
                        replay.month_halted = persisted_month["month_halted"]
                        replay.month_target_locked = persisted_month["month_target_locked"]
                        replay.month_leverage_state = persisted_month["month_leverage_state"]
                        replay.month_peak_pnl = Decimal(str(persisted_month["month_peak_pnl"]))
                        month_restored[0] = True
                        print(f"月度状态已恢复（熔断={replay.month_halted} 升帆={replay.month_leverage_state} "
                              f"当月开仓={replay.month_openings}）", flush=True)
            poll_begin = (last_ts + MINUTE) if last_ts is not None else warmup_begin
        except (httpx.HTTPError, OSError) as error:
            net_fail_count += 1
            now_ms = utc_ms()
            if net_fail_count == 1:
                outage_start_ms = now_ms
            outage_ms = now_ms - outage_start_ms
            should_alert = outage_ms >= OUTAGE_ALERT_AFTER_MS and (
                not outage_alerted or now_ms - last_outage_alert_ms >= OUTAGE_RE_ALERT_MS
            )
            if should_alert:
                tide_alert(
                    "行情中断",
                    f"runner 已约 {outage_ms / 60000:.0f} 分钟无法获取 OKX 行情，"
                    f"期间窗口将错过；网络恢复后自动追平。最近错误：{str(error)[:120]}",
                    email=True,
                )
                outage_alerted = True
                last_outage_alert_ms = now_ms
            print(f"[{datetime.now(tz=UTC).isoformat()}] 网络异常，下轮重试: {error}", flush=True)
            poll_begin = (last_ts + MINUTE) if last_ts is not None else warmup_begin
        # 策略切换自检：desired_profile.json 与当前档位不一致时自退，launchd 秒级拉起新策略。
        wanted = None
        desired = STATE_PATH.parent / "desired_profile.json"
        if desired.exists():
            try:
                wanted = json.loads(desired.read_text()).get("profile")
            except json.JSONDecodeError:
                pass
        if wanted in STRATEGY_PROFILES and wanted != args.profile:
            print(f"[{datetime.now(tz=UTC).isoformat()}] 策略切换 {args.profile} → {wanted}，退出交由 launchd 重启",
                  flush=True)
            return
        await asyncio.sleep(args.poll_seconds)


if __name__ == "__main__":
    asyncio.run(main())
