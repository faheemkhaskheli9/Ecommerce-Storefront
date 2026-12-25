"""Regressions found by an adversarial review of the API."""

import itertools
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import main as api_main
import media
from conftest import merchant, product, store, verify_email
from models import EmailOutbox, Message, OrderItem, Store
from test_api import checkout, sweep
from test_image_import import PNG, Handler, image_host  # noqa: F401
from test_platform_admin import admin, suspend  # noqa: F401


def start_chat(client, slug, order_number, text="Hello"):
    started = client.post(
        f"/stores/{slug}/conversations", json={"order_number": order_number, "email": "buyer@example.com", "phone": "+923000000001", "message": text}
    )
    assert started.status_code == 201, started.text
    data = started.json()
    return f"/stores/{slug}/conversations/{data['conversation_id']}", {"X-Conversation-Token": data["access_token"]}


@pytest.fixture
def shop(client):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    return owner, slug, product(client, owner, slug)


def test_signed_in_shopper_can_use_their_conversation(client, shop):
    owner, slug, item = shop
    path, token = start_chat(client, slug, checkout(client, slug, item["id"])["order_number"])
    session = client.post(f"/stores/{slug}/customers/register", json={"name": "Buyer Name", "email": "buyer@example.com", "password": "correct-horse-30"})
    assert session.status_code == 201, session.text
    both = {**token, "Authorization": f"Bearer {session.json()['token']}"}
    assert client.get(f"{path}/messages", headers=both).status_code == 200
    sent = client.post(f"{path}/messages", headers=both, json={"body": "Any news?"})
    assert sent.status_code == 201 and sent.json()["sender"] == "customer"
    # neither credential works on its own when it is not the right one
    assert client.get(f"{path}/messages", headers={"Authorization": both["Authorization"]}).status_code == 401
    assert client.get(f"{path}/messages", headers={"X-Conversation-Token": "wrong"}).status_code == 401


def test_suspended_store_has_no_chat_share_page_sitemap_or_reminders(client, admin, shop):  # noqa: F811
    owner, slug, item = shop
    path, token = start_chat(client, slug, checkout(client, slug, item["id"])["order_number"])
    share = f"/stores/{slug}/products/{item['id']}/share"
    assert client.get(share).status_code == 200 and slug in client.get("/sitemap.xml").text
    verify_email(client, owner)
    assert client.patch(f"/stores/{slug}/settings", headers=owner, json={"currency": "USD", "cart_reminders_enabled": True}).status_code == 200
    bag = {"consent": True, "items": [{"product_id": item["id"], "variant_id": None, "quantity": 1}]}
    assert client.post(f"/stores/{slug}/carts", json={**bag, "email": "first@example.com", "cart_token": "cart-token-0000000001"}).status_code < 300
    assert sweep(client, timedelta(hours=6)) == 1  # reminders do go out while the shop is open
    assert client.post(f"/stores/{slug}/carts", json={**bag, "email": "second@example.com", "cart_token": "cart-token-0000000002"}).status_code < 300
    assert suspend(client, admin, slug).status_code == 200
    assert client.get(f"{path}/messages", headers=token).status_code == 403
    assert client.get(share).status_code == 404
    assert slug not in client.get("/sitemap.xml").text
    assert sweep(client, timedelta(hours=6)) == 0


def test_team_member_can_be_invited_again(client, shop):
    owner, slug, _ = shop
    invite = {"email": "helper@example.com", "role": "support"}

    def mails():
        with client.test_session_factory() as db:
            return len(db.scalars(select(EmailOutbox.id).where(EmailOutbox.recipient == invite["email"])).all())

    first = client.post(f"/stores/{slug}/team", headers=owner, json=invite)
    assert first.status_code == 201 and mails() == 1
    assert client.post(f"/stores/{slug}/team", headers=owner, json=invite).status_code == 201
    assert mails() == 1  # nothing changed, so nothing is mailed
    assert client.delete(f"/stores/{slug}/team/{first.json()['id']}", headers=owner).status_code == 204
    assert client.post(f"/stores/{slug}/team", headers=owner, json=invite).status_code == 201
    assert mails() == 2


