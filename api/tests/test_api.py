import media
import json
import os
import pytest
import email_worker
import main as api_main
from datetime import datetime, timedelta, timezone
from unittest import mock
from models import AbandonedCart, AuthAttempt, CartReminderLog, CartReminderSuppression, CartUnsubscribeToken, EmailOutbox, Notification, Order, Product, ProductVariant, Store
from sqlalchemy import delete, func, select
from conftest import merchant, product, store, verification_token, verify_email


def test_registration_login_and_shop_onboarding(client):
    headers = merchant(client)
    assert client.get("/auth/me", headers=headers).json()["email"] == "owner@example.com"
    assert client.post("/auth/register", json={"email": "owner@example.com", "password": "correct-horse-30"}).status_code == 409
    shop = store(client, headers)
    assert shop["slug"] == "sunday-goods"
    assert client.post("/auth/logout", headers=headers).status_code == 204
    assert client.get("/stores", headers=headers).status_code == 401
    response = client.post("/auth/login", json={"email": "OWNER@example.com", "password": "correct-horse-30"})
    assert response.status_code == 200


def test_public_catalog_and_tenant_isolation(client):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    public = client.get(f"/stores/{shop['slug']}")
    assert public.status_code == 200
    assert public.json()["products"][0]["id"] == item["id"]
    assert client.get(f"/stores/{shop['slug']}/products", headers=stranger).status_code == 404
    assert client.post(f"/stores/{shop['slug']}/products", headers=stranger, json={"name": "Stolen", "price": "1.00"}).status_code == 404


def test_store_owner_can_save_public_design_and_invalid_choices_are_rejected(client):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}/design"
    choice = {"template": "editorial", "palette": "ocean"}
    assert client.patch(path, headers=stranger, json=choice).status_code == 404
    assert client.patch(path, headers=owner, json={"template": "neon", "palette": "ocean"}).status_code == 422
    saved = client.patch(path, headers=owner, json=choice)
    assert saved.status_code == 200
    assert saved.json()["template"] == "editorial"
    assert saved.json()["palette"] == "ocean"
    public = client.get(f"/stores/{shop['slug']}").json()
    assert public["template"] == "editorial" and public["palette"] == "ocean"


def test_customer_order_uses_database_price_and_updates_stock(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="19.95", inventory=3)
    payload = {"buyer_name": "Ayesha Malik", "buyer_email": "ayesha@example.com", "buyer_phone": "123", "delivery_address": "12 Garden Road, Karachi", "items": [{"product_id": item["id"], "quantity": 2}]}
    result = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert result.status_code == 201, result.text
    assert result.json()["total"] == 39.9
    assert result.json()["payment_method"] == "cash_on_delivery"
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["inventory"] == 1
    headers = owner
    orders = client.get(f"/stores/{shop['slug']}/orders", headers=headers)
    assert orders.status_code == 200 and orders.json()["items"][0]["buyer_name"] == "Ayesha Malik"


def test_order_rejects_out_of_stock_and_products_cannot_cross_stores(client):
    owner = merchant(client)
    first = store(client, owner, "First Shop", "first-shop")
    second = store(client, owner, "Second Shop", "second-shop")
    item = product(client, owner, first["slug"], inventory=1)
    payload = {"buyer_name": "Buyer Name", "buyer_email": "buyer@example.com", "delivery_address": "9 Main Street", "items": [{"product_id": item["id"], "quantity": 2}]}
    assert client.post(f"/stores/{first['slug']}/orders", json=payload).status_code == 409
    payload["items"][0]["quantity"] = 1
    assert client.post(f"/stores/{second['slug']}/orders", json=payload).status_code == 422


def test_slug_and_price_validation(client):
    headers = merchant(client)
    assert client.post("/stores", headers=headers, json={"name": "Admin", "slug": "admin"}).status_code == 422
    shop = store(client, headers)
    bad = client.post(f"/stores/{shop['slug']}/products", headers=headers, json={"name": "Invalid price", "price": "-4.00"})
    assert bad.status_code == 422
    too_many_decimals = client.post(f"/stores/{shop['slug']}/products", headers=headers, json={"name": "Invalid price", "price": "3.999"})
    assert too_many_decimals.status_code == 422
    bad_image = client.post(f"/stores/{shop['slug']}/products", headers=headers, json={"name": "Unsafe image", "price": "3.99", "image_key": "products/1/unsafe.svg"})
    assert bad_image.status_code == 422


def test_photo_upload_is_store_scoped_and_kept_out_of_database(client, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "LOCAL_MEDIA_ROOT", tmp_path)
    owner = merchant(client)
    stranger = merchant(client, "stranger@example.com")
    shop = store(client, owner)
    upload_request = {"content_type": "image/jpeg", "size": 4}
    assert client.post(f"/stores/{shop['slug']}/media/upload-url", headers=stranger, json=upload_request).status_code == 404
    ticket = client.post(f"/stores/{shop['slug']}/media/upload-url", headers=owner, json=upload_request)
    assert ticket.status_code == 200
    data = ticket.json()
    assert data["upload_method"] == "PUT"
    uploaded = client.put(data["upload_url"], content=b"jpeg", headers=data["upload_headers"])
    assert uploaded.status_code == 200
    saved = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Linen bag", "price": "12.00", "image_key": data["key"]})
    assert saved.status_code == 201, saved.text
    assert saved.json()["image_url"].endswith(data["key"])
    assert "image_data" not in saved.json()
    assert client.get(saved.json()["image_url"].replace("http://127.0.0.1:8000", "")).status_code == 200
    oversized = client.put(data["upload_url"], content=b"x" * (media.MAX_IMAGE_BYTES + 1), headers=data["upload_headers"])
    assert oversized.status_code == 413
    other_shop = store(client, owner, "Other Shop", "other-shop")
    assert client.post(f"/stores/{other_shop['slug']}/products", headers=owner, json={"name": "Wrong store", "price": "2.00", "image_key": data["key"]}).status_code == 422


def test_owner_can_advance_order_status_but_another_tenant_cannot(client):
    headers = merchant(client)
    shop = store(client, headers)
    item = product(client, headers, shop["slug"])
    payload = {"buyer_name": "Buyer Name", "buyer_email": "buyer@example.com", "delivery_address": "9 Main Street", "items": [{"product_id": item["id"], "quantity": 1}]}
    order = client.post(f"/stores/{shop['slug']}/orders", json=payload).json()
    assert client.patch(f"/stores/{shop['slug']}/orders/{order['order_number']}?status=confirmed", headers=headers).json()["status"] == "confirmed"
    assert client.patch(f"/stores/{shop['slug']}/orders/{order['order_number']}?status=cancelled", headers=headers).json()["status"] == "cancelled"
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["inventory"] == 4
    assert client.patch(f"/stores/{shop['slug']}/orders/{order['order_number']}?status=completed", headers=headers).status_code == 409
    stranger = merchant(client, "other@example.com")
    assert client.patch(f"/stores/{shop['slug']}/orders/{order['order_number']}?status=shipped", headers=stranger).status_code == 404


def test_store_profile_and_commerce_settings_are_owner_scoped(client):
    owner = merchant(client)
    stranger = merchant(client, "stranger@example.com")
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}"
    profile = {"name": "Sunday Market", "description": "Local crafts"}
    assert client.patch(path, headers=stranger, json=profile).status_code == 404
    assert client.patch(path, headers=owner, json=profile).json()["name"] == "Sunday Market"
    settings = {"currency": "PKR", "shipping_fee": "100.00", "tax_rate": "5.00", "discount_code": "HELLO10", "discount_percent": "10.00", "seo_title": "Sunday Market", "seo_description": "Local handmade crafts"}
    assert client.patch(f"{path}/settings", headers=stranger, json=settings).status_code == 404
    result = client.patch(f"{path}/settings", headers=owner, json=settings)
    assert result.status_code == 200, result.text
    assert result.json()["currency"] == "PKR" and result.json()["discount_code"] == "HELLO10"
    public = client.get(path).json()
    assert public["currency"] == "PKR" and "discount_code" not in public


def test_checkout_calculates_discount_tax_shipping_and_notifications(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="100.00", inventory=3)
    settings = {"currency": "PKR", "shipping_fee": "100.00", "tax_rate": "10.00", "discount_code": "SAVE10", "discount_percent": "10.00", "seo_title": "", "seo_description": ""}
    client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json=settings)
    payload = {"buyer_name": "Buyer Name", "buyer_email": "buyer@example.com", "delivery_address": "9 Main Street", "discount_code": "save10", "idempotency_key": "checkout-once-key-123", "items": [{"product_id": item["id"], "quantity": 1}]}
    result = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert result.status_code == 201, result.text
    assert result.json()["subtotal"] == 100 and result.json()["discount"] == 10
    assert result.json()["tax"] == 9 and result.json()["shipping"] == 100
    assert result.json()["total"] == 199 and result.json()["currency"] == "PKR"
    duplicate = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert duplicate.status_code == 201 and duplicate.json()["order_number"] == result.json()["order_number"]
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["inventory"] == 2
    assert client.get(f"/stores/{shop['slug']}/notifications", headers=owner).json()[0]["kind"] == "new_order"
    assert client.patch(f"/stores/{shop['slug']}/notifications/read", headers=owner).json()["marked_read"]
    assert client.get(f"/stores/{shop['slug']}/notifications", headers=owner).json()[0]["is_read"] is True
    with client.test_session_factory() as db:
        emails = db.scalars(select(EmailOutbox).order_by(EmailOutbox.event_key)).all()
        assert len(emails) == 2
        assert {email.recipient for email in emails} == {"buyer@example.com", "owner@example.com"}
        assert all(email.status == "pending" for email in emails)


def test_product_update_is_tenant_scoped_and_notifies_order_status(client):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    body = {"name": "Updated tote", "price": "29.50", "inventory": 8, "category": "New category", "description": "Updated", "published": True}
    path = f"/stores/{shop['slug']}/products/{item['id']}"
    assert client.put(path, headers=stranger, json=body).status_code == 404
    assert client.put(path, headers=owner, json=body).json()["category"] == "New category"
    order = client.post(f"/stores/{shop['slug']}/orders", json={"buyer_name":"Buyer Name","buyer_email":"b@example.com","delivery_address":"9 Main Street","items":[{"product_id":item['id'],"quantity":1}]}).json()
    client.patch(f"/stores/{shop['slug']}/orders/{order['order_number']}?status=confirmed", headers=owner)
    kinds = [n["kind"] for n in client.get(f"/stores/{shop['slug']}/notifications", headers=owner).json()]
    assert kinds == ["order_status", "new_order"]
    with client.test_session_factory() as db:
        assert db.scalar(select(EmailOutbox).where(EmailOutbox.event_key == f"order:{order['order_number']}:status:confirmed")) is not None



