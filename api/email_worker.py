"""Delivery worker for transactional emails stored in the database outbox."""

import hashlib
import json
import logging
import os
import secrets
import smtplib
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.orm import Session, joinedload

import media
from database import SessionLocal
from models import (
    AbandonedCart,
    AuthAttempt,
    CallSignal,
    CartReminderLog,
    CartReminderSuppression,
    CartUnsubscribeToken,
    CustomerToken,
    EmailOutbox,
    EmailVerificationToken,
    LoginSession,
    MediaCleanup,
    OrderHistoryToken,
    OrderLookupAttempt,
    PasswordResetToken,
    Product,
    Store,
    StorefrontEvent,
    User,
    WorkerHeartbeat,
)

MAX_ATTEMPTS = 8
SWEEP_SECONDS = 60
HEARTBEAT_SECONDS = 30
WORKER_NAME = "email-worker"
CART_REMINDER_AFTER = timedelta(hours=4)
CART_REMINDER_TOO_LATE = timedelta(hours=48)
CART_RETENTION = timedelta(days=30)
CART_UNSUBSCRIBE_LINK_LIFETIME = timedelta(days=365)
CART_SWEEP_SECONDS = 300
CART_REMINDERS_PER_OWNER_DAY = 50
EVENT_RETENTION = timedelta(days=180)
THROTTLE_RETENTION = timedelta(days=1)  # the rate-limit windows are 15 minutes; a day is already generous
CALL_SIGNAL_RETENTION = timedelta(hours=2)
TOKEN_GRACE = timedelta(days=1)  # past expires_at; the slack only keeps a row a clock-skewed request might still look up
EMAIL_RETENTION = timedelta(days=90)  # sent/failed outbox rows; the runbook checks failed ones weekly
PURGE_SWEEP_SECONDS = 3600
RETENTION_SWEEP_SECONDS = 24 * 3600  # also runs at each worker start; the delete is idempotent
IMAGE_CLEANUP_GRACE = timedelta(days=1)  # long enough for an open product form or a cached page to finish with the file
IMAGE_CLEANUP_BATCH = 200
IMAGE_IMPORT_BATCH = 10  # each download is capped at media.FETCH_DEADLINE_SECONDS, so one sweep holds the loop for minutes at most
_warned_missing_app_url = False
logger = logging.getLogger("marketday.email")


def send_email(recipient: str, subject: str, body: str) -> None:
    host = os.getenv("SMTP_HOST")
    sender = os.getenv("SMTP_FROM_EMAIL")
    if not host or not sender:
        raise RuntimeError("SMTP_HOST and SMTP_FROM_EMAIL must be configured")
    message = EmailMessage()
    message["From"] = sender
    message["To"] = recipient
    message["Subject"] = " ".join(subject.split())  # a CR/LF makes EmailMessage raise; covers rows queued before names were cleaned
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
            # Recipient and body stay out of the line; the outbox id and event key are enough to find the row.
            # The team-invite key embeds the invited address, so any segment holding one is dropped.
            safe_key = ":".join("<email>" if "@" in part else part for part in row.event_key.split(":"))
            log = logger.error if row.status == "failed" else logger.warning
            log(
                "email delivery %s outbox=%s event=%s attempt=%s error=%s",
                "gave up" if row.status == "failed" else "retrying",
                row.id,
                safe_key,
                row.attempts,
                type(error).__name__,
            )
        db.commit()
        return True


def sweep_unconfirmed_orders() -> int:
    # Imported lazily: main imports this module. main's production config checks run at server startup, not import.
    from main import cancel_stale_unconfirmed_orders

    with SessionLocal() as db:
        return cancel_stale_unconfirmed_orders(db)


def sweep_store_retention() -> int:
    from main import apply_retention_policies

    with SessionLocal() as db:
        return apply_retention_policies(db)


