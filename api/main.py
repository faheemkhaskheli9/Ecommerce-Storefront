import hashlib
import hmac
import csv
import io
import ipaddress
import itertools
import json
import logging
import time
import traceback
import urllib.parse
import urllib.request  # noqa: F401 - tests patch main.urllib.request
import os
import re
import secrets
from collections.abc import Iterable
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import Depends, FastAPI, Header, HTTPException, Response, Request
from fastapi.responses import JSONResponse, StreamingResponse
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from database import SessionLocal, get_db
from email_worker import cancel_cart_reminders
from models import (
    AbandonedCart,
    AuditLog,
    AuthAttempt,
    CartReminderSuppression,
    CartUnsubscribeToken,
    Conversation,
    Customer,
    CustomerAddress,
    CustomerToken,
    DiscountCode,
    DiscountRedemption,
    EmailOutbox,
    EmailVerificationToken,
    InventoryAdjustment,
    LoginSession,
    MediaCleanup,
    Message,
    Notification,
    Order,
    OrderLookupAttempt,
    Product,
    ProductVariant,
    ReturnRequest,
    Store,
    StoreMember,
    StorefrontEvent,
    User,
)
from schemas import ADDRESS_FIELDS, SuspensionUpdate, normalize_phone, strip_controls
import media
import uuid

logger = logging.getLogger("marketday")


def configure_logging() -> None:
    """One basicConfig per process; shared with the email worker. Never log message bodies or exception text - both carry buyer data."""
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(), format="%(asctime)s %(levelname)s %(name)s %(message)s")


@asynccontextmanager
async def lifespan(_app):
    configure_logging()
    # Checked at server startup, not import, so the email worker can import this module without web-only secrets.
    check_production_config()
    logger.info("startup returns_enabled=%s", returns_enabled())
    yield


app = FastAPI(title="Marketday Storefront API", version="1.0.0", lifespan=lifespan)
origins = [
    origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:8788,http://127.0.0.1:8788,http://localhost:8000").split(",") if origin.strip()
]
PASSWORD_ITERATIONS = 260_000
SESSION_DAYS = 30
SLUG_RESERVED = {"api", "admin", "login", "signup", "assets", "www", "checkout", "orders"}
ROLE_PERMISSIONS = {
    "owner": {"manage_settings", "manage_products", "manage_orders", "record_payments", "manage_messages", "manage_team", "view_analytics", "view_operations"},
    "manager": {"manage_products", "manage_orders", "record_payments", "manage_messages", "view_analytics", "view_operations"},
    "fulfillment": {"manage_products", "manage_orders", "view_analytics"},
    "support": {"manage_orders", "manage_messages"},
}
PAYMENT_TRANSITIONS = {"pending": {"partially_paid", "paid"}, "partially_paid": {"paid"}}
RESTOCK_REASONS = {"cancelled": "cancel", "returned_to_origin": "rto"}  # status -> inventory ledger reason
# Undoing a mistaken receipt is owner-only so staff cannot quietly reopen a balance they already confirmed.
PAYMENT_CORRECTIONS = {"paid": {"partially_paid", "pending"}, "partially_paid": {"pending"}}
# scope -> (max attempts, window seconds)
# ponytail: order-ip 10/h per IP can block shoppers sharing one CGNAT address; raise it or key per (store, ip) if that shows up
AUTH_RATE_LIMITS = {
    "login-ip": (20, 900),
    "login-email-ip": (10, 900),
    "login-email": (100, 900),
    "register-ip": (10, 3600),
    "reset-ip": (10, 900),
    "verify-user": (5, 900),
    "order-ip": (10, 3600),
    "discount-fail-ip": (30, 3600),
    "event-session": (60, 600),
    "event-ip": (300, 600),
    "cart-ip": (30, 900),
    "cart-restore-ip": (30, 900),
    "cart-new-email-ip": (5, 86400),
    "history-ip": (10, 900),
    "history-email": (5, 900),
    # Customer buckets are keyed per store so a busy storefront can never lock the merchant out of their own login.
    "cust-register-ip": (10, 3600),
    "cust-login-ip": (20, 900),
    "cust-login-email-ip": (10, 900),
    "cust-verify": (5, 900),
    "cust-reset-ip": (10, 900),
    "cust-reset-email": (5, 900),
    "report-ip": (10, 3600),
    "admin-reauth": (5, 900),
}


def check_public_app_url():
    """Email, share and product-feed links are absolute, so a missing PUBLIC_APP_URL points shoppers at localhost. Shared with the email worker."""
    if os.getenv("ENVIRONMENT", "development").lower() != "production":
        return
    if not os.getenv("PUBLIC_APP_URL", "").startswith("https://"):
        raise RuntimeError("Production requires PUBLIC_APP_URL to be an https:// URL")


def check_production_config():
    if os.getenv("ENVIRONMENT", "development").lower() != "production":
        return
    if len(os.getenv("MEDIA_SIGNING_KEY", "").encode()) < 32:
        raise RuntimeError("Production requires a MEDIA_SIGNING_KEY with at least 32 bytes")
    if not origins or "*" in origins or any(origin.startswith("http://") or "localhost" in origin for origin in origins):
        raise RuntimeError("Production ALLOWED_ORIGINS must contain explicit HTTPS origins")
    check_public_app_url()


