"""Routes for the analytics area, moved verbatim from main.py (issue #57)."""
from datetime import date, datetime, timedelta, timezone
from fastapi import APIRouter, Depends, HTTPException, Response, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from database import get_db
from models import Order, OrderItem, Product, ReturnRequest, StorefrontEvent, User
from schemas import StorefrontEventCreate
import main
from main import current_user, ip_bucket, owner_store, record_auth_attempts

router = APIRouter()


@router.post("/stores/{slug}/events", status_code=204)
def record_storefront_event(slug: str, data: StorefrontEventCreate, request: Request, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    if not store.analytics_enabled:
        return Response(status_code=204)  # collection is off for this shop: store nothing, not even a rate-limit row
    if data.product_id and not db.scalar(select(Product.id).where(Product.id == data.product_id, Product.store_id == store.id, Product.published.is_(True))):
        raise HTTPException(422, "Product is unavailable")
    try:
        keys = [main.enforce_auth_limit(db, "event-session", data.session_id), main.enforce_auth_limit(db, "event-ip", ip_bucket(main.client_ip(request)))]
    except HTTPException:
        return Response(status_code=204)  # over budget: drop silently so beacons never error in the storefront
    db.add(StorefrontEvent(store_id=store.id, session_id=data.session_id, event_type=data.event_type, product_id=data.product_id))
    record_auth_attempts(db, *keys)  # commits the event with its attempt rows
    return Response(status_code=204)


@router.get("/stores/{slug}/analytics")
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
    # A return has no amount of its own: refunding one gives back the whole order. It counts against the day the order
    # was placed, like every other figure here.
    refunded = select(ReturnRequest.id).where(ReturnRequest.order_id == Order.id, ReturnRequest.refund_status == "refunded").exists()
    refunded_count, refunded_sales = db.execute(
        select(func.count(Order.id), func.coalesce(func.sum(Order.total), 0)).where(*filters, Order.status == "completed", refunded)
    ).one()
    completed_count = db.scalar(
        select(func.count(Order.id)).where(*filters, Order.status == "completed")
    ) or 0
    rto_count = db.scalar(select(func.count(Order.id)).where(*filters, Order.status == "returned_to_origin")) or 0
    recovered = db.scalar(select(func.count(Order.id)).where(*filters, Order.recovered_from_reminder.is_(True))) or 0
    top_products = db.execute(
        select(
            OrderItem.product_name,
            func.sum(OrderItem.quantity).label("units"),
            func.sum(OrderItem.quantity * OrderItem.unit_price).label("sales"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .where(*filters, Order.status == "completed", ~refunded)
        .group_by(OrderItem.product_name)
        .order_by(func.sum(OrderItem.quantity).desc())
        .limit(5)
    ).all()
    daily_sales = db.execute(
        select(func.date(Order.created_at).label("day"), func.sum(Order.total).label("sales"))
        .where(*filters, Order.status == "completed", ~refunded)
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
        "returned_to_origin_count": int(rto_count),
        "returned_to_origin_rate": round(rto_count / (completed_count + rto_count), 4) if completed_count + rto_count else 0,
        "gross_sales": float(sales),
        "refunded_sales": float(refunded_sales),
        "refunded_order_count": int(refunded_count),
        "net_sales": float(sales - refunded_sales),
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