def import_pending_images(db: Session) -> int:
    """Fetch image links captured by the CSV import into storage (PRD v2 7.18); returns links tried.

    A link that fails validation keeps its reason in image_import_error and is not tried again until the merchant
    changes it. A storage error is left for the next sweep. No transaction stays open across a download, and the
    result is only written if the product still has the same link and no photo.
    """
    pending = db.execute(
        select(Product.id, Product.store_id, Product.pending_image_url)
        .where(Product.image_key.is_(None), Product.pending_image_url.is_not(None), Product.image_import_error.is_(None))
        .order_by(Product.id)
        .limit(IMAGE_IMPORT_BATCH)
    ).all()
    db.rollback()
    for product_id, store_id, url in pending:
        try:
            body, content_type = media.fetch_image(url)
            key = f"products/{store_id}/{uuid.uuid4().hex}.{media.CONTENT_TYPES[content_type]}"
            db.add(MediaCleanup(key=key))  # first, so a file whose link changed mid-download still gets removed
            db.commit()
            media.put_object(key, body, content_type)
            values = {"image_key": key, "pending_image_url": None}
        except media.ImageFetchError as error:
            values = {"image_import_error": str(error)[:120]}
            logger.warning("image import rejected product=%s reason=%s", product_id, error)  # never the link: it may carry a token
        except Exception as error:
            logger.error("image import failed product=%s error=%s", product_id, type(error).__name__)
            continue
        db.execute(update(Product).where(Product.id == product_id, Product.pending_image_url == url, Product.image_key.is_(None)).values(**values))
        db.commit()
    return len(pending)


def purge_stale_rows(db: Session, now: datetime) -> dict[str, int]:
    """Drop rows nothing reads any more, oldest-growing table first.

    `storefront_events` had no purge at all unless a store opted into a retention policy and someone
    called /retention/apply by hand. The other three are pruned by the request paths that write them,
    but only for the key being checked (`order_lookup_attempts`) or only while that traffic keeps
    flowing, so a quiet deployment kept them forever.
    """
    cutoffs = (
        (StorefrontEvent, StorefrontEvent.created_at < now - EVENT_RETENTION),
        (AuthAttempt, AuthAttempt.attempted_at < now - THROTTLE_RETENTION),
        (OrderLookupAttempt, OrderLookupAttempt.attempted_at < now - THROTTLE_RETENTION),
        (CallSignal, CallSignal.created_at < now - CALL_SIGNAL_RETENTION),
        # An expired token is refused whether or not it was used, so the row only holds a hash (and for
        # order-history links, the buyer's email) that nothing reads.
        *(
            (model, model.expires_at < now - TOKEN_GRACE)
            for model in (LoginSession, PasswordResetToken, EmailVerificationToken, CustomerToken, OrderHistoryToken)
        ),
        # Finished mail keeps a recipient and a body; pending rows are still owed a delivery.
        (EmailOutbox, and_(EmailOutbox.status.in_(("sent", "failed")), EmailOutbox.created_at < now - EMAIL_RETENTION)),
    )
    deleted = {model.__tablename__: db.execute(delete(model).where(condition)).rowcount for model, condition in cutoffs}
    db.commit()
    return deleted


def sweep_unused_images(db: Session, now: datetime) -> int:
    """Delete product images nothing has used for a day; returns files deleted.

    Only keys recorded in media_cleanup are looked at, never the bucket's own listing: a bucket shared with another
    deployment holds files this database has never heard of.
    """
    due = db.scalars(
        select(MediaCleanup.id)
        .where(MediaCleanup.created_at < now - IMAGE_CLEANUP_GRACE)
        .order_by(MediaCleanup.created_at, MediaCleanup.id)
        .limit(IMAGE_CLEANUP_BATCH)
    ).all()
    db.rollback()
    deleted = 0
    for row_id in due:
        # Locked while the file goes, so a product cannot pick the image up at the same moment (product_image_ready).
        row = db.scalar(select(MediaCleanup).where(MediaCleanup.id == row_id).with_for_update(skip_locked=True))
        if row is None:
            db.rollback()
            continue
        in_use = db.scalar(select(Product.id).where(Product.image_key == row.key).limit(1))
        newer = db.scalar(select(MediaCleanup.id).where(MediaCleanup.key == row.key, MediaCleanup.id > row.id).limit(1))
        try:
            if not in_use and not newer:
                media.delete_object(row.key)
                deleted += 1
            db.delete(row)
        except Exception as error:
            row.created_at = now  # back of the queue: tried again tomorrow
            logger.warning("unused image delete failed error=%s", type(error).__name__)
        db.commit()
    return deleted


