"""寄信。呼叫端一律以 `mailer.send(...)` 模組屬性呼叫，測試的 `outbox` fixture 才攔得到。

- `MAIL__BACKEND=disabled`：不寄信，只記一筆不含收件者與內容的日誌；
- `smtp`：465 連接埠用 SMTPS；其他連接埠在伺服器支援時升級 STARTTLS，
  有帳號密碼卻無法加密時拒絕送出，不以明文傳送 SMTP 密碼。

日誌與例外都不帶收件者、內容或 SMTP 密碼：信件內容常含一次性連結。
"""

import smtplib
from email.message import EmailMessage

from loguru import logger

from src.config.settings import Settings

TIMEOUT_SECONDS = 10
_SMTPS_PORT = 465


class MailError(Exception):
    """寄信失敗；訊息不含收件者、內容或設定值。"""


def _message(settings: Settings, to: str, subject: str, body: str) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = settings.mail.sender
    msg["To"] = to
    msg["Subject"] = subject
    msg.set_content(body)
    return msg


def _send_smtp(settings: Settings, msg: EmailMessage) -> None:
    mail = settings.mail
    password = mail.password.get_secret_value()
    if mail.port == _SMTPS_PORT:
        with smtplib.SMTP_SSL(mail.host, mail.port, timeout=TIMEOUT_SECONDS) as smtp:
            if mail.user:
                smtp.login(mail.user, password)
            smtp.send_message(msg)
        return
    with smtplib.SMTP(mail.host, mail.port, timeout=TIMEOUT_SECONDS) as smtp:
        smtp.ehlo()
        if smtp.has_extn("starttls"):
            smtp.starttls()
            smtp.ehlo()
        elif mail.user:
            raise MailError("SMTP 伺服器不支援 STARTTLS，拒絕以明文傳送帳號密碼")
        if mail.user:
            smtp.login(mail.user, password)
        smtp.send_message(msg)


def send(settings: Settings, to: str, subject: str, body: str) -> None:
    """寄出一封純文字信。失敗時拋出 MailError（不含細節），由呼叫端決定如何處理。"""
    if settings.mail.backend == "disabled":
        logger.info("寄信功能已關閉（MAIL__BACKEND=disabled），略過一封信")
        return
    try:
        _send_smtp(settings, _message(settings, to, subject, body))
    except MailError:
        raise
    except Exception as exc:  # noqa: BLE001 - 只回報例外類型，訊息可能含伺服器回覆的收件者
        raise MailError(f"寄信失敗（{type(exc).__name__}）") from None