def test_customer_can_track_order_with_matching_email_and_phone_only(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+92 300 1234567",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    created = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert created.status_code == 201, created.text
    number = created.json()["order_number"]
    path = f"/stores/{shop['slug']}/orders/track"
    result = client.get(path, params={"order_number": number.lower(), "email": " BUYER@example.com ", "phone": payload["buyer_phone"]})
    assert result.status_code == 200, result.text
    assert result.json()["order_number"] == number
    assert result.json()["status"] == "pending"
    assert "buyer_email" not in result.json() and "delivery_address" not in result.json()
    assert client.patch(f"/stores/{shop['slug']}/orders/{number}?status=confirmed", headers=owner).status_code == 200
    refreshed = client.get(path, params={"order_number": number, "email": payload["buyer_email"], "phone": payload["buyer_phone"]})
    assert refreshed.json()["status"] == "confirmed"
    assert client.get(path, params={"order_number": number, "email": payload["buyer_email"], "phone": "wrong"}).status_code == 404


def test_password_reset_request_is_non_enumerating_and_one_time(client):
    headers = merchant(client)
    existing = client.post("/auth/password-reset/request", json={"email": "owner@example.com"})
    unknown = client.post("/auth/password-reset/request", json={"email": "missing@example.com"})
    assert existing.status_code == unknown.status_code == 200
    assert existing.json() == unknown.json()
    with client.test_session_factory() as db:
        message = db.scalar(select(EmailOutbox).where(EmailOutbox.recipient == "owner@example.com", EmailOutbox.event_key.like("password-reset:%")))
        assert message is not None
        token = message.body.split("token=", 1)[1].split()[0]
    reset = client.post("/auth/password-reset/confirm", json={"token": token, "new_password": "new-secure-password-44"})
    assert reset.status_code == 204
    assert client.get("/auth/me", headers=headers).status_code == 401
    assert client.post("/auth/password-reset/confirm", json={"token": token, "new_password": "another-secure-password-55"}).status_code == 400
    assert client.post("/auth/login", json={"email": "owner@example.com", "password": "new-secure-password-44"}).status_code == 200


def test_password_reset_rejects_expired_or_unknown_token(client):
    assert client.post("/auth/password-reset/confirm", json={"token": "x" * 40, "new_password": "new-secure-password-44"}).status_code == 400


def test_merchant_analytics_are_tenant_scoped_and_include_order_totals(client):
    owner = merchant(client)
    other = merchant(client, "other@example.com")
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="20.00", inventory=10)
    payload = {"buyer_name":"Buyer Name","buyer_email":"buyer@example.com","buyer_phone":"555-0100","delivery_address":"9 Main Street","items":[{"product_id":item["id"],"quantity":2}]}
    first = client.post(f"/stores/{shop['slug']}/orders", json=payload).json()
    second_payload = {**payload,"buyer_email":"buyer2@example.com","buyer_phone":"555-0101","idempotency_key":"analytics-order-key-0002"}
    client.post(f"/stores/{shop['slug']}/orders", json=second_payload)
    for status in ("confirmed", "packed", "shipped", "completed"):
        client.patch(f"/stores/{shop['slug']}/orders/{first['order_number']}?status={status}", headers=owner)
    analytics = client.get(f"/stores/{shop['slug']}/analytics", headers=owner)
    assert analytics.status_code == 200
    assert analytics.json()["order_count"] == 2
    assert analytics.json()["gross_sales"] == 40
    assert analytics.json()["top_products"][0]["units_sold"] == 2
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner,
                      params={"start_date":"2099-01-01","end_date":"2099-01-02"}).json()["order_count"] == 0
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner,
                      params={"start_date":"2099-01-02","end_date":"2099-01-01"}).status_code == 422
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=other).status_code == 404


def test_customer_order_lookup_is_rate_limited(client):
    owner = merchant(client)
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}/orders/track"
    for _ in range(10):
        response = client.get(path, params={"order_number":"MISSING1","email":"buyer@example.com","phone":"555"})
        assert response.status_code == 404
    limited = client.get(path, params={"order_number":"MISSING1","email":"buyer@example.com","phone":"555"})
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "900"


def test_login_is_rate_limited_per_email_and_ip_without_leaking_existence(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "login-ip", (100, 900))  # isolate the per-email-per-ip bucket
    merchant(client)
    for email in ("owner@example.com", "missing@example.com"):
        for _ in range(10):
            assert client.post("/auth/login", json={"email": email, "password": "wrong-password-00"}).status_code == 401
    limited = client.post("/auth/login", json={"email": "owner@example.com", "password": "correct-horse-30"})
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "900"
    assert client.post("/auth/login", json={"email": "MISSING@example.com", "password": "wrong-password-00"}).status_code == 429


def test_login_ip_limit_spans_emails(client):
    for index in range(20):
        assert client.post("/auth/login", json={"email": f"nobody{index}@example.com", "password": "wrong-password-00"}).status_code == 401
    assert client.post("/auth/login", json={"email": "fresh@example.com", "password": "wrong-password-00"}).status_code == 429


def test_successful_login_does_not_consume_and_resets_email_budget(client):
    merchant(client)
    for attempt in [("wrong-password-00", 401)] * 9 + [("correct-horse-30", 200)] + [("wrong-password-00", 401)] * 9:
        password, expected = attempt
        assert client.post("/auth/login", json={"email": "owner@example.com", "password": password}).status_code == expected


def test_register_is_rate_limited_per_ip(client):
    for index in range(10):
        merchant(client, f"owner{index}@example.com")
    limited = client.post("/auth/register", json={"email": "late@example.com", "password": "correct-horse-30"})
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "3600"


def test_password_reset_request_is_rate_limited_before_lookup(client):
    merchant(client)
    for index in range(10):
        email = "owner@example.com" if index % 2 else f"missing{index}@example.com"
        assert client.post("/auth/password-reset/request", json={"email": email}).status_code == 200
    for email in ("owner@example.com", "missing@example.com"):
        assert client.post("/auth/password-reset/request", json={"email": email}).status_code == 429


def test_client_ip_prefers_trusted_headers_only_in_production(monkeypatch):
    from starlette.requests import Request

    def request(*headers):
        return Request({"type": "http", "headers": [(name.encode(), value.encode()) for name, value in headers], "client": ("10.0.0.1", 1234)})

    monkeypatch.delenv("RENDER", raising=False)
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert api_main.client_ip(request(("cf-connecting-ip", " 9.9.9.9 "), ("x-forwarded-for", "6.6.6.6, 1.2.3.4"))) == "9.9.9.9"
    assert api_main.client_ip(request(("x-forwarded-for", "6.6.6.6, 1.2.3.4"))) == "1.2.3.4"
    assert api_main.client_ip(request()) == "10.0.0.1"
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("RENDER", raising=False)
    assert api_main.client_ip(request(("cf-connecting-ip", "9.9.9.9"), ("x-forwarded-for", "6.6.6.6"))) == "10.0.0.1"
    monkeypatch.delenv("ENVIRONMENT")
    monkeypatch.setenv("RENDER", "true")  # a Render deploy missing ENVIRONMENT must still see real client IPs
    assert api_main.client_ip(request(("cf-connecting-ip", "9.9.9.9"))) == "9.9.9.9"
    assert api_main.client_ip(request(("x-forwarded-for", "6.6.6.6, 1.2.3.4"))) == "1.2.3.4"


def test_attacker_elsewhere_cannot_lock_owner_out(client, monkeypatch):
    merchant(client)
    monkeypatch.setattr(api_main, "client_ip", lambda request: "10.0.0.1")
    for _ in range(10):
        assert client.post("/auth/login", json={"email": "owner@example.com", "password": "wrong-password-00"}).status_code == 401
    assert client.post("/auth/login", json={"email": "owner@example.com", "password": "correct-horse-30"}).status_code == 429
    monkeypatch.setattr(api_main, "client_ip", lambda request: "10.0.0.2")
    assert client.post("/auth/login", json={"email": "owner@example.com", "password": "correct-horse-30"}).status_code == 200


def rotating_ips(monkeypatch):
    counter = iter(range(1, 10_000))
    monkeypatch.setattr(api_main, "client_ip", lambda request: f"10.1.0.{next(counter)}")


def test_login_email_ceiling_stops_distributed_spraying(client, monkeypatch):
    merchant(client)
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "login-email", (3, 900))
    rotating_ips(monkeypatch)
    for _ in range(3):
        assert client.post("/auth/login", json={"email": "owner@example.com", "password": "wrong-password-00"}).status_code == 401
    assert client.post("/auth/login", json={"email": "owner@example.com", "password": "correct-horse-30"}).status_code == 429


def test_password_reset_clears_login_email_ceiling(client, monkeypatch):
    merchant(client)
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "login-email", (3, 900))
    rotating_ips(monkeypatch)
    for _ in range(3):
        client.post("/auth/login", json={"email": "owner@example.com", "password": "wrong-password-00"})
    assert client.post("/auth/login", json={"email": "owner@example.com", "password": "correct-horse-30"}).status_code == 429
    assert client.post("/auth/password-reset/request", json={"email": "owner@example.com"}).status_code == 200
    with client.test_session_factory() as db:
        message = db.scalar(select(EmailOutbox).where(EmailOutbox.recipient == "owner@example.com", EmailOutbox.event_key.like("password-reset:%")))
        token = message.body.split("token=", 1)[1].split()[0]
    assert client.post("/auth/password-reset/confirm", json={"token": token, "new_password": "new-secure-password-44"}).status_code == 204
    assert client.post("/auth/login", json={"email": "owner@example.com", "password": "new-secure-password-44"}).status_code == 200


def test_email_verification_request_is_rate_limited_per_user(client):
    headers = merchant(client)
    for _ in range(5):
        assert client.post("/auth/email-verification/request", headers=headers).status_code == 200
    assert client.post("/auth/email-verification/request", headers=headers).status_code == 429


