"""Shipping zones and methods (PRD v2 §7.14). A store with no methods keeps the v1 flat shipping_fee."""

from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session
from database import get_db
from models import ShippingMethod, ShippingZone, ShippingZoneRule, Store, User
from schemas import ShippingMethodInput, ShippingQuoteRequest, ShippingZoneInput
import main
from main import audit, current_user, owner_store

router = APIRouter()


def fold(value: str | None) -> str | None:
    return value.casefold() if value else None


def rule_key(rule) -> tuple:
    return (rule.country, fold(rule.region), fold(rule.city))


def match_zone(db: Session, store_id: int, country: str | None, region: str | None, city: str | None) -> ShippingZone | None:
    """The zone whose most specific matching rule wins: city > region > country. Ties are refused on save."""
    if not country:
        return None
    best = None
    for rule in db.scalars(
        select(ShippingZoneRule).where(ShippingZoneRule.store_id == store_id, ShippingZoneRule.country == country).order_by(ShippingZoneRule.id)
    ):
        if (rule.region and fold(rule.region) != fold(region)) or (rule.city and fold(rule.city) != fold(city)):
            continue
        score = (rule.city is not None, rule.region is not None)
        if best is None or score > best[0]:
            best = (score, rule.zone_id)
    return db.get(ShippingZone, best[1]) if best else None


def method_fee(method: ShippingMethod, subtotal: Decimal) -> Decimal:
    """Free-over compares the item subtotal before any discount, so the quote and the order agree."""
    free = method.free_over is not None and subtotal >= method.free_over
    return Decimal("0.00") if free else Decimal(method.fee).quantize(Decimal("0.01"))


def method_payload(method: ShippingMethod, subtotal: Decimal | None = None) -> dict:
    result = {
        "id": method.id,
        "name": method.name,
        "fee": float(method.fee),
        "estimate": method.estimate,
        "free_over": float(method.free_over) if method.free_over is not None else None,
        "instructions": method.instructions,
        "cod_allowed": method.cod_allowed,
        "pickup": method.zone_id is None,
    }
    if subtotal is not None:
        result["fee_for_bag"] = float(method_fee(method, subtotal))
    return result


def zone_payload(zone: ShippingZone) -> dict:
    return {
        "id": zone.id,
        "name": zone.name,
        "rules": [{"country": r.country, "region": r.region, "city": r.city} for r in zone.rules],
        "methods": [method_payload(m) for m in zone.methods],
    }


def store_has_shipping(db: Session, store_id: int) -> bool:
    return db.scalar(select(ShippingMethod.id).where(ShippingMethod.store_id == store_id).limit(1)) is not None


def replace_zone(db: Session, store: Store, zone: ShippingZone, data: ShippingZoneInput) -> None:
    keys = {}
    for rule in data.rules:
        keys.setdefault(rule_key(rule), rule)  # duplicates inside one zone are harmless; keep the first
    clash = db.execute(
        select(ShippingZoneRule, ShippingZone.name)
        .join(ShippingZone, ShippingZone.id == ShippingZoneRule.zone_id)
        .where(ShippingZoneRule.store_id == store.id, ShippingZoneRule.zone_id != (zone.id or 0))
    ).all()
    for other, zone_name in clash:
        if rule_key(other) in keys:
            where = ", ".join(part for part in (other.city, other.region, other.country) if part)
            raise HTTPException(409, f'The zone "{zone_name}" already covers {where}. An address must match exactly one zone.')
    zone.name = data.name
    zone.rules = [ShippingZoneRule(store_id=store.id, country=r.country, region=r.region, city=r.city) for r in keys.values()]
    zone.methods = [ShippingMethod(store_id=store.id, **m.model_dump()) for m in data.methods]


def store_zone(db: Session, store: Store, zone_id: int) -> ShippingZone:
    zone = db.get(ShippingZone, zone_id)
    if not zone or zone.store_id != store.id:
        raise HTTPException(404, "Shipping zone not found")
    return zone


def shipping_settings(db: Session, store: Store) -> dict:
    zones = db.scalars(select(ShippingZone).where(ShippingZone.store_id == store.id).order_by(ShippingZone.id)).all()
    pickup = db.scalar(select(ShippingMethod).where(ShippingMethod.store_id == store.id, ShippingMethod.zone_id.is_(None)))
    return {"zones": [zone_payload(z) for z in zones], "pickup": method_payload(pickup) if pickup else None}


@router.get("/stores/{slug}/shipping")
def get_shipping(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    return shipping_settings(db, owner_store(slug, user, db, "manage_settings"))


@router.post("/stores/{slug}/shipping/zones", status_code=201)
def create_zone(slug: str, data: ShippingZoneInput, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    zone = ShippingZone(store_id=store.id)
    replace_zone(db, store, zone, data)
    db.add(zone)
    db.flush()
    audit(db, store, user, "shipping.zone_created", "shipping_zone", zone.id)
    db.commit()
    return zone_payload(zone)


@router.put("/stores/{slug}/shipping/zones/{zone_id}")
def update_zone(slug: str, zone_id: int, data: ShippingZoneInput, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    zone = store_zone(db, store, zone_id)
    replace_zone(db, store, zone, data)
    audit(db, store, user, "shipping.zone_updated", "shipping_zone", zone.id)
    db.commit()
    return zone_payload(zone)


@router.delete("/stores/{slug}/shipping/zones/{zone_id}", status_code=204)
def delete_zone(slug: str, zone_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    db.delete(store_zone(db, store, zone_id))
    audit(db, store, user, "shipping.zone_deleted", "shipping_zone", zone_id)
    db.commit()


@router.put("/stores/{slug}/shipping/pickup")
def set_pickup(slug: str, data: ShippingMethodInput, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    pickup = db.scalar(select(ShippingMethod).where(ShippingMethod.store_id == store.id, ShippingMethod.zone_id.is_(None)))
    if not pickup:
        pickup = ShippingMethod(store_id=store.id)
        db.add(pickup)
    for key, value in data.model_dump().items():
        setattr(pickup, key, value)
    pickup.free_over = None  # pickup has no delivery to waive
    audit(db, store, user, "shipping.pickup_updated", "shipping_method", "pickup")
    db.commit()
    return method_payload(pickup)


@router.delete("/stores/{slug}/shipping/pickup", status_code=204)
def delete_pickup(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_settings")
    db.query(ShippingMethod).filter(ShippingMethod.store_id == store.id, ShippingMethod.zone_id.is_(None)).delete(synchronize_session=False)
    audit(db, store, user, "shipping.pickup_removed", "shipping_method", "pickup")
    db.commit()


@router.post("/stores/{slug}/shipping/quote")
def quote_shipping(slug: str, data: ShippingQuoteRequest, db: Session = Depends(get_db)):
    """Methods a shopper can pick for an address. Public: zones and fees are shown at checkout anyway."""
    store = main.public_store_or_404(slug, db)
    if not store_has_shipping(db, store.id):
        return {"configured": False, "zone": None, "methods": [], "flat_fee": float(store.shipping_fee or 0)}
    zone = match_zone(db, store.id, data.country, data.region, data.city)
    methods = list(zone.methods) if zone else []
    methods += db.scalars(select(ShippingMethod).where(ShippingMethod.store_id == store.id, ShippingMethod.zone_id.is_(None))).all()
    return {"configured": True, "zone": zone.name if zone else None, "methods": [method_payload(m, data.subtotal) for m in methods]}
