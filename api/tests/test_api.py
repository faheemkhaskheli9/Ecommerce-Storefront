import media
import json
import main as api_main
from datetime import datetime, timezone
from models import AuditLog, AuthAttempt, EmailOutbox, Notification, Product, Review
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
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


def completed_order(client, owner, slug, item, statuses=("confirmed", "packed", "shipped", "completed"), buyer_name="Buyer Name"):
    buyer = {"buyer_name": buyer_name, "buyer_email": "buyer@example.com", "buyer_phone": "555-0100",
             "delivery_address": "9 Main Street", "items": [{"product_id": item["id"], "quantity": 1}]}
    created = client.post(f"/stores/{slug}/orders", json=buyer)
    assert created.status_code == 201, created.text
    number = created.json()["order_number"]
    for status in statuses:
        assert client.patch(f"/stores/{slug}/orders/{number}?status={status}", headers=owner).status_code == 200
    return number, buyer


def review(client, slug, number, buyer, product_id, **overrides):
    body = {"order_number": number, "email": buyer["buyer_email"], "phone": buyer["buyer_phone"],
            "product_id": product_id, "rating": 4, "text": "Sturdy and well made.", **overrides}
    return client.post(f"/stores/{slug}/reviews", json=body)


def test_review_rejected_for_non_completed_order(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item, statuses=("confirmed", "packed", "shipped"))
    result = review(client, shop["slug"], number, buyer, item["id"])
    assert result.status_code == 409 and result.json()["detail"] == "Reviews open once the order is completed"


def test_review_wrong_phone_rejected_and_counts_toward_lookup_limit(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    for _ in range(9):
        assert review(client, shop["slug"], number, buyer, item["id"], phone="000-0000").status_code == 404
    track = client.get(f"/stores/{shop['slug']}/orders/track", params={"order_number": number, "email": buyer["buyer_email"], "phone": "000-0000"})
    assert track.status_code == 404  # tenth attempt, shared with order tracking
    limited = review(client, shop["slug"], number, buyer, item["id"])
    assert limited.status_code == 429 and limited.headers["retry-after"] == "900"
    assert client.get(f"/stores/{shop['slug']}/orders/track", params={"order_number": number, "email": buyer["buyer_email"], "phone": buyer["buyer_phone"]}).status_code == 429


def test_review_for_product_not_in_order_rejected(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    other = product(client, owner, shop["slug"], name="Clay mug")
    number, buyer = completed_order(client, owner, shop["slug"], item)
    result = review(client, shop["slug"], number, buyer, other["id"])
    assert result.status_code == 404 and result.json()["detail"] == "That product is not part of this order"


def test_duplicate_review_rejected(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    first = review(client, shop["slug"], number, buyer, item["id"])
    assert first.status_code == 201 and first.json()["status"] == "pending"
    assert review(client, shop["slug"], number, buyer, item["id"], rating=1).status_code == 409


def test_duplicate_review_is_blocked_by_database_constraint(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], number, buyer, item["id"]).status_code == 201
    with client.test_session_factory() as db:
        existing = db.scalar(select(Review))
        db.add(Review(store_id=existing.store_id, product_id=existing.product_id, order_id=existing.order_id, rating=5, body="Again", display_name="Buyer"))
        try:
            db.commit()
            raise AssertionError("duplicate review was stored")
        except IntegrityError:
            db.rollback()


def test_pending_review_not_public_and_approval_publishes_it(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    tracked = client.get(f"/stores/{shop['slug']}/orders/track", params={"order_number": number, "email": buyer["buyer_email"], "phone": buyer["buyer_phone"]})
    assert tracked.json()["items"][0]["product_id"] == item["id"]
    created = review(client, shop["slug"], number, buyer, item["id"], text="  Lovely tote.  ")
    assert created.status_code == 201, created.text
    public_path = f"/stores/{shop['slug']}/products/{item['id']}/reviews"
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["rating"] == {"average": None, "count": 0}
    assert client.get(public_path).json()["items"] == []
    pending = client.get(f"/stores/{shop['slug']}/reviews", headers=owner).json()["items"]
    assert pending[0]["order_number"] == number and pending[0]["product_name"] == "Linen tote" and pending[0]["text"] == "Lovely tote."
    approved = client.patch(f"/stores/{shop['slug']}/reviews/{created.json()['id']}?status=approved", headers=owner)
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["rating"] == {"average": 4.0, "count": 1}
    public = client.get(public_path).json()["items"]
    assert public[0]["display_name"] == "Buyer" and public[0]["text"] == "Lovely tote." and public[0]["rating"] == 4
    assert "order_number" not in public[0] and "email" not in public[0]
    assert client.get(f"/stores/{shop['slug']}/reviews", headers=owner).json()["items"] == []
    with client.test_session_factory() as db:
        assert db.scalar(select(AuditLog).where(AuditLog.action == "review.approved")) is not None


def test_rejected_review_stays_hidden_and_bad_status_422(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"]).json()["id"]
    path = f"/stores/{shop['slug']}/reviews"
    assert client.patch(f"{path}/{review_id}?status=pending", headers=owner).status_code == 422
    assert client.get(f"{path}?status=bogus", headers=owner).status_code == 422
    assert client.patch(f"{path}/{review_id}?status=rejected", headers=owner).json()["status"] == "rejected"
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["rating"]["count"] == 0
    assert client.get(f"/stores/{shop['slug']}/products/{item['id']}/reviews").json()["items"] == []
    assert [r["id"] for r in client.get(f"{path}?status=rejected", headers=owner).json()["items"]] == [review_id]
    assert len(client.get(f"{path}?status=all", headers=owner).json()["items"]) == 1


def test_review_moderation_is_tenant_scoped(client):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    store(client, stranger, "Other Shop", "other-shop")
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"]).json()["id"]
    assert client.get(f"/stores/{shop['slug']}/reviews", headers=stranger).status_code == 404
    assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=approved", headers=stranger).status_code == 404
    assert client.patch(f"/stores/other-shop/reviews/{review_id}?status=approved", headers=stranger).status_code == 404
    assert client.get("/stores/other-shop/reviews", headers=stranger).json()["items"] == []


def test_review_text_over_1000_chars_and_rating_out_of_range_rejected(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], number, buyer, item["id"], text="x" * 1001).status_code == 422
    assert review(client, shop["slug"], number, buyer, item["id"], text="   ").status_code == 422
    assert review(client, shop["slug"], number, buyer, item["id"], rating=0).status_code == 422
    assert review(client, shop["slug"], number, buyer, item["id"], rating=6).status_code == 422
    assert review(client, shop["slug"], number, buyer, item["id"], text="x" * 1000, rating=5).status_code == 201


def test_deleting_product_removes_its_reviews(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], number, buyer, item["id"]).status_code == 201
    assert client.delete(f"/stores/{shop['slug']}/products/{item['id']}", headers=owner).status_code == 204
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(Review.id))) == 0
    assert client.get(f"/stores/{shop['slug']}/reviews?status=all", headers=owner).json()["items"] == []


