"""Routes for the reviews area, moved verbatim from main.py (issue #57)."""

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from database import get_db
from models import Product, Review, User
from schemas import ReviewCreate, ReviewReply
import main
from main import (
    PAGE_LIMIT_DEFAULT,
    audit,
    current_user,
    find_customer_order,
    keyset_page,
    owner_store,
    record_order_lookup_attempt,
    review_display_name,
    utcnow,
)

router = APIRouter()


@router.post("/stores/{slug}/reviews", status_code=201)
def submit_review(slug: str, data: ReviewCreate, request: Request, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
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
    review = Review(
        store_id=store.id,
        product_id=data.product_id,
        order_id=order.id,
        rating=data.rating,
        body=text_body,
        title=data.title,
        display_name=data.display_name or review_display_name(order.buyer_name),
        status="pending",
    )
    db.add(review)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "You already reviewed this product")
    return {"id": review.id, "status": "pending"}


@router.get("/stores/{slug}/reviews")
def merchant_reviews(
    slug: str,
    status: str = "pending",
    limit: int = PAGE_LIMIT_DEFAULT,
    before_id: int | None = None,
    user: User = Depends(current_user),
    db: Session = Depends(get_db),
):
    store = owner_store(slug, user, db, "manage_messages")
    if status not in {"pending", "approved", "rejected", "all"}:
        raise HTTPException(422, "Unsupported review status")
    stmt = select(Review).options(joinedload(Review.product), joinedload(Review.order)).where(Review.store_id == store.id)
    if status != "all":
        stmt = stmt.where(Review.status == status)
    reviews, next_id = keyset_page(db, stmt, Review.id, limit, before_id)
    return {
        "items": [
            {
                "id": r.id,
                "product_id": r.product_id,
                "product_name": r.product.name,
                "order_number": r.order.order_number,
                "rating": r.rating,
                "title": r.title,
                "text": r.body,
                "display_name": r.display_name,
                "status": r.status,
                "reply": r.reply,
                "created_at": r.created_at.isoformat(),
            }
            for r in reviews
        ],
        "next_before_id": next_id,
    }


@router.patch("/stores/{slug}/reviews/{review_id}")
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


@router.put("/stores/{slug}/reviews/{review_id}/reply")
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


@router.get("/stores/{slug}/products/{product_id}/reviews")
def public_product_reviews(slug: str, product_id: int, limit: int = 20, before_id: int | None = None, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    # Joining Product hides reviews of unpublished products; a foreign product_id simply yields no rows.
    reviews, next_id = keyset_page(
        db,
        select(Review)
        .join(Product, Review.product_id == Product.id)
        .where(
            Review.store_id == store.id, Review.product_id == product_id, Review.status == "approved", Product.store_id == store.id, Product.published.is_(True)
        ),
        Review.id,
        limit,
        before_id,
    )
    return {
        "items": [
            {
                "display_name": r.display_name,
                "rating": r.rating,
                "title": r.title,
                "text": r.body,
                "created_at": r.created_at.isoformat(),
                "reply": r.reply,
                "replied_at": r.replied_at.isoformat() if r.replied_at else None,
            }
            for r in reviews
        ],
        "next_before_id": next_id,
    }
