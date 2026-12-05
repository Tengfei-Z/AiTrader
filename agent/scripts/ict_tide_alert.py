"""ICT Tide 告警工具：macOS 系统通知 + 可选邮件（QQ 邮箱等 SMTP）。

邮件通过 .env 配置（未配置时仅发系统通知并留痕）：
  ALERT_EMAIL_TO=2499489387@qq.com
  ALERT_SMTP_HOST=smtp.qq.com
  ALERT_SMTP_PORT=465
  ALERT_SMTP_USER=<QQ 邮箱>
  ALERT_SMTP_PASS=<QQ 邮箱 SMTP 授权码（非登录密码）>
"""

from __future__ import annotations

import json
import os
import smtplib
import subprocess
from datetime import datetime, timezone
from email.mime.text import MIMEText
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[2] / ".env")  # 仓库根目录
except ImportError:
    pass

STATE_DIR = Path("log/ict-tide-paper")


def notify_macos(title: str, message: str) -> bool:
    """发送 macOS 系统通知。"""
    script = (
        f'display notification "{message}" with title "{title}" sound name "Glass"'
    )
    try:
        subprocess.run(
            ["osascript", "-e", script], timeout=10,
            check=True, capture_output=True,
        )
        return True
    except (subprocess.SubprocessError, OSError) as error:
        _log("notify_failed", {"title": title, "error": str(error)})
        return False


def send_email(subject: str, body: str) -> bool:
    """发送告警邮件；未配置 SMTP 时留痕并返回 False。"""
    to_addr = os.environ.get("ALERT_EMAIL_TO", "")
    host = os.environ.get("ALERT_SMTP_HOST", "")
    user = os.environ.get("ALERT_SMTP_USER", "")
    password = os.environ.get("ALERT_SMTP_PASS", "")
    port = int(os.environ.get("ALERT_SMTP_PORT", "465"))
    if not (to_addr and host and user and password):
        _log("email_skipped", {"reason": "SMTP 未配置", "subject": subject})
        return False
    message = MIMEText(body, "plain", "utf-8")
    message["Subject"] = subject
    message["From"] = user
    message["To"] = to_addr
    try:
        with smtplib.SMTP_SSL(host, port, timeout=20) as server:
            server.login(user, password)
            server.sendmail(user, [to_addr], message.as_string())
        _log("email_sent", {"subject": subject, "to": to_addr})
        return True
    except Exception as error:  # noqa: BLE001 -- 邮件失败必须留痕且不抛出
        _log("email_failed", {"subject": subject, "error": str(error)})
        return False


def alert(title: str, message: str, *, email: bool = False) -> None:
    """系统通知 +（可选）邮件，全部留痕。"""
    notify_macos(title, message)
    if email:
        send_email(f"[ICT Tide] {title}", message)


def _log(event: str, payload: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {"ts_ms": int(datetime.now(tz=timezone.utc).timestamp() * 1000),
             "alert_event": event, **payload}
    with (STATE_DIR / "alerts.jsonl").open("a") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    title = sys_title = "ICT Tide 测试告警"
    body = f"这是一条测试告警（{datetime.now(tz=timezone.utc).isoformat()}）。"
    notify_macos(title, body)
    sent = send_email(f"[ICT Tide] {title}", body)
    print(f"系统通知已发送；邮件{'已发送' if sent else '未配置/发送失败（见 alerts.jsonl）'}")
