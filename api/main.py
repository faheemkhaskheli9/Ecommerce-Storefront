import hashlib
import hmac
import csv
import io
import ipaddress
import json
import logging
import traceback
import urllib.parse
import urllib.request
import os
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from html import escape
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload, selectinload

from database import SessionLocal, get_db
from email_worker import cancel_cart_reminders, cart_reminder_key, email_hash
from models import AbandonedCart, AbuseReport, AuditLog, AuthAttempt, CallSignal, CartReminderSuppression, CartUnsubscribeToken, Conversation, Customer, CustomerAddress, CustomerFavorite, CustomerToken, EmailOutbox, EmailVerificationToken, InventoryAdjustment, LoginSession, Message, Notification, Order, OrderHistoryToken, OrderItem, OrderLookupAttempt, PasswordResetToken, Product, ProductVariant, ReturnRequest, Review, Store, StoreMember, StorefrontEvent, User
from schemas import AbuseReportCreate, AbuseReportResolution, CartSave, CartUnsubscribe, CommerceSettingsUpdate, ConversationStart, Credentials, CustomerAddressInput, CustomerRegister, EmailVerificationConfirm, FavoritesInput, MediaUploadRequest, MessageCreate, OrderCancelRequest, OrderCreate, OrderHistoryExchange, OrderHistoryRequest, PasswordResetConfirm, PasswordResetRequest, ProductCreate, ProductUpdate, ProductVariantInput, ReturnRequestCreate, ReturnResolution, ReviewCreate, ReviewReply, StoreCreate, StoreDesignUpdate, StoreMemberCreate, StorefrontEventCreate, StoreUpdate, SuspensionUpdate, normalize_phone, one_line, strip_controls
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
origins = [origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:8788,http://127.0.0.1:8788,http://localhost:8000").split(",") if origin.strip()]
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
# Undoing a mistaken receipt is owner-only so staff cannot quietly reopen a balance they already confirmed.
PAYMENT_CORRECTIONS = {"paid": {"partially_paid", "pending"}, "partially_paid": {"pending"}}
# scope -> (max attempts, window seconds)
# ponytail: order-ip 10/h per IP can block shoppers sharing one CGNAT address; raise it or key per (store, ip) if that shows up
AUTH_RATE_LIMITS = {"login-ip": (20, 900), "login-email-ip": (10, 900), "login-email": (100, 900), "register-ip": (10, 3600), "reset-ip": (10, 900), "verify-user": (5, 900), "order-ip": (10, 3600), "discount-fail-ip": (30, 3600), "event-session": (60, 600), "event-ip": (300, 600), "cart-ip": (30, 900), "cart-new-email-ip": (5, 86400), "history-ip": (10, 900), "history-email": (5, 900),
                    # Customer buckets are keyed per store so a busy storefront can never lock the merchant out of their own login.
                    "cust-register-ip": (10, 3600), "cust-login-ip": (20, 900), "cust-login-email-ip": (10, 900),
                    "cust-verify": (5, 900), "cust-reset-ip": (10, 900), "cust-reset-email": (5, 900),
                    "report-ip": (10, 3600), "admin-reauth": (5, 900)}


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
                allowed_origin = bool(session.scalar(select(Store.id).where(
                    Store.custom_domain == parsed.hostname.lower(), Store.domain_verification_token.is_(None))))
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
    return response


@app.exception_handler(Exception)
async def log_unhandled_error(request: Request, error: Exception):
    """Logs where a 500 came from and hands the caller a generic body with the same id to quote."""
    request_id = getattr(request.state, "request_id", "-")
    frames = traceback.extract_tb(error.__traceback__)
    # Type and code location only: str(error) can carry buyer data (a SQLAlchemy error prints its statement parameters).
    where = f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}" if frames else "unknown"
    route = request.scope.get("route")
    logger.error("unhandled error method=%s route=%s request_id=%s error=%s at=%s",
                 request.method, getattr(route, "path", "unmatched"), request_id, type(error).__name__, where)
    return JSONResponse({"detail": "Internal server error", "request_id": request_id}, status_code=500)


def utcnow():
    return datetime.now(timezone.utc)


def audit(db: Session, store: Store, actor: User | None, action: str, resource_type: str, resource_id) -> None:
    db.add(AuditLog(store_id=store.id, actor_user_id=actor.id if actor else None,
                    action=action, resource_type=resource_type, resource_id=str(resource_id)))


def record_stock(db: Session, store_id: int, stocked: Product | ProductVariant, reason: str, change: int,
                 actor: User | None = None, order_id: int | None = None) -> None:
    """Appends an inventory ledger row; call after flush so ids exist. Zero changes are skipped."""
    if change:
        variant = stocked if isinstance(stocked, ProductVariant) else None
        db.add(InventoryAdjustment(store_id=store_id, product_id=variant.product_id if variant else stocked.id,
                                   variant_id=variant.id if variant else None, actor_user_id=actor.id if actor else None,
                                   order_id=order_id, reason=reason, change=change, quantity=stocked.inventory))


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
    return {"id": product.id, "name": product.name, "description": product.description, "category": product.category,
            "price": float(product.price), "inventory": product.inventory, "low_stock_threshold": product.low_stock_threshold, "image_url": media.public_url(product.image_key) if product.image_key else None,
            "image_key": product.image_key, "pending_image_url": product.pending_image_url, "published": product.published,
            "variants": [{"id": v.id, "name": v.name, "sku": v.sku, "price": float(v.price) if v.price is not None else None, "inventory": v.inventory} for v in product.variants]}


def public_product_payload(product: Product):
    result = product_payload(product)
    result.pop("image_key", None)
    result.pop("pending_image_url", None)
    result.pop("low_stock_threshold", None)
    for variant in result["variants"]:
        variant.pop("sku", None)
    return result


def store_payload(store: Store):
    result = {"id": store.id, "name": store.name, "slug": store.slug, "description": store.description,
              "template": store.template, "palette": store.palette, "currency": store.currency,
              "shipping_fee": float(store.shipping_fee or 0), "tax_rate": float(store.tax_rate or 0),
              "discount_code": store.discount_code, "discount_percent": float(store.discount_percent or 0),
              "seo_title": store.seo_title or "", "seo_description": store.seo_description or "",
              "low_stock_threshold": store.low_stock_threshold or 0, "retention_days": store.retention_days or 0,
              "analytics_enabled": bool(store.analytics_enabled),
              "unconfirmed_cancel_hours": store.unconfirmed_cancel_hours or 0,
              "return_window_days": store.return_window_days or 0, "return_policy": store.return_policy or "",
              "returns_enabled": returns_enabled(),
              "custom_domain": store.custom_domain or "", "domain_verified": bool(store.custom_domain and not store.domain_verification_token),
              "advance_mode": store.advance_mode or "off", "advance_value": float(store.advance_value or 0),
              "advance_min_order_total": float(store.advance_min_order_total or 0), "advance_payment_instructions": store.advance_payment_instructions or "",
              "advance_payments_enabled": advance_payments_enabled(),
              "suspended": bool(store.suspended_at), "suspension_reason": store.suspension_reason or ""}
    return result


def advance_payments_enabled() -> bool:
    """Advance prepayment is parked until payments (#7) land; checkout is cash on delivery only unless this is set."""
    return os.getenv("ADVANCE_PAYMENTS_ENABLED", "").lower() in ("1", "true", "yes")


def advance_due_for(store: Store, total: Decimal) -> Decimal:
    """Advance the buyer prepays by bank transfer/Raast; snapshotted on the order so later setting changes never alter it."""
    if not advance_payments_enabled() or (store.advance_mode or "off") == "off" or total < Decimal(store.advance_min_order_total or 0):
        return Decimal("0.00")
    value = Decimal(store.advance_value or 0)
    due = value if store.advance_mode == "fixed" else total * value / Decimal("100")
    return min(total, due).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def order_receipt(order: Order, message: str) -> dict:
    return {"order_number": order.order_number, "status": order.status, "subtotal": float(order.subtotal), "shipping": float(order.shipping),
            "tax": float(order.tax), "discount": float(order.discount), "total": float(order.total), "currency": order.currency,
            "payment_method": order.payment_method, "payment_status": order.payment_status, "advance_due": float(order.advance_due or 0),
            "advance_instructions": order.advance_instructions or "", "message": message}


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
    db.add(EmailVerificationToken(
        token_hash=token_digest(raw_token),
        user_id=user.id,
        expires_at=now + timedelta(days=2),
    ))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    queue_email(
        db,
        f"email-verification:{user.id}:{int(now.timestamp() // 60)}",
        user.email,
        "Verify your Marketday email",
        f"Verify your Marketday email within 48 hours: {app_url}/index.html?verify_email={raw_token}\n\n"
        "You will be asked to sign in first. If you did not create this Marketday account, ignore this email.",
    )
    return raw_token


def alert_low_stock(db: Session, store: Store, owner_email: str, items: list[tuple[str, int]], event_key: str) -> None:
    if not items:
        return
    lines = "\n".join(f"- {label}: {left} left" for label, left in items)
    title = f"Low stock: {items[0][0]}" + (f" and {len(items) - 1} more" if len(items) > 1 else "")
    db.add(Notification(store_id=store.id, kind="low_stock", title=title[:160],
                        body=f"Stock fell below your alert level.\n{lines}"))
    queue_email(db, event_key, owner_email, f"Low stock at {store.name}",
                f"These items fell below your alert level:\n{lines}\n\nSign in to Marketday to restock.", store.id)


def validate_variant_options(variants) -> None:
    names = [variant.name.strip().casefold() for variant in variants]
    skus = [variant.sku.strip().casefold() for variant in variants if variant.sku and variant.sku.strip()]
    if len(names) != len(set(names)):
        raise HTTPException(422, "Each product option must have a unique name")
    if len(skus) != len(set(skus)):
        raise HTTPException(422, "Each product option must have a unique SKU")


@app.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok", "database": "ready", "version": app.version}


@app.get("/config/calls")
def call_config():
    servers = [{"urls": "stun:stun.l.google.com:19302"}]
    turn_urls = [url.strip() for url in os.getenv("TURN_URLS", "").split(",") if url.strip()]
    if turn_urls:
        turn_server = {"urls": turn_urls}
        username = os.getenv("TURN_USERNAME")
        credential = os.getenv("TURN_CREDENTIAL")
        if username:
            turn_server["username"] = username
        if credential:
            turn_server["credential"] = credential
        servers.append(turn_server)
    return {"ice_servers": servers}


@app.post("/auth/register", status_code=201)
def register(data: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    record_auth_attempts(db, enforce_auth_limit(db, "register-ip", client_ip(request)))
    if db.scalar(select(User.id).where(User.email == data.email)):
        raise HTTPException(409, "An account with this email already exists")
    user = User(email=data.email, password_hash=hash_password(data.password))
    db.add(user)
    db.flush()
    db.query(StoreMember).filter(StoreMember.email == user.email, StoreMember.user_id.is_(None)).update({StoreMember.user_id: user.id})
    raw_token = secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=token_digest(raw_token), user_id=user.id, expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "user": {"id": user.id, "email": user.email, "email_verified": bool(user.email_verified_at)}}


@app.post("/auth/login")
def login(data: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    # All buckets are checked before PBKDF2 so a locked-out request never reveals whether the password was right.
    # The strict bucket is per account per source, so an attacker elsewhere cannot lock the owner out; the loose
    # per-email ceiling (cleared by a password reset) caps distributed spraying.
    ip = client_ip(request)
    keys = [enforce_auth_limit(db, "login-ip", ip), enforce_auth_limit(db, "login-email-ip", f"{data.email}|{ip}"), enforce_auth_limit(db, "login-email", data.email)]
    user = db.scalar(select(User).where(User.email == data.email))
    if not user or not verify_password(data.password, user.password_hash):
        record_auth_attempts(db, *keys)
        raise HTTPException(401, "Email or password is incorrect")
    if user.suspended_at:
        raise HTTPException(403, suspension_message("This account is suspended", user.suspension_reason))
    db.query(AuthAttempt).filter(AuthAttempt.key_hash == keys[1]).delete(synchronize_session=False)
    raw_token = secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=token_digest(raw_token), user_id=user.id, expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "user": {"id": user.id, "email": user.email, "email_verified": bool(user.email_verified_at)}}


@app.post("/auth/email-verification/request")
def request_email_verification(user: User = Depends(current_user), db: Session = Depends(get_db)):
    if user.email_verified_at:
        return {"email_verified": True}
    record_auth_attempts(db, enforce_auth_limit(db, "verify-user", str(user.id)))
    now = utcnow()
    recent = db.scalar(select(EmailOutbox.id).where(
        EmailOutbox.event_key.like(f"email-verification:{user.id}:%"),
        EmailOutbox.created_at >= now - timedelta(minutes=1),
    ).limit(1))
    if not recent:
        queue_email_verification(db, user)
        db.commit()
    return {"email_verified": False, "message": "Verification email queued."}


@app.post("/auth/email-verification/confirm")
def confirm_email_verification(data: EmailVerificationConfirm, user: User = Depends(current_user), db: Session = Depends(get_db)):
    token = db.get(EmailVerificationToken, token_digest(data.token))
    expires = token.expires_at.replace(tzinfo=timezone.utc) if token and token.expires_at.tzinfo is None else (token.expires_at if token else None)
    if not token or token.used_at or expires <= utcnow():
        raise HTTPException(400, "This verification link is invalid or expired. Request a new one.")
    # Bound to the signed-in account: otherwise someone who registered your address first could
    # get you to verify their account (and its pending team invites) by clicking the link.
    if token.user_id != user.id:
        raise HTTPException(400, "This verification link belongs to a different account. Sign in with the account that requested it.")
    token.used_at = utcnow()
    user.email_verified_at = utcnow()
    db.commit()
    return {"email_verified": True}



@app.post("/auth/password-reset/request")
def request_password_reset(data: PasswordResetRequest, request: Request, db: Session = Depends(get_db)):
    """Queue a one-time reset link without revealing whether the email is registered."""
    record_auth_attempts(db, enforce_auth_limit(db, "reset-ip", client_ip(request)))
    generic = {"message": "If an account exists for that email, a reset link will be sent."}
    user = db.scalar(select(User).where(User.email == data.email))
    if not user:
        return generic
    now = utcnow()
    cutoff = now - timedelta(minutes=1)
    recent = db.scalar(
        select(EmailOutbox.id).where(
            EmailOutbox.event_key.like(f"password-reset:{user.id}:%"),
            EmailOutbox.created_at >= cutoff,
        ).limit(1)
    )
    if recent:
        return generic
    raw_token = secrets.token_urlsafe(32)
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
    ).update({PasswordResetToken.used_at: now})
    db.add(PasswordResetToken(
        token_hash=token_digest(raw_token),
        user_id=user.id,
        expires_at=now + timedelta(minutes=30),
    ))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    queue_email(
        db,
        f"password-reset:{user.id}:{int(now.timestamp() // 60)}",
        user.email,
        "Reset your Marketday password",
        f"Reset your Marketday password within 30 minutes: {app_url}/reset-password.html?token={raw_token}",
    )
    db.commit()
    return generic


@app.post("/auth/password-reset/confirm", status_code=204)
def confirm_password_reset(data: PasswordResetConfirm, db: Session = Depends(get_db)):
    token = db.get(PasswordResetToken, token_digest(data.token))
    expires = token.expires_at.replace(tzinfo=timezone.utc) if token and token.expires_at.tzinfo is None else (token.expires_at if token else None)
    if not token or token.used_at or expires <= utcnow():
        raise HTTPException(400, "This reset link is invalid or expired. Request a new one.")
    user = db.get(User, token.user_id)
    if not user:
        raise HTTPException(400, "This reset link is invalid or expired. Request a new one.")
    token.used_at = utcnow()
    user.password_hash = hash_password(data.new_password)
    user.email_verified_at = user.email_verified_at or utcnow()  # the reset link proved control of the address
    db.query(LoginSession).filter(LoginSession.user_id == user.id).delete()
    db.query(AuthAttempt).filter(AuthAttempt.key_hash == auth_key("login-email", user.email)).delete(synchronize_session=False)
    db.commit()
    return Response(status_code=204)


