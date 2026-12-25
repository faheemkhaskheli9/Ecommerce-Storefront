"""Routes for the customers area, moved verbatim from main.py (issue #57)."""
import os
import secrets
from datetime import timedelta
from fastapi import APIRouter, Depends, Header, HTTPException, Response, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from database import get_db
from models import AuthAttempt, Customer, CustomerAddress, CustomerFavorite, CustomerToken, Order, Product
from schemas import ADDRESS_FIELDS, Credentials, CustomerAddressInput, CustomerRegister, EmailVerificationConfirm, FavoritesInput, PasswordResetConfirm, PasswordResetRequest, strip_controls
import main
from main import address_payload, buyer_order_history, clear_other_defaults, current_customer, customer_payload, hash_password, ip_bucket, issue_customer_session, owned_address, queue_customer_verification, queue_email, record_auth_attempts, spend_customer_token, token_digest, utcnow, verify_password

router = APIRouter()


@router.post("/stores/{slug}/customers/register", status_code=201)
def customer_register(slug: str, data: CustomerRegister, request: Request, response: Response, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    record_auth_attempts(db, main.enforce_auth_limit(db, "cust-register-ip", f"{store.id}|{ip_bucket(main.client_ip(request))}"))
    if db.scalar(select(Customer.id).where(Customer.store_id == store.id, Customer.email == data.email)):
        raise HTTPException(409, "An account with this email already exists at this shop")
    customer = Customer(store_id=store.id, email=data.email, password_hash=hash_password(data.password),
                        name=strip_controls(data.name).strip())
    db.add(customer)
    db.flush()
    raw_token = issue_customer_session(db, customer)
    queue_customer_verification(db, store, customer)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "customer": customer_payload(customer)}


@router.post("/stores/{slug}/customers/login")
def customer_login(slug: str, data: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    ip = ip_bucket(main.client_ip(request))
    keys = [main.enforce_auth_limit(db, "cust-login-ip", f"{store.id}|{ip}"),
            main.enforce_auth_limit(db, "cust-login-email-ip", f"{store.id}|{data.email}|{ip}")]
    customer = db.scalar(select(Customer).where(Customer.store_id == store.id, Customer.email == data.email))
    if not customer or not verify_password(data.password, customer.password_hash):
        record_auth_attempts(db, *keys)
        raise HTTPException(401, "Email or password is incorrect")
    db.query(AuthAttempt).filter(AuthAttempt.key_hash == keys[1]).delete(synchronize_session=False)
    raw_token = issue_customer_session(db, customer)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"token": raw_token, "customer": customer_payload(customer)}


