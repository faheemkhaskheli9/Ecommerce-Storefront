"""Buyer accounts (#37): sign-in, order claiming, saved addresses and cross-tenant denial."""

from datetime import timedelta

from models import Customer, CustomerAddress, CustomerToken, EmailOutbox
from sqlalchemy import select

from conftest import merchant, product, store

PASSWORD = "correct-horse-30"


def signed_up(client, slug, email="buyer@example.com", password=PASSWORD, name="Buyer Name"):
    result = client.post(f"/stores/{slug}/customers/register", json={"email": email, "password": password, "name": name})
    assert result.status_code == 201, result.text
    return result.json()


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def emailed_token(client, email, prefix, marker):
    with client.test_session_factory() as db:
        message = db.scalar(
            select(EmailOutbox).where(EmailOutbox.recipient == email, EmailOutbox.event_key.like(f"{prefix}:%")).order_by(EmailOutbox.id.desc())
        )
        assert message is not None, f"no {prefix} email for {email}"
        return message.body.split(f"{marker}=", 1)[1].split()[0]


def confirm_email(client, slug, email="buyer@example.com"):
    token = emailed_token(client, email, "customer-verify", "customer_verify")
    result = client.post(f"/stores/{slug}/customers/email-verification/confirm", json={"token": token})
    assert result.status_code == 200, result.text
    return result.json()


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


def shop_with_product(client, owner_email="owner@example.com", slug="sunday-goods"):
    owner = merchant(client, owner_email)
    shop = store(client, owner, "Sunday Goods", slug)
    return owner, shop, product(client, owner, shop["slug"], price="10.00", inventory=20)


def test_register_then_sign_in_and_out(client):
    _, shop, _ = shop_with_product(client)
    created = signed_up(client, shop["slug"])
    assert created["customer"]["email_verified"] is False
    assert created["customer"]["name"] == "Buyer Name"
    assert client.get(f"/stores/{shop['slug']}/customers/me", headers=auth(created["token"])).json()["email"] == "buyer@example.com"

    # A second account on the same email at the same shop is refused; another shop is fine.
    assert client.post(f"/stores/{shop['slug']}/customers/register", json={"email": "buyer@example.com", "password": PASSWORD}).status_code == 409
    rival = merchant(client, "rival@example.com")
    other = store(client, rival, "Other Goods", "other-goods")
    assert client.post(f"/stores/{other['slug']}/customers/register", json={"email": "buyer@example.com", "password": PASSWORD}).status_code == 201

    assert client.post(f"/stores/{shop['slug']}/customers/login", json={"email": "buyer@example.com", "password": "wrong-password-1"}).status_code == 401
    signed_in = client.post(f"/stores/{shop['slug']}/customers/login", json={"email": " Buyer@Example.com ", "password": PASSWORD})
    assert signed_in.status_code == 200, signed_in.text
    assert signed_in.headers["cache-control"] == "no-store"
    token = signed_in.json()["token"]

    assert client.post(f"/stores/{shop['slug']}/customers/logout", headers=auth(token)).status_code == 204
    assert client.get(f"/stores/{shop['slug']}/customers/me", headers=auth(token)).status_code == 401
    assert client.get(f"/stores/{shop['slug']}/customers/me").status_code == 401


def test_guest_checkout_still_works_without_an_account(client):
    _, shop, item = shop_with_product(client)
    assert order_as(client, shop["slug"], item["id"], "guest@example.com")
    # The emailed history link keeps working for buyers who never register.
    assert client.post(f"/stores/{shop['slug']}/order-history/request", json={"email": "guest@example.com"}).status_code == 202


def test_orders_are_claimed_only_after_email_confirmation(client):
    _, shop, item = shop_with_product(client)
    order_number = order_as(client, shop["slug"], item["id"], "buyer@example.com", 2)
    token = signed_up(client, shop["slug"])["token"]

    # Unverified: the account proves nothing about the address, so the guest order stays hidden.
    unverified = client.get(f"/stores/{shop['slug']}/customers/orders", headers=auth(token))
    assert unverified.status_code == 403

    confirmed = confirm_email(client, shop["slug"])
    assert confirmed["customer"]["email_verified"] is True and confirmed["claimed_orders"] == 1
    orders = client.get(f"/stores/{shop['slug']}/customers/orders", headers=auth(token))
    assert orders.status_code == 200, orders.text
    assert [o["order_number"] for o in orders.json()["orders"]] == [order_number]
    assert orders.json()["orders"][0]["total"] == 20.0
    # Buyer PII is never echoed back, matching the emailed history link.
    assert not {"buyer_email", "buyer_name", "buyer_phone", "delivery_address"} & set(orders.json()["orders"][0])

    # The confirmation link is single use.
    stale = emailed_token(client, "buyer@example.com", "customer-verify", "customer_verify")
    assert client.post(f"/stores/{shop['slug']}/customers/email-verification/confirm", json={"token": stale}).status_code == 400