@app.middleware("http")
async def security_headers(request: Request, call_next):
    # Generated, never taken from a client header: a caller-supplied id could carry newlines and forge log lines.
    request.state.request_id = uuid.uuid4().hex[:12]
    origin = request.headers.get("origin")
    allowed_origin = origin in origins
    if origin and not allowed_origin:
        parsed = urllib.parse.urlsplit(origin)
        if parsed.scheme == "https" and parsed.hostname and not parsed.port:
            with SessionLocal() as session:
                allowed_origin = bool(
                    session.scalar(select(Store.id).where(Store.custom_domain == parsed.hostname.lower(), Store.domain_verification_token.is_(None)))
                )
    started = time.perf_counter()
    response = Response(status_code=204) if request.method == "OPTIONS" else await call_next(request)
    if origin and allowed_origin:
        response.headers["Access-Control-Allow-Origin"] = origin
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, PATCH, DELETE, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = "Authorization, Content-Type, X-Conversation-Token"
        response.headers["Access-Control-Max-Age"] = "600"
        response.headers.add_vary_header("Origin")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(self), microphone=(self), geolocation=()")
    if request.url.scheme == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if request.url.path.startswith("/auth/") or (request.url.path.startswith("/stores/") and request.url.path.count("/") > 2):
        response.headers.setdefault("Cache-Control", "no-store")
    response.headers["X-Request-Id"] = request.state.request_id
    # Route template only (never the raw path or query string, which can carry tokens and emails).
    route = request.scope.get("route")
    logger.info(
        "request method=%s route=%s status=%s ms=%d request_id=%s",
        request.method,
        getattr(route, "path", "unmatched"),
        response.status_code,
        (time.perf_counter() - started) * 1000,
        request.state.request_id,
    )
    return response


@app.exception_handler(Exception)
async def log_unhandled_error(request: Request, error: Exception):
    """Logs where a 500 came from and hands the caller a generic body with the same id to quote."""
    request_id = getattr(request.state, "request_id", "-")
    frames = traceback.extract_tb(error.__traceback__)
    # Type and code location only: str(error) can carry buyer data (a SQLAlchemy error prints its statement parameters).
    where = f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else "unknown"
    route = request.scope.get("route")
    logger.error(
        "unhandled error method=%s route=%s request_id=%s error=%s at=%s",
        request.method,
        getattr(route, "path", "unmatched"),
        request_id,
        type(error).__name__,
        where,
    )
    return JSONResponse({"detail": "Internal server error", "request_id": request_id}, status_code=500)


def utcnow():
    return datetime.now(timezone.utc)


def audit(db: Session, store: Store, actor: User | None, action: str, resource_type: str, resource_id) -> None:
    db.add(
        AuditLog(store_id=store.id, actor_user_id=actor.id if actor else None, action=action, resource_type=resource_type, resource_id=str(resource_id)[:80])
    )


def record_stock(
    db: Session, store_id: int, stocked: Product | ProductVariant, reason: str, change: int, actor: User | None = None, order_id: int | None = None
) -> None:
    """Appends an inventory ledger row; call after flush so ids exist. Zero changes are skipped."""
    if change:
        variant = stocked if isinstance(stocked, ProductVariant) else None
        db.add(
            InventoryAdjustment(
                store_id=store_id,
                product_id=variant.product_id if variant else stocked.id,
                variant_id=variant.id if variant else None,
                actor_user_id=actor.id if actor else None,
                order_id=order_id,
                reason=reason,
                change=change,
                quantity=stocked.inventory,
            )
        )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt, expected = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(authorization: str | None = Header(default=None), db: Session = Depends(get_db)) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Sign in to continue")
    raw_token = authorization[7:].strip()
    session = db.get(LoginSession, token_digest(raw_token)) if raw_token else None
    expires_at = session.expires_at.replace(tzinfo=timezone.utc) if session and session.expires_at.tzinfo is None else (session.expires_at if session else None)
    if not session or expires_at <= utcnow():
        raise HTTPException(401, "Your session expired. Sign in again.")
    user = db.get(User, session.user_id)
    if not user:
        raise HTTPException(401, "Your session is no longer valid")
    if user.suspended_at:  # one guard here covers every signed-in route
        raise HTTPException(403, suspension_message("This account is suspended", user.suspension_reason))
    return user


def suspension_message(prefix: str, reason: str) -> str:
    return f"{prefix}: {reason}" if reason else f"{prefix}. Contact support."


def store_role(store: Store, user: User, db: Session) -> str | None:
    if store.owner_id == user.id:
        return "owner"
    if not user.email_verified_at:  # invites bind by email, so the address must be proven first
        return None
    membership = db.scalar(select(StoreMember).where(StoreMember.store_id == store.id, StoreMember.user_id == user.id))
    return membership.role if membership else None


def owner_store(slug: str, user: User, db: Session, permission: str | None = None) -> Store:
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))
    if not store:
        raise HTTPException(404, "Store not found")
    role = store_role(store, user, db)
    if not role or (permission and permission not in ROLE_PERMISSIONS[role]):
        raise HTTPException(404, "Store not found")
    # A suspended store is frozen, not hidden: /stores still lists it with the reason so the team can appeal.
    if store.suspended_at:
        raise HTTPException(403, suspension_message("This store is suspended", store.suspension_reason))
    return store


def public_store_or_404(slug: str, db: Session) -> Store:
    """Every public storefront route resolves its store here, so one check freezes a suspended shop everywhere."""
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))
    if not store:
        raise HTTPException(404, "This store could not be found")
    if store.suspended_at:
        raise HTTPException(403, suspension_message("This store is suspended", store.suspension_reason))
    return store


def stock_threshold(store: Store, product: Product) -> int:
    return (store.low_stock_threshold or 0) if product.low_stock_threshold is None else product.low_stock_threshold


def product_payload(product: Product):
    return {
        "id": product.id,
        "name": product.name,
        "description": product.description,
        "category": product.category,
        "price": float(product.price),
        "inventory": product.inventory,
        "low_stock_threshold": product.low_stock_threshold,
        "image_url": media.public_url(product.image_key) if product.image_key else None,
        "image_key": product.image_key,
        "pending_image_url": product.pending_image_url,
        "image_import_error": product.image_import_error,
        "published": product.published,
        "variants": [
            {"id": v.id, "name": v.name, "sku": v.sku, "price": float(v.price) if v.price is not None else None, "inventory": v.inventory}
            for v in product.variants
        ],
    }


def public_product_payload(product: Product):
    result = product_payload(product)
    result.pop("image_key", None)
    result.pop("pending_image_url", None)
    result.pop("image_import_error", None)
    result.pop("low_stock_threshold", None)
    for variant in result["variants"]:
        variant.pop("sku", None)
    return result


