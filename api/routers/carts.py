"""Routes for the carts area, moved verbatim from main.py (issue #57)."""

import json
from fastapi import APIRouter, Depends, HTTPException, Response, Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload
from database import get_db
from email_worker import email_hash
from models import AbandonedCart, CartReminderSuppression, Product
from schemas import CartRestore, CartSave, CartUnsubscribe
import main
from main import apply_cart_unsubscribe, ip_bucket, record_auth_attempts, token_digest, utcnow

router = APIRouter()


@router.post("/stores/{slug}/carts", status_code=204)
def save_cart(slug: str, data: CartSave, request: Request, db: Session = Depends(get_db)):
    """Store a consented bag snapshot for one reminder email; consent=false withdraws and deletes it."""
    store = main.public_store_or_404(slug, db)
    cart_hash = token_digest(data.cart_token)
    by_token = (AbandonedCart.store_id == store.id) & (AbandonedCart.cart_token_hash == cart_hash)
    if not data.consent:
        # Withdrawal is never rate-limited: a shopper must always be able to take consent back. Matching the email too lets
        # a second device withdraw; deleting only ever reduces mail. Rows are locked so a mid-flight sweep cannot re-queue.
        match = by_token | ((AbandonedCart.store_id == store.id) & (AbandonedCart.email_canon_hash == email_hash(data.email))) if data.email else by_token
        for cart in db.scalars(select(AbandonedCart).where(match).order_by(AbandonedCart.id).with_for_update()).all():
            main.cancel_cart_reminders(db, cart)
            db.delete(cart)
        db.commit()
        return Response(status_code=204)
    if not store.cart_reminders_enabled:
        return Response(status_code=204)  # the store sends no reminders, so the email is not kept
    record_auth_attempts(db, main.enforce_auth_limit(db, "cart-ip", ip_bucket(main.client_ip(request))))
    if not data.email or not data.items:
        raise HTTPException(422, "Enter your email and add an item to save this bag")
    product_ids = {line.product_id for line in data.items}
    products = {
        product.id: product
        for product in db.scalars(
            select(Product).options(joinedload(Product.variants)).where(Product.store_id == store.id, Product.id.in_(product_ids), Product.published.is_(True))
        )
        .unique()
        .all()
    }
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
            record_auth_attempts(db, main.enforce_auth_limit(db, "cart-new-email-ip", ip_bucket(main.client_ip(request))))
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


@router.post("/stores/{slug}/carts/restore")
def restore_cart(slug: str, data: CartRestore, request: Request, db: Session = Depends(get_db)):
    """Return the reminded bag's lines that are still for sale, so the emailed link refills the bag in any browser."""
    # POST so mail scanners prefetching the link read nothing; only lines go back, never the email, and the server re-prices at checkout.
    store = main.public_store_or_404(slug, db)
    record_auth_attempts(db, main.enforce_auth_limit(db, "cart-restore-ip", ip_bucket(main.client_ip(request))))
    cart = db.scalar(
        select(AbandonedCart).where(
            AbandonedCart.store_id == store.id, AbandonedCart.recovery_token_hash == token_digest(data.token), AbandonedCart.recovered_at.is_(None)
        )
    )
    if not cart:
        raise HTTPException(404, "This bag link has expired")
    items = json.loads(cart.items)
    products = {
        product.id: product
        for product in db.scalars(
            select(Product)
            .options(joinedload(Product.variants))
            .where(Product.store_id == store.id, Product.id.in_({item["product_id"] for item in items}), Product.published.is_(True))
        )
        .unique()
        .all()
    }
    return {
        "items": [
            item
            for item in items
            if item["product_id"] in products and (item["variant_id"] is None or any(v.id == item["variant_id"] for v in products[item["product_id"]].variants))
        ]
    }


@router.post("/carts/unsubscribe", status_code=204)
def unsubscribe_cart_by_token(data: CartUnsubscribe, db: Session = Depends(get_db)):
    # Slug-free so the emailed link survives a store rename or deletion; 204 either way, so tokens cannot be probed.
    # POST from the storefront, never GET: mail scanners prefetch links and must not delete bags.
    apply_cart_unsubscribe(db, token_digest(data.token))
    return Response(status_code=204)