def canonical_email(email: str) -> str:
    """Collapse aliases that reach one inbox: case, +tags, and Gmail dots/googlemail.com."""
    local, _, domain = email.strip().lower().rpartition("@")
    local = local.split("+", 1)[0]
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}"


def email_hash(email: str) -> str:
    return hashlib.sha256(canonical_email(email).encode()).hexdigest()


def cart_reminder_key(cart: AbandonedCart) -> str:
    # The token-hash suffix keeps keys unique when SQLite reuses a deleted cart's rowid.
    return f"cart-reminder:{cart.id}:{cart.cart_token_hash[:16]}"


def cancel_cart_reminders(db: Session, cart: AbandonedCart) -> None:
    """Drop this cart's queued-but-undelivered reminder."""
    db.execute(delete(EmailOutbox).where(EmailOutbox.event_key.like(f"cart-reminder:{cart.id}:%"), EmailOutbox.status == "pending"))


def sweep_abandoned_carts(db: Session, now: datetime) -> int:
    """Queue the single reminder for consented bags idle past CART_REMINDER_AFTER; purge bags and sent reminders past CART_RETENTION."""
    global _warned_missing_app_url
    db.execute(delete(AbandonedCart).where(AbandonedCart.updated_at < now - CART_RETENTION))
    # Reminder bodies hold the shopper email and a raw unsubscribe token, so finished ones do not outlive the bag.
    db.execute(
        delete(EmailOutbox).where(
            EmailOutbox.event_key.like("cart-reminder:%"), EmailOutbox.status.in_(("sent", "failed")), EmailOutbox.created_at < now - CART_RETENTION
        )
    )
    db.execute(delete(CartReminderLog).where(CartReminderLog.created_at < now - timedelta(days=7)))
    # A year-old link is dead; the suppression it may have created is kept forever.
    db.execute(delete(CartUnsubscribeToken).where(CartUnsubscribeToken.created_at < now - CART_UNSUBSCRIBE_LINK_LIFETIME))
    db.commit()
    app_url = os.getenv("PUBLIC_APP_URL")
    # Fail closed: only a development box may fall back to localhost links.
    if not app_url and os.getenv("ENVIRONMENT", "").lower() != "development":
        if not _warned_missing_app_url:
            logger.error("abandoned-cart reminders paused: PUBLIC_APP_URL is not set")
            _warned_missing_app_url = True
        return 0
    app_url = (app_url or "http://localhost:8788").rstrip("/")
    reminder = EmailOutbox.event_key.like("cart-reminder:%")
    # The daily cap is per owner across all their stores, so opening more shops does not raise relay volume.
    sent_today = dict(
        db.execute(
            select(Store.owner_id, func.count(EmailOutbox.id))
            .join(Store, Store.id == EmailOutbox.store_id)
            .where(reminder, EmailOutbox.created_at >= now - timedelta(days=1))
            .group_by(Store.owner_id)
        ).all()
    )
    capped = [owner_id for owner_id, count in sent_today.items() if count >= CART_REMINDERS_PER_OWNER_DAY]
    carts = db.execute(
        select(AbandonedCart, Store.owner_id)
        .join(Store, Store.id == AbandonedCart.store_id)
        .join(User, User.id == Store.owner_id)
        # Only owners with a verified email can have reminders sent on their stores' behalf.
        .where(
            AbandonedCart.reminded_at.is_(None),
            AbandonedCart.recovered_at.is_(None),
            AbandonedCart.updated_at <= now - CART_REMINDER_AFTER,
            User.email_verified_at.is_not(None),
            Store.owner_id.not_in(capped),
            Store.cart_reminders_enabled.is_(True),
            Store.suspended_at.is_(None),
            User.suspended_at.is_(None),
        )
        .order_by(AbandonedCart.updated_at)
        .with_for_update(skip_locked=True, of=AbandonedCart)
        .limit(100)
    ).all()
    handled = 0
    for cart, owner_id in carts:
        updated_at = cart.updated_at if cart.updated_at.tzinfo else cart.updated_at.replace(tzinfo=timezone.utc)
        if updated_at < now - CART_REMINDER_TOO_LATE:
            cart.reminded_at = now  # a reminder days late reads as spam; retire the bag unmailed
            handled += 1
            continue
        if sent_today.get(owner_id, 0) >= CART_REMINDERS_PER_OWNER_DAY:
            continue  # left unmarked so it goes out once the owner's daily budget frees up
        try:
            with db.begin_nested():
                if queue_cart_reminder(db, cart, now, app_url):
                    sent_today[owner_id] = sent_today.get(owner_id, 0) + 1
        except Exception as error:
            logger.error("abandoned-cart reminder failed cart=%s error=%s", cart.id, type(error).__name__)
            cart.reminded_at = now  # never retry a bag that cannot be rendered
        handled += 1
    db.commit()
    return handled