def store_payload(store: Store):
    result = {
        "id": store.id,
        "name": store.name,
        "slug": store.slug,
        "description": store.description,
        "template": store.template,
        "palette": store.palette,
        "currency": store.currency,
        "shipping_fee": float(store.shipping_fee or 0),
        "tax_rate": float(store.tax_rate or 0),
        "cod_risk_threshold": store.cod_risk_threshold or 0,
        "seo_title": store.seo_title or "",
        "seo_description": store.seo_description or "",
        "low_stock_threshold": store.low_stock_threshold or 0,
        "retention_days": store.retention_days or 0,
        "analytics_enabled": bool(store.analytics_enabled),
        "cart_reminders_enabled": bool(store.cart_reminders_enabled),
        "cart_reminder_message": store.cart_reminder_message or "",
        "unconfirmed_cancel_hours": store.unconfirmed_cancel_hours or 0,
        "return_window_days": store.return_window_days or 0,
        "return_policy": store.return_policy or "",
        "returns_enabled": returns_enabled(),
        "custom_domain": store.custom_domain or "",
        "domain_verified": bool(store.custom_domain and not store.domain_verification_token),
        "advance_mode": store.advance_mode or "off",
        "advance_value": float(store.advance_value or 0),
        "advance_min_order_total": float(store.advance_min_order_total or 0),
        "advance_payment_instructions": store.advance_payment_instructions or "",
        "advance_payments_enabled": advance_payments_enabled(),
        "suspended": bool(store.suspended_at),
        "suspension_reason": store.suspension_reason or "",
    }
    return result


def advance_payments_enabled() -> bool:
    """Advance prepayment is parked until payments (#7) land; checkout is cash on delivery only unless this is set."""
    return os.getenv("ADVANCE_PAYMENTS_ENABLED", "").lower() in ("1", "true", "yes")


def advance_due_for(store: Store, total: Decimal, flagged: bool = False) -> Decimal:
    """Advance the buyer prepays by bank transfer/Raast; snapshotted on the order so later setting changes never alter it.
    A flagged COD number (PRD 7.19) pays it whatever the order size."""
    if not advance_payments_enabled() or (store.advance_mode or "off") == "off" or (not flagged and total < Decimal(store.advance_min_order_total or 0)):
        return Decimal("0.00")
    value = Decimal(store.advance_value or 0)
    due = value if store.advance_mode == "fixed" else total * value / Decimal("100")
    return min(total, due).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def order_receipt(order: Order, message: str) -> dict:
    return {
        "order_number": order.order_number,
        "status": order.status,
        "subtotal": float(order.subtotal),
        "shipping": float(order.shipping),
        "tax": float(order.tax),
        "discount": float(order.discount),
        "total": float(order.total),
        "currency": order.currency,
        "payment_method": order.payment_method,
        "payment_status": order.payment_status,
        "advance_due": float(order.advance_due or 0),
        "advance_instructions": order.advance_instructions or "",
        "message": message,
        # only for stores with shipping zones, so a v1 flat-fee store's receipt keeps its exact shape
        **({"shipping_method": order.shipping_method, "shipping_estimate": order.shipping_estimate} if order.shipping_method else {}),
    }


def queue_email(db: Session, event_key: str, recipient: str, subject: str, body: str, store_id: int | None = None):
    if recipient:
        db.add(EmailOutbox(store_id=store_id, event_key=event_key, recipient=recipient, subject=subject, body=body))


def queue_email_verification(db: Session, user: User) -> str:
    raw_token = secrets.token_urlsafe(32)
    now = utcnow()
    db.query(EmailVerificationToken).filter(
        EmailVerificationToken.user_id == user.id,
        EmailVerificationToken.used_at.is_(None),
    ).update({EmailVerificationToken.used_at: now})
    db.add(
        EmailVerificationToken(
            token_hash=token_digest(raw_token),
            user_id=user.id,
            expires_at=now + timedelta(days=2),
        )
    )
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    queue_email(
        db,
        f"email-verification:{user.id}:{int(now.timestamp() // 60)}",
        user.email,
        "Verify your Marketday email",
        f"Verify your Marketday email within 48 hours: {app_url}/index.html#verify_email={raw_token}\n\n"
        "You will be asked to sign in first. If you did not create this Marketday account, ignore this email.",
    )
    return raw_token


def alert_low_stock(db: Session, store: Store, owner_email: str, items: list[tuple[str, int]], event_key: str) -> None:
    if not items:
        return
    lines = "\n".join(f"- {label}: {left} left" for label, left in items)
    title = f"Low stock: {items[0][0]}" + (f" and {len(items) - 1} more" if len(items) > 1 else "")
    db.add(Notification(store_id=store.id, kind="low_stock", title=title[:160], body=f"Stock fell below your alert level.\n{lines}"))
    queue_email(
        db,
        event_key,
        owner_email,
        f"Low stock at {store.name}",
        f"These items fell below your alert level:\n{lines}\n\nSign in to Marketday to restock.",
        store.id,
    )


def validate_variant_options(variants) -> None:
    names = [variant.name.strip().casefold() for variant in variants]
    skus = [variant.sku.strip().casefold() for variant in variants if variant.sku and variant.sku.strip()]
    if len(names) != len(set(names)):
        raise HTTPException(422, "Each product option must have a unique name")
    if len(skus) != len(set(skus)):
        raise HTTPException(422, "Each product option must have a unique SKU")


def apply_cart_unsubscribe(db: Session, token_hash: str) -> None:
    for attempt in range(2):  # the second pass runs after a concurrent click won the suppression insert, and finds it
        token = db.get(CartUnsubscribeToken, token_hash)
        if not token:
            return
        if not db.get(CartReminderSuppression, token.email_canon_hash):
            db.add(CartReminderSuppression(email_hash=token.email_canon_hash))
        # Suppression is global, so cancel this inbox's pending reminders everywhere; only the emailing store's bag is deleted.
        # Locked in id order (no deadlock between concurrent requests) so a sweep mid-transaction cannot commit a reminder after this.
        for cart in db.scalars(
            select(AbandonedCart).where(AbandonedCart.email_canon_hash == token.email_canon_hash).order_by(AbandonedCart.id).with_for_update()
        ).all():
            cancel_cart_reminders(db, cart)
            if cart.store_id == token.store_id:
                db.delete(cart)
        try:
            db.commit()
            return
        except IntegrityError:
            db.rollback()
            if attempt:
                raise