def test_rate_limited_login_records_no_attempt(client):
    merchant(client)
    for _ in range(10):
        client.post("/auth/login", json={"email": "owner@example.com", "password": "wrong-password-00"})
    with client.test_session_factory() as db:
        before = db.scalar(select(func.count(AuthAttempt.id)))
    assert client.post("/auth/login", json={"email": "owner@example.com", "password": "wrong-password-00"}).status_code == 429
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(AuthAttempt.id))) == before


def test_order_lookup_buckets_follow_forwarded_ip_in_production(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    monkeypatch.setenv("ENVIRONMENT", "production")
    path = f"/stores/{shop['slug']}/orders/track"
    params = {"order_number": "MISSING1", "email": "buyer@example.com", "phone": "555"}
    for _ in range(10):
        assert client.get(path, params=params, headers={"X-Forwarded-For": "7.7.7.7"}).status_code == 404
    assert client.get(path, params=params, headers={"X-Forwarded-For": "7.7.7.7"}).status_code == 429
    assert client.get(path, params=params, headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 404


def test_private_order_conversation_and_call_signaling_are_tenant_scoped(client):
    owner = merchant(client)
    stranger = merchant(client, "stranger@example.com")
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    buyer = {"buyer_name": "Buyer Name", "buyer_email": "buyer@example.com", "buyer_phone": "555-0100",
             "delivery_address": "9 Main Street", "items": [{"product_id": item["id"], "quantity": 1}]}
    order = client.post(f"/stores/{shop['slug']}/orders", json=buyer).json()
    started = client.post(f"/stores/{shop['slug']}/conversations", json={
        "order_number": order["order_number"], "email": buyer["buyer_email"], "phone": buyer["buyer_phone"],
        "message": "Can you share the delivery estimate?",
    })
    assert started.status_code == 201, started.text
    data = started.json()
    customer_headers = {"X-Conversation-Token": data["access_token"]}
    path = f"/stores/{shop['slug']}/conversations/{data['conversation_id']}"
    assert client.get(f"{path}/messages", headers=customer_headers).json()[0]["sender"] == "customer"
    assert client.get(f"/stores/{shop['slug']}/conversations", headers=owner).json()[0]["id"] == data["conversation_id"]
    assert client.get(f"{path}/messages", headers=stranger).status_code == 404
    reply = client.post(f"{path}/messages", headers=owner, json={"body": "We can deliver tomorrow."})
    assert reply.status_code == 201 and reply.json()["sender"] == "merchant"
    assert client.get(f"{path}/messages", headers=customer_headers).json()[-1]["body"] == "We can deliver tomorrow."
    call_id = "12345678-1234-4234-9234-123456789012"
    offer = {"type": "offer", "media": "audio", "description": {"type": "offer", "sdp": "v=0"}}
    sent = client.post(f"{path}/calls/{call_id}/signals", headers=owner, json=offer)
    assert sent.status_code == 201
    incoming = client.get(f"{path}/calls", headers=customer_headers).json()
    assert incoming[0]["call_id"] == call_id and incoming[0]["media"] == "audio"
    assert client.post(f"{path}/calls/{call_id}/signals", headers=customer_headers,
                       json={"type": "answer", "description": {"type": "answer", "sdp": "v=0"}}).status_code == 201


def test_csv_import_export_and_security_headers(client):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}"
    csv_body = "name,description,category,price,inventory,published\nLinen Tote,Everyday bag,Accessories,29.50,7,true\n"
    imported = client.post(f"{path}/products/import.csv", headers={**owner, "Content-Type": "text/csv"}, content=csv_body)
    assert imported.status_code == 201 and imported.json()["imported"] == 1
    products = client.get(f"{path}/exports/products.csv", headers=owner)
    assert products.status_code == 200 and "Linen Tote" in products.text
    assert client.get(f"{path}/exports/products.csv", headers=stranger).status_code == 404
    assert "x-content-type-options" in products.headers
    assert client.post(f"{path}/products/import.csv", headers={**owner, "Content-Type": "text/csv"},
                       content="name,price,inventory\n=HYPERLINK(\"https://bad\"),10,1\n").status_code == 201
    exported = client.get(f"{path}/exports/products.csv", headers=owner).text
    assert "'=HYPERLINK" in exported
    item = client.get(f"{path}/products", headers=owner).json()["items"][0]
    order = client.post(f"{path}/orders", json={"buyer_name":"Buyer Name","buyer_email":"buyer@example.com",
                              "buyer_phone":"555-0100","delivery_address":"9 Main Street",
                              "items":[{"product_id":item["id"],"quantity":1}]}).json()
    order_export = client.get(f"{path}/exports/orders.csv", headers=owner)
    assert order_export.status_code == 200 and order["order_number"] in order_export.text
    assert client.get(f"{path}/exports/orders.csv", headers=stranger).status_code == 404
    assert client.get("/sitemap.xml").headers["content-type"].startswith("application/xml")


def test_custom_domain_claim_stays_unroutable_until_verified(client, monkeypatch):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    result = client.post(f"/stores/{shop['slug']}/domain", headers=owner, json={"domain": "shop.example.com"})
    assert result.status_code == 200
    assert client.get("/domains/resolve", params={"host": "shop.example.com"}).status_code == 404
    assert client.post(f"/stores/{shop['slug']}/domain/verify", headers=stranger).status_code == 404
    assert client.post(f"/stores/{shop['slug']}/domain", headers=owner, json={"domain": "localhost"}).status_code == 422
    monkeypatch.setattr(api_main, "SessionLocal", client.test_session_factory)
    denied = client.options("/stores", headers={"Origin": "https://shop.example.com", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in denied.headers
    class FakeDNSResponse:
        def __enter__(self): return self
        def __exit__(self, *_args): return False
        def read(self, _limit): return json.dumps({"Answer": [{"type": 16, "data": f'"{result.json()["verification_token"]}"'}]}).encode()
    monkeypatch.setattr(api_main.urllib.request, "urlopen", lambda *_args, **_kwargs: FakeDNSResponse())
    verified = client.post(f"/stores/{shop['slug']}/domain/verify", headers=owner)
    assert verified.status_code == 200 and verified.json()["verified"] is True, verified.text
    assert client.get("/domains/resolve", params={"host": "shop.example.com:443"}).json()["slug"] == shop["slug"]
    allowed = client.options("/stores", headers={"Origin": "https://shop.example.com", "Access-Control-Request-Method": "GET"})
    assert allowed.headers["access-control-allow-origin"] == "https://shop.example.com"


def test_product_variants_control_checkout_price_stock_and_cancellation(client):
    owner = merchant(client)
    shop = store(client, owner)
    created = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={
        "name": "Cotton shirt", "price": "25.00", "inventory": 0,
        "variants": [
            {"name": "Small", "sku": "SHIRT-S", "price": "20.00", "inventory": 2},
            {"name": "Large", "sku": "SHIRT-L", "inventory": 1},
        ],
    })
    assert created.status_code == 201, created.text
    product_data = created.json()
    small, large = product_data["variants"]
    public = client.get(f"/stores/{shop['slug']}").json()["products"][0]
    assert len(public["variants"]) == 2
    payload = {"buyer_name":"Buyer Name","buyer_email":"buyer@example.com","buyer_phone":"555-0100","delivery_address":"9 Main Street","items":[{"product_id":product_data["id"],"variant_id":small["id"],"quantity":2}]}
    order = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert order.status_code == 201, order.text
    assert order.json()["subtotal"] == 40
    exhausted = client.post(f"/stores/{shop['slug']}/orders", json={**payload,"buyer_email":"other@example.com","buyer_phone":"555-0101"})
    assert exhausted.status_code == 409
    assert client.patch(f"/stores/{shop['slug']}/orders/{order.json()['order_number']}?status=cancelled", headers=owner).status_code == 200
    refreshed = client.get(f"/stores/{shop['slug']}/products", headers=owner).json()["items"][0]
    assert next(v for v in refreshed["variants"] if v["id"] == small["id"])["inventory"] == 2
    missing_choice = client.post(f"/stores/{shop['slug']}/orders", json={"buyer_name":"Buyer Name","buyer_email":"last@example.com","delivery_address":"9 Main Street","items":[{"product_id":product_data["id"],"quantity":1}]})
    assert missing_choice.status_code == 422
    invalid_variant = client.post(f"/stores/{shop['slug']}/orders", json={"buyer_name":"Buyer Name","buyer_email":"last@example.com","delivery_address":"9 Main Street","items":[{"product_id":product_data["id"],"variant_id":99999,"quantity":1}]})
    assert invalid_variant.status_code == 422


def test_merchant_orders_are_paged_newest_first_by_id_cursor(client):
    owner = merchant(client)
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}"
    tote = product(client, owner, shop["slug"], inventory=10)
    mug = product(client, owner, shop["slug"], name="Clay mug", inventory=10)
    placed = []
    for n, items in enumerate([[tote], [tote, mug], [tote]]):
        created = client.post(f"{path}/orders", json={"buyer_name": "Buyer Name", "buyer_email": f"buyer{n}@example.com", "delivery_address": "9 Main Street",
                                                     "items": [{"product_id": item["id"], "quantity": 1} for item in items]})
        assert created.status_code == 201, created.text
        placed.append(created.json()["order_number"])
    first = client.get(f"{path}/orders?limit=2", headers=owner).json()
    assert [o["order_number"] for o in first["items"]] == [placed[2], placed[1]]
    assert first["total"] == 3 and first["next_before_id"] is not None
    assert len(first["items"][1]["items"]) == 2  # joinedload collection is not cut by LIMIT
    second = client.get(f"{path}/orders?limit=2&before_id={first['next_before_id']}", headers=owner).json()
    assert [o["order_number"] for o in second["items"]] == [placed[0]] and second["next_before_id"] is None


def test_list_limit_and_cursor_are_validated(client):
    owner = merchant(client)
    shop = store(client, owner)
    for endpoint in ("products", "orders"):
        path = f"/stores/{shop['slug']}/{endpoint}"
        assert client.get(f"{path}?limit=0", headers=owner).status_code == 422
        assert client.get(f"{path}?limit=201", headers=owner).status_code == 422
        assert client.get(f"{path}?before_id=0", headers=owner).status_code == 422
        assert client.get(f"{path}?limit=200", headers=owner).status_code == 200


def test_product_pages_do_not_skip_rows_with_identical_created_at(client):
    owner = merchant(client)
    shop = store(client, owner)
    ids = {product(client, owner, shop["slug"], name=f"Item {n}")["id"] for n in range(3)}
    with client.test_session_factory() as db:
        db.query(Product).filter(Product.id.in_(ids)).update({Product.created_at: datetime(2026, 1, 1, tzinfo=timezone.utc)}, synchronize_session=False)
        db.commit()
    seen, cursor = [], ""
    for _ in range(3):
        page = client.get(f"/stores/{shop['slug']}/products?limit=1{cursor}", headers=owner).json()
        seen += [p["id"] for p in page["items"]]
        cursor = f"&before_id={page['next_before_id']}" if page["next_before_id"] else ""
    assert sorted(seen) == sorted(ids) and page["next_before_id"] is None


def test_invited_email_gets_no_access_until_registered_and_verified(client):
    """An attacker who pre-registers a victim's invited email must not gain team access before verifying that inbox."""
    owner = merchant(client)
    shop = store(client, owner)
    invite = client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": "invitee@example.com", "role": "manager"})
    assert invite.status_code == 201 and invite.json()["active"] is False
    assert client.get(f"/stores/{shop['slug']}/team", headers=owner).json()[0]["active"] is False

    invitee = merchant(client, "invitee@example.com")
    assert client.get(f"/stores/{shop['slug']}/orders", headers=invitee).status_code == 404
    assert shop["slug"] not in [s["slug"] for s in client.get("/stores", headers=invitee).json()]
    assert client.get(f"/stores/{shop['slug']}/team", headers=owner).json()[0]["active"] is False

    verify_email(client, invitee)
    assert client.get(f"/stores/{shop['slug']}/orders", headers=invitee).status_code == 200
    stores = client.get("/stores", headers=invitee).json()
    assert next(s for s in stores if s["slug"] == shop["slug"])["role"] == "manager"
    assert client.get(f"/stores/{shop['slug']}/team", headers=owner).json()[0]["active"] is True


def test_invite_to_already_registered_unverified_account_waits_for_verification(client):
    owner = merchant(client)
    shop = store(client, owner)
    invitee = merchant(client, "invitee2@example.com")  # pre-registered, unverified, before any invite exists
    invite = client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": "invitee2@example.com", "role": "support"})
    assert invite.status_code == 201 and invite.json()["active"] is False
    assert client.get(f"/stores/{shop['slug']}/team", headers=owner).json()[0]["active"] is False
    assert client.get(f"/stores/{shop['slug']}/orders", headers=invitee).status_code == 404

    verify_email(client, invitee)
    assert client.get(f"/stores/{shop['slug']}/team", headers=owner).json()[0]["active"] is True
    assert client.get(f"/stores/{shop['slug']}/orders", headers=invitee).status_code == 200


def test_email_verification_confirm_requires_the_tokens_own_session(client):
    """A verification link only verifies the signed-in account it was issued to, so an inbox owner clicking a squatter's link verifies nobody."""
    squatter = merchant(client, "victim@example.com")
    other = merchant(client, "other@example.com")
    token = verification_token(client, squatter)

    assert client.post("/auth/email-verification/confirm", json={"token": token}).status_code == 401
    assert client.post("/auth/email-verification/confirm", headers=other, json={"token": token}).status_code == 400
    assert client.get("/auth/me", headers=squatter).json()["email_verified"] is False
    assert client.get("/auth/me", headers=other).json()["email_verified"] is False

    # The failed attempts did not burn the token for its rightful session.
    assert client.post("/auth/email-verification/confirm", headers=squatter, json={"token": token}).status_code == 200
    assert client.get("/auth/me", headers=squatter).json()["email_verified"] is True


def test_password_reset_recovers_squatted_invite(client):
    """The real inbox owner resets the squatted account: that verifies it, evicts the squatter's session and grants the invite."""
    owner = merchant(client)
    shop = store(client, owner)
    squatter = merchant(client, "invitee@example.com")
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": "invitee@example.com", "role": "manager"}).status_code == 201
    assert client.get(f"/stores/{shop['slug']}/orders", headers=squatter).status_code == 404

    assert client.post("/auth/password-reset/request", json={"email": "invitee@example.com"}).status_code == 200
    with client.test_session_factory() as db:
        message = db.scalar(select(EmailOutbox).where(EmailOutbox.recipient == "invitee@example.com", EmailOutbox.event_key.like("password-reset:%")))
        token = message.body.split("token=", 1)[1].split()[0]
    assert client.post("/auth/password-reset/confirm", json={"token": token, "new_password": "owners-new-password-77"}).status_code == 204

    assert client.get("/auth/me", headers=squatter).status_code == 401
    login = client.post("/auth/login", json={"email": "invitee@example.com", "password": "owners-new-password-77"})
    assert login.status_code == 200 and login.json()["user"]["email_verified"] is True
    real_owner = {"Authorization": f"Bearer {login.json()['token']}"}
    assert client.get(f"/stores/{shop['slug']}/orders", headers=real_owner).status_code == 200
    assert client.get(f"/stores/{shop['slug']}/team", headers=owner).json()[0]["active"] is True


def test_unverified_owner_keeps_full_access_to_own_store(client):
    owner = merchant(client)  # owner never verifies their email
    shop = store(client, owner)
    stores = client.get("/stores", headers=owner).json()
    assert stores[0]["slug"] == shop["slug"] and stores[0]["role"] == "owner"
    assert client.get(f"/stores/{shop['slug']}/team", headers=owner).status_code == 200
    assert client.get(f"/stores/{shop['slug']}/orders", headers=owner).status_code == 200
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": "helper@example.com", "role": "manager"}).status_code == 201


def test_default_page_is_bounded_but_csv_export_is_complete(client):
    owner = merchant(client)
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}"
    csv_body = "name,price,inventory\n" + "".join(f"Item {n},5.00,1\n" for n in range(60))
    assert client.post(f"{path}/products/import.csv", headers={**owner, "Content-Type": "text/csv"}, content=csv_body).status_code == 201
    page = client.get(f"{path}/products", headers=owner).json()
    assert len(page["items"]) == 50 and page["total"] == 60 and page["next_before_id"] is not None
    exported = client.get(f"{path}/exports/products.csv", headers=owner).text
    assert len([line for line in exported.splitlines() if line.strip()]) == 61