def queue_cart_reminder(db: Session, cart: AbandonedCart, now: datetime, app_url: str) -> bool:
    """Mark the cart reminded and queue its email; False when nothing was queued."""
    # Marked even when skipped, so the bag is never reconsidered.
    cart.reminded_at = now
    if db.get(CartReminderSuppression, cart.email_canon_hash):
        return False
    # One cart reminder per canonical inbox per week across all stores, so fresh tokens or aliases cannot relay mail to it.
    if db.scalar(
        select(CartReminderLog.id)
        .where(CartReminderLog.email_canon_hash == cart.email_canon_hash, CartReminderLog.created_at >= now - timedelta(days=7))
        .limit(1)
    ):
        return False
    store = db.get(Store, cart.store_id)
    items = json.loads(cart.items)
    products = {
        product.id: product
        for product in db.scalars(
            select(Product)
            .options(joinedload(Product.variants))
            .where(Product.store_id == cart.store_id, Product.id.in_({item["product_id"] for item in items}), Product.published.is_(True))
        )
        .unique()
        .all()
    }
    lines = []
    for item in items:
        product = products.get(item["product_id"])
        variant = next((v for v in product.variants if v.id == item["variant_id"]), None) if product else None
        if not product or (item["variant_id"] is not None and not variant):
            continue  # unpublished or deleted since the bag was saved
        price = variant.price if variant and variant.price is not None else product.price
        lines.append(f"- {product.name}{f' ({variant.name})' if variant else ''} x{item['quantity']}: {store.currency} {price:.2f}")
    if not lines:
        return False
    raw_token = secrets.token_urlsafe(32)
    # Same digest as main.token_digest; the row outlives the bag so the link works after it is deleted.
    db.add(CartUnsubscribeToken(token_hash=hashlib.sha256(raw_token.encode()).hexdigest(), store_id=store.id, email_canon_hash=cart.email_canon_hash))
    db.add(CartReminderLog(email_canon_hash=cart.email_canon_hash, created_at=now))
    # The recovery token restores this bag in any browser; only its digest is stored, and it rides in the fragment like the opt-out.
    recovery_token = secrets.token_urlsafe(32)
    cart.recovery_token_hash = hashlib.sha256(recovery_token.encode()).hexdigest()
    link = f"{app_url}/store.html?slug={store.slug}#cart_restore={recovery_token}"
    # The store's own words open the email; items, price note and both links stay fixed so a template cannot drop the opt-out.
    intro = [store.cart_reminder_message.strip(), ""] if (store.cart_reminder_message or "").strip() else []
    body = "\n".join(
        [
            *intro,
            "You left these items in your bag:",
            *lines,
            "",
            "Prices and stock are confirmed at checkout.",
            f"Finish your order: {link}",
            "",
            # Slug-free, so the opt-out still works after the store is renamed or deleted.
            # Fragment, not query: it never reaches static-host access logs or a Referer header.
            f"Stop bag reminders for this email at all Marketday shops and delete this saved bag: {app_url}/store.html#cart_unsubscribe={raw_token}",
        ]
    )
    db.add(
        EmailOutbox(
            store_id=store.id, event_key=cart_reminder_key(cart), recipient=cart.email, subject=f"You left items in your bag at {store.name}"[:200], body=body
        )
    )
    return True