PAGE_LIMIT_DEFAULT = 50
PAGE_LIMIT_MAX = 200


def keyset_page(db: Session, stmt, id_column, limit: int, before_id: int | None) -> tuple[list, int | None]:
    # Newest-first by primary key: unique and monotonic, so rows sharing a created_at are never skipped between pages.
    if not 1 <= limit <= PAGE_LIMIT_MAX:
        raise HTTPException(422, f"limit must be between 1 and {PAGE_LIMIT_MAX}")
    if before_id is not None and before_id < 1:
        raise HTTPException(422, "before_id must be a positive id")
    if before_id is not None:
        stmt = stmt.where(id_column < before_id)
    rows = db.scalars(stmt.order_by(id_column.desc()).limit(limit + 1)).unique().all()
    return rows[:limit], (rows[limit - 1].id if len(rows) > limit else None)


CATALOG_OFFSET_MAX = 5000


def lowest_price_column():
    """The lowest price a product can actually be bought at.

    Checkout requires a variant once a product has any, so a variant-priced product never sells at its
    base price; a variant with no price of its own does sell at the base price, hence the inner coalesce.
    """
    cheapest_variant = (
        select(func.min(func.coalesce(ProductVariant.price, Product.price))).where(ProductVariant.product_id == Product.id).correlate(Product).scalar_subquery()
    )
    return func.coalesce(cheapest_variant, Product.price)


def whatsapp_link(store: Store, order: Order) -> str | None:
    digits = re.sub(r"\D", "", order.buyer_phone or "")
    if not digits:
        return None
    # wa.me needs the international form; PKR stores get local 03xx numbers, so assume +92 for the link only.
    # ponytail: non-PKR stores with local leading-0 numbers get an unusable link; a country-aware rewrite is the upgrade path.
    if store.currency == "PKR" and digits.startswith("0"):
        digits = "92" + digits[1:]
    text = (
        f"Hello {order.buyer_name}, please confirm your cash-on-delivery order #{order.order_number} from {store.name} "
        f"for {order.currency} {order.total:.2f}. Reply YES to confirm or NO to cancel."
    )
    return f"https://wa.me/{digits}?text=" + urllib.parse.quote(text)


def cancel_stale_unconfirmed_orders(db: Session, now: datetime | None = None) -> int:
    """Cancel and restock unconfirmed orders older than each store's auto-cancel window; returns the count."""
    now = now or utcnow()
    cancelled = 0
    for store_id, hours in db.execute(select(Store.id, Store.unconfirmed_cancel_hours).where(Store.unconfirmed_cancel_hours > 0)).all():
        # Commit per order: holding one order's product locks while taking the next one's could deadlock with checkouts.
        try:
            store = db.get(Store, store_id)
            stale = select(Order).where(
                Order.store_id == store_id, Order.status == "unconfirmed", Order.payment_status == "pending", Order.created_at < now - timedelta(hours=hours)
            )
            for order_id in db.scalars(stale.with_only_columns(Order.id).order_by(Order.id)).all():
                # Re-checked under the lock: the buyer may have confirmed since the list was read.
                order = db.scalar(stale.where(Order.id == order_id).with_for_update(skip_locked=True).execution_options(populate_existing=True))
                if order:
                    apply_order_status(db, store, order, "cancelled", None)
                db.commit()
                cancelled += bool(order)
        except Exception as error:
            db.rollback()
            logger.error("unconfirmed order sweep failed store=%s error=%s", store_id, type(error).__name__)
    return cancelled


def retention_filters(store: Store, cutoff: datetime):
    """What a store's retention policy covers, as (model, conditions). The delete and its CSV preview share this,
    so for one cutoff the download lists exactly the rows the policy removes."""
    conversations = select(Conversation.id).where(Conversation.store_id == store.id)
    # A thread with nothing newer than the cutoff is gone once its messages are, and it still holds the buyer's name and
    # email. Deleted after the messages; the condition reads the same either side of that delete, so the preview matches.
    newer = select(Message.id).where(Message.conversation_id == Conversation.id, Message.created_at >= cutoff).exists()
    return (
        (Message, (Message.conversation_id.in_(conversations), Message.created_at < cutoff)),
        (Conversation, (Conversation.store_id == store.id, Conversation.created_at < cutoff, ~newer)),
        (AuditLog, (AuditLog.store_id == store.id, AuditLog.created_at < cutoff)),
        (StorefrontEvent, (StorefrontEvent.store_id == store.id, StorefrontEvent.created_at < cutoff)),
    )


def apply_retention(db: Session, store: Store, now: datetime) -> dict[str, int]:
    """Delete the store's rows older than its retention period; returns rows deleted per table. Caller commits."""
    if not store.retention_days:
        return {model.__tablename__: 0 for model, _ in retention_filters(store, now)}
    cutoff = now - timedelta(days=store.retention_days)
    filters = retention_filters(store, cutoff)
    attachment_keys = set(db.scalars(select(Message.attachment_key).where(*filters[0][1], Message.attachment_key.is_not(None))))
    deleted = {
        model.__tablename__: db.execute(delete(model).where(*conditions).execution_options(synchronize_session=False)).rowcount for model, conditions in filters
    }
    # A buyer can reuse an upload key on a later message, so only drop files no surviving message points at.
    attachment_keys -= set(db.scalars(select(Message.attachment_key).where(Message.attachment_key.in_(attachment_keys)))) if attachment_keys else set()
    # Deleted before the caller commits: if the commit fails, the next run deletes these messages anyway.
    for key in attachment_keys:
        try:
            media.delete_object(key)
        except Exception as error:  # an orphaned file is not worth failing the store's retention run over
            logger.warning("attachment delete failed store=%s error=%s", store.id, type(error).__name__)
    return deleted