def set_threshold(client, headers, slug, threshold):
    settings = {"currency": "USD", "shipping_fee": "0.00", "tax_rate": "0.00", "discount_code": None, "discount_percent": "0.00", "seo_title": "", "seo_description": "", "low_stock_threshold": threshold}
    return client.patch(f"/stores/{slug}/settings", headers=headers, json=settings)


def buy(client, slug, product_id, quantity, n, variant_id=None):
    line = {"product_id": product_id, "quantity": quantity, "variant_id": variant_id}
    result = client.post(f"/stores/{slug}/orders", json={"buyer_name": "Buyer Name", "buyer_email": f"buyer{n}@example.com", "delivery_address": "9 Main Street", "items": [line]})
    assert result.status_code == 201, result.text
    return result.json()["order_number"]


def low_stock_alerts(client):
    with client.test_session_factory() as db:
        notes = db.scalars(select(Notification).where(Notification.kind == "low_stock")).all()
        emails = db.scalars(select(EmailOutbox).where(EmailOutbox.event_key.like("low-stock:%"))).all()
        return notes, emails


def test_low_stock_alert_fires_once_when_checkout_crosses_threshold(client):
    owner = merchant(client)
    shop = store(client, owner)
    assert set_threshold(client, owner, shop["slug"], 3).status_code == 200
    item = product(client, owner, shop["slug"], inventory=5)
    buy(client, shop["slug"], item["id"], 1, 1)
    assert low_stock_alerts(client) == ([], [])
    number = buy(client, shop["slug"], item["id"], 2, 2)
    notes, emails = low_stock_alerts(client)
    assert len(notes) == 1 and "Linen tote: 2 left" in notes[0].body
    assert [(e.event_key, e.recipient) for e in emails] == [(f"low-stock:order:{number}", "owner@example.com")]
    buy(client, shop["slug"], item["id"], 1, 3)
    notes, emails = low_stock_alerts(client)
    assert len(notes) == 1 and len(emails) == 1


def test_low_stock_alert_for_variant_names_only_the_crossing_option(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 2)
    created = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={
        "name": "Cotton shirt", "price": "25.00", "inventory": 0,
        "variants": [{"name": "Small", "inventory": 3}, {"name": "Large", "inventory": 5}],
    }).json()
    small = next(v for v in created["variants"] if v["name"] == "Small")
    buy(client, shop["slug"], created["id"], 2, 1, variant_id=small["id"])
    notes, emails = low_stock_alerts(client)
    assert len(notes) == 1 and len(emails) == 1
    assert "Small" in notes[0].body and "Large" not in notes[0].body


def test_manual_stock_edit_alerts_on_crossing_and_rearms_after_restock(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 3)
    item = product(client, owner, shop["slug"], inventory=4)
    path = f"/stores/{shop['slug']}/products/{item['id']}"
    body = {"name": "Linen tote", "price": "25.00", "inventory": 2, "category": "Accessories", "description": "", "published": True}
    assert client.put(path, headers=owner, json=body).status_code == 200
    assert len(low_stock_alerts(client)[0]) == 1
    assert client.put(path, headers=owner, json={**body, "name": "Linen tote bag"}).status_code == 200
    assert len(low_stock_alerts(client)[0]) == 1
    client.put(path, headers=owner, json={**body, "inventory": 10})
    assert len(low_stock_alerts(client)[0]) == 1
    client.put(path, headers=owner, json={**body, "inventory": 1})
    notes, emails = low_stock_alerts(client)
    assert len(notes) == 2 and len({e.event_key for e in emails}) == 2


def test_manual_variant_edit_alerts_only_for_existing_variant_that_crosses(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 3)
    created = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={
        "name": "Cotton shirt", "price": "25.00", "inventory": 0,
        "variants": [{"name": "Small", "inventory": 5}, {"name": "Large", "inventory": 5}],
    }).json()
    path = f"/stores/{shop['slug']}/products/{created['id']}"
    body = {"name": "Cotton shirt", "price": "25.00", "inventory": 0, "category": "", "description": "", "published": True}
    variants = [{"name": "Small", "inventory": 1}, {"name": "Large", "inventory": 5}, {"name": "Medium", "inventory": 1}]
    assert client.put(path, headers=owner, json={**body, "variants": variants}).status_code == 200
    notes, emails = low_stock_alerts(client)
    assert len(notes) == 1 and len(emails) == 1
    assert "Small: 1 left" in notes[0].body and "Large" not in notes[0].body and "Medium" not in notes[0].body


