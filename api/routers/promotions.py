"""Discount codes (PRD v2 §7.15): one code per order, validated and redeemed inside place_order's transaction."""

from decimal import Decimal, ROUND_HALF_UP
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from database import get_db
from email_worker import email_hash
from models import DiscountCode, DiscountRedemption, Order, Store, User
from schemas import DiscountCodeInput
from main import as_utc, audit, current_user, owner_store, utcnow

router = APIRouter()
CENT = Decimal("0.01")


class CodeRejected(Exception):
    """`guess` marks answers that must not reveal whether a code exists; those cost the caller's guess budget."""

    def __init__(self, message: str, guess: bool = False):
        super().__init__(message)
        self.message, self.guess = message, guess


def price_code(db: Session, store: Store, raw_code: str, lines: list[tuple], buyer_email: str) -> tuple[DiscountCode, Decimal, bool]:
    """Validate a code for this bag and lock its row. lines = (product, quantity, unit_price).
    Returns (code, discount on items, waives_shipping). Raises CodeRejected."""
    code = db.scalar(select(DiscountCode).where(DiscountCode.store_id == store.id, DiscountCode.code == raw_code.strip().upper()).with_for_update())
    now = utcnow()
    if not code or not code.active or (code.starts_at and as_utc(code.starts_at) > now) or (code.ends_at and as_utc(code.ends_at) <= now):
        raise CodeRejected("That discount code is not valid", guess=True)
    scoped = bool(code.product_ids or code.categories)
    eligible = sum(
        (
            Decimal(price) * quantity
            for product, quantity, price in lines
            if not scoped or product.id in code.product_ids or product.category in code.categories
        ),
        Decimal("0.00"),
    )
    if eligible <= 0:
        raise CodeRejected("That code doesn't apply to the items in your bag")
    if eligible < code.min_subtotal:
        raise CodeRejected(f"Spend at least {store.currency} {code.min_subtotal:.2f} on eligible items to use this code")
    # The row lock above serialises racing buyers, so the last use goes to exactly one of them.
    if code.max_uses is not None and code.uses >= code.max_uses:
        raise CodeRejected("This code has been fully used")
    if (
        code.per_buyer_limit is not None
        and db.scalar(
            select(func.count(DiscountRedemption.id)).where(DiscountRedemption.code_id == code.id, DiscountRedemption.email_hash == email_hash(buyer_email))
        )
        >= code.per_buyer_limit
    ):
        raise CodeRejected("You have already used this code")
    if code.kind == "free_shipping":
        return code, Decimal("0.00"), True
    amount = eligible * Decimal(code.value) / Decimal("100") if code.kind == "percent" else Decimal(code.value)
    return code, min(eligible, amount).quantize(CENT, rounding=ROUND_HALF_UP), False


def redeem(db: Session, code: DiscountCode, order: Order, amount: Decimal) -> None:
    code.uses += 1
    db.add(DiscountRedemption(store_id=order.store_id, code_id=code.id, order_id=order.id, email_hash=email_hash(order.buyer_email), amount=amount))


def code_payload(code: DiscountCode, given: Decimal | None) -> dict:
    return {
        "id": code.id,
        "code": code.code,
        "kind": code.kind,
        "value": float(code.value),
        "min_subtotal": float(code.min_subtotal),
        "starts_at": as_utc(code.starts_at).isoformat() if code.starts_at else None,
        "ends_at": as_utc(code.ends_at).isoformat() if code.ends_at else None,
        "max_uses": code.max_uses,
        "per_buyer_limit": code.per_buyer_limit,
        "active": code.active,
        "product_ids": code.product_ids or [],
        "categories": code.categories or [],
        "uses": code.uses,
        "discount_given": float(given or 0),
    }


def apply_input(db: Session, store: Store, code: DiscountCode, data: DiscountCodeInput) -> None:
    if data.kind == "percent" and not 0 < data.value <= 100:
        raise HTTPException(422, "A percent discount must be between 0 and 100")
    if data.kind == "fixed" and data.value <= 0:
        raise HTTPException(422, "A fixed discount needs an amount")
    if data.starts_at and data.ends_at and data.ends_at <= data.starts_at:
        raise HTTPException(422, "The end date must be after the start date")
    if db.scalar(select(DiscountCode.id).where(DiscountCode.store_id == store.id, DiscountCode.code == data.code, DiscountCode.id != (code.id or 0))):
        raise HTTPException(409, "You already have a code with that name")
    for key, value in data.model_dump().items():
        setattr(code, key, value)
    code.starts_at, code.ends_at = as_utc(data.starts_at), as_utc(data.ends_at)  # a date without an offset means UTC
    if code.kind == "free_shipping":
        code.value = Decimal("0.00")


def store_code(db: Session, store: Store, code_id: int) -> DiscountCode:
    code = db.get(DiscountCode, code_id)
    if not code or code.store_id != store.id:
        raise HTTPException(404, "Discount code not found")
    return code


def given_for(db: Session, code_id: int) -> Decimal:
    return db.scalar(select(func.sum(DiscountRedemption.amount)).where(DiscountRedemption.code_id == code_id)) or Decimal("0")


@router.get("/stores/{slug}/discounts")
def list_codes(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    given = dict(
        db.execute(
            select(DiscountRedemption.code_id, func.sum(DiscountRedemption.amount))
            .where(DiscountRedemption.store_id == store.id)
            .group_by(DiscountRedemption.code_id)
        ).all()
    )
    codes = db.scalars(select(DiscountCode).where(DiscountCode.store_id == store.id).order_by(DiscountCode.id.desc())).all()
    return {"codes": [code_payload(code, given.get(code.id)) for code in codes]}


@router.post("/stores/{slug}/discounts", status_code=201)
def create_code(slug: str, data: DiscountCodeInput, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    code = DiscountCode(store_id=store.id, uses=0)
    apply_input(db, store, code, data)
    db.add(code)
    db.flush()
    audit(db, store, user, "discount.created", "discount_code", code.id)
    db.commit()
    return code_payload(code, None)


@router.put("/stores/{slug}/discounts/{code_id}")
def update_code(slug: str, code_id: int, data: DiscountCodeInput, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    code = store_code(db, store, code_id)
    apply_input(db, store, code, data)
    audit(db, store, user, "discount.updated", "discount_code", code.id)
    db.commit()
    return code_payload(code, given_for(db, code.id))


@router.delete("/stores/{slug}/discounts/{code_id}", status_code=204)
def delete_code(slug: str, code_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    code = store_code(db, store, code_id)
    if db.scalar(select(DiscountRedemption.id).where(DiscountRedemption.code_id == code.id).limit(1)):
        raise HTTPException(409, "This code has been used, so its history is kept. Switch it off instead.")
    db.delete(code)
    audit(db, store, user, "discount.deleted", "discount_code", code_id)
    db.commit()