def apply_retention_policies(db: Session, now: datetime | None = None) -> int:
    """Apply every store's retention period (the worker's daily job); returns how many stores lost rows."""
    now = now or utcnow()
    applied = 0
    # A suspended store, or one whose owner is suspended, is frozen for review: its messages and audit trail are
    # evidence, and the owner cannot sign in to download them first.
    for store_id in db.scalars(
        select(Store.id).join(User, User.id == Store.owner_id).where(Store.retention_days > 0, Store.suspended_at.is_(None), User.suspended_at.is_(None))
    ).all():
        # Commit per store so one store's failure does not roll back the others.
        try:
            store = db.get(Store, store_id)
            deleted = apply_retention(db, store, now)
            if any(deleted.values()):
                audit(db, store, None, "retention.applied", "store", store.id)
            db.commit()
            if any(deleted.values()):
                logger.info("retention applied store=%s %s", store_id, deleted)  # counts only
                applied += 1
        except Exception as error:
            db.rollback()
            logger.error("retention sweep failed store=%s error=%s", store_id, type(error).__name__)
    return applied


def queue_media_cleanup(db: Session, key: str | None) -> None:
    """Have the worker look at a product image later and delete it if nothing uses it. Caller commits."""
    if key and key.startswith("products/"):
        db.add(MediaCleanup(key=key))


def product_image_ready(db: Session, store: Store, key: str) -> bool:
    """Whether a product may use this uploaded image. Locks its cleanup rows, so the worker cannot delete it meanwhile."""
    if not media.valid_key_for_store(key, store.id):
        return False
    db.scalars(select(MediaCleanup).where(MediaCleanup.key == key).order_by(MediaCleanup.id).with_for_update()).all()
    return media.object_exists(key)


def restock_order_items(db: Session, store: Store, order: Order, reason: str, actor: User | None) -> None:
    """Put an order's quantities back on the shelf and log each move. Deleted products are skipped. Caller commits."""
    product_ids = {item.product_id for item in order.items if item.product_id is not None}
    variant_ids = {item.variant_id for item in order.items if item.variant_id is not None}
    restock = (
        db.scalars(select(Product).where(Product.store_id == store.id, Product.id.in_(product_ids)).order_by(Product.id).with_for_update()).all()
        if product_ids
        else []
    )
    restock_variants = (
        db.scalars(select(ProductVariant).where(ProductVariant.id.in_(variant_ids)).order_by(ProductVariant.id).with_for_update()).all() if variant_ids else []
    )
    by_id = {product.id: product for product in restock}
    by_variant = {variant.id: variant for variant in restock_variants}
    for item in order.items:
        if item.variant_id in by_variant:
            by_variant[item.variant_id].inventory += item.quantity
            record_stock(db, store.id, by_variant[item.variant_id], reason, item.quantity, actor, order.id)
        elif item.variant_id is None and item.product_id in by_id:
            by_id[item.product_id].inventory += item.quantity
            record_stock(db, store.id, by_id[item.product_id], reason, item.quantity, actor, order.id)


def apply_order_status(db: Session, store: Store, order: Order, status: str, actor: User | None) -> None:
    """Move an already-validated order to status: restock on cancel/RTO, settle payment, audit, notify. Caller commits."""
    if status in RESTOCK_REASONS and order.status != status:
        restock_order_items(db, store, order, RESTOCK_REASONS[status], actor)
    changed = status != order.status
    order.status = status
    # Settle COD only on the transition into completed, so an owner's later correction on a completed order sticks.
    if changed and status == "completed" and order.payment_method == "cash_on_delivery" and order.payment_status != "paid":
        audit(db, store, actor, f"order.payment_updated:{order.payment_status}->paid", "order", order.order_number)
        order.payment_status = "paid"
    if status in RESTOCK_REASONS and order.payment_status == "pending":
        if status == "cancelled":  # a refused parcel still used the code; only a cancelled unpaid order gives it back
            release_discount(db, order)
        audit(db, store, actor, "order.payment_updated:pending->cancelled", "order", order.order_number)
        order.payment_status = "cancelled"
    if changed:
        audit(db, store, actor, "order.status_changed", "order", order.order_number)
        db.add(
            Notification(
                store_id=store.id,
                order_id=order.id,
                kind="order_status",
                title=f"Order #{order.order_number} updated",
                body="Parcel returned by the courier; stock put back." if status == "returned_to_origin" else f"Order status changed to {status}.",
                is_read=False,
            )
        )
        if status != "returned_to_origin":  # no buyer email for a refused parcel
            tracking = "".join(f"\n{label}: {value}" for label, value in (("Courier", order.courier), ("Tracking number", order.tracking_number)) if value)
            queue_email(
                db,
                f"order:{order.order_number}:status:{status}",
                order.buyer_email,
                f"Order {order.order_number} update",
                f"Hello {order.buyer_name},\n\nYour order from {store.name} is now {status}. Sign in to contact the store if you have questions."
                + (f"\n{tracking}" if tracking else ""),
                store.id,
            )


def cod_risk_counts(db: Session, store_id: int, phones) -> dict[str, dict[str, int]]:
    """Refused (returned_to_origin) and cancelled orders per phone at one store only - never across stores."""
    counts = {}
    for phone, status, count in db.execute(
        select(Order.buyer_phone, Order.status, func.count(Order.id))
        .where(Order.store_id == store_id, Order.buyer_phone.in_(set(phones)), Order.status.in_(("returned_to_origin", "cancelled")))
        .group_by(Order.buyer_phone, Order.status)
    ).all():
        counts.setdefault(phone, {"refused": 0, "cancelled": 0})["refused" if status == "returned_to_origin" else "cancelled"] = count
    return counts


