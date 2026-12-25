"""Routes for the orders area, moved verbatim from main.py (issue #57)."""

import hashlib
import json
import os
import secrets
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, joinedload, selectinload
from database import get_db
from email_worker import cart_reminder_key, email_hash
from models import (
    AbandonedCart,
    EmailOutbox,
    Notification,
    Order,
    OrderHistoryToken,
    OrderItem,
    Product,
    ProductVariant,
    ReturnRequest,
    ShippingMethod,
    Store,
    User,
)
from schemas import ADDRESS_FIELDS, OrderCancelRequest, OrderCreate, OrderHistoryExchange, OrderHistoryRequest, strip_controls
import main
from routers.promotions import CodeRejected, price_code, redeem
from routers.shipping import match_zone, method_fee, store_has_shipping
from main import (
    PAGE_LIMIT_DEFAULT,
    PAYMENT_CORRECTIONS,
    PAYMENT_TRANSITIONS,
    ROLE_PERMISSIONS,
    advance_due_for,
    alert_low_stock,
    audit,
    buyer_order_history,
    cod_risk_counts,
    csv_response,
    current_user,
    find_customer_order,
    ip_bucket,
    keyset_page,
    logger,
    order_receipt,
    owner_store,
    queue_email,
    record_auth_attempts,
    record_order_lookup_attempt,
    record_stock,
    return_payload,
    return_window_close,
    review_display_name,
    stock_threshold,
    store_role,
    suspension_message,
    token_digest,
    utcnow,
    whatsapp_link,
)

router = APIRouter()


def order_fingerprint(data: OrderCreate) -> str:
    """Digest of what the buyer asked for, so one idempotency key cannot stand for two different orders."""
    quantities = {}
    for line in data.items:
        key = (line.product_id, line.variant_id or 0)
        quantities[key] = quantities.get(key, 0) + line.quantity
    request = data.model_dump(mode="json", exclude_none=True, exclude={"items", "idempotency_key", "cart_token"})
    request["items"] = sorted([*key, quantity] for key, quantity in quantities.items())
    return hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()


