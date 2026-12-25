import csv
import io
import logging
import media
import json
import os
import subprocess
import sys
import email_worker
import observability
import main as api_main
from datetime import datetime, timedelta, timezone
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import mock
import pytest
from fastapi.testclient import TestClient
from models import (
    AbandonedCart,
    AuditLog,
    AuthAttempt,
    CallSignal,
    CartReminderLog,
    CartReminderSuppression,
    CartUnsubscribeToken,
    EmailOutbox,
    InventoryAdjustment,
    Notification,
    Order,
    OrderHistoryToken,
    OrderItem,
    OrderLookupAttempt,
    Product,
    ProductVariant,
    Review,
    Store,
    StorefrontEvent,
    WorkerHeartbeat,
)
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from conftest import TEST_DATABASE_URL, merchant, product, store, verification_token, verify_email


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
    public = client.get(f"/stores/{shop['slug']}/catalog")
    assert public.status_code == 200
    assert public.json()["items"][0]["id"] == item["id"]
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
    payload = {
        "buyer_name": "Ayesha Malik",
        "buyer_email": "ayesha@example.com",
        "buyer_phone": "0300 0000001",
        "delivery_address": "12 Garden Road, Karachi",
        "items": [{"product_id": item["id"], "quantity": 2}],
    }
    result = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert result.status_code == 201, result.text
    assert result.json()["total"] == 39.9
    assert result.json()["payment_method"] == "cash_on_delivery"
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 1
    headers = owner
    orders = client.get(f"/stores/{shop['slug']}/orders", headers=headers)
    assert orders.status_code == 200 and orders.json()["items"][0]["buyer_name"] == "Ayesha Malik"


def test_order_rejects_out_of_stock_and_products_cannot_cross_stores(client):
    owner = merchant(client)
    first = store(client, owner, "First Shop", "first-shop")
    second = store(client, owner, "Second Shop", "second-shop")
    item = product(client, owner, first["slug"], inventory=1)
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 2}],
    }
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
    bad_image = client.post(
        f"/stores/{shop['slug']}/products", headers=headers, json={"name": "Unsafe image", "price": "3.99", "image_key": "products/1/unsafe.svg"}
    )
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
    assert (
        client.post(
            f"/stores/{other_shop['slug']}/products", headers=owner, json={"name": "Wrong store", "price": "2.00", "image_key": data["key"]}
        ).status_code
        == 422
    )


def test_owner_can_advance_order_status_but_another_tenant_cannot(client):
    headers = merchant(client)
    shop = store(client, headers)
    item = product(client, headers, shop["slug"])
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    order = client.post(f"/stores/{shop['slug']}/orders", json=payload).json()
    assert client.patch(f"/stores/{shop['slug']}/orders/{order['order_number']}?status=confirmed", headers=headers).json()["status"] == "confirmed"
    assert client.patch(f"/stores/{shop['slug']}/orders/{order['order_number']}?status=cancelled", headers=headers).json()["status"] == "cancelled"
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 4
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
    settings = {"currency": "PKR", "shipping_fee": "100.00", "tax_rate": "5.00", "seo_title": "Sunday Market", "seo_description": "Local handmade crafts"}
    assert client.patch(f"{path}/settings", headers=stranger, json=settings).status_code == 404
    result = client.patch(f"{path}/settings", headers=owner, json=settings)
    assert result.status_code == 200, result.text
    assert result.json()["currency"] == "PKR"
    public = client.get(path).json()
    assert public["currency"] == "PKR" and "cod_risk_threshold" not in public


def test_names_that_reach_email_subjects_are_single_line(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner, name="Sunday\nGoods\u202e")
    assert shop["name"] == "Sunday Goods"
    path = f"/stores/{shop['slug']}"
    assert client.patch(path, headers=owner, json={"name": "Sunday\r\n  Market"}).json()["name"] == "Sunday Market"
    assert client.patch(path, headers=owner, json={"name": "\n\nA\n"}).status_code == 422  # length is checked after cleaning
    settings = {"currency": "USD", "name": "Market\tDay"}
    assert client.patch(f"{path}/settings", headers=owner, json=settings).json()["name"] == "Market Day"
    assert product(client, owner, shop["slug"], name="Linen\ntote")["name"] == "Linen tote"
    imported = client.post(f"{path}/products/import.csv", headers={**owner, "Content-Type": "text/csv"}, content='name,price,inventory\n"Cotton\nbag",10,1\n')
    assert imported.json()["imported"] == 1
    assert "Cotton bag" in client.get(f"{path}/exports/products.csv", headers=owner).text
    # buyer_email becomes the To header, so a comma list (third-party relay) or a newline is refused.
    for bad in ("buyer@example.com,victim@example.org", "postmaster,buyer@example.com", "buyer@example.com\nBcc: x@y.z"):
        assert client.post(f"{path}/orders", json=order_payload(1, buyer_email=bad)).status_code == 422
    # Rows queued before names were cleaned still send instead of failing all retries.
    monkeypatch.setenv("SMTP_HOST", "smtp.example.com")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "shop@example.com")
    monkeypatch.setenv("SMTP_STARTTLS", "false")
    with mock.patch.object(email_worker.smtplib, "SMTP") as smtp:
        email_worker.send_email("buyer@example.com", "Order confirmed - Sunday\nGoods", "body")
    sent = smtp.return_value.send_message.call_args.args[0]
    assert sent["Subject"] == "Order confirmed - Sunday Goods"


def test_checkout_calculates_discount_tax_shipping_and_notifications(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="100.00", inventory=3)
    settings = {"currency": "PKR", "shipping_fee": "100.00", "tax_rate": "10.00", "seo_title": "", "seo_description": ""}
    client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json=settings)
    assert client.post(f"/stores/{shop['slug']}/discounts", headers=owner, json={"code": "save10", "kind": "percent", "value": "10"}).status_code == 201
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "discount_code": "save10",
        "idempotency_key": "checkout-once-key-123",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    result = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert result.status_code == 201, result.text
    assert result.json()["subtotal"] == 100 and result.json()["discount"] == 10
    assert result.json()["tax"] == 9 and result.json()["shipping"] == 100
    assert result.json()["total"] == 199 and result.json()["currency"] == "PKR"
    duplicate = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert duplicate.status_code == 201 and duplicate.json()["order_number"] == result.json()["order_number"]
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 2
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
    order = client.post(
        f"/stores/{shop['slug']}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "b@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": item["id"], "quantity": 1}],
        },
    ).json()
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
        "buyer_phone": "+92 300 0000001",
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
    assert result.json()["status"] == "unconfirmed"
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
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "555-0100",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 2}],
    }
    first = client.post(f"/stores/{shop['slug']}/orders", json=payload).json()
    second_payload = {**payload, "buyer_email": "buyer2@example.com", "buyer_phone": "555-0101", "idempotency_key": "analytics-order-key-0002"}
    client.post(f"/stores/{shop['slug']}/orders", json=second_payload)
    for status in ("confirmed", "packed", "shipped", "completed"):
        client.patch(f"/stores/{shop['slug']}/orders/{first['order_number']}?status={status}", headers=owner)
    analytics = client.get(f"/stores/{shop['slug']}/analytics", headers=owner)
    assert analytics.status_code == 200
    assert analytics.json()["order_count"] == 2
    assert analytics.json()["gross_sales"] == 40
    assert analytics.json()["top_products"][0]["units_sold"] == 2
    assert (
        client.get(f"/stores/{shop['slug']}/analytics", headers=owner, params={"start_date": "2099-01-01", "end_date": "2099-01-02"}).json()["order_count"] == 0
    )
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner, params={"start_date": "2099-01-02", "end_date": "2099-01-01"}).status_code == 422
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=other).status_code == 404


def test_analytics_funnel_is_tenant_scoped_and_counts_orders_not_events(client):
    owner = merchant(client)
    shop = store(client, owner)
    other_shop = store(client, merchant(client, "other@example.com"), "Other Shop", "other-shop")
    item = product(client, owner, shop["slug"], inventory=10)

    def event(slug, event_type, **extra):
        assert client.post(f"/stores/{slug}/events", json={"session_id": "session-0001", "event_type": event_type, **extra}).status_code == 204

    for event_type in ("store_view", "store_view", "cart_add", "checkout_start", "checkout_complete", "checkout_complete", "checkout_complete"):
        event(shop["slug"], event_type)
    event(shop["slug"], "product_view", product_id=item["id"])
    for event_type in ("store_view",) * 5 + ("checkout_complete",):
        event(other_shop["slug"], event_type)
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "555-0100",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    assert client.post(f"/stores/{shop['slug']}/orders", json=payload).status_code == 201
    funnel = client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]
    assert funnel == {
        "store_views": 2,
        "product_views": 1,
        "searches": 0,
        "cart_adds": 1,
        "checkout_starts": 1,
        "checkout_completes": 1,
        "cart_conversion_rate": 1.0,
        "checkout_completion_rate": 1.0,
        "store_conversion_rate": 0.5,
        "recovered_orders": 0,
    }
    future = client.get(f"/stores/{shop['slug']}/analytics", headers=owner, params={"start_date": "2099-01-01", "end_date": "2099-01-02"}).json()["funnel"]
    assert future["store_views"] == 0 and future["checkout_completes"] == 0


def test_top_viewed_products_and_searches_are_tenant_scoped(client):
    owner = merchant(client)
    shop = store(client, owner)
    other_owner = merchant(client, "other@example.com")
    other_shop = store(client, other_owner, "Other Shop", "other-shop")
    quiet = product(client, owner, shop["slug"], name="Quiet Item")
    popular = product(client, owner, shop["slug"], name="Popular Item")
    theirs = product(client, other_owner, other_shop["slug"], name="Their Item")

    def event(slug, event_type, session="session-0001", **extra):
        assert client.post(f"/stores/{slug}/events", json={"session_id": session, "event_type": event_type, **extra}).status_code == 204

    for _ in range(3):
        event(shop["slug"], "product_view", product_id=popular["id"])
    event(shop["slug"], "product_view", product_id=quiet["id"])
    event(shop["slug"], "search")
    event(shop["slug"], "search", session="session-0002")
    for _ in range(9):
        event(other_shop["slug"], "product_view", product_id=theirs["id"])
    analytics = client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()
    assert analytics["top_viewed_products"] == [{"name": "Popular Item", "views": 3}, {"name": "Quiet Item", "views": 1}]
    assert analytics["funnel"]["searches"] == 2 and analytics["funnel"]["product_views"] == 4
    assert analytics["analytics_enabled"] is True
    # A product from another shop is rejected at ingestion, so it can never reach this list.
    assert (
        client.post(f"/stores/{shop['slug']}/events", json={"session_id": "session-0003", "event_type": "product_view", "product_id": theirs["id"]}).status_code
        == 422
    )
    dated = client.get(f"/stores/{shop['slug']}/analytics", headers=owner, params={"start_date": "2099-01-01", "end_date": "2099-01-02"}).json()
    assert dated["top_viewed_products"] == []


def test_a_store_can_turn_storefront_analytics_off(client):
    owner = merchant(client)
    shop = store(client, owner)
    assert client.get(f"/stores/{shop['slug']}").json()["analytics_enabled"] is True
    assert set_commerce(client, owner, shop["slug"], analytics_enabled=False)["analytics_enabled"] is False
    assert client.get(f"/stores/{shop['slug']}").json()["analytics_enabled"] is False
    with client.test_session_factory() as db:
        attempts_before = db.scalar(select(func.count(AuthAttempt.id)))
    assert client.post(f"/stores/{shop['slug']}/events", json={"session_id": "session-0001", "event_type": "store_view"}).status_code == 204
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(StorefrontEvent.id))) == 0
        assert db.scalar(select(func.count(AuthAttempt.id))) == attempts_before  # not even a rate-limit row for a dropped beacon
    analytics = client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()
    assert analytics["analytics_enabled"] is False and analytics["funnel"]["store_views"] == 0
    assert set_commerce(client, owner, shop["slug"], analytics_enabled=True)["analytics_enabled"] is True
    assert client.post(f"/stores/{shop['slug']}/events", json={"session_id": "session-0001", "event_type": "store_view"}).status_code == 204
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]["store_views"] == 1


def test_retention_deletes_storefront_events_older_than_the_cutoff(client):
    owner = merchant(client)
    shop = store(client, owner)
    for session in ("session-old0", "session-new0"):
        assert client.post(f"/stores/{shop['slug']}/events", json={"session_id": session, "event_type": "store_view"}).status_code == 204
    with client.test_session_factory() as db:
        event = db.scalar(select(StorefrontEvent).where(StorefrontEvent.session_id == "session-old0"))
        event.created_at = datetime.now(timezone.utc) - timedelta(days=30, minutes=1)
        db.commit()
    assert client.post(f"/stores/{shop['slug']}/retention/apply", headers=owner).json()["deleted_events"] == 0  # retention off by default
    set_commerce(client, owner, shop["slug"], retention_days=30)
    result = client.post(f"/stores/{shop['slug']}/retention/apply", headers=owner).json()
    assert result["deleted_events"] == 1
    with client.test_session_factory() as db:
        assert db.scalars(select(StorefrontEvent.session_id)).all() == ["session-new0"]


def test_customer_order_lookup_is_rate_limited(client):
    owner = merchant(client)
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}/orders/track"
    for _ in range(10):
        response = client.get(path, params={"order_number": "MISSING1", "email": "buyer@example.com", "phone": "555"})
        assert response.status_code == 404
    limited = client.get(path, params={"order_number": "MISSING1", "email": "buyer@example.com", "phone": "555"})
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
    buyer = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "555-0100",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    order = client.post(f"/stores/{shop['slug']}/orders", json=buyer).json()
    started = client.post(
        f"/stores/{shop['slug']}/conversations",
        json={
            "order_number": order["order_number"],
            "email": buyer["buyer_email"],
            "phone": buyer["buyer_phone"],
            "message": "Can you share the delivery estimate?",
        },
    )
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
    assert (
        client.post(
            f"{path}/calls/{call_id}/signals", headers=customer_headers, json={"type": "answer", "description": {"type": "answer", "sdp": "v=0"}}
        ).status_code
        == 201
    )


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
    assert (
        client.post(
            f"{path}/products/import.csv", headers={**owner, "Content-Type": "text/csv"}, content='name,price,inventory\n=HYPERLINK("https://bad"),10,1\n'
        ).status_code
        == 201
    )
    exported = client.get(f"{path}/exports/products.csv", headers=owner).text
    assert "'=HYPERLINK" in exported
    item = client.get(f"{path}/products", headers=owner).json()["items"][0]
    order = client.post(
        f"{path}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "buyer@example.com",
            "buyer_phone": "555-0100",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": item["id"], "quantity": 1}],
        },
    ).json()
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
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, _limit):
            return json.dumps({"Answer": [{"type": 16, "data": f'"{result.json()["verification_token"]}"'}]}).encode()

    monkeypatch.setattr(api_main.urllib.request, "urlopen", lambda *_args, **_kwargs: FakeDNSResponse())
    verified = client.post(f"/stores/{shop['slug']}/domain/verify", headers=owner)
    assert verified.status_code == 200 and verified.json()["verified"] is True, verified.text
    assert client.get("/domains/resolve", params={"host": "shop.example.com:443"}).json()["slug"] == shop["slug"]
    allowed = client.options("/stores", headers={"Origin": "https://shop.example.com", "Access-Control-Request-Method": "GET"})
    assert allowed.headers["access-control-allow-origin"] == "https://shop.example.com"


def test_product_variants_control_checkout_price_stock_and_cancellation(client):
    owner = merchant(client)
    shop = store(client, owner)
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "25.00",
            "inventory": 0,
            "variants": [
                {"name": "Small", "sku": "SHIRT-S", "price": "20.00", "inventory": 2},
                {"name": "Large", "sku": "SHIRT-L", "inventory": 1},
            ],
        },
    )
    assert created.status_code == 201, created.text
    product_data = created.json()
    small, large = product_data["variants"]
    public = client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]
    assert len(public["variants"]) == 2
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "555-0100",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": product_data["id"], "variant_id": small["id"], "quantity": 2}],
    }
    order = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert order.status_code == 201, order.text
    assert order.json()["subtotal"] == 40
    exhausted = client.post(f"/stores/{shop['slug']}/orders", json={**payload, "buyer_email": "other@example.com", "buyer_phone": "555-0101"})
    assert exhausted.status_code == 409
    assert client.patch(f"/stores/{shop['slug']}/orders/{order.json()['order_number']}?status=cancelled", headers=owner).status_code == 200
    refreshed = client.get(f"/stores/{shop['slug']}/products", headers=owner).json()["items"][0]
    assert next(v for v in refreshed["variants"] if v["id"] == small["id"])["inventory"] == 2
    missing_choice = client.post(
        f"/stores/{shop['slug']}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "last@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": product_data["id"], "quantity": 1}],
        },
    )
    assert missing_choice.status_code == 422
    invalid_variant = client.post(
        f"/stores/{shop['slug']}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "last@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": product_data["id"], "variant_id": 99999, "quantity": 1}],
        },
    )
    assert invalid_variant.status_code == 422


def test_merchant_orders_are_paged_newest_first_by_id_cursor(client):
    owner = merchant(client)
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}"
    tote = product(client, owner, shop["slug"], inventory=10)
    mug = product(client, owner, shop["slug"], name="Clay mug", inventory=10)
    placed = []
    for n, items in enumerate([[tote], [tote, mug], [tote]]):
        created = client.post(
            f"{path}/orders",
            json={
                "buyer_name": "Buyer Name",
                "buyer_email": f"buyer{n}@example.com",
                "buyer_phone": "+923000000001",
                "delivery_address": "9 Main Street",
                "items": [{"product_id": item["id"], "quantity": 1} for item in items],
            },
        )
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
    settings = {
        "currency": "USD",
        "shipping_fee": "0.00",
        "tax_rate": "0.00",
        "discount_code": None,
        "discount_percent": "0.00",
        "seo_title": "",
        "seo_description": "",
        "low_stock_threshold": threshold,
    }
    return client.patch(f"/stores/{slug}/settings", headers=headers, json=settings)


def buy(client, slug, product_id, quantity, n, variant_id=None):
    line = {"product_id": product_id, "quantity": quantity, "variant_id": variant_id}
    result = client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": f"buyer{n}@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [line],
        },
    )
    assert result.status_code == 201, result.text
    return result.json()["order_number"]


def verify(client, headers, email):
    assert client.post("/auth/email-verification/request", headers=headers).status_code == 200
    with client.test_session_factory() as db:
        message = db.scalar(select(EmailOutbox).where(EmailOutbox.recipient == email, EmailOutbox.event_key.like("email-verification:%")))
        assert message is not None
        token = message.body.split("verify_email=", 1)[1].split()[0]
    confirmed = client.post("/auth/email-verification/confirm", headers=headers, json={"token": token})
    assert confirmed.status_code == 200, confirmed.text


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
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "25.00",
            "inventory": 0,
            "variants": [{"name": "Small", "inventory": 3}, {"name": "Large", "inventory": 5}],
        },
    ).json()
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
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "25.00",
            "inventory": 0,
            "variants": [{"name": "Small", "inventory": 5}, {"name": "Large", "inventory": 5}],
        },
    ).json()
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


def test_product_low_stock_threshold_overrides_store_level(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 3)
    quiet = client.post(
        f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Quiet mug", "price": "9.00", "inventory": 5, "low_stock_threshold": 0}
    ).json()
    eager = client.post(
        f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Eager mug", "price": "9.00", "inventory": 10, "low_stock_threshold": 8}
    ).json()
    assert quiet["low_stock_threshold"] == 0 and eager["low_stock_threshold"] == 8
    buy(client, shop["slug"], quiet["id"], 4, 1)  # 5 -> 1 crosses the store's 3, but this product opted out
    assert low_stock_alerts(client) == ([], [])
    buy(client, shop["slug"], eager["id"], 3, 2)  # 10 -> 7 is above the store's 3, below the product's 8
    notes, _ = low_stock_alerts(client)
    assert len(notes) == 1 and "Eager mug: 7 left" in notes[0].body
    items = client.get(f"/stores/{shop['slug']}/catalog").json()["items"]
    assert items and all("low_stock_threshold" not in p for p in items)
    assert (
        client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Bad mug", "price": "9.00", "low_stock_threshold": -1}).status_code == 422
    )


def test_low_stock_alert_batches_two_crossing_lines_into_one_order_alert(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 3)
    first = product(client, owner, shop["slug"], name="Linen tote", inventory=5)
    second = product(client, owner, shop["slug"], name="Wool scarf", inventory=4)
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": first["id"], "quantity": 3}, {"product_id": second["id"], "quantity": 3}],
    }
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
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "idempotency_key": "retry-key-0123456789",
        "items": [{"product_id": item["id"], "quantity": 3}],
    }
    first = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert first.status_code == 201, first.text
    retry = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert retry.status_code == 201 and retry.json()["order_number"] == first.json()["order_number"]
    notes, emails = low_stock_alerts(client)
    assert len(notes) == 1 and len(emails) == 1
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 2


