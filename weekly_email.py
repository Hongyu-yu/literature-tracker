"""发送已生成的周报 HTML，复用日报的 SMTP 与多收件人机制。"""

from datetime import datetime, timedelta
import os

from config import EMAIL_CONFIG
from daily_email import DEFAULT_SITE_BASE
from email_notifier import EmailNotifier


def send_weekly_email(week_start: str | None = None, *, html_path: str | None = None,
                      site_base: str | None = None) -> bool:
    if str(os.environ.get("EMAIL_ENABLED", "1")).strip().lower() in ("0", "false", "no", "off"):
        print("⏭️ 每周邮件已关闭(EMAIL_ENABLED=0)")
        return False
    today = datetime.now()
    week_start = week_start or (today - timedelta(days=today.weekday())).strftime("%Y-%m-%d")
    html_path = html_path or os.path.join("docs", "weekly", f"{week_start}.html")
    config = EMAIL_CONFIG or {}
    recipients = config.get("recipients") or ([config["recipient"]] if config.get("recipient") else [])
    recipients = [str(x).strip() for x in recipients if str(x or "").strip()]
    if not recipients:
        print("⏭️ 每周邮件跳过：未配置收件人(EMAIL_RECIPIENTS)")
        return False
    try:
        with open(html_path, encoding="utf-8") as f:
            html = f.read()
    except OSError as exc:
        print(f"⚠️ 每周邮件跳过：{html_path}: {exc}")
        return False

    site_base = (site_base or os.environ.get("SITE_BASE_URL") or DEFAULT_SITE_BASE).rstrip("/")
    html = html.replace('href="../', f'href="{site_base}/').replace('src="../', f'src="{site_base}/')
    notifier = EmailNotifier(
        smtp_server=config.get("smtp_server") or "smtp.qq.com",
        smtp_port=int(config.get("smtp_port") or 465),
        sender_email=config.get("sender_email") or "",
        sender_password=config.get("sender_password") or "",
    )
    delivered = notifier.send_html_multi(recipients, f"🔬 文献追踪周报 · {week_start}", html)
    return bool(delivered)


if __name__ == "__main__":
    import sys
    raise SystemExit(0 if send_weekly_email(sys.argv[1] if len(sys.argv) > 1 else None) else 1)