@app.get("/auth/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email, "email_verified": bool(user.email_verified_at)}


@app.post("/auth/logout", status_code=204)
def logout(authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    if authorization and authorization.startswith("Bearer "):
        db.query(LoginSession).filter(LoginSession.token_hash == token_digest(authorization[7:].strip())).delete()
        db.commit()
    return Response(status_code=204)


@app.get("/stores")
def list_stores(user: User = Depends(current_user), db: Session = Depends(get_db)):
    owned = db.scalars(select(Store).where(Store.owner_id == user.id)).all()
    member_rows = db.scalars(select(StoreMember).where(StoreMember.user_id == user.id)).all() if user.email_verified_at else []
    member_stores = db.scalars(select(Store).where(Store.id.in_([row.store_id for row in member_rows]))).all() if member_rows else []
    roles = {store.id: "owner" for store in owned}
    roles.update({row.store_id: row.role for row in member_rows})
    stores = sorted({store.id: store for store in [*owned, *member_stores]}.values(), key=lambda store: store.id)
    result = []
    for store in stores:
        payload = store_payload(store)
        payload["role"] = roles.get(store.id, "staff")
        result.append(payload)
    return result


@app.post("/stores", status_code=201)
def create_store(data: StoreCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    slug = data.slug.lower()
    if slug in SLUG_RESERVED or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise HTTPException(422, "Choose another store URL")
    if db.scalar(select(Store.id).where(Store.slug == slug)):
        raise HTTPException(409, "That store URL is already taken")
    store = Store(owner_id=user.id, name=data.name.strip(), slug=slug, description=data.description.strip())
    db.add(store)
    db.commit()
    db.refresh(store)
    return store_payload(store)


@app.get("/stores/{slug}")
def public_store(slug: str, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    result = store_payload(store)
    result.pop("discount_code", None)
    result.pop("low_stock_threshold", None)
    result.pop("unconfirmed_cancel_hours", None)
    # Bank details reach buyers only through their own order receipt, never the public catalogue.
    for key in ("advance_mode", "advance_value", "advance_min_order_total", "advance_payment_instructions", "advance_payments_enabled"):
        result.pop(key, None)
    # Products are paged through /stores/{slug}/catalog; only the filter options ride along here.
    # Sorted here, not in SQL: ORDER BY follows the database collation, so SQLite and PostgreSQL disagree on case.
    result["categories"] = sorted(db.scalars(select(Product.category).distinct().where(
        Product.store_id == store.id, Product.published.is_(True), Product.category != "")), key=str.casefold)
    result["options"] = sorted(db.scalars(select(ProductVariant.name).distinct().join(Product).where(
        Product.store_id == store.id, Product.published.is_(True))), key=str.casefold)
    result["price_range"] = [str(value) for value in db.execute(select(func.min(Product.price), func.max(Product.price)).where(
        Product.store_id == store.id, Product.published.is_(True))).one() if value is not None]
    return result


@app.post("/stores/{slug}/events", status_code=204)
def record_storefront_event(slug: str, data: StorefrontEventCreate, request: Request, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    if not store.analytics_enabled:
        return Response(status_code=204)  # collection is off for this shop: store nothing, not even a rate-limit row
    if data.product_id and not db.scalar(select(Product.id).where(Product.id == data.product_id, Product.store_id == store.id, Product.published.is_(True))):
        raise HTTPException(422, "Product is unavailable")
    try:
        keys = [enforce_auth_limit(db, "event-session", data.session_id), enforce_auth_limit(db, "event-ip", ip_bucket(client_ip(request)))]
    except HTTPException:
        return Response(status_code=204)  # over budget: drop silently so beacons never error in the storefront
    db.add(StorefrontEvent(store_id=store.id, session_id=data.session_id, event_type=data.event_type, product_id=data.product_id))
    record_auth_attempts(db, *keys)  # commits the event with its attempt rows
    return Response(status_code=204)


@app.post("/stores/{slug}/carts", status_code=204)
def save_cart(slug: str, data: CartSave, request: Request, db: Session = Depends(get_db)):
    """Store a consented bag snapshot for one reminder email; consent=false withdraws and deletes it."""
    store = public_store_or_404(slug, db)
    cart_hash = token_digest(data.cart_token)
    by_token = (AbandonedCart.store_id == store.id) & (AbandonedCart.cart_token_hash == cart_hash)
    if not data.consent:
        # Withdrawal is never rate-limited: a shopper must always be able to take consent back. Matching the email too lets
        # a second device withdraw; deleting only ever reduces mail. Rows are locked so a mid-flight sweep cannot re-queue.
        match = by_token | ((AbandonedCart.store_id == store.id) & (AbandonedCart.email_canon_hash == email_hash(data.email))) if data.email else by_token
        for cart in db.scalars(select(AbandonedCart).where(match).order_by(AbandonedCart.id).with_for_update()).all():
            cancel_cart_reminders(db, cart)
            db.delete(cart)
        db.commit()
        return Response(status_code=204)
    record_auth_attempts(db, enforce_auth_limit(db, "cart-ip", ip_bucket(client_ip(request))))
    if not data.email or not data.items:
        raise HTTPException(422, "Enter your email and add an item to save this bag")
    product_ids = {line.product_id for line in data.items}
    products = {product.id: product for product in db.scalars(select(Product).options(joinedload(Product.variants)).where(
        Product.store_id == store.id, Product.id.in_(product_ids), Product.published.is_(True))).unique().all()}
    if len(products) != len(product_ids):
        raise HTTPException(422, "One or more products are unavailable")
    for line in data.items:
        variant_ids = {variant.id for variant in products[line.product_id].variants}
        if line.variant_id is not None and line.variant_id not in variant_ids:
            raise HTTPException(422, "A selected product option is unavailable")
        if variant_ids and line.variant_id is None:
            raise HTTPException(422, f"Choose an option for {products[line.product_id].name}")
    canon_hash = email_hash(data.email)
    # Silent no-op so the response does not reveal which emails unsubscribed.
    if db.get(CartReminderSuppression, canon_hash):
        return Response(status_code=204)
    for _ in range(2):  # the second pass re-reads after a concurrent save won the insert, and applies as an update
        cart = db.scalar(select(AbandonedCart).where(by_token))
        by_email = db.scalar(select(AbandonedCart).where(AbandonedCart.store_id == store.id, AbandonedCart.email_canon_hash == canon_hash))
        # First token wins: another token's row for this email is never moved or edited, and an ordered bag stays closed.
        if (by_email and by_email is not cart) or (cart and cart.recovered_at):
            return Response(status_code=204)
        if not cart:
            # Only new rows cost this budget, so one IP cannot seed reminders to many inboxes; bag edits are free.
            record_auth_attempts(db, enforce_auth_limit(db, "cart-new-email-ip", ip_bucket(client_ip(request))))
            cart = AbandonedCart(store_id=store.id, cart_token_hash=cart_hash)
            db.add(cart)
        # reminded_at is deliberately kept: editing the bag after the one reminder must not re-arm another.
        cart.email = data.email
        cart.email_canon_hash = canon_hash
        cart.items = json.dumps([line.model_dump() for line in data.items])
        cart.updated_at = utcnow()
        try:
            db.commit()
            break
        except IntegrityError:
            db.rollback()
    return Response(status_code=204)


def apply_cart_unsubscribe(db: Session, token_hash: str) -> None:
    for attempt in range(2):  # the second pass runs after a concurrent click won the suppression insert, and finds it
        token = db.get(CartUnsubscribeToken, token_hash)
        if not token:
            return
        if not db.get(CartReminderSuppression, token.email_canon_hash):
            db.add(CartReminderSuppression(email_hash=token.email_canon_hash))
        # Suppression is global, so cancel this inbox's pending reminders everywhere; only the emailing store's bag is deleted.
        # Locked in id order (no deadlock between concurrent requests) so a sweep mid-transaction cannot commit a reminder after this.
        for cart in db.scalars(select(AbandonedCart).where(AbandonedCart.email_canon_hash == token.email_canon_hash).order_by(AbandonedCart.id).with_for_update()).all():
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


@app.post("/carts/unsubscribe", status_code=204)
def unsubscribe_cart_by_token(data: CartUnsubscribe, db: Session = Depends(get_db)):
    # Slug-free so the emailed link survives a store rename or deletion; 204 either way, so tokens cannot be probed.
    # POST from the storefront, never GET: mail scanners prefetch links and must not delete bags.
    apply_cart_unsubscribe(db, token_digest(data.token))
    return Response(status_code=204)


@app.patch("/stores/{slug}/design")
def update_store_design(slug: str, data: StoreDesignUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    store.template = data.template
    store.palette = data.palette
    audit(db, store, user, "store.design_updated", "store", store.id)
    db.commit()
    db.refresh(store)
    return store_payload(store)


@app.patch("/stores/{slug}")
def update_store(slug: str, data: StoreUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    store.name = data.name.strip()
    store.description = data.description.strip()
    audit(db, store, user, "store.profile_updated", "store", store.id)
    db.commit()
    db.refresh(store)
    return store_payload(store)


@app.patch("/stores/{slug}/settings")
def update_store_settings(slug: str, data: CommerceSettingsUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    if data.discount_percent > 0 and not data.discount_code:
        raise HTTPException(422, "Set a discount code when the discount is greater than zero")
    if data.slug is not None:
        if data.slug in SLUG_RESERVED:
            raise HTTPException(422, "Choose another store URL")
        if db.scalar(select(Store.id).where(Store.slug == data.slug, Store.id != store.id)):
            raise HTTPException(409, "That store URL is already taken")
    if data.advance_mode not in (None, "off") and not advance_payments_enabled():
        raise HTTPException(422, "Advance payments are not available yet")
    # Validate against the merged config so a partial update cannot leave advance payments on without a way to pay.
    mode =data.advance_mode if data.advance_mode is not None else (store.advance_mode or "off")
    value = data.advance_value if data.advance_value is not None else Decimal(store.advance_value or 0)
    instructions = data.advance_payment_instructions if data.advance_payment_instructions is not None else (store.advance_payment_instructions or "")
    if mode != "off" and (not instructions.strip() or value <= 0):
        raise HTTPException(422, "Add payment instructions and an advance amount")
    if mode == "percent" and value > 100:
        raise HTTPException(422, "An advance percentage cannot exceed 100")
    instructions_changed = data.advance_payment_instructions is not None and data.advance_payment_instructions.strip() != (store.advance_payment_instructions or "")
    for key, value in data.model_dump().items():
        if value is None:
            continue
        setattr(store, key, value.strip() if isinstance(value, str) else value)
    if store.discount_code:
        store.discount_code = store.discount_code.upper()
    audit(db, store, user, "store.settings_updated", "store", store.id)
    if instructions_changed:
        # A hijacked session could redirect buyers' advances to another account; tell the owner out of band.
        audit(db, store, user, "store.payment_instructions_changed", "store", store.id)
        owner_email = db.scalar(select(User.email).where(User.id == store.owner_id))
        queue_email(db, f"store:{store.id}:payment-instructions:{secrets.token_hex(8)}", owner_email or "",
                    f"Payment instructions changed at {store.name}",
                    f"Your shop's payment instructions were changed by {user.email} at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC. If this wasn't you, reset your password.", store.id)
    db.commit()
    db.refresh(store)
    return store_payload(store)


@app.post("/stores/{slug}/domain")
async def claim_custom_domain(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    body = await request.json()
    domain = str(body.get("domain", "")).strip().lower().rstrip(".")
    if len(domain) > 253 or "." not in domain or not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain):
        raise HTTPException(422, "Enter a valid custom domain, such as shop.example.com")
    if db.scalar(select(Store.id).where(Store.custom_domain == domain, Store.id != store.id)):
        raise HTTPException(409, "That domain is already connected to another store")
    store.custom_domain = domain
    store.domain_verification_token = secrets.token_urlsafe(24)
    audit(db, store, user, "store.domain_claimed", "domain", domain)
    db.commit()
    return {"domain": domain, "txt_record": "_marketday-challenge", "verification_token": store.domain_verification_token,
            "instructions": f"Add a TXT record named _marketday-challenge.{domain} with the supplied token, then verify it here."}


@app.post("/stores/{slug}/domain/verify")
def verify_custom_domain(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    if not store.custom_domain or not store.domain_verification_token:
        raise HTTPException(409, "Claim a custom domain before verifying it")
    query = urllib.parse.urlencode({"name": f"_marketday-challenge.{store.custom_domain}", "type": "TXT"})
    try:
        req = urllib.request.Request(f"https://cloudflare-dns.com/dns-query?{query}", headers={"accept": "application/dns-json"})
        with urllib.request.urlopen(req, timeout=3) as response:
            answer = json.loads(response.read(64 * 1024).decode("utf-8"))
        records = [record.get("data", "").strip('"') for record in answer.get("Answer", []) if record.get("type") == 16]
    except Exception:
        records = []
    if not any(hmac.compare_digest(record, store.domain_verification_token) for record in records):
        raise HTTPException(409, "TXT verification record was not found yet")
    store.domain_verification_token = None
    audit(db, store, user, "store.domain_verified", "domain", store.custom_domain)
    db.commit()
    return {"domain": store.custom_domain, "verified": True}


@app.delete("/stores/{slug}/domain", status_code=204)
def remove_custom_domain(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    store.custom_domain = None
    store.domain_verification_token = None
    audit(db, store, user, "store.domain_removed", "store", store.id)
    db.commit()
    return Response(status_code=204)


@app.get("/stores/{slug}/team")
def list_store_team(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_team")
    rows = db.scalars(select(StoreMember).where(StoreMember.store_id == store.id).order_by(StoreMember.created_at)).all()
    verified = set(db.scalars(select(User.id).where(User.id.in_([row.user_id for row in rows if row.user_id]), User.email_verified_at.is_not(None))))
    return [{"id": row.id, "email": row.email, "role": row.role, "active": row.user_id in verified, "created_at": row.created_at.isoformat()} for row in rows]


@app.post("/stores/{slug}/team", status_code=201)
def add_store_member(slug: str, data: StoreMemberCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_team")
    if data.email == user.email:
        raise HTTPException(422, "You already own this store")
    existing_user = db.scalar(select(User).where(User.email == data.email))
    member = db.scalar(select(StoreMember).where(StoreMember.store_id == store.id, StoreMember.email == data.email))
    if member:
        member.role = data.role
        member.user_id = existing_user.id if existing_user else None
    else:
        member = StoreMember(store_id=store.id, email=data.email, role=data.role, user_id=existing_user.id if existing_user else None)
        db.add(member)
    audit(db, store, user, "team.member_upserted", "member", data.email)
    queue_email(db, f"team:{store.id}:{data.email}:{data.role}", data.email, f"You were added to {store.name}", f"You were invited to help manage {store.name} on Marketday as {data.role}. Sign in or create an account with this email address and verify it to get access.", store.id)
    db.commit()
    db.refresh(member)
    return {"id": member.id, "email": member.email, "role": member.role, "active": bool(existing_user and existing_user.email_verified_at)}


@app.delete("/stores/{slug}/team/{member_id}", status_code=204)
def remove_store_member(slug: str, member_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_team")
    member = db.scalar(select(StoreMember).where(StoreMember.id == member_id, StoreMember.store_id == store.id))
    if not member:
        raise HTTPException(404, "Team member not found")
    audit(db, store, user, "team.member_removed", "member", member.email)
    db.delete(member)
    db.commit()
    return Response(status_code=204)


@app.get("/domains/resolve")
def resolve_custom_domain(host: str, db: Session = Depends(get_db)):
    normalized = host.strip().lower().split(":", 1)[0].rstrip(".")
    store = db.scalar(select(Store).where(Store.custom_domain == normalized, Store.domain_verification_token.is_(None)))
    if not store:
        raise HTTPException(404, "No verified store is connected to this domain")
    return {"slug": store.slug}


@app.get("/stores/{slug}/notifications")
def merchant_notifications(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    rows = db.scalars(select(Notification).where(Notification.store_id == store.id).order_by(Notification.created_at.desc()).limit(50)).all()
    return [{"id": row.id, "kind": row.kind, "title": row.title, "body": row.body,
             "is_read": row.is_read, "created_at": row.created_at.isoformat()} for row in rows]


@app.patch("/stores/{slug}/notifications/read")
def mark_notifications_read(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    db.query(Notification).filter(Notification.store_id == store.id, Notification.is_read.is_(False)).update({Notification.is_read: True})
    db.commit()
    return {"marked_read": True}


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


@app.get("/stores/{slug}/products")
def store_products(slug: str, limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    products, next_id = keyset_page(db, select(Product).where(Product.store_id == store.id), Product.id, limit, before_id)
    total = db.scalar(select(func.count(Product.id)).where(Product.store_id == store.id))
    return {"items": [product_payload(product) for product in products], "next_before_id": next_id, "total": int(total)}


CATALOG_OFFSET_MAX = 5000


def lowest_price_column():
    """The lowest price a product can actually be bought at.

    Checkout requires a variant once a product has any, so a variant-priced product never sells at its
    base price; a variant with no price of its own does sell at the base price, hence the inner coalesce.
    """
    cheapest_variant = (select(func.min(func.coalesce(ProductVariant.price, Product.price)))
                        .where(ProductVariant.product_id == Product.id).correlate(Product).scalar_subquery())
    return func.coalesce(cheapest_variant, Product.price)


@app.get("/stores/{slug}/catalog")
def public_catalog(slug: str, q: str = Query("", max_length=100), category: str | None = Query(None, max_length=80), in_stock: bool = False,
                   min_price: Decimal | None = Query(None, ge=0), max_price: Decimal | None = Query(None, ge=0),
                   option: str | None = Query(None, max_length=80),
                   sort: Literal["newest", "name", "price", "price_desc"] = "newest", before_id: int | None = None, offset: int = 0,
                   limit: int = PAGE_LIMIT_DEFAULT, ids: list[int] | None = Query(None), db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    conditions = [Product.store_id == store.id, Product.published.is_(True)]
    if q.strip():
        conditions.append(or_(Product.name.icontains(q.strip(), autoescape=True), Product.description.icontains(q.strip(), autoescape=True)))
    if category:
        conditions.append(Product.category == category)
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(422, "min_price must not exceed max_price")
    if min_price is not None or max_price is not None:
        def in_range(column):
            bounds = ([column >= min_price] if min_price is not None else []) + ([column <= max_price] if max_price is not None else [])
            return and_(*bounds)
        # A variant with no price of its own sells at the base price, which the first arm already covers.
        conditions.append(or_(in_range(Product.price), Product.variants.any(in_range(ProductVariant.price))))
    if option and option.strip():
        conditions.append(Product.variants.any(func.lower(ProductVariant.name) == option.strip().lower()))
    if in_stock:
        # Checkout requires a variant when a product has any, so base inventory only counts for variant-less products.
        conditions.append(or_(and_(~Product.variants.any(), Product.inventory > 0), Product.variants.any(ProductVariant.inventory > 0)))
    if ids is not None:
        if len(ids) > PAGE_LIMIT_MAX:
            raise HTTPException(422, f"Request at most {PAGE_LIMIT_MAX} ids")
        conditions.append(Product.id.in_(ids))
    stmt = select(Product).options(selectinload(Product.variants)).where(*conditions)
    total = db.scalar(select(func.count(Product.id)).where(*conditions))
    next_offset = None
    if sort == "newest":
        if offset:
            raise HTTPException(422, "Use before_id to page the newest listing")
        products, next_id = keyset_page(db, stmt, Product.id, limit, before_id)
    else:
        # ponytail: offset paging for name/price, capped at CATALOG_OFFSET_MAX; switch to a (col, id) keyset cursor if deep paging matters.
        if before_id is not None:
            raise HTTPException(422, "Use offset to page a sorted listing")
        if not 0 <= offset <= CATALOG_OFFSET_MAX:
            raise HTTPException(422, f"offset must be between 0 and {CATALOG_OFFSET_MAX}")
        if not 1 <= limit <= PAGE_LIMIT_MAX:
            raise HTTPException(422, f"limit must be between 1 and {PAGE_LIMIT_MAX}")
        # ponytail: the correlated min cannot use ix_products_store_published_price, but offsets are capped
        # at CATALOG_OFFSET_MAX; store a lowest_price column on the product if sorted pages get slow.
        column = func.lower(Product.name) if sort == "name" else lowest_price_column()
        order = column.desc() if sort == "price_desc" else column
        rows = db.scalars(stmt.order_by(order, Product.id).offset(offset).limit(limit + 1)).all()
        products, next_id = rows[:limit], None
        next_offset = offset + limit if len(rows) > limit else None
    stats = {pid: (avg, n) for pid, avg, n in db.execute(
        select(Review.product_id, func.avg(Review.rating), func.count(Review.id))
        .where(Review.store_id == store.id, Review.status == "approved", Review.product_id.in_([p.id for p in products]))
        .group_by(Review.product_id)).all()} if products else {}
    items = [public_product_payload(product) for product in products]
    for item in items:
        avg, n = stats.get(item["id"], (None, 0))
        item["rating"] = {"average": round(float(avg), 1) if n else None, "count": int(n)}
    return {"items": items, "next_before_id": next_id, "next_offset": next_offset, "total": int(total)}


@app.post("/stores/{slug}/media/upload-url")
def media_upload_url(slug: str, data: MediaUploadRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    extension = media.CONTENT_TYPES[data.content_type]
    key = f"products/{store.id}/{uuid.uuid4().hex}.{extension}"
    return {"key": key, **media.create_upload(key, data.content_type, data.size)}


@app.put("/media/local/{key:path}")
async def local_media_upload(key: str, request: Request, content_type: str, size: int, expires: int, token: str):
    if media.r2_configured() or not media.valid_media_key(key) or size < 1 or size > media.MAX_IMAGE_BYTES or media.local_content_type(key) != content_type or not media.verify_local_upload(key, content_type, size, expires, token):
        raise HTTPException(403, "Upload link is invalid or expired")
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > media.MAX_IMAGE_BYTES:
            raise HTTPException(413, "Image must be smaller than 2 MB")
    if not chunks or len(chunks) != size:
        raise HTTPException(400, "Uploaded image size does not match the signed upload link")
    media.save_local(key, bytes(chunks))
    return {"uploaded": True}


@app.get("/media/{key:path}")
def serve_local_media(key: str):
    if media.r2_configured() or not media.valid_media_key(key):
        raise HTTPException(404, "Image not found")
    path = media.LOCAL_MEDIA_ROOT / key
    if not path.is_file():
        raise HTTPException(404, "Image not found")
    return FileResponse(path, media_type=media.local_content_type(key), headers={"Cache-Control": "public, max-age=86400"})


@app.post("/stores/{slug}/products", status_code=201)
def create_product(slug: str, data: ProductCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    validate_variant_options(data.variants)
    if data.image_key and (not media.valid_key_for_store(data.image_key, store.id) or not media.object_exists(data.image_key)):
        raise HTTPException(422, "Upload a valid product image for this store first")
    payload = data.model_dump(exclude={"variants"})
    product = Product(store_id=store.id, **payload)
    db.add(product)
    db.flush()
    for variant_data in data.variants:
        product.variants.append(ProductVariant(**variant_data.model_dump()))
    db.flush()
    for stocked in [product, *product.variants]:
        record_stock(db, store.id, stocked, "create", stocked.inventory, user)
    audit(db, store, user, "product.created", "product", product.id)
    db.commit()
    db.refresh(product)
    return product_payload(product)


@app.put("/stores/{slug}/products/{product_id}")
def update_product(slug: str, product_id: int, data: ProductUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    product = db.scalar(select(Product).where(Product.id == product_id, Product.store_id == store.id))
    if not product:
        raise HTTPException(404, "Product not found")
    if data.image_key and (not media.valid_key_for_store(data.image_key, store.id) or not media.object_exists(data.image_key)):
        raise HTTPException(422, "Upload a valid product image for this store first")
    before_product = product.inventory
    before_variants = {variant.id: variant.inventory for variant in product.variants}
    for key, value in data.model_dump(exclude={"variants"}).items():
        setattr(product, key, value)
    if data.variants is not None:
        validate_variant_options(data.variants)
        existing = {variant.name.casefold(): variant for variant in product.variants}
        for variant_data in data.variants:
            key = variant_data.name.casefold()
            variant = existing.get(key)
            if variant:
                for field, value in variant_data.model_dump().items():
                    setattr(variant, field, value)
            else:
                product.variants.append(ProductVariant(**variant_data.model_dump()))
    db.flush()
    record_stock(db, store.id, product, "edit", product.inventory - before_product, user)
    for variant in product.variants:
        record_stock(db, store.id, variant, "edit", variant.inventory - before_variants.get(variant.id, 0), user)
    threshold = stock_threshold(store, product)
    low = [(f"{product.name} — {v.name}", v.inventory) for v in product.variants
           if v.id in before_variants and before_variants[v.id] >= threshold > v.inventory]
    if not product.variants and before_product >= threshold > product.inventory:
        low.append((product.name, product.inventory))
    alert_low_stock(db, store, user.email, low, f"low-stock:product:{product.id}:{secrets.token_hex(6)}")
    audit(db, store, user, "product.updated", "product", product.id)
    db.commit()
    db.refresh(product)
    return product_payload(product)


@app.delete("/stores/{slug}/products/{product_id}", status_code=204)
def delete_product(slug: str, product_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    product = db.scalar(select(Product).where(Product.id == product_id, Product.store_id == store.id))
    if not product:
        raise HTTPException(404, "Product not found")
    audit(db, store, user, "product.deleted", "product", product.id)
    db.delete(product)
    db.commit()
    return Response(status_code=204)


@app.get("/stores/{slug}/products/{product_id}/inventory-log")
def product_inventory_log(slug: str, product_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    if not db.scalar(select(Product.id).where(Product.id == product_id, Product.store_id == store.id)):
        raise HTTPException(404, "Product not found")
    rows = db.execute(select(InventoryAdjustment, User.email, Order.order_number)
                      .outerjoin(User, User.id == InventoryAdjustment.actor_user_id)
                      .outerjoin(Order, Order.id == InventoryAdjustment.order_id)
                      .where(InventoryAdjustment.store_id == store.id, InventoryAdjustment.product_id == product_id)
                      .order_by(InventoryAdjustment.id.desc()).limit(100)).all()
    return [{"id": row.id, "variant_id": row.variant_id, "reason": row.reason, "change": row.change, "quantity": row.quantity,
             "actor_email": email, "order_number": order_number, "created_at": row.created_at.isoformat()}
            for row, email, order_number in rows]


@app.post("/stores/{slug}/orders", status_code=201)
def place_order(slug: str, data: OrderCreate, request: Request, db: Session = Depends(get_db)):
    store = db.scalar(select(Store).where(Store.slug == slug.lower()).with_for_update())
    if not store:
        raise HTTPException(404, "This store could not be found")
    if store.suspended_at:  # row is locked here, so this cannot use public_store_or_404
        raise HTTPException(403, suspension_message("This store is suspended", store.suspension_reason))
    if data.idempotency_key:
        previous = db.scalar(select(Order).where(Order.store_id == store.id, Order.idempotency_key == data.idempotency_key))
        if previous:
            return order_receipt(previous, "This order was already received.")
    # after the replay return, so retries of a placed order are never blocked or counted
    # no store-wide ceiling: a fixed one lets a few IPs (or a flash sale) lock every shopper out of a store
    ip, busy = ip_bucket(client_ip(request)), "Too many orders from this connection. Try again later."
    keys = [enforce_auth_limit(db, "order-ip", ip, busy)]
    # only discount codes are secret; stock and product errors reveal nothing public, so they cost no budget
    fail_key = enforce_auth_limit(db, "discount-fail-ip", ip, "Too many discount code attempts. Remove the code or try again later.") if data.discount_code else None
    quantities = {}
    for line in data.items:
        key = (line.product_id, line.variant_id)
        quantities[key] = quantities.get(key, 0) + line.quantity
    product_ids = {product_id for product_id, _ in quantities}
    products = db.scalars(
        select(Product).where(Product.store_id == store.id, Product.id.in_(product_ids), Product.published.is_(True)).with_for_update()
    ).all()
    by_id = {product.id: product for product in products}
    if len(by_id) != len(product_ids):
        raise HTTPException(422, "One or more products are unavailable")
    variant_ids = {variant_id for _, variant_id in quantities if variant_id is not None}
    variants = db.scalars(
        select(ProductVariant).where(ProductVariant.id.in_(variant_ids)).with_for_update()
    ).all() if variant_ids else []
    by_variant = {variant.id: variant for variant in variants}
    variants_by_product = {}
    for variant in db.scalars(select(ProductVariant).where(ProductVariant.product_id.in_(product_ids)).with_for_update()).all():
        variants_by_product.setdefault(variant.product_id, []).append(variant)
    line_prices = {}
    for (product_id, variant_id), quantity in quantities.items():
        product = by_id[product_id]
        variant = by_variant.get(variant_id) if variant_id is not None else None
        if variant_id is not None and (not variant or variant.product_id != product_id):
            raise HTTPException(422, "A selected product option is unavailable")
        if variants_by_product.get(product_id) and variant is None:
            raise HTTPException(422, f"Choose an option for {product.name}")
        stock = variant.inventory if variant else product.inventory
        price = (variant.price if variant and variant.price is not None else product.price)
        if stock < quantity:
            label = f"{product.name} ({variant.name})" if variant else product.name
            raise HTTPException(409, f"Not enough stock for {label}")
        line_prices[(product_id, variant_id)] = price
    subtotal = sum(
        (Decimal(line_prices[key]) * quantity for key, quantity in quantities.items()),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    discount = Decimal("0.00")
    if data.discount_code:
        if not store.discount_code or data.discount_code.strip().upper() != store.discount_code.upper():
            db.rollback()  # release the row locks, then count the guess in a fresh commit
            record_auth_attempts(db, fail_key)
            raise HTTPException(422, "That discount code is not valid")
        discount = (subtotal * Decimal(store.discount_percent) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    shipping = Decimal(store.shipping_fee or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    taxable = max(Decimal("0.00"), subtotal - discount)
    tax = (taxable * Decimal(store.tax_rate or 0) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total = (taxable + tax + shipping).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    advance_due = advance_due_for(store, total)
    instructions = (store.advance_payment_instructions or "") if advance_due > 0 else ""
    order = Order(store_id=store.id, order_number=secrets.token_hex(4).upper(), idempotency_key=data.idempotency_key, buyer_name=data.buyer_name.strip(), buyer_email=data.buyer_email.strip().lower(), buyer_phone=data.buyer_phone, delivery_address=data.delivery_address.strip(), subtotal=subtotal, shipping=shipping, tax=tax, discount=discount, currency=store.currency, total=total, status="unconfirmed", payment_method="cash_on_delivery", payment_status="pending", advance_due=advance_due, advance_instructions=instructions)
    low = []
    moved = []
    for (product_id, variant_id), quantity in quantities.items():
        product = by_id[product_id]
        threshold = stock_threshold(store, product)
        variant = by_variant.get(variant_id) if variant_id is not None else None
        label = f"{product.name} — {variant.name}" if variant else product.name
        order.items.append(OrderItem(product_id=product.id, variant_id=variant.id if variant else None, product_name=label, quantity=quantity, unit_price=line_prices[(product_id, variant_id)]))
        stocked = variant or product
        before = stocked.inventory
        stocked.inventory -= quantity
        moved.append((stocked, quantity))
        if before >= threshold > stocked.inventory:
            low.append((label, stocked.inventory))
    db.add(order)
    db.flush()
    for stocked, quantity in moved:
        record_stock(db, store.id, stocked, "order", -quantity, None, order.id)
    # Match by email as well as token, so ordering from another device still closes the bag and cancels its reminder.
    match = AbandonedCart.email_canon_hash == email_hash(order.buyer_email)
    if data.cart_token:
        match = match | (AbandonedCart.cart_token_hash == token_digest(data.cart_token))
    for cart in db.scalars(select(AbandonedCart).where(AbandonedCart.store_id == store.id, AbandonedCart.recovered_at.is_(None), match).order_by(AbandonedCart.id).with_for_update()).all():
        cart.recovered_at = utcnow()
        # Credit only a delivered reminder: reminded_at is also set for skipped, retired and still-pending ones. Read before the cancel.
        # On Postgres a worker mid-send has not yet committed "sent", so that rare order is undercounted; it is never over-credited.
        order.recovered_from_reminder = order.recovered_from_reminder or db.scalar(select(EmailOutbox.id).where(
            EmailOutbox.event_key == cart_reminder_key(cart), EmailOutbox.status == "sent").limit(1)) is not None
        cancel_cart_reminders(db, cart)
    db.add(Notification(store_id=store.id, order_id=order.id, kind="new_order", title=f"New order #{order.order_number}", body=f"{order.buyer_name} placed an order for {store.currency} {total:.2f}."))
    payment_note = (f"Advance due now: {store.currency} {advance_due:.2f}. Pay using:\n{instructions}\nThe balance of {store.currency} {total - advance_due:.2f} is due on delivery."
                    if advance_due > 0 else "Payment is due on delivery.")
    queue_email(db, f"order:{order.order_number}:customer-confirmation", order.buyer_email,
                f"Order {order.order_number} received",
                f"Hello {order.buyer_name},\n\nYour order from {store.name} was received. Total: {store.currency} {total:.2f}. The store will contact you to confirm before shipping. {payment_note}\n\nOrder number: {order.order_number}",
                store.id)
    owner_email = db.scalar(select(User.email).where(User.id == store.owner_id))
    queue_email(db, f"order:{order.order_number}:merchant-notification", owner_email or "",
                f"New order {order.order_number} at {store.name}",
                f"{order.buyer_name} placed a new order for {store.currency} {total:.2f}. Sign in to Marketday to review and fulfill it.",
                store.id)
    alert_low_stock(db, store, owner_email or "", low, f"low-stock:order:{order.order_number}")
    record_auth_attempts(db, *keys)  # records only placed orders, in the order's transaction
    db.refresh(order)
    logger.info("order placed store=%s order=%s", store.id, order.order_number)
    return order_receipt(order, f"Order received. The store will contact you to confirm before shipping. {payment_note}")


@app.get("/stores/{slug}/orders")
def merchant_orders(slug: str, limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_orders")
    orders, next_id = keyset_page(db, select(Order).options(joinedload(Order.items)).where(Order.store_id == store.id), Order.id, limit, before_id)
    total = db.scalar(select(func.count(Order.id)).where(Order.store_id == store.id))
    return {"items": [{"order_number": order.order_number, "buyer_name": order.buyer_name, "buyer_email": order.buyer_email,
             "address": order.delivery_address, "status": order.status, "total": float(order.total), "currency": order.currency,
             "payment_method": order.payment_method, "payment_status": order.payment_status,
             "courier": order.courier, "tracking_number": order.tracking_number,
             "buyer_phone": order.buyer_phone, "whatsapp_url": whatsapp_link(store, order) if order.status == "unconfirmed" else None,
             "advance_due": float(order.advance_due or 0), "awaiting_advance": (order.advance_due or 0) > 0 and order.payment_status == "pending",
             "created_at": order.created_at.isoformat(),
             "items": [{"name": item.product_name, "quantity": item.quantity, "unit_price": float(item.unit_price)} for item in order.items]} for order in orders],
            "next_before_id": next_id, "total": int(total)}


def whatsapp_link(store: Store, order: Order) -> str | None:
    digits = re.sub(r"\D", "", order.buyer_phone or "")
    if not digits:
        return None
    # wa.me needs the international form; PKR stores get local 03xx numbers, so assume +92 for the link only.
    # ponytail: non-PKR stores with local leading-0 numbers get an unusable link; a country-aware rewrite is the upgrade path.
    if store.currency == "PKR" and digits.startswith("0"):
        digits = "92" + digits[1:]
    text = (f"Hello {order.buyer_name}, please confirm your cash-on-delivery order #{order.order_number} from {store.name} "
            f"for {order.currency} {order.total:.2f}. Reply YES to confirm or NO to cancel.")
    return f"https://wa.me/{digits}?text=" + urllib.parse.quote(text)


@app.patch("/stores/{slug}/orders/{order_number}")
def update_order_status(slug: str, order_number: str, status: str | None = None, payment_status: str | None = None,
                        courier: str | None = Query(None, max_length=60), tracking_number: str | None = Query(None, max_length=80),
                        user: User = Depends(current_user), db: Session = Depends(get_db)):
    transitions = {"unconfirmed": {"confirmed", "cancelled"}, "pending": {"confirmed", "cancelled"},
                   "confirmed": {"packed", "cancelled"}, "packed": {"shipped", "cancelled"}, "shipped": {"completed"},
                   "completed": set(), "cancelled": set()}
    if status is None and payment_status is None and courier is None and tracking_number is None:
        raise HTTPException(422, "Provide a status, payment_status, courier or tracking_number")
    if status is not None and status not in transitions:
        raise HTTPException(422, "Unsupported order status")
    if payment_status not in (None, "pending", "partially_paid", "paid"):
        raise HTTPException(422, "Unsupported payment status")
    store = owner_store(slug, user, db, "record_payments" if payment_status else "manage_orders")
    role = store_role(store, user, db)
    if payment_status and status is not None and "manage_orders" not in ROLE_PERMISSIONS[role]:
        raise HTTPException(404, "Store not found")
    order = db.scalar(select(Order).where(Order.store_id == store.id, Order.order_number == order_number).with_for_update())
    if not order:
        raise HTTPException(404, "Order not found")
    status = order.status if status is None else status
    if payment_status and payment_status != order.payment_status:
        # Advance/balance receipts are bank transfers the merchant verifies by hand; no gateway confirms them.
        old = order.payment_status
        if status == "cancelled" or old == "cancelled":
            raise HTTPException(409, "A cancelled order cannot be marked as paid")
        allowed = PAYMENT_TRANSITIONS.get(old, set()) | (PAYMENT_CORRECTIONS.get(old, set()) if role == "owner" else set())
        if payment_status not in allowed:
            raise HTTPException(409, f"Payment cannot move from {old} to {payment_status}")
        if payment_status == "partially_paid" and (order.advance_due or 0) <= 0:
            raise HTTPException(409, "This order has no advance to record")
        order.payment_status = payment_status
        audit(db, store, user, f"order.payment_updated:{old}->{payment_status}", "order", order.order_number)
    if status != order.status and status not in transitions[order.status]:
        raise HTTPException(409, f"An order cannot move from {order.status} to {status}")
    # None = leave unchanged; blank after strip = clear.
    tracking_before = (order.courier, order.tracking_number)
    if courier is not None:
        order.courier = courier.strip() or None
    if tracking_number is not None:
        order.tracking_number = tracking_number.strip() or None
    if (order.courier, order.tracking_number) != tracking_before:
        audit(db, store, user, "order.tracking_updated", "order", order.order_number)
    apply_order_status(db, store, order, status, user)
    db.commit()
    return {"order_number": order.order_number, "status": order.status, "payment_status": order.payment_status,
            "courier": order.courier, "tracking_number": order.tracking_number}


def cancel_stale_unconfirmed_orders(db: Session, now: datetime | None = None) -> int:
    """Cancel and restock unconfirmed orders older than each store's auto-cancel window; returns the count."""
    now = now or utcnow()
    cancelled = 0
    for store_id, hours in db.execute(select(Store.id, Store.unconfirmed_cancel_hours).where(Store.unconfirmed_cancel_hours > 0)).all():
        # Commit per store so one store's failure does not roll back the others.
        try:
            store = db.get(Store, store_id)
            stale = db.scalars(select(Order).where(Order.store_id == store_id, Order.status == "unconfirmed",
                                                   Order.payment_status == "pending", Order.created_at < now - timedelta(hours=hours)).with_for_update(skip_locked=True)).all()
            for order in stale:
                apply_order_status(db, store, order, "cancelled", None)
            db.commit()
            cancelled += len(stale)
        except Exception as error:
            db.rollback()
            logger.error("unconfirmed order sweep failed store=%s error=%s", store_id, type(error).__name__)
    return cancelled


def restock_order_items(db: Session, store: Store, order: Order, reason: str, actor: User | None) -> None:
    """Put an order's quantities back on the shelf and log each move. Deleted products are skipped. Caller commits."""
    product_ids = {item.product_id for item in order.items if item.product_id is not None}
    variant_ids = {item.variant_id for item in order.items if item.variant_id is not None}
    restock = db.scalars(select(Product).where(Product.store_id == store.id, Product.id.in_(product_ids)).with_for_update()).all() if product_ids else []
    restock_variants = db.scalars(select(ProductVariant).where(ProductVariant.id.in_(variant_ids)).with_for_update()).all() if variant_ids else []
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
    """Move an already-validated order to status: restock on cancel, settle payment, audit, notify. Caller commits."""
    if status == "cancelled" and order.status != "cancelled":
        restock_order_items(db, store, order, "cancel", actor)
    changed = status != order.status
    order.status = status
    # Settle COD only on the transition into completed, so an owner's later correction on a completed order sticks.
    if changed and status == "completed" and order.payment_method == "cash_on_delivery" and order.payment_status != "paid":
        audit(db, store, actor, f"order.payment_updated:{order.payment_status}->paid", "order", order.order_number)
        order.payment_status = "paid"
    if status == "cancelled" and order.payment_status == "pending":
        audit(db, store, actor, "order.payment_updated:pending->cancelled", "order", order.order_number)
        order.payment_status = "cancelled"
    if changed:
        audit(db, store, actor, "order.status_changed", "order", order.order_number)
        db.add(Notification(store_id=store.id, order_id=order.id, kind="order_status", title=f"Order #{order.order_number} updated", body=f"Order status changed to {status}.", is_read=False))
        tracking = "".join(f"\n{label}: {value}" for label, value in (("Courier", order.courier), ("Tracking number", order.tracking_number)) if value)
        queue_email(db, f"order:{order.order_number}:status:{status}", order.buyer_email,
                    f"Order {order.order_number} update",
                    f"Hello {order.buyer_name},\n\nYour order from {store.name} is now {status}. Sign in to contact the store if you have questions."
                    + (f"\n{tracking}" if tracking else ""),
                    store.id)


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
    attempts = db.scalar(select(func.count(AuthAttempt.id)).where(AuthAttempt.key_hash == key, AuthAttempt.attempted_at >= utcnow() - timedelta(seconds=window))) or 0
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
    client_hash = throttle_digest(f"{store_id}:{client_ip(request)}")
    now = utcnow()
    window_start = now - timedelta(minutes=15)
    day_ago = now - timedelta(days=1)
    db.query(OrderLookupAttempt).filter(
        OrderLookupAttempt.store_id == store_id,
        OrderLookupAttempt.client_hash == client_hash,
        OrderLookupAttempt.attempted_at < day_ago,
    ).delete(synchronize_session=False)
    attempts = db.scalar(
        select(func.count(OrderLookupAttempt.id)).where(
            OrderLookupAttempt.store_id == store_id,
            OrderLookupAttempt.client_hash == client_hash,
            OrderLookupAttempt.attempted_at >= window_start,
        )
    ) or 0
    if attempts >= 10:
        db.rollback()
        raise HTTPException(429, "Too many order lookup attempts. Try again in 15 minutes.", headers={"Retry-After": "900"})
    db.add(OrderLookupAttempt(store_id=store_id, client_hash=client_hash, attempted_at=now))
    db.commit()


def find_customer_order(db: Session, store_id: int, order_number: str, email: str, phone: str) -> Order | None:
    """Match a customer's order only when number, email and phone all agree (call record_order_lookup_attempt first)."""
    return db.scalars(select(Order).options(joinedload(Order.items)).where(
        Order.store_id == store_id,
        Order.order_number == order_number.strip().upper(),
        Order.buyer_email == email.strip().lower(),
        # Legacy orders kept the phone as typed; new ones store it normalized.
        Order.buyer_phone.in_({phone.strip(), normalize_phone(phone)}),
    )).unique().first()


def review_display_name(buyer_name: str) -> str:
    """Public name for a review: the buyer's first name, or "Customer" when it looks like an email, number, handle or markup."""
    first = (strip_controls(buyer_name).split() or [""])[0]
    return first if 0 < len(first) <= 20 and not any(c.isdigit() or c in '@"<>&`' for c in first) else "Customer"


def conversation_access(slug: str, conversation_id: int, authorization: str | None,
                       customer_token: str | None, db: Session) -> tuple[Conversation, str, User | None]:
    conversation = db.get(Conversation, conversation_id)
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))
    if not store or not conversation or conversation.store_id != store.id:
        raise HTTPException(404, "Conversation not found")
    if authorization:
        user = current_user(authorization, db)
        role = store_role(store, user, db)
        if not role or "manage_messages" not in ROLE_PERMISSIONS[role]:
            raise HTTPException(404, "Conversation not found")
        return conversation, "merchant", user
    if customer_token and hmac.compare_digest(conversation.customer_token_hash, token_digest(customer_token)):
        return conversation, "customer", None
    raise HTTPException(401, "Sign in or provide the conversation access token")


@app.post("/stores/{slug}/conversations", status_code=201)
def start_conversation(slug: str, data: ConversationStart, request: Request, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    record_order_lookup_attempt(store.id, request, db)
    order = find_customer_order(db, store.id, data.order_number, data.email, data.phone)
    if not order:
        raise HTTPException(404, "Order could not be found. Check the details and try again.")
    existing = db.scalar(select(Conversation).where(Conversation.order_id == order.id))
    raw_token = secrets.token_urlsafe(32)
    if existing:
        existing.customer_token_hash = token_digest(raw_token)
        existing.updated_at = utcnow()
        conversation = existing
    else:
        conversation = Conversation(store_id=store.id, order_id=order.id, customer_name=order.buyer_name,
                                    customer_email=order.buyer_email, customer_token_hash=token_digest(raw_token))
        db.add(conversation)
        db.flush()
    message = Message(conversation_id=conversation.id, sender="customer", body=data.message.strip())
    conversation.updated_at = utcnow()
    db.add(message)
    db.commit()
    return {"conversation_id": conversation.id, "access_token": raw_token,
            "message": "Save this private token to continue the conversation on this device."}


@app.get("/stores/{slug}/conversations")
def merchant_conversations(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_messages")
    rows = db.scalars(select(Conversation).where(Conversation.store_id == store.id)
                      .order_by(Conversation.updated_at.desc()).limit(100)).all()
    result = []
    for conversation in rows:
        last = db.scalar(select(Message).where(Message.conversation_id == conversation.id)
                         .order_by(Message.created_at.desc()).limit(1))
        unread = db.scalar(select(func.count(Message.id)).where(Message.conversation_id == conversation.id,
                                                                 Message.sender == "customer", Message.is_read.is_(False))) or 0
        result.append({"id": conversation.id, "customer_name": conversation.customer_name,
                       "customer_email": conversation.customer_email, "order_id": conversation.order_id,
                       "last_message": last.body if last else "", "updated_at": conversation.updated_at.isoformat(),
                       "unread_count": int(unread)})
    return result


@app.get("/stores/{slug}/audit-logs")
def merchant_audit_logs(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    rows = db.scalars(select(AuditLog).where(AuditLog.store_id == store.id)
                      .order_by(AuditLog.created_at.desc()).limit(200)).all()
    return [{"action": row.action, "resource_type": row.resource_type,
             "resource_id": row.resource_id, "created_at": row.created_at.isoformat()} for row in rows]


@app.post("/stores/{slug}/retention/apply")
def apply_retention_policy(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    if not store.retention_days:
        return {"deleted_messages": 0, "deleted_audit_logs": 0, "deleted_events": 0, "retention_days": 0}
    cutoff = utcnow() - timedelta(days=store.retention_days)
    conversation_ids = select(Conversation.id).where(Conversation.store_id == store.id)
    deleted_messages = db.query(Message).filter(Message.conversation_id.in_(conversation_ids), Message.created_at < cutoff).delete(synchronize_session=False)
    deleted_audit = db.query(AuditLog).filter(AuditLog.store_id == store.id, AuditLog.created_at < cutoff).delete(synchronize_session=False)
    deleted_events = db.query(StorefrontEvent).filter(StorefrontEvent.store_id == store.id, StorefrontEvent.created_at < cutoff).delete(synchronize_session=False)
    audit(db, store, user, "retention.applied", "store", store.id)
    db.commit()
    return {"deleted_messages": deleted_messages, "deleted_audit_logs": deleted_audit, "deleted_events": deleted_events,
            "retention_days": store.retention_days}


@app.get("/stores/{slug}/email-outbox")
def store_email_outbox(slug: str, status: str = "failed", user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    if status not in {"pending", "failed", "sent", "all"}:
        raise HTTPException(422, "Unsupported email status")
    filters = [EmailOutbox.store_id == store.id]
    if status != "all":
        filters.append(EmailOutbox.status == status)
    rows = db.scalars(select(EmailOutbox).where(*filters).order_by(EmailOutbox.created_at.desc()).limit(100)).all()
    return [{"id": row.id, "event_key": row.event_key, "recipient": row.recipient, "subject": row.subject,
             "status": row.status, "attempts": row.attempts, "last_error": row.last_error,
             "next_attempt_at": row.next_attempt_at.isoformat(), "created_at": row.created_at.isoformat()} for row in rows]


@app.post("/stores/{slug}/email-outbox/{email_id}/retry")
def retry_store_email(slug: str, email_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    row = db.scalar(select(EmailOutbox).where(EmailOutbox.id == email_id, EmailOutbox.store_id == store.id))
    if not row:
        raise HTTPException(404, "Email record not found")
    row.status = "pending"
    row.next_attempt_at = utcnow()
    row.last_error = None
    audit(db, store, user, "email.retry_requested", "email_outbox", row.id)
    db.commit()
    return {"id": row.id, "status": row.status}


@app.get("/stores/{slug}/conversations/{conversation_id}/messages")
def list_conversation_messages(slug: str, conversation_id: int, authorization: str | None = Header(default=None),
                               x_conversation_token: str | None = Header(default=None), db: Session = Depends(get_db)):
    conversation, actor, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    rows = db.scalars(select(Message).where(Message.conversation_id == conversation.id)
                      .order_by(Message.created_at).limit(500)).all()
    if actor == "merchant":
        db.query(Message).filter(Message.conversation_id == conversation.id, Message.sender == "customer",
                                 Message.is_read.is_(False)).update({Message.is_read: True})
        db.commit()
    return [{"id": row.id, "sender": row.sender, "body": row.body,
             "attachment_url": media.public_url(row.attachment_key) if row.attachment_key else None,
             "attachment_name": row.attachment_name, "attachment_type": row.attachment_type,
             "created_at": row.created_at.isoformat(), "is_read": row.is_read} for row in rows]


@app.post("/stores/{slug}/conversations/{conversation_id}/attachments/upload-url")
def conversation_attachment_upload_url(slug: str, conversation_id: int, data: MediaUploadRequest,
                                       authorization: str | None = Header(default=None),
                                       x_conversation_token: str | None = Header(default=None), db: Session = Depends(get_db)):
    conversation, _, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    extension = media.CONTENT_TYPES[data.content_type]
    key = f"messages/{conversation.store_id}/{uuid.uuid4().hex}.{extension}"
    return {"key": key, **media.create_upload(key, data.content_type, data.size)}


@app.post("/stores/{slug}/conversations/{conversation_id}/messages", status_code=201)
def send_conversation_message(slug: str, conversation_id: int, data: MessageCreate,
                              authorization: str | None = Header(default=None),
                              x_conversation_token: str | None = Header(default=None), db: Session = Depends(get_db)):
    conversation, actor, user = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    cutoff = utcnow() - timedelta(minutes=1)
    recent_count = db.scalar(select(func.count(Message.id)).where(Message.conversation_id == conversation.id,
                                   Message.sender == actor, Message.created_at >= cutoff)) or 0
    if recent_count >= 20:
        raise HTTPException(429, "Too many messages. Try again in one minute.", headers={"Retry-After": "60"})
    if data.attachment_key and (not media.valid_key_for_store(data.attachment_key, conversation.store_id) or not data.attachment_key.startswith("messages/") or not media.object_exists(data.attachment_key)):
        raise HTTPException(422, "Upload a valid message attachment first")
    message = Message(conversation_id=conversation.id, sender=actor, body=data.body.strip(),
                      attachment_key=data.attachment_key, attachment_name=data.attachment_name, attachment_type=data.attachment_type)
    conversation.updated_at = utcnow()
    db.add(message)
    if actor == "merchant":
        db.add(Notification(store_id=conversation.store_id, kind="customer_message", title="Message sent",
                            body=f"A reply was sent to {conversation.customer_name}."))
    db.commit()
    return {"id": message.id, "sender": actor, "body": message.body,
            "attachment_url": media.public_url(message.attachment_key) if message.attachment_key else None,
            "attachment_name": message.attachment_name, "attachment_type": message.attachment_type,
            "created_at": message.created_at.isoformat()}


@app.post("/stores/{slug}/conversations/{conversation_id}/calls/{call_id}/signals", status_code=201)
async def post_call_signal(slug: str, conversation_id: int, call_id: str, request: Request,
                     authorization: str | None = Header(default=None),
                     x_conversation_token: str | None = Header(default=None), db: Session = Depends(get_db)):
    conversation, actor, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    try:
        if request.headers.get("content-length") and int(request.headers["content-length"]) > 12000:
            raise HTTPException(413, "Call signal is invalid or too large")
    except ValueError as exc:
        raise HTTPException(400, "Invalid Content-Length header") from exc
    try:
        payload = await request.json()
    except Exception:
        payload = None
    if not isinstance(payload, dict) or payload.get("type") not in {"offer", "answer", "ice", "bye", "recording_request", "recording_accept", "recording_decline", "recording_started", "recording_stopped"}:
        raise HTTPException(422, "Unsupported call signal type")
    encoded = json.dumps(payload, separators=(",", ":"))
    if len(encoded) > 12000 or not re.fullmatch(r"[A-Za-z0-9-]{8,36}", call_id):
        raise HTTPException(413, "Call signal is invalid or too large")
    cutoff = utcnow() - timedelta(minutes=1)
    sent_count = db.scalar(select(func.count(CallSignal.id)).where(CallSignal.conversation_id == conversation.id,
                                  CallSignal.sender == actor, CallSignal.created_at >= cutoff)) or 0
    if sent_count >= 60:
        raise HTTPException(429, "Too many call signals. Try again in one minute.", headers={"Retry-After": "60"})
    db.query(CallSignal).filter(CallSignal.created_at < utcnow() - timedelta(hours=2)).delete(synchronize_session=False)
    db.add(CallSignal(conversation_id=conversation.id, call_id=call_id, sender=actor, payload=encoded))
    db.commit()
    return {"accepted": True}


@app.get("/stores/{slug}/conversations/{conversation_id}/calls")
def recent_conversation_calls(slug: str, conversation_id: int,
                              authorization: str | None = Header(default=None),
                              x_conversation_token: str | None = Header(default=None), db: Session = Depends(get_db)):
    conversation, actor, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    cutoff = utcnow() - timedelta(minutes=3)
    rows = db.scalars(select(CallSignal).where(CallSignal.conversation_id == conversation.id,
                      CallSignal.created_at >= cutoff).order_by(CallSignal.id.desc()).limit(100)).all()
    active = {}
    for row in rows:
        signal = json.loads(row.payload)
        active.setdefault(row.call_id, []).append((row, signal))
    calls = []
    for call_id, signals in active.items():
        offers = [(row, payload) for row, payload in signals if payload.get("type") == "offer" and row.sender != actor]
        answers = [row.id for row, payload in signals if payload.get("type") == "answer" and row.sender == actor]
        if offers and (not answers or offers[0][0].id > max(answers)):
            row, _ = offers[0]
            calls.append({"call_id": call_id, "sender": row.sender, "media": offers[0][1].get("media", "video"),
                          "description": offers[0][1].get("description"),
                          "created_at": row.created_at.isoformat()})
    return calls


@app.get("/stores/{slug}/conversations/{conversation_id}/calls/{call_id}/signals")
def get_call_signals(slug: str, conversation_id: int, call_id: str, after_id: int = 0,
                     authorization: str | None = Header(default=None),
                     x_conversation_token: str | None = Header(default=None), db: Session = Depends(get_db)):
    conversation, actor, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    cutoff = utcnow() - timedelta(hours=2)
    db.query(CallSignal).filter(CallSignal.created_at < cutoff).delete(synchronize_session=False)
    rows = db.scalars(select(CallSignal).where(CallSignal.conversation_id == conversation.id,
                      CallSignal.call_id == call_id, CallSignal.sender != actor,
                      CallSignal.id > after_id).order_by(CallSignal.id).limit(100)).all()
    db.commit()
    return [{"id": row.id, "payload": json.loads(row.payload)} for row in rows]


@app.get("/stores/{slug}/orders/track")
def track_customer_order(
    slug: str,
    order_number: str,
    email: str,
    phone: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return limited order progress after matching all customer-provided identifiers."""
    store = public_store_or_404(slug, db)
    record_order_lookup_attempt(store.id, request, db)
    order = find_customer_order(db, store.id, order_number, email, phone)
    if not order:
        # Keep the response identical for unknown shops and mismatched credentials.
        raise HTTPException(404, "Order could not be found. Check the details and try again.")
    existing_return = db.scalar(select(ReturnRequest).where(ReturnRequest.order_id == order.id))
    closes = return_window_close(store, order)
    return {
        "returns_open": existing_return is None and closes is not None and order.status == "completed" and utcnow() <= closes,
        "return": return_payload(existing_return, order) if existing_return else None,
        "order_number": order.order_number,
        "status": order.status,
        "created_at": order.created_at.isoformat(),
        "currency": order.currency,
        "total": float(order.total),
        "courier": order.courier,
        "tracking_number": order.tracking_number,
        "items": [
            {"name": item.product_name, "quantity": item.quantity, "product_id": item.product_id}
            for item in order.items
        ],
        # Prefill for the review form's public name; only once reviews are open.
        **({"review_name": review_display_name(order.buyer_name)} if order.status == "completed" else {}),
    }


@app.post("/stores/{slug}/orders/{order_number}/cancel")
def cancel_customer_order(slug: str, order_number: str, data: OrderCancelRequest, request: Request, db: Session = Depends(get_db)):
    """Let the buyer cancel (and restock) an order the shop has not confirmed yet and nothing has been paid on."""
    store = public_store_or_404(slug, db)
    record_order_lookup_attempt(store.id, request, db)
    found = find_customer_order(db, store.id, order_number, data.email, data.phone)
    if not found:
        raise HTTPException(404, "Order could not be found. Check the details and try again.")
    # Re-read under lock so a merchant confirming at the same moment cannot interleave.
    order = db.scalar(select(Order).where(Order.id == found.id).with_for_update().execution_options(populate_existing=True))
    if order.status not in ("unconfirmed", "pending") or order.payment_status != "pending":
        raise HTTPException(409, "The shop has already started on this order. Message the shop to ask about cancelling.")
    reason = strip_controls(data.reason).strip()
    audit(db, store, None, "order.cancelled_by_buyer", "order", order.order_number)
    db.add(Notification(store_id=store.id, order_id=order.id, kind="order_status", title=f"Order #{order.order_number} cancelled by the buyer",
                        body=f"Reason: {reason}" if reason else "No reason given.", is_read=False))
    apply_order_status(db, store, order, "cancelled", None)
    db.commit()
    return {"order_number": order.order_number, "status": order.status}


RETURN_REASONS = {"damaged": "Arrived damaged", "wrong_item": "Wrong item sent", "not_as_described": "Not as described",
                  "no_longer_needed": "No longer needed", "other": "Other"}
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
    return {"id": row.id, "order_number": order.order_number, "buyer_name": order.buyer_name,
            "currency": order.currency, "total": float(order.total),
            "reason": row.reason, "reason_label": RETURN_REASONS.get(row.reason, row.reason), "notes": row.notes,
            "status": row.status, "resolution": row.resolution, "refund_status": row.refund_status,
            "restocked": bool(row.restocked), "created_at": row.created_at.isoformat(),
            "resolved_at": row.resolved_at.isoformat() if row.resolved_at else None}


@app.post("/stores/{slug}/orders/{order_number}/return", status_code=201)
def request_order_return(slug: str, order_number: str, data: ReturnRequestCreate, request: Request, db: Session = Depends(get_db)):
    """Let the buyer ask to return a completed order inside the shop's published window. Orders the shop has not
    shipped yet are cancelled instead, and nothing is restocked or refunded until the shop approves the request."""
    store = public_store_or_404(slug, db)
    record_order_lookup_attempt(store.id, request, db)
    order = find_customer_order(db, store.id, order_number, data.email, data.phone)
    if not order:
        raise HTTPException(404, "Order could not be found. Check the details and try again.")
    closes = return_window_close(store, order)
    if closes is None:
        raise HTTPException(409, "This shop does not accept returns. Message the shop if something is wrong.")
    if order.status != "completed":
        raise HTTPException(409, "Returns open once the order is completed. Cancel it or message the shop instead.")
    if utcnow() > closes:
        raise HTTPException(409, f"The return window for this order closed on {closes:%Y-%m-%d}. Message the shop if something is wrong.")
    if db.scalar(select(ReturnRequest.id).where(ReturnRequest.order_id == order.id)):
        raise HTTPException(409, "A return request for this order is already on file.")
    row = ReturnRequest(store_id=store.id, order_id=order.id, reason=data.reason, notes=data.notes)
    db.add(row)
    audit(db, store, None, "return.requested", "order", order.order_number)
    db.add(Notification(store_id=store.id, order_id=order.id, kind="order_return",
                        title=f"Return requested for order #{order.order_number}",
                        body=f"Reason: {RETURN_REASONS[data.reason]}" + (f"\n{data.notes}" if data.notes else ""), is_read=False))
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A return request for this order is already on file.")
    queue_email(db, f"return:{row.id}:requested", order.buyer_email, f"Return request for order {order.order_number}",
                f"Hello {order.buyer_name},\n\n{store.name} has your return request for order {order.order_number} "
                f"({RETURN_REASONS[data.reason]}). The shop will review it and email you its decision.", store.id)
    db.commit()
    return return_payload(row, order)


@app.get("/stores/{slug}/returns")
def merchant_returns(slug: str, status: str = "requested", limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None,
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_orders")
    if status not in {"requested", "approved", "rejected", "all"}:
        raise HTTPException(422, "Unsupported return status")
    stmt = select(ReturnRequest).options(joinedload(ReturnRequest.order)).where(ReturnRequest.store_id == store.id)
    if status != "all":
        stmt = stmt.where(ReturnRequest.status == status)
    rows, next_id = keyset_page(db, stmt, ReturnRequest.id, limit, before_id)
    return {"items": [return_payload(row, row.order) for row in rows], "next_before_id": next_id}


@app.patch("/stores/{slug}/returns/{return_id}")
def resolve_return(slug: str, return_id: int, data: ReturnResolution, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Approve or reject a return, optionally put its stock back, and move the refund on its own track. Repeating
    a decision, a restock or a refund mark changes nothing, so a double submit cannot restock or refund twice."""
    store = owner_store(slug, user, db, "manage_orders")
    row = db.scalar(select(ReturnRequest).where(ReturnRequest.id == return_id, ReturnRequest.store_id == store.id).with_for_update())
    if not row:
        raise HTTPException(404, "Return request not found")
    order = db.get(Order, row.order_id)
    decided = data.status is not None and data.status != row.status
    if decided and row.status != "requested":
        raise HTTPException(409, f"This return was already {row.status}")
    effective = data.status or row.status
    if data.restock and effective != "approved":
        raise HTTPException(409, "Approve the return before putting its stock back")
    refunding = data.refund_status is not None and data.refund_status != row.refund_status
    if refunding:
        if data.refund_status not in REFUND_TRANSITIONS[row.refund_status]:
            raise HTTPException(409, f"A refund cannot move from {row.refund_status} to {data.refund_status}")
        if effective != "approved":
            raise HTTPException(409, "Approve the return before recording a refund")
    if decided:
        row.status, row.resolved_by_user_id, row.resolved_at = data.status, user.id, utcnow()
        audit(db, store, user, f"return.{data.status}", "order", order.order_number)
    if data.resolution:
        row.resolution = data.resolution
    if data.restock and not row.restocked:
        restock_order_items(db, store, order, "return", user)
        row.restocked = True
        audit(db, store, user, "return.restocked", "order", order.order_number)
    if refunding:
        # ponytail: the money still moves by hand. Call the payment adapter's refund here once #7 ships online payments.
        row.refund_status = data.refund_status
        audit(db, store, user, f"return.refund_{data.refund_status}", "order", order.order_number)
    if decided or refunding:
        state = f"{row.status}, refund {row.refund_status}" if row.refund_status != "none" else row.status
        db.add(Notification(store_id=store.id, order_id=order.id, kind="order_return",
                            title=f"Return for order #{order.order_number} is {row.status}",
                            body=f"{state}." + (f"\n{row.resolution}" if row.resolution else ""), is_read=False))
        queue_email(db, f"return:{row.id}:{row.status}:{row.refund_status}", order.buyer_email,
                    f"Return update for order {order.order_number}",
                    f"Hello {order.buyer_name},\n\nYour return request for order {order.order_number} at {store.name} is now {state}."
                    + (f"\n\n{row.resolution}" if row.resolution else ""), store.id)
    db.commit()
    return return_payload(row, order)


@app.post("/stores/{slug}/order-history/request", status_code=202)
def request_order_history(slug: str, data: OrderHistoryRequest, request: Request, db: Session = Depends(get_db)):
    """Email a 30-minute order history link without revealing whether the email has ordered here."""
    store = public_store_or_404(slug, db)
    # Unknown emails consume budget too, so the limits cannot be used to tell buyers apart.
    record_auth_attempts(db, enforce_auth_limit(db, "history-ip", ip_bucket(client_ip(request))), enforce_auth_limit(db, "history-email", data.email))
    generic = {"message": "If you have orders at this shop, we've emailed you a link to view them."}
    if not db.scalar(select(Order.id).where(Order.store_id == store.id, Order.buyer_email == data.email).limit(1)):
        return generic
    # Reusable until expiry: the page strips it from the URL, and single-use would break a refresh.
    raw_token = secrets.token_urlsafe(32)
    db.query(OrderHistoryToken).filter(OrderHistoryToken.expires_at < utcnow()).delete(synchronize_session=False)
    db.add(OrderHistoryToken(token_hash=token_digest(raw_token), store_id=store.id, email=data.email, expires_at=utcnow() + timedelta(minutes=30)))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    # No store_id: the live link must not show up in (or be resent from) the merchant's outbox.
    queue_email(db, f"order-history:{store.id}:{token_digest(raw_token)[:32]}", data.email, f"Your orders at {store.name}",
                f"View your orders at {store.name} within 30 minutes: {app_url}/store.html?slug={store.slug}#history={raw_token}")
    db.commit()
    return generic


@app.post("/stores/{slug}/order-history")
def order_history(slug: str, data: OrderHistoryExchange, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    token = db.get(OrderHistoryToken, token_digest(data.token))
    expires = token.expires_at.replace(tzinfo=timezone.utc) if token and token.expires_at.tzinfo is None else (token.expires_at if token else None)
    if not token or token.store_id != store.id or expires <= utcnow():
        raise HTTPException(400, "This order history link is invalid or expired. Request a new one.")
    return buyer_order_history(db, store.id, token.email)


def buyer_order_history(db: Session, store_id: int, email: str) -> dict:
    """Every order a buyer email has placed at one store. Tenant scoping is the store_id filter."""
    # ponytail: capped at 100 newest, paginate if repeat buyers exceed it
    orders = db.scalars(select(Order).options(joinedload(Order.items))
                        .where(Order.store_id == store_id, Order.buyer_email == email)
                        .order_by(Order.created_at.desc()).limit(100)).unique().all()
    return {"orders": [{"order_number": o.order_number, "created_at": o.created_at.isoformat(), "status": o.status, "payment_status": o.payment_status,
                        "currency": o.currency, "subtotal": float(o.subtotal), "shipping": float(o.shipping), "tax": float(o.tax),
                        # No buyer name/email/phone/address: the emailed history link is weaker auth than a password.
                        "discount": float(o.discount), "total": float(o.total), "courier": o.courier, "tracking_number": o.tracking_number,
                        "items": [{"name": i.product_name, "quantity": i.quantity, "unit_price": float(i.unit_price)} for i in o.items]}
                       for o in orders]}


# --- Buyer accounts (optional; guest checkout and the emailed history link both keep working) ---

def as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; compare everything in UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def customer_payload(customer: Customer) -> dict:
    return {"id": customer.id, "email": customer.email, "name": customer.name,
            "email_verified": bool(customer.email_verified_at)}


def issue_customer_session(db: Session, customer: Customer) -> str:
    raw_token = secrets.token_urlsafe(32)
    db.add(CustomerToken(token_hash=token_digest(raw_token), customer_id=customer.id, purpose="session",
                         expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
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
    db.query(CustomerToken).filter(CustomerToken.customer_id == customer.id, CustomerToken.purpose == "verify",
                                  CustomerToken.used_at.is_(None)).update({CustomerToken.used_at: utcnow()})
    db.add(CustomerToken(token_hash=token_digest(raw_token), customer_id=customer.id, purpose="verify",
                         expires_at=utcnow() + timedelta(hours=24)))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    # No store_id: a live sign-in link must not be readable from (or resendable out of) the merchant's outbox.
    queue_email(db, f"customer-verify:{customer.id}:{token_digest(raw_token)[:32]}", customer.email,
                f"Confirm your email for {store.name}",
                f"Confirm your email to see your orders at {store.name} within 24 hours: "
                f"{app_url}/store.html?slug={store.slug}#customer_verify={raw_token}")


@app.post("/stores/{slug}/customers/register", status_code=201)
def customer_register(slug: str, data: CustomerRegister, request: Request, response: Response, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    record_auth_attempts(db, enforce_auth_limit(db, "cust-register-ip", f"{store.id}|{client_ip(request)}"))
    if db.scalar(select(Customer.id).where(Customer.store_id == store.id, Customer.email == data.email)):
        raise HTTPException(409, "An account with this email already exists at this shop")
    customer = Customer(store_id=store.id, email=data.email, password_hash=hash_password(data.password),
                        name=strip_controls(data.name).strip())
    db.add(customer)
    db.flush()
    raw_token = issue_customer_session(db, customer)
    queue_customer_verification(db, store, customer)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "customer": customer_payload(customer)}


@app.post("/stores/{slug}/customers/login")
def customer_login(slug: str, data: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    ip = client_ip(request)
    keys = [enforce_auth_limit(db, "cust-login-ip", f"{store.id}|{ip}"),
            enforce_auth_limit(db, "cust-login-email-ip", f"{store.id}|{data.email}|{ip}")]
    customer = db.scalar(select(Customer).where(Customer.store_id == store.id, Customer.email == data.email))
    if not customer or not verify_password(data.password, customer.password_hash):
        record_auth_attempts(db, *keys)
        raise HTTPException(401, "Email or password is incorrect")
    db.query(AuthAttempt).filter(AuthAttempt.key_hash == keys[1]).delete(synchronize_session=False)
    raw_token = issue_customer_session(db, customer)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "customer": customer_payload(customer)}


@app.post("/stores/{slug}/customers/logout", status_code=204)
def customer_logout(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    if authorization and authorization.startswith("Bearer "):
        db.query(CustomerToken).filter(CustomerToken.token_hash == token_digest(authorization[7:].strip()),
                                       CustomerToken.purpose == "session").delete()
        db.commit()
    return Response(status_code=204)


@app.get("/stores/{slug}/customers/me")
def customer_me(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    return customer_payload(current_customer(store, authorization, db))


@app.post("/stores/{slug}/customers/email-verification/request", status_code=202)
def customer_request_verification(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    if not customer.email_verified_at:
        record_auth_attempts(db, enforce_auth_limit(db, "cust-verify", str(customer.id)))
        queue_customer_verification(db, store, customer)
        db.commit()
    return {"message": "Check your inbox for a link to confirm your email address."}


@app.post("/stores/{slug}/customers/email-verification/confirm")
def customer_confirm_verification(slug: str, data: EmailVerificationConfirm, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = spend_customer_token(db, data.token, "verify", store)
    customer.email_verified_at = customer.email_verified_at or utcnow()
    # The link proved control of the address, so past guest orders placed with it are now this account's.
    claimed = db.scalar(select(func.count(Order.id)).where(Order.store_id == store.id, Order.buyer_email == customer.email)) or 0
    db.commit()
    return {"customer": customer_payload(customer), "claimed_orders": int(claimed)}


@app.post("/stores/{slug}/customers/password-reset/request", status_code=202)
def customer_request_password_reset(slug: str, data: PasswordResetRequest, request: Request, db: Session = Depends(get_db)):
    """Queue a one-time reset link without revealing whether the email has an account at this shop."""
    store = public_store_or_404(slug, db)
    record_auth_attempts(db, enforce_auth_limit(db, "cust-reset-ip", f"{store.id}|{ip_bucket(client_ip(request))}"),
                         enforce_auth_limit(db, "cust-reset-email", f"{store.id}|{data.email}"))
    generic = {"message": "If an account exists for that email, a reset link will be sent."}
    customer = db.scalar(select(Customer).where(Customer.store_id == store.id, Customer.email == data.email))
    if not customer:
        return generic
    raw_token = secrets.token_urlsafe(32)
    db.query(CustomerToken).filter(CustomerToken.customer_id == customer.id, CustomerToken.purpose == "reset",
                                  CustomerToken.used_at.is_(None)).update({CustomerToken.used_at: utcnow()})
    db.add(CustomerToken(token_hash=token_digest(raw_token), customer_id=customer.id, purpose="reset",
                         expires_at=utcnow() + timedelta(minutes=30)))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    queue_email(db, f"customer-reset:{customer.id}:{token_digest(raw_token)[:32]}", customer.email,
                f"Reset your password for {store.name}",
                f"Reset your {store.name} password within 30 minutes: "
                f"{app_url}/store.html?slug={store.slug}#customer_reset={raw_token}")
    db.commit()
    return generic


@app.post("/stores/{slug}/customers/password-reset/confirm", status_code=204)
def customer_confirm_password_reset(slug: str, data: PasswordResetConfirm, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = spend_customer_token(db, data.token, "reset", store)
    customer.password_hash = hash_password(data.new_password)
    customer.email_verified_at = customer.email_verified_at or utcnow()  # the reset link proved control of the address
    # Revoke every session: a reset is also how a buyer kicks out whoever had their old password.
    db.query(CustomerToken).filter(CustomerToken.customer_id == customer.id, CustomerToken.purpose == "session").delete()
    db.commit()
    return Response(status_code=204)


@app.get("/stores/{slug}/customers/orders")
def customer_orders(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db, require_verified=True)
    return buyer_order_history(db, store.id, customer.email)


def address_payload(address: CustomerAddress) -> dict:
    return {"id": address.id, "label": address.label, "recipient_name": address.recipient_name,
            "phone": address.phone, "address": address.address, "is_default": address.is_default}


def owned_address(db: Session, customer: Customer, address_id: int) -> CustomerAddress:
    address = db.get(CustomerAddress, address_id)
    if not address or address.customer_id != customer.id:
        raise HTTPException(404, "That saved address could not be found")
    return address


def clear_other_defaults(db: Session, customer: Customer, keep: CustomerAddress) -> None:
    """Exactly one default per customer; clear the others."""
    db.query(CustomerAddress).filter(CustomerAddress.customer_id == customer.id,
                                     CustomerAddress.id != keep.id).update({CustomerAddress.is_default: False})


@app.get("/stores/{slug}/customers/addresses")
def list_customer_addresses(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    return {"addresses": [address_payload(a) for a in customer.addresses]}


@app.post("/stores/{slug}/customers/addresses", status_code=201)
def create_customer_address(slug: str, data: CustomerAddressInput, authorization: str | None = Header(default=None),
                            db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    if len(customer.addresses) >= 10:
        raise HTTPException(409, "You can save up to 10 addresses. Delete one first.")
    address = CustomerAddress(customer_id=customer.id, label=data.label, recipient_name=data.recipient_name,
                              phone=data.phone, address=data.address,
                              is_default=data.is_default or not customer.addresses)
    db.add(address)
    db.flush()
    if address.is_default:
        clear_other_defaults(db, customer, address)
    db.commit()
    return address_payload(address)


@app.put("/stores/{slug}/customers/addresses/{address_id}")
def update_customer_address(slug: str, address_id: int, data: CustomerAddressInput,
                            authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    address = owned_address(db, customer, address_id)
    address.label, address.recipient_name = data.label, data.recipient_name
    address.phone, address.address = data.phone, data.address
    # The last remaining address stays the default; unsetting the only one would leave checkout nothing to prefill.
    address.is_default = data.is_default or len(customer.addresses) == 1
    if address.is_default:
        clear_other_defaults(db, customer, address)
    db.commit()
    return address_payload(address)


@app.delete("/stores/{slug}/customers/addresses/{address_id}", status_code=204)
def delete_customer_address(slug: str, address_id: int, authorization: str | None = Header(default=None),
                            db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    address = owned_address(db, customer, address_id)
    was_default = address.is_default
    db.delete(address)
    db.flush()
    if was_default:
        promoted = db.scalar(select(CustomerAddress).where(CustomerAddress.customer_id == customer.id).order_by(CustomerAddress.id))
        if promoted:
            promoted.is_default = True
    db.commit()
    return Response(status_code=204)


@app.get("/stores/{slug}/customers/favorites")
def list_customer_favorites(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    # Joining Product hides saved products that were unpublished or deleted since they were saved.
    return {"product_ids": sorted(db.scalars(
        select(CustomerFavorite.product_id).join(Product, Product.id == CustomerFavorite.product_id)
        .where(CustomerFavorite.customer_id == customer.id, Product.store_id == store.id, Product.published.is_(True))))}


@app.put("/stores/{slug}/customers/favorites")
def sync_customer_favorites(slug: str, data: FavoritesInput, authorization: str | None = Header(default=None),
                            db: Session = Depends(get_db)):
    """Replace the account's saved products with the browser's list, or union the two at sign-in."""
    store = public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    saved = set(db.scalars(select(CustomerFavorite.product_id).where(CustomerFavorite.customer_id == customer.id)))
    wanted = set(data.product_ids) | saved if data.merge else set(data.product_ids)
    # Products of another store, unpublished ones and deleted ones simply drop out of the list.
    keep = set(db.scalars(select(Product.id).where(Product.store_id == store.id, Product.published.is_(True),
                                                   Product.id.in_(wanted))))
    if len(keep) > 200:  # a merge can exceed the per-request cap; newest products win
        keep = set(sorted(keep, reverse=True)[:200])
    if saved - keep:
        db.query(CustomerFavorite).filter(CustomerFavorite.customer_id == customer.id,
                                          CustomerFavorite.product_id.in_(saved - keep)).delete(synchronize_session=False)
    db.add_all([CustomerFavorite(customer_id=customer.id, product_id=pid) for pid in keep - saved])
    db.commit()
    return {"product_ids": sorted(keep)}


@app.post("/stores/{slug}/reviews", status_code=201)
def submit_review(slug: str, data: ReviewCreate, request: Request, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    text_body = data.text.strip()
    if not text_body:
        raise HTTPException(422, "Write a few words about the product")
    # Same bucket as order tracking, so review submission cannot be used to brute-force order credentials.
    record_order_lookup_attempt(store.id, request, db)
    order = find_customer_order(db, store.id, data.order_number, data.email, data.phone)
    if not order:
        raise HTTPException(404, "Order could not be found. Check the details and try again.")
    if order.status != "completed":
        raise HTTPException(409, "Reviews open once the order is completed")
    if data.product_id not in {item.product_id for item in order.items}:
        raise HTTPException(404, "That product is not part of this order")
    if db.scalar(select(Review.id).where(Review.order_id == order.id, Review.product_id == data.product_id)):
        raise HTTPException(409, "You already reviewed this product")
    review = Review(store_id=store.id, product_id=data.product_id, order_id=order.id, rating=data.rating, body=text_body,
                    title=data.title, display_name=data.display_name or review_display_name(order.buyer_name), status="pending")
    db.add(review)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "You already reviewed this product")
    return {"id": review.id, "status": "pending"}


@app.get("/stores/{slug}/reviews")
def merchant_reviews(slug: str, status: str = "pending", limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None,
                     user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_messages")
    if status not in {"pending", "approved", "rejected", "all"}:
        raise HTTPException(422, "Unsupported review status")
    stmt = select(Review).options(joinedload(Review.product), joinedload(Review.order)).where(Review.store_id == store.id)
    if status != "all":
        stmt = stmt.where(Review.status == status)
    reviews, next_id = keyset_page(db, stmt, Review.id, limit, before_id)
    return {"items": [{"id": r.id, "product_id": r.product_id, "product_name": r.product.name, "order_number": r.order.order_number,
                       "rating": r.rating, "title": r.title, "text": r.body, "display_name": r.display_name, "status": r.status,
                       "reply": r.reply, "created_at": r.created_at.isoformat()} for r in reviews], "next_before_id": next_id}


@app.patch("/stores/{slug}/reviews/{review_id}")
def moderate_review(slug: str, review_id: int, status: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    if status not in {"approved", "rejected"}:
        raise HTTPException(422, "Unsupported review status")
    store = owner_store(slug, user, db, "manage_messages")
    review = db.scalar(select(Review).where(Review.id == review_id, Review.store_id == store.id))
    if not review:
        raise HTTPException(404, "Review not found")
    if review.status != status:
        review.status = status
        audit(db, store, user, f"review.{status}", "review", review.id)
        db.commit()
    return {"id": review.id, "status": review.status}


@app.put("/stores/{slug}/reviews/{review_id}/reply")
def reply_to_review(slug: str, review_id: int, data: ReviewReply, user: User = Depends(current_user), db: Session = Depends(get_db)):
    """Publish, change or (with empty text) remove the shop's answer. The buyer's own words are never touched."""
    store = owner_store(slug, user, db, "manage_messages")
    review = db.scalar(select(Review).where(Review.id == review_id, Review.store_id == store.id))
    if not review:
        raise HTTPException(404, "Review not found")
    if review.reply != data.text:
        review.reply, review.replied_at = data.text, utcnow() if data.text else None
        audit(db, store, user, "review.replied" if data.text else "review.reply_removed", "review", review.id)
        db.commit()
    return {"id": review.id, "reply": review.reply}


@app.get("/stores/{slug}/products/{product_id}/reviews")
def public_product_reviews(slug: str, product_id: int, limit: int = 20, before_id: int | None = None, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    # Joining Product hides reviews of unpublished products; a foreign product_id simply yields no rows.
    reviews, next_id = keyset_page(db, select(Review).join(Product, Review.product_id == Product.id).where(
        Review.store_id == store.id, Review.product_id == product_id, Review.status == "approved",
        Product.store_id == store.id, Product.published.is_(True)), Review.id, limit, before_id)
    return {"items": [{"display_name": r.display_name, "rating": r.rating, "title": r.title, "text": r.body,
                       "created_at": r.created_at.isoformat(), "reply": r.reply,
                       "replied_at": r.replied_at.isoformat() if r.replied_at else None} for r in reviews],
            "next_before_id": next_id}


@app.get("/stores/{slug}/analytics")
def store_analytics(slug: str, start_date: date | None = None, end_date: date | None = None,
                    user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_analytics")
    if start_date and end_date and start_date > end_date:
        raise HTTPException(422, "start_date must be on or before end_date")
    filters = [Order.store_id == store.id]
    if start_date:
        filters.append(Order.created_at >= datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc))
    if end_date:
        filters.append(Order.created_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
    event_filters = [StorefrontEvent.store_id == store.id]
    if start_date:
        event_filters.append(StorefrontEvent.created_at >= datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc))
    if end_date:
        event_filters.append(StorefrontEvent.created_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
    order_count = db.scalar(select(func.count(Order.id)).where(*filters)) or 0
    sales = db.scalar(
        select(func.coalesce(func.sum(Order.total), 0)).where(
            *filters,
            Order.status == "completed",
        )
    ) or 0
    completed_count = db.scalar(
        select(func.count(Order.id)).where(*filters, Order.status == "completed")
    ) or 0
    recovered = db.scalar(select(func.count(Order.id)).where(*filters, Order.recovered_from_reminder.is_(True))) or 0
    top_products = db.execute(
        select(
            OrderItem.product_name,
            func.sum(OrderItem.quantity).label("units"),
            func.sum(OrderItem.quantity * OrderItem.unit_price).label("sales"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .where(*filters, Order.status == "completed")
        .group_by(OrderItem.product_name)
        .order_by(func.sum(OrderItem.quantity).desc())
        .limit(5)
    ).all()
    daily_sales = db.execute(
        select(func.date(Order.created_at).label("day"), func.sum(Order.total).label("sales"))
        .where(*filters, Order.status == "completed")
        .group_by(func.date(Order.created_at)).order_by(func.date(Order.created_at).desc()).limit(31)
    ).all()
    event_counts = dict(db.execute(
        select(StorefrontEvent.event_type, func.count(StorefrontEvent.id)).where(*event_filters).group_by(StorefrontEvent.event_type)
    ).all())
    store_views = int(event_counts.get("store_view", 0))
    cart_adds = int(event_counts.get("cart_add", 0))
    checkout_starts = int(event_counts.get("checkout_start", 0))
    checkout_completes = int(order_count)  # orders are server truth; the checkout_complete event is client-reported
    top_viewed = db.execute(
        select(Product.name, func.count(StorefrontEvent.id).label("views"))
        .join(Product, Product.id == StorefrontEvent.product_id)
        .where(*event_filters, StorefrontEvent.event_type == "product_view")
        .group_by(Product.id, Product.name)
        .order_by(func.count(StorefrontEvent.id).desc(), Product.name)
        .limit(5)
    ).all()
    return {
        "currency": store.currency,
        "order_count": int(order_count),
        "completed_order_count": int(completed_count),
        "gross_sales": float(sales),
        "top_products": [
            {"name": name, "units_sold": int(units), "sales": float(product_sales)}
            for name, units, product_sales in top_products
        ],
        "daily_sales": [{"date": str(day), "sales": float(amount)} for day, amount in daily_sales],
        "analytics_enabled": bool(store.analytics_enabled),
        "top_viewed_products": [{"name": name, "views": int(views)} for name, views in top_viewed],
        "funnel": {
            "store_views": store_views,
            "product_views": int(event_counts.get("product_view", 0)),
            "searches": int(event_counts.get("search", 0)),
            "cart_adds": cart_adds,
            "checkout_starts": checkout_starts,
            "checkout_completes": checkout_completes,
            "cart_conversion_rate": round(checkout_completes / cart_adds, 4) if cart_adds else 0,
            "checkout_completion_rate": round(checkout_completes / checkout_starts, 4) if checkout_starts else 0,
            "store_conversion_rate": round(checkout_completes / store_views, 4) if store_views else 0,
            "recovered_orders": int(recovered),
        },
    }


def csv_text(rows: list[list[object]]) -> str:
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    for row in rows:
        writer.writerow([("'" + str(value) if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")) else value) for value in row])
    return output.getvalue()


def csv_response(filename: str, rows: list[list[object]]):
    return StreamingResponse(iter(["\ufeff" + csv_text(rows)]), media_type="text/csv; charset=utf-8",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


@app.get("/stores/{slug}/feeds/meta.csv")
def meta_product_feed(slug: str, db: Session = Depends(get_db)):
    store = public_store_or_404(slug, db)
    base = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    currency = store.currency or "USD"
    # Meta and Google reject items without image_link, so photo-less products are left out.
    products = db.scalars(select(Product).options(selectinload(Product.variants))
                          .where(Product.store_id == store.id, Product.published.is_(True), Product.image_key.is_not(None))
                          .order_by(Product.id)).all()
    rows = [["id", "item_group_id", "title", "description", "availability", "condition", "price", "link", "image_link", "brand"]]
    for p in products:
        link, image, description = storefront_url(store, base, p.id), media.public_url(p.image_key), p.description or p.name
        # Same stock rule as checkout: variants carry their own stock, base inventory only counts without variants.
        items = [(f"{p.id}-{v.id}", str(p.id), f"{p.name} - {v.name}", v.inventory, v.price if v.price is not None else p.price) for v in p.variants] \
            or [(str(p.id), "", p.name, p.inventory, p.price)]
        for item_id, group, title, stock, price in items:
            rows.append([item_id, group, title, description, "in stock" if stock > 0 else "out of stock", "new",
                         f"{price:.2f} {currency}", link, image, store.name])
    return Response(content=csv_text(rows), media_type="text/csv; charset=utf-8", headers={"Cache-Control": "public, max-age=300"})


@app.get("/stores/{slug}/exports/products.csv")
def export_products(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    products = db.scalars(select(Product).where(Product.store_id == store.id).order_by(Product.id)).all()
    rows = [["name", "description", "category", "price", "inventory", "published", "image_url", "variants"]]
    rows.extend([[p.name, p.description, p.category, p.price, p.inventory, str(p.published).lower(), p.pending_image_url or "",
                  "; ".join("|".join([v.name, v.sku or "", str(v.price or ""), str(v.inventory)]) for v in p.variants)] for p in products])
    audit(db, store, user, "data.exported", "products_csv", len(products))
    db.commit()
    return csv_response(f"{store.slug}-products.csv", rows)


@app.get("/stores/{slug}/exports/orders.csv")
def export_orders(slug: str, start_date: date | None = None, end_date: date | None = None,
                  user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    if start_date and end_date and start_date > end_date:
        raise HTTPException(422, "start_date must be on or before end_date")
    filters = [Order.store_id == store.id]
    if start_date:
        filters.append(Order.created_at >= datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc))
    if end_date:
        filters.append(Order.created_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
    orders = db.scalars(select(Order).options(joinedload(Order.items)).where(*filters).order_by(Order.created_at.desc())).unique().all()
    rows = [["order_number", "created_at", "status", "payment_method", "payment_status", "courier", "tracking_number", "buyer_name", "buyer_email", "buyer_phone", "delivery_address", "currency", "subtotal", "shipping", "tax", "discount", "total", "advance_due", "items"]]
    rows.extend([[o.order_number, o.created_at.isoformat(), o.status, o.payment_method, o.payment_status, o.courier or "", o.tracking_number or "", o.buyer_name, o.buyer_email, o.buyer_phone,
                  o.delivery_address, o.currency, o.subtotal, o.shipping, o.tax, o.discount, o.total, o.advance_due or 0,
                  "; ".join(f"{i.product_name} x{i.quantity}" for i in o.items)] for o in orders])
    audit(db, store, user, "data.exported", "orders_csv", len(orders))
    db.commit()
    return csv_response(f"{store.slug}-orders.csv", rows)


@app.post("/stores/{slug}/products/import.csv", status_code=201)
async def import_products(slug: str, request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "text/csv":
        raise HTTPException(415, "Upload a text/csv file")
    if request.headers.get("content-length") and int(request.headers["content-length"]) > 1024 * 1024:
        raise HTTPException(413, "CSV file must be smaller than 1 MB")
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > 1024 * 1024:
            raise HTTPException(413, "CSV file must be smaller than 1 MB")
    raw = bytes(chunks)
    try:
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))
        required = {"name", "price", "inventory"}
        if not reader.fieldnames or not required.issubset({name.strip().lower() for name in reader.fieldnames}):
            raise ValueError("CSV must include name, price, and inventory columns")
        rows = list(reader)
    except (UnicodeDecodeError, csv.Error, ValueError) as exc:
        raise HTTPException(422, str(exc) or "Could not read this CSV file") from exc
    if not rows or len(rows) > 500:
        raise HTTPException(422, "Import between 1 and 500 products at a time")
    normalized = []
    pending_images = []
    for number, row in enumerate(rows, start=2):
        row = {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}
        try:
            name = one_line(row.get("name", ""))
            price = Decimal(row.get("price", ""))
            inventory = int(row.get("inventory", ""))
            if len(name) < 2 or len(name) > 120 or price <= 0 or price > Decimal("99999999.99") or inventory < 0 or inventory > 1000000:
                raise ValueError
            published = row.get("published", "true").lower() not in {"false", "0", "no"}
            image_url = (row.get("image_url") or "")[:500]
            product = Product(store_id=store.id, name=name, description=row.get("description", "")[:1000],
                              category=(row.get("category") or "Other")[:80], price=price,
                              inventory=inventory, pending_image_url=image_url or None,
                              published=published)
            variants = []
            for raw_variant in [part.strip() for part in row.get("variants", "").split(";") if part.strip()]:
                parts = [part.strip() for part in raw_variant.split("|")]
                if len(parts) not in {1, 2, 3, 4}:
                    raise ValueError
                variant_name = parts[0]
                sku = parts[1] if len(parts) > 1 and parts[1] else None
                variant_price = Decimal(parts[2]) if len(parts) > 2 and parts[2] else None
                variant_inventory = int(parts[3]) if len(parts) > 3 and parts[3] else 0
                variant = ProductVariantInput(name=variant_name, sku=sku, price=variant_price, inventory=variant_inventory)
                variants.append(variant)
            validate_variant_options(variants)
            for variant in variants:
                product.variants.append(ProductVariant(**variant.model_dump()))
            normalized.append(product)
            if product.pending_image_url:
                pending_images.append({"name": product.name, "image_url": product.pending_image_url})
        except (ValueError, ArithmeticError, ValidationError):
            raise HTTPException(422, f"Invalid product data on CSV row {number}")
    db.add_all(normalized)
    db.flush()
    for product in normalized:
        audit(db, store, user, "product.imported", "product", product.id)
        for stocked in [product, *product.variants]:
            record_stock(db, store.id, stocked, "import", stocked.inventory, user)
    db.commit()
    return {"imported": len(normalized), "pending_images": pending_images}


@app.get("/stores/{slug}/products/missing-images")
def missing_product_images(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    rows = db.scalars(select(Product).where(Product.store_id == store.id, Product.image_key.is_(None)).order_by(Product.created_at.desc())).all()
    return [{"id": product.id, "name": product.name, "pending_image_url": product.pending_image_url} for product in rows]


def storefront_url(store: Store, base: str, product_id: int | None = None) -> str:
    if store.custom_domain and not store.domain_verification_token:
        return f"https://{store.custom_domain}/store.html" + (f"?product={product_id}" if product_id else "")
    return f"{base}/store.html?slug={store.slug}" + (f"&product={product_id}" if product_id else "")


def json_for_script(value) -> str:
    """JSON that cannot close or open markup when embedded inside a <script> element."""
    return json.dumps(value).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


@app.get("/sitemap.xml")
def sitemap(request: Request, db: Session = Depends(get_db)):
    # ponytail: one sitemap capped by the protocol at 50k URLs; switch to a sitemap index paged per store past that.
    rows = db.execute(select(Store.slug, Store.custom_domain, Store.domain_verification_token, Product.id)
                      .outerjoin(Product, (Product.store_id == Store.id) & Product.published.is_(True))
                      .order_by(Store.slug, Product.id)).all()
    base = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    urls = []
    for i, row in enumerate(rows):  # rows are (store, product|None) sorted by slug; the store URL leads each group
        if not i or rows[i - 1].slug != row.slug:
            urls.append(storefront_url(row, base))
        if row.id:
            urls.append(storefront_url(row, base, row.id))
    xml = '<?xml version="1.0" encoding="UTF-8"?>' + '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">' + "".join(
        f"<url><loc>{escape(url)}</loc></url>" for url in urls) + "</urlset>"
    return Response(content=xml, media_type="application/xml", headers={"Cache-Control": "public, max-age=300"})


@app.get("/stores/{slug}/products/{product_id}/share", response_class=HTMLResponse)
def product_share_page(slug: str, product_id: int, request: Request, db: Session = Depends(get_db)):
    """Static preview page for link crawlers (WhatsApp/Facebook run no JS); browsers are redirected to the storefront."""
    product = db.scalar(select(Product).join(Store).where(Store.slug == slug.lower(), Product.id == product_id, Product.published.is_(True)))
    if not product:
        raise HTTPException(404, "Product not found")
    store = product.store
    target = storefront_url(store, os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/"), product.id)
    # Config origin + path only: request.url is http:// behind the proxy and echoes fbclid/utm, splitting OG objects.
    share = os.getenv("API_PUBLIC_URL", "http://127.0.0.1:8000").rstrip("/") + request.url.path  # never the Host header: this page is publicly cached
    image = media.public_url(product.image_key) if product.image_key else None
    variants = product.variants
    in_stock = any(v.inventory > 0 for v in variants) if variants else product.inventory > 0
    # Mirrors the storefront card and the price sort: the lowest price the product can be bought at.
    price = f"{min((v.price if v.price is not None else product.price) for v in variants) if variants else product.price:.2f}"
    description = product.description or f"{product.name} from {store.name}"
    rating_avg, rating_count = db.execute(select(func.avg(Review.rating), func.count(Review.id)).where(
        Review.product_id == product.id, Review.store_id == store.id, Review.status == "approved")).one()
    ld = {"@context": "https://schema.org", "@type": "Product", "name": product.name, "description": description,
          **({"image": [image]} if image else {}), "url": target,
          **({"aggregateRating": {"@type": "AggregateRating", "ratingValue": round(float(rating_avg), 1),
                                  "reviewCount": int(rating_count)}} if rating_count else {}),
          "offers": {"@type": "Offer", "price": price, "priceCurrency": store.currency,
                     "availability": f"https://schema.org/{'InStock' if in_stock else 'OutOfStock'}", "url": target}}
    def e(value):
        return escape(str(value), quote=True)

    title = f"{product.name} · {store.name}"
    summary = description if len(description) <= 200 else description[:200].rsplit(" ", 1)[0].rstrip() + "…"
    image_meta = f'<meta property="og:image" content="{e(image)}"><meta name="twitter:image" content="{e(image)}">' if image else ""
    html = (f'<!doctype html><html><head><meta charset="utf-8"><title>{e(title)}</title>'
            f'<meta name="description" content="{e(summary)}"><meta property="og:type" content="product">'
            f'<meta property="og:title" content="{e(title)}"><meta property="og:description" content="{e(summary)}">'
            f'<meta property="og:url" content="{e(share)}">{image_meta}'
            f'<meta property="product:price:amount" content="{e(price)}"><meta property="product:price:currency" content="{e(store.currency)}">'
            f'<meta name="twitter:card" content="{"summary_large_image" if image else "summary"}"><meta name="twitter:title" content="{e(title)}">'
            f'<link rel="canonical" href="{e(target)}"><script type="application/ld+json">{json_for_script(ld)}</script></head>'
            f'<body><script>location.replace({json_for_script(target)})</script><a href="{e(target)}">View {e(product.name)}</a></body></html>')
    return HTMLResponse(html, headers={"Cache-Control": "public, max-age=300"})


# --- Abuse reporting and the platform-admin console ---

@app.post("/stores/{slug}/reports", status_code=202)
def report_store(slug: str, data: AbuseReportCreate, request: Request, db: Session = Depends(get_db)):
    """Anyone can report a store or product; the report is only ever readable by platform admins."""
    store = public_store_or_404(slug, db)
    record_auth_attempts(db, enforce_auth_limit(db, "report-ip", client_ip(request)))
    product_id = data.product_id if data.product_id and db.scalar(
        select(Product.id).where(Product.id == data.product_id, Product.store_id == store.id)) else None
    db.add(AbuseReport(store_id=store.id, product_id=product_id, reporter_email=data.reporter_email,
                       reason=data.reason, details=data.details))
    db.commit()
    return {"received": True}


def platform_admin_emails() -> set[str]:
    """Operators are named in the environment, so no tenant-side record can hand out this role."""
    return {email.strip().lower() for email in os.getenv("PLATFORM_ADMIN_EMAILS", "").split(",") if email.strip()}


def platform_admin(request: Request, user: User = Depends(current_user), db: Session = Depends(get_db)) -> User:
    """Gate and access log for every /admin route. 404, so the console never advertises itself to tenant users."""
    if not user.email_verified_at or user.email.lower() not in platform_admin_emails():
        raise HTTPException(404, "Not found")
    # Path only, never the query string: /admin/search?q= carries the buyer email the responses deliberately mask,
    # and the audit trail is readable at /admin/audit-logs, so keeping it there would hand the address straight back.
    db.add(AuditLog(store_id=None, actor_user_id=user.id, action="admin.access",
                    resource_type=request.method, resource_id=request.url.path[:80]))
    db.commit()  # logged before the handler runs, so a failed or denied attempt is still on the record
    return user


def admin_audit(db: Session, admin: User, action: str, resource_type: str, resource_id) -> None:
    # store_id stays null: a tenant under investigation must not see platform actions in their own audit view.
    db.add(AuditLog(store_id=None, actor_user_id=admin.id, action=action,
                    resource_type=resource_type, resource_id=str(resource_id)[:80]))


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
    return {"id": store.id, "slug": store.slug, "name": store.name, "owner_email": owner_email,
            "currency": store.currency, "custom_domain": store.custom_domain or "",
            "domain_verified": bool(store.custom_domain and not store.domain_verification_token),
            "suspended": bool(store.suspended_at), "suspension_reason": store.suspension_reason or "",
            "created_at": store.created_at.isoformat()}


def admin_user_row(user: User) -> dict:
    return {"id": user.id, "email": user.email, "email_verified": bool(user.email_verified_at),
            "suspended": bool(user.suspended_at), "suspension_reason": user.suspension_reason or "",
            "created_at": user.created_at.isoformat()}


@app.get("/admin/search")
def admin_search(q: str = Query(min_length=2, max_length=120), admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    like = f"%{q.strip().lower()}%"
    stores = db.execute(select(Store, User.email).join(User, Store.owner_id == User.id)
                        .where(or_(func.lower(Store.slug).like(like), func.lower(Store.name).like(like),
                                   func.lower(User.email).like(like), func.lower(func.coalesce(Store.custom_domain, "")).like(like)))
                        .order_by(Store.id).limit(25)).all()
    users = db.scalars(select(User).where(func.lower(User.email).like(like)).order_by(User.id).limit(25)).all()
    orders = db.execute(select(Order, Store.slug).join(Store, Order.store_id == Store.id)
                        .where(or_(func.lower(Order.order_number).like(like), func.lower(Order.buyer_email).like(like)))
                        .order_by(Order.id.desc()).limit(25)).all()
    return {"stores": [admin_store_row(store, email) for store, email in stores],
            "accounts": [admin_user_row(user) for user in users],
            "orders": [{"order_number": order.order_number, "store_slug": slug, "status": order.status,
                        "payment_status": order.payment_status, "total": float(order.total), "currency": order.currency,
                        "buyer_email": mask_email(order.buyer_email), "created_at": order.created_at.isoformat()}
                       for order, slug in orders]}


@app.get("/admin/stores/{slug}")
def admin_store_detail(slug: str, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))  # suspended stores must stay visible here
    if not store:
        raise HTTPException(404, "Store not found")
    owner = db.get(User, store.owner_id)
    counts = {name: db.scalar(select(func.count()).select_from(model).where(model.store_id == store.id))
              for name, model in (("products", Product), ("orders", Order), ("customers", Customer))}
    counts["open_reports"] = db.scalar(select(func.count()).select_from(AbuseReport).where(
        AbuseReport.store_id == store.id, AbuseReport.status.in_(["open", "reviewing"])))
    return {**admin_store_row(store, owner.email if owner else ""), "owner": admin_user_row(owner) if owner else None,
            "counts": counts,
            "failed_emails": db.scalar(select(func.count()).select_from(EmailOutbox)
                                       .where(EmailOutbox.store_id == store.id, EmailOutbox.status == "failed")),
            "team": [{"email": member.email, "role": member.role} for member in
                     db.scalars(select(StoreMember).where(StoreMember.store_id == store.id).order_by(StoreMember.id))]}


def apply_suspension(db: Session, admin: User, target: Store | User, data: SuspensionUpdate, kind: str, label) -> dict:
    reauthenticate(db, admin, data.password)
    if data.suspended and not data.reason:
        raise HTTPException(422, "Give a reason for the suspension")
    target.suspended_at = utcnow() if data.suspended else None
    target.suspension_reason = data.reason if data.suspended else ""
    admin_audit(db, admin, f"admin.{kind}.{'suspended' if data.suspended else 'reactivated'}", kind, f"{label}|{data.reason}")
    db.commit()
    return {"suspended": bool(target.suspended_at), "reason": target.suspension_reason}


@app.post("/admin/stores/{slug}/suspension")
def admin_suspend_store(slug: str, data: SuspensionUpdate, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))
    if not store:
        raise HTTPException(404, "Store not found")
    return apply_suspension(db, admin, store, data, "store", store.slug)


@app.post("/admin/accounts/{user_id}/suspension")
def admin_suspend_account(user_id: int, data: SuspensionUpdate, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    target = db.get(User, user_id)
    if not target:
        raise HTTPException(404, "Account not found")
    if target.id == admin.id:
        raise HTTPException(422, "You cannot suspend your own account")
    if data.suspended:  # a suspended account must not keep working through an already-issued session token
        db.query(LoginSession).filter(LoginSession.user_id == target.id).delete(synchronize_session=False)
    return apply_suspension(db, admin, target, data, "account", target.email)


@app.get("/admin/reports")
def admin_reports(status: str = "open", limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None,
                  admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    if status not in {"open", "reviewing", "resolved", "dismissed", "all"}:
        raise HTTPException(422, "Unsupported report status")
    stmt = select(AbuseReport, Store.slug).join(Store, AbuseReport.store_id == Store.id)
    if status != "all":
        stmt = stmt.where(AbuseReport.status == status)
    if before_id:
        stmt = stmt.where(AbuseReport.id < before_id)
    rows = db.execute(stmt.order_by(AbuseReport.id.desc()).limit(min(max(limit, 1), PAGE_LIMIT_MAX))).all()
    return [{"id": report.id, "store_slug": slug, "product_id": report.product_id, "reason": report.reason,
             "details": report.details, "reporter_email": mask_email(report.reporter_email), "status": report.status,
             "resolution": report.resolution, "created_at": report.created_at.isoformat(),
             "resolved_at": report.resolved_at.isoformat() if report.resolved_at else None} for report, slug in rows]


@app.patch("/admin/reports/{report_id}")
def admin_resolve_report(report_id: int, data: AbuseReportResolution, admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    report = db.get(AbuseReport, report_id)
    if not report:
        raise HTTPException(404, "Report not found")
    if data.status in {"resolved", "dismissed"} and not data.resolution:
        raise HTTPException(422, "Record what you did before closing a report")
    report.status = data.status
    report.resolution = data.resolution
    report.resolved_by_user_id = admin.id
    report.resolved_at = utcnow() if data.status in {"resolved", "dismissed"} else None
    admin_audit(db, admin, f"admin.report.{data.status}", "abuse_report", report.id)
    db.commit()
    return {"id": report.id, "status": report.status, "resolution": report.resolution}


@app.get("/admin/diagnostics")
def admin_diagnostics(admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    """Support view of what is silently broken across tenants: undelivered mail, stuck jobs, unverified domains."""
    stuck_since = utcnow() - timedelta(hours=1)
    failed = db.execute(select(EmailOutbox, Store.slug).outerjoin(Store, EmailOutbox.store_id == Store.id)
                        .where(EmailOutbox.status == "failed").order_by(EmailOutbox.id.desc()).limit(25)).all()
    pending_domains = db.scalars(select(Store).where(Store.custom_domain.is_not(None),
                                                     Store.domain_verification_token.is_not(None)).order_by(Store.id).limit(50)).all()
    return {
        "email_failed": db.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "failed")),
        "email_stuck_pending": db.scalar(select(func.count()).select_from(EmailOutbox).where(
            EmailOutbox.status == "pending", EmailOutbox.next_attempt_at < stuck_since)),
        "open_reports": db.scalar(select(func.count()).select_from(AbuseReport).where(AbuseReport.status.in_(["open", "reviewing"]))),
        "suspended_stores": db.scalar(select(func.count()).select_from(Store).where(Store.suspended_at.is_not(None))),
        "suspended_accounts": db.scalar(select(func.count()).select_from(User).where(User.suspended_at.is_not(None))),
        "unverified_domains": [{"slug": store.slug, "custom_domain": store.custom_domain} for store in pending_domains],
        "recent_failures": [{"id": row.id, "store_slug": slug or "", "subject": row.subject, "attempts": row.attempts,
                             "last_error": row.last_error or "", "recipient": mask_email(row.recipient),
                             "created_at": row.created_at.isoformat()} for row, slug in failed],
    }


@app.get("/admin/audit-logs")
def admin_audit_logs(limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None,
                     admin: User = Depends(platform_admin), db: Session = Depends(get_db)):
    stmt = select(AuditLog, User.email).outerjoin(User, AuditLog.actor_user_id == User.id).where(AuditLog.store_id.is_(None))
    if before_id:
        stmt = stmt.where(AuditLog.id < before_id)
    rows = db.execute(stmt.order_by(AuditLog.id.desc()).limit(min(max(limit, 1), PAGE_LIMIT_MAX))).all()
    return [{"id": row.id, "actor_email": email or "", "action": row.action, "resource_type": row.resource_type,
             "resource_id": row.resource_id, "created_at": row.created_at.isoformat()} for row, email in rows]