def test_order_cancellation_restock_does_not_fire_low_stock_alert(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_threshold(client, owner, shop["slug"], 3)
    item = product(client, owner, shop["slug"], inventory=5)
    number = buy(client, shop["slug"], item["id"], 3, 1)
    assert len(low_stock_alerts(client)[0]) == 1
    cancelled = client.patch(f"/stores/{shop['slug']}/orders/{number}?status=cancelled", headers=owner)
    assert cancelled.status_code == 200, cancelled.text
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 5
    assert len(low_stock_alerts(client)[0]) == 1


def test_invite_before_signup_grants_nothing_until_email_verified(client):
    owner = merchant(client)
    shop = store(client, owner)
    invited_email = "staff@example.com"
    invited = client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": invited_email, "role": "manager"})
    assert invited.status_code == 201, invited.text
    assert invited.json()["active"] is False
    staff = merchant(client, invited_email)
    assert client.get("/stores", headers=staff).json() == []
    assert client.get(f"/stores/{shop['slug']}/products", headers=staff).status_code == 404
    team = client.get(f"/stores/{shop['slug']}/team", headers=owner).json()
    assert team[0]["active"] is False
    verify(client, staff, invited_email)
    stores = client.get("/stores", headers=staff).json()
    assert len(stores) == 1 and stores[0]["slug"] == shop["slug"] and stores[0]["role"] == "manager"
    assert client.get(f"/stores/{shop['slug']}/products", headers=staff).status_code == 200
    team = client.get(f"/stores/{shop['slug']}/team", headers=owner).json()
    assert team[0]["active"] is True


def test_inviting_existing_unverified_account_grants_nothing_until_verified(client):
    owner = merchant(client)
    shop = store(client, owner)
    staff_email = "staff2@example.com"
    staff = merchant(client, staff_email)
    added = client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": staff_email, "role": "support"})
    assert added.status_code == 201, added.text
    assert added.json()["active"] is False
    assert client.get(f"/stores/{shop['slug']}/orders", headers=staff).status_code == 404
    verify(client, staff, staff_email)
    assert client.get(f"/stores/{shop['slug']}/orders", headers=staff).status_code == 200
    settings_update = client.patch(f"/stores/{shop['slug']}", headers=staff, json={"name": "New Name", "description": "x"})
    assert settings_update.status_code == 404


def test_unverified_member_cannot_read_store_conversations(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    buyer = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "555-0100",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    order = client.post(f"/stores/{shop['slug']}/orders", json=buyer).json()
    started = client.post(
        f"/stores/{shop['slug']}/conversations",
        json={
            "order_number": order["order_number"],
            "email": buyer["buyer_email"],
            "phone": buyer["buyer_phone"],
            "message": "Can you share the delivery estimate?",
        },
    )
    assert started.status_code == 201, started.text
    conversation_id = started.json()["conversation_id"]
    staff_email = "convo-staff@example.com"
    staff = merchant(client, staff_email)
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": staff_email, "role": "manager"}).status_code == 201
    path = f"/stores/{shop['slug']}/conversations/{conversation_id}/messages"
    assert client.get(path, headers=staff).status_code == 404
    verify(client, staff, staff_email)
    assert client.get(path, headers=staff).status_code == 200


def test_unverified_owner_keeps_full_access(client):
    owner = merchant(client)
    shop = store(client, owner)
    stores = client.get("/stores", headers=owner).json()
    assert len(stores) == 1 and stores[0]["slug"] == shop["slug"] and stores[0]["role"] == "owner"
    assert client.get(f"/stores/{shop['slug']}/team", headers=owner).status_code == 200


def test_email_verification_confirm_requires_sign_in(client):
    headers = merchant(client)
    assert client.post("/auth/email-verification/request", headers=headers).status_code == 200
    with client.test_session_factory() as db:
        message = db.scalar(select(EmailOutbox).where(EmailOutbox.recipient == "owner@example.com", EmailOutbox.event_key.like("email-verification:%")))
        assert message is not None
        token = message.body.split("verify_email=", 1)[1].split()[0]
    assert client.post("/auth/email-verification/confirm", json={"token": token}).status_code == 401
    assert client.get("/auth/me", headers=headers).json()["email_verified"] is False


def test_verification_link_cannot_verify_a_different_account(client):
    owner = merchant(client)
    shop = store(client, owner)
    invited_email = "staff@example.com"
    attacker = merchant(client, invited_email)  # squats the invitee's address before the invite exists
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": invited_email, "role": "manager"}).status_code == 201
    assert client.post("/auth/email-verification/request", headers=attacker).status_code == 200
    with client.test_session_factory() as db:
        message = db.scalar(select(EmailOutbox).where(EmailOutbox.recipient == invited_email, EmailOutbox.event_key.like("email-verification:%")))
        assert message is not None
        attacker_token = message.body.split("verify_email=", 1)[1].split()[0]
    victim = merchant(client, "victim@example.com")
    hijack = client.post("/auth/email-verification/confirm", headers=victim, json={"token": attacker_token})
    assert hijack.status_code == 400
    assert client.get("/auth/me", headers=attacker).json()["email_verified"] is False
    assert client.get(f"/stores/{shop['slug']}/products", headers=attacker).status_code == 404
    # the token was never consumed by the mismatched attempt, so the attacker's own account can still use it
    own_confirm = client.post("/auth/email-verification/confirm", headers=attacker, json={"token": attacker_token})
    assert own_confirm.status_code == 200, own_confirm.text


def test_password_reset_marks_email_verified_and_activates_invite(client):
    owner = merchant(client)
    shop = store(client, owner)
    invited_email = "squatter@example.com"
    merchant(client, invited_email)  # unverified account already sits on the invited address
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": invited_email, "role": "manager"}).status_code == 201
    assert client.post("/auth/password-reset/request", json={"email": invited_email}).status_code == 200
    with client.test_session_factory() as db:
        message = db.scalar(select(EmailOutbox).where(EmailOutbox.recipient == invited_email, EmailOutbox.event_key.like("password-reset:%")))
        assert message is not None
        token = message.body.split("token=", 1)[1].split()[0]
    assert client.post("/auth/password-reset/confirm", json={"token": token, "new_password": "new-secure-password-77"}).status_code == 204
    login = client.post("/auth/login", json={"email": invited_email, "password": "new-secure-password-77"})
    assert login.status_code == 200
    new_headers = {"Authorization": f"Bearer {login.json()['token']}"}
    assert client.get("/auth/me", headers=new_headers).json()["email_verified"] is True
    assert client.get(f"/stores/{shop['slug']}/products", headers=new_headers).status_code == 200


def test_inviting_verified_account_is_active_immediately(client):
    owner = merchant(client)
    shop = store(client, owner)
    staff_email = "verified-staff@example.com"
    staff = merchant(client, staff_email)
    verify(client, staff, staff_email)
    invited = client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": staff_email, "role": "manager"})
    assert invited.status_code == 201, invited.text
    assert invited.json()["active"] is True
    assert client.get(f"/stores/{shop['slug']}/products", headers=staff).status_code == 200


def order_payload(product_id, quantity=1, **extra):
    return {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": product_id, "quantity": quantity}],
        **extra,
    }


def test_orders_are_rate_limited_per_ip_with_retry_after(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "order-ip", (2, 3600))
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    path = f"/stores/{shop['slug']}/orders"
    assert client.post(path, json=order_payload(item["id"], 11)).status_code == 409  # failed orders cost no order-ip budget
    buy(client, shop["slug"], item["id"], 1, 1)
    buy(client, shop["slug"], item["id"], 1, 2)
    limited = client.post(path, json=order_payload(item["id"]))
    assert limited.status_code == 429 and limited.headers["retry-after"] == "3600"
    assert limited.json()["detail"] == "Too many orders from this connection. Try again later."
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 8
    monkeypatch.setattr(api_main, "client_ip", lambda request: "10.9.9.9")
    assert client.post(path, json=order_payload(item["id"])).status_code == 201


def test_many_orders_from_rotating_ips_are_not_blocked_store_wide(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "order-ip", (1, 3600))
    rotating_ips(monkeypatch)
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=30)
    for n in range(25):
        buy(client, shop["slug"], item["id"], 1, n)
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 5


def test_ipv6_clients_share_an_order_bucket_per_64(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "order-ip", (1, 3600))
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    path = f"/stores/{shop['slug']}/orders"
    for ip, expected in [
        ("2001:db8:1:2::1", 201),
        ("2001:db8:1:2:ffff::9", 429),
        ("2001:db8:1:3::1", 201),
        ("203.0.113.5", 201),
        ("203.0.113.6", 201),
        ("::ffff:198.51.100.1", 201),
        ("::ffff:198.51.100.2", 201),
        ("198.51.100.1", 429),
    ]:
        monkeypatch.setattr(api_main, "client_ip", lambda request, ip=ip: ip)
        assert client.post(path, json=order_payload(item["id"])).status_code == expected, ip


def test_cart_and_history_ip_limits_bucket_ipv6_per_64(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    seen = []
    original = api_main.enforce_auth_limit
    monkeypatch.setattr(api_main, "enforce_auth_limit", lambda db, scope, value: seen.append((scope, value)) or original(db, scope, value))
    monkeypatch.setattr(api_main, "client_ip", lambda request: "2001:db8:1:2::7")
    assert client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item)).status_code == 204
    assert client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "buyer@example.com"}).status_code == 202
    bucket = api_main.ip_bucket("2001:db8:1:2::7")
    assert {scope for scope, value in seen if value == bucket} >= {"cart-ip", "cart-new-email-ip", "history-ip"}
    assert api_main.ip_bucket("not-an-ip") == "not-an-ip"
    assert api_main.ip_bucket("::ffff:1.2.3.4") == "1.2.3.4" != api_main.ip_bucket("::ffff:5.6.7.8")
    assert api_main.ip_bucket("fe80::1%eth0") == "fe80::/64"


def test_bad_discount_codes_are_limited_per_ip_without_blocking_plain_checkout(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "discount-fail-ip", (2, 3600))
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    path = f"/stores/{shop['slug']}/orders"
    for n in range(3):
        buy(client, shop["slug"], item["id"], 1, n)
        assert client.post(path, json=order_payload(item["id"], 11, discount_code="GUESS0")).status_code == 409  # stock errors cost no discount budget
    for code in ("GUESS1", "GUESS2"):
        assert client.post(path, json=order_payload(item["id"], discount_code=code)).status_code == 422
    limited = client.post(path, json=order_payload(item["id"], discount_code="GUESS3"))
    assert limited.status_code == 429 and limited.json()["detail"] == "Too many discount code attempts. Remove the code or try again later."
    assert client.post(path, json=order_payload(item["id"])).status_code == 201  # plain checkout from the same IP still works
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 6


def test_failed_order_leaves_no_rows_and_no_stock_change(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=5)
    models = (Order, OrderItem, Notification, EmailOutbox)
    with client.test_session_factory() as db:
        before = [db.scalar(select(func.count(model.id))) for model in models]
    failed = client.post(f"/stores/{shop['slug']}/orders", json=order_payload(item["id"], discount_code="NOPE"))
    assert failed.status_code == 422 and failed.json()["detail"] == "That discount code is not valid"
    with client.test_session_factory() as db:
        assert [db.scalar(select(func.count(model.id))) for model in models] == before
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 5


def test_idempotent_order_replay_is_not_limited_or_counted(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "order-ip", (1, 3600))
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    path = f"/stores/{shop['slug']}/orders"
    payload = order_payload(item["id"], idempotency_key="replay-key-0123456789")
    first = client.post(path, json=payload)
    assert first.status_code == 201, first.text
    with client.test_session_factory() as db:
        before = db.scalar(select(func.count(AuthAttempt.id)))
    replay = client.post(path, json=payload)
    assert replay.status_code == 201 and replay.json()["order_number"] == first.json()["order_number"]
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(AuthAttempt.id))) == before
    assert client.post(path, json=order_payload(item["id"])).status_code == 429


def event_count(client):
    with client.test_session_factory() as db:
        return db.scalar(select(func.count(StorefrontEvent.id)))


def test_storefront_events_over_session_limit_are_dropped_silently(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "event-session", (2, 600))
    shop = store(client, merchant(client))
    path = f"/stores/{shop['slug']}/events"
    for _ in range(3):
        assert client.post(path, json={"session_id": "session-aaaa", "event_type": "store_view"}).status_code == 204
    assert event_count(client) == 2
    assert client.post(path, json={"session_id": "session-bbbb", "event_type": "store_view"}).status_code == 204
    assert event_count(client) == 3


def test_storefront_events_over_ip_limit_are_dropped_silently(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "event-ip", (2, 600))
    shop = store(client, merchant(client))
    for index in range(3):
        assert client.post(f"/stores/{shop['slug']}/events", json={"session_id": f"session-{index:04d}", "event_type": "store_view"}).status_code == 204
    assert event_count(client) == 2


def test_429d_order_leaves_no_order_row_no_stock_change_and_no_email(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "order-ip", (0, 3600))  # blocked before any order work starts
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=5)
    blocked = client.post(f"/stores/{shop['slug']}/orders", json=order_payload(item["id"]))
    assert blocked.status_code == 429
    assert client.get(f"/stores/{shop['slug']}/orders", headers=owner).json()["total"] == 0
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == 5
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(EmailOutbox.id)).where(EmailOutbox.event_key.like("order:%"))) == 0


def test_order_ip_ceiling_is_shared_across_different_stores(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "order-ip", (2, 3600))
    owner_a = merchant(client, "owner-a@example.com")
    shop_a = store(client, owner_a, name="Shop A", slug="shop-a")
    item_a = product(client, owner_a, shop_a["slug"], inventory=10)
    buy(client, shop_a["slug"], item_a["id"], 1, 1)
    buy(client, shop_a["slug"], item_a["id"], 1, 2)
    owner_b = merchant(client, "owner-b@example.com")
    shop_b = store(client, owner_b, name="Shop B", slug="shop-b")
    item_b = product(client, owner_b, shop_b["slug"], inventory=10)
    limited = client.post(f"/stores/{shop_b['slug']}/orders", json=order_payload(item_b["id"]))
    assert limited.status_code == 429
    assert client.get(f"/stores/{shop_b['slug']}/catalog").json()["items"][0]["inventory"] == 10


def test_storefront_event_errors_do_not_consume_session_or_ip_budget(client, monkeypatch):
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "event-session", (1, 600))
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "event-ip", (1, 600))
    shop = store(client, merchant(client))
    for _ in range(3):
        assert client.post("/stores/no-such-store/events", json={"session_id": "session-cccc", "event_type": "store_view"}).status_code == 404
    for _ in range(3):
        unavailable = client.post(f"/stores/{shop['slug']}/events", json={"session_id": "session-cccc", "event_type": "product_view", "product_id": 999999})
        assert unavailable.status_code == 422
    assert event_count(client) == 0
    assert client.post(f"/stores/{shop['slug']}/events", json={"session_id": "session-cccc", "event_type": "store_view"}).status_code == 204
    assert event_count(client) == 1


def audit_actions(client, action):
    with client.test_session_factory() as db:
        return db.scalars(select(AuditLog.resource_id).where(AuditLog.action == action)).all()


def status_emails(client, number):
    with client.test_session_factory() as db:
        return db.scalars(select(EmailOutbox).where(EmailOutbox.event_key.like(f"order:{number}:status:%"))).all()


def test_merchant_sets_courier_tracking_and_customer_sees_it(client):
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
    number = client.post(f"/stores/{shop['slug']}/orders", json=payload).json()["order_number"]
    path = f"/stores/{shop['slug']}/orders/{number}"
    result = client.patch(path, headers=owner, params={"courier": " TCS ", "tracking_number": "TCS123456"})
    assert result.status_code == 200, result.text
    assert result.json() == {"order_number": number, "status": "unconfirmed", "payment_status": "pending", "courier": "TCS", "tracking_number": "TCS123456"}
    tracked = client.get(
        f"/stores/{shop['slug']}/orders/track", params={"order_number": number, "email": payload["buyer_email"], "phone": payload["buyer_phone"]}
    ).json()
    assert (tracked["courier"], tracked["tracking_number"]) == ("TCS", "TCS123456")
    listed = client.get(f"/stores/{shop['slug']}/orders", headers=owner).json()["items"][0]
    assert (listed["courier"], listed["tracking_number"]) == ("TCS", "TCS123456")
    assert "TCS123456" in client.get(f"/stores/{shop['slug']}/exports/orders.csv", headers=owner).text
    assert audit_actions(client, "order.tracking_updated") == [number]
    assert status_emails(client, number) == []
    client.patch(path, headers=owner, params={"tracking_number": "=HYPERLINK(1)"})
    assert "'=HYPERLINK" in client.get(f"/stores/{shop['slug']}/exports/orders.csv", headers=owner).text