@router.post("/stores/{slug}/orders", status_code=201)
def place_order(slug: str, data: OrderCreate, request: Request, db: Session = Depends(get_db)):
    # key_share: other requests that hold a product lock must still be able to insert rows pointing at this store
    store = db.scalar(select(Store).where(Store.slug == slug.lower()).with_for_update(key_share=True))
    if not store:
        raise HTTPException(404, "This store could not be found")
    if store.suspended_at:  # row is locked here, so this cannot use public_store_or_404
        raise HTTPException(403, suspension_message("This store is suspended", store.suspension_reason))
    fingerprint = order_fingerprint(data) if data.idempotency_key else None
    if data.idempotency_key:
        previous = db.scalar(select(Order).where(Order.store_id == store.id, Order.idempotency_key == data.idempotency_key))
        if previous:
            # orders placed before fingerprints were stored have none, and keep replaying
            if previous.idempotency_fingerprint and previous.idempotency_fingerprint != fingerprint:
                raise HTTPException(
                    409,
                    {
                        "code": "order_key_reused",
                        "order_number": previous.order_number,
                        "message": f"Your earlier order #{previous.order_number} was already received, and these details are different.",
                    },
                )
            return order_receipt(previous, "This order was already received.")
    # after the replay return, so retries of a placed order are never blocked or counted
    # no store-wide ceiling: a fixed one lets a few IPs (or a flash sale) lock every shopper out of a store
    ip, busy = ip_bucket(main.client_ip(request)), "Too many orders from this connection. Try again later."
    keys = [main.enforce_auth_limit(db, "order-ip", ip, busy)]
    # only discount codes are secret; stock and product errors reveal nothing public, so they cost no budget
    fail_key = (
        main.enforce_auth_limit(db, "discount-fail-ip", ip, "Too many discount code attempts. Remove the code or try again later.")
        if data.discount_code
        else None
    )
    quantities = {}
    for line in data.items:
        key = (line.product_id, line.variant_id)
        quantities[key] = quantities.get(key, 0) + line.quantity
    product_ids = {product_id for product_id, _ in quantities}
    products = db.scalars(
        select(Product)
        .where(Product.store_id == store.id, Product.id.in_(product_ids), Product.published.is_(True))
        .order_by(Product.id)
        .with_for_update()  # one lock order everywhere, so two bags sharing products cannot deadlock
    ).all()
    by_id = {product.id: product for product in products}
    if len(by_id) != len(product_ids):
        raise HTTPException(422, "One or more products are unavailable")
    variant_ids = {variant_id for _, variant_id in quantities if variant_id is not None}
    variants = db.scalars(select(ProductVariant).where(ProductVariant.product_id.in_(product_ids)).order_by(ProductVariant.id).with_for_update()).all()
    by_variant = {variant.id: variant for variant in variants if variant.id in variant_ids}
    variants_by_product = {}
    for variant in variants:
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
        price = variant.price if variant and variant.price is not None else product.price
        if stock < quantity:
            label = f"{product.name} ({variant.name})" if variant else product.name
            raise HTTPException(409, f"Not enough stock for {label}")
        line_prices[(product_id, variant_id)] = price
    subtotal = sum(
        (Decimal(line_prices[key]) * quantity for key, quantity in quantities.items()),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    snapshot, pickup = {}, False
    if store_has_shipping(db, store.id):
        method = db.get(ShippingMethod, data.shipping_method_id) if data.shipping_method_id else None
        if not method or method.store_id != store.id:
            raise HTTPException(422, "Choose a delivery method")
        pickup, zone = method.zone_id is None, None
        if not pickup:
            zone = match_zone(db, store.id, data.country, data.region, data.city)
            if zone is None:
                raise HTTPException(422, "This shop doesn't deliver to that address yet. Check the country, province and city.")
            if method.zone_id != zone.id:
                raise HTTPException(422, "That delivery method isn't available for this address. Choose another.")
        if not method.cod_allowed:
            raise HTTPException(422, f"{method.name} needs online payment, which this shop doesn't take yet. Choose another delivery method.")
        shipping = method_fee(method, subtotal)
        snapshot = {"shipping_zone": zone.name if zone else None, "shipping_method": method.name, "shipping_estimate": method.estimate or None}
    else:
        shipping = Decimal(store.shipping_fee or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not pickup and len(data.delivery_address.strip()) < 5:
        raise HTTPException(422, "Enter a delivery address")
    discount, code, waived = Decimal("0.00"), None, Decimal("0.00")
    if data.discount_code:
        lines = [(by_id[product_id], quantity, line_prices[(product_id, variant_id)]) for (product_id, variant_id), quantity in quantities.items()]
        try:
            code, discount, free_shipping = price_code(db, store, data.discount_code, lines, data.buyer_email)
        except CodeRejected as rejected:
            db.rollback()  # release the row locks, then count a guess in a fresh commit
            if rejected.guess:
                record_auth_attempts(db, fail_key)
            raise HTTPException(422, rejected.message)
        if free_shipping:
            waived, shipping = shipping, Decimal("0.00")
    taxable = max(Decimal("0.00"), subtotal - discount)
    tax = (taxable * Decimal(store.tax_rate or 0) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total = (taxable + tax + shipping).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    flagged = (
        bool(store.cod_risk_threshold) and sum(cod_risk_counts(db, store.id, [data.buyer_phone]).get(data.buyer_phone, {}).values()) >= store.cod_risk_threshold
    )
    advance_due = advance_due_for(store, total, flagged)
    instructions = (store.advance_payment_instructions or "") if advance_due > 0 else ""
    order = Order(
        store_id=store.id,
        order_number=secrets.token_hex(4).upper(),
        idempotency_key=data.idempotency_key,
        idempotency_fingerprint=fingerprint,
        buyer_name=data.buyer_name.strip(),
        buyer_email=data.buyer_email.strip().lower(),
        buyer_phone=data.buyer_phone,
        delivery_address=data.delivery_address.strip(),
        **data.model_dump(include=set(ADDRESS_FIELDS)),
        **snapshot,
        discount_code_id=code.id if code else None,
        subtotal=subtotal,
        shipping=shipping,
        tax=tax,
        discount=discount,
        currency=store.currency,
        total=total,
        status="unconfirmed",
        payment_method="cash_on_delivery",
        payment_status="pending",
        advance_due=advance_due,
        advance_instructions=instructions,
    )
    low = []
    moved = []
    for (product_id, variant_id), quantity in quantities.items():
        product = by_id[product_id]
        threshold = stock_threshold(store, product)
        variant = by_variant.get(variant_id) if variant_id is not None else None
        # order_items.product_name holds 120 characters; shorten the product, never the option the buyer picked
        label = f"{product.name[: 117 - len(variant.name)]} — {variant.name}" if variant else product.name
        order.items.append(
            OrderItem(
                product_id=product.id,
                variant_id=variant.id if variant else None,
                product_name=label,
                quantity=quantity,
                unit_price=line_prices[(product_id, variant_id)],
            )
        )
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
    if code:
        redeem(db, code, order, waived if waived else discount)
    # Match by email as well as token, so ordering from another device still closes the bag and cancels its reminder.
    match = AbandonedCart.email_canon_hash == email_hash(order.buyer_email)
    if data.cart_token:
        match = match | (AbandonedCart.cart_token_hash == token_digest(data.cart_token))
    for cart in db.scalars(
        select(AbandonedCart)
        .where(AbandonedCart.store_id == store.id, AbandonedCart.recovered_at.is_(None), match)
        .order_by(AbandonedCart.id)
        .with_for_update()
    ).all():
        cart.recovered_at = utcnow()
        # Credit only a delivered reminder: reminded_at is also set for skipped, retired and still-pending ones. Read before the cancel.
        # On Postgres a worker mid-send has not yet committed "sent", so that rare order is undercounted; it is never over-credited.
        order.recovered_from_reminder = (
            order.recovered_from_reminder
            or db.scalar(select(EmailOutbox.id).where(EmailOutbox.event_key == cart_reminder_key(cart), EmailOutbox.status == "sent").limit(1)) is not None
        )
        main.cancel_cart_reminders(db, cart)
    db.add(
        Notification(
            store_id=store.id,
            order_id=order.id,
            kind="new_order",
            title=f"New order #{order.order_number}",
            body=f"{order.buyer_name} placed an order for {store.currency} {total:.2f}.",
        )
    )
    payment_note = (
        f"Advance due now: {store.currency} {advance_due:.2f}. Pay using:\n{instructions}\nThe balance of {store.currency} {total - advance_due:.2f} is due on delivery."
        if advance_due > 0
        else "Payment is due on delivery."
    )
    queue_email(
        db,
        f"order:{order.order_number}:customer-confirmation",
        order.buyer_email,
        f"Order {order.order_number} received",
        f"Hello {order.buyer_name},\n\nYour order from {store.name} was received. Total: {store.currency} {total:.2f}. The store will contact you to confirm before shipping. {payment_note}\n\nOrder number: {order.order_number}",
        store.id,
    )
    owner_email = db.scalar(select(User.email).where(User.id == store.owner_id))
    queue_email(
        db,
        f"order:{order.order_number}:merchant-notification",
        owner_email or "",
        f"New order {order.order_number} at {store.name}",
        f"{order.buyer_name} placed a new order for {store.currency} {total:.2f}. Sign in to Marketday to review and fulfill it.",
        store.id,
    )
    alert_low_stock(db, store, owner_email or "", low, f"low-stock:order:{order.order_number}")
    record_auth_attempts(db, *keys)  # records only placed orders, in the order's transaction
    db.refresh(order)
    logger.info("order placed store=%s order=%s", store.id, order.order_number)
    return order_receipt(order, f"Order received. The store will contact you to confirm before shipping. {payment_note}")


@router.get("/stores/{slug}/orders")
def merchant_orders(
    slug: str, limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)
):
    store = owner_store(slug, user, db, "manage_orders")
    orders, next_id = keyset_page(db, select(Order).options(joinedload(Order.items)).where(Order.store_id == store.id), Order.id, limit, before_id)
    total = db.scalar(select(func.count(Order.id)).where(Order.store_id == store.id))
    risk = cod_risk_counts(db, store.id, [order.buyer_phone for order in orders])

    def other_orders(order):  # the order's own cancellation or refusal is not history against it
        counts = dict(risk.get(order.buyer_phone, {"refused": 0, "cancelled": 0}))
        own = {"returned_to_origin": "refused", "cancelled": "cancelled"}.get(order.status)
        if own:
            counts[own] -= 1
        return counts

    return {
        "items": [
            {
                "order_number": order.order_number,
                "buyer_name": order.buyer_name,
                "buyer_email": order.buyer_email,
                "cod_risk": other_orders(order),
                "shipping_method": order.shipping_method,
                "shipping_zone": order.shipping_zone,
                "address": order.delivery_address,
                **{f: getattr(order, f) for f in ADDRESS_FIELDS},
                "status": order.status,
                "total": float(order.total),
                "currency": order.currency,
                "payment_method": order.payment_method,
                "payment_status": order.payment_status,
                "courier": order.courier,
                "tracking_number": order.tracking_number,
                "buyer_phone": order.buyer_phone,
                "whatsapp_url": whatsapp_link(store, order) if order.status == "unconfirmed" else None,
                "advance_due": float(order.advance_due or 0),
                "awaiting_advance": (order.advance_due or 0) > 0 and order.payment_status == "pending",
                "created_at": order.created_at.isoformat(),
                "items": [{"name": item.product_name, "quantity": item.quantity, "unit_price": float(item.unit_price)} for item in order.items],
            }
            for order in orders
        ],
        "next_before_id": next_id,
        "total": int(total),
    }


@router.patch("/stores/{slug}/orders/{order_number}")
def update_order_status(
    slug: str,
    order_number: str,
    status: str | None = None,
    payment_status: str | None = None,
    courier: str | None = Query(None, max_length=60),
    tracking_number: str | None = Query(None, max_length=80),
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    transitions = {
        "unconfirmed": {"confirmed", "cancelled"},
        "pending": {"confirmed", "cancelled"},
        "confirmed": {"packed", "cancelled"},
        "packed": {"shipped", "cancelled"},
        "shipped": {"completed", "returned_to_origin"},
        "completed": set(),
        "cancelled": set(),
        "returned_to_origin": set(),
    }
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
        # A refused parcel collected no cash, so it is frozen like a cancelled order.
        if status in {"cancelled", "returned_to_origin"} or old == "cancelled":
            raise HTTPException(409, "A cancelled or returned order cannot be marked as paid")
        allowed = PAYMENT_TRANSITIONS.get(old, set()) | (PAYMENT_CORRECTIONS.get(old, set()) if role == "owner" else set())
        if payment_status not in allowed:
            raise HTTPException(409, f"Payment cannot move from {old} to {payment_status}")
        if payment_status == "partially_paid" and (order.advance_due or 0) <= 0:
            raise HTTPException(409, "This order has no advance to record")
        order.payment_status = payment_status
        audit(db, store, user, f"order.payment_updated:{old}->{payment_status}", "order", order.order_number)
    if status != order.status and status not in transitions[order.status]:
        raise HTTPException(409, f"An order cannot move from {order.status} to {status}")
    if status == "returned_to_origin" and status != order.status and "record_payments" not in ROLE_PERMISSIONS[role]:
        raise HTTPException(403, "Only the owner or a manager can mark a parcel as returned by the courier")
    # None = leave unchanged; blank after strip = clear.
    tracking_before = (order.courier, order.tracking_number)
    if courier is not None:
        order.courier = courier.strip() or None
    if tracking_number is not None:
        order.tracking_number = tracking_number.strip() or None
    if (order.courier, order.tracking_number) != tracking_before:
        audit(db, store, user, "order.tracking_updated", "order", order.order_number)
    main.apply_order_status(db, store, order, status, user)
    db.commit()
    return {
        "order_number": order.order_number,
        "status": order.status,
        "payment_status": order.payment_status,
        "courier": order.courier,
        "tracking_number": order.tracking_number,
    }


@router.get("/stores/{slug}/orders/track")
def track_customer_order(
    slug: str,
    order_number: str,
    email: str,
    phone: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return limited order progress after matching all customer-provided identifiers."""
    store = main.public_store_or_404(slug, db)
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
        "items": [{"name": item.product_name, "quantity": item.quantity, "product_id": item.product_id} for item in order.items],
        # Prefill for the review form's public name; only once reviews are open.
        **({"review_name": review_display_name(order.buyer_name)} if order.status == "completed" else {}),
    }


@router.post("/stores/{slug}/orders/{order_number}/cancel")
def cancel_customer_order(slug: str, order_number: str, data: OrderCancelRequest, request: Request, db: Session = Depends(get_db)):
    """Let the buyer cancel (and restock) an order the shop has not confirmed yet and nothing has been paid on."""
    store = main.public_store_or_404(slug, db)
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
    db.add(
        Notification(
            store_id=store.id,
            order_id=order.id,
            kind="order_status",
            title=f"Order #{order.order_number} cancelled by the buyer",
            body=f"Reason: {reason}" if reason else "No reason given.",
            is_read=False,
        )
    )
    main.apply_order_status(db, store, order, "cancelled", None)
    db.commit()
    return {"order_number": order.order_number, "status": order.status}


@router.post("/stores/{slug}/order-history/request", status_code=202)
def request_order_history(slug: str, data: OrderHistoryRequest, request: Request, db: Session = Depends(get_db)):
    """Email a 30-minute order history link without revealing whether the email has ordered here."""
    store = main.public_store_or_404(slug, db)
    # Unknown emails consume budget too, so the limits cannot be used to tell buyers apart.
    record_auth_attempts(
        db, main.enforce_auth_limit(db, "history-ip", ip_bucket(main.client_ip(request))), main.enforce_auth_limit(db, "history-email", data.email)
    )
    generic = {"message": "If you have orders at this shop, we've emailed you a link to view them."}
    if not db.scalar(select(Order.id).where(Order.store_id == store.id, Order.buyer_email == data.email).limit(1)):
        return generic
    # Reusable until expiry: the page strips it from the URL, and single-use would break a refresh.
    raw_token = secrets.token_urlsafe(32)
    db.query(OrderHistoryToken).filter(OrderHistoryToken.expires_at < utcnow()).delete(synchronize_session=False)
    db.add(OrderHistoryToken(token_hash=token_digest(raw_token), store_id=store.id, email=data.email, expires_at=utcnow() + timedelta(minutes=30)))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    # No store_id: the live link must not show up in (or be resent from) the merchant's outbox.
    queue_email(
        db,
        f"order-history:{store.id}:{token_digest(raw_token)[:32]}",
        data.email,
        f"Your orders at {store.name}",
        f"View your orders at {store.name} within 30 minutes: {app_url}/store.html?slug={store.slug}#history={raw_token}",
    )
    db.commit()
    return generic


@router.post("/stores/{slug}/order-history")
def order_history(slug: str, data: OrderHistoryExchange, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    token = db.get(OrderHistoryToken, token_digest(data.token))
    expires = token.expires_at.replace(tzinfo=timezone.utc) if token and token.expires_at.tzinfo is None else (token.expires_at if token else None)
    if not token or token.store_id != store.id or expires <= utcnow():
        raise HTTPException(400, "This order history link is invalid or expired. Request a new one.")
    return buyer_order_history(db, store.id, token.email)


ORDER_EXPORT_COLUMNS = [
    "order_number",
    "created_at",
    "status",
    "payment_method",
    "payment_status",
    "courier",
    "tracking_number",
    "buyer_name",
    "buyer_email",
    "buyer_phone",
    "delivery_address",
    *ADDRESS_FIELDS,
    "currency",
    "subtotal",
    "shipping",
    "tax",
    "discount",
    "total",
    "advance_due",
    "items",
    "shipping_method",
]
ORDER_EXPORT_CHUNK = 500


def order_export_row(o: Order) -> list[object]:
    return [
        o.order_number,
        o.created_at.isoformat(),
        o.status,
        o.payment_method,
        o.payment_status,
        o.courier or "",
        o.tracking_number or "",
        o.buyer_name,
        o.buyer_email,
        o.buyer_phone,
        o.delivery_address,
        *(getattr(o, f) or "" for f in ADDRESS_FIELDS),
        o.currency,
        o.subtotal,
        o.shipping,
        o.tax,
        o.discount,
        o.total,
        o.advance_due or 0,
        "; ".join(f"{i.product_name} x{i.quantity}" for i in sorted(o.items, key=lambda item: item.id)),
        o.shipping_method or "",
    ]


def order_export_chunks(db: Session, filters: list):
    """Yields one chunk of rows at a time, newest first, so memory stays flat however many orders the shop has."""
    after = []
    header = [ORDER_EXPORT_COLUMNS]
    while True:
        orders = db.scalars(
            select(Order)
            .options(selectinload(Order.items))
            .where(*filters, *after)
            .order_by(Order.created_at.desc(), Order.id.desc())
            .limit(ORDER_EXPORT_CHUNK)
        ).all()
        rows = header + [order_export_row(o) for o in orders]
        if orders:
            last = orders[-1]
            after = [or_(Order.created_at < last.created_at, and_(Order.created_at == last.created_at, Order.id < last.id))]
        more = len(orders) == ORDER_EXPORT_CHUNK
        header = []
        # Hand the connection back while the client downloads this chunk: a slow reader must not hold one from the pool.
        db.rollback()
        db.expunge_all()
        if rows:
            yield rows
        if not more:
            return


@router.get("/stores/{slug}/exports/orders.csv")
def export_orders(slug: str, start_date: date | None = None, end_date: date | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    if start_date and end_date and start_date > end_date:
        raise HTTPException(422, "start_date must be on or before end_date")
    filters = [Order.store_id == store.id]
    if start_date:
        filters.append(Order.created_at >= datetime.combine(start_date, datetime.min.time(), tzinfo=timezone.utc))
    if end_date:
        filters.append(Order.created_at < datetime.combine(end_date + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc))
    # Orders placed while the file downloads are left out, so the audited count is the number of rows exported.
    total, newest_id = db.execute(select(func.count(Order.id), func.max(Order.id)).where(*filters)).one()
    filters.append(Order.id <= (newest_id or 0))
    filename = f"{store.slug}-orders.csv"
    audit(db, store, user, "data.exported", "orders_csv", total)
    db.commit()
    return csv_response(filename, order_export_chunks(db, filters))
