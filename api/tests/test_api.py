import media
from conftest import merchant, product, store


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
    assert orders.status_code == 200 and orders.json()[0]["buyer_name"] == "Ayesha Malik"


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


def test_store_currency_is_saved_publicly_and_only_owner_can_change_it(client):
    owner = merchant(client)
    stranger = merchant(client, "stranger@example.com")
    shop = store(client, owner)
    assert shop["currency"] == "USD"
    changed = client.patch(f"/stores/{shop['slug']}", headers=owner, json={"currency": "PKR"})
    assert changed.status_code == 200
    assert changed.json()["currency"] == "PKR"
    assert client.get(f"/stores/{shop['slug']}").json()["currency"] == "PKR"
    assert client.patch(f"/stores/{shop['slug']}", headers=stranger, json={"currency": "USD"}).status_code == 404
    assert client.patch(f"/stores/{shop['slug']}", headers=owner, json={"currency": "EUR"}).status_code == 422


def test_store_owner_can_edit_store_profile_and_slug(client):
    owner = merchant(client)
    shop = store(client, owner)
    response = client.patch(f"/stores/{shop['slug']}", headers=owner, json={"name": "New Shop Name", "slug": "new-shop", "description": "Updated about text", "currency": "PKR"})
    assert response.status_code == 200
    assert response.json() == {"id": shop["id"], "name": "New Shop Name", "slug": "new-shop", "description": "Updated about text", "currency": "PKR"}
    assert client.get("/stores/new-shop").status_code == 200
    assert client.get(f"/stores/{shop['slug']}").status_code == 404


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
    edited = client.put(f"/stores/{shop['slug']}/products/{saved.json()['id']}", headers=owner, json={"name": "Linen tote", "price": "18.50", "category": "Market bags", "inventory": 9, "description": "Updated product details"})
    assert edited.status_code == 200
    assert edited.json()["name"] == "Linen tote"
    assert edited.json()["category"] == "Market bags"
    assert edited.json()["image_url"].endswith(data["key"])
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