def test_status_email_includes_tracking_when_present(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    tracked, plain = buy(client, shop["slug"], item["id"], 1, 1), buy(client, shop["slug"], item["id"], 1, 2)
    client.patch(f"/stores/{shop['slug']}/orders/{tracked}", headers=owner, params={"courier": "TCS", "tracking_number": "TCS123456"})
    for number in (tracked, plain):
        assert client.patch(f"/stores/{shop['slug']}/orders/{number}?status=confirmed", headers=owner).status_code == 200
    [email] = status_emails(client, tracked)
    assert email.event_key == f"order:{tracked}:status:confirmed"
    assert "\n\nCourier: TCS\nTracking number: TCS123456" in email.body
    [other] = status_emails(client, plain)
    assert "Tracking number" not in other.body and "Courier" not in other.body


def test_tracking_field_lengths_are_validated(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number = buy(client, shop["slug"], item["id"], 1, 1)
    path = f"/stores/{shop['slug']}/orders/{number}"
    assert client.patch(path, headers=owner, params={"courier": "C" * 61}).status_code == 422
    assert client.patch(path, headers=owner, params={"tracking_number": "T" * 81}).status_code == 422
    listed = client.get(f"/stores/{shop['slug']}/orders", headers=owner).json()["items"][0]
    assert (listed["courier"], listed["tracking_number"]) == (None, None)
    assert audit_actions(client, "order.tracking_updated") == []
    result = client.patch(path, headers=owner, params={"courier": "C" * 60, "tracking_number": "T" * 80})
    assert result.status_code == 200 and result.json()["courier"] == "C" * 60 and result.json()["tracking_number"] == "T" * 80


def test_status_only_update_keeps_tracking_and_blank_clears_it(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number = buy(client, shop["slug"], item["id"], 1, 1)
    path = f"/stores/{shop['slug']}/orders/{number}"
    client.patch(path, headers=owner, params={"courier": "TCS", "tracking_number": "TCS123456"})
    kept = client.patch(f"{path}?status=confirmed", headers=owner).json()
    assert (kept["status"], kept["courier"], kept["tracking_number"]) == ("confirmed", "TCS", "TCS123456")
    cleared = client.patch(path, headers=owner, params={"tracking_number": "   "}).json()
    assert (cleared["status"], cleared["courier"], cleared["tracking_number"]) == ("confirmed", "TCS", None)
    assert len(audit_actions(client, "order.tracking_updated")) == 2
    client.patch(path, headers=owner, params={"courier": "TCS"})
    assert len(audit_actions(client, "order.tracking_updated")) == 2


def test_status_param_is_now_optional_but_empty_is_rejected(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number = buy(client, shop["slug"], item["id"], 1, 1)
    path = f"/stores/{shop['slug']}/orders/{number}"
    assert client.patch(f"{path}?status=", headers=owner).status_code == 422
    assert client.patch(path, headers=owner).status_code == 422
    assert audit_actions(client, "order.tracking_updated") == [] and audit_actions(client, "order.status_changed") == []
    assert status_emails(client, number) == []


def test_tracking_update_is_scoped_to_the_owning_store(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number = buy(client, shop["slug"], item["id"], 1, 1)
    other_owner = merchant(client, "other@example.com")
    other_shop = store(client, other_owner, "Other Shop", "other-shop")
    # Same order number, wrong store: owner_store's store_id filter must keep this a 404, not a cross-tenant write.
    result = client.patch(f"/stores/{other_shop['slug']}/orders/{number}", headers=other_owner, params={"courier": "TCS", "tracking_number": "TCS999"})
    assert result.status_code == 404
    untouched = client.get(f"/stores/{shop['slug']}/orders", headers=owner).json()["items"][0]
    assert (untouched["courier"], untouched["tracking_number"]) == (None, None)
    assert audit_actions(client, "order.tracking_updated") == []


def test_setting_tracking_on_a_cancelled_order_has_no_restock_or_email_side_effects(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=5)
    number = buy(client, shop["slug"], item["id"], 2, 1)
    path = f"/stores/{shop['slug']}/orders/{number}"
    assert client.patch(f"{path}?status=cancelled", headers=owner).status_code == 200
    restocked = client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"]
    result = client.patch(path, headers=owner, params={"courier": "TCS", "tracking_number": "TCS123456"})
    assert result.status_code == 200, result.text
    assert (result.json()["status"], result.json()["courier"], result.json()["tracking_number"]) == ("cancelled", "TCS", "TCS123456")
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["inventory"] == restocked
    assert audit_actions(client, "order.tracking_updated") == [number]
    assert audit_actions(client, "order.status_changed") == [number]  # only from the earlier cancellation, not this tracking-only patch
    assert len(status_emails(client, number)) == 1  # the cancellation email only; the tracking-only patch sends nothing further


def test_csv_export_escapes_formula_prefixed_courier(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number = buy(client, shop["slug"], item["id"], 1, 1)
    client.patch(f"/stores/{shop['slug']}/orders/{number}", headers=owner, params={"courier": "+92 300 excel-formula", "tracking_number": "@SUM(1,1)"})
    exported = client.get(f"/stores/{shop['slug']}/exports/orders.csv", headers=owner).text
    assert "'+92 300 excel-formula" in exported
    assert "'@SUM(1,1)" in exported


def cod_order(client, slug, product_id, phone="+923000000001", n=1, quantity=1):
    result = client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": f"buyer{n}@example.com",
            "buyer_phone": phone,
            "delivery_address": "9 Main Street",
            "items": [{"product_id": product_id, "quantity": quantity}],
        },
    )
    assert result.status_code == 201, result.text
    return result.json()


def listed_order(client, headers, slug, number):
    return next(o for o in client.get(f"/stores/{slug}/orders", headers=headers).json()["items"] if o["order_number"] == number)


def set_commerce(client, headers, slug, **fields):
    result = client.patch(f"/stores/{slug}/settings", headers=headers, json={"currency": "USD", **fields})
    assert result.status_code == 200, result.text
    return result.json()


def stock(client, slug):
    return client.get(f"/stores/{slug}/catalog").json()["items"][0]["inventory"]


def test_checkout_requires_valid_phone_and_normalizes_it(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    base = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    path = f"/stores/{shop['slug']}/orders"
    assert client.post(path, json=base).status_code == 422
    for bad in ["123", "abc1234567", "1" * 16, "+92 300 12ab567"]:
        assert client.post(path, json={**base, "buyer_phone": bad}).status_code == 422, bad
    assert stock(client, shop["slug"]) == 4
    order = cod_order(client, shop["slug"], item["id"], phone="+92 (300) 000-0001")
    assert listed_order(client, owner, shop["slug"], order["order_number"])["buyer_phone"] == "+923000000001"


def test_new_order_is_unconfirmed_with_whatsapp_link(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="25.00", inventory=5)
    order = cod_order(client, shop["slug"], item["id"])
    assert order["status"] == "unconfirmed" and "confirm before shipping" in order["message"]
    listed = listed_order(client, owner, shop["slug"], order["order_number"])
    assert listed["status"] == "unconfirmed"
    assert listed["whatsapp_url"].startswith("https://wa.me/923000000001?text=")
    assert f"%23{order['order_number']}" in listed["whatsapp_url"] and "USD%2025.00" in listed["whatsapp_url"]
    usd_local = cod_order(client, shop["slug"], item["id"], phone="03000000001", n=2)
    assert listed_order(client, owner, shop["slug"], usd_local["order_number"])["whatsapp_url"].startswith("https://wa.me/03000000001?text=")
    set_commerce(client, owner, shop["slug"], currency="PKR")
    pkr_local = cod_order(client, shop["slug"], item["id"], phone="0300 0000001", n=3)
    assert listed_order(client, owner, shop["slug"], pkr_local["order_number"])["whatsapp_url"].startswith("https://wa.me/923000000001?text=")
    assert "unconfirmed_cancel_hours" not in client.get(f"/stores/{shop['slug']}").json()
    with client.test_session_factory() as db:
        email = db.scalar(select(EmailOutbox).where(EmailOutbox.event_key == f"order:{order['order_number']}:customer-confirmation"))
        assert "confirm before shipping" in email.body


def test_unconfirmed_order_confirm_and_reject_transitions(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    item = product(client, owner, slug, inventory=5)
    first = cod_order(client, slug, item["id"])["order_number"]
    second = cod_order(client, slug, item["id"], n=2, quantity=2)["order_number"]
    assert stock(client, slug) == 2
    assert client.patch(f"/stores/{slug}/orders/{first}?status=packed", headers=owner).status_code == 409
    assert client.patch(f"/stores/{slug}/orders/{first}?status=confirmed", headers=owner).status_code == 200
    assert listed_order(client, owner, slug, first)["whatsapp_url"] is None
    assert client.patch(f"/stores/{slug}/orders/{second}?status=cancelled", headers=owner).status_code == 200
    rejected = listed_order(client, owner, slug, second)
    assert rejected["status"] == "cancelled" and rejected["payment_status"] == "cancelled"
    assert stock(client, slug) == 4
    assert client.patch(f"/stores/{slug}/orders/{second}?status=confirmed", headers=owner).status_code == 409


def test_stale_unconfirmed_orders_auto_cancel_and_restock(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    assert set_commerce(client, owner, slug, unconfirmed_cancel_hours=2)["unconfirmed_cancel_hours"] == 2
    item = product(client, owner, slug, inventory=5)
    confirmed = cod_order(client, slug, item["id"])["order_number"]
    stale = cod_order(client, slug, item["id"], n=2, quantity=2)["order_number"]
    client.patch(f"/stores/{slug}/orders/{confirmed}?status=confirmed", headers=owner)
    assert stock(client, slug) == 2
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow()) == 0
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow() + timedelta(hours=3)) == 1
        assert db.scalar(select(EmailOutbox).where(EmailOutbox.event_key == f"order:{stale}:status:cancelled")) is not None
        assert db.scalar(select(AuditLog).where(AuditLog.resource_id == stale, AuditLog.actor_user_id.is_(None))) is not None
    assert listed_order(client, owner, slug, stale)["status"] == "cancelled"
    assert listed_order(client, owner, slug, confirmed)["status"] == "confirmed"
    assert stock(client, slug) == 4


def test_auto_cancel_skips_unconfirmed_orders_with_a_recorded_payment(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    set_commerce(client, owner, slug, unconfirmed_cancel_hours=2)
    item = product(client, owner, slug, inventory=5)
    paid = cod_order(client, slug, item["id"])["order_number"]
    unpaid = cod_order(client, slug, item["id"], n=2)["order_number"]
    assert client.patch(f"/stores/{slug}/orders/{paid}?payment_status=paid", headers=owner).status_code == 200
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow() + timedelta(hours=3)) == 1
    assert listed_order(client, owner, slug, paid)["status"] == "unconfirmed"
    assert listed_order(client, owner, slug, unpaid)["status"] == "cancelled"


def test_worker_imports_main_in_production_without_web_secrets():
    env = {**os.environ, "ENVIRONMENT": "production", "DATABASE_URL": "sqlite://"}
    env.pop("MEDIA_SIGNING_KEY", None)
    env.pop("ALLOWED_ORIGINS", None)
    code = "import email_worker, main; assert callable(main.cancel_stale_unconfirmed_orders)"
    result = subprocess.run([sys.executable, "-c", code], cwd=os.path.dirname(os.path.dirname(__file__)), env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_server_startup_still_rejects_weak_production_config(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("MEDIA_SIGNING_KEY", raising=False)
    with pytest.raises(RuntimeError, match="MEDIA_SIGNING_KEY"):
        with TestClient(api_main.app):
            pass
    monkeypatch.setenv("MEDIA_SIGNING_KEY", "k" * 32)
    monkeypatch.setattr(api_main, "origins", ["http://localhost:8788"])
    with pytest.raises(RuntimeError, match="ALLOWED_ORIGINS"):
        with TestClient(api_main.app):
            pass


def test_production_startup_requires_https_public_app_url(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("MEDIA_SIGNING_KEY", "k" * 32)
    monkeypatch.setattr(api_main, "origins", ["https://shop.example"])
    monkeypatch.delenv("PUBLIC_APP_URL", raising=False)
    with pytest.raises(RuntimeError, match="PUBLIC_APP_URL"):
        with TestClient(api_main.app):
            pass
    monkeypatch.setenv("PUBLIC_APP_URL", "http://shop.example")
    with pytest.raises(RuntimeError, match="PUBLIC_APP_URL"):
        with TestClient(api_main.app):
            pass
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example")
    api_main.check_production_config()  # the guard is satisfied; a TestClient here would use the real database


def test_worker_startup_requires_https_public_app_url(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.delenv("PUBLIC_APP_URL", raising=False)
    with pytest.raises(RuntimeError, match="PUBLIC_APP_URL"):
        email_worker.main()  # raises before the delivery loop starts


def test_public_app_url_guard_is_off_outside_production(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "development")
    monkeypatch.delenv("PUBLIC_APP_URL", raising=False)
    api_main.check_public_app_url()


def test_health_reports_version(client):
    body = client.get("/health").json()
    assert body == {"status": "ok", "database": "ready", "version": "1.0.0", "worker": "unknown"}


def test_health_reports_worker_heartbeat_and_stays_200_when_stale(client, monkeypatch):
    monkeypatch.setattr(email_worker, "SessionLocal", client.test_session_factory)
    email_worker.record_heartbeat()
    email_worker.record_heartbeat()  # updates the same row
    assert client.get("/health").json()["worker"] == "ok"
    with client.test_session_factory() as db:
        row = db.scalars(select(WorkerHeartbeat)).one()
        row.seen_at = datetime.now(timezone.utc) - timedelta(minutes=11)
        db.commit()
    stale = client.get("/health")
    assert stale.status_code == 200 and stale.json()["worker"] == "stale" and stale.json()["status"] == "ok"
    monkeypatch.setenv("WORKER_STALE_SECONDS", "900")
    assert client.get("/health").json()["worker"] == "ok"
    monkeypatch.setenv("WORKER_STALE_SECONDS", "ten")  # a typo falls back to the default
    assert client.get("/health").json()["worker"] == "stale"


class StopLoop(BaseException):
    pass


def test_worker_loop_records_a_heartbeat_even_when_sweeps_fail(client, monkeypatch):
    def broken():
        raise RuntimeError("sweep down")

    def stop(_seconds):
        raise StopLoop

    monkeypatch.setattr(email_worker, "SessionLocal", client.test_session_factory)
    for name in ("sweep_unconfirmed_orders", "sweep_store_retention"):
        monkeypatch.setattr(email_worker, name, broken)
    monkeypatch.setattr(email_worker.time, "sleep", stop)
    with pytest.raises(StopLoop):
        email_worker.main()
    assert client.get("/health").json()["worker"] == "ok"


def test_admin_diagnostics_show_worker_and_queue(client, monkeypatch):
    monkeypatch.setattr(email_worker, "SessionLocal", client.test_session_factory)
    monkeypatch.setenv("PLATFORM_ADMIN_EMAILS", "root@example.com")
    root = merchant(client, "root@example.com")
    verify_email(client, root)
    with client.test_session_factory() as db:
        db.execute(delete(EmailOutbox))
        db.commit()
    empty = client.get("/admin/diagnostics", headers=root).json()
    assert (empty["worker"], empty["worker_seen_at"], empty["email_pending"], empty["email_oldest_pending_minutes"]) == ("unknown", None, 0, None)
    email_worker.record_heartbeat()
    with client.test_session_factory() as db:
        for minutes in (5, 90):
            created = datetime.now(timezone.utc) - timedelta(minutes=minutes, seconds=5)
            db.add(EmailOutbox(event_key=f"q-{minutes}", recipient="b@example.com", subject="s", body="b", created_at=created))
        db.commit()
    body = client.get("/admin/diagnostics", headers=root).json()
    assert (body["worker"], body["email_pending"], body["email_oldest_pending_minutes"]) == ("ok", 2, 90)
    assert datetime.fromisoformat(body["worker_seen_at"]).tzinfo


def json_log(msg, *args, **extra):
    record = logging.LogRecord("marketday", logging.INFO, __file__, 1, msg, args, extra.get("exc_info"))
    return json.loads(observability.JsonFormatter().format(record))


def test_json_log_lines_carry_the_fields_of_the_text_lines(client, caplog):
    with caplog.at_level(logging.INFO, logger="marketday"):
        client.get("/stores/nope?email=buyer@example.com")
    record = next(r for r in caplog.records if r.getMessage().startswith("request "))
    line = observability.JsonFormatter().format(record)
    entry = json.loads(line)
    assert (entry["method"], entry["route"], entry["status"], entry["level"]) == ("GET", "/stores/{slug}", 404, "INFO")
    assert isinstance(entry["ms"], int) and len(entry["request_id"]) == 12 and "buyer@example.com" not in line
    # Pairs are matched by position, a plain %s is skipped, and a field cannot overwrite the envelope.
    assert json_log("purged %s count=%s level=%s", {"a": 1}, 3, "x")["count"] == 3
    assert json_log("a level=%s", "x")["level"] == "INFO"
    assert json_log("a\nb")["message"] == "a\nb"


def test_json_log_of_an_exception_names_only_its_type():
    try:
        raise ValueError("buyer@example.com")
    except ValueError:
        line = json.dumps(json_log("failed", exc_info=sys.exc_info()))
    assert '"error": "ValueError"' in line and "buyer@example.com" not in line


def test_log_format_setting_and_uvicorn_lines(tmp_path):
    """Run as the real server process, because uvicorn's own loggers are only set up there."""
    script = (
        "import logging, logging.config, uvicorn.config, observability\n"
        "logging.config.dictConfig(uvicorn.config.LOGGING_CONFIG)\n"
        "observability.configure_logging()\n"
        "logging.getLogger('marketday').info('hello route=%s', '/x')\n"
        "logging.getLogger('uvicorn.access').info('%s - \"%s %s HTTP/%s\" %d', '1.1.1.1', 'GET', '/a?token=secret', '1.1', 200)\n"
        "logging.getLogger('uvicorn.error').info('started')\n"
        "try:\n    raise ValueError('buyer@example.com')\n"
        "except ValueError:\n    logging.getLogger('uvicorn.error').error('Exception in ASGI application', exc_info=True)\n"
    )
    outputs = {}
    for log_format in ("json", "text"):
        env = {**os.environ, "LOG_FORMAT": log_format, "ENVIRONMENT": "production"}
        run = subprocess.run([sys.executable, "-c", script], cwd=os.path.dirname(api_main.__file__), env=env, capture_output=True, text=True, check=True)
        outputs[log_format] = run.stderr + run.stdout
        assert "secret" not in outputs[log_format] and "buyer@example.com" not in outputs[log_format]
    lines = [json.loads(line) for line in outputs["json"].splitlines()]
    assert [line["message"] for line in lines] == ["hello route=/x", "started"] and lines[0]["route"] == "/x"
    assert "INFO marketday hello route=/x" in outputs["text"]


def test_error_reports_are_off_without_a_dsn(monkeypatch):
    monkeypatch.delenv("SENTRY_DSN", raising=False)
    assert observability.configure_error_reporting() is False
    observability.report_error(ValueError("x"))  # no client, nothing raised


def test_error_reports_carry_no_buyer_data(client, monkeypatch):
    import sentry_sdk

    sent = []

    class Capture(sentry_sdk.transport.Transport):
        def capture_envelope(self, envelope):
            sent.extend((item.type, json.loads(item.get_bytes())) for item in envelope.items)

    monkeypatch.setenv("SENTRY_DSN", "https://public@errors.invalid/1")
    try:
        assert observability.configure_error_reporting("1.0.0", transport=Capture)

        def boom(*_args, **_kwargs):
            buyer = "buyer@example.com"
            raise RuntimeError(f"insert failed for {buyer} +1 555 010 9999")

        monkeypatch.setattr("routers.system.worker_status", boom)
        quiet = TestClient(api_main.app, raise_server_exceptions=False)
        response = quiet.get("/health?email=buyer@example.com", headers={"Authorization": "Bearer hunter2"})
        logging.getLogger("marketday").error("send failed to=%s phone=%s", "buyer@example.com", "+1 555 010 9999")
        logging.getLogger("marketday").warning("retry for buyer@example.com")
        sentry_sdk.get_client().flush()
    finally:
        sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(None)
    assert response.status_code == 500
    # Two error reports and nothing else: the 500 once, not again for its log line, and no raw log stream.
    assert [kind for kind, _ in sent] == ["event", "event"]
    events = [event for _, event in sent]
    text = json.dumps(events)
    for private in ("buyer@example.com", "555 010", "hunter2", "insert failed"):
        assert private not in text
    assert events[0]["exception"]["values"][0]["type"] == "RuntimeError"
    assert events[0]["exception"]["values"][0]["stacktrace"]["frames"][-1]["function"] == "boom"
    assert events[0]["tags"] == {"method": "GET", "route": "/health", "request_id": response.json()["request_id"]}


def test_auto_cancel_off_by_default_and_ignores_legacy_pending(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    assert shop["unconfirmed_cancel_hours"] == 0
    item = product(client, owner, slug, inventory=5)
    fresh = cod_order(client, slug, item["id"])["order_number"]
    legacy = cod_order(client, slug, item["id"], n=2)["order_number"]
    later = api_main.utcnow() + timedelta(days=60)
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=later) == 0
        db.query(Order).filter(Order.order_number == legacy).update({Order.status: "pending"})
        db.commit()
    set_commerce(client, owner, slug, unconfirmed_cancel_hours=1)
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=later) == 1
    assert listed_order(client, owner, slug, legacy)["status"] == "pending"
    assert listed_order(client, owner, slug, fresh)["status"] == "cancelled"
    assert client.patch(f"/stores/{slug}/orders/{legacy}?status=confirmed", headers=owner).status_code == 200


def test_confirm_after_auto_cancel_is_rejected_and_not_double_restocked(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    set_commerce(client, owner, slug, unconfirmed_cancel_hours=1)
    item = product(client, owner, slug, inventory=5)
    number = cod_order(client, slug, item["id"], quantity=3)["order_number"]
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow() + timedelta(hours=2)) == 1
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow() + timedelta(hours=2)) == 0
    assert stock(client, slug) == 5
    assert client.patch(f"/stores/{slug}/orders/{number}?status=confirmed", headers=owner).status_code == 409
    assert client.patch(f"/stores/{slug}/orders/{number}?status=cancelled", headers=owner).status_code == 200
    assert stock(client, slug) == 5


def test_tracking_and_conversation_accept_reformatted_phone(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    item = product(client, owner, slug)
    number = cod_order(client, slug, item["id"], phone="+92 300 0000001")["order_number"]
    path = f"/stores/{slug}/orders/track"
    for typed in ["+923000000001", "+92-300-000-0001", " +92 (300) 0000001 "]:
        tracked = client.get(path, params={"order_number": number, "email": "buyer1@example.com", "phone": typed})
        assert tracked.status_code == 200 and tracked.json()["status"] == "unconfirmed", typed
    assert client.get(path, params={"order_number": number, "email": "buyer1@example.com", "phone": "+92 300 0000009"}).status_code == 404
    started = client.post(
        f"/stores/{slug}/conversations",
        json={"order_number": number, "email": "buyer1@example.com", "phone": "+92 300 000 0001", "message": "Is this confirmed?"},
    )
    assert started.status_code == 201, started.text


def test_checkout_rejects_phone_that_normalizes_to_nothing_but_accepts_00_prefix(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    base = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    path = f"/stores/{shop['slug']}/orders"
    assert client.post(path, json={**base, "buyer_phone": "       "}).status_code == 422  # long enough, but strips to nothing
    order = cod_order(client, shop["slug"], item["id"], phone="0044 20 7946 0958")
    assert listed_order(client, owner, shop["slug"], order["order_number"])["buyer_phone"] == "00442079460958"


def test_auto_cancel_restocks_the_selected_variant(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    set_commerce(client, owner, slug, unconfirmed_cancel_hours=1)
    created = client.post(
        f"/stores/{slug}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "25.00",
            "inventory": 0,
            "variants": [{"name": "Small", "sku": "SHIRT-S", "inventory": 3}],
        },
    ).json()
    small = created["variants"][0]
    order = client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "buyer@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": created["id"], "variant_id": small["id"], "quantity": 2}],
        },
    )
    assert order.status_code == 201, order.text
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow() + timedelta(hours=2)) == 1
    refreshed = client.get(f"/stores/{slug}/products", headers=owner).json()["items"][0]
    assert next(v for v in refreshed["variants"] if v["id"] == small["id"])["inventory"] == 3


def test_auto_cancel_hours_apply_per_store_independently(client):
    owner = merchant(client)
    store_a = store(client, owner, "Store A", "store-a")
    store_b = store(client, owner, "Store B", "store-b")
    set_commerce(client, owner, store_a["slug"], unconfirmed_cancel_hours=1)
    # store_b leaves unconfirmed_cancel_hours at its default of 0 (off)
    item_a = product(client, owner, store_a["slug"], inventory=5)
    item_b = product(client, owner, store_b["slug"], inventory=5)
    order_a = cod_order(client, store_a["slug"], item_a["id"], n=1)["order_number"]
    order_b = cod_order(client, store_b["slug"], item_b["id"], n=2)["order_number"]
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow() + timedelta(hours=2)) == 1
    assert listed_order(client, owner, store_a["slug"], order_a)["status"] == "cancelled"
    assert listed_order(client, owner, store_b["slug"], order_b)["status"] == "unconfirmed"
    assert stock(client, store_a["slug"]) == 5
    assert stock(client, store_b["slug"]) == 4


def test_auto_cancel_failure_in_one_store_keeps_other_stores_cancellations(client, monkeypatch):
    owner = merchant(client)
    store_a = store(client, owner, "Store A", "store-a")
    store_b = store(client, owner, "Store B", "store-b")
    for shop in (store_a, store_b):
        set_commerce(client, owner, shop["slug"], unconfirmed_cancel_hours=1)
    item_a = product(client, owner, store_a["slug"], inventory=5)
    item_b = product(client, owner, store_b["slug"], inventory=5)
    order_a = cod_order(client, store_a["slug"], item_a["id"], n=1)["order_number"]
    order_b = cod_order(client, store_b["slug"], item_b["id"], n=2)["order_number"]
    real_apply = api_main.apply_order_status

    def flaky_apply(db, shop, order, status, actor):
        if shop.slug == "store-a":
            raise RuntimeError("boom")
        return real_apply(db, shop, order, status, actor)

    monkeypatch.setattr(api_main, "apply_order_status", flaky_apply)
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow() + timedelta(hours=2)) == 1
    assert listed_order(client, owner, store_a["slug"], order_a)["status"] == "unconfirmed"
    assert listed_order(client, owner, store_b["slug"], order_b)["status"] == "cancelled"
    assert stock(client, store_a["slug"]) == 4
    assert stock(client, store_b["slug"]) == 5


def test_auto_cancel_audit_row_has_null_actor_and_queues_one_customer_email(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    set_commerce(client, owner, slug, unconfirmed_cancel_hours=1)
    item = product(client, owner, slug, inventory=5)
    number = cod_order(client, slug, item["id"])["order_number"]
    with client.test_session_factory() as db:
        assert api_main.cancel_stale_unconfirmed_orders(db, now=api_main.utcnow() + timedelta(hours=2)) == 1
        audit_rows = db.scalars(select(AuditLog).where(AuditLog.resource_id == number, AuditLog.action == "order.status_changed")).all()
        assert len(audit_rows) == 1 and audit_rows[0].actor_user_id is None
        emails = db.scalars(select(EmailOutbox).where(EmailOutbox.event_key == f"order:{number}:status:cancelled")).all()
        assert len(emails) == 1 and emails[0].recipient == "buyer1@example.com"


def test_whatsapp_url_encodes_ampersand_and_hash_in_names(client):
    owner = merchant(client)
    shop = store(client, owner, "Sunday Goods", "sunday-goods")
    slug = shop["slug"]
    assert client.patch(f"/stores/{slug}", headers=owner, json={"name": "A & B Store", "description": ""}).status_code == 200
    item = product(client, owner, slug)
    order = client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Team #1 & Co",
            "buyer_email": "buyer@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": item["id"], "quantity": 1}],
        },
    )
    assert order.status_code == 201, order.text
    listed = listed_order(client, owner, slug, order.json()["order_number"])
    assert "A%20%26%20B%20Store" in listed["whatsapp_url"]
    assert "Team%20%231%20%26%20Co" in listed["whatsapp_url"]
    assert "&" not in listed["whatsapp_url"].split("?text=", 1)[1]


def test_sweep_unconfirmed_orders_imports_cleanly_and_cancels_via_test_db(client, monkeypatch):
    import email_worker

    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    set_commerce(client, owner, slug, unconfirmed_cancel_hours=1)
    item = product(client, owner, slug, inventory=5)
    number = cod_order(client, slug, item["id"])["order_number"]
    monkeypatch.setattr(email_worker, "SessionLocal", client.test_session_factory)
    # Nothing is stale yet: the order was just created.
    assert email_worker.sweep_unconfirmed_orders() == 0
    with client.test_session_factory() as db:
        db.query(Order).filter(Order.order_number == number).update({Order.created_at: api_main.utcnow() - timedelta(hours=2)})
        db.commit()
    result = email_worker.sweep_unconfirmed_orders()
    assert result == 1 and isinstance(result, int)
    assert listed_order(client, owner, slug, number)["status"] == "cancelled"
    assert stock(client, slug) == 5


BANK_DETAILS = "Bank: Test Bank, IBAN PK00TEST0000000000000000\nRaast ID 03000000000"


def set_advance(client, headers, slug, **advance):
    settings = {
        "currency": "PKR",
        "shipping_fee": "0.00",
        "tax_rate": "0.00",
        "discount_code": None,
        "discount_percent": "0.00",
        "seo_title": "",
        "seo_description": "",
        **advance,
    }
    return client.patch(f"/stores/{slug}/settings", headers=headers, json=settings)


NO_TRACKING = {"courier": None, "tracking_number": None}


def checkout(client, slug, product_id, quantity=1, **extra):
    result = client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "buyer@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": product_id, "quantity": quantity}],
            **extra,
        },
    )
    assert result.status_code == 201, result.text
    return result.json()


def test_advance_fixed_amount_is_capped_at_order_total(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="199.00")
    assert set_advance(client, owner, shop["slug"], advance_mode="fixed", advance_value="500.00", advance_payment_instructions=BANK_DETAILS).status_code == 200
    order = checkout(client, shop["slug"], item["id"])
    assert order["total"] == 199 and order["advance_due"] == 199
    assert order["advance_instructions"] == BANK_DETAILS and order["payment_method"] == "cash_on_delivery"
    with client.test_session_factory() as db:
        body = db.scalar(select(EmailOutbox.body).where(EmailOutbox.event_key.like("%:customer-confirmation")))
    assert BANK_DETAILS in body and "PKR 199.00" in body and "balance of PKR 0.00" in body
    assert "\\n" not in body and body.startswith("Hello Buyer Name,\n\n")


def test_advance_payments_off_by_default_keep_checkout_cash_on_delivery(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="199.00")
    set_advance(client, owner, shop["slug"], advance_mode="fixed", advance_value="50.00", advance_payment_instructions=BANK_DETAILS)
    monkeypatch.delenv("ADVANCE_PAYMENTS_ENABLED")
    # A store that turned advances on before the switch stops asking for one.
    order = checkout(client, shop["slug"], item["id"])
    assert order["advance_due"] == 0 and order["advance_instructions"] == ""
    assert client.get("/stores", headers=owner).json()[0]["advance_payments_enabled"] is False
    refused = set_advance(client, owner, shop["slug"], advance_mode="percent", advance_value="10.00", advance_payment_instructions=BANK_DETAILS)
    assert refused.status_code == 422 and "not available" in refused.text
    assert set_advance(client, owner, shop["slug"], advance_mode="off", seo_title="Still saves").status_code == 200


