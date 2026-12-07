"""网络状态持续监测（launchd 每 120 秒调用）。

探测四类目标并分类（TUN 模式下所有探测即真实交易路径）：
  - baidu.com        国内对照（区分「全网断」与「仅国际断」）
  - www.okx.com      OKX 主域名
  - app.okx.com      OKX 备用域名
  - github.com       国际对照

结果追加到 log/ict-tide-paper/net_monitor.log（JSONL），
状态迁移（正常→阻断/断网、恢复）触发系统通知 + 邮件；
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
    result = subprocess.run(
        ["curl", "-s", "-m", "8", "-o", "/dev/null", "-w", "%{http_code}", url],
        capture_output=True, text=True, timeout=12,
    )
    return result.stdout.strip().startswith("2")


def classify() -> tuple[str, dict[str, bool]]:
    results = {name: probe(url) for name, url in PROBES.items()}
    if not results["domestic"]:
        state = "FULL_DOWN"          # 全网断（本机网络本身故障）
    elif results["okx_primary"] or results["okx_fallback"]:
        state = "OK"                 # TUN/代理隧道正常，OKX 可达：交易链路正常
    elif results["intl_control"]:
        state = "OKX_BLOCKED"        # 其他国际站点可达但 OKX 不可达（代理规则未覆盖/节点屏蔽 OKX）
    else:
        state = "INTL_DOWN"          # 国际链路中断（含 OKX）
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
    down_minutes = (now_ms - int(previous.get("down_since_ms") or now_ms)) / 60000
    if should_alert:
        if state == "FULL_DOWN":
            message = "本机网络完全中断（国内站点也不可达），检查网络连接。"
        elif state == "OKX_BLOCKED":
            message = (
                "OKX 域名经当前网络不可达（其他国际站点正常）——行情与开仓将中断，"
                f"已持续约 {down_minutes:.0f} 分钟；请检查代理规则是否覆盖 okx.com 或切换节点。"
            )
        else:
            message = (
                "国际链路中断（含 OKX）——行情与开仓将中断，"
                f"已持续约 {down_minutes:.0f} 分钟；检查代理/国际网络，恢复后自动追平。"
            )
        alert(f"网络状态：{state}", message, email=True)
    if state != "OK" and last_state in ("OK", "unknown"):
        previous["down_since_ms"] = now_ms
    if state == "OK" and last_state != "OK":
        alert("网络已恢复", "OKX 行情链路恢复，runner 将自动追平错过的分钟线。", email=True)
        previous["down_since_ms"] = 0
    previous.update({
        "state": state,
        "last_alert_ms": last_alert_ms if should_alert else previous.get("last_alert_ms", 0),
        "down_since_ms": previous.get("down_since_ms", 0),
        "last_probe_ms": now_ms,
    })
    STATE_PATH.write_text(json.dumps(previous))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