def test_failed_suspension_does_not_sign_the_account_out(client, admin, shop):  # noqa: F811
    owner, _, _ = shop
    path = f"/admin/accounts/{client.get('/auth/me', headers=owner).json()['id']}/suspension"
    body = {"suspended": True, "reason": "Fraud", "password": "wrong-password-1"}
    assert client.post(path, headers=admin, json=body).status_code == 403
    assert client.get("/auth/me", headers=owner).status_code == 200
    assert client.post(path, headers=admin, json={**body, "password": "correct-horse-30"}).status_code == 200
    assert client.get("/auth/me", headers=owner).status_code in (401, 403)


@pytest.mark.parametrize("url", ["http://[", "http://exa mple.com/a.png"])
def test_malformed_image_links_are_rejected_not_retried(url):
    with pytest.raises(media.ImageFetchError):
        media.fetch_image(url)


def test_image_links_with_non_ascii_paths_are_fetched(image_host, monkeypatch):  # noqa: F811
    monkeypatch.setitem(Handler.routes, "/caf%C3%A9%20lamp.png?v=%2F1", (200, {}, PNG))
    monkeypatch.setitem(Handler.routes, "/to-cafe", (302, {"Location": "/café lamp.png?v=%2F1".encode().decode("latin-1")}, b""))
    assert media.fetch_image(f"{image_host}/café lamp.png?v=%2F1") == (PNG, "image/png")
    assert media.fetch_image(f"{image_host}/to-cafe") == (PNG, "image/png")


def test_long_product_and_option_names_fit_the_order_line(client, shop):
    owner, slug, _ = shop
    created = client.post(
        f"/stores/{slug}/products", headers=owner, json={"name": "P" * 120, "price": "5.00", "variants": [{"name": "V" * 80, "inventory": 3}]}
    ).json()
    order = client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "buyer@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": created["id"], "variant_id": created["variants"][0]["id"], "quantity": 1}],
        },
    )
    assert order.status_code == 201, order.text
    with client.test_session_factory() as db:
        name = db.scalar(select(OrderItem.product_name).where(OrderItem.product_id == created["id"]))
    assert len(name) == 120 and name.endswith(" — " + "V" * 80)


def test_long_email_can_be_added_to_the_team(client, shop):
    owner, slug, _ = shop
    email = f"{'a' * 60}@{'b' * 60}.example.com"  # audit_logs.resource_id and email_outbox.event_key are shorter than an address may be
    assert client.post(f"/stores/{slug}/team", headers=owner, json={"email": email, "role": "fulfillment"}).status_code == 201


def test_option_skus_may_be_blank_or_swapped_but_not_shared(client, shop):
    owner, slug, _ = shop
    body = {"name": "Shirt", "price": "10.00", "variants": [{"name": "Small", "sku": ""}, {"name": " Large ", "sku": "  "}]}
    created = client.post(f"/stores/{slug}/products", headers=owner, json=body)
    assert created.status_code == 201, created.text
    assert [(v["name"], v["sku"]) for v in created.json()["variants"]] == [("Small", None), ("Large", None)]
    path = f"/stores/{slug}/products/{created.json()['id']}"

    def save(*variants):
        return client.put(path, headers=owner, json={**body, "variants": [{"name": name, "sku": sku} for name, sku in variants]})

    assert save(("Small", "A"), ("Large", "B")).status_code == 200
    swapped = save(("Small", "B"), ("Large", "A"))
    assert swapped.status_code == 200, swapped.text
    assert {v["name"]: v["sku"] for v in swapped.json()["variants"]} == {"Small": "B", "Large": "A"}
    assert save(("Small", "A")).status_code == 422  # Large was not sent, so it still holds SKU A


