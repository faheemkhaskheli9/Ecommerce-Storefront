import hashlib
import hmac
import os
import re
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP

from fastapi import Depends, FastAPI, Header, HTTPException, Response, Request
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, joinedload

from database import get_db
from models import EmailOutbox, LoginSession, Notification, Order, OrderItem, OrderLookupAttempt, PasswordResetToken, Product, ProductVariant, Store, User
from schemas import CommerceSettingsUpdate, Credentials, MediaUploadRequest, OrderCreate, PasswordResetConfirm, PasswordResetRequest, ProductCreate, ProductUpdate, StoreCreate, StoreDesignUpdate, StoreUpdate
import media
import uuid

app = FastAPI(title="Marketday Storefront API", version="0.1.0")
origins = [origin.strip() for origin in os.getenv("ALLOWED_ORIGINS", "http://localhost:8788,http://127.0.0.1:8788,http://localhost:8000").split(",") if origin.strip()]
app.add_middleware(CORSMiddleware, allow_origins=origins, allow_credentials=False, allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], allow_headers=["Authorization", "Content-Type"])
PASSWORD_ITERATIONS = 260_000
SESSION_DAYS = 30
SLUG_RESERVED = {"api", "admin", "login", "signup", "assets", "www", "checkout", "orders"}


def utcnow():
    return datetime.now(timezone.utc)


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PASSWORD_ITERATIONS)
    return f"pbkdf2_sha256${PASSWORD_ITERATIONS}${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algorithm, iterations, salt, expected = stored.split("$")
        if algorithm != "pbkdf2_sha256":
            return False
        actual = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), int(iterations)).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def token_digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(authorization: str | None = Header(default=None), db: Session = Depends(get_db)) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Sign in to continue")
    raw_token = authorization[7:].strip()
    session = db.get(LoginSession, token_digest(raw_token)) if raw_token else None
    expires_at = session.expires_at.replace(tzinfo=timezone.utc) if session and session.expires_at.tzinfo is None else (session.expires_at if session else None)
    if not session or expires_at <= utcnow():
        raise HTTPException(401, "Your session expired. Sign in again.")
    user = db.get(User, session.user_id)
    if not user:
        raise HTTPException(401, "Your session is no longer valid")
    return user


def owner_store(slug: str, user: User, db: Session) -> Store:
    store = db.scalar(select(Store).where(Store.slug == slug, Store.owner_id == user.id))
    if not store:
        raise HTTPException(404, "Store not found")
    return store


def product_payload(product: Product):
    return {"id": product.id, "name": product.name, "description": product.description, "category": product.category,
            "price": float(product.price), "inventory": product.inventory, "image_url": media.public_url(product.image_key) if product.image_key else None,
            "image_key": product.image_key, "published": product.published, "variants": [{"id": v.id, "name": v.name, "sku": v.sku, "price": float(v.price) if v.price is not None else None, "inventory": v.inventory} for v in product.variants]}


def store_payload(store: Store, include_products=False):
    result = {"id": store.id, "name": store.name, "slug": store.slug, "description": store.description,
              "template": store.template, "palette": store.palette, "currency": store.currency,
              "shipping_fee": float(store.shipping_fee or 0), "tax_rate": float(store.tax_rate or 0),
              "discount_code": store.discount_code, "discount_percent": float(store.discount_percent or 0),
              "seo_title": store.seo_title or "", "seo_description": store.seo_description or ""}
    if include_products:
        result["products"] = [product_payload(p) for p in store.products if p.published]
        result["categories"] = sorted({p.category for p in store.products if p.published})
    return result


def queue_email(db: Session, event_key: str, recipient: str, subject: str, body: str):
    if recipient:
        db.add(EmailOutbox(event_key=event_key, recipient=recipient, subject=subject, body=body))


def validate_variant_options(variants) -> None:
    names = [variant.name.strip().casefold() for variant in variants]
    skus = [variant.sku.strip().casefold() for variant in variants if variant.sku and variant.sku.strip()]
    if len(names) != len(set(names)):
        raise HTTPException(422, "Each product option must have a unique name")
    if len(skus) != len(set(skus)):
        raise HTTPException(422, "Each product option must have a unique SKU")