def test_advance_percent_rounds_half_up_to_two_places(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="33.33")
    set_advance(client, owner, shop["slug"], advance_mode="percent", advance_value="12.50", advance_payment_instructions=BANK_DETAILS)
    order = checkout(client, shop["slug"], item["id"])
    assert order["total"] == 33.33 and order["advance_due"] == 4.17  # 4.16625 rounds half up


def test_advance_threshold_skips_orders_below_minimum(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="25.00", inventory=10)
    set_advance(
        client, owner, shop["slug"], advance_mode="fixed", advance_value="50.00", advance_min_order_total="100.00", advance_payment_instructions=BANK_DETAILS
    )
    small = checkout(client, shop["slug"], item["id"], 3)
    assert small["advance_due"] == 0 and small["advance_instructions"] == ""
    assert small["message"] == "Order received. The store will contact you to confirm before shipping. Payment is due on delivery."
    at_minimum = checkout(client, shop["slug"], item["id"], 4)
    assert at_minimum["total"] == 100 and at_minimum["advance_due"] == 50
    assert "Advance due now: PKR 50.00" in at_minimum["message"]


def test_advance_settings_reject_invalid_explicit_input(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    assert set_advance(client, owner, slug, advance_mode="percent", advance_value="150.00", advance_payment_instructions=BANK_DETAILS).status_code == 422
    assert set_advance(client, owner, slug, advance_mode="fixed", advance_value="100.00").status_code == 422
    assert set_advance(client, owner, slug, advance_mode="fixed", advance_value="0.00", advance_payment_instructions=BANK_DETAILS).status_code == 422
    assert set_advance(client, owner, slug, advance_mode="bank", advance_value="10.00", advance_payment_instructions=BANK_DETAILS).status_code == 422
    assert set_advance(client, owner, slug, advance_mode="fixed", advance_value="10.00", advance_payment_instructions="x" * 1001).status_code == 422
    assert set_advance(client, owner, slug, advance_value="-1.00").status_code == 422
    assert client.get("/stores", headers=owner).json()[0]["advance_mode"] == "off"
    script = "<script>alert(1)</script> IBAN PK00TEST"
    saved = set_advance(client, owner, slug, advance_mode="fixed", advance_value="10.00", advance_payment_instructions=script)
    assert saved.status_code == 200 and saved.json()["advance_payment_instructions"] == script


def test_payment_status_moves_pending_to_partially_paid_to_paid(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    item = product(client, owner, slug, price="100.00")
    set_advance(client, owner, slug, advance_mode="fixed", advance_value="30.00", advance_payment_instructions=BANK_DETAILS)
    number = checkout(client, slug, item["id"])["order_number"]
    path = f"/stores/{slug}/orders/{number}"
    listed = client.get(f"/stores/{slug}/orders", headers=owner).json()["items"][0]
    assert listed["advance_due"] == 30 and listed["awaiting_advance"] is True
    partial = client.patch(f"{path}?payment_status=partially_paid", headers=owner)
    assert partial.status_code == 200, partial.text
    assert partial.json() == {"order_number": number, "status": "unconfirmed", "payment_status": "partially_paid", **NO_TRACKING}
    assert client.get(f"/stores/{slug}/orders", headers=owner).json()["items"][0]["awaiting_advance"] is False
    assert client.patch(f"{path}?payment_status=paid", headers=owner).json()["payment_status"] == "paid"
    assert client.patch(f"{path}?payment_status=refunded", headers=owner).status_code == 422
    actions = [row["action"] for row in client.get(f"/stores/{slug}/audit-logs", headers=owner).json()]
    assert "order.payment_updated:pending->partially_paid" in actions and "order.payment_updated:partially_paid->paid" in actions
    assert "order.status_changed" not in actions
    with client.test_session_factory() as db:
        assert not db.scalars(select(Notification).where(Notification.kind == "order_status")).all()
        assert not db.scalars(select(EmailOutbox).where(EmailOutbox.event_key.like(f"order:{number}:status:%"))).all()


def test_partially_paid_rejected_when_no_advance_due(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    item = product(client, owner, slug)
    first = checkout(client, slug, item["id"])["order_number"]
    assert client.patch(f"/stores/{slug}/orders/{first}?payment_status=partially_paid", headers=owner).status_code == 409
    assert client.patch(f"/stores/{slug}/orders/{first}?payment_status=paid", headers=owner).status_code == 200
    second = checkout(client, slug, item["id"])["order_number"]
    cancelled = client.patch(f"/stores/{slug}/orders/{second}?status=cancelled", headers=owner)
    assert cancelled.json()["payment_status"] == "cancelled"
    assert client.patch(f"/stores/{slug}/orders/{second}?payment_status=paid", headers=owner).status_code == 409


def test_other_tenant_cannot_mark_order_paid(client):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number = checkout(client, shop["slug"], item["id"])["order_number"]
    assert client.patch(f"/stores/{shop['slug']}/orders/{number}?payment_status=paid", headers=stranger).status_code == 404
    assert client.get(f"/stores/{shop['slug']}/orders", headers=owner).json()["items"][0]["payment_status"] == "pending"


def test_order_patch_requires_status_or_payment_status(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number = checkout(client, shop["slug"], item["id"])["order_number"]
    assert client.patch(f"/stores/{shop['slug']}/orders/{number}", headers=owner).status_code == 422


def test_settings_patch_without_advance_fields_keeps_advance_config(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_advance(
        client, owner, shop["slug"], advance_mode="percent", advance_value="20.00", advance_min_order_total="500.00", advance_payment_instructions=BANK_DETAILS
    )
    result = set_threshold(client, owner, shop["slug"], 2).json()
    assert result["low_stock_threshold"] == 2 and result["advance_mode"] == "percent" and result["advance_value"] == 20
    assert result["advance_min_order_total"] == 500 and result["advance_payment_instructions"] == BANK_DETAILS


def test_idempotent_checkout_replay_returns_same_advance_due(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="80.00")
    set_advance(client, owner, shop["slug"], advance_mode="percent", advance_value="25.00", advance_payment_instructions=BANK_DETAILS)
    first = checkout(client, shop["slug"], item["id"], idempotency_key="advance-replay-key-0001")
    set_advance(client, owner, shop["slug"], advance_mode="fixed", advance_value="5.00")
    replay = checkout(client, shop["slug"], item["id"], idempotency_key="advance-replay-key-0001")
    assert first["advance_due"] == 20 and replay["advance_due"] == 20
    assert replay["order_number"] == first["order_number"] and replay["advance_instructions"] == BANK_DETAILS


def test_advance_percent_100_equals_full_total(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="50.00")
    set_advance(client, owner, shop["slug"], advance_mode="percent", advance_value="100.00", advance_payment_instructions=BANK_DETAILS)
    order = checkout(client, shop["slug"], item["id"])
    assert order["total"] == 50 and order["advance_due"] == 50


def test_advance_is_computed_on_total_after_shipping_tax_and_discount(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="100.00")
    set_advance(
        client,
        owner,
        shop["slug"],
        advance_mode="percent",
        advance_value="50.00",
        advance_payment_instructions=BANK_DETAILS,
        shipping_fee="5.00",
        tax_rate="10.00",
    )
    assert client.post(f"/stores/{shop['slug']}/discounts", headers=owner, json={"code": "SAVE10", "kind": "percent", "value": "10"}).status_code == 201
    order = checkout(client, shop["slug"], item["id"], discount_code="SAVE10")
    # subtotal 100 - discount 10 = 90 taxable; +9 tax +5 shipping = 104 total; a naive advance off the 100 subtotal would give 50, not 52.
    assert order["total"] == 104 and order["advance_due"] == 52


def test_unverified_invited_member_cannot_change_payment_status(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    item = product(client, owner, slug, price="100.00")
    set_advance(client, owner, slug, advance_mode="fixed", advance_value="30.00", advance_payment_instructions=BANK_DETAILS)
    number = checkout(client, slug, item["id"])["order_number"]
    assert client.post(f"/stores/{slug}/team", headers=owner, json={"email": "staffer@example.com", "role": "manager"}).status_code == 201
    staffer = merchant(client, "staffer@example.com")
    blocked = client.patch(f"/stores/{slug}/orders/{number}?payment_status=partially_paid", headers=staffer)
    assert blocked.status_code == 404
    verify_email(client, staffer)
    allowed = client.patch(f"/stores/{slug}/orders/{number}?payment_status=partially_paid", headers=staffer)
    assert allowed.status_code == 200, allowed.text


def test_combined_status_and_payment_status_completing_overrides_to_paid(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    item = product(client, owner, slug, price="100.00")
    set_advance(client, owner, slug, advance_mode="fixed", advance_value="30.00", advance_payment_instructions=BANK_DETAILS)
    number = checkout(client, slug, item["id"])["order_number"]
    path = f"/stores/{slug}/orders/{number}"
    for status in ("confirmed", "packed", "shipped"):
        assert client.patch(f"{path}?status={status}", headers=owner).status_code == 200
    combined = client.patch(f"{path}?status=completed&payment_status=partially_paid", headers=owner)
    assert combined.status_code == 200, combined.text
    # Completing a cash-on-delivery order always settles the balance, even when the same request records the advance.
    assert combined.json() == {"order_number": number, "status": "completed", "payment_status": "paid", **NO_TRACKING}
    assert payment_audit(client) == ["order.payment_updated:pending->partially_paid", "order.payment_updated:partially_paid->paid"]


def payment_audit(client):
    with client.test_session_factory() as db:
        return list(db.scalars(select(AuditLog.action).where(AuditLog.action.like("order.payment_updated:%")).order_by(AuditLog.id)))


def test_owner_correction_on_completed_order_persists_and_is_audited(client):
    owner, slug, path = advance_order(client)
    for status in ("confirmed", "packed", "shipped", "completed"):
        assert client.patch(f"{path}?status={status}", headers=owner).status_code == 200
    assert payment_audit(client) == ["order.payment_updated:pending->paid"]
    corrected = client.patch(f"{path}?payment_status=pending", headers=owner)
    assert corrected.json()["payment_status"] == "pending"
    assert client.get(f"/stores/{slug}/orders", headers=owner).json()["items"][0]["payment_status"] == "pending"
    assert client.patch(f"{path}?payment_status=partially_paid", headers=owner).json()["payment_status"] == "partially_paid"
    assert client.get(f"/stores/{slug}/orders", headers=owner).json()["items"][0]["payment_status"] == "partially_paid"
    assert payment_audit(client) == [
        "order.payment_updated:pending->paid",
        "order.payment_updated:paid->pending",
        "order.payment_updated:pending->partially_paid",
    ]


def test_cancelling_unpaid_order_audits_payment_cancellation(client):
    owner, slug, path = advance_order(client)
    assert client.patch(f"{path}?status=cancelled", headers=owner).json()["payment_status"] == "cancelled"
    assert payment_audit(client) == ["order.payment_updated:pending->cancelled"]


def test_orders_csv_export_includes_advance_due(client):
    owner, slug, path = advance_order(client)
    header, row = list(csv.reader(io.StringIO(client.get(f"/stores/{slug}/exports/orders.csv", headers=owner).text.lstrip("﻿"))))[:2]
    assert header[header.index("total") + 1] == "advance_due" and row[header.index("advance_due")] == "30.00"


def test_combined_status_and_payment_patch_needs_manage_orders_too(client, monkeypatch):
    owner, slug, path = advance_order(client)
    payer = team_member(client, owner, slug, "support@example.com", "support")
    # A payments-only role may record receipts but must not move fulfilment status in the same request.
    monkeypatch.setitem(api_main.ROLE_PERMISSIONS, "support", {"record_payments"})
    assert client.patch(f"{path}?status=confirmed&payment_status=partially_paid", headers=payer).status_code == 404
    assert client.patch(f"{path}?payment_status=partially_paid", headers=payer).json() == {
        "order_number": path.rsplit("/", 1)[1],
        "status": "unconfirmed",
        "payment_status": "partially_paid",
        **NO_TRACKING,
    }


def test_completing_order_after_partial_payment_auto_settles_to_paid(client):
    owner = merchant(client)
    shop = store(client, owner)
    slug = shop["slug"]
    item = product(client, owner, slug, price="100.00")
    set_advance(client, owner, slug, advance_mode="fixed", advance_value="30.00", advance_payment_instructions=BANK_DETAILS)
    number = checkout(client, slug, item["id"])["order_number"]
    path = f"/stores/{slug}/orders/{number}"
    assert client.patch(f"{path}?payment_status=partially_paid", headers=owner).json()["payment_status"] == "partially_paid"
    for status in ("confirmed", "packed", "shipped"):
        client.patch(f"{path}?status={status}", headers=owner)
    final = client.patch(f"{path}?status=completed", headers=owner)
    assert final.json() == {"order_number": number, "status": "completed", "payment_status": "paid", **NO_TRACKING}


def team_member(client, owner, slug, email, role):
    assert client.post(f"/stores/{slug}/team", headers=owner, json={"email": email, "role": role}).status_code == 201
    headers = merchant(client, email)
    verify_email(client, headers)
    return headers


def advance_order(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, price="100.00")
    set_advance(client, owner, slug, advance_mode="fixed", advance_value="30.00", advance_payment_instructions=BANK_DETAILS)
    return owner, slug, f"/stores/{slug}/orders/{checkout(client, slug, item['id'])['order_number']}"


def test_only_owner_and_manager_can_record_payments(client):
    owner, slug, path = advance_order(client)
    support = team_member(client, owner, slug, "support@example.com", "support")
    fulfillment = team_member(client, owner, slug, "packer@example.com", "fulfillment")
    manager = team_member(client, owner, slug, "manager@example.com", "manager")
    assert client.patch(f"{path}?payment_status=partially_paid", headers=support).status_code == 404
    assert client.patch(f"{path}?payment_status=paid", headers=fulfillment).status_code == 404
    assert client.patch(f"{path}?status=confirmed&payment_status=paid", headers=support).status_code == 404
    assert client.patch(f"{path}?status=confirmed", headers=support).json() == {
        "order_number": path.rsplit("/", 1)[1],
        "status": "confirmed",
        "payment_status": "pending",
        **NO_TRACKING,
    }
    assert client.patch(f"{path}?payment_status=partially_paid", headers=manager).json()["payment_status"] == "partially_paid"


def test_only_owner_can_correct_a_recorded_payment(client):
    owner, slug, path = advance_order(client)
    manager = team_member(client, owner, slug, "manager@example.com", "manager")
    assert client.patch(f"{path}?payment_status=paid", headers=manager).status_code == 200
    assert client.patch(f"{path}?payment_status=pending", headers=manager).status_code == 409
    assert client.patch(f"{path}?payment_status=partially_paid", headers=manager).status_code == 409
    assert client.patch(f"{path}?payment_status=partially_paid", headers=owner).json()["payment_status"] == "partially_paid"
    assert client.patch(f"{path}?payment_status=pending", headers=manager).status_code == 409
    assert client.patch(f"{path}?payment_status=pending", headers=owner).json()["payment_status"] == "pending"
    actions = [row["action"] for row in client.get(f"/stores/{slug}/audit-logs", headers=owner).json()]
    assert {"order.payment_updated:pending->paid", "order.payment_updated:paid->partially_paid", "order.payment_updated:partially_paid->pending"} <= set(
        actions
    )


def test_owner_cannot_correct_to_partially_paid_without_advance(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug)
    path = f"/stores/{slug}/orders/{checkout(client, slug, item['id'])['order_number']}"
    assert client.patch(f"{path}?payment_status=paid", headers=owner).status_code == 200
    assert client.patch(f"{path}?payment_status=partially_paid", headers=owner).status_code == 409
    assert client.patch(f"{path}?payment_status=pending", headers=owner).status_code == 200


def test_changing_payment_instructions_is_audited_and_emails_owner(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    set_advance(client, owner, slug, advance_mode="fixed", advance_value="30.00", advance_payment_instructions=BANK_DETAILS)
    set_advance(client, owner, slug, advance_value="40.00", advance_payment_instructions=f"  {BANK_DETAILS} ")  # same after strip
    set_advance(client, owner, slug, advance_value="50.00")
    actions = [row["action"] for row in client.get(f"/stores/{slug}/audit-logs", headers=owner).json()]
    assert actions.count("store.payment_instructions_changed") == 1 and actions.count("store.settings_updated") == 3
    set_advance(client, owner, slug, advance_payment_instructions="Raast ID 03000000001")
    with client.test_session_factory() as db:
        alerts = db.scalars(select(EmailOutbox).where(EmailOutbox.event_key.like("store:%:payment-instructions:%"))).all()
    assert len(alerts) == 2 and {a.recipient for a in alerts} == {"owner@example.com"}
    assert "Your shop's payment instructions were changed by owner@example.com at " in alerts[0].body
    assert " UTC. If this wasn't you, reset your password." in alerts[0].body


def test_public_store_payload_hides_advance_settings(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    set_advance(client, owner, slug, advance_mode="fixed", advance_value="30.00", advance_payment_instructions=BANK_DETAILS)
    public = client.get(f"/stores/{slug}").json()
    assert not {"advance_mode", "advance_value", "advance_min_order_total", "advance_payment_instructions"} & public.keys()
    assert BANK_DETAILS not in json.dumps(public)
    assert client.get("/stores", headers=owner).json()[0]["advance_payment_instructions"] == BANK_DETAILS


def test_receipt_replay_keeps_instructions_snapshot_after_change(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, price="80.00")
    set_advance(client, owner, slug, advance_mode="fixed", advance_value="20.00", advance_payment_instructions=BANK_DETAILS)
    first = checkout(client, slug, item["id"], idempotency_key="snapshot-replay-key-0001")
    set_advance(client, owner, slug, advance_payment_instructions="Raast ID 03000000001")
    replay = checkout(client, slug, item["id"], idempotency_key="snapshot-replay-key-0001")
    assert first["advance_instructions"] == replay["advance_instructions"] == BANK_DETAILS
    assert checkout(client, slug, item["id"])["advance_instructions"] == "Raast ID 03000000001"


def set_image(client, product_id, key="products/1/tote.jpg", **fields):
    """Attaches a photo key (and any other column values) directly, skipping the upload flow."""
    with client.test_session_factory() as db:
        item = db.get(Product, product_id)
        for name, value in {"image_key": key, **fields}.items():
            setattr(item, name, value)
        db.commit()


def feed(client, slug):
    response = client.get(f"/stores/{slug}/feeds/meta.csv")
    assert response.status_code == 200, response.text
    return list(csv.DictReader(io.StringIO(response.text)))


def test_meta_feed_is_public_scoped_and_hides_private_fields(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={"name": "Linen tote", "price": "25.00", "inventory": 3, "variants": [{"name": "Blue", "sku": "SECRET-SKU-1", "inventory": 2}]},
    ).json()
    set_image(client, item["id"], pending_image_url="https://private.example.com/raw.jpg")
    other = merchant(client, "other@example.com")
    other_shop = store(client, other, "Other Goods", "other-goods")
    set_image(client, product(client, other, other_shop["slug"], name="Foreign lamp")["id"])
    assert client.get("/stores/no-such-store/feeds/meta.csv").status_code == 404
    response = client.get(f"/stores/{shop['slug']}/feeds/meta.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["cache-control"] == "public, max-age=300"
    assert "content-disposition" not in response.headers
    reader = csv.DictReader(io.StringIO(response.text))
    assert reader.fieldnames == ["id", "item_group_id", "title", "description", "availability", "condition", "price", "link", "image_link", "brand"]
    rows = list(reader)
    assert len(rows) == 1 and rows[0]["brand"] == "Sunday Goods" and rows[0]["condition"] == "new"
    assert "SECRET-SKU-1" not in response.text and "private.example.com" not in response.text and "Foreign lamp" not in response.text


def test_meta_feed_excludes_unpublished_and_imageless_products(client):
    owner = merchant(client)
    shop = store(client, owner)
    shown = product(client, owner, shop["slug"], name="Shown tote")
    hidden = product(client, owner, shop["slug"], name="Hidden tote")
    product(client, owner, shop["slug"], name="Photoless tote")
    set_image(client, shown["id"])
    set_image(client, hidden["id"], published=False)
    assert [row["title"] for row in feed(client, shop["slug"])] == ["Shown tote"]


def test_meta_feed_variant_rows_share_group_and_follow_checkout_stock(client):
    owner = merchant(client)
    shop = store(client, owner)
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "25.00",
            "inventory": 5,
            "variants": [{"name": "Small", "price": "20.00", "inventory": 0}, {"name": "Large", "inventory": 1}],
        },
    ).json()
    pid = created["id"]
    small, large = created["variants"]
    set_image(client, pid)
    rows = {row["id"]: row for row in feed(client, shop["slug"])}
    assert set(rows) == {f"{pid}-{small['id']}", f"{pid}-{large['id']}"}
    assert all(row["item_group_id"] == str(pid) for row in rows.values())
    small_row, large_row = rows[f"{pid}-{small['id']}"], rows[f"{pid}-{large['id']}"]
    assert (small_row["title"], small_row["availability"], small_row["price"]) == ("Cotton shirt - Small", "out of stock", "20.00 USD")
    assert (large_row["availability"], large_row["price"]) == ("in stock", "25.00 USD")


def test_meta_feed_simple_product_row_and_currency(client):
    owner = merchant(client)
    shop = store(client, owner)
    settings = {"currency": "PKR", "shipping_fee": "0.00", "tax_rate": "0.00", "discount_percent": "0.00"}
    assert client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json=settings).status_code == 200
    item = product(client, owner, shop["slug"], inventory=0)
    set_image(client, item["id"])
    [row] = feed(client, shop["slug"])
    assert (row["id"], row["item_group_id"], row["availability"], row["price"]) == (str(item["id"]), "", "out of stock", "25.00 PKR")
    assert row["description"] == "Linen tote"  # falls back to the name when there is no description


def test_meta_feed_escapes_formula_text(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_image(client, product(client, owner, shop["slug"], name='=HYPERLINK("https://bad")')["id"])
    assert feed(client, shop["slug"])[0]["title"].startswith("'=")


def test_meta_feed_links_use_verified_custom_domain(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://app.example.com/")
    owner = merchant(client)
    shop = store(client, owner)
    pid = product(client, owner, shop["slug"])["id"]
    set_image(client, pid, key="products/1/tote.jpg")
    row = feed(client, shop["slug"])[0]
    assert row["link"] == f"https://app.example.com/store.html?slug={shop['slug']}&product={pid}"
    assert row["image_link"] == media.public_url("products/1/tote.jpg")

    def set_domain(token):
        with client.test_session_factory() as db:
            record = db.scalar(select(Store).where(Store.slug == shop["slug"]))
            record.custom_domain, record.domain_verification_token = "shop.example.com", token
            db.commit()

    set_domain("pending-token")
    assert feed(client, shop["slug"])[0]["link"] == f"https://app.example.com/store.html?slug={shop['slug']}&product={pid}"
    set_domain(None)
    assert feed(client, shop["slug"])[0]["link"] == f"https://shop.example.com/store.html?product={pid}"


def test_meta_feed_slug_lookup_is_case_insensitive(client):
    owner = merchant(client)
    shop = store(client, owner)
    set_image(client, product(client, owner, shop["slug"])["id"])
    response = client.get(f"/stores/{shop['slug'].upper()}/feeds/meta.csv")
    assert response.status_code == 200
    assert len(list(csv.DictReader(io.StringIO(response.text)))) == 1


def test_meta_feed_with_no_eligible_products_returns_header_only(client):
    owner = merchant(client)
    shop = store(client, owner)
    product(client, owner, shop["slug"])  # never given an image_key, so it stays ineligible
    response = client.get(f"/stores/{shop['slug']}/feeds/meta.csv")
    assert response.status_code == 200
    assert response.text.strip().splitlines() == ["id,item_group_id,title,description,availability,condition,price,link,image_link,brand"]
    assert list(csv.DictReader(io.StringIO(response.text))) == []


def test_meta_feed_description_with_commas_quotes_and_newlines_round_trips(client):
    owner = merchant(client)
    shop = store(client, owner)
    response = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={"name": "Linen tote", "price": "25.00", "inventory": 3, "description": 'Soft, durable "linen", with straps\nHand wash only'},
    )
    assert response.status_code == 201, response.text
    set_image(client, response.json()["id"])
    [row] = feed(client, shop["slug"])
    assert row["description"] == 'Soft, durable "linen", with straps\nHand wash only'


def test_meta_feed_variant_stock_ignores_zero_base_inventory(client):
    owner = merchant(client)
    shop = store(client, owner)
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={"name": "Cotton shirt", "price": "25.00", "inventory": 0, "variants": [{"name": "Large", "inventory": 1}]},
    ).json()
    set_image(client, created["id"])
    [row] = feed(client, shop["slug"])
    assert row["availability"] == "in stock"  # variant's own stock counts even though the base product shows 0


def test_meta_feed_drops_product_after_it_is_deleted(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    set_image(client, item["id"])
    assert len(feed(client, shop["slug"])) == 1
    assert client.delete(f"/stores/{shop['slug']}/products/{item['id']}", headers=owner).status_code == 204
    assert feed(client, shop["slug"]) == []


def test_export_products_csv_has_bom_attachment_and_no_store_after_refactor(client):
    owner = merchant(client)
    shop = store(client, owner)
    product(client, owner, shop["slug"])
    response = client.get(f"/stores/{shop['slug']}/exports/products.csv", headers=owner)
    assert response.status_code == 200
    assert response.text.startswith("\ufeff")
    assert response.headers["content-disposition"] == f'attachment; filename="{shop["slug"]}-products.csv"'
    assert response.headers["cache-control"] == "no-store"


def inventory_log(client, headers, slug, product_id):
    response = client.get(f"/stores/{slug}/products/{product_id}/inventory-log", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_inventory_log_records_create_order_cancel_and_edit(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=4)
    number = buy(client, shop["slug"], item["id"], 3, 1)
    assert client.patch(f"/stores/{shop['slug']}/orders/{number}?status=cancelled", headers=owner).status_code == 200
    path = f"/stores/{shop['slug']}/products/{item['id']}"
    body = {"name": "Linen tote", "price": "25.00", "inventory": 10, "category": "Accessories"}
    assert client.put(path, headers=owner, json=body).status_code == 200
    assert client.put(path, headers=owner, json={**body, "name": "Linen tote bag"}).status_code == 200
    log = inventory_log(client, owner, shop["slug"], item["id"])
    assert [row["reason"] for row in log] == ["edit", "cancel", "order", "create"]
    assert [row["change"] for row in log] == [6, 3, -3, 4]
    assert [row["quantity"] for row in log] == [10, 4, 1, 4]
    assert log[2]["actor_email"] is None and log[2]["order_number"] == number
    assert log[1]["order_number"] == number
    assert {log[0]["actor_email"], log[1]["actor_email"], log[3]["actor_email"]} == {"owner@example.com"}


def test_inventory_log_records_variant_and_import_stock(client):
    owner = merchant(client)
    shop = store(client, owner)
    path = f"/stores/{shop['slug']}"
    csv_body = "name,price,inventory,variants\nLinen Tote,29.50,0,Small|SKU-S||2\n"
    assert client.post(f"{path}/products/import.csv", headers={**owner, "Content-Type": "text/csv"}, content=csv_body).status_code == 201
    item = client.get(f"{path}/products", headers=owner).json()["items"][0]
    small = item["variants"][0]
    log = inventory_log(client, owner, shop["slug"], item["id"])
    assert [(row["reason"], row["variant_id"], row["change"]) for row in log] == [("import", small["id"], 2)]
    buy(client, shop["slug"], item["id"], 1, 1, small["id"])
    latest = inventory_log(client, owner, shop["slug"], item["id"])[0]
    assert (latest["reason"], latest["variant_id"], latest["change"], latest["quantity"]) == ("order", small["id"], -1, 1)


def test_inventory_log_is_tenant_scoped(client):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    own = store(client, stranger, "Other Shop", "other-shop")
    item = product(client, owner, shop["slug"])
    assert client.get(f"/stores/{shop['slug']}/products/{item['id']}/inventory-log", headers=stranger).status_code == 404
    assert client.get(f"/stores/{own['slug']}/products/{item['id']}/inventory-log", headers=stranger).status_code == 404


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs PostgreSQL row locks")
def test_concurrent_orders_cannot_oversell_last_unit(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=1)
    # place_order calls secrets.token_hex (order number) after the stock check and before the decrement. Holding both requests
    # there forces the race: without row locks both have read inventory=1 before either writes. With FOR UPDATE the second
    # request is blocked on the lock and never arrives, so the first times out of the barrier and carries on.
    barrier = threading.Barrier(2, timeout=2)
    real_token_hex = api_main.secrets.token_hex

    def token_hex_after_stock_read(nbytes=None):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return real_token_hex(nbytes)

    monkeypatch.setattr(api_main.secrets, "token_hex", token_hex_after_stock_read)

    def order(n):
        return client.post(
            f"/stores/{shop['slug']}/orders",
            json={
                "buyer_name": "Buyer Name",
                "buyer_email": f"race{n}@example.com",
                "buyer_phone": "+923000000001",
                "delivery_address": "9 Main Street",
                "items": [{"product_id": item["id"], "quantity": 1}],
            },
        )

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(order, [1, 2]))
    assert sorted(r.status_code for r in responses) == [201, 409]
    assert next(r for r in responses if r.status_code == 409).json()["detail"].startswith("Not enough stock for")
    with client.test_session_factory() as db:
        assert db.get(Product, item["id"]).inventory == 0
        assert db.scalar(select(func.count(Order.id))) == 1
        orders = db.scalars(select(InventoryAdjustment).where(InventoryAdjustment.reason == "order")).all()
        assert [(row.change, row.quantity) for row in orders] == [(-1, 0)]


def test_inventory_log_records_variant_cancel_restock(client):
    owner = merchant(client)
    shop = store(client, owner)
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "25.00",
            "inventory": 0,
            "variants": [{"name": "Small", "inventory": 3}],
        },
    ).json()
    small = created["variants"][0]
    number = buy(client, shop["slug"], created["id"], 2, 1, variant_id=small["id"])
    assert client.patch(f"/stores/{shop['slug']}/orders/{number}?status=cancelled", headers=owner).status_code == 200
    log = inventory_log(client, owner, shop["slug"], created["id"])
    cancel_row = next(row for row in log if row["reason"] == "cancel")
    assert cancel_row["variant_id"] == small["id"]
    assert cancel_row["change"] == 2
    assert cancel_row["quantity"] == 3
    assert cancel_row["order_number"] == number


def test_inventory_log_requires_manage_products_permission(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    staff = merchant(client, "support@example.com")
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": "support@example.com", "role": "support"}).status_code == 201
    verify_email(client, staff)
    # "support" has manage_orders/manage_messages but not manage_products (ROLE_PERMISSIONS) -> tenant-scoped 404, same as a non-member.
    assert client.get(f"/stores/{shop['slug']}/products/{item['id']}/inventory-log", headers=staff).status_code == 404


def test_inventory_log_returns_newest_100_only(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=0)
    path = f"/stores/{shop['slug']}/products/{item['id']}"
    body = {"name": "Linen tote", "price": "25.00", "category": "Accessories"}
    for inventory in range(1, 106):
        assert client.put(path, headers=owner, json={**body, "inventory": inventory}).status_code == 200
    log = inventory_log(client, owner, shop["slug"], item["id"])
    assert len(log) == 100
    assert [row["quantity"] for row in log] == list(range(105, 5, -1))
    assert all(row["reason"] == "edit" and row["change"] == 1 for row in log)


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
    shirt = client.post(
        f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "inventory": 3}]}
    ).json()
    mug = client.post(
        f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Mug", "price": "8.00", "variants": [{"name": "Blue", "inventory": 3}]}
    ).json()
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
    shirt = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "price": "22.00", "inventory": 3}]},
    ).json()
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
    order = {
        "buyer_name": "Buyer Name",
        "buyer_email": "shopper@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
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


def test_recovery_link_restores_bag_in_another_browser(client):
    owner = cart_owner(client)
    shop = store(client, owner)
    other = store(client, owner, name="Other Goods", slug="other-goods")
    item = product(client, owner, shop["slug"])
    gone = product(client, owner, shop["slug"], name="Old mug")
    payload = cart_payload(item)
    payload["items"].append({"product_id": gone["id"], "variant_id": None, "quantity": 1})
    client.post(f"/stores/{shop['slug']}/carts", json=payload)
    sweep(client, timedelta(hours=5))
    mail = reminders(client)[0]
    assert f"/store.html?slug={shop['slug']}#cart_restore=" in mail.body
    raw = mail.body.split("cart_restore=", 1)[1].split()[0]
    assert saved_carts(client)[0].recovery_token_hash == api_main.token_digest(raw)  # only the digest is stored
    path = f"/stores/{shop['slug']}/carts/restore"
    update = {"name": gone["name"], "price": "25.00", "inventory": gone["inventory"], "category": "Accessories", "published": False}
    assert client.put(f"/stores/{shop['slug']}/products/{gone['id']}", headers=owner, json=update).status_code == 200
    response = client.post(path, json={"token": raw})
    assert response.status_code == 200
    assert response.json() == {"items": [{"product_id": item["id"], "variant_id": None, "quantity": 2}]}  # no email, no unpublished line
    assert client.post(f"/stores/{other['slug']}/carts/restore", json={"token": raw}).status_code == 404  # tenant-scoped
    assert client.post(path, json={"token": "x" * 43}).status_code == 404
    with client.test_session_factory() as db:
        db.query(AbandonedCart).update({"recovered_at": datetime.now(timezone.utc)})
        db.commit()
    assert client.post(path, json={"token": raw}).status_code == 404  # an ordered bag's link is dead


def test_cart_restore_is_rate_limited_per_ip(client, monkeypatch):
    owner = cart_owner(client)
    shop = store(client, owner)
    monkeypatch.setenv("ENVIRONMENT", "production")
    path = f"/stores/{shop['slug']}/carts/restore"
    seen_ip = {"X-Forwarded-For": "7.7.7.7"}
    limit, window = api_main.AUTH_RATE_LIMITS["cart-restore-ip"]
    for _ in range(limit):
        assert client.post(path, json={"token": "x" * 43}, headers=seen_ip).status_code == 404
    limited = client.post(path, json={"token": "x" * 43}, headers=seen_ip)
    assert limited.status_code == 429 and limited.headers["retry-after"] == str(window)
    assert client.post(path, json={"token": "x" * 43}, headers={"X-Forwarded-For": "8.8.8.8"}).status_code == 404  # another IP is unaffected
    with client.test_session_factory() as db:
        assert {row.key_hash for row in db.query(AuthAttempt)} >= {api_main.auth_key("cart-restore-ip", api_main.ip_bucket("7.7.7.7"))}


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
    order = {
        "buyer_name": "Buyer Name",
        "buyer_email": "other@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "cart_token": "cart-token-0000000001",
        "items": [{"product_id": second_item["id"], "quantity": 1}],
    }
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
    shirt = client.post(
        f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "inventory": 3}]}
    ).json()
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
        assert (
            client.post(
                path, json={**cart_payload(item, token=f"spam-token-0000000{index}", email=email), "items": [{"product_id": item["id"], "quantity": 5}]}
            ).status_code
            == 204
        )
    [row] = saved_carts(client)
    assert row.id == before.id and row.reminded_at == before.reminded_at and row.cart_token_hash == api_main.token_digest("first-token-00000001")
    assert row.items == before.items and row.email == "shopper@example.com"
    assert sweep(client, timedelta(hours=10)) == 0 and len(reminders(client)) == 1
    # A token row that switches to an email already saved under another token is left as it was.
    client.post(path, json=cart_payload(item, token="other-token-00000001", email="other@example.com"))
    assert client.post(path, json=cart_payload(item, token="other-token-00000001")).status_code == 204
    assert [(row.cart_token_hash, row.email) for row in saved_carts(client)] == [
        (api_main.token_digest("first-token-00000001"), "shopper@example.com"),
        (api_main.token_digest("other-token-00000001"), "other@example.com"),
    ]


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
    assert (
        client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(item, token="new-cart-0000000001", email="shopper+alias@example.com")).status_code == 204
    )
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
        client.post(
            f"/stores/{shop['slug']}/carts",
            json=cart_payload(product(client, owner, shop["slug"]), token=f"cap-cart-00000000{index}", email=f"shopper{index}@example.com"),
        )
    assert sweep(client, timedelta(hours=5)) == 2 and len(reminders(client)) == 2
    assert sum(row.reminded_at is None for row in saved_carts(client)) == 1
    assert sweep(client, timedelta(hours=6)) == 0
    # A second owner has their own budget.
    other_owner = cart_owner(client, "second-owner@example.com")
    other_shop = store(client, other_owner, "Second Owner", "second-owner")
    client.post(
        f"/stores/{other_shop['slug']}/carts",
        json=cart_payload(product(client, other_owner, other_shop["slug"]), token="cap-cart-000000009", email="other@example.com"),
    )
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