def test_fulfillment_role_gets_404_on_review_moderation(client):
    """fulfillment has manage_orders/manage_products/view_analytics but not manage_messages (see ROLE_PERMISSIONS)."""
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"]).json()["id"]
    staff = merchant(client, "fulfillment@example.com")
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": "fulfillment@example.com", "role": "fulfillment"}).status_code == 201
    verify_email(client, staff)
    assert client.get(f"/stores/{shop['slug']}/orders", headers=staff).status_code == 200  # sanity: staff is otherwise active
    assert client.get(f"/stores/{shop['slug']}/reviews", headers=staff).status_code == 404
    assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=approved", headers=staff).status_code == 404


def test_average_rating_across_multiple_approved_reviews_rounds_to_one_decimal(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=3)
    for rating in (5, 5, 4):  # mean 4.6666... must round, not truncate, to one decimal
        number, buyer = completed_order(client, owner, shop["slug"], item)
        review_id = review(client, shop["slug"], number, buyer, item["id"], rating=rating).json()["id"]
        assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=approved", headers=owner).status_code == 200
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["rating"] == {"average": 4.7, "count": 3}


def test_public_product_reviews_pagination_via_before_id(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=3)
    ids = []
    for i in range(3):
        number, buyer = completed_order(client, owner, shop["slug"], item)
        review_id = review(client, shop["slug"], number, buyer, item["id"], text=f"Review {i}").json()["id"]
        assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=approved", headers=owner).status_code == 200
        ids.append(review_id)
    path = f"/stores/{shop['slug']}/products/{item['id']}/reviews"
    page1 = client.get(path, params={"limit": 2}).json()
    assert [r["text"] for r in page1["items"]] == ["Review 2", "Review 1"]
    assert page1["next_before_id"] == ids[1]
    page2 = client.get(path, params={"limit": 2, "before_id": page1["next_before_id"]}).json()
    assert [r["text"] for r in page2["items"]] == ["Review 0"]
    assert page2["next_before_id"] is None


def test_product_reviews_for_another_stores_product_id_returns_empty(client):
    owner = merchant(client)
    shop = store(client, owner)
    other_owner = merchant(client, "other-owner@example.com")
    other_shop = store(client, other_owner, "Other Shop", "other-shop-reviews")
    other_item = product(client, other_owner, other_shop["slug"])
    number, buyer = completed_order(client, other_owner, other_shop["slug"], other_item)
    review_id = review(client, other_shop["slug"], number, buyer, other_item["id"]).json()["id"]
    assert client.patch(f"/stores/{other_shop['slug']}/reviews/{review_id}?status=approved", headers=other_owner).status_code == 200
    # Approved review exists for other_item, but requested through the wrong store slug -> must not leak across tenants.
    cross_tenant = client.get(f"/stores/{shop['slug']}/products/{other_item['id']}/reviews")
    assert cross_tenant.status_code == 200
    assert cross_tenant.json()["items"] == []
    assert client.get(f"/stores/{other_shop['slug']}/products/{other_item['id']}/reviews").json()["items"] != []


