"""Stock lock order, reused order keys, refunds in analytics, the merchant's chat list, link tokens and unused images."""

import itertools
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event, func, select

import email_worker
import main as api_main
import media
from conftest import TEST_DATABASE_URL, merchant, product, store
from models import CallSignal, EmailOutbox, InventoryAdjustment, MediaCleanup, Order, Product
from test_api import checkout, completed_order, request_return, returns_on, set_commerce  # noqa: F401
from test_review_fixes import shop, start_chat  # noqa: F401

# ruff: noqa: F811

KEY = "retry-key-0000000001"
postgres_only = pytest.mark.skipif(not TEST_DATABASE_URL, reason="needs PostgreSQL row locks")


def place(client, slug, items, **extra):
    return client.post(
        f"/stores/{slug}/orders",
        json={
            "buyer_name": "Buyer Name",
            "buyer_email": "buyer@example.com",
            "buyer_phone": "+923000000001",
            "delivery_address": "9 Main Street",
            "items": [{"product_id": pid, "quantity": quantity} for pid, quantity in items],
            **extra,
        },
    )


def test_order_key_replays_the_same_request_and_refuses_a_different_one(client, shop):
    _, slug, item = shop
    first = place(client, slug, [(item["id"], 1)], idempotency_key=KEY)
    assert first.status_code == 201, first.text
    number = first.json()["order_number"]
    assert place(client, slug, [(item["id"], 1)], idempotency_key=KEY).json()["order_number"] == number
    for changed in (
        place(client, slug, [(item["id"], 2)], idempotency_key=KEY),
        place(client, slug, [(item["id"], 1)], idempotency_key=KEY, delivery_address="10 Other Street"),
    ):
        assert changed.status_code == 409
        assert (changed.json()["detail"]["code"], changed.json()["detail"]["order_number"]) == ("order_key_reused", number)
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(Order.id))) == 1 and db.get(Product, item["id"]).inventory == 3
        db.scalar(select(Order)).idempotency_fingerprint = None  # an order placed before this release
        db.commit()
    assert place(client, slug, [(item["id"], 2)], idempotency_key=KEY).json()["order_number"] == number


def test_analytics_take_refunds_out_of_sales(client, returns_on):
    owner = merchant(client)
    slug = store(client, owner)["slug"]
    item = product(client, owner, slug)
    set_commerce(client, owner, slug, return_window_days=30)
    number, buyer = completed_order(client, owner, slug, item)
    before = client.get(f"/stores/{slug}/analytics", headers=owner).json()
    assert before["net_sales"] == before["gross_sales"] > 0 and before["refunded_sales"] == 0
    path = f"/stores/{slug}/returns/{request_return(client, slug, number, buyer).json()['id']}"
    assert client.patch(path, headers=owner, json={"status": "approved", "refund_status": "pending"}).status_code == 200
    assert client.get(f"/stores/{slug}/analytics", headers=owner).json()["net_sales"] == before["net_sales"]  # not paid back yet
    assert client.patch(path, headers=owner, json={"refund_status": "refunded"}).status_code == 200
    after = client.get(f"/stores/{slug}/analytics", headers=owner).json()
    assert after["gross_sales"] == before["gross_sales"] == after["refunded_sales"]
    assert after["net_sales"] == 0 and after["refunded_order_count"] == 1 and after["top_products"] == []
    assert sum(day["sales"] for day in after["daily_sales"]) == 0


def test_chat_list_shows_calls_and_unread_counts_with_a_fixed_number_of_queries(client, shop):
    owner, slug, item = shop
    chats = [start_chat(client, slug, checkout(client, slug, item["id"])["order_number"], f"Hello {n}") for n in range(2)]
    (path, token), (other, other_token) = chats
    listing = f"/stores/{slug}/conversations"
    engine = client.test_session_factory.kw["bind"]

    def listed():
        statements = []

        def count(conn, cursor, statement, *_):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", count)
        try:
            rows = client.get(listing, headers=owner).json()
        finally:
            event.remove(engine, "before_cursor_execute", count)
        return {row["id"]: row for row in rows}, len(statements)

    rows, queries = listed()
    first, second = int(path.rsplit("/", 1)[1]), int(other.rsplit("/", 1)[1])
    assert [rows[n]["unread_count"] for n in (first, second)] == [1, 1]
    assert rows[first]["incoming_call"] is None
    start_chat(client, slug, checkout(client, slug, item["id"])["order_number"])
    more, more_queries = listed()
    assert len(more) == 3 and more_queries == queries

    def signal(chat, headers, call, **payload):
        assert client.post(f"{chat}/calls/{call}/signals", headers=headers, json=payload).status_code == 201

    signal(path, token, "call-0001", type="offer", media="video", sdp="x")
    with client.test_session_factory() as db:  # another chat's network candidates must not hide the ring
        db.add_all(
            [
                CallSignal(
                    conversation_id=second,
                    call_id="call-9999",
                    sender="customer",
                    created_at=datetime.now(timezone.utc) - timedelta(seconds=65),
                    payload='{"type":"ice","candidate":"c"}',
                )
                for _ in range(1100)
            ]
        )
        db.commit()
    rows, _ = listed()
    assert rows[first]["incoming_call"] == {"call_id": "call-0001", "media": "video"} and rows[second]["incoming_call"] is None
    assert [call["call_id"] for call in client.get(f"{path}/calls", headers=owner).json()] == ["call-0001"]
    signal(path, owner, "call-0001", type="answer", sdp="y")
    assert listed()[0][first]["incoming_call"] is None
    signal(other, other_token, "call-0002", type="offer", media="audio", sdp="x")
    assert listed()[0][second]["incoming_call"]["call_id"] == "call-0002"
    signal(other, other_token, "call-0002", type="bye")
    assert listed()[0][second]["incoming_call"] is None