def test_low_stock_threshold_defaults_off_and_is_owner_only(client):
    owner = merchant(client)
    shop = store(client, owner)
    assert shop["low_stock_threshold"] == 0
    item = product(client, owner, shop["slug"], inventory=1)
    buy(client, shop["slug"], item["id"], 1, 1)
    assert low_stock_alerts(client) == ([], [])
    assert set_threshold(client, owner, shop["slug"], 5).json()["low_stock_threshold"] == 5
    without_field = client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json={"currency": "USD"})
    assert without_field.status_code == 200 and without_field.json()["low_stock_threshold"] == 5
    assert set_threshold(client, owner, shop["slug"], -1).status_code == 422
    assert "low_stock_threshold" not in client.get(f"/stores/{shop['slug']}").json()


def test_low_stock_alert_batches_two_crossing_lines_into_one_order_alert(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 3)
    first = product(client, owner, shop["slug"], name="Linen tote", inventory=5)
    second = product(client, owner, shop["slug"], name="Wool scarf", inventory=4)
    payload = {"buyer_name": "Buyer Name", "buyer_email": "buyer@example.com", "delivery_address": "9 Main Street",
               "items": [{"product_id": first["id"], "quantity": 3}, {"product_id": second["id"], "quantity": 3}]}
    result = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert result.status_code == 201, result.text
    notes, emails = low_stock_alerts(client)
    assert len(notes) == 1 and len(emails) == 1
    assert "Linen tote: 2 left" in notes[0].body and "Wool scarf: 1 left" in notes[0].body


def test_low_stock_alert_not_duplicated_on_idempotent_checkout_retry(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 3)
    item = product(client, owner, shop["slug"], inventory=5)
    payload = {"buyer_name": "Buyer Name", "buyer_email": "buyer@example.com", "delivery_address": "9 Main Street",
               "idempotency_key": "retry-key-0123456789", "items": [{"product_id": item["id"], "quantity": 3}]}
    first = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert first.status_code == 201, first.text
    retry = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert retry.status_code == 201 and retry.json()["order_number"] == first.json()["order_number"]
    notes, emails = low_stock_alerts(client)
    assert len(notes) == 1 and len(emails) == 1
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["inventory"] == 2


def test_order_cancellation_restock_does_not_fire_low_stock_alert(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 3)
    item = product(client, owner, shop["slug"], inventory=5)
    number = buy(client, shop["slug"], item["id"], 3, 1)
    assert len(low_stock_alerts(client)[0]) == 1
    cancelled = client.patch(f"/stores/{shop['slug']}/orders/{number}?status=cancelled", headers=owner)
    assert cancelled.status_code == 200, cancelled.text
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["inventory"] == 5
    assert len(low_stock_alerts(client)[0]) == 1


def cart_payload(item, token="cart-token-0000000001", consent=True, email="shopper@example.com", variant_id=None):
    return {"email": email, "consent": consent, "cart_token": token, "items": [{"product_id": item["id"], "variant_id": variant_id, "quantity": 2}]}


def saved_carts(client):
    with client.test_session_factory() as db:
        return db.scalars(select(AbandonedCart).order_by(AbandonedCart.id)).all()


def cart_owner(client, email="owner@example.com"):
    """Reminders only go out for stores whose owner verified their email."""
    owner = merchant(client, email)
    verify_email(client, owner)
    return owner


def sweep(client, after):
    # The sweep fails closed without PUBLIC_APP_URL unless ENVIRONMENT is development; tests that set ENVIRONMENT keep it.
    with client.test_session_factory() as db, mock.patch.dict(os.environ, {"ENVIRONMENT": os.getenv("ENVIRONMENT", "development")}):
        return email_worker.sweep_abandoned_carts(db, datetime.now(timezone.utc) + after)


def unsubscribe_token(mail):
    return mail.body.split("cart_unsubscribe=", 1)[1].split()[0]


def reminders(client):
    with client.test_session_factory() as db:
        return db.scalars(select(EmailOutbox).where(EmailOutbox.event_key.like("cart-reminder:%")).order_by(EmailOutbox.id)).all()


def mark_reminders_sent(client):
    with client.test_session_factory() as db:
        db.query(EmailOutbox).filter(EmailOutbox.event_key.like("cart-reminder:%")).update({"status": "sent"}, synchronize_session=False)
        db.commit()


def test_cart_save_requires_consent_and_consent_false_withdraws(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="12.50")
    path = f"/stores/{shop['slug']}/carts"
    assert client.post(path, json=cart_payload(item, consent=False)).status_code == 204
    assert saved_carts(client) == []
    assert client.post(path, json={**cart_payload(item), "email": None}).status_code == 422
    assert client.post(path, json={**cart_payload(item), "items": []}).status_code == 422
    assert client.post(path, json=cart_payload(item, email=" Shopper@Example.com ")).status_code == 204
    [row] = saved_carts(client)
    assert row.email == "shopper@example.com" and row.cart_token_hash == api_main.token_digest("cart-token-0000000001")
    assert json.loads(row.items) == [{"product_id": item["id"], "variant_id": None, "quantity": 2}] and "12.5" not in row.items
    assert client.post(path, json={"consent": False, "cart_token": "cart-token-0000000001"}).status_code == 204
    assert saved_carts(client) == []


def test_cart_save_rejects_foreign_unpublished_and_mismatched_variant(client):
    owner = merchant(client)
    shop = store(client, owner)
    other = store(client, owner, "Other Shop", "other-shop")
    foreign = product(client, owner, other["slug"])
    hidden = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Hidden", "price": "5.00", "published": False}).json()
    shirt = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "inventory": 3}]}).json()
    mug = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Mug", "price": "8.00", "variants": [{"name": "Blue", "inventory": 3}]}).json()
    path = f"/stores/{shop['slug']}/carts"
    for item in (foreign, hidden):
        response = client.post(path, json=cart_payload(item))
        assert response.status_code == 422 and response.json()["detail"] == "One or more products are unavailable"
    mismatched = client.post(path, json=cart_payload(shirt, variant_id=mug["variants"][0]["id"]))
    assert mismatched.status_code == 422 and mismatched.json()["detail"] == "A selected product option is unavailable"
    assert client.post("/stores/no-such-shop/carts", json=cart_payload(shirt)).status_code == 404
    assert saved_carts(client) == []
    assert client.post(path, json=cart_payload(shirt, variant_id=shirt["variants"][0]["id"])).status_code == 204


