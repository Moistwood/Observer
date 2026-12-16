"""邮件发送：配置全部来自环境变量（不再有 mail.conf）。"""
from __future__ import annotations

import logging
import smtplib
from email.mime.text import MIMEText

from ..config import Settings, get_settings

logger = logging.getLogger("observer.notify")


def is_configured(settings: Settings | None = None) -> bool:
    s = settings or get_settings()
    return bool(s.smtp_sender and s.smtp_auth_code and s.smtp_receiver)


def send(
    message: str,
    subject: str | None = None,
    settings: Settings | None = None,
) -> tuple[bool, str | None]:
    """发送纯文本邮件，返回 (是否成功, 错误信息)。永不抛异常。"""
    s = settings or get_settings()
    if not is_configured(s):
        return False, "还没有配置邮箱（SMTP_SENDER / SMTP_AUTH_CODE / SMTP_RECEIVER）"

    msg = MIMEText(f"\n{message}", "plain", "utf-8")
    msg["Subject"] = subject or "Observer 通知"
    msg["From"] = s.smtp_sender
    msg["To"] = s.smtp_receiver

    security = (s.smtp_security or "ssl").lower()
    try:
        if security == "ssl":
            server = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=15)
        elif security in ("starttls", "tls"):
            server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15)
        elif security == "none":
            server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15)
        else:
            return False, f"不支持的 SMTP_SECURITY: {s.smtp_security}"

        with server:
            if security in ("starttls", "tls"):
                server.ehlo()
                server.starttls()
                server.ehlo()
            server.login(s.smtp_sender, s.smtp_auth_code)
            server.sendmail(s.smtp_sender, [s.smtp_receiver], msg.as_string())
        logger.info("邮件已发送: %s", subject or "Observer 通知")
        return True, None
    except Exception as exc:  # noqa: BLE001 - 邮件失败不能影响抓取
        err = f"{type(exc).__name__}: {exc}"
        logger.warning("邮件发送失败: %s", err)
        return False, err


def send_test(settings: Settings | None = None) -> tuple[bool, str | None]:
    return send(
        "这是一封测试邮件，收到就说明邮箱配置没问题。",
        subject="Observer 测试",
        settings=settings,
    )