def test_confirmation_link_from_another_shop_is_rejected(client):
    _, shop, _ = shop_with_product(client)
    rival = merchant(client, "rival@example.com")
    other = store(client, rival, "Other Goods", "other-goods")
    signed_up(client, shop["slug"])
    token = emailed_token(client, "buyer@example.com", "customer-verify", "customer_verify")
    assert client.post(f"/stores/{other['slug']}/customers/email-verification/confirm", json={"token": token}).status_code == 400
    assert client.post(f"/stores/{shop['slug']}/customers/email-verification/confirm", json={"token": token}).status_code == 200


def test_account_never_reads_another_stores_orders(client):
    _, shop, item = shop_with_product(client)
    rival = merchant(client, "rival@example.com")
    other = store(client, rival, "Other Goods", "other-goods")
    other_item = product(client, rival, other["slug"], price="10.00", inventory=20)
    mine = order_as(client, shop["slug"], item["id"], "buyer@example.com")
    order_as(client, other["slug"], other_item["id"], "buyer@example.com")  # same email, different shop

    token = signed_up(client, shop["slug"])["token"]
    confirm_email(client, shop["slug"])
    assert [o["order_number"] for o in client.get(f"/stores/{shop['slug']}/customers/orders", headers=auth(token)).json()["orders"]] == [mine]
    # The session token is meaningless at the other shop, even though the email matches an order there.
    assert client.get(f"/stores/{other['slug']}/customers/orders", headers=auth(token)).status_code == 401
    assert client.get(f"/stores/{other['slug']}/customers/addresses", headers=auth(token)).status_code == 401


