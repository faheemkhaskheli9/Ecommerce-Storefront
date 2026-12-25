"""Image links captured by the CSV import are fetched by the worker (PRD v2 7.18, plan item 25)."""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from sqlalchemy import select

import email_worker
import media
from conftest import merchant, store
from models import Product

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 64


class Handler(BaseHTTPRequestHandler):
    routes = {
        "/ok.png": (200, {}, PNG),
        "/page": (200, {"Content-Type": "image/png"}, b"<html>not an image</html>"),
        "/big.png": (200, {}, PNG + b"\0" * media.MAX_IMAGE_BYTES),
        "/missing": (404, {}, b""),
        "/to-metadata": (302, {"Location": "http://169.254.169.254/latest/meta-data/"}, b""),
        "/to-ok": (302, {"Location": "/ok.png"}, b""),
        "/loop": (302, {"Location": "/loop"}, b""),
    }

    def do_GET(self):
        status, headers, body = self.routes[self.path]
        self.send_response(status)
        for name, value in {**headers, "Content-Length": str(len(body))}.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def image_host(monkeypatch):
    """`img.test` is a public host served locally; every other host still goes through the real address check."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real_check = media._public_address
    monkeypatch.setattr(media, "_public_address", lambda host, port: "127.0.0.1" if host == "img.test" else real_check(host, port))
    monkeypatch.setattr(
        media._PinnedHTTPConnection, "connect", lambda self: setattr(self, "sock", socket.create_connection((self.address, server.server_port), 5))
    )
    yield "http://img.test"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "url, reason",
    [
        ("http://127.0.0.1/a.png", "private or reserved"),
        ("http://localhost/a.png", "private or reserved"),
        ("http://169.254.169.254/latest/meta-data/", "private or reserved"),
        ("http://10.0.0.5/a.png", "private or reserved"),
        ("http://[::1]/a.png", "private or reserved"),
        ("http://0.0.0.0/a.png", "private or reserved"),
        ("ftp://example.com/a.png", "http:// or https://"),
        ("file:///etc/passwd", "http:// or https://"),
        ("http://example.com:8080/a.png", "standard web ports"),
        ("http://example.com:99999/a.png", "invalid port"),
    ],
)
def test_links_to_private_networks_or_other_schemes_are_refused_before_connecting(url, reason):
    with pytest.raises(media.ImageFetchError, match=reason):
        media.fetch_image(url)


def test_fetch_checks_redirects_size_and_the_file_signature(image_host):
    assert media.fetch_image(f"{image_host}/ok.png") == (PNG, "image/png")
    assert media.fetch_image(f"{image_host}/to-ok") == (PNG, "image/png")
    for path, reason in (
        ("/to-metadata", "private or reserved"),
        ("/page", "not a JPEG, PNG or WebP"),
        ("/big.png", "larger than 2 MB"),
        ("/missing", "answered 404"),
        ("/loop", "redirects too many times"),
    ):
        with pytest.raises(media.ImageFetchError, match=reason):
            media.fetch_image(f"{image_host}{path}")


def import_csv(client, headers, slug, rows):
    body = "name,price,inventory,image_url\n" + "".join(f"{name},10.00,1,{url}\n" for name, url in rows)
    response = client.post(f"/stores/{slug}/products/import.csv", headers={**headers, "Content-Type": "text/csv"}, content=body)
    assert response.status_code == 201, response.text
    return {item["name"]: item for item in client.get(f"/stores/{slug}/products", headers=headers).json()["items"]}


def test_worker_imports_good_links_and_records_why_bad_ones_failed(client, image_host, monkeypatch):
    stored = {}
    monkeypatch.setattr(media, "put_object", lambda key, body, content_type: stored.update({key: (body, content_type)}))
    owner = merchant(client)
    shop = store(client, owner)
    import_csv(client, owner, shop["slug"], [("Good lamp", f"{image_host}/ok.png"), ("Sneaky lamp", f"{image_host}/to-metadata"), ("Plain lamp", "")])
    with client.test_session_factory() as db:
        assert email_worker.import_pending_images(db) == 2
    by_name = {item["name"]: item for item in client.get(f"/stores/{shop['slug']}/products", headers=owner).json()["items"]}
    good, sneaky, plain = by_name["Good lamp"], by_name["Sneaky lamp"], by_name["Plain lamp"]
    assert good["image_key"] in stored and stored[good["image_key"]] == (PNG, "image/png")
    assert media.valid_key_for_store(good["image_key"], shop["id"]) and good["pending_image_url"] is None and good["image_import_error"] is None
    assert sneaky["image_key"] is None and "private or reserved" in sneaky["image_import_error"]
    assert plain["image_key"] is None and plain["image_import_error"] is None
    missing = client.get(f"/stores/{shop['slug']}/products/missing-images", headers=owner).json()
    assert {row["name"]: row["image_import_error"] for row in missing}["Sneaky lamp"] == sneaky["image_import_error"]
    with client.test_session_factory() as db:
        assert email_worker.import_pending_images(db) == 0  # a refused link waits for the merchant to change it
    assert len(stored) == 1


def test_editing_keeps_the_link_and_a_changed_link_is_tried_again(client, image_host, monkeypatch):
    monkeypatch.setattr(media, "put_object", lambda key, body, content_type: None)
    owner = merchant(client)
    shop = store(client, owner)
    item = import_csv(client, owner, shop["slug"], [("Lamp", f"{image_host}/missing")])["Lamp"]
    with client.test_session_factory() as db:
        email_worker.import_pending_images(db)
    path = f"/stores/{shop['slug']}/products/{item['id']}"
    edit = {"name": "Brass lamp", "price": "12.00", "inventory": 2}
    assert client.put(path, headers=owner, json=edit).status_code == 200  # the editor form does not send the link
    with client.test_session_factory() as db:
        saved = db.scalar(select(Product).where(Product.id == item["id"]))
        assert saved.pending_image_url == f"{image_host}/missing" and "404" in saved.image_import_error
    assert client.put(path, headers=owner, json={**edit, "pending_image_url": f"{image_host}/ok.png"}).json()["image_import_error"] is None
    with client.test_session_factory() as db:
        assert email_worker.import_pending_images(db) == 1
        assert db.scalar(select(Product.image_key).where(Product.id == item["id"])) is not None


def test_storefront_never_shows_the_link_or_the_import_error(client):
    owner = merchant(client)
    shop = store(client, owner)
    import_csv(client, owner, shop["slug"], [("Lamp", "http://127.0.0.1/a.png")])
    with client.test_session_factory() as db:
        email_worker.import_pending_images(db)
    item = client.get(f"/stores/{shop['slug']}/catalog").json()["items"][0]
    assert "pending_image_url" not in item and "image_import_error" not in item
