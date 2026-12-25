"""Routes for the messaging area, moved verbatim from main.py (issue #57)."""

import json
import re
import secrets
from datetime import timedelta
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from database import get_db
from models import CallSignal, Conversation, Message, Notification, User
from schemas import ConversationStart, MediaUploadRequest, MessageCreate
import media
import uuid
import main
from main import conversation_access, current_user, find_customer_order, owner_store, record_order_lookup_attempt, token_digest, utcnow

router = APIRouter()
RING_WINDOW = timedelta(minutes=3)  # an unanswered offer older than this is a missed call
NOT_ICE = CallSignal.payload.not_like('%"type":"ice"%')  # network candidates come in bulk and would push offers out of the row limit


def notify_new_message(db: Session, conversation: Conversation) -> None:
    """Tells the merchant about a customer message; call before adding it. One alert per unread burst, not per message."""
    if not db.scalar(select(Message.id).where(Message.conversation_id == conversation.id, Message.sender == "customer", Message.is_read.is_(False)).limit(1)):
        db.add(Notification(store_id=conversation.store_id, kind="customer_message", title="New message", body=f"{conversation.customer_name} sent a message."))


@router.post("/stores/{slug}/conversations", status_code=201)
def start_conversation(slug: str, data: ConversationStart, request: Request, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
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
        conversation = Conversation(
            store_id=store.id, order_id=order.id, customer_name=order.buyer_name, customer_email=order.buyer_email, customer_token_hash=token_digest(raw_token)
        )
        db.add(conversation)
        db.flush()
    notify_new_message(db, conversation)
    message = Message(conversation_id=conversation.id, sender="customer", body=data.message.strip())
    conversation.updated_at = utcnow()
    db.add(message)
    db.commit()
    return {"conversation_id": conversation.id, "access_token": raw_token, "message": "Save this private token to continue the conversation on this device."}


def pending_calls(rows, actor: str) -> list[dict]:
    """Calls ringing for actor in one conversation's recent signals (newest first): offered, not answered or hung up."""
    signals = {}
    for row in rows:
        signals.setdefault(row.call_id, []).append((row, json.loads(row.payload)))
    calls = []
    for call_id, entries in signals.items():
        offer = next(((row, payload) for row, payload in entries if payload.get("type") == "offer" and row.sender != actor), None)
        if offer and not any(
            row.id > offer[0].id and (payload.get("type") == "bye" or (payload.get("type") == "answer" and row.sender == actor)) for row, payload in entries
        ):
            calls.append(
                {
                    "call_id": call_id,
                    "sender": offer[0].sender,
                    "media": offer[1].get("media", "video"),
                    "description": offer[1].get("description"),
                    "created_at": offer[0].created_at.isoformat(),
                }
            )
    return calls


@router.get("/stores/{slug}/conversations")
def merchant_conversations(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    # The dashboard polls this, so it stays at a fixed number of queries however many chats there are.
    store = owner_store(slug, user, db, "manage_messages")
    rows = db.scalars(
        select(Conversation).where(Conversation.store_id == store.id).order_by(Conversation.updated_at.desc(), Conversation.id.desc()).limit(100)
    ).all()
    ids = [row.id for row in rows]
    newest = select(func.max(Message.id)).where(Message.conversation_id.in_(ids)).group_by(Message.conversation_id)
    last = dict(db.execute(select(Message.conversation_id, Message.body).where(Message.id.in_(newest))).tuples().all()) if ids else {}
    unread = (
        dict(
            db.execute(
                select(Message.conversation_id, func.count(Message.id))
                .where(Message.conversation_id.in_(ids), Message.sender == "customer", Message.is_read.is_(False))
                .group_by(Message.conversation_id)
            )
            .tuples()
            .all()
        )
        if ids
        else {}
    )
    signals = {}
    if ids:
        for signal in db.scalars(
            select(CallSignal)
            .where(CallSignal.conversation_id.in_(ids), CallSignal.created_at >= utcnow() - RING_WINDOW, NOT_ICE)
            .order_by(CallSignal.id.desc())
            .limit(1000)
        ):
            signals.setdefault(signal.conversation_id, []).append(signal)
    result = []
    for row in rows:
        call = next(iter(pending_calls(signals.get(row.id, []), "merchant")), None)
        result.append(
            {
                "id": row.id,
                "customer_name": row.customer_name,
                "customer_email": row.customer_email,
                "order_id": row.order_id,
                "last_message": last.get(row.id, ""),
                "updated_at": row.updated_at.isoformat(),
                "unread_count": int(unread.get(row.id, 0)),
                "incoming_call": {"call_id": call["call_id"], "media": call["media"]} if call else None,
            }
        )
    return result


@router.get("/stores/{slug}/conversations/{conversation_id}/messages")
def list_conversation_messages(
    slug: str,
    conversation_id: int,
    authorization: str | None = Header(default=None),
    x_conversation_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    conversation, actor, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    rows = db.scalars(
        select(Message).where(Message.conversation_id == conversation.id).order_by(Message.created_at.desc(), Message.id.desc()).limit(500)
    ).all()[::-1]
    if actor == "merchant":
        db.query(Message).filter(Message.conversation_id == conversation.id, Message.sender == "customer", Message.is_read.is_(False)).update(
            {Message.is_read: True}
        )
        db.commit()
    return [
        {
            "id": row.id,
            "sender": row.sender,
            "body": row.body,
            "attachment_url": media.public_url(row.attachment_key) if row.attachment_key else None,
            "attachment_name": row.attachment_name,
            "attachment_type": row.attachment_type,
            "created_at": row.created_at.isoformat(),
            "is_read": row.is_read,
        }
        for row in rows
    ]


@router.post("/stores/{slug}/conversations/{conversation_id}/attachments/upload-url")
def conversation_attachment_upload_url(
    slug: str,
    conversation_id: int,
    data: MediaUploadRequest,
    authorization: str | None = Header(default=None),
    x_conversation_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    conversation, _, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    extension = media.CONTENT_TYPES[data.content_type]
    key = f"messages/{conversation.store_id}/{uuid.uuid4().hex}.{extension}"
    return {"key": key, **media.create_upload(key, data.content_type, data.size)}


@router.post("/stores/{slug}/conversations/{conversation_id}/messages", status_code=201)
def send_conversation_message(
    slug: str,
    conversation_id: int,
    data: MessageCreate,
    authorization: str | None = Header(default=None),
    x_conversation_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    conversation, actor, user = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    cutoff = utcnow() - timedelta(minutes=1)
    recent_count = (
        db.scalar(select(func.count(Message.id)).where(Message.conversation_id == conversation.id, Message.sender == actor, Message.created_at >= cutoff)) or 0
    )
    if recent_count >= 20:
        raise HTTPException(429, "Too many messages. Try again in one minute.", headers={"Retry-After": "60"})
    if data.attachment_key and (
        not media.valid_key_for_store(data.attachment_key, conversation.store_id)
        or not data.attachment_key.startswith("messages/")
        or not media.object_exists(data.attachment_key)
    ):
        raise HTTPException(422, "Upload a valid message attachment first")
    if actor == "customer":
        notify_new_message(db, conversation)
    message = Message(
        conversation_id=conversation.id,
        sender=actor,
        body=data.body.strip(),
        attachment_key=data.attachment_key,
        attachment_name=data.attachment_name,
        attachment_type=data.attachment_type,
    )
    conversation.updated_at = utcnow()
    db.add(message)
    db.commit()
    return {
        "id": message.id,
        "sender": actor,
        "body": message.body,
        "attachment_url": media.public_url(message.attachment_key) if message.attachment_key else None,
        "attachment_name": message.attachment_name,
        "attachment_type": message.attachment_type,
        "created_at": message.created_at.isoformat(),
    }


@router.post("/stores/{slug}/conversations/{conversation_id}/calls/{call_id}/signals", status_code=201)
async def post_call_signal(
    slug: str,
    conversation_id: int,
    call_id: str,
    request: Request,
    authorization: str | None = Header(default=None),
    x_conversation_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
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
    if not isinstance(payload, dict) or payload.get("type") not in {
        "offer",
        "answer",
        "ice",
        "bye",
        "recording_request",
        "recording_accept",
        "recording_decline",
        "recording_started",
        "recording_stopped",
    }:
        raise HTTPException(422, "Unsupported call signal type")
    encoded = json.dumps(payload, separators=(",", ":"))
    if len(encoded) > 12000 or not re.fullmatch(r"[A-Za-z0-9-]{8,36}", call_id):
        raise HTTPException(413, "Call signal is invalid or too large")
    cutoff = utcnow() - timedelta(minutes=1)
    sent_count = (
        db.scalar(
            select(func.count(CallSignal.id)).where(CallSignal.conversation_id == conversation.id, CallSignal.sender == actor, CallSignal.created_at >= cutoff)
        )
        or 0
    )
    if sent_count >= 60:
        raise HTTPException(429, "Too many call signals. Try again in one minute.", headers={"Retry-After": "60"})
    db.query(CallSignal).filter(CallSignal.created_at < utcnow() - timedelta(hours=2)).delete(synchronize_session=False)
    db.add(CallSignal(conversation_id=conversation.id, call_id=call_id, sender=actor, payload=encoded))
    if payload["type"] == "offer":
        conversation.updated_at = utcnow()  # a ringing chat must be in the merchant's list, which is newest first and capped
    db.commit()
    return {"accepted": True}


@router.get("/stores/{slug}/conversations/{conversation_id}/calls")
def recent_conversation_calls(
    slug: str,
    conversation_id: int,
    authorization: str | None = Header(default=None),
    x_conversation_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    conversation, actor, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    rows = db.scalars(
        select(CallSignal)
        .where(CallSignal.conversation_id == conversation.id, CallSignal.created_at >= utcnow() - RING_WINDOW, NOT_ICE)
        .order_by(CallSignal.id.desc())
        .limit(100)
    ).all()
    return pending_calls(rows, actor)


@router.get("/stores/{slug}/conversations/{conversation_id}/calls/{call_id}/signals")
def get_call_signals(
    slug: str,
    conversation_id: int,
    call_id: str,
    after_id: int = 0,
    authorization: str | None = Header(default=None),
    x_conversation_token: str | None = Header(default=None),
    db: Session = Depends(get_db),
):
    conversation, actor, _ = conversation_access(slug, conversation_id, authorization, x_conversation_token, db)
    cutoff = utcnow() - timedelta(hours=2)
    db.query(CallSignal).filter(CallSignal.created_at < cutoff).delete(synchronize_session=False)
    rows = db.scalars(
        select(CallSignal)
        .where(CallSignal.conversation_id == conversation.id, CallSignal.call_id == call_id, CallSignal.sender != actor, CallSignal.id > after_id)
        .order_by(CallSignal.id)
        .limit(100)
    ).all()
    db.commit()
    return [{"id": row.id, "payload": json.loads(row.payload)} for row in rows]
