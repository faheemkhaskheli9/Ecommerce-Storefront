"""Routes for the returns area, moved verbatim from main.py (issue #57)."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from database import get_db
from models import Notification, Order, ReturnRequest, User
from schemas import ReturnRequestCreate, ReturnResolution
import main
from main import (
    PAGE_LIMIT_DEFAULT,
    REFUND_TRANSITIONS,
    RETURN_REASONS,
    audit,
    current_user,
    find_customer_order,
    keyset_page,
    owner_store,
    queue_email,
    record_order_lookup_attempt,
    restock_order_items,
    return_payload,
    return_window_close,
    utcnow,
)

router = APIRouter()


@router.post("/stores/{slug}/orders/{order_number}/return", status_code=201)
def request_order_return(slug: str, order_number: str, data: ReturnRequestCreate, request: Request, db: Session = Depends(get_db)):
    """Let the buyer ask to return a completed order inside the shop's published window. Orders the shop has not
    shipped yet are cancelled instead, and nothing is restocked or refunded until the shop approves the request."""
    store = main.public_store_or_404(slug, db)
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
    db.add(
        Notification(
            store_id=store.id,
            order_id=order.id,
            kind="order_return",
            title=f"Return requested for order #{order.order_number}",
            body=f"Reason: {RETURN_REASONS[data.reason]}" + (f"\n{data.notes}" if data.notes else ""),
            is_read=False,
        )
    )
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "A return request for this order is already on file.")
    queue_email(
        db,
        f"return:{row.id}:requested",
        order.buyer_email,
        f"Return request for order {order.order_number}",
        f"Hello {order.buyer_name},\n\n{store.name} has your return request for order {order.order_number} "
        f"({RETURN_REASONS[data.reason]}). The shop will review it and email you its decision.",
        store.id,
    )
    db.commit()
    return return_payload(row, order)


@router.get("/stores/{slug}/returns")
def merchant_returns(
    slug: str,
    status: str = "requested",
    limit: int = PAGE_LIMIT_DEFAULT,
    before_id: int | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    store = owner_store(slug, user, db, "manage_orders")
    if status not in {"requested", "approved", "rejected", "all"}:
        raise HTTPException(422, "Unsupported return status")
    stmt = select(ReturnRequest).options(joinedload(ReturnRequest.order)).where(ReturnRequest.store_id == store.id)
    if status != "all":
        stmt = stmt.where(ReturnRequest.status == status)
    rows, next_id = keyset_page(db, stmt, ReturnRequest.id, limit, before_id)
    return {"items": [return_payload(row, row.order) for row in rows], "next_before_id": next_id}


@router.patch("/stores/{slug}/returns/{return_id}")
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
        db.add(
            Notification(
                store_id=store.id,
                order_id=order.id,
                kind="order_return",
                title=f"Return for order #{order.order_number} is {row.status}",
                body=f"{state}." + (f"\n{row.resolution}" if row.resolution else ""),
                is_read=False,
            )
        )
        queue_email(
            db,
            f"return:{row.id}:{row.status}:{row.refund_status}",
            order.buyer_email,
            f"Return update for order {order.order_number}",
            f"Hello {order.buyer_name},\n\nYour return request for order {order.order_number} at {store.name} is now {state}."
            + (f"\n\n{row.resolution}" if row.resolution else ""),
            store.id,
        )
    db.commit()
    return return_payload(row, order)
