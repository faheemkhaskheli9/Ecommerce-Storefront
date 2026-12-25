"""v2 M1: shipping zones and methods, discount codes, COD risk counts."""

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import main as api_main
from conftest import TEST_DATABASE_URL, merchant, product, store, verify_email
from models import DiscountRedemption

BANK = "Bank: Example Bank, IBAN PK00EXMP0000000000000000"


def order(client, slug, product_id, quantity=1, email="buyer@example.com", phone="+923000000001", **extra):
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": email,
        "buyer_phone": phone,
        "delivery_address": "9 Main Street",
        "items": [{"product_id": product_id, "quantity": quantity}],
        **extra,
    }
    return client.post(f"/stores/{slug}/orders", json=payload)


def zone(client, headers, slug, name, rules, methods=None):
    methods = methods or [{"name": f"{name} courier", "fee": "100.00", "estimate": "2-3 days"}]
    response = client.post(f"/stores/{slug}/shipping/zones", headers=headers, json={"name": name, "rules": rules, "methods": methods})
    assert response.status_code == 201, response.text
    return response.json()


def code(client, headers, slug, **fields):
    response = client.post(f"/stores/{slug}/discounts", headers=headers, json={"kind": "percent", "value": "10", **fields})
    assert response.status_code == 201, response.text
    return response.json()


def shop_with_zones(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="1000.00", inventory=20)
    country = zone(client, owner, shop["slug"], "Pakistan", [{"country": "PK"}])
    sindh = zone(client, owner, shop["slug"], "Sindh", [{"country": "PK", "region": "Sindh"}])
    karachi = zone(
        client,
        owner,
        shop["slug"],
        "Karachi",
        [{"country": "pk", "region": "Sindh", "city": "Karachi"}],
        [{"name": "Same day", "fee": "150.00", "estimate": "Today"}, {"name": "Rider", "fee": "50.00", "free_over": "2000.00"}],
    )
    return owner, shop, item, {"PK": country, "Sindh": sindh, "Karachi": karachi}


def quote(client, slug, **address):
    response = client.post(f"/stores/{slug}/shipping/quote", json=address)
    assert response.status_code == 200, response.text
    return response.json()


def test_store_without_zones_keeps_the_flat_fee_and_quote_says_so(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"])
    client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json={"currency": "USD", "shipping_fee": "7.00"})
    assert quote(client, shop["slug"], country="PK") == {"configured": False, "zone": None, "methods": [], "flat_fee": 7.0}
    placed = order(client, shop["slug"], item["id"], shipping_method_id=999)  # ignored: nothing to choose from
    assert placed.status_code == 201 and placed.json()["shipping"] == 7 and "shipping_method" not in placed.json()


def test_most_specific_zone_wins_city_over_region_over_country(client):
    owner, shop, _, zones = shop_with_zones(client)
    slug = shop["slug"]
    assert quote(client, slug, country="PK", region="sindh", city="KARACHI")["zone"] == "Karachi"
    assert quote(client, slug, country="PK", region="Sindh", city="Hyderabad")["zone"] == "Sindh"
    assert quote(client, slug, country="PK", region="Punjab", city="Lahore")["zone"] == "Pakistan"
    assert quote(client, slug, country="PK")["zone"] == "Pakistan"
    nowhere = quote(client, slug, country="US", city="Karachi")
    assert nowhere["configured"] is True and nowhere["zone"] is None and nowhere["methods"] == []


def test_checkout_snapshots_the_method_and_refuses_unmatched_addresses(client):
    owner, shop, item, zones = shop_with_zones(client)
    slug, same_day = shop["slug"], zones["Karachi"]["methods"][0]
    karachi = {"country": "PK", "region": "Sindh", "city": "Karachi"}
    missing = order(client, slug, item["id"], **karachi)
    assert missing.status_code == 422 and missing.json()["detail"] == "Choose a delivery method"
    wrong_zone = order(client, slug, item["id"], country="PK", region="Punjab", city="Lahore", shipping_method_id=same_day["id"])
    assert wrong_zone.status_code == 422 and "isn't available for this address" in wrong_zone.json()["detail"]
    abroad = order(client, slug, item["id"], country="US", shipping_method_id=same_day["id"])
    assert abroad.status_code == 422 and "doesn't deliver to that address" in abroad.json()["detail"]
    placed = order(client, slug, item["id"], shipping_method_id=same_day["id"], **karachi)
    assert placed.status_code == 201, placed.text
    receipt = placed.json()
    assert receipt["shipping"] == 150 and receipt["total"] == 1150
    assert receipt["shipping_method"] == "Same day" and receipt["shipping_estimate"] == "Today"
    # Editing the zone afterwards never changes the placed order.
    edited = {"name": "Karachi metro", "rules": [karachi], "methods": [{"name": "Rider", "fee": "10.00"}]}
    assert client.put(f"/stores/{slug}/shipping/zones/{zones['Karachi']['id']}", headers=owner, json=edited).status_code == 200
    row = client.get(f"/stores/{slug}/orders", headers=owner).json()["items"][0]
    assert (row["shipping_zone"], row["shipping_method"]) == ("Karachi", "Same day")
    gone = order(client, slug, item["id"], shipping_method_id=same_day["id"], **karachi)
    assert gone.status_code == 422 and gone.json()["detail"] == "Choose a delivery method"