def test_abandoned_cart_sweep_sends_exactly_once(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example.com/")
    owner = cart_owner(client)
    shop = store(client, owner)
    shirt = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "price": "22.00", "inventory": 3}]}).json()
    path = f"/stores/{shop['slug']}/carts"
    assert client.post(path, json=cart_payload(shirt, variant_id=shirt["variants"][0]["id"])).status_code == 204
    assert sweep(client, timedelta(minutes=10)) == 0 and reminders(client) == []
    update = {"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "price": "24.00", "inventory": 3}]}
    assert client.put(f"/stores/{shop['slug']}/products/{shirt['id']}", headers=owner, json=update).status_code == 200
    assert sweep(client, timedelta(hours=5)) == 1
    [email] = reminders(client)
    row = saved_carts(client)[0]
    assert email.event_key == f"cart-reminder:{row.id}:{row.cart_token_hash[:16]}" and email.recipient == "shopper@example.com"
    assert email.subject == "You left items in your bag at Sunday Goods"
    assert "- Shirt (Small) x2: USD 24.00\n" in email.body and "Prices and stock are confirmed at checkout." in email.body
    raw = email.body.split("cart_unsubscribe=", 1)[1].split()[0]
    assert "https://shop.example.com/store.html#cart_unsubscribe=" in email.body
    assert "Stop bag reminders for this email at all Marketday shops and delete this saved bag: " in email.body
    with client.test_session_factory() as db:
        token = db.get(CartUnsubscribeToken, api_main.token_digest(raw))
        assert token.store_id == shop["id"] and token.email_canon_hash == row.email_canon_hash == email_worker.email_hash("shopper@example.com")
    assert row.reminded_at is not None
    assert sweep(client, timedelta(hours=5)) == 0
    assert client.post(path, json=cart_payload(shirt, variant_id=shirt["variants"][0]["id"])).status_code == 204
    assert sweep(client, timedelta(hours=10)) == 0 and len(reminders(client)) == 1


def test_cart_resave_after_reminder_does_not_rearm(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    path = f"/stores/{shop['slug']}/carts"
    client.post(path, json=cart_payload(item))
    assert sweep(client, timedelta(hours=5)) == 1
    reminded_at = saved_carts(client)[0].reminded_at
    assert client.post(path, json={**cart_payload(item), "email": "new@example.com"}).status_code == 204
    row = saved_carts(client)[0]
    assert row.email == "new@example.com" and row.reminded_at == reminded_at
    assert sweep(client, timedelta(hours=10)) == 0 and len(reminders(client)) == 1


def test_order_with_cart_token_marks_recovered_and_suppresses_reminder(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    path = f"/stores/{shop['slug']}/carts"
    order = {"buyer_name": "Buyer Name", "buyer_email": "shopper@example.com", "delivery_address": "9 Main Street", "items": [{"product_id": item["id"], "quantity": 1}]}
    client.post(path, json=cart_payload(item, token="reminded-cart-0000001"))
    assert sweep(client, timedelta(hours=5)) == 1
    assert client.post(f"/stores/{shop['slug']}/orders", json={**order, "cart_token": "reminded-cart-0000001"}).status_code == 201
    # The order cancelled the still-pending reminder.
    assert reminders(client) == []
    # Same email in the same store after ordering: a no-op, not a second row.
    assert client.post(path, json=cart_payload(item, token="fresh-cart-000000001")).status_code == 204
    assert client.post(f"/stores/{shop['slug']}/orders", json={**order, "cart_token": "fresh-cart-000000001"}).status_code == 201
    assert client.post(f"/stores/{shop['slug']}/orders", json={**order, "cart_token": "unknown-cart-0000001"}).status_code == 201
    assert all(row.recovered_at is not None for row in saved_carts(client)) and len(saved_carts(client)) == 1
    assert sweep(client, timedelta(hours=5)) == 0 and reminders(client) == []
    with client.test_session_factory() as db:
        # The reminder was cancelled before delivery, so no order is credited to it.
        assert db.scalars(select(Order.recovered_from_reminder)).all() == [False, False, False]
    assert client.post(path, json=cart_payload(item, token="reminded-cart-0000001", email="late@example.com")).status_code == 204
    assert {row.email for row in saved_carts(client)} == {"shopper@example.com"}
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]["recovered_orders"] == 0


def test_cart_unsubscribe_deletes_snapshot(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    sweep(client, timedelta(hours=5))
    raw = unsubscribe_token(reminders(client)[0])
    assert client.post("/carts/unsubscribe", json={"token": "x" * 43}).status_code == 204
    assert len(saved_carts(client)) == 1
    assert client.post("/carts/unsubscribe", json={"token": raw}).status_code == 204
    assert saved_carts(client) == []
    assert client.post(f"/stores/{shop['slug']}/carts/unsubscribe", json={"token": raw}).status_code in (404, 405)  # legacy route is gone


def test_unsubscribe_with_existing_suppression_still_cancels_and_deletes(client):
    owner, shop, other, mail = reminded_in_two_stores(client)
    with client.test_session_factory() as db:
        db.add(CartReminderSuppression(email_hash=email_worker.email_hash("shopper@example.com")))
        db.commit()
    assert client.post("/carts/unsubscribe", json={"token": unsubscribe_token(mail)}).status_code == 204
    assert [row.status for row in reminders(client)] == ["sent"] and [row.store_id for row in saved_carts(client)] == [other["id"]]


def test_concurrent_unsubscribe_click_retries_after_losing_suppression_insert(client, monkeypatch):
    owner, shop, other, mail = reminded_in_two_stores(client)
    original, raced = api_main.cancel_cart_reminders, []

    def racing(db, cart):
        if not raced:  # a second click commits the suppression row after this request checked for it
            raced.append(True)
            with client.test_session_factory() as rival:
                rival.add(CartReminderSuppression(email_hash=cart.email_canon_hash))
                rival.commit()
        original(db, cart)

    monkeypatch.setattr(api_main, "cancel_cart_reminders", racing)
    assert client.post("/carts/unsubscribe", json={"token": unsubscribe_token(mail)}).status_code == 204
    assert raced and [row.status for row in reminders(client)] == ["sent"] and [row.store_id for row in saved_carts(client)] == [other["id"]]


def test_cart_token_is_store_scoped(client):
    owner = merchant(client)
    first = store(client, owner)
    second = store(client, owner, "Other Shop", "other-shop")
    first_item = product(client, owner, first["slug"])
    second_item = product(client, owner, second["slug"])
    client.post(f"/stores/{first['slug']}/carts", json=cart_payload(first_item))
    client.post(f"/stores/{second['slug']}/carts", json=cart_payload(second_item, email="other@example.com"))
    assert len(saved_carts(client)) == 2
    order = {"buyer_name": "Buyer Name", "buyer_email": "other@example.com", "delivery_address": "9 Main Street", "cart_token": "cart-token-0000000001", "items": [{"product_id": second_item["id"], "quantity": 1}]}
    assert client.post(f"/stores/{second['slug']}/orders", json=order).status_code == 201
    recovered = {row.store_id: row.recovered_at is not None for row in saved_carts(client)}
    assert recovered == {first["id"]: False, second["id"]: True}
    assert client.post(f"/stores/{second['slug']}/carts", json={"consent": False, "cart_token": "cart-token-0000000001"}).status_code == 204
    assert [row.store_id for row in saved_carts(client)] == [first["id"]]


def test_cart_purged_after_30_days(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    sweep(client, timedelta(days=29))
    assert len(saved_carts(client)) == 1
    sweep(client, timedelta(days=31))
    assert saved_carts(client) == []


def test_cart_save_is_rate_limited_per_ip(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    for _ in range(30):
        assert client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item)).status_code == 204
    limited = client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    assert limited.status_code == 429 and limited.headers["retry-after"] == "900"
    # Withdrawal is never charged or blocked, even with the budget exhausted.
    assert len(saved_carts(client)) == 1
    assert client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item, consent=False)).status_code == 204
    assert saved_carts(client) == []


def test_cart_save_requires_option_for_product_with_variants(client):
    owner = merchant(client)
    shop = store(client, owner)
    shirt = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "inventory": 3}]}).json()
    response = client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(shirt))
    assert response.status_code == 422 and response.json()["detail"] == "Choose an option for Shirt"


def test_one_cart_row_per_email_first_token_wins(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    path = f"/stores/{shop['slug']}/carts"
    client.post(path, json=cart_payload(item, token="first-token-00000001"))
    assert sweep(client, timedelta(hours=5)) == 1
    [before] = saved_carts(client)
    # Other tokens (and +tag aliases of the same inbox) never move or edit the first token's row.
    for index, email in enumerate(("shopper@example.com", "Shopper+promo@example.com", "shopper+x@example.com")):
        assert client.post(path, json={**cart_payload(item, token=f"spam-token-0000000{index}", email=email), "items": [{"product_id": item["id"], "quantity": 5}]}).status_code == 204
    [row] = saved_carts(client)
    assert row.id == before.id and row.reminded_at == before.reminded_at and row.cart_token_hash == api_main.token_digest("first-token-00000001")
    assert row.items == before.items and row.email == "shopper@example.com"
    assert sweep(client, timedelta(hours=10)) == 0 and len(reminders(client)) == 1
    # A token row that switches to an email already saved under another token is left as it was.
    client.post(path, json=cart_payload(item, token="other-token-00000001", email="other@example.com"))
    assert client.post(path, json=cart_payload(item, token="other-token-00000001")).status_code == 204
    assert [(row.cart_token_hash, row.email) for row in saved_carts(client)] == [
        (api_main.token_digest("first-token-00000001"), "shopper@example.com"), (api_main.token_digest("other-token-00000001"), "other@example.com")]


def test_sweep_sends_one_reminder_per_recipient_per_week_across_stores(client):
    owner = cart_owner(client)
    shops = [store(client, owner), store(client, owner, "Other Shop", "other-shop"), store(client, owner, "Third Shop", "third-shop")]
    # Gmail dots, googlemail.com and +tags all reach one inbox, so they share one weekly reminder.
    for shop, email in zip(shops, ("jane.doe@gmail.com", "JaneDoe+shop@googlemail.com", "j.a.n.e.d.o.e@gmail.com")):
        client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(product(client, owner, shop["slug"]), email=email))
    assert sweep(client, timedelta(hours=5)) == 3
    [mail] = reminders(client)
    assert mail.recipient == "jane.doe@gmail.com"  # the literal address is kept for delivery
    assert all(row.reminded_at is not None for row in saved_carts(client))
    # The dedupe reads the log, so it holds even after the delivered reminder is purged from the outbox.
    with client.test_session_factory() as db:
        assert db.scalars(select(CartReminderLog.email_canon_hash)).all() == [email_worker.email_hash("janedoe@gmail.com")]
        db.query(EmailOutbox).delete()
        db.query(AbandonedCart).update({"reminded_at": None})
        db.commit()
    assert sweep(client, timedelta(hours=5)) == 3 and reminders(client) == []
    with client.test_session_factory() as db:
        db.query(AbandonedCart).update({"reminded_at": None, "updated_at": datetime.now(timezone.utc) + timedelta(days=7)})
        db.commit()
    assert sweep(client, timedelta(days=7, hours=5)) == 3 and len(reminders(client)) == 1


def test_canonical_email_collapses_aliases():
    assert email_worker.canonical_email(" J.Doe+Promo@GoogleMail.com ") == "jdoe@gmail.com"
    assert email_worker.canonical_email("j.doe+a+b@example.com") == "j.doe@example.com"
    assert email_worker.email_hash("JDoe@gmail.com") == email_worker.email_hash("j.d.o.e+x@googlemail.com")
    assert email_worker.email_hash("j.doe@example.com") != email_worker.email_hash("jdoe@example.com")


def test_unsubscribe_suppresses_email_in_every_store(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    other = store(client, owner, "Other Shop", "other-shop")
    item = product(client, owner, shop["slug"])
    other_item = product(client, owner, other["slug"])
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    client.post(f"/stores/{other['slug']}/carts", json=cart_payload(other_item, token="other-cart-00000001"))
    sweep(client, timedelta(hours=5))
    raw = reminders(client)[0].body.split("cart_unsubscribe=", 1)[1].split()[0]
    with client.test_session_factory() as db:
        db.query(EmailOutbox).update({"status": "sent"})
        db.commit()
    assert client.post("/carts/unsubscribe", json={"token": raw}).status_code == 204
    with client.test_session_factory() as db:
        assert db.get(CartReminderSuppression, email_worker.email_hash("Shopper+alias@Example.com")) is not None
    assert client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item, token="new-cart-0000000001", email="shopper+alias@example.com")).status_code == 204
    assert [row.store_id for row in saved_carts(client)] == [other["id"]]
    # A suppressed bag that slipped in before the unsubscribe is marked, never mailed.
    with client.test_session_factory() as db:
        db.query(EmailOutbox).delete()
        db.query(AbandonedCart).update({"reminded_at": None})
        db.commit()
    assert sweep(client, timedelta(hours=5)) == 1 and reminders(client) == []


def test_sweep_caps_reminders_per_owner_per_day_across_stores(client, monkeypatch):
    monkeypatch.setattr(email_worker, "CART_REMINDERS_PER_OWNER_DAY", 2)
    owner = cart_owner(client)
    shops = [store(client, owner), store(client, owner, "Other Shop", "other-shop"), store(client, owner, "Third Shop", "third-shop")]
    for index, shop in enumerate(shops):
        client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(product(client, owner, shop["slug"]), token=f"cap-cart-00000000{index}", email=f"shopper{index}@example.com"))
    assert sweep(client, timedelta(hours=5)) == 2 and len(reminders(client)) == 2
    assert sum(row.reminded_at is None for row in saved_carts(client)) == 1
    assert sweep(client, timedelta(hours=6)) == 0
    # A second owner has their own budget.
    other_owner = cart_owner(client, "second-owner@example.com")
    other_shop = store(client, other_owner, "Second Owner", "second-owner")
    client.post(f"/stores/{other_shop['slug']}/carts", json=cart_payload(product(client, other_owner, other_shop["slug"]), token="cap-cart-000000009", email="other@example.com"))
    assert sweep(client, timedelta(hours=6)) == 1 and len(reminders(client)) == 3
    # The waiting bag goes out once the owner's budget frees up (bumped so it is not past the 48h cutoff).
    with client.test_session_factory() as db:
        db.query(AbandonedCart).filter(AbandonedCart.reminded_at.is_(None)).update({"updated_at": datetime.now(timezone.utc) + timedelta(days=1)})
        db.commit()
    assert sweep(client, timedelta(days=1, hours=5)) == 1 and len(reminders(client)) == 4


