"""网络状态持续监测（launchd 每 120 秒调用）。

探测四类目标并分类：
  - baidu.com        国内对照（区分「全网断」与「仅国际断」）
  - www.okx.com      OKX 主域名
  - app.okx.com      OKX 备用域名
  - github.com       国际对照

结果追加到 log/ict-tide-paper/net_monitor.log（JSONL），
状态迁移（正常→国际断/全网断、恢复）触发系统通知 + 邮件；
持续故障期间每 30 分钟重复提醒（防刷屏）。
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

PROBES = {
    "domestic": "https://www.baidu.com",
    "okx_primary": "https://www.okx.com/api/v5/public/time",
    "okx_fallback": "https://app.okx.com/api/v5/public/time",
    "intl_control": "https://www.cloudflare.com/cdn-cgi/trace",
}
RE_ALERT_SECONDS = 30 * 60


def probe(url: str) -> bool:
    """curl 探测（走系统网络栈，与 curl 手工验证口径一致）。"""
    result = subprocess.run(
        ["curl", "-s", "-m", "6", "-o", "/dev/null", "-w", "%{http_code}", url],
        capture_output=True, text=True, timeout=10,
    )
    return result.stdout.strip().startswith("2")


def classify() -> tuple[str, dict[str, bool]]:
    results = {name: probe(url) for name, url in PROBES.items()}
    if not results["domestic"]:
        state = "FULL_DOWN"          # 全网断（本机网络本身故障）
    elif not (results["okx_primary"] or results["okx_fallback"]):
        if results["intl_control"]:
            state = "OKX_BLOCKED"    # 仅 OKX 不可达（域名被针对性阻断），国际链路正常
        else:
            state = "INTL_DOWN"      # 国际链路中断（含 OKX）
    else:
        state = "OK"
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
    should_alert = (
        state != "OK" and state != last_state
    ) or (
        state != "OK" and last_state == state and now_ms - last_alert_ms >= RE_ALERT_SECONDS * 1000
    )
    if should_alert:
        down_minutes = (now_ms - int(previous.get("down_since_ms") or now_ms)) / 60000
        if state == "FULL_DOWN":
            message = "本机网络完全中断（国内站点也不可达），检查网络连接。"
        elif state == "OKX_BLOCKED":
            message = (
                "仅 OKX 域名不可达（国内/其他国际站点正常）——行情与开仓将中断，"
                f"已持续约 {down_minutes:.0f} 分钟；请检查代理节点或切换网络出口，恢复后自动追平。"
            )
        else:
            message = (
                "国际链路中断（含 OKX）——行情与开仓将中断，"
                f"已持续约 {down_minutes:.0f} 分钟；检查代理/国际网络，恢复后自动追平。"
            )
        alert(f"网络状态：{state}", message, email=True)
    if state != "OK" and previous.get("state", "OK") == "OK":
        previous["down_since_ms"] = now_ms
    if state == "OK" and last_state != "OK":
        alert("网络已恢复", "OKX 行情链路恢复，runner 将自动追平错过的分钟线。", email=True)
        previous["down_since_ms"] = 0
    previous.update({"state": state, "last_alert_ms": last_alert_ms if should_alert else previous.get("last_alert_ms", 0),
                     "down_since_ms": previous.get("down_since_ms", 0), "last_probe_ms": now_ms})
    STATE_PATH.write_text(json.dumps(previous))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