def release_discount(db: Session, order: Order) -> None:
    redemption = db.scalar(select(DiscountRedemption).where(DiscountRedemption.order_id == order.id))
    if redemption:
        code = db.scalar(select(DiscountCode).where(DiscountCode.id == redemption.code_id).with_for_update())
        code.uses = max(0, code.uses - 1)
        db.delete(redemption)


def client_ip(request: Request) -> str:
    # On Render (RENDER=true is set on its services) the browser calls the API directly on onrender.com and
    # request.client is Render's proxy, so the socket peer would put every visitor in one bucket. Render's edge
    # was observed to run on Cloudflare, which always overwrites CF-Connecting-IP; Render also appends the
    # connecting IP to X-Forwarded-For, so only its rightmost entry is trustworthy (the leftmost is
    # client-controlled). Elsewhere headers are spoofable, so use the socket peer.
    # ponytail: this topology is unverified from the repo; confirm with a live probe (send a spoofed
    # CF-Connecting-IP and check it is not honoured). If the edge changes, per-IP buckets may become spoofable
    # or collapse to one shared proxy IP; the per-email login limits are IP-independent.
    if os.getenv("ENVIRONMENT", "development").lower() == "production" or os.getenv("RENDER"):
        if cf_ip := request.headers.get("cf-connecting-ip", "").strip():
            return cf_ip
        forwarded = [part.strip() for part in request.headers.get("x-forwarded-for", "").split(",") if part.strip()]
        if forwarded:
            return forwarded[-1]
    return request.client.host if request.client else "unknown"


def ip_bucket(ip: str) -> str:
    # an IPv6 client usually controls a whole /64, so per-address buckets would be free to rotate past
    try:
        addr = ipaddress.ip_address(ip)  # accepts a %zone suffix
    except ValueError:
        return ip
    if addr.version == 4:
        return str(addr)
    if addr.ipv4_mapped:  # dual-stack hosts report IPv4 clients as ::ffff:a.b.c.d, which would all share one /64
        return str(addr.ipv4_mapped)
    return str(ipaddress.ip_network(f"{addr}/64", strict=False))


def throttle_digest(value: str) -> str:
    return hmac.new(os.getenv("MEDIA_SIGNING_KEY", "local-development-order-lookup-key").encode(), value.encode(), hashlib.sha256).hexdigest()


def enforce_auth_limit(db: Session, scope: str, value: str, message: str = "Too many attempts. Try again later.") -> str:
    """Raise 429 when the scope/value bucket is exhausted; return its key for record_auth_attempts."""
    # ponytail: count-then-insert is not atomic; concurrent bursts can overshoot by the concurrency level. Use SELECT ... FOR UPDATE / a counter row if that matters.
    limit, window = AUTH_RATE_LIMITS[scope]
    key = auth_key(scope, value)
    attempts = (
        db.scalar(select(func.count(AuthAttempt.id)).where(AuthAttempt.key_hash == key, AuthAttempt.attempted_at >= utcnow() - timedelta(seconds=window))) or 0
    )
    if attempts >= limit:
        raise HTTPException(429, message, headers={"Retry-After": str(window)})
    return key


def auth_key(scope: str, value: str) -> str:
    return throttle_digest(f"auth:{scope}:{value}")


def record_auth_attempts(db: Session, *keys: str) -> None:
    now = utcnow()
    # ponytail: prunes on every login, order and storefront event; sample it (e.g. 1 in 100) or move it to a scheduled job if traffic grows
    db.query(AuthAttempt).filter(AuthAttempt.attempted_at < now - timedelta(days=1)).delete(synchronize_session=False)
    db.add_all(AuthAttempt(key_hash=key, attempted_at=now) for key in keys)
    db.commit()


def record_order_lookup_attempt(store_id: int, request: Request, db: Session) -> None:
    client_hash = throttle_digest(f"{store_id}:{ip_bucket(client_ip(request))}")
    now = utcnow()
    window_start = now - timedelta(minutes=15)
    day_ago = now - timedelta(days=1)
    db.query(OrderLookupAttempt).filter(
        OrderLookupAttempt.store_id == store_id,
        OrderLookupAttempt.client_hash == client_hash,
        OrderLookupAttempt.attempted_at < day_ago,
    ).delete(synchronize_session=False)
    attempts = (
        db.scalar(
            select(func.count(OrderLookupAttempt.id)).where(
                OrderLookupAttempt.store_id == store_id,
                OrderLookupAttempt.client_hash == client_hash,
                OrderLookupAttempt.attempted_at >= window_start,
            )
        )
        or 0
    )
    if attempts >= 10:
        db.rollback()
        raise HTTPException(429, "Too many order lookup attempts. Try again in 15 minutes.", headers={"Retry-After": "900"})
    db.add(OrderLookupAttempt(store_id=store_id, client_hash=client_hash, attempted_at=now))
    db.commit()


def find_customer_order(db: Session, store_id: int, order_number: str, email: str, phone: str) -> Order | None:
    """Match a customer's order only when number, email and phone all agree (call record_order_lookup_attempt first)."""
    return (
        db.scalars(
            select(Order)
            .options(joinedload(Order.items))
            .where(
                Order.store_id == store_id,
                Order.order_number == order_number.strip().upper(),
                Order.buyer_email == email.strip().lower(),
                # Legacy orders kept the phone as typed; new ones store it normalized.
                Order.buyer_phone.in_({phone.strip(), normalize_phone(phone)}),
            )
        )
        .unique()
        .first()
    )


def review_display_name(buyer_name: str) -> str:
    """Public name for a review: the buyer's first name, or "Customer" when it looks like an email, number, handle or markup."""
    first = (strip_controls(buyer_name).split() or [""])[0]
    return first if 0 < len(first) <= 20 and not any(c.isdigit() or c in '@"<>&`' for c in first) else "Customer"


