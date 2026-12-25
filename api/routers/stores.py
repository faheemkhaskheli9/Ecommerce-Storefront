"""Routes for the stores area, moved verbatim from main.py (issue #57)."""

import hmac
import json
import urllib.parse
import urllib.request
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session
from database import get_db
from models import AbandonedCart, AuditLog, Conversation, EmailOutbox, Message, Notification, Product, ProductVariant, Store, StoreMember, StorefrontEvent, User
from schemas import CommerceSettingsUpdate, DomainClaim, StoreCreate, StoreDesignUpdate, StoreMemberCreate, StoreUpdate
import main
from main import (
    SLUG_RESERVED,
    advance_payments_enabled,
    apply_retention,
    audit,
    csv_response,
    current_user,
    owner_store,
    queue_email,
    retention_filters,
    store_payload,
    utcnow,
)

router = APIRouter()


@router.get("/stores")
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


@router.post("/stores", status_code=201)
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


@router.get("/stores/{slug}")
def public_store(slug: str, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    result = store_payload(store)
    result.pop("cod_risk_threshold", None)
    result.pop("low_stock_threshold", None)
    result.pop("unconfirmed_cancel_hours", None)
    # Bank details reach buyers only through their own order receipt, never the public catalogue.
    for key in ("advance_mode", "advance_value", "advance_min_order_total", "advance_payment_instructions", "advance_payments_enabled"):
        result.pop(key, None)
    # Products are paged through /stores/{slug}/catalog; only the filter options ride along here.
    # Sorted here, not in SQL: ORDER BY follows the database collation, so SQLite and PostgreSQL disagree on case.
    result["categories"] = sorted(
        db.scalars(select(Product.category).distinct().where(Product.store_id == store.id, Product.published.is_(True), Product.category != "")),
        key=str.casefold,
    )
    result["options"] = sorted(
        db.scalars(select(ProductVariant.name).distinct().join(Product).where(Product.store_id == store.id, Product.published.is_(True))), key=str.casefold
    )
    result["price_range"] = [
        str(value)
        for value in db.execute(select(func.min(Product.price), func.max(Product.price)).where(Product.store_id == store.id, Product.published.is_(True))).one()
        if value is not None
    ]
    return result


@router.patch("/stores/{slug}/design")
def update_store_design(slug: str, data: StoreDesignUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    store.template = data.template
    store.palette = data.palette
    audit(db, store, user, "store.design_updated", "store", store.id)
    db.commit()
    db.refresh(store)
    return store_payload(store)


@router.patch("/stores/{slug}")
def update_store(slug: str, data: StoreUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    store.name = data.name.strip()
    store.description = data.description.strip()
    audit(db, store, user, "store.profile_updated", "store", store.id)
    db.commit()
    db.refresh(store)
    return store_payload(store)


@router.patch("/stores/{slug}/settings")
def update_store_settings(slug: str, data: CommerceSettingsUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    if data.slug is not None:
        if data.slug in SLUG_RESERVED:
            raise HTTPException(422, "Choose another store URL")
        if db.scalar(select(Store.id).where(Store.slug == data.slug, Store.id != store.id)):
            raise HTTPException(409, "That store URL is already taken")
    if data.advance_mode not in (None, "off") and not advance_payments_enabled():
        raise HTTPException(422, "Advance payments are not available yet")
    # Validate against the merged config so a partial update cannot leave advance payments on without a way to pay.
    mode = data.advance_mode if data.advance_mode is not None else (store.advance_mode or "off")
    value = data.advance_value if data.advance_value is not None else Decimal(store.advance_value or 0)
    instructions = data.advance_payment_instructions if data.advance_payment_instructions is not None else (store.advance_payment_instructions or "")
    if mode != "off" and (not instructions.strip() or value <= 0):
        raise HTTPException(422, "Add payment instructions and an advance amount")
    if mode == "percent" and value > 100:
        raise HTTPException(422, "An advance percentage cannot exceed 100")
    # Flagged numbers pay the store's advance; with no advance to ask for, the setting would do nothing.
    # ponytail: the "require online payment" half of PRD 7.19 lands with payments in M2.
    if (data.cod_risk_threshold if data.cod_risk_threshold is not None else store.cod_risk_threshold or 0) > 0 and mode == "off":
        raise HTTPException(422, "Turn on advance payment before asking flagged numbers for one")
    instructions_changed = data.advance_payment_instructions is not None and data.advance_payment_instructions.strip() != (
        store.advance_payment_instructions or ""
    )
    if data.cart_reminders_enabled is False and store.cart_reminders_enabled:
        # The saved bags hold emails collected only for the reminder, so they go with it. Bags first: on PostgreSQL that
        # waits for a running sweep, so the pending-mail delete then also sees any reminder it just queued.
        db.execute(delete(AbandonedCart).where(AbandonedCart.store_id == store.id))
        db.execute(delete(EmailOutbox).where(EmailOutbox.store_id == store.id, EmailOutbox.event_key.like("cart-reminder:%"), EmailOutbox.status == "pending"))
    for key, value in data.model_dump(exclude_unset=True).items():
        if value is None:
            continue
        setattr(store, key, value.strip() if isinstance(value, str) else value)
    audit(db, store, user, "store.settings_updated", "store", store.id)
    if instructions_changed:
        # A hijacked session could redirect buyers' advances to another account; tell the owner out of band.
        audit(db, store, user, "store.payment_instructions_changed", "store", store.id)
        owner_email = db.scalar(select(User.email).where(User.id == store.owner_id))
        queue_email(
            db,
            f"store:{store.id}:payment-instructions:{secrets.token_hex(8)}",
            owner_email or "",
            f"Payment instructions changed at {store.name}",
            f"Your shop's payment instructions were changed by {user.email} at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC. If this wasn't you, reset your password.",
            store.id,
        )
    db.commit()
    db.refresh(store)
    return store_payload(store)


@router.post("/stores/{slug}/domain")
def claim_custom_domain(slug: str, data: DomainClaim, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    domain = data.domain.strip().lower().rstrip(".")
    if len(domain) > 253 or "." not in domain or not re.fullmatch(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}", domain):
        raise HTTPException(422, "Enter a valid custom domain, such as shop.example.com")
    if store.custom_domain == domain and not store.domain_verification_token:
        return {"domain": domain, "verified": True}  # claiming it again must not take a live domain offline
    other = db.scalar(select(Store).where(Store.custom_domain == domain, Store.id != store.id))
    if other and not other.domain_verification_token:
        raise HTTPException(409, "That domain is already connected to another store")
    if other:  # an unproven claim must not lock out the domain's real owner
        other.custom_domain = other.domain_verification_token = None
        audit(db, other, None, "store.domain_claim_released", "domain", domain)
        db.flush()  # clears the unique value before this store takes it
    store.custom_domain = domain
    store.domain_verification_token = secrets.token_urlsafe(24)
    audit(db, store, user, "store.domain_claimed", "domain", domain)
    db.commit()
    return {
        "domain": domain,
        "txt_record": "_marketday-challenge",
        "verification_token": store.domain_verification_token,
        "instructions": f"Add a TXT record named _marketday-challenge.{domain} with the supplied token, then verify it here.",
    }


@router.post("/stores/{slug}/domain/verify")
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


@router.delete("/stores/{slug}/domain", status_code=204)
def remove_custom_domain(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    store.custom_domain = None
    store.domain_verification_token = None
    audit(db, store, user, "store.domain_removed", "store", store.id)
    db.commit()
    return Response(status_code=204)


@router.get("/stores/{slug}/team")
def list_store_team(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_team")
    rows = db.scalars(select(StoreMember).where(StoreMember.store_id == store.id).order_by(StoreMember.created_at)).all()
    verified = set(db.scalars(select(User.id).where(User.id.in_([row.user_id for row in rows if row.user_id]), User.email_verified_at.is_not(None))))
    return [{"id": row.id, "email": row.email, "role": row.role, "active": row.user_id in verified, "created_at": row.created_at.isoformat()} for row in rows]


@router.post("/stores/{slug}/team", status_code=201)
def add_store_member(slug: str, data: StoreMemberCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_team")
    if data.email == user.email:
        raise HTTPException(422, "You already own this store")
    existing_user = db.scalar(select(User).where(User.email == data.email))
    member = db.scalar(select(StoreMember).where(StoreMember.store_id == store.id, StoreMember.email == data.email))
    notify = not member or member.role != data.role
    if member:
        member.role = data.role
        member.user_id = existing_user.id if existing_user else None
    else:
        member = StoreMember(store_id=store.id, email=data.email, role=data.role, user_id=existing_user.id if existing_user else None)
        db.add(member)
    audit(db, store, user, "team.member_upserted", "member", data.email)
    if notify:
        queue_email(
            db,
            f"team:{store.id}:{secrets.token_hex(8)}",
            data.email,
            f"You were added to {store.name}",
            f"You were invited to help manage {store.name} on Marketday as {data.role}. Sign in or create an account with this email address and verify it to get access.",
            store.id,
        )
    db.commit()
    db.refresh(member)
    return {"id": member.id, "email": member.email, "role": member.role, "active": bool(existing_user and existing_user.email_verified_at)}


@router.delete("/stores/{slug}/team/{member_id}", status_code=204)
def remove_store_member(slug: str, member_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_team")
    member = db.scalar(select(StoreMember).where(StoreMember.id == member_id, StoreMember.store_id == store.id))
    if not member:
        raise HTTPException(404, "Team member not found")
    audit(db, store, user, "team.member_removed", "member", member.email)
    db.delete(member)
    db.commit()
    return Response(status_code=204)


@router.get("/domains/resolve")
def resolve_custom_domain(host: str, db: Session = Depends(get_db)):
    normalized = host.strip().lower().split(":", 1)[0].rstrip(".")
    store = db.scalar(select(Store).where(Store.custom_domain == normalized, Store.domain_verification_token.is_(None)))
    if not store:
        raise HTTPException(404, "No verified store is connected to this domain")
    return {"slug": store.slug}


@router.get("/stores/{slug}/notifications")
def merchant_notifications(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    rows = db.scalars(select(Notification).where(Notification.store_id == store.id).order_by(Notification.created_at.desc()).limit(50)).all()
    return [
        {"id": row.id, "kind": row.kind, "title": row.title, "body": row.body, "is_read": row.is_read, "created_at": row.created_at.isoformat()} for row in rows
    ]


@router.patch("/stores/{slug}/notifications/read")
def mark_notifications_read(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    db.query(Notification).filter(Notification.store_id == store.id, Notification.is_read.is_(False)).update({Notification.is_read: True})
    db.commit()
    return {"marked_read": True}


@router.get("/stores/{slug}/audit-logs")
def merchant_audit_logs(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    rows = db.scalars(select(AuditLog).where(AuditLog.store_id == store.id).order_by(AuditLog.created_at.desc()).limit(200)).all()
    return [
        {"action": row.action, "resource_type": row.resource_type, "resource_id": row.resource_id, "created_at": row.created_at.isoformat()} for row in rows
    ]


@router.post("/stores/{slug}/retention/apply")
def apply_retention_policy(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    deleted = apply_retention(db, store, utcnow())
    if store.retention_days:
        audit(db, store, user, "retention.applied", "store", store.id)
    db.commit()
    return {
        "deleted_messages": deleted["messages"],
        "deleted_conversations": deleted["conversations"],
        "deleted_audit_logs": deleted["audit_logs"],
        "deleted_events": deleted["storefront_events"],
        "retention_days": store.retention_days or 0,
    }


@router.get("/stores/{slug}/retention/preview.csv")
def retention_preview(
    slug: str, retention_days: int | None = Query(default=None, ge=1, le=3650), user: User = Depends(current_user), db: Session = Depends(get_db)
):
    """What the retention policy deletes over the next day. `retention_days` previews a period that is not saved yet."""
    store = owner_store(slug, user, db, "view_operations")
    days = retention_days or store.retention_days
    rows: list[list[object]] = [["type", "created_at", "reference", "detail", "count"]]
    if days:
        # The worker runs daily at no fixed hour, so the file looks a day ahead: whenever the next run comes, every row
        # it deletes is in here. Later runs delete later rows, so an archive needs a fresh download.
        (_, messages), (_, conversations), (_, audits), (_, events) = retention_filters(store, utcnow() + timedelta(days=1) - timedelta(days=days))
        # ponytail: built in memory like the other exports; stream it if a store's message history outgrows that.
        for message, customer in db.execute(select(Message, Conversation.customer_name).join(Conversation).where(*messages).order_by(Message.created_at)):
            rows.append(
                [
                    "message",
                    message.created_at.isoformat(),
                    f"conversation {message.conversation_id} ({customer})",
                    f"{message.sender}: {message.body}" + (f" [attachment: {message.attachment_name}]" if message.attachment_name else ""),
                    1,
                ]
            )
        for chat in db.scalars(select(Conversation).where(*conversations).order_by(Conversation.created_at)):
            rows.append(
                [
                    "conversation",
                    chat.created_at.isoformat(),
                    f"conversation {chat.id} (order {chat.order_id})",
                    f"{chat.customer_name} <{chat.customer_email}>",
                    1,
                ]
            )
        for row in db.scalars(select(AuditLog).where(*audits).order_by(AuditLog.created_at)):
            rows.append(["audit_log", row.created_at.isoformat(), f"{row.resource_type} {row.resource_id}", row.action, 1])
        # Anonymous steps are counted per day, not listed: a busy shop has tens of thousands and no row says anything alone.
        day = func.date(StorefrontEvent.created_at)
        for date, event_type, count in db.execute(
            select(day, StorefrontEvent.event_type, func.count())
            .where(*events)
            .group_by(day, StorefrontEvent.event_type)
            .order_by(day, StorefrontEvent.event_type)
        ):
            rows.append(["storefront_events", str(date), "", event_type, count])
    audit(db, store, user, "data.exported", "retention_preview_csv", len(rows) - 1)
    db.commit()
    return csv_response(f"{store.slug}-retention-preview.csv", [rows])


@router.get("/stores/{slug}/email-outbox")
def store_email_outbox(slug: str, status: str = "failed", user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    if status not in {"pending", "failed", "sent", "all"}:
        raise HTTPException(422, "Unsupported email status")
    filters = [EmailOutbox.store_id == store.id]
    if status != "all":
        filters.append(EmailOutbox.status == status)
    rows = db.scalars(select(EmailOutbox).where(*filters).order_by(EmailOutbox.created_at.desc()).limit(100)).all()
    return [
        {
            "id": row.id,
            "event_key": row.event_key,
            "recipient": row.recipient,
            "subject": row.subject,
            "status": row.status,
            "attempts": row.attempts,
            "last_error": row.last_error,
            "next_attempt_at": row.next_attempt_at.isoformat(),
            "created_at": row.created_at.isoformat(),
        }
        for row in rows
    ]


@router.post("/stores/{slug}/email-outbox/{email_id}/retry")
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