def test_free_over_threshold_waives_the_fee(client):
    _, shop, item, zones = shop_with_zones(client)
    rider = zones["Karachi"]["methods"][1]
    karachi = {"country": "PK", "region": "Sindh", "city": "Karachi"}
    methods = quote(client, shop["slug"], subtotal="2000.00", **karachi)["methods"]
    assert [m["fee_for_bag"] for m in methods] == [150, 0]
    assert order(client, shop["slug"], item["id"], 1, shipping_method_id=rider["id"], **karachi).json()["shipping"] == 50
    assert order(client, shop["slug"], item["id"], 2, shipping_method_id=rider["id"], **karachi).json()["shipping"] == 0


def test_overlapping_rules_in_two_zones_are_refused(client):
    owner, shop, _, zones = shop_with_zones(client)
    clash = client.post(
        f"/stores/{shop['slug']}/shipping/zones",
        headers=owner,
        json={"name": "Metro", "rules": [{"country": "PK", "region": "SINDH", "city": "karachi"}], "methods": [{"name": "Van"}]},
    )
    assert clash.status_code == 409 and 'The zone "Karachi" already covers' in clash.json()["detail"]
    # Re-saving a zone with its own rules is not a clash.
    same = {"name": "Sindh", "rules": [{"country": "PK", "region": "Sindh"}], "methods": [{"name": "Courier", "fee": "90"}]}
    assert client.put(f"/stores/{shop['slug']}/shipping/zones/{zones['Sindh']['id']}", headers=owner, json=same).status_code == 200


def test_pickup_needs_no_address_and_cod_blocked_methods_are_refused(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="10.00")
    online = zone(client, owner, shop["slug"], "Pakistan", [{"country": "PK"}], [{"name": "Express", "fee": "5", "cod_allowed": False}])
    pickup = client.put(
        f"/stores/{shop['slug']}/shipping/pickup", headers=owner, json={"name": "Pick up at the studio", "instructions": "Shop 4, Zamzama\nMon-Sat 11-7"}
    )
    assert pickup.status_code == 200 and pickup.json()["pickup"] is True
    methods = quote(client, shop["slug"])["methods"]  # no address: pickup is still offered
    assert [m["name"] for m in methods] == ["Pick up at the studio"]
    placed = order(client, shop["slug"], item["id"], delivery_address="", shipping_method_id=pickup.json()["id"])
    assert placed.status_code == 201, placed.text
    assert placed.json()["shipping"] == 0 and placed.json()["shipping_method"] == "Pick up at the studio"
    blocked = order(client, shop["slug"], item["id"], country="PK", shipping_method_id=online["methods"][0]["id"])
    assert blocked.status_code == 422 and "needs online payment" in blocked.json()["detail"]
    no_address = order(client, shop["slug"], item["id"], delivery_address=" ", country="PK", shipping_method_id=online["methods"][0]["id"])
    assert no_address.status_code == 422
    assert client.delete(f"/stores/{shop['slug']}/shipping/pickup", headers=owner).status_code == 204
    assert client.get(f"/stores/{shop['slug']}/shipping", headers=owner).json()["pickup"] is None


def test_shipping_and_discount_routes_are_tenant_scoped(client):
    owner, shop, _, zones = shop_with_zones(client)
    saved = code(client, owner, shop["slug"], code="MINE")
    stranger = merchant(client, "other@example.com")
    store(client, stranger, "Other", "other-shop")
    staff = merchant(client, "staff@example.com")
    verify_email(client, staff)
    assert client.post(f"/stores/{shop['slug']}/team", headers=owner, json={"email": "staff@example.com", "role": "manager"}).status_code == 201
    body = {"name": "X", "rules": [{"country": "US"}], "methods": [{"name": "Y"}]}
    for headers in (stranger, staff):  # managers run orders, not store settings
        assert client.get(f"/stores/{shop['slug']}/shipping", headers=headers).status_code == 404
        assert client.post(f"/stores/{shop['slug']}/shipping/zones", headers=headers, json=body).status_code == 404
        assert client.get(f"/stores/{shop['slug']}/discounts", headers=headers).status_code == 404
        assert client.delete(f"/stores/{shop['slug']}/discounts/{saved['id']}", headers=headers).status_code == 404
    # Ids from one store are not reachable through another store's slug.
    assert client.put(f"/stores/other-shop/shipping/zones/{zones['Sindh']['id']}", headers=stranger, json=body).status_code == 404
    assert client.put(f"/stores/other-shop/discounts/{saved['id']}", headers=stranger, json={"code": "MINE", "kind": "fixed", "value": "1"}).status_code == 404
    assert client.get("/stores/other-shop/discounts", headers=stranger).json()["codes"] == []