def test_store_can_turn_off_cart_reminders(client):
    owner = cart_owner(client)
    shop, other = store(client, owner), store(client, owner, "Other Shop", "other-shop")
    item, other_item = product(client, owner, shop["slug"]), product(client, owner, other["slug"])
    path = f"/stores/{shop['slug']}/carts"
    client.post(path, json=cart_payload(item))
    client.post(f"/stores/{other['slug']}/carts", json=cart_payload(other_item, token="other-cart-00000001", email="other@example.com"))
    assert client.get(f"/stores/{shop['slug']}").json()["cart_reminders_enabled"] is True
    assert sweep(client, timedelta(hours=5)) == 2 and len(reminders(client)) == 2
    assert set_commerce(client, owner, shop["slug"], cart_reminders_enabled=False)["cart_reminders_enabled"] is False
    # Off deletes this store's saved bags and undelivered reminders; the other store keeps its own.
    assert [cart.store_id for cart in saved_carts(client)] == [other["id"]]
    assert [mail.store_id for mail in reminders(client)] == [other["id"]]
    assert client.get(f"/stores/{shop['slug']}").json()["cart_reminders_enabled"] is False
    assert client.post(path, json=cart_payload(item, token="new-cart-000000001")).status_code == 204
    assert [cart.store_id for cart in saved_carts(client)] == [other["id"]]
    assert client.post(path, json=cart_payload(item, consent=False)).status_code == 204  # withdrawal still answers
    # A bag saved just before the switch flipped is never mailed.
    assert set_commerce(client, owner, shop["slug"], cart_reminders_enabled=True)["cart_reminders_enabled"] is True
    client.post(path, json=cart_payload(item, token="late-cart-00000001", email="late@example.com"))
    with client.test_session_factory() as db:
        db.get(Store, shop["id"]).cart_reminders_enabled = False
        db.commit()
    assert sweep(client, timedelta(hours=5)) == 0 and len(reminders(client)) == 1


def test_store_sets_its_cart_reminder_message(client):
    owner = cart_owner(client)
    shop, other = store(client, owner), store(client, owner, "Other Shop", "other-shop")
    client.post(f"/stores/{shop['slug']}/carts", json=cart_payload(product(client, owner, shop["slug"])))
    client.post(
        f"/stores/{other['slug']}/carts", json=cart_payload(product(client, owner, other["slug"]), token="other-cart-00000001", email="other@example.com")
    )
    assert (
        set_commerce(client, owner, shop["slug"], cart_reminder_message="  Still thinking it over?\nWe saved your picks.  ")["cart_reminder_message"]
        == "Still thinking it over?\nWe saved your picks."
    )
    too_long = client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json={"currency": "USD", "cart_reminder_message": "x" * 501})
    assert too_long.status_code == 422
    assert sweep(client, timedelta(hours=5)) == 2
    mine, theirs = sorted(reminders(client), key=lambda mail: mail.store_id != shop["id"])
    assert mine.body.startswith("Still thinking it over?\nWe saved your picks.\n\nYou left these items in your bag:\n")
    assert "cart_unsubscribe=" in mine.body  # the opt-out is never replaced by the store's text
    assert theirs.body.startswith("You left these items in your bag:\n")  # another store keeps the fixed text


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
    shirt = client.post(
        f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Shirt", "price": "20.00", "variants": [{"name": "Small", "inventory": 3}]}
    ).json()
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
    order = {
        "buyer_name": "Buyer Name",
        "buyer_email": "shopper@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
        "cart_token": "idem-cart-0000000001",
        "idempotency_key": "idem-key-0000000000000001",
    }
    first = client.post(f"/stores/{shop['slug']}/orders", json=order)
    assert (
        first.status_code == 201
        and first.json()["message"] == "Order received. The store will contact you to confirm before shipping. Payment is due on delivery."
    )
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
            db.add(
                AbandonedCart(
                    store_id=store_id, cart_token_hash=api_main.token_digest(token), email=email, email_canon_hash=email_worker.email_hash(email), items="[]"
                )
            )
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
    order = {
        "buyer_name": "Buyer Name",
        "buyer_email": "Shopper+phone@Example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "cart_token": "phone-cart-000000001",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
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
    assert (
        client.post(
            path, json={**cart_payload(item, token="new-cart-000000000", email="victim0@example.com"), "items": [{"product_id": item["id"], "quantity": 3}]}
        ).status_code
        == 204
    )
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
    order = {"buyer_name": "Buyer Name", "buyer_email": "shopper@example.com", "buyer_phone": "+923000000001", "delivery_address": "9 Main Street"}
    assert (
        client.post(
            f"/stores/{other['slug']}/orders", json={**order, "cart_token": "other-cart-00000001", "items": [{"product_id": other_item["id"], "quantity": 1}]}
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/stores/{shop['slug']}/orders", json={**order, "cart_token": "cart-token-0000000001", "items": [{"product_id": item["id"], "quantity": 1}]}
        ).status_code
        == 201
    )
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


@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"), reason="SQLite in this test suite never enables FK enforcement, so ON DELETE CASCADE/SET NULL are no-ops here"
)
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
    order = {
        "buyer_name": "Buyer Name",
        "buyer_email": "bob@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "cart_token": "token-aaaaaaaaaaaaaa",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    assert client.post(f"/stores/{shop['slug']}/orders", json=order).status_code == 201
    assert all(row.recovered_at is not None for row in saved_carts(client))
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Order)) == 1
        assert db.scalars(select(Order.recovered_from_reminder)).all() == [True]
    assert client.get(f"/stores/{shop['slug']}/analytics", headers=owner).json()["funnel"]["recovered_orders"] == 1


def test_sweep_purges_year_old_unsubscribe_tokens_but_keeps_suppressions(client):
    now = datetime.now(timezone.utc)
    with client.test_session_factory() as db:
        db.add_all(
            [
                CartUnsubscribeToken(token_hash="a" * 64, email_canon_hash="e" * 64, created_at=now - timedelta(days=366)),
                CartUnsubscribeToken(token_hash="b" * 64, email_canon_hash="e" * 64, created_at=now - timedelta(days=364)),
                CartReminderSuppression(email_hash="e" * 64),
            ]
        )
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
    order = {
        "buyer_name": "Buyer Name",
        "buyer_email": "shopper@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "cart_token": "replay-cart-000000001",
        "idempotency_key": "replay-key-0000000001",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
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


def order_as(client, slug, product_id, email, quantity=1):
    result = client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": email,
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": product_id, "quantity": quantity}],
        },
    )
    assert result.status_code == 201, result.text
    return result.json()["order_number"]


def history_messages(client, email):
    with client.test_session_factory() as db:
        return db.scalars(
            select(EmailOutbox).where(EmailOutbox.event_key.like("order-history:%"), EmailOutbox.recipient == email).order_by(EmailOutbox.id.desc())
        ).all()


def history_token(client, email):
    return history_messages(client, email)[0].body.split("history=", 1)[1].split()[0]


def test_order_history_request_is_non_enumerating(client):
    owner = merchant(client)
    shop = store(client, owner)
    order_as(client, shop["slug"], product(client, owner, shop["slug"])["id"], "buyer@example.com")
    known = client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": " Buyer@Example.com "})
    unknown = client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "missing@example.com"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    with client.test_session_factory() as db:
        messages = db.scalars(select(EmailOutbox).where(EmailOutbox.event_key.like("order-history:%"))).all()
    assert [m.recipient for m in messages] == ["buyer@example.com"]
    # Token rides in the fragment so it never reaches the static host's logs or a Referer header.
    assert "store.html?slug=sunday-goods#history=" in messages[0].body
    assert messages[0].store_id is None
    outbox = client.get(f"/stores/{shop['slug']}/email-outbox?status=all", headers=owner)
    assert outbox.status_code == 200, outbox.text
    assert not [e for e in outbox.json() if e["event_key"].startswith("order-history:")]
    assert client.post("/stores/no-such-shop/order-history/request", json={"email": "buyer@example.com"}).status_code == 404


def test_order_history_token_lists_only_that_email_and_store(client):
    owner, rival = merchant(client), merchant(client, "rival@example.com")
    shop, other = store(client, owner), store(client, rival, "Other Goods", "other-goods")
    item, other_item = product(client, owner, shop["slug"], price="10.00", inventory=20), product(client, rival, other["slug"], inventory=20)
    mine = {order_as(client, shop["slug"], item["id"], "buyer@example.com", 1), order_as(client, shop["slug"], item["id"], "buyer@example.com", 2)}
    order_as(client, shop["slug"], item["id"], "other@example.com")
    order_as(client, other["slug"], other_item["id"], "buyer@example.com")
    assert client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "buyer@example.com"}).status_code == 202
    token = history_token(client, "buyer@example.com")
    result = client.post(f"/stores/{shop['slug']}/order-history", json={"token": token})
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    orders = result.json()["orders"]
    assert {o["order_number"] for o in orders} == mine
    assert sorted(o["total"] for o in orders) == [10.0, 20.0]
    assert sorted(o["items"][0]["quantity"] for o in orders) == [1, 2]
    assert orders[0]["items"][0]["name"] == "Linen tote" and orders[0]["items"][0]["unit_price"] == 10.0
    assert not {"buyer_email", "buyer_name", "buyer_phone", "delivery_address"} & set(orders[0])
    # A token minted for one shop must not open the same buyer's orders at another shop.
    assert client.post(f"/stores/{other['slug']}/order-history", json={"token": token}).status_code == 400
    assert client.post(f"/stores/{shop['slug']}/order-history", json={"token": token}).status_code == 200