@router.post("/stores/{slug}/customers/logout", status_code=204)
def customer_logout(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    if authorization and authorization.startswith("Bearer "):
        db.query(CustomerToken).filter(CustomerToken.token_hash == token_digest(authorization[7:].strip()),
                                       CustomerToken.purpose == "session").delete()
        db.commit()
    return Response(status_code=204)


@router.get("/stores/{slug}/customers/me")
def customer_me(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    return customer_payload(current_customer(store, authorization, db))


@router.post("/stores/{slug}/customers/email-verification/request", status_code=202)
def customer_request_verification(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    if not customer.email_verified_at:
        record_auth_attempts(db, main.enforce_auth_limit(db, "cust-verify", str(customer.id)))
        queue_customer_verification(db, store, customer)
        db.commit()
    return {"message": "Check your inbox for a link to confirm your email address."}


@router.post("/stores/{slug}/customers/email-verification/confirm")
def customer_confirm_verification(slug: str, data: EmailVerificationConfirm, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = spend_customer_token(db, data.token, "verify", store)
    customer.email_verified_at = customer.email_verified_at or utcnow()
    # The link proved control of the address, so past guest orders placed with it are now this account's.
    claimed = db.scalar(select(func.count(Order.id)).where(Order.store_id == store.id, Order.buyer_email == customer.email)) or 0
    db.commit()
    return {"customer": customer_payload(customer), "claimed_orders": int(claimed)}


@router.post("/stores/{slug}/customers/password-reset/request", status_code=202)
def customer_request_password_reset(slug: str, data: PasswordResetRequest, request: Request, db: Session = Depends(get_db)):
    """Queue a one-time reset link without revealing whether the email has an account at this shop."""
    store = main.public_store_or_404(slug, db)
    record_auth_attempts(db, main.enforce_auth_limit(db, "cust-reset-ip", f"{store.id}|{ip_bucket(main.client_ip(request))}"),
                         main.enforce_auth_limit(db, "cust-reset-email", f"{store.id}|{data.email}"))
    generic = {"message": "If an account exists for that email, a reset link will be sent."}
    customer = db.scalar(select(Customer).where(Customer.store_id == store.id, Customer.email == data.email))
    if not customer:
        return generic
    raw_token = secrets.token_urlsafe(32)
    db.query(CustomerToken).filter(CustomerToken.customer_id == customer.id, CustomerToken.purpose == "reset",
                                  CustomerToken.used_at.is_(None)).update({CustomerToken.used_at: utcnow()})
    db.add(CustomerToken(token_hash=token_digest(raw_token), customer_id=customer.id, purpose="reset",
                         expires_at=utcnow() + timedelta(minutes=30)))
    app_url = os.getenv("PUBLIC_APP_URL", "http://localhost:8788").rstrip("/")
    queue_email(db, f"customer-reset:{customer.id}:{token_digest(raw_token)[:32]}", customer.email,
                f"Reset your password for {store.name}",
                f"Reset your {store.name} password within 30 minutes: "
                f"{app_url}/store.html?slug={store.slug}#customer_reset={raw_token}")
    db.commit()
    return generic


@router.post("/stores/{slug}/customers/password-reset/confirm", status_code=204)
def customer_confirm_password_reset(slug: str, data: PasswordResetConfirm, db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = spend_customer_token(db, data.token, "reset", store)
    customer.password_hash = hash_password(data.new_password)
    customer.email_verified_at = customer.email_verified_at or utcnow()  # the reset link proved control of the address
    # Revoke every session: a reset is also how a buyer kicks out whoever had their old password.
    db.query(CustomerToken).filter(CustomerToken.customer_id == customer.id, CustomerToken.purpose == "session").delete()
    db.commit()
    return Response(status_code=204)


@router.get("/stores/{slug}/customers/orders")
def customer_orders(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db, require_verified=True)
    return buyer_order_history(db, store.id, customer.email)


@router.get("/stores/{slug}/customers/addresses")
def list_customer_addresses(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    return {"addresses": [address_payload(a) for a in customer.addresses]}


@router.post("/stores/{slug}/customers/addresses", status_code=201)
def create_customer_address(slug: str, data: CustomerAddressInput, authorization: str | None = Header(default=None),
                            db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    if len(customer.addresses) >= 10:
        raise HTTPException(409, "You can save up to 10 addresses. Delete one first.")
    address = CustomerAddress(customer_id=customer.id, label=data.label, recipient_name=data.recipient_name,
                              phone=data.phone, address=data.address, **data.model_dump(include=set(ADDRESS_FIELDS)),
                              is_default=data.is_default or not customer.addresses)
    db.add(address)
    db.flush()
    if address.is_default:
        clear_other_defaults(db, customer, address)
    db.commit()
    return address_payload(address)


@router.put("/stores/{slug}/customers/addresses/{address_id}")
def update_customer_address(slug: str, address_id: int, data: CustomerAddressInput,
                            authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    address = owned_address(db, customer, address_id)
    address.label, address.recipient_name = data.label, data.recipient_name
    address.phone, address.address = data.phone, data.address
    for f in ADDRESS_FIELDS:  # PUT is a full replace: omitted parts are cleared, like label
        setattr(address, f, getattr(data, f))
    # The last remaining address stays the default; unsetting the only one would leave checkout nothing to prefill.
    address.is_default = data.is_default or len(customer.addresses) == 1
    if address.is_default:
        clear_other_defaults(db, customer, address)
    db.commit()
    return address_payload(address)


@router.delete("/stores/{slug}/customers/addresses/{address_id}", status_code=204)
def delete_customer_address(slug: str, address_id: int, authorization: str | None = Header(default=None),
                            db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    address = owned_address(db, customer, address_id)
    was_default = address.is_default
    db.delete(address)
    db.flush()
    if was_default:
        promoted = db.scalar(select(CustomerAddress).where(CustomerAddress.customer_id == customer.id).order_by(CustomerAddress.id))
        if promoted:
            promoted.is_default = True
    db.commit()
    return Response(status_code=204)


@router.get("/stores/{slug}/customers/favorites")
def list_customer_favorites(slug: str, authorization: str | None = Header(default=None), db: Session = Depends(get_db)):
    store = main.public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    # Joining Product hides saved products that were unpublished or deleted since they were saved.
    return {"product_ids": sorted(db.scalars(
        select(CustomerFavorite.product_id).join(Product, Product.id == CustomerFavorite.product_id)
        .where(CustomerFavorite.customer_id == customer.id, Product.store_id == store.id, Product.published.is_(True))))}


@router.put("/stores/{slug}/customers/favorites")
def sync_customer_favorites(slug: str, data: FavoritesInput, authorization: str | None = Header(default=None),
                            db: Session = Depends(get_db)):
    """Replace the account's saved products with the browser's list, or union the two at sign-in."""
    store = main.public_store_or_404(slug, db)
    customer = current_customer(store, authorization, db)
    saved = set(db.scalars(select(CustomerFavorite.product_id).where(CustomerFavorite.customer_id == customer.id)))
    wanted = set(data.product_ids) | saved if data.merge else set(data.product_ids)
    # Products of another store, unpublished ones and deleted ones simply drop out of the list.
    keep = set(db.scalars(select(Product.id).where(Product.store_id == store.id, Product.published.is_(True),
                                                   Product.id.in_(wanted))))
    if len(keep) > 200:  # a merge can exceed the per-request cap; newest products win
        keep = set(sorted(keep, reverse=True)[:200])
    if saved - keep:
        db.query(CustomerFavorite).filter(CustomerFavorite.customer_id == customer.id,
                                          CustomerFavorite.product_id.in_(saved - keep)).delete(synchronize_session=False)
    db.add_all([CustomerFavorite(customer_id=customer.id, product_id=pid) for pid in keep - saved])
    db.commit()
    return {"product_ids": sorted(keep)}
