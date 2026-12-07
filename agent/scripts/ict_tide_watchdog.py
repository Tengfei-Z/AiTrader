"""ICT Tide 看门狗：由 launchd 每 60 秒调用一次。

职责：
1. 检查 ict_tide_paper runner 是否存活（pgrep）；
2. 存活→死亡：系统通知 + 邮件告警（launchd KeepAlive 会自动拉起 runner，
   告警里说明「已由 launchd 自动重启」）；
3. 死亡→存活：发送恢复通知。

状态存于 log/ict-tide-paper/watchdog.json，只对状态迁移告警（避免每分钟刷屏）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.scripts.ict_tide_alert import alert  # noqa: E402

STATE_PATH = Path("log/ict-tide-paper/watchdog.json")


def runner_alive() -> bool:
    result = subprocess.run(
        ["pgrep", "-f", "agent.scripts.ict_tide_paper"], capture_output=True, text=True
    )
    return result.returncode == 0


def load_state() -> str:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text()).get("state", "unknown")
        except json.JSONDecodeError:
            pass
    return "unknown"


def save_state(state: str) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps({
        "state": state,
        "ts": datetime.now(tz=timezone.utc).isoformat(),
    }))


def data_lag_minutes() -> float | None:
    """runner 进度落后当前时间的分钟数（行情停滞检测）。"""
    state_path = Path("log/ict-tide-paper/state.json")
    if not state_path.exists():
        return None
    try:
        last_bar = json.loads(state_path.read_text()).get("last_bar_ms")
        if not last_bar:
            return None
        return (datetime.now(tz=timezone.utc).timestamp() * 1000 - last_bar) / 60000
    except (json.JSONDecodeError, OSError):
        return None


def main() -> int:
    previous = load_state()
    alive = runner_alive()
    current = "alive" if alive else "dead"

    if previous == "alive" and current == "dead":
        alert(
            "Runner 已停止",
            "ICT Tide 模拟盘 runner 进程退出；launchd KeepAlive 将自动重启。"
            "若连续收到本告警说明进程反复崩溃，请检查 log/ict-tide-paper/live.log。",
            email=True,
        )
    elif previous == "dead" and current == "alive":
        alert("Runner 已恢复运行", "ICT Tide 模拟盘 runner 已被拉起，交易监控恢复。", email=True)
    elif previous == "unknown":
        alert(
            "看门狗已启动",
            f"ICT Tide runner 当前状态：{'运行中' if alive else '已停止'}。",
            email=False,
        )
    # 行情停滞检测：进程活着但数据落后超 5 分钟（网络中断/进程假死）。
    lag = data_lag_minutes() if alive else None
    stale = lag is not None and lag > 5
    stale_state = load_state()
    if stale:
        last_alert_ts = 0
        try:
            last_alert_ts = int(json.loads(stale_state).get("stale_alert_ms", 0))
        except (json.JSONDecodeError, OSError, ValueError):
            pass
        now_ms = datetime.now(tz=timezone.utc).timestamp() * 1000
        if now_ms - last_alert_ts >= 30 * 60 * 1000:
            alert(
                "行情停滞",
                f"runner 进程存活但行情已落后 {lag:.0f} 分钟（可能为网络中断），"
                "期间窗口将错过；恢复后自动追平。",
                email=True,
            )
            STATE_PATH.write_text(json.dumps({
                "state": current,
                "ts": datetime.now(tz=timezone.utc).isoformat(),
                "stale_alert_ms": int(now_ms),
            }))
    elif not stale and lag is not None and '"stale_alert_ms"' in json.dumps(stale_state):
        alert("行情已恢复", f"行情追平（落后 {lag:.1f} 分钟），停滞告警解除。", email=True)
    save_state(current)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
