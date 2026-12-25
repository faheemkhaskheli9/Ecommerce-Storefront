"""Routes for the catalog area, moved verbatim from main.py (issue #57)."""

import csv
import io
import os
import secrets
from decimal import Decimal
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException, Query, Response, Request
from pydantic import ValidationError
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, selectinload
from database import get_db
from models import InventoryAdjustment, Order, Product, ProductVariant, Review, User
from schemas import ProductCreate, ProductUpdate, ProductVariantInput, one_line
import media
import main
from main import (
    CATALOG_OFFSET_MAX,
    PAGE_LIMIT_DEFAULT,
    PAGE_LIMIT_MAX,
    alert_low_stock,
    audit,
    csv_response,
    csv_text,
    current_user,
    keyset_page,
    lowest_price_column,
    owner_store,
    product_image_ready,
    product_payload,
    public_product_payload,
    queue_media_cleanup,
    record_stock,
    stock_threshold,
    storefront_url,
    validate_variant_options,
)

router = APIRouter()


@router.get("/stores/{slug}/products")
def store_products(slug: str, limit: int = PAGE_LIMIT_DEFAULT, before_id: int | None = None, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    products, next_id = keyset_page(db, select(Product).where(Product.store_id == store.id), Product.id, limit, before_id)
    total = db.scalar(select(func.count(Product.id)).where(Product.store_id == store.id))
    return {"items": [product_payload(product) for product in products], "next_before_id": next_id, "total": int(total)}


@router.get("/stores/{slug}/catalog")
def public_catalog(
    slug: str,
    q: str = Query("", max_length=100),
    category: str | None = Query(None, max_length=80),
    in_stock: bool = False,
    min_price: Decimal | None = Query(None, ge=0),
    max_price: Decimal | None = Query(None, ge=0),
    option: str | None = Query(None, max_length=80),
    sort: Literal["newest", "name", "price", "price_desc"] = "newest",
    before_id: int | None = None,
    offset: int = 0,
    limit: int = PAGE_LIMIT_DEFAULT,
    ids: list[int] | None = Query(None),
    db: Session = Depends(get_db),
):
    store = main.public_store_or_404(slug, db)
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
    stats = (
        {
            pid: (avg, n)
            for pid, avg, n in db.execute(
                select(Review.product_id, func.avg(Review.rating), func.count(Review.id))
                .where(Review.store_id == store.id, Review.status == "approved", Review.product_id.in_([p.id for p in products]))
                .group_by(Review.product_id)
            ).all()
        }
        if products
        else {}
    )
    items = [public_product_payload(product) for product in products]
    for item in items:
        avg, n = stats.get(item["id"], (None, 0))
        item["rating"] = {"average": round(float(avg), 1) if n else None, "count": int(n)}
    return {"items": items, "next_before_id": next_id, "next_offset": next_offset, "total": int(total)}


@router.post("/stores/{slug}/products", status_code=201)
def create_product(slug: str, data: ProductCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    validate_variant_options(data.variants)
    if data.image_key and not product_image_ready(db, store, data.image_key):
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


@router.put("/stores/{slug}/products/{product_id}")
def update_product(slug: str, product_id: int, data: ProductUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    product = db.scalar(select(Product).where(Product.id == product_id, Product.store_id == store.id))
    if not product:
        raise HTTPException(404, "Product not found")
    if data.image_key and not product_image_ready(db, store, data.image_key):
        raise HTTPException(422, "Upload a valid product image for this store first")
    # Locked only now, so checkouts do not wait for the storage check above.
    product = db.scalar(select(Product).where(Product.id == product_id).with_for_update().execution_options(populate_existing=True))
    if not product:
        raise HTTPException(404, "Product not found")
    # Same lock order as checkout (product, then its options by id), so the stock log compares against settled numbers.
    db.scalars(
        select(ProductVariant)
        .where(ProductVariant.product_id == product.id)
        .order_by(ProductVariant.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).all()
    before_product = product.inventory
    before_variants = {variant.id: variant.inventory for variant in product.variants}
    if "pending_image_url" not in data.model_fields_set:
        # The product editor never sends the link: keep it for the worker until a photo replaces it.
        data.pending_image_url = None if data.image_key else product.pending_image_url
    if data.pending_image_url != product.pending_image_url:
        product.image_import_error = None  # a changed link gets a fresh import attempt
    if product.image_key != data.image_key:
        queue_media_cleanup(db, product.image_key)
    for key, value in data.model_dump(exclude={"variants"}).items():
        setattr(product, key, value)
    if data.variants is not None:
        validate_variant_options(data.variants)
        existing = {variant.name.strip().casefold(): variant for variant in product.variants}
        incoming = {variant_data.name.casefold(): variant_data for variant_data in data.variants}
        kept_skus = {variant.sku.casefold() for key, variant in existing.items() if variant.sku and key not in incoming}
        if any(variant_data.sku and variant_data.sku.casefold() in kept_skus for variant_data in data.variants):
            raise HTTPException(422, "Each product option must have a unique SKU")
        for key, variant in existing.items():
            if key in incoming and variant.sku != incoming[key].sku:
                variant.sku = None  # freed first so two options can swap SKUs without tripping the unique constraint
        db.flush()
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
    low = [
        (f"{product.name} — {v.name}", v.inventory) for v in product.variants if v.id in before_variants and before_variants[v.id] >= threshold > v.inventory
    ]
    if not product.variants and before_product >= threshold > product.inventory:
        low.append((product.name, product.inventory))
    alert_low_stock(db, store, user.email, low, f"low-stock:product:{product.id}:{secrets.token_hex(6)}")
    audit(db, store, user, "product.updated", "product", product.id)
    db.commit()
    db.refresh(product)
    return product_payload(product)


@router.delete("/stores/{slug}/products/{product_id}", status_code=204)
def delete_product(slug: str, product_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    product = db.scalar(select(Product).where(Product.id == product_id, Product.store_id == store.id).with_for_update())
    if not product:
        raise HTTPException(404, "Product not found")
    queue_media_cleanup(db, product.image_key)
    audit(db, store, user, "product.deleted", "product", product.id)
    db.delete(product)
    db.commit()
    return Response(status_code=204)


@router.get("/stores/{slug}/products/{product_id}/inventory-log")
def product_inventory_log(slug: str, product_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    if not db.scalar(select(Product.id).where(Product.id == product_id, Product.store_id == store.id)):
        raise HTTPException(404, "Product not found")
    rows = db.execute(
        select(InventoryAdjustment, User.email, Order.order_number)
        .outerjoin(User, User.id == InventoryAdjustment.actor_user_id)
        .outerjoin(Order, Order.id == InventoryAdjustment.order_id)
        .where(InventoryAdjustment.store_id == store.id, InventoryAdjustment.product_id == product_id)
        .order_by(InventoryAdjustment.id.desc())
        .limit(100)
    ).all()
    return [
        {
            "id": row.id,
            "variant_id": row.variant_id,
            "reason": row.reason,
            "change": row.change,
            "quantity": row.quantity,
            "actor_email": email,
            "order_number": order_number,
            "created_at": row.created_at.isoformat(),
        }
        for row, email, order_number in rows
    ]


@router.get("/stores/{slug}/feeds/meta.csv")
def meta_product_feed(slug: str, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    base = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    currency = store.currency or "USD"
    # Meta and Google reject items without image_link, so photo-less products are left out.
    products = db.scalars(
        select(Product)
        .options(selectinload(Product.variants))
        .where(Product.store_id == store.id, Product.published.is_(True), Product.image_key.is_not(None))
        .order_by(Product.id)
    ).all()
    rows = [["id", "item_group_id", "title", "description", "availability", "condition", "price", "link", "image_link", "brand"]]
    for p in products:
        link, image, description = storefront_url(store, base, p.id), media.public_url(p.image_key), p.description or p.name
        # Same stock rule as checkout: variants carry their own stock, base inventory only counts without variants.
        items = [(f"{p.id}-{v.id}", str(p.id), f"{p.name} - {v.name}", v.inventory, v.price if v.price is not None else p.price) for v in p.variants] or [
            (str(p.id), "", p.name, p.inventory, p.price)
        ]
        for item_id, group, title, stock, price in items:
            rows.append(
                [item_id, group, title, description, "in stock" if stock > 0 else "out of stock", "new", f"{price:.2f} {currency}", link, image, store.name]
            )
    return Response(content=csv_text(rows), media_type="text/csv; charset=utf-8", headers={"Cache-Control": "public, max-age=300"})


@router.get("/stores/{slug}/exports/products.csv")
def export_products(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "view_operations")
    products = db.scalars(select(Product).where(Product.store_id == store.id).order_by(Product.id)).all()
    rows = [["name", "description", "category", "price", "inventory", "published", "image_url", "variants"]]
    rows.extend(
        [
            [
                p.name,
                p.description,
                p.category,
                p.price,
                p.inventory,
                str(p.published).lower(),
                p.pending_image_url or "",
                "; ".join("|".join([v.name, v.sku or "", str(v.price or ""), str(v.inventory)]) for v in p.variants),
            ]
            for p in products
        ]
    )
    audit(db, store, user, "data.exported", "products_csv", len(products))
    db.commit()
    return csv_response(f"{store.slug}-products.csv", [rows])


@router.post("/stores/{slug}/products/import.csv", status_code=201)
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
            if (
                len(name) < 2
                or len(name) > 120
                or price <= 0
                or price > Decimal("99999999.99")
                or price != round(price, 2)
                or inventory < 0
                or inventory > 1000000
            ):
                raise ValueError
            published = row.get("published", "true").lower() not in {"false", "0", "no"}
            image_url = (row.get("image_url") or "")[:500]
            product = Product(
                store_id=store.id,
                name=name,
                description=row.get("description", "")[:1000],
                category=(row.get("category") or "Other")[:80],
                price=price,
                inventory=inventory,
                pending_image_url=image_url or None,
                published=published,
            )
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


@router.get("/stores/{slug}/products/missing-images")
def missing_product_images(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db, "manage_products")
    rows = db.scalars(select(Product).where(Product.store_id == store.id, Product.image_key.is_(None)).order_by(Product.created_at.desc())).all()
    return [
        {"id": product.id, "name": product.name, "pending_image_url": product.pending_image_url, "image_import_error": product.image_import_error}
        for product in rows
    ]