@app.get("/health")
def health(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok", "database": "ready"}


@app.post("/auth/register", status_code=201)
def register(data: Credentials, response: Response, db: Session = Depends(get_db)):
    if db.scalar(select(User.id).where(User.email == data.email)):
        raise HTTPException(409, "An account with this email already exists")
    user = User(email=data.email, password_hash=hash_password(data.password))
    db.add(user)
    db.flush()
    raw_token = secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=token_digest(raw_token), user_id=user.id, expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "user": {"id": user.id, "email": user.email}}


@app.post("/auth/login")
def login(data: Credentials, response: Response, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.email == data.email))
    if not user or not verify_password(data.password, user.password_hash):
        raise HTTPException(401, "Email or password is incorrect")
    raw_token = secrets.token_urlsafe(32)
    db.add(LoginSession(token_hash=token_digest(raw_token), user_id=user.id, expires_at=utcnow() + timedelta(days=SESSION_DAYS)))
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "user": {"id": user.id, "email": user.email}}



@app.post("/auth/password-reset/request")
def request_password_reset(data: PasswordResetRequest, db: Session = Depends(get_db)):
    """Queue a one-time reset link without revealing whether the email is registered."""
    generic = {"message": "If an account exists for that email, a reset link will be sent."}
    user = db.scalar(select(User).where(User.email == data.email))
    if not user:
        return generic
    now = utcnow()
    cutoff = now - timedelta(minutes=1)
    recent = db.scalar(
        select(EmailOutbox.id).where(
            EmailOutbox.event_key.like(f"password-reset:{user.id}:%"),
            EmailOutbox.created_at >= cutoff,
        ).limit(1)
    )
    if recent:
        return generic
    raw_token = secrets.token_urlsafe(32)
    db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.id,
        PasswordResetToken.used_at.is_(None),
    ).update({PasswordResetToken.used_at: now})
    db.add(PasswordResetToken(
        token_hash=token_digest(raw_token),
        user_id=user.id,
        expires_at=now + timedelta(minutes=30),
    ))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    queue_email(
        db,
        f"password-reset:{user.id}:{int(now.timestamp() // 60)}",
        user.email,
        "Reset your Marketday password",
        f"Reset your Marketday password within 30 minutes: {app_url}/reset-password.html?token={raw_token}",
    )
    db.commit()
    return generic


@app.post("/auth/password-reset/confirm", status_code=204)
def confirm_password_reset(data: PasswordResetConfirm, db: Session = Depends(get_db)):
    token = db.get(PasswordResetToken, token_digest(data.token))
    expires = token.expires_at.replace(tzinfo=timezone.utc) if token and token.expires_at.tzinfo is None else (token.expires_at if token else None)
    if not token or token.used_at or expires <= utcnow():
        raise HTTPException(400, "This reset link is invalid or expired. Request a new one.")
    user = db.get(User, token.user_id)
    if not user:
        raise HTTPException(400, "This reset link is invalid or expired. Request a new one.")
    token.used_at = utcnow()
    user.password_hash = hash_password(data.new_password)
    db.query(LoginSession).filter(LoginSession.user_id == user.id).delete()
    db.commit()
    return Response(status_code=204)


@app.get("/auth/me")
def me(user: User = Depends(current_user)):
    return {"id": user.id, "email": user.email}