def test_percent_code_rounds_once_and_scope_limits_the_discount(client):
    owner = merchant(client)
    shop = store(client, owner)
    cheap = product(client, owner, shop["slug"], "Soap", price="3.33", inventory=10)
    other = product(client, owner, shop["slug"], "Candle", price="20.00", inventory=10)
    code(client, owner, shop["slug"], code="SOAP15", value="15", product_ids=[cheap["id"]])
    payload = {
        "buyer_name": "Buyer Name",
        "buyer_email": "b@example.com",
        "buyer_phone": "+923000000001",
        "delivery_address": "9 Main Street",
        "discount_code": "soap15",
        "items": [{"product_id": cheap["id"], "quantity": 3}, {"product_id": other["id"], "quantity": 1}],
    }
    placed = client.post(f"/stores/{shop['slug']}/orders", json=payload)
    assert placed.status_code == 201, placed.text
    # 15% of the soap only: 9.99 * 0.15 = 1.4985 -> 1.50 (per-line rounding would give 3 x 0.50 = 1.50 too, so check the total)
    assert placed.json()["subtotal"] == 29.99 and placed.json()["discount"] == 1.5 and placed.json()["total"] == 28.49
    candle_only = order(client, shop["slug"], other["id"], email="c@example.com", discount_code="SOAP15")
    assert candle_only.status_code == 422 and candle_only.json()["detail"] == "That code doesn't apply to the items in your bag"


def test_code_conditions_minimum_window_active_and_fixed_cap(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="25.00", inventory=20)
    slug = shop["slug"]
    code(client, owner, slug, code="BIG", min_subtotal="50.00")
    code(client, owner, slug, code="OLD", ends_at="2020-01-01T00:00:00")
    code(client, owner, slug, code="SOON", starts_at="2999-01-01T00:00:00Z")
    code(client, owner, slug, code="OFF", active=False)
    code(client, owner, slug, code="FLAT100", kind="fixed", value="100.00")
    small = order(client, slug, item["id"], discount_code="BIG")
    assert small.status_code == 422 and small.json()["detail"] == "Spend at least USD 50.00 on eligible items to use this code"
    assert order(client, slug, item["id"], 2, discount_code="BIG").json()["discount"] == 5
    for hidden in ("OLD", "SOON", "OFF", "NOPE"):  # never reveal that a code exists outside its window
        refused = order(client, slug, item["id"], discount_code=hidden)
        assert refused.status_code == 422 and refused.json()["detail"] == "That discount code is not valid"
    capped = order(client, slug, item["id"], discount_code="flat100").json()
    assert capped["discount"] == 25 and capped["total"] == 0  # never more than the eligible items