def test_order_history_rejects_expired_and_unknown_token(client):
    owner = merchant(client)
    shop = store(client, owner)
    order_as(client, shop["slug"], product(client, owner, shop["slug"])["id"], "buyer@example.com")
    client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "buyer@example.com"})
    token = history_token(client, "buyer@example.com")
    with client.test_session_factory() as db:
        row = db.get(OrderHistoryToken, api_main.token_digest(token))
        row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        db.commit()
    expired = client.post(f"/stores/{shop['slug']}/order-history", json={"token": token})
    unknown = client.post(f"/stores/{shop['slug']}/order-history", json={"token": "x" * 40})
    assert expired.status_code == unknown.status_code == 400
    assert expired.json() == unknown.json()
    # The next request prunes expired rows before minting a fresh token.
    client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "buyer@example.com"})
    with client.test_session_factory() as db:
        assert db.get(OrderHistoryToken, api_main.token_digest(token)) is None
        assert db.scalar(select(func.count()).select_from(OrderHistoryToken)) == 1


def test_order_history_matches_email_case_insensitively_both_ways(client):
    owner = merchant(client)
    shop = store(client, owner)
    order_as(client, shop["slug"], product(client, owner, shop["slug"])["id"], "Mixed@Example.com")
    result = client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": " mixed@EXAMPLE.com "})
    assert result.status_code == 202
    token = history_token(client, "mixed@example.com")
    assert client.post(f"/stores/{shop['slug']}/order-history", json={"token": token}).status_code == 200


def test_order_history_excludes_a_different_buyer_at_the_same_store(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    order_as(client, shop["slug"], item["id"], "someone-else@example.com")
    result = client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "buyer@example.com"})
    assert result.status_code == 202
    with client.test_session_factory() as db:
        assert not db.scalars(select(EmailOutbox).where(EmailOutbox.event_key.like("order-history:%"))).all()


def test_order_history_token_length_validation_returns_422(client):
    owner = merchant(client)
    shop = store(client, owner)
    too_short = client.post(f"/stores/{shop['slug']}/order-history", json={"token": "x" * 31})
    too_long = client.post(f"/stores/{shop['slug']}/order-history", json={"token": "x" * 129})
    assert too_short.status_code == too_long.status_code == 422


def test_order_history_reports_each_orders_own_currency_at_creation_time(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    usd_order = order_as(client, shop["slug"], item["id"], "buyer@example.com")
    settings = client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json={"currency": "PKR"})
    assert settings.status_code == 200, settings.text
    pkr_order = order_as(client, shop["slug"], item["id"], "buyer@example.com")
    client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "buyer@example.com"})
    token = history_token(client, "buyer@example.com")
    orders = {o["order_number"]: o["currency"] for o in client.post(f"/stores/{shop['slug']}/order-history", json={"token": token}).json()["orders"]}
    assert orders == {usd_order: "USD", pkr_order: "PKR"}


def test_order_history_request_is_rate_limited_per_email_and_ip(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    order_as(client, shop["slug"], product(client, owner, shop["slug"])["id"], "buyer@example.com")
    path = f"/stores/{shop['slug']}/order-history/request"
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "history-email", (2, 900))
    rotating_ips(monkeypatch)
    for email in ("missing@example.com", "missing@example.com", "buyer@example.com", "buyer@example.com"):
        assert client.post(path, json={"email": email}).status_code == 202
    for email in ("missing@example.com", "buyer@example.com"):
        assert client.post(path, json={"email": email}).status_code == 429
    assert len(history_messages(client, "buyer@example.com")) == 2
    monkeypatch.setitem(api_main.AUTH_RATE_LIMITS, "history-ip", (3, 900))
    monkeypatch.setattr(api_main, "client_ip", lambda request: "10.2.0.1")
    for index in range(3):
        assert client.post(path, json={"email": f"fresh{index}@example.com"}).status_code == 202
    assert client.post(path, json={"email": "fresh9@example.com"}).status_code == 429


def test_product_share_page_has_escaped_meta_and_json_ld(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example")
    owner = merchant(client)
    shop = store(client, owner)
    name = 'Tote </script><script>alert(1)</script> "x"'
    item = product(client, owner, shop["slug"], name=name)
    response = client.get(f"/stores/{shop['slug']}/products/{item['id']}/share")
    assert response.status_code == 200 and response.headers["content-type"].startswith("text/html")
    assert "max-age=300" in response.headers["cache-control"]
    body = response.text
    assert 'property="og:title"' in body and "application/ld+json" in body and "InStock" in body
    assert f'<link rel="canonical" href="https://shop.example/store.html?slug=sunday-goods&amp;product={item["id"]}">' in body
    assert body.count("</script>") == body.count("<script") == 2
    assert "<script>alert(1)" not in body
    ld = json.loads(body.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])
    assert ld["name"] == name and ld["offers"]["price"] == "25.00" and ld["offers"]["priceCurrency"] == "USD"
    assert ld["url"] == f"https://shop.example/store.html?slug=sunday-goods&product={item['id']}"


def test_product_share_page_404s_for_unpublished_and_foreign_products(client):
    owner = merchant(client)
    shop = store(client, owner)
    other = merchant(client, "other@example.com")
    store(client, other, "Other Shop", "other-shop")
    item = product(client, owner, shop["slug"], inventory=0)
    sold_out = client.get(f"/stores/{shop['slug']}/products/{item['id']}/share")
    assert sold_out.status_code == 200 and "OutOfStock" in sold_out.text
    assert client.get(f"/stores/other-shop/products/{item['id']}/share").status_code == 404
    body = {"name": "Linen tote", "price": "25.00", "inventory": 0, "category": "", "description": "", "published": False}
    assert client.put(f"/stores/{shop['slug']}/products/{item['id']}", headers=owner, json=body).status_code == 200
    assert client.get(f"/stores/{shop['slug']}/products/{item['id']}/share").status_code == 404


def test_sitemap_lists_published_product_urls(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example")
    owner = merchant(client)
    shop = store(client, owner)
    shown = product(client, owner, shop["slug"])
    hidden = product(client, owner, shop["slug"], name="Draft")
    body = {"name": "Draft", "price": "25.00", "inventory": 4, "category": "", "description": "", "published": False}
    assert client.put(f"/stores/{shop['slug']}/products/{hidden['id']}", headers=owner, json=body).status_code == 200
    xml = client.get("/sitemap.xml").text
    assert "<loc>https://shop.example/store.html?slug=sunday-goods</loc>" in xml
    assert f"<loc>https://shop.example/store.html?slug=sunday-goods&amp;product={shown['id']}</loc>" in xml
    assert f"product={hidden['id']}<" not in xml


def test_product_share_page_uses_lowest_buyable_price_in_offers_and_meta(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example")
    owner = merchant(client)
    shop = store(client, owner)
    # The dearest variant is listed first and the 25.00 base price is not buyable at all once variants
    # exist, so only the lowest variant price is a price a shopper can pay.
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "25.00",
            "inventory": 0,
            "variants": [{"name": "Large", "price": "30.00", "inventory": 1}, {"name": "Small", "price": "20.00", "inventory": 2}],
        },
    )
    assert created.status_code == 201, created.text
    body = client.get(f"/stores/{shop['slug']}/products/{created.json()['id']}/share").text
    assert '<meta property="product:price:amount" content="20.00">' in body
    ld = json.loads(body.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])
    assert ld["offers"]["price"] == "20.00"


def test_product_share_page_falls_back_to_base_price_for_a_variant_without_one(client):
    owner = merchant(client)
    shop = store(client, owner)
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "12.00",
            "inventory": 0,
            "variants": [{"name": "Large", "price": "30.00", "inventory": 1}, {"name": "Plain", "inventory": 2}],
        },
    )
    assert created.status_code == 201, created.text
    body = client.get(f"/stores/{shop['slug']}/products/{created.json()['id']}/share").text
    assert '<meta property="product:price:amount" content="12.00">' in body


def test_product_share_page_image_meta_is_absolute_url_with_summary_large_image(client, tmp_path, monkeypatch):
    monkeypatch.setattr(media, "LOCAL_MEDIA_ROOT", tmp_path)
    owner = merchant(client)
    shop = store(client, owner)
    ticket = client.post(f"/stores/{shop['slug']}/media/upload-url", headers=owner, json={"content_type": "image/jpeg", "size": 4}).json()
    assert client.put(ticket["upload_url"], content=b"jpeg", headers=ticket["upload_headers"]).status_code == 200
    created = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Linen bag", "price": "12.00", "image_key": ticket["key"]})
    assert created.status_code == 201, created.text
    body = client.get(f"/stores/{shop['slug']}/products/{created.json()['id']}/share").text
    image_url = media.public_url(ticket["key"])
    assert image_url.startswith("http")
    assert f'<meta property="og:image" content="{image_url}">' in body
    assert f'<meta name="twitter:image" content="{image_url}">' in body
    assert '<meta name="twitter:card" content="summary_large_image">' in body
    ld = json.loads(body.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])
    assert ld["image"] == [image_url]