@app.post("/auth/logout", status_code=204)
def logout(authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    if authorization and authorization.startswith("Bearer "):
        db.query(LoginSession).filter(LoginSession.token_hash == token_digest(authorization[7:].strip())).delete()
        db.commit()
    return Response(status_code=204)


@app.get("/stores")
def list_stores(user: User = Depends(current_user), db: Session = Depends(get_db)):
    stores = db.scalars(select(Store).where(Store.owner_id == user.id).order_by(Store.id)).all()
    return [store_payload(store) for store in stores]


@app.post("/stores", status_code=201)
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


@app.get("/stores/{slug}")
def public_store(slug: str, db: Session = Depends(get_db)):
    store = db.scalars(select(Store).options(joinedload(Store.products)).where(Store.slug == slug.lower())).unique().first()
    if not store:
        raise HTTPException(404, "This store could not be found")
    result = store_payload(store, include_products=True)
    result.pop("discount_code", None)
    for item in result["products"]:
        item.pop("image_key", None)
        for variant in item.get("variants", []):
            variant.pop("sku", None)
    return result


@app.patch("/stores/{slug}/design")
def update_store_design(slug: str, data: StoreDesignUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    store.template = data.template
    store.palette = data.palette
    db.commit()
    db.refresh(store)
    return store_payload(store)


@app.patch("/stores/{slug}")
def update_store(slug: str, data: StoreUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    store.name = data.name.strip()
    store.description = data.description.strip()
    db.commit()
    db.refresh(store)
    return store_payload(store)


@app.patch("/stores/{slug}/settings")
def update_store_settings(slug: str, data: CommerceSettingsUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    if data.discount_percent > 0 and not data.discount_code:
        raise HTTPException(422, "Set a discount code when the discount is greater than zero")
    if data.slug is not None:
        if data.slug in SLUG_RESERVED:
            raise HTTPException(422, "Choose another store URL")
        if db.scalar(select(Store.id).where(Store.slug == data.slug, Store.id != store.id)):
            raise HTTPException(409, "That store URL is already taken")
    for key, value in data.model_dump().items():
        if value is None:
            continue
        setattr(store, key, value.strip() if isinstance(value, str) else value)
    if store.discount_code:
        store.discount_code = store.discount_code.upper()
    db.commit()
    db.refresh(store)
    return store_payload(store)


@app.get("/stores/{slug}/notifications")
def merchant_notifications(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    rows = db.scalars(select(Notification).where(Notification.store_id == store.id).order_by(Notification.created_at.desc()).limit(50)).all()
    return [{"id": row.id, "kind": row.kind, "title": row.title, "body": row.body,
             "is_read": row.is_read, "created_at": row.created_at.isoformat()} for row in rows]


@app.patch("/stores/{slug}/notifications/read")
def mark_notifications_read(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    db.query(Notification).filter(Notification.store_id == store.id, Notification.is_read.is_(False)).update({Notification.is_read: True})
    db.commit()
    return {"marked_read": True}


@app.get("/stores/{slug}/products")
def store_products(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    products = db.scalars(select(Product).where(Product.store_id == store.id).order_by(Product.created_at.desc())).all()
    return [product_payload(product) for product in products]


@app.post("/stores/{slug}/media/upload-url")
def media_upload_url(slug: str, data: MediaUploadRequest, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    extension = media.CONTENT_TYPES[data.content_type]
    key = f"products/{store.id}/{uuid.uuid4().hex}.{extension}"
    return {"key": key, **media.create_upload(key, data.content_type, data.size)}


@app.put("/media/local/{key:path}")
async def local_media_upload(key: str, request: Request, content_type: str, size: int, expires: int, token: str):
    if media.r2_configured() or not media.valid_media_key(key) or size < 1 or size > media.MAX_IMAGE_BYTES or media.local_content_type(key) != content_type or not media.verify_local_upload(key, content_type, size, expires, token):
        raise HTTPException(403, "Upload link is invalid or expired")
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > media.MAX_IMAGE_BYTES:
            raise HTTPException(413, "Image must be smaller than 2 MB")
    if not chunks or len(chunks) != size:
        raise HTTPException(400, "Uploaded image size does not match the signed upload link")
    media.save_local(key, bytes(chunks))
    return {"uploaded": True}


@app.get("/media/{key:path}")
def serve_local_media(key: str):
    if media.r2_configured() or not media.valid_media_key(key):
        raise HTTPException(404, "Image not found")
    path = media.LOCAL_MEDIA_ROOT / key
    if not path.is_file():
        raise HTTPException(404, "Image not found")
    return FileResponse(path, media_type=media.local_content_type(key), headers={"Cache-Control": "public, max-age=86400"})


@app.post("/stores/{slug}/products", status_code=201)
def create_product(slug: str, data: ProductCreate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    validate_variant_options(data.variants)
    if data.image_key and (not media.valid_key_for_store(data.image_key, store.id) or not media.object_exists(data.image_key)):
        raise HTTPException(422, "Upload a valid product image for this store first")
    payload = data.model_dump(exclude={"variants"})
    product = Product(store_id=store.id, **payload)
    db.add(product)
    db.flush()
    for variant_data in data.variants:
        product.variants.append(ProductVariant(**variant_data.model_dump()))
    db.commit()
    db.refresh(product)
    return product_payload(product)


@app.put("/stores/{slug}/products/{product_id}")
def update_product(slug: str, product_id: int, data: ProductUpdate, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    product = db.scalar(select(Product).where(Product.id == product_id, Product.store_id == store.id))
    if not product:
        raise HTTPException(404, "Product not found")
    if data.image_key and (not media.valid_key_for_store(data.image_key, store.id) or not media.object_exists(data.image_key)):
        raise HTTPException(422, "Upload a valid product image for this store first")
    for key, value in data.model_dump(exclude={"variants"}).items():
        setattr(product, key, value)
    if data.variants is not None:
        validate_variant_options(data.variants)
        existing = {variant.name.casefold(): variant for variant in product.variants}
        for variant_data in data.variants:
            key = variant_data.name.casefold()
            variant = existing.get(key)
            if variant:
                for field, value in variant_data.model_dump().items():
                    setattr(variant, field, value)
            else:
                product.variants.append(ProductVariant(**variant_data.model_dump()))
    db.commit()
    db.refresh(product)
    return product_payload(product)


@app.delete("/stores/{slug}/products/{product_id}", status_code=204)
def delete_product(slug: str, product_id: int, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    product = db.scalar(select(Product).where(Product.id == product_id, Product.store_id == store.id))
    if not product:
        raise HTTPException(404, "Product not found")
    db.delete(product)
    db.commit()
    return Response(status_code=204)


@app.post("/stores/{slug}/orders", status_code=201)
def place_order(slug: str, data: OrderCreate, db: Session = Depends(get_db)):
    store = db.scalar(select(Store).where(Store.slug == slug.lower()).with_for_update())
    if not store:
        raise HTTPException(404, "This store could not be found")
    if data.idempotency_key:
        previous = db.scalar(select(Order).where(Order.store_id == store.id, Order.idempotency_key == data.idempotency_key))
        if previous:
            return {"order_number": previous.order_number, "status": previous.status,
                    "subtotal": float(previous.subtotal), "shipping": float(previous.shipping),
                    "tax": float(previous.tax), "discount": float(previous.discount),
                    "total": float(previous.total), "currency": previous.currency,
                    "payment_method": "cash_on_delivery", "message": "This order was already received."}
    quantities = {}
    for line in data.items:
        key = (line.product_id, line.variant_id)
        quantities[key] = quantities.get(key, 0) + line.quantity
    product_ids = {product_id for product_id, _ in quantities}
    products = db.scalars(
        select(Product).where(Product.store_id == store.id, Product.id.in_(product_ids), Product.published.is_(True)).with_for_update()
    ).all()
    by_id = {product.id: product for product in products}
    if len(by_id) != len(product_ids):
        raise HTTPException(422, "One or more products are unavailable")
    variant_ids = {variant_id for _, variant_id in quantities if variant_id is not None}
    variants = db.scalars(
        select(ProductVariant).where(ProductVariant.id.in_(variant_ids)).with_for_update()
    ).all() if variant_ids else []
    by_variant = {variant.id: variant for variant in variants}
    variants_by_product = {}
    for variant in db.scalars(select(ProductVariant).where(ProductVariant.product_id.in_(product_ids)).with_for_update()).all():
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
        price = (variant.price if variant and variant.price is not None else product.price)
        if stock < quantity:
            label = f"{product.name} ({variant.name})" if variant else product.name
            raise HTTPException(409, f"Not enough stock for {label}")
        line_prices[(product_id, variant_id)] = price
    subtotal = sum(
        (Decimal(line_prices[key]) * quantity for key, quantity in quantities.items()),
        Decimal("0.00"),
    ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    discount = Decimal("0.00")
    if data.discount_code:
        if not store.discount_code or data.discount_code.strip().upper() != store.discount_code.upper():
            raise HTTPException(422, "That discount code is not valid")
        discount = (subtotal * Decimal(store.discount_percent) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    shipping = Decimal(store.shipping_fee or 0).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    taxable = max(Decimal("0.00"), subtotal - discount)
    tax = (taxable * Decimal(store.tax_rate or 0) / Decimal("100")).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total = (taxable + tax + shipping).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    order = Order(store_id=store.id, order_number=secrets.token_hex(4).upper(), idempotency_key=data.idempotency_key, buyer_name=data.buyer_name.strip(), buyer_email=data.buyer_email.strip().lower(), buyer_phone=data.buyer_phone.strip(), delivery_address=data.delivery_address.strip(), subtotal=subtotal, shipping=shipping, tax=tax, discount=discount, currency=store.currency, total=total, status="pending")
    for (product_id, variant_id), quantity in quantities.items():
        product = by_id[product_id]
        variant = by_variant.get(variant_id) if variant_id is not None else None
        label = f"{product.name} — {variant.name}" if variant else product.name
        order.items.append(OrderItem(product_id=product.id, variant_id=variant.id if variant else None, product_name=label, quantity=quantity, unit_price=line_prices[(product_id, variant_id)]))
        if variant:
            variant.inventory -= quantity
        else:
            product.inventory -= quantity
    db.add(order)
    db.flush()
    db.add(Notification(store_id=store.id, order_id=order.id, kind="new_order", title=f"New order #{order.order_number}", body=f"{order.buyer_name} placed an order for {store.currency} {total:.2f}."))
    queue_email(db, f"order:{order.order_number}:customer-confirmation", order.buyer_email,
                f"Order {order.order_number} received",
                f"Hello {order.buyer_name},\\n\\nYour order from {store.name} was received. Total: {store.currency} {total:.2f}. Payment is due on delivery.\\n\\nOrder number: {order.order_number}")
    owner_email = db.scalar(select(User.email).where(User.id == store.owner_id))
    queue_email(db, f"order:{order.order_number}:merchant-notification", owner_email or "",
                f"New order {order.order_number} at {store.name}",
                f"{order.buyer_name} placed a new order for {store.currency} {total:.2f}. Sign in to Marketday to review and fulfill it.")
    db.commit()
    db.refresh(order)
    return {"order_number": order.order_number, "status": order.status, "subtotal": float(order.subtotal), "shipping": float(order.shipping), "tax": float(order.tax), "discount": float(order.discount), "total": float(order.total), "currency": order.currency, "payment_method": "cash_on_delivery", "message": "Order received. Payment is due on delivery."}


@app.get("/stores/{slug}/orders")
def merchant_orders(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    orders = db.scalars(select(Order).options(joinedload(Order.items)).where(Order.store_id == store.id).order_by(Order.created_at.desc())).unique().all()
    return [{"order_number": order.order_number, "buyer_name": order.buyer_name, "buyer_email": order.buyer_email,
             "address": order.delivery_address, "status": order.status, "total": float(order.total), "currency": order.currency,
             "created_at": order.created_at.isoformat(),
             "items": [{"name": item.product_name, "quantity": item.quantity, "unit_price": float(item.unit_price)} for item in order.items]} for order in orders]


@app.patch("/stores/{slug}/orders/{order_number}")
def update_order_status(slug: str, order_number: str, status: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    transitions = {"pending": {"confirmed", "cancelled"}, "confirmed": {"packed", "cancelled"},
                   "packed": {"shipped", "cancelled"}, "shipped": {"completed"},
                   "completed": set(), "cancelled": set()}
    if status not in transitions:
        raise HTTPException(422, "Unsupported order status")
    store = owner_store(slug, user, db)
    order = db.scalar(select(Order).where(Order.store_id == store.id, Order.order_number == order_number))
    if not order:
        raise HTTPException(404, "Order not found")
    if status != order.status and status not in transitions[order.status]:
        raise HTTPException(409, f"An order cannot move from {order.status} to {status}")
    if status == "cancelled" and order.status != "cancelled":
        product_ids = {item.product_id for item in order.items if item.product_id is not None}
        variant_ids = {item.variant_id for item in order.items if item.variant_id is not None}
        restock = db.scalars(select(Product).where(Product.store_id == store.id, Product.id.in_(product_ids)).with_for_update()).all() if product_ids else []
        restock_variants = db.scalars(select(ProductVariant).where(ProductVariant.id.in_(variant_ids)).with_for_update()).all() if variant_ids else []
        by_id = {product.id: product for product in restock}
        by_variant = {variant.id: variant for variant in restock_variants}
        for item in order.items:
            if item.variant_id in by_variant:
                by_variant[item.variant_id].inventory += item.quantity
            elif item.variant_id is None and item.product_id in by_id:
                by_id[item.product_id].inventory += item.quantity
    changed = status != order.status
    order.status = status
    if changed:
        db.add(Notification(store_id=store.id, order_id=order.id, kind="order_status", title=f"Order #{order.order_number} updated", body=f"Order status changed to {status}.", is_read=False))
        queue_email(db, f"order:{order.order_number}:status:{status}", order.buyer_email,
                    f"Order {order.order_number} update",
                    f"Hello {order.buyer_name},\n\nYour order from {store.name} is now {status}. Sign in to contact the store if you have questions.")
    db.commit()
    return {"order_number": order.order_number, "status": order.status}


def record_order_lookup_attempt(store_id: int, request: Request, db: Session) -> None:
    remote = request.client.host if request.client else "unknown"
    signing_key = os.getenv("MEDIA_SIGNING_KEY", "local-development-order-lookup-key").encode()
    client_hash = hmac.new(signing_key, f"{store_id}:{remote}".encode(), hashlib.sha256).hexdigest()
    now = utcnow()
    window_start = now - timedelta(minutes=15)
    day_ago = now - timedelta(days=1)
    db.query(OrderLookupAttempt).filter(
        OrderLookupAttempt.store_id == store_id,
        OrderLookupAttempt.client_hash == client_hash,
        OrderLookupAttempt.attempted_at < day_ago,
    ).delete(synchronize_session=False)
    attempts = db.scalar(
        select(func.count(OrderLookupAttempt.id)).where(
            OrderLookupAttempt.store_id == store_id,
            OrderLookupAttempt.client_hash == client_hash,
            OrderLookupAttempt.attempted_at >= window_start,
        )
    ) or 0
    if attempts >= 10:
        db.rollback()
        raise HTTPException(429, "Too many order lookup attempts. Try again in 15 minutes.", headers={"Retry-After": "900"})
    db.add(OrderLookupAttempt(store_id=store_id, client_hash=client_hash, attempted_at=now))
    db.commit()


@app.get("/stores/{slug}/orders/track")
def track_customer_order(
    slug: str,
    order_number: str,
    email: str,
    phone: str,
    request: Request,
    db: Session = Depends(get_db),
):
    """Return limited order progress after matching all customer-provided identifiers."""
    store = db.scalar(select(Store).where(Store.slug == slug.lower()))
    if not store:
        raise HTTPException(404, "This store could not be found")
    record_order_lookup_attempt(store.id, request, db)
    normalized_number = order_number.strip().upper()
    order = db.scalars(
        select(Order)
        .join(Store, Order.store_id == Store.id)
        .options(joinedload(Order.items))
        .where(
            Order.store_id == store.id,
            Order.order_number == normalized_number,
            Order.buyer_email == email.strip().lower(),
            Order.buyer_phone == phone.strip(),
        )
    ).unique().first()
    if not order:
        # Keep the response identical for unknown shops and mismatched credentials.
        raise HTTPException(404, "Order could not be found. Check the details and try again.")
    return {
        "order_number": order.order_number,
        "status": order.status,
        "created_at": order.created_at.isoformat(),
        "currency": order.currency,
        "total": float(order.total),
        "items": [
            {"name": item.product_name, "quantity": item.quantity}
            for item in order.items
        ],
    }


@app.get("/stores/{slug}/analytics")
def store_analytics(slug: str, user: User = Depends(current_user), db: Session = Depends(get_db)):
    store = owner_store(slug, user, db)
    order_count = db.scalar(select(func.count(Order.id)).where(Order.store_id == store.id)) or 0
    sales = db.scalar(
        select(func.coalesce(func.sum(Order.total), 0)).where(
            Order.store_id == store.id,
            Order.status == "completed",
        )
    ) or 0
    completed_count = db.scalar(
        select(func.count(Order.id)).where(Order.store_id == store.id, Order.status == "completed")
    ) or 0
    top_products = db.execute(
        select(
            OrderItem.product_name,
            func.sum(OrderItem.quantity).label("units"),
            func.sum(OrderItem.quantity * OrderItem.unit_price).label("sales"),
        )
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.store_id == store.id, Order.status == "completed")
        .group_by(OrderItem.product_name)
        .order_by(func.sum(OrderItem.quantity).desc())
        .limit(5)
    ).all()
    return {
        "currency": store.currency,
        "order_count": int(order_count),
        "completed_order_count": int(completed_count),
        "gross_sales": float(sales),
        "top_products": [
            {"name": name, "units_sold": int(units), "sales": float(product_sales)}
            for name, units, product_sales in top_products
        ],
    }