def test_mailed_tokens_travel_in_the_fragment(client, monkeypatch):
    monkeypatch.setenv("PUBLIC_APP_URL", "https://shop.example")
    owner = merchant(client)
    client.post("/auth/email-verification/request", headers=owner)
    client.post("/auth/password-reset/request", json={"email": "owner@example.com"})
    with client.test_session_factory() as db:
        bodies = "\n".join(db.scalars(select(EmailOutbox.body)))
    assert "index.html#verify_email=" in bodies and "reset-password.html#token=" in bodies
    assert "?verify_email=" not in bodies and "?token=" not in bodies


def clean(client, **after):
    with client.test_session_factory() as db:
        return email_worker.sweep_unused_images(db, datetime.now(timezone.utc) + timedelta(**after))


def test_unused_product_images_are_deleted_after_a_day(client, shop, monkeypatch):
    owner, slug, _ = shop
    deleted = []
    monkeypatch.setattr(media, "object_exists", lambda key: True)
    monkeypatch.setattr(media, "delete_object", deleted.append)

    def upload():
        answer = client.post(f"/stores/{slug}/media/upload-url", headers=owner, json={"content_type": "image/png", "size": 10})
        assert answer.status_code == 200, answer.text
        return answer.json()["key"]

    abandoned, first, second = upload(), upload(), upload()
    form = {"name": "Mug", "price": "5.00", "inventory": 1, "category": "Home"}
    created = client.post(f"/stores/{slug}/products", headers=owner, json={**form, "image_key": first})
    assert created.status_code == 201, created.text
    item = f"/stores/{slug}/products/{created.json()['id']}"
    assert clean(client, hours=23) == 0 and deleted == []
    replaced = client.put(item, headers=owner, json={**form, "image_key": second})
    assert replaced.status_code == 200 and replaced.json()["image_key"] == second
    # The replaced image was queued again just now, along with the upload that was never used.
    assert clean(client, hours=25) == 2 and set(deleted) == {abandoned, first}
    assert client.delete(item, headers=owner).status_code in (200, 204)

    def down(key):
        raise OSError("storage is down")

    monkeypatch.setattr(media, "delete_object", down)
    assert clean(client, hours=25) == 0
    monkeypatch.setattr(media, "delete_object", deleted.append)
    assert clean(client, hours=26) == 0  # waits a day before the next try
    assert clean(client, hours=50) == 1 and deleted[-1] == second
    with client.test_session_factory() as db:
        assert db.scalar(select(func.count(MediaCleanup.id))) == 0


@pytest.fixture
def many_buyers(monkeypatch):
    """Every request comes from its own address, so the per-connection order limit stays out of the way."""
    numbers = itertools.count(1)
    monkeypatch.setattr(api_main, "client_ip", lambda request: f"10.0.0.{next(numbers)}")


def together(*jobs):
    """Runs the jobs at the same moment, each on its own thread, and returns their results."""
    gate = threading.Barrier(len(jobs))

    def run(job):
        gate.wait()
        return job()

    with ThreadPoolExecutor(len(jobs)) as pool:
        return list(pool.map(run, jobs))


@postgres_only
def test_orders_for_the_same_products_in_opposite_order_do_not_deadlock(client, shop, many_buyers):
    owner, slug, _ = shop
    one, two = (product(client, owner, slug, name=name, inventory=100)["id"] for name in ("One", "Two"))
    for _ in range(10):
        answers = together(*[lambda bag=bag: place(client, slug, bag) for bag in ([(one, 1), (two, 1)], [(two, 1), (one, 1)]) * 2])
        assert [answer.status_code for answer in answers] == [201] * 4, [answer.text for answer in answers]
    with client.test_session_factory() as db:
        assert [db.get(Product, pid).inventory for pid in (one, two)] == [60, 60]


@postgres_only
def test_checkout_cancelling_and_editing_stock_at_once_do_not_deadlock(client, shop, many_buyers):
    owner, slug, _ = shop
    one, two = (product(client, owner, slug, name=name, inventory=100)["id"] for name in ("One", "Two"))
    for _ in range(10):
        number = place(client, slug, [(two, 1), (one, 1)]).json()["order_number"]
        answers = together(
            lambda: place(client, slug, [(one, 1), (two, 1)]),
            lambda: client.patch(f"/stores/{slug}/orders/{number}?status=cancelled", headers=owner),
            lambda: client.put(
                f"/stores/{slug}/products/{one}", headers=owner, json={"name": "One again", "price": "25.00", "category": "Accessories", "inventory": 100}
            ),
        )
        assert [answer.status_code for answer in answers] == [201, 200, 200], [answer.text for answer in answers]
    with client.test_session_factory() as db:
        assert db.get(Product, two).inventory == 90
        # Every logged step starts from the stock the step before it left, so no change was measured from a stale number.
        log = db.scalars(select(InventoryAdjustment).where(InventoryAdjustment.product_id == one).order_by(InventoryAdjustment.id)).all()
        assert [row.quantity - row.change for row in log[1:]] == [row.quantity for row in log[:-1]]
        assert log[-1].quantity == db.get(Product, one).inventory