def test_sweep_skips_stores_whose_owner_is_unverified(client):
    owner = merchant(client)
    shop = store(client, owner)
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(product(client, owner, shop["slug"])))
    assert sweep(client, timedelta(hours=5)) == 0 and reminders(client) == []
    assert saved_carts(client)[0].reminded_at is None
    verify_email(client, owner)
    assert sweep(client, timedelta(hours=5)) == 1 and len(reminders(client)) == 1


def test_sweep_retires_bags_too_old_to_remind(client):
    owner = merchant(client)
    shop = store(client, owner)
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(product(client, owner, shop["slug"])))
    verify_email(client, owner)  # verified only after the bag sat unmailed for days
    assert sweep(client, timedelta(hours=49)) == 1 and reminders(client) == []
    assert saved_carts(client)[0].reminded_at is not None


def test_withdraw_and_unsubscribe_cancel_pending_reminder(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    path = f"/stores/{shop['slug']}/carts"
    client.post(path, json=cart_payload(item))
    client.post(path, json=cart_payload(item, token="second-cart-0000001", email="second@example.com"))
    sweep(client, timedelta(hours=5))
    assert len(reminders(client)) == 2
    assert client.post(path, json=cart_payload(item, consent=False)).status_code == 204
    assert [mail.recipient for mail in reminders(client)] == ["second@example.com"]
    raw = reminders(client)[0].body.split("cart_unsubscribe=", 1)[1].split()[0]
    assert client.post("/carts/unsubscribe", json={"token": raw}).status_code == 204
    assert reminders(client) == [] and saved_carts(client) == []


def test_sweep_purges_old_finished_reminders_only(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item, token="second-cart-0000001", email="second@example.com"))
    sweep(client, timedelta(hours=5))
    with client.test_session_factory() as db:
        first, second = db.scalars(select(EmailOutbox).order_by(EmailOutbox.id)).all()[-2:]
        first.status = "sent"
        db.commit()
    sweep(client, timedelta(days=29))
    assert len(reminders(client)) == 2
    sweep(client, timedelta(days=31))
    assert [mail.status for mail in reminders(client)] == ["pending"]


def test_sweep_fails_closed_without_public_url_outside_development(client, monkeypatch):
    owner = cart_owner(client)
    shop = store(client, owner)
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(product(client, owner, shop["slug"])))
    monkeypatch.delenv("PUBLIC_APP_URL", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    with client.test_session_factory() as db:  # unset ENVIRONMENT is not development
        assert email_worker.sweep_abandoned_carts(db, datetime.now(timezone.utc) + timedelta(hours=5)) == 0
    monkeypatch.setenv("ENVIRONMENT", "production")
    assert sweep(client, timedelta(hours=5)) == 0 and reminders(client) == []
    assert saved_carts(client)[0].reminded_at is None
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example.com")
    assert sweep(client, timedelta(hours=5)) == 1 and "https://shop.example.com/store.html" in reminders(client)[0].body


def test_sweep_isolates_a_failing_cart(client, monkeypatch):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item, token="second-cart-0000001", email="second@example.com"))
    original = email_worker.queue_cart_reminder

    def flaky(db, cart, now, app_url):
        queued = original(db, cart, now, app_url)
        db.flush()
        if cart.email == "shopper@example.com":
            raise ValueError("bad cart")  # after its reminder row was written, so the savepoint must undo it
        return queued

    monkeypatch.setattr(email_worker, "queue_cart_reminder", flaky)
    assert sweep(client, timedelta(hours=5)) == 2
    assert [mail.recipient for mail in reminders(client)] == ["second@example.com"]
    assert all(row.reminded_at is not None for row in saved_carts(client))


def test_sweep_marks_reminded_without_email_when_product_unpublished(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    update = {"name": item["name"], "price": "25.00", "inventory": item["inventory"], "category": "Accessories", "published": False}
    assert client.put(f"/stores/{shop['slug']}/products/{item['id']}", headers=owner, json=update).status_code == 200
    assert sweep(client, timedelta(hours=5)) == 1
    assert reminders(client) == []
    row = saved_carts(client)[0]
    assert row.reminded_at is not None and row.recovered_at is None


def test_sweep_skips_deleted_variant_without_crashing(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    shirt = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "inventory": 3}]}).json()
    variant_id = shirt["variants"][0]["id"]
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(shirt, variant_id=variant_id))
    with client.test_session_factory() as db:
        db.query(ProductVariant).filter(ProductVariant.id == variant_id).delete()
        db.commit()
    assert sweep(client, timedelta(hours=5)) == 1
    assert reminders(client) == []
    row = saved_carts(client)[0]
    assert row.reminded_at is not None


def test_reminder_email_never_includes_another_stores_product(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    other = store(client, owner, "Other Shop", "other-shop")
    item = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Special Item", "price": "9.99", "inventory": 5}).json()
    other_item = client.post(f"/stores/{other['slug']}/products", headers=owner, json={"name": "Special Item", "price": "999.00", "inventory": 5}).json()
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item, token="store-a-cart-000000"))
    client.post(f"/stores/{other['slug']}/carts", json=cart_payload(other_item, token="store-b-cart-000000", email="other@example.com"))
    assert sweep(client, timedelta(hours=5)) == 2
    mails = {mail.recipient: mail for mail in reminders(client)}
    assert "999.00" not in mails["shopper@example.com"].body
    assert "9.99" not in mails["other@example.com"].body


def test_place_order_idempotent_replay_does_not_reprocess_cart(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item, token="idem-cart-0000000001"))
    assert sweep(client, timedelta(hours=5)) == 1
    mark_reminders_sent(client)
    order = {"buyer_name": "Buyer Name", "buyer_email": "shopper@example.com", "delivery_address": "9 Main Street",
             "items": [{"product_id": item["id"], "quantity": 1}], "cart_token": "idem-cart-0000000001",
             "idempotency_key": "idem-key-0000000000000001"}
    first = client.post(f"/stores/{shop['slug']}/orders", json=order)
    assert first.status_code == 201 and first.json()["message"] == "Order received. Payment is due on delivery."
    replay = client.post(f"/stores/{shop['slug']}/orders", json=order)
    assert replay.status_code == 201 and replay.json()["message"] == "This order was already received."
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(Order.id))) == 1
        assert db.scalar(select(func.count(Order.id)).where(Order.recovered_from_reminder.is_(True))) == 1
    row = saved_carts(client)[0]
    assert row.recovered_at is not None
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]["recovered_orders"] == 1


def seed_cart_before_insert(monkeypatch, store_id, token, email):
    """Commit a conflicting row between save_cart's lookup and its insert, as a concurrent request would."""
    original = api_main.enforce_auth_limit

    def racing(db, scope, value):
        if scope == "cart-new-email-ip":
            db.add(AbandonedCart(store_id=store_id, cart_token_hash=api_main.token_digest(token), email=email, email_canon_hash=email_worker.email_hash(email), items="[]"))
            db.commit()
        return original(db, scope, value)

    monkeypatch.setattr(api_main, "enforce_auth_limit", racing)


def test_concurrent_save_for_same_token_applies_as_update(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    seed_cart_before_insert(monkeypatch, shop["id"], "cart-token-0000000001", "shopper@example.com")
    assert client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item)).status_code == 204
    [row] = saved_carts(client)
    assert json.loads(row.items) == [{"product_id": item["id"], "variant_id": None, "quantity": 2}]


def test_concurrent_save_for_same_email_other_token_is_noop(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    seed_cart_before_insert(monkeypatch, shop["id"], "racing-token-000000001", "shopper@example.com")
    assert client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item)).status_code == 204
    [row] = saved_carts(client)
    assert row.cart_token_hash == api_main.token_digest("racing-token-000000001") and row.items == "[]"


