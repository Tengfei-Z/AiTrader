"""网络状态持续监测（launchd 每 120 秒调用）。

以 runner 的真实路径为准：OKX 探测经本机代理（PROXY_URL/127.0.0.1:7890）。
分类：
  OK            经代理可达 OKX——交易链路正常
  PROXY_DOWN    代理隧道断（经代理连 google 也失败）
  OKX_BLOCKED_AT_NODE  代理隧道通但 OKX 不可达（节点屏蔽 OKX / OKX 限制节点出口）
  FULL_DOWN     国内站点也不可达（本机网络本身故障）

结果追加到 log/ict-tide-paper/net_monitor.log（JSONL），
状态迁移触发系统通知 + 邮件；持续故障每 30 分钟重复提醒。
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.scripts.ict_tide_alert import alert  # noqa: E402

STATE_DIR = Path("log/ict-tide-paper")
LOG_PATH = STATE_DIR / "net_monitor.log"
STATE_PATH = STATE_DIR / "net_monitor.json"

PROXY = "http://127.0.0.1:7890"
OKX_TIME = "https://www.okx.com/api/v5/public/time"
DOMESTIC = "https://www.baidu.com"
INTL_CONTROL = "https://www.google.com"
RE_ALERT_SECONDS = 30 * 60
ALERT_CONFIRM_SECONDS = 5 * 60   # 故障持续超过 5 分钟才提醒（滤掉瞬时抖动）


def probe(url: str, via_proxy: bool = False) -> bool:
    cmd = ["curl", "-s", "-m", "8", "-o", "/dev/null", "-w", "%{http_code}"]
    if via_proxy:
        cmd += ["-x", PROXY]
    cmd.append(url)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=12)
    return result.stdout.strip().startswith("2")


def classify() -> tuple[str, dict[str, bool]]:
    results = {
        "domestic": probe(DOMESTIC),
        "okx_via_proxy": probe(OKX_TIME, via_proxy=True),
        "intl_via_proxy": probe(INTL_CONTROL, via_proxy=True),
    }
    if not results["domestic"]:
        state = "FULL_DOWN"
    elif results["okx_via_proxy"]:
        state = "OK"
    elif results["intl_via_proxy"]:
        state = "OKX_BLOCKED_AT_NODE"   # 隧道通，但该节点出口无法访问 OKX
    else:
        state = "PROXY_DOWN"            # 代理隧道整体不通
    return state, results


def load_state() -> dict:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            pass
    return {"state": "unknown", "last_alert_ms": 0, "down_since_ms": 0}


def main() -> int:
    now_ms = int(time.time() * 1000)
    state, results = classify()
    previous = load_state()
    entry = {
        "ts_ms": now_ms,
        "time": datetime.now(tz=timezone.utc).isoformat(),
        "state": state,
        **{f"probe_{k}": v for k, v in results.items()},
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with LOG_PATH.open("a") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")

    last_state = previous.get("state", "unknown")
    last_alert_ms = int(previous.get("last_alert_ms", 0))

    if state != "OK":
        # 故障开始（或延续）：down_since_ms 首次进入故障时打点
        if last_state in ("OK", "unknown") or not previous.get("down_since_ms"):
            previous["down_since_ms"] = now_ms
        down_ms = now_ms - int(previous.get("down_since_ms"))
        already_alerted_this_episode = (
            last_state == state and previous.get("alerted_for_state") == state
        )
        should_alert = down_ms >= ALERT_CONFIRM_SECONDS * 1000 and (
            not already_alerted_this_episode or now_ms - last_alert_ms >= RE_ALERT_SECONDS * 1000
        )
    else:
        previous["down_since_ms"] = 0
        should_alert = False
    down_minutes = (now_ms - int(previous.get("down_since_ms") or now_ms)) / 60000
    if should_alert:
        if state == "FULL_DOWN":
            message = "本机网络完全中断（国内站点也不可达），检查网络连接。"
        elif state == "PROXY_DOWN":
            message = (
                "代理隧道不通（经代理连 google 也失败）——行情与开仓将中断，"
                f"已持续约 {down_minutes:.0f} 分钟；请检查代理客户端是否运行、节点是否可用。"
            )
        else:
            message = (
                "代理节点无法访问 OKX（隧道通但 OKX 被节点出口屏蔽）——行情与开仓将中断，"
                f"已持续约 {down_minutes:.0f} 分钟；请更换代理节点或节点配置。"
            )
        alert(f"网络状态：{state}", message, email=True)
    if state != "OK" and last_state in ("OK", "unknown"):
        previous["down_since_ms"] = now_ms
    if state == "OK" and last_state != "OK":
        alert("网络已恢复", "OKX 行情链路（经代理）恢复，runner 将自动追平错过的分钟线。", email=True)
        previous["down_since_ms"] = 0
    previous.update({
        "state": state,
        "last_alert_ms": last_alert_ms if should_alert else previous.get("last_alert_ms", 0),
        "down_since_ms": previous.get("down_since_ms", 0),
        "last_probe_ms": now_ms,
        "alerted_for_state": state if should_alert else previous.get("alerted_for_state"),
    })
    STATE_PATH.write_text(json.dumps(previous))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