def test_password_reset_revokes_sessions_and_confirms_the_email(client):
    _, shop, _ = shop_with_product(client)
    token = signed_up(client, shop["slug"])["token"]
    assert client.get(f"/stores/{shop['slug']}/customers/me", headers=auth(token)).status_code == 200

    # Unknown emails get the same answer, so the endpoint cannot enumerate a shop's buyers.
    known = client.post(f"/stores/{shop['slug']}/customers/password-reset/request", json={"email": "buyer@example.com"})
    unknown = client.post(f"/stores/{shop['slug']}/customers/password-reset/request", json={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 202 and known.json() == unknown.json()
    with client.test_session_factory() as db:
        assert db.scalar(select(EmailOutbox).where(EmailOutbox.recipient == "nobody@example.com")) is None

    reset = emailed_token(client, "buyer@example.com", "customer-reset", "customer_reset")
    assert client.post(f"/stores/{shop['slug']}/customers/password-reset/confirm", json={"token": reset, "new_password": "brand-new-pass-9"}).status_code == 204
    assert client.get(f"/stores/{shop['slug']}/customers/me", headers=auth(token)).status_code == 401  # old session revoked
    assert client.post(f"/stores/{shop['slug']}/customers/password-reset/confirm", json={"token": reset, "new_password": "another-pass-77"}).status_code == 400
    assert client.post(f"/stores/{shop['slug']}/customers/login", json={"email": "buyer@example.com", "password": PASSWORD}).status_code == 401
    fresh = client.post(f"/stores/{shop['slug']}/customers/login", json={"email": "buyer@example.com", "password": "brand-new-pass-9"})
    assert fresh.status_code == 200
    # The link proved control of the address, so the account is verified without a second email.
    assert fresh.json()["customer"]["email_verified"] is True


def test_expired_session_token_is_rejected(client):
    _, shop, _ = shop_with_product(client)
    token = signed_up(client, shop["slug"])["token"]
    with client.test_session_factory() as db:
        session = db.scalars(select(CustomerToken).where(CustomerToken.purpose == "session")).one()
        session.expires_at = session.expires_at - timedelta(days=31)
        db.commit()
    assert client.get(f"/stores/{shop['slug']}/customers/me", headers=auth(token)).status_code == 401


def test_saved_addresses_keep_exactly_one_default(client):
    _, shop, _ = shop_with_product(client)
    headers = auth(signed_up(client, shop["slug"])["token"])
    base = {"recipient_name": "Buyer Name", "phone": "+92 300 1234567", "address": "9 Main Street"}

    first = client.post(f"/stores/{shop['slug']}/customers/addresses", headers=headers, json={**base, "label": "Home"})
    assert first.status_code == 201, first.text
    assert first.json()["is_default"] is True  # the first address is the default by definition
    assert first.json()["phone"] == "+923001234567"

    second = client.post(f"/stores/{shop['slug']}/customers/addresses", headers=headers, json={**base, "label": "Work", "address": "12 Market Road"})
    assert second.status_code == 201 and second.json()["is_default"] is False

    third = client.post(
        f"/stores/{shop['slug']}/customers/addresses", headers=headers, json={**base, "label": "Mum", "address": "3 Garden Lane", "is_default": True}
    )
    assert third.status_code == 201 and third.json()["is_default"] is True
    listed = client.get(f"/stores/{shop['slug']}/customers/addresses", headers=headers).json()["addresses"]
    assert [a["is_default"] for a in listed] == [False, False, True]

    updated = client.put(
        f"/stores/{shop['slug']}/customers/addresses/{second.json()['id']}",
        headers=headers,
        json={**base, "label": "Work", "address": "12 Market Road, unit 4", "is_default": True},
    )
    assert updated.status_code == 200 and updated.json()["address"] == "12 Market Road, unit 4"
    assert [a["is_default"] for a in client.get(f"/stores/{shop['slug']}/customers/addresses", headers=headers).json()["addresses"]] == [False, True, False]

    # Deleting the default promotes another one, so checkout always has something to prefill.
    assert client.delete(f"/stores/{shop['slug']}/customers/addresses/{second.json()['id']}", headers=headers).status_code == 204
    remaining = client.get(f"/stores/{shop['slug']}/customers/addresses", headers=headers).json()["addresses"]
    assert len(remaining) == 2 and [a["is_default"] for a in remaining] == [True, False]

    assert client.post(f"/stores/{shop['slug']}/customers/addresses", headers=headers, json={**base, "phone": "12"}).status_code == 422


def test_addresses_are_private_to_their_owner(client):
    _, shop, _ = shop_with_product(client)
    mine = auth(signed_up(client, shop["slug"])["token"])
    theirs = auth(signed_up(client, shop["slug"], "someone@example.com")["token"])
    base = {"recipient_name": "Buyer Name", "phone": "+923001234567", "address": "9 Main Street"}
    address_id = client.post(f"/stores/{shop['slug']}/customers/addresses", headers=mine, json=base).json()["id"]

    assert client.get(f"/stores/{shop['slug']}/customers/addresses", headers=theirs).json()["addresses"] == []
    assert client.put(f"/stores/{shop['slug']}/customers/addresses/{address_id}", headers=theirs, json=base).status_code == 404
    assert client.delete(f"/stores/{shop['slug']}/customers/addresses/{address_id}", headers=theirs).status_code == 404
    assert client.get(f"/stores/{shop['slug']}/customers/addresses").status_code == 401


def test_deleting_a_store_removes_its_customers(client):
    """Tenant data must not outlive the tenant."""
    owner, shop, _ = shop_with_product(client)
    headers = auth(signed_up(client, shop["slug"])["token"])
    client.post(
        f"/stores/{shop['slug']}/customers/addresses",
        headers=headers,
        json={"recipient_name": "Buyer Name", "phone": "+923001234567", "address": "9 Main Street"},
    )
    with client.test_session_factory() as db:
        from models import Store as StoreModel

        db.delete(db.scalar(select(StoreModel).where(StoreModel.slug == shop["slug"])))
        db.commit()
        assert db.scalars(select(Customer)).all() == []
        assert db.scalars(select(CustomerAddress)).all() == []
        assert db.scalars(select(CustomerToken)).all() == []


def favorites_url(shop):
    return f"/stores/{shop['slug']}/customers/favorites"


def test_saved_products_merge_into_the_account_at_sign_in(client):
    """#41: the guest's browser list joins whatever the account already holds, and follows to the next device."""
    owner, shop, first = shop_with_product(client)
    second = product(client, owner, shop["slug"], name="Clay mug", price="12.00")
    buyer = signed_up(client, shop["slug"])
    headers = auth(buyer["token"])
    client.put(favorites_url(shop), headers=headers, json={"product_ids": [second["id"]]})

    # A second browser signs in with its own guest list.
    other = client.post(f"/stores/{shop['slug']}/customers/login", json={"email": "buyer@example.com", "password": PASSWORD})
    merged = client.put(favorites_url(shop), headers=auth(other.json()["token"]), json={"product_ids": [first["id"]], "merge": True})
    assert merged.status_code == 200, merged.text
    assert merged.json()["product_ids"] == sorted([first["id"], second["id"]])
    assert client.get(favorites_url(shop), headers=headers).json()["product_ids"] == sorted([first["id"], second["id"]])


def test_saving_without_merge_removes_what_the_browser_dropped(client):
    owner, shop, first = shop_with_product(client)
    second = product(client, owner, shop["slug"], name="Clay mug", price="12.00")
    headers = auth(signed_up(client, shop["slug"])["token"])
    client.put(favorites_url(shop), headers=headers, json={"product_ids": [first["id"], second["id"]]})
    assert client.put(favorites_url(shop), headers=headers, json={"product_ids": [second["id"]]}).json()["product_ids"] == [second["id"]]
    assert client.put(favorites_url(shop), headers=headers, json={"product_ids": []}).json()["product_ids"] == []


def test_saved_products_drop_when_unpublished_or_from_another_shop(client):
    owner, shop, saved = shop_with_product(client)
    _, rival, rival_product = shop_with_product(client, "rival@example.com", "rival-goods")
    headers = auth(signed_up(client, shop["slug"])["token"])

    kept = client.put(favorites_url(shop), headers=headers, json={"product_ids": [saved["id"], rival_product["id"], 999999]})
    assert kept.json()["product_ids"] == [saved["id"]], "another shop's products must never enter this account's list"

    unpublish = client.put(
        f"/stores/{shop['slug']}/products/{saved['id']}",
        headers=owner,
        json={"name": saved["name"], "price": saved["price"], "inventory": saved["inventory"], "published": False},
    )
    assert unpublish.status_code == 200, unpublish.text
    assert client.get(favorites_url(shop), headers=headers).json()["product_ids"] == []
    assert client.get(favorites_url(rival), headers=headers).status_code == 401


def test_deleting_a_product_clears_it_from_saved_lists(client):
    owner, shop, saved = shop_with_product(client)
    headers = auth(signed_up(client, shop["slug"])["token"])
    client.put(favorites_url(shop), headers=headers, json={"product_ids": [saved["id"]]})
    assert client.delete(f"/stores/{shop['slug']}/products/{saved['id']}", headers=owner).status_code == 204
    assert client.get(favorites_url(shop), headers=headers).json()["product_ids"] == []


def test_verification_email_stays_out_of_the_merchant_outbox(client):
    """A live sign-in link must not be readable from (or resendable out of) the shop's outbox."""
    owner, shop, _ = shop_with_product(client)
    signed_up(client, shop["slug"])
    client.post(f"/stores/{shop['slug']}/customers/password-reset/request", json={"email": "buyer@example.com"})
    with client.test_session_factory() as db:
        for prefix in ("customer-verify", "customer-reset"):
            message = db.scalar(select(EmailOutbox).where(EmailOutbox.event_key.like(f"{prefix}:%")))
            assert message is not None and message.store_id is None


def test_saved_address_structured_fields_round_trip(client):
    """#59: optional parts are normalised on save, listed back, and cleared by a PUT that omits them."""
    _, shop, _ = shop_with_product(client)
    headers = auth(signed_up(client, shop["slug"])["token"])
    url = f"/stores/{shop['slug']}/customers/addresses"
    base = {"recipient_name": "Buyer Name", "phone": "+923001234567", "address": "9 Main Street"}
    parts = {"country": " pk ", "region": "  Sindh ", "city": "Karachi", "postal_code": " 75 500 "}
    expected = {"country": "PK", "region": "Sindh", "city": "Karachi", "postal_code": "75 500"}

    created = client.post(url, headers=headers, json={**base, **parts})
    assert created.status_code == 201, created.text
    assert {f: created.json()[f] for f in expected} == expected
    listed = client.get(url, headers=headers).json()["addresses"][0]
    assert {f: listed[f] for f in expected} == expected

    updated = client.put(f"{url}/{created.json()['id']}", headers=headers, json={**base, **parts, "city": "Hyderabad"})
    assert updated.status_code == 200 and updated.json()["city"] == "Hyderabad"
    cleared = client.put(f"{url}/{created.json()['id']}", headers=headers, json=base)
    assert cleared.status_code == 200
    assert {f: cleared.json()[f] for f in expected} == dict.fromkeys(expected)

    assert client.post(url, headers=headers, json={**base, "country": "xx1"}).status_code == 422


def test_saved_address_parts_reject_wrong_type(client):
    """Parity with checkout: the shared AddressParts guard must reject a non-string value here too, not 500."""
    _, shop, _ = shop_with_product(client)
    headers = auth(signed_up(client, shop["slug"])["token"])
    base = {"recipient_name": "Buyer Name", "phone": "+923001234567", "address": "9 Main Street"}
    url = f"/stores/{shop['slug']}/customers/addresses"
    assert client.post(url, headers=headers, json={**base, "country": 92}).status_code == 422
    assert client.post(url, headers=headers, json={**base, "region": ["Sindh"]}).status_code == 422