def test_approved_review_can_be_unpublished_by_rejecting(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"]).json()["id"]
    assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=approved", headers=owner).json()["status"] == "approved"
    public_path = f"/stores/{shop['slug']}/products/{item['id']}/reviews"
    assert len(client.get(public_path).json()["items"]) == 1
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["rating"]["count"] == 1
    assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=rejected", headers=owner).json()["status"] == "rejected"
    assert client.get(public_path).json()["items"] == []
    assert client.get(f"/stores/{shop['slug']}").json()["products"][0]["rating"] == {"average": None, "count": 0}


def pending_review_fields(client, owner, slug, field):
    return [r[field] for r in client.get(f"/stores/{slug}/reviews", headers=owner).json()["items"]]


def test_display_name_uses_first_word_or_customer_for_risky_names(client):
    owner = merchant(client)
    shop = store(client, owner)
    cases = {"Solo": "Solo", "Ana Lopez": "Ana", "Abcdefghijklmnopqrst X": "Abcdefghijklmnopqrst",
             "Supercalifragilisticexpialidocioussupercalifr": "Customer",  # single 45-char word
             "ana@example.com Lopez": "Customer", "Agent007 Bond": "Customer",
             '"onfocus=x Lopez': "Customer", "<b> Lopez": "Customer", "O'Brien Kelly": "O'Brien", "Anne-Marie Lopez": "Anne-Marie"}
    item = product(client, owner, shop["slug"], inventory=len(cases))
    for buyer_name, expected in cases.items():
        number, buyer = completed_order(client, owner, shop["slug"], item, buyer_name=buyer_name)
        assert review(client, shop["slug"], number, buyer, item["id"]).status_code == 201
        assert pending_review_fields(client, owner, shop["slug"], "display_name")[0] == expected


def test_track_returns_review_name_only_once_order_completed(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item, statuses=("confirmed",), buyer_name="ana@example.com Lopez")
    params = {"order_number": number, "email": buyer["buyer_email"], "phone": buyer["buyer_phone"]}
    track = f"/stores/{shop['slug']}/orders/track"
    assert "review_name" not in client.get(track, params=params).json()
    for status in ("packed", "shipped", "completed"):
        assert client.patch(f"/stores/{shop['slug']}/orders/{number}?status={status}", headers=owner).status_code == 200
    assert client.get(track, params=params).json()["review_name"] == "Customer"  # same rule as submit_review


def test_review_custom_display_name_overrides_derived_and_is_cleaned(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=3)
    number, buyer = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], number, buyer, item["id"], display_name="x" * 41).status_code == 422
    assert review(client, shop["slug"], number, buyer, item["id"], display_name="  Jo‮​\x07 B.  ").status_code == 201
    assert pending_review_fields(client, owner, shop["slug"], "display_name") == ["Jo B."]
    number, buyer = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], number, buyer, item["id"], display_name=" ​ ").status_code == 201
    assert pending_review_fields(client, owner, shop["slug"], "display_name")[0] == "Buyer"  # blank falls back to derived


def test_review_text_strips_control_and_format_characters_but_keeps_newlines(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=2)
    number, buyer = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], number, buyer, item["id"], text="Nice\x00 bag‮⁦\nReally​ good \U0001f469‍\U0001f4bb").status_code == 201
    assert pending_review_fields(client, owner, shop["slug"], "text") == ["Nice bag\nReally good \U0001f469‍\U0001f4bb"]  # ZWJ emoji kept whole
    number, buyer = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], number, buyer, item["id"], text="​‮\x00").status_code == 422


def test_reviews_of_unpublished_product_are_not_public(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"]).json()["id"]
    assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=approved", headers=owner).status_code == 200
    public_path = f"/stores/{shop['slug']}/products/{item['id']}/reviews"
    assert len(client.get(public_path).json()["items"]) == 1
    with client.test_session_factory() as db:
        db.get(Product, item["id"]).published = False
        db.commit()
    hidden = client.get(public_path)
    assert hidden.status_code == 200 and hidden.json()["items"] == []


def test_reapproving_approved_review_is_idempotent_without_second_audit_row(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"]).json()["id"]
    path = f"/stores/{shop['slug']}/reviews/{review_id}?status=approved"
    assert client.patch(path, headers=owner).status_code == 200
    again = client.patch(path, headers=owner)
    assert again.status_code == 200 and again.json()["status"] == "approved"
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "review.approved")) == 1
