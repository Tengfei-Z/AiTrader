"""ICT Tide 模拟盘成交对账：本地事件 vs OKX 模拟盘回执。

用法：agent/.venv/bin/python agent/scripts/ict_tide_reconcile.py
逐笔对比 events.jsonl 的 entry_order/entry_filled 与 OKX 订单历史
（方向、价格、数量、状态、成交均价、时间），输出差异清单。
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal
from pathlib import Path
import sys

from agent.core.okx_client import OKXClient

EVENTS = Path("log/ict-tide-paper/events.jsonl")
INST_ID = "BTC-USDT-SWAP"


def load_events() -> list[dict]:
    if not EVENTS.exists():
        return []
    return [json.loads(line) for line in EVENTS.read_text().splitlines() if line.strip()]


def entry_records(events: list[dict]) -> dict[int, dict]:
    """signal_ms -> 本地期望的订单要素。"""
    records: dict[int, dict] = {}
    for e in events:
        if e.get("mirror") == "entry_order":
            records[e["signal_ms"]] = {
                "side": e.get("_side"),  # 由 entry 事件补齐
                "px": Decimal(e["px"]),
                "sz": Decimal(e["sz"]),
                "stop_ticks": e.get("stop_ticks"),
                "ordId": e.get("ordId"),
            }
        elif e.get("mirror") == "entry_filled":
            rec = records.setdefault(e["signal_ms"], {})
            rec["filled"] = True
            rec["bar_open_ms"] = e.get("bar_open_ms")
    return records


def side_of(events: list[dict], signal_ms: int) -> str:
    for e in events:
        if e.get("event") == "fvg" and e.get("reason") == "order_placed" and e.get("time_ms") == signal_ms:
            return "buy" if e.get("side") == "long" else "sell"
    return "?"


async def main() -> None:
    events = load_events()
    records = entry_records(events)
    for signal_ms, rec in records.items():
        rec["side"] = side_of(events, signal_ms)
    print(f"本地信号 {len(records)} 笔，其中已成交 {sum(1 for r in records.values() if r.get('filled'))} 笔")

    okx = OKXClient()
    history = (await okx._request("GET", "/api/v5/trade/orders-history-archive",  # noqa: SLF001
                                  params={"instType": "SWAP", "instId": INST_ID, "limit": "50"})).get("data") or []
    by_id = {row["ordId"]: row for row in history}

    issues = []
    for signal_ms, rec in sorted(records.items()):
        ord_id = rec.get("ordId")
        row = by_id.get(ord_id)
        if row is None:
            state = "未在 OKX 订单历史中找到（试运行/被拒/已过期清理）"
            print(f"\nsignal {signal_ms}: OKX 无回执 —— {state}")
            issues.append((signal_ms, state))
            continue
        checks = [
            ("side", rec.get("side"), row.get("side")),
            ("px", rec.get("px"), Decimal(row["px"]) if row.get("px") else None),
            ("sz", rec.get("sz"), Decimal(row["sz"]) if row.get("sz") else None),
            ("state", "filled" if rec.get("filled") else "pending/cancelled", row.get("state")),
        ]
        print(f"\nsignal {signal_ms}  OKX ordId {ord_id}  state={row.get('state')}  "
              f"avgPx={row.get('avgPx')}  fillSz={row.get('accFillSz')}")
        for name, local, remote in checks:
            ok = (str(local) == str(remote)) if not isinstance(local, Decimal) else local == remote
            mark = "OK " if ok else "DIFF"
            print(f"  [{mark}] {name}: 本地={local}  OKX={remote}")
            if not ok:
                issues.append((signal_ms, f"{name} 不一致: {local} vs {remote}"))

    print("\n==== 对账结论 ====")
    if issues:
        print(f"{len(issues)} 处差异/缺失：")
        for signal_ms, issue in issues:
            print(f"  signal {signal_ms}: {issue}")
    else:
        print("全部一致，无差异。")


if __name__ == "__main__":
    asyncio.run(main())