def test_product_share_page_without_image_uses_summary_card_and_no_image_meta(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    body = client.get(f"/stores/{shop['slug']}/products/{item['id']}/share").text
    assert '<meta name="twitter:card" content="summary">' in body
    assert "og:image" not in body and "twitter:image" not in body


def test_product_share_page_canonical_follows_domain_verification(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example")
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    with client.test_session_factory() as db:
        db.query(Store).filter(Store.id == shop["id"]).update({"custom_domain": "shop.example.com", "domain_verification_token": "pending-token"})
        db.commit()
    unverified = client.get(f"/stores/{shop['slug']}/products/{item['id']}/share").text
    assert f'<link rel="canonical" href="https://shop.example/store.html?slug=sunday-goods&amp;product={item["id"]}">' in unverified
    with client.test_session_factory() as db:
        db.query(Store).filter(Store.id == shop["id"]).update({"domain_verification_token": None})
        db.commit()
    verified = client.get(f"/stores/{shop['slug']}/products/{item['id']}/share").text
    assert f'<link rel="canonical" href="https://shop.example.com/store.html?product={item["id"]}">' in verified


def test_product_share_page_escapes_quotes_ampersand_and_angle_brackets_in_description(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example")
    owner = merchant(client)
    shop = store(client, owner)
    description = 'He said "wow" & <tote> works!\nSecond line'
    created = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Linen tote", "price": "25.00", "description": description})
    assert created.status_code == 201, created.text
    body = client.get(f"/stores/{shop['slug']}/products/{created.json()['id']}/share").text
    assert 'content="He said &quot;wow&quot; &amp; &lt;tote&gt; works!\nSecond line"' in body
    ld = json.loads(body.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])
    assert ld["description"] == description


def test_product_share_page_og_url_ignores_host_and_query_and_truncates_summary(client, monkeypatch):
    monkeypatch.setenv("API_PUBLIC_URL", "https://api.example/")
    monkeypatch.delenv("PUBLIC_APP_URL", raising=False)
    owner = merchant(client)
    shop = store(client, owner)
    description = "word " * 99 + "end"
    created = client.post(f"/stores/{shop['slug']}/products", headers=owner, json={"name": "Linen tote", "price": "25.00", "description": description})
    assert created.status_code == 201, created.text
    path = f"/stores/{shop['slug']}/products/{created.json()['id']}/share"
    body = client.get(path + "?fbclid=x&utm_source=fb", headers={"Host": "evil.example"}).text
    assert f'<meta property="og:url" content="https://api.example{path}">' in body
    assert "fbclid" not in body and "evil.example" not in body
    assert f'<link rel="canonical" href="http://localhost:8788/store.html?slug=sunday-goods&amp;product={created.json()["id"]}">' in body
    og = body.split('property="og:description" content="', 1)[1].split('"', 1)[0]
    assert len(og) <= 201 and og.endswith("word…")
    ld = json.loads(body.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])
    assert ld["description"] == description


def test_sitemap_ignores_host_header_without_public_app_url(client, monkeypatch):
    monkeypatch.delenv("PUBLIC_APP_URL", raising=False)
    owner = merchant(client)
    store(client, owner)
    xml = client.get("/sitemap.xml", headers={"Host": "evil.example"}).text
    assert "<loc>http://localhost:8788/store.html?slug=sunday-goods</loc>" in xml and "evil.example" not in xml


def test_product_share_page_og_url_ignores_host_without_api_public_url(client, monkeypatch):
    monkeypatch.delenv("API_PUBLIC_URL", raising=False)
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    body = client.get(f"/stores/{shop['slug']}/products/{item['id']}/share", headers={"Host": "evil.example"}).text
    assert "evil.example" not in body and 'content="http://127.0.0.1:8000/stores/' in body


def test_sitemap_lists_store_without_published_products_once(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example")
    owner = merchant(client)
    store(client, owner)
    xml = client.get("/sitemap.xml").text
    assert xml.count("<loc>https://shop.example/store.html?slug=sunday-goods</loc>") == 1 and "product=" not in xml


def add_product(client, headers, slug, **fields):
    response = client.post(f"/stores/{slug}/products", headers=headers, json={"price": "10.00", "inventory": 1, **fields})
    assert response.status_code == 201, response.text
    return response.json()


def catalog(client, slug, **params):
    response = client.get(f"/stores/{slug}/catalog", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def test_catalog_excludes_unpublished_and_strips_private_fields(client):
    owner = merchant(client)
    shop = store(client, owner)
    shown = add_product(client, owner, shop["slug"], name="linen tote", category="bags", variants=[{"name": "small", "sku": "TOTE-S", "inventory": 2}])
    add_product(client, owner, shop["slug"], name="draft scarf", category="drafts", published=False)
    add_product(client, owner, shop["slug"], name="plain cup", category="")
    body = catalog(client, shop["slug"])
    assert [item["id"] for item in body["items"]][-1] == shown["id"] and body["total"] == 2
    item = next(item for item in body["items"] if item["id"] == shown["id"])
    assert "image_key" not in item and "pending_image_url" not in item and "sku" not in item["variants"][0]
    public = client.get(f"/stores/{shop['slug']}").json()
    assert "products" not in public and public["categories"] == ["bags"]


def test_catalog_filters_q_category_and_in_stock(client):
    owner = merchant(client)
    shop = store(client, owner)
    tote = add_product(client, owner, shop["slug"], name="linen tote", category="bags", inventory=0)
    scarf = add_product(client, owner, shop["slug"], name="wool scarf", description="soft linen blend", category="wear")
    shirt = add_product(client, owner, shop["slug"], name="cotton shirt", category="wear", inventory=0, variants=[{"name": "small", "inventory": 3}])
    add_product(client, owner, shop["slug"], name="clearance coat", category="clearance", published=False)

    def ids(**params):
        return {item["id"] for item in catalog(client, shop["slug"], **params)["items"]}

    assert ids(q="LINEN") == {tote["id"], scarf["id"]}
    assert ids(q="blend") == {scarf["id"]}
    assert ids(q="%") == set() and ids(q="_") == set()
    assert ids(category="wear") == {scarf["id"], shirt["id"]} and ids(category="wea") == set()
    assert ids(in_stock="true") == {scarf["id"], shirt["id"]}
    assert ids(q="linen", in_stock="true", category="wear") == {scarf["id"]}
    assert catalog(client, shop["slug"], q="linen")["total"] == 2
    # "clearance" only exists on an unpublished product: the category filter must not leak it.
    assert ids(category="clearance") == set() and catalog(client, shop["slug"], category="clearance")["total"] == 0
    assert catalog(client, shop["slug"], category="wear")["total"] == 2


def test_catalog_in_stock_ignores_base_inventory_when_variants_sold_out(client):
    owner = merchant(client)
    shop = store(client, owner)
    # Checkout requires a variant once a product has any, so its base inventory can never sell.
    socks = add_product(
        client, owner, shop["slug"], name="wool socks", inventory=5, variants=[{"name": "small", "inventory": 0}, {"name": "large", "inventory": 0}]
    )
    assert catalog(client, shop["slug"], in_stock="true")["items"] == []
    assert [item["id"] for item in catalog(client, shop["slug"])["items"]] == [socks["id"]]


def test_catalog_sorts_by_name_and_price(client):
    owner = merchant(client)
    shop = store(client, owner)
    b = add_product(client, owner, shop["slug"], name="beta", price="5.00")
    a = add_product(client, owner, shop["slug"], name="alpha", price="9.00")
    b2 = add_product(client, owner, shop["slug"], name="beta", price="5.00")

    def order(sort):
        return [item["id"] for item in catalog(client, shop["slug"], sort=sort)["items"]]

    assert order("name") == [a["id"], b["id"], b2["id"]]
    assert order("price") == [b["id"], b2["id"], a["id"]]
    assert order("price_desc") == [a["id"], b["id"], b2["id"]]
    assert order("newest") == [b2["id"], a["id"], b["id"]]


def test_catalog_price_sort_uses_lowest_variant_price(client):
    owner = merchant(client)
    shop = store(client, owner)
    # A shop whose base prices are placeholders and whose variants carry the real ones. Sorting on the
    # base price alone would read 1/2/3 and put these in exactly the wrong order.
    dear = add_product(
        client,
        owner,
        shop["slug"],
        name="dear rug",
        price="1.00",
        variants=[{"name": "Large", "price": "90.00", "inventory": 2}, {"name": "Small", "price": "80.00", "inventory": 2}],
    )
    cheap = add_product(client, owner, shop["slug"], name="cheap cup", price="2.00", variants=[{"name": "Plain", "price": "5.00", "inventory": 2}])
    # No price of its own, so this variant sells at the 3.00 base price.
    mid = add_product(
        client,
        owner,
        shop["slug"],
        name="mid mug",
        price="30.00",
        variants=[{"name": "Default", "inventory": 2}, {"name": "Gift boxed", "price": "44.00", "inventory": 2}],
    )
    plain = add_product(client, owner, shop["slug"], name="plain plate", price="20.00")

    def order(sort):
        return [item["id"] for item in catalog(client, shop["slug"], sort=sort)["items"]]

    assert order("price") == [cheap["id"], plain["id"], mid["id"], dear["id"]]
    assert order("price_desc") == [dear["id"], mid["id"], plain["id"], cheap["id"]]
    # Another store's cheaper products never enter this listing.
    rival = store(client, merchant(client, email="rival@example.com"), slug="rival-goods", name="Rival Goods")
    add_product(client, owner, shop["slug"], name="shared name", price="99.00")
    assert order("price")[0] == cheap["id"] and len(order("price")) == 5
    assert catalog(client, rival["slug"], sort="price")["items"] == []


def test_catalog_price_sort_pages_without_repeats_or_gaps(client):
    owner = merchant(client)
    shop = store(client, owner)
    # Two products share a lowest price, so the id tie-break is what keeps paging stable.
    made = [
        add_product(client, owner, shop["slug"], name=f"item {n}", price="7.00", variants=[{"name": "One", "price": "7.00", "inventory": 1}])["id"]
        for n in range(5)
    ]
    seen, offset = [], 0
    while offset is not None:
        page = catalog(client, shop["slug"], sort="price", limit=2, offset=offset)
        seen += [item["id"] for item in page["items"]]
        offset = page["next_offset"]
    assert seen == made


def test_catalog_name_sort_is_case_insensitive(client):
    owner = merchant(client)
    shop = store(client, owner)
    # Raw byte/ASCII order would put every uppercase letter before any lowercase one
    # (e.g. "Banana" < "Zebra" < "apple"), so this only passes if the sort lowercases first.
    zebra = add_product(client, owner, shop["slug"], name="Zebra print scarf")
    apple = add_product(client, owner, shop["slug"], name="apple basket")
    banana = add_product(client, owner, shop["slug"], name="Banana clip")
    assert [item["id"] for item in catalog(client, shop["slug"], sort="name")["items"]] == [apple["id"], banana["id"], zebra["id"]]


def test_catalog_pagination_boundaries(client):
    owner = merchant(client)
    shop = store(client, owner)
    made = [add_product(client, owner, shop["slug"], name=f"item {n}", price=f"{n + 1}.00")["id"] for n in range(5)]
    seen, before = [], None
    while True:
        page = catalog(client, shop["slug"], limit=2, **({"before_id": before} if before else {}))
        seen += [item["id"] for item in page["items"]]
        assert page["next_offset"] is None and page["total"] == 5
        before = page["next_before_id"]
        if before is None:
            break
    assert seen == made[::-1]
    assert catalog(client, shop["slug"], limit=5)["next_before_id"] is None
    seen, offset = [], 0
    while offset is not None:
        page = catalog(client, shop["slug"], sort="price", limit=2, offset=offset)
        seen += [item["id"] for item in page["items"]]
        assert page["next_before_id"] is None
        offset = page["next_offset"]
    assert seen == made
    assert catalog(client, shop["slug"], sort="price", limit=5)["next_offset"] is None
    path = f"/stores/{shop['slug']}/catalog"
    for params in (
        {"offset": 2},
        {"sort": "price", "before_id": 3},
        {"sort": "name", "offset": 5001},
        {"sort": "name", "offset": -1},
        {"limit": 0},
        {"sort": "price", "limit": 0},
        {"limit": 201},
        {"sort": "price", "limit": 201},
        {"sort": "name", "limit": 201},
        {"sort": "bogus"},
        {"ids": list(range(1, 202))},
    ):
        assert client.get(path, params=params).status_code == 422, params


def test_catalog_filters_by_price_range(client):
    owner = merchant(client)
    shop = store(client, owner)
    cheap = add_product(client, owner, shop["slug"], name="cheap cup", price="5.00")
    mid = add_product(client, owner, shop["slug"], name="mid mug", price="15.00")
    dear = add_product(client, owner, shop["slug"], name="dear vase", price="50.00")
    # A variant priced inside the range pulls the product in even though its base price sits outside.
    tote = add_product(
        client,
        owner,
        shop["slug"],
        name="linen tote",
        price="99.00",
        variants=[{"name": "small", "price": "12.00", "inventory": 1}, {"name": "large", "inventory": 1}],
    )

    def ids(**params):
        return {item["id"] for item in catalog(client, shop["slug"], **params)["items"]}

    assert ids(min_price=10) == {mid["id"], dear["id"], tote["id"]}
    assert ids(max_price=15) == {cheap["id"], mid["id"], tote["id"]}
    assert ids(min_price=10, max_price=20) == {mid["id"], tote["id"]}
    assert ids(min_price="5.00", max_price="5.00") == {cheap["id"]}
    assert ids(min_price=200) == set() and catalog(client, shop["slug"], min_price=200)["total"] == 0
    # Bounds combine with the other filters rather than replacing them.
    assert ids(min_price=10, q="vase") == {dear["id"]}
    path = f"/stores/{shop['slug']}/catalog"
    for params in ({"min_price": -1}, {"max_price": -1}, {"min_price": 20, "max_price": 10}, {"min_price": "abc"}):
        assert client.get(path, params=params).status_code == 422, params


def test_catalog_filters_by_variant_option(client):
    owner = merchant(client)
    shop = store(client, owner)
    shirt = add_product(client, owner, shop["slug"], name="cotton shirt", variants=[{"name": "Small", "inventory": 1}, {"name": "large", "inventory": 0}])
    socks = add_product(client, owner, shop["slug"], name="wool socks", variants=[{"name": "large", "inventory": 2}])
    add_product(client, owner, shop["slug"], name="plain cup")
    add_product(client, owner, shop["slug"], name="hidden hat", published=False, variants=[{"name": "tiny", "inventory": 1}])

    def ids(**params):
        return {item["id"] for item in catalog(client, shop["slug"], **params)["items"]}

    assert ids(option="small") == {shirt["id"]} and ids(option="SMALL") == {shirt["id"]}
    assert ids(option="large") == {shirt["id"], socks["id"]}
    assert ids(option="  large  ") == {shirt["id"], socks["id"]}
    assert ids(option="") == {item["id"] for item in catalog(client, shop["slug"])["items"]}
    assert ids(option="nosuch") == set()
    # An option only offered by an unpublished product must not leak, nor list it.
    assert ids(option="tiny") == set()
    public = client.get(f"/stores/{shop['slug']}").json()
    assert public["options"] == ["large", "Small"] and public["price_range"]  # case-blind, same on every database == ["10.00", "10.00"]
    # Sorted listings take the same filters.
    assert [item["id"] for item in catalog(client, shop["slug"], option="large", sort="name")["items"]] == [shirt["id"], socks["id"]]


def test_catalog_tenant_isolation(client):
    owner = merchant(client)
    stranger = merchant(client, "other@example.com")
    shop = store(client, owner)
    other_shop = store(client, stranger, "Other Goods", "other-goods")
    mine = add_product(client, owner, shop["slug"], name="linen tote")
    theirs = add_product(client, stranger, other_shop["slug"], name="linen tote", price="77.00", variants=[{"name": "unique-option", "inventory": 1}])
    assert [item["id"] for item in catalog(client, shop["slug"], ids=[mine["id"], theirs["id"]])["items"]] == [mine["id"]]
    # Every discovery filter stays inside the tenant: the neighbour's price, option and name never match here.
    for params in ({"min_price": 70}, {"option": "unique-option"}, {"q": "linen", "min_price": 70}):
        assert catalog(client, shop["slug"], **params)["items"] == [], params
    assert client.get(f"/stores/{shop['slug']}").json()["options"] == []
    assert [item["id"] for item in catalog(client, other_shop["slug"], option="unique-option")["items"]] == [theirs["id"]]
    assert client.get("/stores/no-such-shop/catalog").status_code == 404
    assert client.get(f"/stores/{shop['slug']}/products").status_code == 401


def test_catalog_page_query_count_is_flat_as_the_catalog_grows(client):
    """A page must cost a fixed number of queries, or a large catalog degrades per row."""
    owner = merchant(client)
    shop = store(client, owner)
    for n in range(40):
        add_product(
            client, owner, shop["slug"], name=f"item {n}", price=f"{n + 1}.00", variants=[{"name": "small", "inventory": 1}, {"name": "large", "inventory": 1}]
        )
    from database import engine
    from sqlalchemy import event

    counts = []

    def count(*args):
        counts.append(1)

    event.listen(engine, "before_cursor_execute", count)
    try:
        counts.clear()
        catalog(client, shop["slug"], limit=5)
        small = len(counts)
        counts.clear()
        catalog(client, shop["slug"], limit=40, min_price=2, option="large", sort="price", in_stock="true")
        large = len(counts)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    assert small == large, f"{small} queries for 5 rows vs {large} for 40 — the page is querying per product"


def test_catalog_ids_returns_cart_products_beyond_first_page(client):
    owner = merchant(client)
    shop = store(client, owner)
    made = [add_product(client, owner, shop["slug"], name=f"item {n}")["id"] for n in range(30)]
    first_page = {item["id"] for item in catalog(client, shop["slug"], limit=24)["items"]}
    wanted = [made[0], made[1], made[29]]
    assert made[0] not in first_page
    assert {item["id"] for item in catalog(client, shop["slug"], ids=wanted, limit=200)["items"]} == set(wanted)
    # A bag line for a product the owner has since unpublished must not resolve.
    hidden = add_product(client, owner, shop["slug"], name="retired item", published=False)
    assert {item["id"] for item in catalog(client, shop["slug"], ids=[made[0], hidden["id"]], limit=200)["items"]} == {made[0]}


def completed_order(client, owner, slug, item, statuses=("confirmed", "packed", "shipped", "completed"), buyer_name="Buyer Name"):
    buyer = {
        "buyer_name": buyer_name,
        "buyer_email": "buyer@example.com",
        "buyer_phone": "555-0100",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    created = client.post(f"/stores/{slug}/orders", json=buyer)
    assert created.status_code == 201, created.text
    number = created.json()["order_number"]
    for status in statuses:
        assert client.patch(f"/stores/{slug}/orders/{number}?status={status}", headers=owner).status_code == 200
    return number, buyer


def review(client, slug, number, buyer, product_id, **overrides):
    body = {
        "order_number": number,
        "email": buyer["buyer_email"],
        "phone": buyer["buyer_phone"],
        "product_id": product_id,
        "rating": 4,
        "text": "Sturdy and well made.",
        **overrides,
    }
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
    assert (
        client.get(
            f"/stores/{shop['slug']}/orders/track", params={"order_number": number, "email": buyer["buyer_email"], "phone": buyer["buyer_phone"]}
        ).status_code
        == 429
    )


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
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["rating"] == {"average": None, "count": 0}
    assert client.get(public_path).json()["items"] == []
    pending = client.get(f"/stores/{shop['slug']}/reviews", headers=owner).json()["items"]
    assert pending[0]["order_number"] == number and pending[0]["product_name"] == "Linen tote" and pending[0]["text"] == "Lovely tote."
    approved = client.patch(f"/stores/{shop['slug']}/reviews/{created.json()['id']}?status=approved", headers=owner)
    assert approved.status_code == 200 and approved.json()["status"] == "approved"
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["rating"] == {"average": 4.0, "count": 1}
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
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["rating"]["count"] == 0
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
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["rating"] == {"average": 4.7, "count": 3}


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
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["rating"]["count"] == 1
    assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=rejected", headers=owner).json()["status"] == "rejected"
    assert client.get(public_path).json()["items"] == []
    assert client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]["rating"] == {"average": None, "count": 0}


def pending_review_fields(client, owner, slug, field):
    return [r[field] for r in client.get(f"/stores/{slug}/reviews", headers=owner).json()["items"]]


def test_display_name_uses_first_word_or_customer_for_risky_names(client):
    owner = merchant(client)
    shop = store(client, owner)
    cases = {
        "Solo": "Solo",
        "Ana Lopez": "Ana",
        "Abcdefghijklmnopqrst X": "Abcdefghijklmnopqrst",
        "Supercalifragilisticexpialidocioussupercalifr": "Customer",  # single 45-char word
        "ana@example.com Lopez": "Customer",
        "Agent007 Bond": "Customer",
        '"onfocus=x Lopez': "Customer",
        "<b> Lopez": "Customer",
        "O'Brien Kelly": "O'Brien",
        "Anne-Marie Lopez": "Anne-Marie",
    }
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


def test_review_title_is_optional_cleaned_and_published(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], number, buyer, item["id"], title="x" * 81).status_code == 422
    created = review(client, shop["slug"], number, buyer, item["id"], title="  Worth\x00 it‮\n ")
    assert created.status_code == 201
    assert pending_review_fields(client, owner, shop["slug"], "title") == ["Worth it"]  # controls gone, ends trimmed
    assert client.patch(f"/stores/{shop['slug']}/reviews/{created.json()['id']}?status=approved", headers=owner).status_code == 200
    assert client.get(f"/stores/{shop['slug']}/products/{item['id']}/reviews").json()["items"][0]["title"] == "Worth it"
    # A review left without a headline reads back as an empty string, never null.
    second, buyer2 = completed_order(client, owner, shop["slug"], item)
    assert review(client, shop["slug"], second, buyer2, item["id"]).status_code == 201
    assert pending_review_fields(client, owner, shop["slug"], "title") == [""]


def test_merchant_reply_is_public_editable_removable_and_leaves_review_text_alone(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"], text="Strap frayed.").json()["id"]
    reply_path = f"/stores/{shop['slug']}/reviews/{review_id}/reply"
    public_path = f"/stores/{shop['slug']}/products/{item['id']}/reviews"
    assert client.put(reply_path, json={"text": "x" * 1001}, headers=owner).status_code == 422
    assert client.put(reply_path, json={"text": "  Sorry\x00 - a new strap‮ is on the way.  "}, headers=owner).status_code == 200
    assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=approved", headers=owner).status_code == 200
    published = client.get(public_path).json()["items"][0]
    assert published["reply"] == "Sorry - a new strap is on the way." and published["replied_at"]
    assert published["text"] == "Strap frayed."  # the buyer's words are never rewritten by a reply
    assert client.put(reply_path, json={"text": "A replacement was delivered."}, headers=owner).status_code == 200
    assert client.get(public_path).json()["items"][0]["reply"] == "A replacement was delivered."
    assert client.put(reply_path, json={"text": "   "}, headers=owner).json()["reply"] == ""
    cleared = client.get(public_path).json()["items"][0]
    assert cleared["reply"] == "" and cleared["replied_at"] is None
    with client.test_session_factory() as db:
        actions = db.scalars(select(AuditLog.action).where(AuditLog.action.like("review.repl%"))).all()
    assert actions == ["review.replied", "review.replied", "review.reply_removed"]  # no audit row for the rejected 422


def test_repeating_the_same_reply_adds_no_audit_row(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"]).json()["id"]
    path = f"/stores/{shop['slug']}/reviews/{review_id}/reply"
    for _ in range(2):
        assert client.put(path, json={"text": "Thank you!"}, headers=owner).json()["reply"] == "Thank you!"
    assert client.put(path, json={"text": ""}, headers=owner).status_code == 200
    assert client.put(path, json={"text": ""}, headers=owner).status_code == 200
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action.like("review.repl%"))) == 2


def test_review_reply_is_tenant_scoped_and_needs_message_permission(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number, buyer = completed_order(client, owner, shop["slug"], item)
    review_id = review(client, shop["slug"], number, buyer, item["id"]).json()["id"]
    stranger = merchant(client, "stranger@example.com")
    store(client, stranger, "Other Shop", "other-shop")
    body = {"text": "Ours now."}
    assert client.put(f"/stores/{shop['slug']}/reviews/{review_id}/reply", json=body, headers=stranger).status_code == 404
    assert client.put(f"/stores/other-shop/reviews/{review_id}/reply", json=body, headers=stranger).status_code == 404
    staff = merchant(client, "packer@example.com")
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": "packer@example.com", "role": "fulfillment"}).status_code == 201
    verify_email(client, staff)
    assert client.put(f"/stores/{shop['slug']}/reviews/{review_id}/reply", json=body, headers=staff).status_code == 404
    with client.test_session_factory() as db:
        assert db.scalar(select(Review.reply).where(Review.id == review_id)) == ""


def test_share_page_carries_aggregate_rating_only_once_a_review_is_approved(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    share = f"/stores/{shop['slug']}/products/{item['id']}/share"
    assert "aggregateRating" not in client.get(share).text
    for rating in (5, 4):
        number, buyer = completed_order(client, owner, shop["slug"], item)
        review_id = review(client, shop["slug"], number, buyer, item["id"], rating=rating).json()["id"]
        assert client.patch(f"/stores/{shop['slug']}/reviews/{review_id}?status=approved", headers=owner).status_code == 200
    body = client.get(share).text
    ld = json.loads(body.split('<script type="application/ld+json">', 1)[1].split("</script>", 1)[0])
    assert ld["aggregateRating"] == {"@type": "AggregateRating", "ratingValue": 4.5, "reviewCount": 2}


def test_buyer_can_cancel_only_their_unconfirmed_unpaid_order_and_stock_returns(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=3)
    first, second = buy(client, shop["slug"], item["id"], 2, 1), buy(client, shop["slug"], item["id"], 1, 2)

    def cancel(number, n, **extra):
        return client.post(f"/stores/{shop['slug']}/orders/{number}/cancel", json={"email": f"buyer{n}@example.com", "phone": "+923000000001", **extra})

    # Wrong buyer and other tenants get the same 404 as an unknown order.
    assert cancel(first, 2).status_code == 404
    other = merchant(client, "other@example.com")
    store(client, other, "Other", "other-shop")
    assert client.post(f"/stores/other-shop/orders/{first}/cancel", json={"email": "buyer1@example.com", "phone": "+923000000001"}).status_code == 404
    result = cancel(first.lower(), 1, reason="Ordered by mistake‮")
    assert result.status_code == 200 and result.json()["status"] == "cancelled"
    assert cancel(first, 1).status_code == 409
    assert client.patch(f"/stores/{shop['slug']}/orders/{second}?status=confirmed", headers=owner).status_code == 200
    assert cancel(second, 2).status_code == 409
    with client.test_session_factory() as db:
        assert db.get(Product, item["id"]).inventory == 2
        assert db.scalar(select(Order.payment_status).where(Order.order_number == first)) == "cancelled"
        note = db.scalar(select(Notification).where(Notification.title.like("%cancelled by the buyer")))
        assert note.body == "Reason: Ordered by mistake"
        assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "order.cancelled_by_buyer")) == 1
        assert db.scalar(select(func.count(InventoryAdjustment.id)).where(InventoryAdjustment.reason == "cancel")) == 1


@pytest.fixture
def returns_on(monkeypatch):
    monkeypatch.setenv("RETURNS_ENABLED", "1")


def test_returns_are_off_by_default_even_with_a_saved_window(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug)
    set_commerce(client, owner, slug, return_window_days=30)
    number, buyer = completed_order(client, owner, slug, item)
    public = client.get(f"/stores/{slug}").json()
    assert public["returns_enabled"] is False and public["return_window_days"] == 30  # the setting is kept, not wiped
    refused = request_return(client, slug, number, buyer)
    assert refused.status_code == 409 and "does not accept returns" in refused.json()["detail"]
    assert track(client, slug, number, buyer)["returns_open"] is False


def test_returns_switch_reopens_the_saved_window(client, returns_on):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug)
    set_commerce(client, owner, slug, return_window_days=30)
    number, buyer = completed_order(client, owner, slug, item)
    assert client.get(f"/stores/{slug}").json()["returns_enabled"] is True
    assert track(client, slug, number, buyer)["returns_open"] is True
    assert request_return(client, slug, number, buyer).status_code == 201


def request_return(client, slug, number, buyer, **extra):
    return client.post(
        f"/stores/{slug}/orders/{number}/return", json={"email": buyer["buyer_email"], "phone": buyer["buyer_phone"], "reason": "damaged", **extra}
    )


def track(client, slug, number, buyer):
    result = client.get(f"/stores/{slug}/orders/track", params={"order_number": number, "email": buyer["buyer_email"], "phone": buyer["buyer_phone"]})
    assert result.status_code == 200, result.text
    return result.json()


def test_buyer_returns_need_a_published_window_a_completed_order_and_no_duplicate(client, returns_on):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=5)
    open_number, buyer = completed_order(client, owner, slug, item, statuses=("confirmed",))
    assert client.get(f"/stores/{slug}").json()["return_window_days"] == 0  # off until the shop publishes a policy
    assert request_return(client, slug, open_number, buyer).status_code == 409
    set_commerce(client, owner, slug, return_window_days=14, return_policy="Unworn items within 14 days.")
    public = client.get(f"/stores/{slug}").json()
    assert (public["return_window_days"], public["return_policy"]) == (14, "Unworn items within 14 days.")
    assert request_return(client, slug, open_number, buyer).status_code == 409  # returns open at completion, not before
    number, buyer = completed_order(client, owner, slug, item)
    assert track(client, slug, number, buyer)["returns_open"] is True
    # Another buyer's details and another tenant both get the same 404 as an unknown order.
    assert request_return(client, slug, number, {"buyer_email": "someone@example.com", "buyer_phone": buyer["buyer_phone"]}).status_code == 404
    other = merchant(client, "other@example.com")
    store(client, other, "Other", "other-shop")
    set_commerce(client, other, "other-shop", return_window_days=14)
    assert request_return(client, "other-shop", number, buyer).status_code == 404
    created = request_return(client, slug, number, buyer, notes="Seam split on the first wash‮")
    assert created.status_code == 201, created.text
    assert created.json()["status"] == "requested" and created.json()["refund_status"] == "none"
    assert created.json()["notes"] == "Seam split on the first wash"  # bidi override stripped
    assert request_return(client, slug, number, buyer).status_code == 409  # one request per order
    tracked = track(client, slug, number, buyer)
    assert tracked["returns_open"] is False and tracked["return"]["reason_label"] == "Arrived damaged"
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(AuditLog.id)).where(AuditLog.action == "return.requested")) == 1
        assert db.scalar(select(Notification.title).where(Notification.kind == "order_return")).endswith(f"#{number}")
        assert db.scalar(select(EmailOutbox.recipient).where(EmailOutbox.event_key.like("return:%:requested"))) == buyer["buyer_email"]
        # The request alone restocks and refunds nothing; only the shop's approval can.
        assert db.get(Product, item["id"]).inventory == 3
        assert db.scalar(select(func.count(InventoryAdjustment.id)).where(InventoryAdjustment.reason == "return")) == 0


def test_a_return_request_after_the_window_closes_is_refused(client, returns_on):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug)
    set_commerce(client, owner, slug, return_window_days=7)
    number, buyer = completed_order(client, owner, slug, item)
    with client.test_session_factory() as db:
        db.scalar(select(Order).where(Order.order_number == number)).created_at = api_main.utcnow() - timedelta(days=8)
        db.commit()
    refused = request_return(client, slug, number, buyer)
    assert refused.status_code == 409 and "window" in refused.json()["detail"]
    assert track(client, slug, number, buyer)["returns_open"] is False


def test_merchant_approves_a_return_restocks_once_and_moves_the_refund_on_its_own_track(client, returns_on):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=2)
    set_commerce(client, owner, slug, return_window_days=30)
    number, buyer = completed_order(client, owner, slug, item)
    return_id = request_return(client, slug, number, buyer).json()["id"]
    assert [row["order_number"] for row in client.get(f"/stores/{slug}/returns", headers=owner).json()["items"]] == [number]
    assert client.get(f"/stores/{slug}/returns?status=nonsense", headers=owner).status_code == 422
    other = merchant(client, "other@example.com")
    store(client, other, "Other", "other-shop")
    assert client.get("/stores/other-shop/returns?status=all", headers=other).json()["items"] == []
    assert client.patch(f"/stores/other-shop/returns/{return_id}", headers=other, json={"status": "approved"}).status_code == 404
    path = f"/stores/{slug}/returns/{return_id}"
    # Neither the stock nor the money may move before the decision.
    assert client.patch(path, headers=owner, json={"refund_status": "pending"}).status_code == 409
    assert client.patch(path, headers=owner, json={"restock": True}).status_code == 409
    assert stock(client, slug) == 1
    approved = client.patch(path, headers=owner, json={"status": "approved", "resolution": "Refund on its way.", "restock": True, "refund_status": "pending"})
    assert approved.status_code == 200, approved.text
    assert (approved.json()["status"], approved.json()["refund_status"], approved.json()["restocked"]) == ("approved", "pending", True)
    assert stock(client, slug) == 2
    # A repeated approval (double submit) neither restocks again nor re-emails.
    repeat = client.patch(path, headers=owner, json={"status": "approved", "restock": True, "refund_status": "pending"})
    assert repeat.status_code == 200 and repeat.json()["restocked"] is True
    assert stock(client, slug) == 2
    assert client.patch(path, headers=owner, json={"status": "rejected"}).status_code == 409  # already resolved
    assert client.patch(path, headers=owner, json={"refund_status": "refunded"}).json()["refund_status"] == "refunded"
    assert client.patch(path, headers=owner, json={"refund_status": "pending"}).status_code == 409  # a settled refund cannot reopen
    assert client.patch(path, headers=owner, json={"refund_status": "refunded"}).status_code == 200  # idempotent
    # The order is untouched: fulfillment and payment state are not the refund state.
    listed = listed_order(client, owner, slug, number)
    assert (listed["status"], listed["payment_status"]) == ("completed", "paid")
    assert track(client, slug, number, buyer)["return"]["resolution"] == "Refund on its way."
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(InventoryAdjustment.id)).where(InventoryAdjustment.reason == "return")) == 1
        assert list(db.scalars(select(AuditLog.action).where(AuditLog.action.like("return.%")).order_by(AuditLog.id))) == [
            "return.requested",
            "return.approved",
            "return.restocked",
            "return.refund_pending",
            "return.refund_refunded",
        ]
        assert db.scalar(select(func.count(EmailOutbox.id)).where(EmailOutbox.event_key.like(f"return:{return_id}:%"))) == 3


def test_a_rejected_return_neither_restocks_nor_refunds(client, returns_on):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=2)
    set_commerce(client, owner, slug, return_window_days=30)
    number, buyer = completed_order(client, owner, slug, item)
    path = f"/stores/{slug}/returns/{request_return(client, slug, number, buyer).json()['id']}"
    rejected = client.patch(path, headers=owner, json={"status": "rejected", "resolution": "Worn beyond our policy."})
    assert (rejected.json()["status"], rejected.json()["refund_status"]) == ("rejected", "none")
    assert client.patch(path, headers=owner, json={"refund_status": "pending"}).status_code == 409
    assert client.patch(path, headers=owner, json={"restock": True}).status_code == 409
    assert stock(client, slug) == 1
    assert track(client, slug, number, buyer)["return"]["resolution"] == "Worn beyond our policy."


def test_unhandled_error_is_logged_with_route_and_request_id_but_no_pii(client, monkeypatch, caplog):
    owner = merchant(client)
    slug = store(client, owner)["slug"]

    def boom(slug, db):
        # The exception text carries buyer data on purpose: nothing from it may reach the log line.
        raise RuntimeError("buyer@example.com +923000000001 9 Main Street")

    monkeypatch.setattr(api_main, "public_store_or_404", boom)
    with caplog.at_level(logging.ERROR, logger="marketday"):
        with TestClient(api_main.app, raise_server_exceptions=False) as raw:
            response = raw.get(f"/stores/{slug}")
    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Internal server error" and body["request_id"]
    assert "method=GET route=/stores/{slug}" in caplog.text
    assert f"request_id={body['request_id']}" in caplog.text
    assert "error=RuntimeError at=test_api.py:" in caplog.text  # the raising frame, not the handler's
    for secret in ("buyer@example.com", "+923000000001", "9 Main Street"):
        assert secret not in caplog.text


def test_order_placement_logs_the_store_and_number_only(client, caplog):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug)
    with caplog.at_level(logging.INFO, logger="marketday"):
        placed = cod_order(client, slug, item["id"])
    assert f"order={placed['order_number']}" in caplog.text
    for secret in ("buyer1@example.com", "+923000000001", "9 Main Street", "Buyer Name"):
        assert secret not in caplog.text