def test_per_buyer_limit_matches_email_aliases(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    code(client, owner, shop["slug"], code="ONCE", per_buyer_limit=1)
    assert order(client, shop["slug"], item["id"], email="jane.doe@gmail.com", discount_code="ONCE").status_code == 201
    again = order(client, shop["slug"], item["id"], email="JaneDoe+promo@googlemail.com", discount_code="ONCE")
    assert again.status_code == 422 and again.json()["detail"] == "You have already used this code"
    assert order(client, shop["slug"], item["id"], email="someone@example.com", discount_code="ONCE").status_code == 201


def test_free_shipping_code_waives_the_fee_and_is_counted(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="10.00")
    client.patch(f"/stores/{shop['slug']}/settings", headers=owner, json={"currency": "USD", "shipping_fee": "4.50"})
    saved = code(client, owner, shop["slug"], code="SHIPFREE", kind="free_shipping", value="99")
    placed = order(client, shop["slug"], item["id"], discount_code="shipfree").json()
    assert placed["shipping"] == 0 and placed["discount"] == 0 and placed["total"] == 10
    listed = client.get(f"/stores/{shop['slug']}/discounts", headers=owner).json()["codes"]
    assert listed == [{**saved, "value": 0.0, "uses": 1, "discount_given": 4.5}]
    used = client.delete(f"/stores/{shop['slug']}/discounts/{saved['id']}", headers=owner)
    assert used.status_code == 409


def test_cancelling_an_unpaid_order_gives_the_use_back_but_a_refused_parcel_does_not(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    slug = shop["slug"]
    code(client, owner, slug, code="ONE", max_uses=1)
    first = order(client, slug, item["id"], email="a@example.com", discount_code="ONE").json()["order_number"]
    full = order(client, slug, item["id"], email="b@example.com", discount_code="ONE")
    assert full.status_code == 422 and full.json()["detail"] == "This code has been fully used"
    assert client.patch(f"/stores/{slug}/orders/{first}?status=cancelled", headers=owner).status_code == 200
    second = order(client, slug, item["id"], email="b@example.com", discount_code="ONE")
    assert second.status_code == 201
    number = second.json()["order_number"]
    for status in ("confirmed", "packed", "shipped", "returned_to_origin"):
        assert client.patch(f"/stores/{slug}/orders/{number}?status={status}", headers=owner).status_code == 200
    assert client.get(f"/stores/{slug}/discounts", headers=owner).json()["codes"][0]["uses"] == 1
    with client.test_session_factory() as db:
        assert db.query(DiscountRedemption).count() == 1


@pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs PostgreSQL row locks")
def test_two_buyers_racing_for_the_last_use_get_one_each(client, monkeypatch):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], inventory=10)
    code(client, owner, shop["slug"], code="LAST", max_uses=1)
    # Same shape as the stock race: hold both requests after the code check and before the order is written.
    barrier = threading.Barrier(2, timeout=2)
    real_token_hex = api_main.secrets.token_hex

    def token_hex_after_code_check(nbytes=None):
        try:
            barrier.wait()
        except threading.BrokenBarrierError:
            pass
        return real_token_hex(nbytes)

    monkeypatch.setattr(api_main.secrets, "token_hex", token_hex_after_code_check)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda n: order(client, shop["slug"], item["id"], email=f"race{n}@example.com", discount_code="LAST"), [1, 2]))
    assert sorted(r.status_code for r in responses) == [201, 422]
    monkeypatch.undo()
    assert client.get(f"/stores/{shop['slug']}/discounts", headers=owner).json()["codes"][0]["uses"] == 1


def test_cod_risk_counts_are_per_store_and_flagged_numbers_pay_the_advance(client):
    owner = merchant(client)
    shop = store(client, owner)
    item = product(client, owner, shop["slug"], price="100.00", inventory=20)
    slug, risky = shop["slug"], "+923001112223"
    refused = order(client, slug, item["id"], phone=risky).json()["order_number"]
    for status in ("confirmed", "packed", "shipped", "returned_to_origin"):
        client.patch(f"/stores/{slug}/orders/{refused}?status={status}", headers=owner)
    cancelled = order(client, slug, item["id"], phone=risky).json()["order_number"]
    client.patch(f"/stores/{slug}/orders/{cancelled}?status=cancelled", headers=owner)
    # Another store's history with this number is invisible here.
    other_owner = merchant(client, "other@example.com")
    other = store(client, other_owner, "Other", "other-shop")
    other_item = product(client, other_owner, other["slug"], inventory=5)
    other_number = order(client, other["slug"], other_item["id"], phone=risky).json()["order_number"]
    client.patch(f"/stores/other-shop/orders/{other_number}?status=cancelled", headers=other_owner)

    settings = f"/stores/{slug}/settings"
    off = client.patch(settings, headers=owner, json={"currency": "PKR", "cod_risk_threshold": 2})
    assert off.status_code == 422 and off.json()["detail"] == "Turn on advance payment before asking flagged numbers for one"
    assert (
        client.patch(
            settings,
            headers=owner,
            json={
                "currency": "PKR",
                "cod_risk_threshold": 2,
                "advance_mode": "fixed",
                "advance_value": "30.00",
                "advance_min_order_total": "5000.00",
                "advance_payment_instructions": BANK,
            },
        ).status_code
        == 200
    )
    flagged = order(client, slug, item["id"], phone=risky).json()
    assert flagged["advance_due"] == 30  # below the store's minimum, but the number is flagged
    assert order(client, slug, item["id"], phone="+923009998887").json()["advance_due"] == 0
    rows = {row["order_number"]: row["cod_risk"] for row in client.get(f"/stores/{slug}/orders", headers=owner).json()["items"]}
    assert rows[flagged["order_number"]] == {"refused": 1, "cancelled": 1}
    assert rows[refused] == {"refused": 0, "cancelled": 1}  # its own refusal is not held against it
    assert rows[cancelled] == {"refused": 1, "cancelled": 0}
    assert client.get("/stores/other-shop/orders", headers=other_owner).json()["items"][0]["cod_risk"] == {"refused": 0, "cancelled": 0}