def conversation_access(
    slug: str, conversation_id: int, authorization: str | None, customer_token: str | None, db: Session
) -> tuple[Conversation, str, User | None]:
    conversation = db.get(Conversation, conversation_id)
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))
    if not store or not conversation or conversation.store_id != store.id:
        raise HTTPException(404, "Conversation not found")
    if store.suspended_at:
        raise HTTPException(403, suspension_message("This store is suspended", store.suspension_reason))
    # The conversation token comes first: a signed-in shopper also sends a customer session, which is not a merchant one.
    if customer_token and hmac.compare_digest(conversation.customer_token_hash, token_digest(customer_token)):
        return conversation, "customer", None
    if authorization:
        user = current_user(authorization, db)
        role = store_role(store, user, db)
        if not role or "manage_messages" not in ROLE_PERMISSIONS[role]:
            raise HTTPException(404, "Conversation not found")
        return conversation, "merchant", user
    raise HTTPException(401, "Sign in or provide the conversation access token")


RETURN_REASONS = {
    "damaged": "Arrived damaged",
    "wrong_item": "Wrong item sent",
    "not_as_described": "Not as described",
    "no_longer_needed": "No longer needed",
    "other": "Other",
}
# A refund is tracked apart from the order: approving a return owes the money, marking it refunded settles it.
REFUND_TRANSITIONS = {"none": {"pending"}, "pending": {"refunded"}, "refunded": set()}


def returns_enabled() -> bool:
    """Returns are held back from 1.0: off platform-wide unless RETURNS_ENABLED is set. Saved windows are kept."""
    return os.getenv("RETURNS_ENABLED", "").lower() in {"1", "true", "yes"}


def return_window_close(store: Store, order: Order) -> datetime | None:
    """When returns close for an order, or None when the shop takes none. Counted from the order date, which is
    the date on the buyer's receipt; no completion date is recorded.
    ponytail: switch to a completion date if shops complain the window burns while an order is still in transit."""
    days = (store.return_window_days or 0) if returns_enabled() else 0
    return as_utc(order.created_at) + timedelta(days=days) if days > 0 else None


def return_payload(row: ReturnRequest, order: Order) -> dict:
    return {
        "id": row.id,
        "order_number": order.order_number,
        "buyer_name": order.buyer_name,
        "currency": order.currency,
        "total": float(order.total),
        "reason": row.reason,
        "reason_label": RETURN_REASONS.get(row.reason, row.reason),
        "notes": row.notes,
        "status": row.status,
        "resolution": row.resolution,
        "refund_status": row.refund_status,
        "restocked": bool(row.restocked),
        "created_at": row.created_at.isoformat(),
        "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None,
    }


def buyer_order_history(db: Session, store_id: int, email: str) -> dict:
    """Every order a buyer email has placed at one store. Tenant scoping is the store_id filter."""
    # ponytail: capped at 100 newest, paginate if repeat buyers exceed it
    orders = (
        db.scalars(
            select(Order)
            .options(joinedload(Order.items))
            .where(Order.store_id == store_id, Order.buyer_email == email)
            .order_by(Order.created_at.desc())
            .limit(100)
        )
        .unique()
        .all()
    )
    return {
        "orders": [
            {
                "order_number": o.order_number,
                "created_at": o.created_at.isoformat(),
                "status": o.status,
                "payment_status": o.payment_status,
                "currency": o.currency,
                "subtotal": float(o.subtotal),
                "shipping": float(o.shipping),
                "tax": float(o.tax),
                # No buyer name/email/phone/address: the emailed history link is weaker auth than a password.
                "discount": float(o.discount),
                "total": float(o.total),
                "courier": o.courier,
                "tracking_number": o.tracking_number,
                "items": [{"name": i.product_name, "quantity": i.quantity, "unit_price": float(i.unit_price)} for i in o.items],
            }
            for o in orders
        ]
    }


# --- Buyer accounts (optional; guest checkout and the emailed history link both keep working) ---


def as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; compare everything in UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def customer_payload(customer: Customer) -> dict:
    return {"id": customer.id, "email": customer.email, "name": customer.name, "email_verified": bool(customer.email_verified_at)}