def test_order_from_another_device_matches_cart_by_email(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    assert sweep(client, timedelta(hours=5)) == 1 and len(reminders(client)) == 1
    order = {"buyer_name": "Buyer Name", "buyer_email": "Shopper+phone@Example.com", "delivery_address": "9 Main Street",
             "cart_token": "phone-cart-000000001", "items": [{"product_id": item["id"], "quantity": 1}]}
    assert client.post(f"/stores/{shop['slug']}/orders", json=order).status_code == 201
    assert reminders(client) == [] and saved_carts(client)[0].recovered_at is not None
    with client.test_session_factory() as db:
        assert db.scalar(select(Order.recovered_from_reminder)) is False  # the reminder it cancelled was never delivered


def test_withdrawal_from_second_device_deletes_row_by_email(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    path = f"/stores/{shop['slug']}/carts"
    client.post(path, json=cart_payload(item))
    client.post(path, json=cart_payload(item, token="bystander-cart-00001", email="bystander@example.com"))
    sweep(client, timedelta(hours=5))
    assert client.post(path, json={"consent": False, "cart_token": "phone-cart-000000001", "email": "SHOPPER@example.com"}).status_code == 204
    assert [row.email for row in saved_carts(client)] == ["bystander@example.com"]
    assert [mail.recipient for mail in reminders(client)] == ["bystander@example.com"]


def test_new_cart_emails_are_limited_per_ip_but_bag_edits_are_not(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    path = f"/stores/{shop['slug']}/carts"
    for index in range(5):
        assert client.post(path, json=cart_payload(item, token=f"new-cart-00000000{index}", email=f"victim{index}@example.com")).status_code == 204
    limited = client.post(path, json=cart_payload(item, token="new-cart-000000009", email="victim9@example.com"))
    assert limited.status_code == 429 and limited.headers["retry-after"] == "86400"
    # Editing an existing bag and re-saving a known email under another token do not create rows, so are not charged.
    assert client.post(path, json={**cart_payload(item, token="new-cart-000000000", email="victim0@example.com"), "items": [{"product_id": item["id"], "quantity": 3}]}).status_code == 204
    assert client.post(path, json=cart_payload(item, token="new-cart-000000008", email="victim1@example.com")).status_code == 204
    assert len(saved_carts(client)) == 5


def test_unsubscribe_link_works_after_bag_is_deleted(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    other = store(client, owner, "Other Shop", "other-shop")
    path = f"/stores/{shop['slug']}/carts"
    client.post(path, json=cart_payload(product(client, owner, shop["slug"])))
    sweep(client, timedelta(hours=5))
    raw = unsubscribe_token(reminders(client)[0])
    assert client.post(path, json={"consent": False, "cart_token": "cart-token-0000000001"}).status_code == 204
    assert saved_carts(client) == []
    # A bag in another store for the same inbox has a pending reminder the global unsubscribe must cancel.
    client.post(f"/stores/{other['slug']}/carts", json=cart_payload(product(client, owner, other["slug"]), token="other-cart-00000001"))
    with client.test_session_factory() as db:
        db.query(CartReminderLog).delete()
        db.commit()
    sweep(client, timedelta(hours=5))
    assert [mail.store_id for mail in reminders(client)] == [other["id"]]
    assert client.post("/carts/unsubscribe", json={"token": raw}).status_code == 204
    with client.test_session_factory() as db:
        assert db.get(CartReminderSuppression, email_worker.email_hash("shopper@example.com")) is not None
        assert db.get(CartUnsubscribeToken, api_main.token_digest(raw)) is not None  # retained, hashes only
    assert reminders(client) == [] and [row.store_id for row in saved_carts(client)] == [other["id"]]


def test_only_a_sent_reminder_credits_the_order(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    other = store(client, owner, "Other Shop", "other-shop")
    item = product(client, owner, shop["slug"], inventory=10)
    other_item = product(client, owner, other["slug"], inventory=10)
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    client.post(f"/stores/{other['slug']}/carts", json=cart_payload(other_item, token="other-cart-00000001"))
    # The other store's bag is marked reminded but skipped by the weekly cross-store dedupe, so no email exists for it.
    assert sweep(client, timedelta(hours=5)) == 2 and [mail.store_id for mail in reminders(client)] == [shop["id"]]
    assert all(row.reminded_at is not None for row in saved_carts(client))
    mark_reminders_sent(client)
    order = {"buyer_name": "Buyer Name", "buyer_email": "shopper@example.com", "delivery_address": "9 Main Street"}
    assert client.post(f"/stores/{other['slug']}/orders", json={**order, "cart_token": "other-cart-00000001", "items": [{"product_id": other_item["id"], "quantity": 1}]}).status_code == 201
    assert client.post(f"/stores/{shop['slug']}/orders", json={**order, "cart_token": "cart-token-0000000001", "items": [{"product_id": item["id"], "quantity": 1}]}).status_code == 201
    with client.test_session_factory() as db:
        assert dict(db.execute(select(Order.store_id, Order.recovered_from_reminder)).all()) == {other["id"]: False, shop["id"]: True}
    assert all(row.recovered_at is not None for row in saved_carts(client))
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]["recovered_orders"] == 1
    assert client.get(f"/stores/{other['slug']}/analytics", headers=owner).json()["funnel"]["recovered_orders"] == 0


def reminded_in_two_stores(client):
    """A sent reminder from the first store plus a pending one from a second store, both to the same inbox."""
    owner = cart_owner(client)
    shop = store(client, owner)
    other = store(client, owner, "Other Shop", "other-shop")
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(product(client, owner, shop["slug"])))
    sweep(client, timedelta(hours=5))
    [mail] = reminders(client)
    mark_reminders_sent(client)
    client.post(f"/stores/{other['slug']}/carts", json=cart_payload(product(client, owner, other["slug"]), token="other-cart-00000001"))
    with client.test_session_factory() as db:
        db.query(CartReminderLog).delete()
        db.commit()
    sweep(client, timedelta(hours=5))
    assert [(row.store_id, row.status) for row in reminders(client)] == [(shop["id"], "sent"), (other["id"], "pending")]
    return owner, shop, other, mail


def test_unsubscribe_link_is_slug_free_and_survives_store_rename(client):
    owner, shop, other, mail = reminded_in_two_stores(client)
    assert f"store.html#cart_unsubscribe={unsubscribe_token(mail)}" in mail.body and "slug=" not in mail.body.split("Stop bag reminders", 1)[1]
    # An unknown token is answered the same way and writes nothing.
    assert client.post("/carts/unsubscribe", json={"token": "x" * 43}).status_code == 204
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(CartReminderSuppression)) == 0
    settings = {"currency": "USD", "slug": "renamed-goods"}
    assert client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json=settings).status_code == 200
    assert client.post("/carts/unsubscribe", json={"token": unsubscribe_token(mail)}).status_code == 204
    with client.test_session_factory() as db:
        assert db.get(CartReminderSuppression, email_worker.email_hash("shopper@example.com")) is not None
    assert [row.status for row in reminders(client)] == ["sent"] and [row.store_id for row in saved_carts(client)] == [other["id"]]


def test_unsubscribe_link_survives_store_deletion(client):
    owner, shop, other, mail = reminded_in_two_stores(client)
    with client.test_session_factory() as db:
        db.execute(delete(Store).where(Store.id == shop["id"]))
        db.commit()
    assert client.post("/carts/unsubscribe", json={"token": unsubscribe_token(mail)}).status_code == 204
    with client.test_session_factory() as db:
        assert db.get(CartReminderSuppression, email_worker.email_hash("shopper@example.com")) is not None
        assert db.get(CartUnsubscribeToken, api_main.token_digest(unsubscribe_token(mail))) is not None
    assert [row.status for row in reminders(client) if row.store_id == other["id"]] == []
    assert other["id"] in [row.store_id for row in saved_carts(client)]


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="SQLite in this test suite never enables FK enforcement, so ON DELETE CASCADE/SET NULL are no-ops here")
def test_store_deletion_cascades_cart_and_nulls_unsubscribe_token_on_postgres(client):
    """abandoned_carts.store_id is ondelete=CASCADE and cart_unsubscribe_tokens.store_id is ondelete=SET NULL;
    a bulk `delete(Store)` (no ORM cascade) only proves those FK actions when the database itself enforces them."""
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item))
    assert sweep(client, timedelta(hours=5)) == 1
    raw = unsubscribe_token(reminders(client)[0])
    token_hash = api_main.token_digest(raw)
    with client.test_session_factory() as db:
        db.execute(delete(Store).where(Store.id == shop["id"]))
        db.commit()
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(AbandonedCart)) == 0  # CASCADE removed the bag with its store
        token = db.get(CartUnsubscribeToken, token_hash)
        assert token is not None and token.store_id is None  # SET NULL, row itself is retained
    # The link still works and still suppresses even though its store and bag are both gone.
    assert client.post("/carts/unsubscribe", json={"token": raw}).status_code == 204
    with client.test_session_factory() as db:
        assert db.get(CartReminderSuppression, email_worker.email_hash("shopper@example.com")) is not None


def test_order_matching_two_carts_by_token_and_email_credits_recovery_once(client):
    """One order can match two distinct AbandonedCart rows in the same store (one via cart_token, one via
    buyer_email); recovered_from_reminder must end up True from the sent one without creating a second Order
    or double-counting the funnel, regardless of which row the loop visits first."""
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    path = f"/stores/{shop['slug']}/carts"
    client.post(path, json=cart_payload(item, token="token-aaaaaaaaaaaaaa", email="alice@example.com"))
    assert sweep(client, timedelta(hours=5)) == 1
    mark_reminders_sent(client)
    # Never swept, so no EmailOutbox row exists for this cart at all: it cannot credit the order by itself.
    client.post(path, json=cart_payload(item, token="token-bbbbbbbbbbbbbb", email="bob@example.com"))
    assert len(saved_carts(client)) == 2
    order = {"buyer_name": "Buyer Name", "buyer_email": "bob@example.com", "delivery_address": "9 Main Street",
             "cart_token": "token-aaaaaaaaaaaaaa", "items": [{"product_id": item["id"], "quantity": 1}]}
    assert client.post(f"/stores/{shop['slug']}/orders", json=order).status_code == 201
    assert all(row.recovered_at is not None for row in saved_carts(client))
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Order)) == 1
        assert db.scalars(select(Order.recovered_from_reminder)).all() == [True]
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]["recovered_orders"] == 1


def test_sweep_purges_year_old_unsubscribe_tokens_but_keeps_suppressions(client):
    now = datetime.now(timezone.utc)
    with client.test_session_factory() as db:
        db.add_all([CartUnsubscribeToken(token_hash="a" * 64, email_canon_hash="e" * 64, created_at=now - timedelta(days=366)),
                    CartUnsubscribeToken(token_hash="b" * 64, email_canon_hash="e" * 64, created_at=now - timedelta(days=364)),
                    CartReminderSuppression(email_hash="e" * 64)])
        db.commit()
    sweep(client, timedelta(0))
    with client.test_session_factory() as db:
        assert db.scalars(select(CartUnsubscribeToken.token_hash)).all() == ["b" * 64]
        assert db.get(CartReminderSuppression, "e" * 64) is not None


def test_idempotent_order_replay_does_not_double_count_recovered_funnel(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item, token="replay-cart-000000001"))
    assert sweep(client, timedelta(hours=5)) == 1
    mark_reminders_sent(client)
    order = {"buyer_name": "Buyer Name", "buyer_email": "shopper@example.com", "delivery_address": "9 Main Street",
             "cart_token": "replay-cart-000000001", "idempotency_key": "replay-key-0000000001",
             "items": [{"product_id": item["id"], "quantity": 1}]}
    first = client.post(f"/stores/{shop['slug']}/orders", json=order)
    assert first.status_code == 201, first.text
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]["recovered_orders"] == 1
    # A retried submission (network retry, double click) with the same idempotency key must not re-run cart
    # recovery a second time -- it returns the cached order and touches nothing else.
    replay = client.post(f"/stores/{shop['slug']}/orders", json=order)
    assert replay.status_code == 201 and replay.json()["order_number"] == first.json()["order_number"]
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Order)) == 1
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]["recovered_orders"] == 1