def record_heartbeat() -> None:
    with SessionLocal() as db:
        db.merge(WorkerHeartbeat(name=WORKER_NAME, seen_at=datetime.now(timezone.utc)))
        db.commit()


def worker_status(db: Session) -> tuple[str, datetime | None]:
    """`ok`, `stale` (not seen for WORKER_STALE_SECONDS, default 10 minutes) or `unknown` (never seen)."""
    seen_at = db.scalar(select(WorkerHeartbeat.seen_at).where(WorkerHeartbeat.name == WORKER_NAME))
    if not seen_at:
        return "unknown", None
    seen_at = seen_at if seen_at.tzinfo else seen_at.replace(tzinfo=timezone.utc)
    try:
        threshold = int(os.getenv("WORKER_STALE_SECONDS", ""))
    except ValueError:
        threshold = 600
    return "ok" if datetime.now(timezone.utc) - seen_at <= timedelta(seconds=threshold) else "stale", seen_at


def main() -> None:
    # Imported here, not at module scope, so the worker only builds the web app's module graph when it actually starts.
    from main import app, check_public_app_url
    from observability import configure_error_reporting, configure_logging

    configure_logging()
    configure_error_reporting(app.version)
    check_public_app_url()
    last_sweep = last_cart_sweep = last_purge = 0.0
    last_beat = float("-inf")
    last_retention = float("-inf")  # not 0.0: monotonic() can be under a day on a fresh host, which would skip the first run
    while True:
        if time.monotonic() - last_sweep >= SWEEP_SECONDS:
            try:
                sweep_unconfirmed_orders()
            except Exception as error:
                # Type only, matching the outbox errors: no order data or credentials in logs.
                logger.error("unconfirmed order sweep failed error=%s", type(error).__name__)
            try:
                with SessionLocal() as db:
                    import_pending_images(db)
            except Exception as error:
                logger.error("image import sweep failed error=%s", type(error).__name__)
            last_sweep = time.monotonic()
        if time.monotonic() - last_cart_sweep >= CART_SWEEP_SECONDS:
            try:
                with SessionLocal() as db:
                    sweep_abandoned_carts(db, datetime.now(timezone.utc))
            except Exception as error:
                # Type only: messages could carry shopper emails.
                logger.error("abandoned-cart sweep failed error=%s", type(error).__name__)
            last_cart_sweep = time.monotonic()
        if time.monotonic() - last_purge >= PURGE_SWEEP_SECONDS:
            try:
                with SessionLocal() as db:
                    deleted = purge_stale_rows(db, datetime.now(timezone.utc))
                if any(deleted.values()):
                    logger.info("purged stale rows %s", deleted)  # counts only; these tables hold digests and anonymous events
            except Exception as error:
                logger.error("stale row purge failed error=%s", type(error).__name__)
            try:
                with SessionLocal() as db:
                    removed = sweep_unused_images(db, datetime.now(timezone.utc))
                if removed:
                    logger.info("unused images deleted count=%s", removed)
            except Exception as error:
                logger.error("unused image sweep failed error=%s", type(error).__name__)
            last_purge = time.monotonic()
        if time.monotonic() - last_retention >= RETENTION_SWEEP_SECONDS:
            last_retention = time.monotonic()
            try:
                sweep_store_retention()  # per-store failures are logged inside; this catches a dead connection
            except Exception as error:
                logger.error("retention sweep failed error=%s", type(error).__name__)
                last_retention -= RETENTION_SWEEP_SECONDS - PURGE_SWEEP_SECONDS  # try again in an hour, not tomorrow
        delivered = deliver_one()
        # After the work, so a loop that keeps failing or hangs shows as stale.
        if time.monotonic() - last_beat >= HEARTBEAT_SECONDS:
            try:
                record_heartbeat()
                last_beat = time.monotonic()
            except Exception as error:
                logger.error("heartbeat failed error=%s", type(error).__name__)
        if not delivered:
            time.sleep(10)


if __name__ == "__main__":
    main()