def test_domain_claims_reject_bad_bodies_and_keep_a_verified_domain(client, shop):
    owner, slug, _ = shop
    path = f"/stores/{slug}/domain"
    for content in ("not json", "[]", '{"domain": null}'):
        assert client.post(path, headers={**owner, "Content-Type": "application/json"}, content=content).status_code == 422
    rival = merchant(client, "rival@example.com")
    rival_slug = store(client, rival, "Rival shop", "rival")["slug"]
    claim = {"domain": "shop.example.com"}
    assert client.post(f"/stores/{rival_slug}/domain", headers=rival, json=claim).status_code == 200
    assert client.post(path, headers=owner, json=claim).status_code == 200  # an unproven claim does not block the owner
    with client.test_session_factory() as db:
        db.scalar(select(Store).where(Store.slug == slug)).domain_verification_token = None
        db.commit()
    assert client.post(path, headers=owner, json=claim).json()["verified"] is True
    assert client.get("/domains/resolve", params={"host": claim["domain"]}).json()["slug"] == slug
    assert client.post(f"/stores/{rival_slug}/domain", headers=rival, json=claim).status_code == 409


def test_login_limit_covers_the_whole_ipv6_network(client, shop, monkeypatch):
    addresses = itertools.count(1)
    monkeypatch.setattr(api_main, "client_ip", lambda request: f"2001:db8:1:2::{next(addresses):x}")
    codes = {client.post("/auth/login", json={"email": "owner@example.com", "password": "wrong-password-1"}).status_code for _ in range(12)}
    assert 429 in codes


def test_settings_update_leaves_omitted_fields_alone(client, shop):
    owner, slug, _ = shop
    path = f"/stores/{slug}/settings"
    full = {"currency": "USD", "shipping_fee": "4.00", "tax_rate": "7.50", "seo_title": "Title", "seo_description": "Words"}
    assert client.patch(path, headers=owner, json=full).status_code == 200
    kept = client.patch(path, headers=owner, json={"currency": "USD", "name": "New name"})
    assert kept.status_code == 200, kept.text
    assert kept.json()["seo_title"] == "Title" and float(kept.json()["shipping_fee"]) == 4 and float(kept.json()["tax_rate"]) == 7.5


def test_long_conversation_shows_the_newest_messages(client, shop):
    owner, slug, item = shop
    path, token = start_chat(client, slug, checkout(client, slug, item["id"])["order_number"])
    start = datetime.now(timezone.utc) + timedelta(seconds=1)
    with client.test_session_factory() as db:
        db.add_all(
            Message(conversation_id=int(path.rsplit("/", 1)[1]), sender="merchant", body=f"m{n}", created_at=start + timedelta(seconds=n)) for n in range(505)
        )
        db.commit()
    bodies = [row["body"] for row in client.get(f"{path}/messages", headers=token).json()]
    assert len(bodies) == 500 and bodies[0] == "m5" and bodies[-1] == "m504"


def test_customer_messages_notify_the_merchant_once_until_read(client, shop):
    owner, slug, item = shop
    path, token = start_chat(client, slug, checkout(client, slug, item["id"])["order_number"])

    def alerts():
        return [n for n in client.get(f"/stores/{slug}/notifications", headers=owner).json() if n["kind"] == "customer_message"]

    client.post(f"{path}/messages", headers=token, json={"body": "Still there?"})
    assert [n["title"] for n in alerts()] == ["New message"]
    client.get(f"{path}/messages", headers=owner)  # reading clears the burst
    client.post(f"{path}/messages", headers=owner, json={"body": "Yes"})
    assert len(alerts()) == 1  # the merchant is not told about their own reply
    client.post(f"{path}/messages", headers=token, json={"body": "Thanks"})
    assert len(alerts()) == 2


def test_csv_price_with_too_many_decimals_is_refused(client, shop):
    owner, slug, _ = shop
    response = client.post(f"/stores/{slug}/products/import.csv", headers={**owner, "Content-Type": "text/csv"}, content="name,price,inventory\nLamp,0.001,1\n")
    assert response.status_code == 422