def test_email_failures_log_retries_then_the_give_up_without_the_recipient(client, monkeypatch, caplog):
    monkeypatch.setattr(email_worker, "SessionLocal", client.test_session_factory)
    monkeypatch.setattr(email_worker, "send_email", mock.Mock(side_effect=RuntimeError("550 shopper@example.com rejected")))
    with client.test_session_factory() as db:
        # The invite key embeds the invited address, the worst case for an event key in a log line.
        db.add(
            EmailOutbox(
                event_key="team:1:shopper@example.com:manager",
                recipient="shopper@example.com",
                subject="You were added",
                body="Sign in to help manage the shop.",
            )
        )
        db.commit()
    with caplog.at_level(logging.WARNING, logger="marketday.email"):
        assert email_worker.deliver_one() is True
        assert "email delivery retrying" in caplog.text and "attempt=1" in caplog.text
        with client.test_session_factory() as db:
            row = db.scalar(select(EmailOutbox))
            row.attempts, row.next_attempt_at = email_worker.MAX_ATTEMPTS - 1, datetime.now(timezone.utc) - timedelta(hours=1)
            db.commit()
        assert email_worker.deliver_one() is True
    with client.test_session_factory() as db:
        assert db.scalar(select(EmailOutbox.status)) == "failed"
    gave_up = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(gave_up) == 1 and "gave up" in gave_up[0].getMessage()
    assert "event=team:1:<email>:manager" in caplog.text
    assert "shopper@example.com" not in caplog.text


def test_worker_purge_drops_old_events_and_stale_throttle_rows_but_keeps_recent_ones(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    assert client.post(f"/stores/{shop['slug']}/events", json={"session_id": "session-0001", "event_type": "store_view"}).status_code == 204
    order = client.post(
        f"/stores/{shop['slug']}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "buyer@example.com",
            "buyer_phone": "555-0100",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": item["id"], "quantity": 1}],
        },
    ).json()
    started = client.post(
        f"/stores/{shop['slug']}/conversations",
        json={"order_number": order["order_number"], "email": "buyer@example.com", "phone": "555-0100", "message": "When does it ship?"},
    )
    assert started.status_code == 201, started.text
    now = datetime.now(timezone.utc)
    fresh = now - timedelta(minutes=5)
    with client.test_session_factory() as db:
        store_id = db.scalar(select(Store.id).where(Store.slug == shop["slug"]))
        db.add_all(
            [
                StorefrontEvent(
                    store_id=store_id, session_id="old-tab", event_type="store_view", created_at=now - email_worker.EVENT_RETENTION - timedelta(days=1)
                ),
                StorefrontEvent(
                    store_id=store_id, session_id="old-tab", event_type="store_view", created_at=now - email_worker.EVENT_RETENTION + timedelta(days=1)
                ),
                AuthAttempt(key_hash="a" * 64, attempted_at=now - timedelta(days=2)),
                AuthAttempt(key_hash="b" * 64, attempted_at=fresh),
                OrderLookupAttempt(store_id=store_id, client_hash="c" * 64, attempted_at=now - timedelta(days=2)),
                OrderLookupAttempt(store_id=store_id, client_hash="d" * 64, attempted_at=fresh),
                CallSignal(
                    conversation_id=started.json()["conversation_id"], call_id="call-old", sender="customer", payload="{}", created_at=now - timedelta(hours=3)
                ),
                CallSignal(conversation_id=started.json()["conversation_id"], call_id="call-new", sender="customer", payload="{}", created_at=fresh),
            ]
        )
        db.commit()
    analytics = f"/stores/{shop['slug']}/analytics"
    window = {"start_date": (now - email_worker.EVENT_RETENTION).date().isoformat()}
    inside_window = client.get(analytics, headers=owner, params=window).json()["funnel"]
    assert inside_window["store_views"] == 2  # the live view plus the 179-day-old one; the 181-day-old one is already outside
    assert client.get(analytics, headers=owner).json()["funnel"]["store_views"] == 3

    with client.test_session_factory() as db:
        purged = {table: n for table, n in email_worker.purge_stale_rows(db, now).items() if n}  # token and outbox purges: test_retention.py
        assert purged == {"storefront_events": 1, "auth_attempts": 1, "order_lookup_attempts": 1, "call_signals": 1}
        # Registering the owner and tracking the order write their own fresh throttle rows, so check membership, not the whole table.
        assert "b" * 64 in set(db.scalars(select(AuthAttempt.key_hash)).all()) and "a" * 64 not in set(db.scalars(select(AuthAttempt.key_hash)).all())
        assert "d" * 64 in set(db.scalars(select(OrderLookupAttempt.client_hash)).all()) and "c" * 64 not in set(
            db.scalars(select(OrderLookupAttempt.client_hash)).all()
        )
        assert db.scalars(select(CallSignal.call_id)).all() == ["call-new"]
        assert not any(email_worker.purge_stale_rows(db, now).values())
    # Only rows older than the reporting window went, so the last 180 days of funnel counts are untouched.
    assert client.get(analytics, headers=owner, params=window).json()["funnel"] == inside_window
    assert client.get(analytics, headers=owner).json()["funnel"]["store_views"] == 2


STRUCTURED = {"country": " pk ", "region": "Sindh", "city": "Karachi", "postal_code": "75500"}
ADDRESS_PARTS = ("country", "region", "city", "postal_code")
RECEIPT_KEYS = {
    "order_number",
    "status",
    "subtotal",
    "shipping",
    "tax",
    "discount",
    "total",
    "currency",
    "payment_method",
    "payment_status",
    "advance_due",
    "advance_instructions",
    "message",
}


def merchant_order(client, owner, slug, order_number):
    return next(o for o in client.get(f"/stores/{slug}/orders", headers=owner).json()["items"] if o["order_number"] == order_number)


def test_checkout_stores_structured_address_and_merchant_list_returns_it(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    order = checkout(client, shop["slug"], item["id"], **STRUCTURED)
    listed = merchant_order(client, owner, shop["slug"], order["order_number"])
    assert {f: listed[f] for f in ADDRESS_PARTS} == {"country": "PK", "region": "Sindh", "city": "Karachi", "postal_code": "75500"}
    assert listed["address"] == "9 Main Street"


def test_checkout_without_structured_address_is_unchanged(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    order = checkout(client, shop["slug"], item["id"])
    assert set(order) == RECEIPT_KEYS
    listed = merchant_order(client, owner, shop["slug"], order["order_number"])
    assert {f: listed[f] for f in ADDRESS_PARTS} == dict.fromkeys(ADDRESS_PARTS)
    assert listed["address"] == "9 Main Street"
    # The storefront form posts "" for untouched optional inputs; those store nothing.
    blank = checkout(client, shop["slug"], item["id"], **dict.fromkeys(ADDRESS_PARTS, "  "))
    assert set(blank) == RECEIPT_KEYS
    listed = merchant_order(client, owner, shop["slug"], blank["order_number"])
    assert {f: listed[f] for f in ADDRESS_PARTS} == dict.fromkeys(ADDRESS_PARTS)


def test_checkout_rejects_bad_country_and_postal_code(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    base = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    url = f"/stores/{shop['slug']}/orders"
    for country in ("Pakistan", "P1", "PKR", "ß"):  # "ß" would upper-case to a valid-looking "SS"
        assert client.post(url, json={**base, "country": country}).status_code == 422, country
    for postal_code in ("=1+2", "ﬁ1"):
        assert client.post(url, json={**base, "postal_code": postal_code}).status_code == 422, postal_code
    assert client.post(url, json={k: v for k, v in base.items() if k != "delivery_address"} | STRUCTURED).status_code == 422
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(Order)) == 0


def test_orders_csv_export_includes_structured_address(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    with_parts = checkout(client, shop["slug"], item["id"], **STRUCTURED)["order_number"]
    without = checkout(client, shop["slug"], item["id"])["order_number"]
    header, *rows = list(csv.reader(io.StringIO(client.get(f"/stores/{shop['slug']}/exports/orders.csv", headers=owner).text.lstrip("﻿"))))
    start = header.index("delivery_address") + 1
    assert header[start : start + 4] == list(ADDRESS_PARTS)
    by_number = {row[0]: row for row in rows}
    assert by_number[with_parts][start : start + 4] == ["PK", "Sindh", "Karachi", "75500"]
    assert by_number[without][start : start + 4] == ["", "", "", ""]


def test_order_tracking_and_buyer_history_still_omit_address(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    number = checkout(client, shop["slug"], item["id"], **STRUCTURED)["order_number"]
    tracked = client.get(f"/stores/{shop['slug']}/orders/track", params={"order_number": number, "email": "buyer@example.com", "phone": "+923000000001"})
    assert tracked.status_code == 200, tracked.text
    assert not {"delivery_address", *ADDRESS_PARTS} & set(tracked.json())
    assert client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "buyer@example.com"}).status_code == 202
    history = client.post(f"/stores/{shop['slug']}/order-history", json={"token": history_token(client, "buyer@example.com")})
    assert history.status_code == 200, history.text
    assert not {"delivery_address", *ADDRESS_PARTS} & set(history.json()["orders"][0])


def test_checkout_address_parts_reject_wrong_type_and_over_length(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])  # default inventory is 4: two 201s below plus two rejected 422s
    base = {
        "buyer_name": "Buyer Name",
        "buyer_email": "buyer@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "items": [{"product_id": item["id"], "quantity": 1}],
    }
    url = f"/stores/{shop['slug']}/orders"
    assert client.post(url, json={**base, "country": 92}).status_code == 422  # a number must not be coerced or crash the handler
    assert client.post(url, json={**base, "region": ["Sindh"]}).status_code == 422
    assert client.post(url, json={**base, "region": "A" * 100}).status_code == 201
    assert client.post(url, json={**base, "region": "A" * 101}).status_code == 422
    assert client.post(url, json={**base, "postal_code": "A" * 20}).status_code == 201
    assert client.post(url, json={**base, "postal_code": "A" * 21}).status_code == 422


def test_checkout_address_parts_normalise_whitespace_case_and_control_chars(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    order = checkout(client, shop["slug"], item["id"], postal_code=" sw1a  1aa ", city="\x07Lahore\x07")
    listed = merchant_order(client, owner, shop["slug"], order["order_number"])
    assert listed["postal_code"] == "SW1A 1AA"  # lower-cased, internal double space collapsed, upper-cased
    assert listed["city"] == "Lahore"  # leading/trailing control characters dropped
    order = checkout(client, shop["slug"], item["id"], city="New\tYork", postal_code="75\n500")
    listed = merchant_order(client, owner, shop["slug"], order["order_number"])
    assert (listed["city"], listed["postal_code"]) == ("New York", "75 500")  # whitespace controls separate words


def test_orders_csv_export_neutralises_injection_in_address_parts(client):
    """region/city carry no character pattern (unlike postal_code), so csv_text must defang them itself."""
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    number = checkout(client, shop["slug"], item["id"], region="-1+cmd", city="+SUM(1,1)")["order_number"]
    header, *rows = list(csv.reader(io.StringIO(client.get(f"/stores/{shop['slug']}/exports/orders.csv", headers=owner).text.lstrip("﻿"))))
    start = header.index("delivery_address") + 1
    row = next(r for r in rows if r[0] == number)
    assert row[start + 1] == "'-1+cmd"
    assert row[start + 2] == "'+SUM(1,1)"


RTO = ("confirmed", "packed", "shipped", "returned_to_origin")


def test_rto_only_from_shipped(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=10)
    for statuses in (("confirmed",), ("confirmed", "packed"), ("confirmed", "packed", "shipped", "completed"), ("cancelled",)):
        number, _ = completed_order(client, owner, slug, item, statuses=statuses)
        assert client.patch(f"/stores/{slug}/orders/{number}?status=returned_to_origin", headers=owner).status_code == 409
    number, _ = completed_order(client, owner, slug, item, statuses=RTO)
    assert client.patch(f"/stores/{slug}/orders/{number}?status=completed", headers=owner).status_code == 409


def test_rto_restocks_once_with_rto_ledger_reason(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=10)
    number, _ = completed_order(client, owner, slug, item, statuses=("confirmed", "packed", "shipped"))
    with client.test_session_factory() as db:
        assert db.get(Product, item["id"]).inventory == 9
    path = f"/stores/{slug}/orders/{number}?status=returned_to_origin"
    assert client.patch(path, headers=owner).json()["status"] == "returned_to_origin"
    assert client.patch(path, headers=owner).status_code == 200  # repeat is a no-op, not a second restock
    with client.test_session_factory() as db:
        assert db.get(Product, item["id"]).inventory == 10
    rto_rows = [row for row in inventory_log(client, owner, slug, item["id"]) if row["reason"] == "rto"]
    assert len(rto_rows) == 1 and rto_rows[0]["change"] == 1


def test_only_owner_and_manager_can_mark_rto(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=10)
    fulfillment = team_member(client, owner, slug, "packer@example.com", "fulfillment")
    support = team_member(client, owner, slug, "support@example.com", "support")
    manager = team_member(client, owner, slug, "manager@example.com", "manager")
    number, _ = completed_order(client, owner, slug, item, statuses=("confirmed", "packed"))
    path = f"/stores/{slug}/orders/{number}"
    assert client.patch(f"{path}?status=shipped", headers=fulfillment).status_code == 200
    for staffer in (fulfillment, support):
        assert client.patch(f"{path}?status=returned_to_origin", headers=staffer).status_code == 403
    with client.test_session_factory() as db:
        assert db.scalar(select(Order.status).where(Order.order_number == number)) == "shipped"
        assert db.get(Product, item["id"]).inventory == 9

    def status_changes():
        return [row["action"] for row in client.get(f"/stores/{slug}/audit-logs", headers=owner).json()].count("order.status_changed")

    before = status_changes()
    assert client.patch(f"{path}?status=returned_to_origin", headers=manager).status_code == 200
    assert status_changes() == before + 1  # the RTO move itself is audited
    other, _ = completed_order(client, owner, slug, item, statuses=("confirmed", "packed", "shipped"))
    assert client.patch(f"/stores/{slug}/orders/{other}?status=completed", headers=fulfillment).status_code == 200


def test_rto_payment_status_mirrors_cancel_and_sends_no_buyer_email(client):
    owner, slug, path = advance_order(client)
    number = path.rsplit("/", 1)[1]
    assert client.patch(f"{path}?payment_status=partially_paid", headers=owner).status_code == 200
    for status in RTO:
        assert client.patch(f"{path}?status={status}", headers=owner).status_code == 200
    assert client.patch(path, headers=owner, params={"status": "returned_to_origin"}).json()["payment_status"] == "partially_paid"
    item_id = client.get(f"/stores/{slug}/catalog").json()["items"][0]["id"]
    cod = checkout(client, slug, item_id)["order_number"]
    for status in RTO:
        result = client.patch(f"/stores/{slug}/orders/{cod}?status={status}", headers=owner)
        assert result.status_code == 200
    assert result.json()["payment_status"] == "cancelled"  # same as a cancel: an unpaid COD parcel owes nothing
    assert "order.payment_updated:pending->cancelled" in [row["action"] for row in client.get(f"/stores/{slug}/audit-logs", headers=owner).json()]
    with client.test_session_factory() as db:
        for n in (number, cod):
            assert db.scalar(select(EmailOutbox).where(EmailOutbox.event_key == f"order:{n}:status:returned_to_origin")) is None
            assert (
                db.scalar(
                    select(Notification).where(
                        Notification.body == "Parcel returned by the courier; stock put back.", Notification.title == f"Order #{n} updated"
                    )
                )
                is not None
            )


def test_analytics_excludes_rto_and_reports_rate(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    empty = client.get(f"/stores/{slug}/analytics", headers=owner).json()
    assert (empty["returned_to_origin_count"], empty["returned_to_origin_rate"]) == (0, 0)
    item = product(client, owner, slug, inventory=10)
    completed_order(client, owner, slug, item)
    completed_order(client, owner, slug, item, statuses=RTO)
    data = client.get(f"/stores/{slug}/analytics", headers=owner).json()
    assert data["gross_sales"] == 25.0 and data["completed_order_count"] == 1
    assert data["returned_to_origin_count"] == 1 and data["returned_to_origin_rate"] == 0.5
    assert [p["units_sold"] for p in data["top_products"]] == [1]


def test_return_request_rejected_for_rto_order(client, returns_on):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug)
    set_commerce(client, owner, slug, return_window_days=30)
    number, buyer = completed_order(client, owner, slug, item, statuses=RTO)
    refused = request_return(client, slug, number, buyer)
    assert refused.status_code == 409 and refused.json()["detail"].startswith("Returns open once the order is completed")
    tracked = track(client, slug, number, buyer)
    assert tracked["status"] == "returned_to_origin" and tracked["returns_open"] is False
    assert review(client, slug, number, buyer, item["id"]).status_code == 409


def test_orders_csv_includes_rto_status(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    number, _ = completed_order(client, owner, slug, product(client, owner, slug), statuses=RTO)
    header, *rows = list(csv.reader(io.StringIO(client.get(f"/stores/{slug}/exports/orders.csv", headers=owner).text.lstrip("﻿"))))
    assert next(r for r in rows if r[0] == number)[header.index("status")] == "returned_to_origin"


def test_rto_order_cannot_be_marked_paid(client):
    # The refused parcel earned nothing, same as cancelled: no payment transition should reopen it.
    owner, slug, path = advance_order(client)
    assert client.patch(f"{path}?payment_status=partially_paid", headers=owner).status_code == 200
    for status in RTO:
        assert client.patch(f"{path}?status={status}", headers=owner).status_code == 200
    result = client.patch(f"{path}?payment_status=paid", headers=owner)
    assert result.status_code == 409
    number = path.rsplit("/", 1)[1]
    with client.test_session_factory() as db:
        assert db.scalar(select(Order.payment_status).where(Order.order_number == number)) == "partially_paid"


def test_rto_restocks_the_selected_variant(client):
    owner = merchant(client)
    shop = store(client, owner)
    created = client.post(
        f"/stores/{shop['slug']}/products",
        headers=owner,
        json={
            "name": "Cotton shirt",
            "price": "25.00",
            "inventory": 0,
            "variants": [{"name": "Small", "inventory": 3}],
        },
    ).json()
    small = created["variants"][0]
    number = buy(client, shop["slug"], created["id"], 2, 1, variant_id=small["id"])
    for status in ("confirmed", "packed", "shipped", "returned_to_origin"):
        assert client.patch(f"/stores/{shop['slug']}/orders/{number}?status={status}", headers=owner).status_code == 200
    log = inventory_log(client, owner, shop["slug"], created["id"])
    rto_row = next(row for row in log if row["reason"] == "rto")
    assert rto_row["variant_id"] == small["id"]
    assert rto_row["change"] == 2
    assert rto_row["quantity"] == 3
    assert rto_row["order_number"] == number


def test_combining_rto_status_with_payment_change_is_denied_and_leaves_order_unchanged(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=10)
    fulfillment = team_member(client, owner, slug, "packer@example.com", "fulfillment")
    number, _ = completed_order(client, owner, slug, item, statuses=("confirmed", "packed", "shipped"))
    result = client.patch(f"/stores/{slug}/orders/{number}?status=returned_to_origin&payment_status=paid", headers=fulfillment)
    assert result.status_code == 404  # owner_store requires record_payments once payment_status is set, before the RTO-role check runs
    with client.test_session_factory() as db:
        assert db.scalar(select(Order.status).where(Order.order_number == number)) == "shipped"
        assert db.scalar(select(Order.payment_status).where(Order.order_number == number)) == "pending"
        assert db.get(Product, item["id"]).inventory == 9


def test_analytics_date_filter_excludes_rto_outside_window(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=10)
    completed_order(client, owner, slug, item, statuses=RTO)
    future = client.get(f"/stores/{slug}/analytics", headers=owner, params={"start_date": "2099-01-01", "end_date": "2099-01-02"}).json()
    assert (future["returned_to_origin_count"], future["returned_to_origin_rate"]) == (0, 0)
    data = client.get(f"/stores/{slug}/analytics", headers=owner).json()
    assert data["returned_to_origin_count"] == 1


def test_buyer_self_cancel_rejected_for_rto_order(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug, inventory=10)
    number, buyer = completed_order(client, owner, slug, item, statuses=RTO)
    result = client.post(f"/stores/{slug}/orders/{number}/cancel", json={"email": buyer["buyer_email"], "phone": buyer["buyer_phone"]})
    assert result.status_code == 409
    with client.test_session_factory() as db:
        assert db.scalar(select(Order.status).where(Order.order_number == number)) == "returned_to_origin"


def test_request_completion_is_logged_with_route_template_and_no_query_string(client, caplog):
    with caplog.at_level(logging.INFO, logger="marketday"):
        response = client.get("/health?email=buyer@example.com")
    assert response.status_code == 200
    assert "request method=GET route=/health status=200" in caplog.text
    assert f"request_id={response.headers['X-Request-Id']}" in caplog.text
    assert "buyer@example.com" not in caplog.text


def test_orders_csv_export_streams_every_order_once_in_order(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with client.test_session_factory() as db:
        for n in range(23):
            # Three orders share each timestamp, so a page boundary falls between equal created_at values.
            db.add(
                Order(
                    store_id=shop["id"],
                    order_number=f"ORD-{n:03}",
                    idempotency_key=f"key-{n}",
                    buyer_name="Zoë",
                    buyer_email="b@example.com",
                    buyer_phone="555",
                    delivery_address="1 Road",
                    currency="USD",
                    subtotal=10,
                    shipping=0,
                    tax=0,
                    total=10,
                    created_at=base + timedelta(minutes=n // 3),
                    items=[OrderItem(product_name=f"Item {n}", unit_price=5, quantity=1), OrderItem(product_name="Extra", unit_price=5, quantity=1)],
                )
            )
            db.flush()
        db.commit()
    url = f"/stores/{shop['slug']}/exports/orders.csv"
    whole = client.get(url, headers=owner)
    chunks = []
    monkeypatch.setattr("routers.orders.ORDER_EXPORT_CHUNK", 5)
    real = api_main.csv_text
    monkeypatch.setattr(api_main, "csv_text", lambda rows: chunks.append(len(rows)) or real(rows))
    chunked = client.get(url, headers=owner)
    assert chunked.content == whole.content and whole.content.startswith(b"\xef\xbb\xbforder_number,")
    assert chunks == [6, 5, 5, 5, 3]
    rows = list(csv.DictReader(io.StringIO(chunked.text.lstrip("\ufeff"))))
    assert [row["order_number"] for row in rows] == [f"ORD-{n:03}" for n in reversed(range(23))]
    assert rows[0]["items"] == "Item 22 x1; Extra x1" and rows[0]["buyer_name"] == "Zoë"
    # An exact multiple of the chunk size must not add a blank or repeated chunk of rows.
    monkeypatch.setattr("routers.orders.ORDER_EXPORT_CHUNK", 23)
    assert client.get(url, headers=owner).content == whole.content
    with client.test_session_factory() as db:
        assert set(db.scalars(select(AuditLog.resource_id).where(AuditLog.action == "data.exported"))) == {"23"}


def test_orders_csv_export_of_an_empty_shop_is_just_the_header(client):
    owner = merchant(client)
    shop = store(client, owner)
    lines = client.get(f"/stores/{shop['slug']}/exports/orders.csv", headers=owner).text.splitlines()
    assert len(lines) == 1 and lines[0].startswith("\ufefforder_number,")