def issue_customer_session(db: Session, customer: Customer) -> str:
    raw_token = secrets.token_urlsafe(32)
    db.add(CustomerToken(token_hash=token_digest(raw_token), customer_id=customer.id, purpose="session", expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    return raw_token


def spend_customer_token(db: Session, raw_token: str, purpose: str, store: Store) -> Customer:
    """Consumes a single-use verify/reset token and returns its owner, or 400 for anything off."""
    invalid = HTTPException(400, "This link is invalid or expired. Request a new one.")
    token = db.get(CustomerToken, token_digest(raw_token))
    if not token or token.purpose != purpose or token.used_at or as_utc(token.expires_at) <= utcnow():
        raise invalid
    customer = db.get(Customer, token.customer_id)
    if not customer or customer.store_id != store.id:
        raise invalid
    token.used_at = utcnow()
    return customer


def current_customer(store: Store, authorization: str | None, db: Session, require_verified: bool = False) -> Customer:
    expired = HTTPException(401, "Your session expired. Sign in again.")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Sign in to continue")
    token = db.get(CustomerToken, token_digest(authorization[7:].strip()))
    if not token or token.purpose != "session" or as_utc(token.expires_at) <= utcnow():
        raise expired
    customer = db.get(Customer, token.customer_id)
    # A token from another shop is treated as no session at all, so one store's account never reads another's.
    if not customer or customer.store_id != store.id:
        raise expired
    if require_verified and not customer.email_verified_at:
        raise HTTPException(403, "Confirm your email address first - check your inbox for the link we sent.")
    return customer


def queue_customer_verification(db: Session, store: Store, customer: Customer) -> None:
    raw_token = secrets.token_urlsafe(32)
    db.query(CustomerToken).filter(CustomerToken.customer_id == customer.id, CustomerToken.purpose == "verify", CustomerToken.used_at.is_(None)).update(
        {CustomerToken.used_at: utcnow()}
    )
    db.add(CustomerToken(token_hash=token_digest(raw_token), customer_id=customer.id, purpose="verify", expires_at=utcnow() + timedelta(hours=24)))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    # No store_id: a live sign-in link must not be readable from (or resendable out of) the merchant's outbox.
    queue_email(
        db,
        f"customer-verify:{customer.id}:{token_digest(raw_token)[:32]}",
        customer.email,
        f"Confirm your email for {store.name}",
        f"Confirm your email to see your orders at {store.name} within 24 hours: {app_url}/store.html?slug={store.slug}#customer_verify={raw_token}",
    )


def address_payload(address: CustomerAddress) -> dict:
    return {
        "id": address.id,
        "label": address.label,
        "recipient_name": address.recipient_name,
        "phone": address.phone,
        "address": address.address,
        **{f: getattr(address, f) for f in ADDRESS_FIELDS},
        "is_default": address.is_default,
    }


def owned_address(db: Session, customer: Customer, address_id: int) -> CustomerAddress:
    address = db.get(CustomerAddress, address_id)
    if not address or address.customer_id != customer.id:
        raise HTTPException(404, "That saved address could not be found")
    return address


def clear_other_defaults(db: Session, customer: Customer, keep: CustomerAddress) -> None:
    """Exactly one default per customer; clear the others."""
    db.query(CustomerAddress).filter(CustomerAddress.customer_id == customer.id, CustomerAddress.id != keep.id).update({CustomerAddress.is_default: False})


def csv_text(rows: list[list[object]]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    for row in rows:
        writer.writerow([("'" + str(value) if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value) for value in row])
    return output.getvalue()


def csv_response(filename: str, chunks: Iterable[list[list[object]]]):
    """Streams the file one chunk of rows at a time; the byte-order mark makes Excel read it as UTF-8."""
    return StreamingResponse(
        itertools.chain(["\ufeff"], map(csv_text, chunks)),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"},
    )


def storefront_url(store: Store, base: str, product_id: int | None = None) -> str:
    if store.custom_domain and not store.domain_verification_token:
        return f"https://{store.custom_domain}/store.html" + (f"?product={product_id}" if product_id else "")
    return f"{base}/store.html?slug={store.slug}" + (f"&product={product_id}" if product_id else "")


def json_for_script(value) -> str:
    """JSON that cannot close or open markup when embedded inside a <script> element."""
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


# --- Abuse reporting and the platform-admin console ---


def platform_admin_emails() -> set[str]:
    """Operators are named in the environment, so no tenant-side record can hand out this role."""
    return {email.strip().lower() for email in os.getenv("PLATFORM_ADMIN_EMAILS", "").split(",") if email.strip()}


def platform_admin(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)) -> User:
    """Gate and access log for every /admin route. 404, so the console never advertises itself to tenant users."""
    if not user.email_verified_at or user.email.lower() not in platform_admin_emails():
        raise HTTPException(404, "Not found")
    # Path only, never the query string: /admin/search?q= carries the buyer email the responses deliberately mask,
    # and the audit trail is readable at /admin/audit-logs, so keeping it there would hand the address straight back.
    db.add(AuditLog(store_id=None, actor_user_id=user.id, action="admin.access", resource_type=request.method, resource_id=request.url.path[:80]))
    db.commit()  # logged before the handler runs, so a failed or denied attempt is still on the record
    return user


def admin_audit(db: Session, admin: User, action: str, resource_type: str, resource_id) -> None:
    # store_id stays null: a tenant under investigation must not see platform actions in their own audit view.
    db.add(AuditLog(store_id=None, actor_user_id=admin.id, action=action, resource_type=resource_type, resource_id=str(resource_id)[:80]))


def reauthenticate(db: Session, admin: User, password: str) -> None:
    key = enforce_auth_limit(db, "admin-reauth", str(admin.id))
    if not verify_password(password, admin.password_hash):
        record_auth_attempts(db, key)
        raise HTTPException(403, "Password is incorrect")


def mask_email(email: str) -> str:
    """Least privilege: an admin sees enough of a shopper's address to match a support ticket, not to contact them."""
    name, _, domain = (email or "").partition("@")
    return f"{name[:1]}{'*' * max(len(name) - 1, 1)}@{domain}" if domain else ""


def admin_store_row(store: Store, owner_email: str) -> dict:
    return {
        "id": store.id,
        "slug": store.slug,
        "name": store.name,
        "owner_email": owner_email,
        "currency": store.currency,
        "custom_domain": store.custom_domain or "",
        "domain_verified": bool(store.custom_domain and not store.domain_verification_token),
        "suspended": bool(store.suspended_at),
        "suspension_reason": store.suspension_reason or "",
        "created_at": store.created_at.isoformat(),
    }


def admin_user_row(user: User) -> dict:
    return {
        "id": user.id,
        "email": user.email,
        "email_verified": bool(user.email_verified_at),
        "suspended": bool(user.suspended_at),
        "suspension_reason": user.suspension_reason or "",
        "created_at": user.created_at.isoformat(),
    }


def apply_suspension(db: Session, admin: User, target: Store | User, data: SuspensionUpdate, kind: str, label) -> dict:
    reauthenticate(db, admin, data.password)
    if data.suspended and not data.reason:
        raise HTTPException(422, "Give a reason for the suspension")
    target.suspended_at = utcnow() if data.suspended else None
    target.suspension_reason = data.reason if data.suspended else ""
    admin_audit(db, admin, f"admin.{kind}.{'suspended' if data.suspended else 'reactivated'}", kind, f"{label}|{data.reason}")
    db.commit()
    return {"suspended": bool(target.suspended_at), "reason": target.suspension_reason}


# Routers import main, so this block must stay last. Names tests monkeypatch on main
# (client_ip, enforce_auth_limit, apply_order_status, public_store_or_404, cancel_cart_reminders)
# are called as main.<name> inside routers so the patch is seen.
from routers import system, auth, stores, analytics, carts, catalog, uploads, orders, messaging, returns, customers, reviews, seo, admin, shipping, promotions  # noqa: E402

for module in (system, auth, stores, analytics, carts, catalog, uploads, orders, messaging, returns, customers, reviews, seo, admin, shipping, promotions):
    app.include_router(module.router)
