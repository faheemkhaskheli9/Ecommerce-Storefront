"""Delivery worker for transactional emails stored in the database outbox."""
import os
import smtplib
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from sqlalchemy import select

from database import SessionLocal
from models import EmailOutbox

MAX_ATTEMPTS = 8
SWEEP_SECONDS = 60


def send_email(recipient: str, subject: str, body: str) -> None:
    host = os.getenv("SMTP_HOST")
    sender = os.getenv("SMTP_FROM_EMAIL")
    if not host or not sender:
        raise RuntimeError("SMTP_HOST and SMTP_FROM_EMAIL must be configured")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = subject
    message.set_content(body)
    port = int(os.getenv("SMTP_PORT", "587"))
    timeout = float(os.getenv("SMTP_TIMEOUT_SECONDS", "15"))
    if os.getenv("SMTP_SSL", "false").lower() == "true":
        server = smtplib.SMTP_SSL(host, port, timeout=timeout)
    else:
        server = smtplib.SMTP(host, port, timeout=timeout)
    with server:
        if os.getenv("SMTP_STARTTLS", "true").lower() == "true" and not isinstance(server, smtplib.SMTP_SSL):
            server.starttls()
        username = os.getenv("SMTP_USERNAME")
        if username:
            server.login(username, os.getenv("SMTP_PASSWORD", ""))
        server.send_message(message)


def deliver_one() -> bool:
    now = datetime.now(timezone.utc)
    with SessionLocal() as db:
        row = db.scalar(
            select(EmailOutbox)
            .where(EmailOutbox.status == "pending", EmailOutbox.next_attempt_at <= now)
            .order_by(EmailOutbox.created_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if not row:
            return False
        try:
            send_email(row.recipient, row.subject, row.body)
            row.status = "sent"
            row.sent_at = datetime.now(timezone.utc)
            row.last_error = None
        except Exception as error:
            row.attempts += 1
            row.status = "failed" if row.attempts >= MAX_ATTEMPTS else "pending"
            delay_seconds = min(60 * (2 ** (row.attempts - 1)), 6 * 60 * 60)
            row.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=delay_seconds)
            # Keep the error actionable without placing message contents or credentials in logs.
            row.last_error = f"{type(error).__name__}: delivery failed"[:300]
        db.commit()
        return True


def sweep_unconfirmed_orders() -> int:
    # Imported lazily: importing main runs its production config checks, so if ENVIRONMENT=production is ever
    # set on the worker it also needs MEDIA_SIGNING_KEY and ALLOWED_ORIGINS.
    from main import cancel_stale_unconfirmed_orders
    with SessionLocal() as db:
        return cancel_stale_unconfirmed_orders(db)


def main() -> None:
    last_sweep = 0.0
    while True:
        if time.monotonic() - last_sweep >= SWEEP_SECONDS:
            try:
                sweep_unconfirmed_orders()
            except Exception as error:
                # Type only, matching the outbox errors: no order data or credentials in logs.
                print(f"Unconfirmed order sweep failed: {type(error).__name__}", flush=True)
            last_sweep = time.monotonic()
        if not deliver_one():
            time.sleep(10)


if __name__ == "__main__":
    main()
