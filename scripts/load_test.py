"""Measure the storefront API on a local PostgreSQL database filled with a large shop.

    cd api
    export DATABASE_URL=postgresql+psycopg://market@localhost:5432/load   # an empty database
    alembic upgrade head
    python ../scripts/load_test.py seed
    RENDER=true uvicorn main:app --port 8000 &   # RENDER: each request may state its own IP, as on Render
    python ../scripts/load_test.py run --workers 10 --seconds 60

It works on this machine only. Never point it at staging or production: it fills the database and places orders.
"""

import argparse
import os
import random
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))

PRODUCTS, SMALL_STORES, SMALL_PRODUCTS, ORDERS, EVENTS = 5_000, 50, 200, 20_000, 500_000
CATEGORIES = ("Home", "Kitchen", "Garden", "Clothing", "Toys")
WORDS = ("oak", "linen", "blue", "green", "small", "large", "round", "soft", "classic", "travel")
THINGS = ("mug", "lamp", "shelf", "chair", "scarf", "basket", "blanket", "clock", "tray", "vase")
SLUG = "load-shop"
# scenario: (share of the traffic, p95 target in milliseconds)
SCENARIOS = {
    "store page": (15, 100),
    "catalog, newest": (25, 200),
    "catalog, search": (15, 300),
    "catalog, filters": (10, 300),
    "catalog, by price": (10, 300),
    "event": (15, 150),
    "checkout": (5, 500),
    "tracking": (5, 200),
}


def require_local(url: str) -> None:
    if urlsplit(url).hostname not in {"localhost", "127.0.0.1"}:
        raise SystemExit("The load test runs against this machine only.")


def seed() -> None:
    require_local(os.getenv("DATABASE_URL", ""))
    from sqlalchemy import insert, select, text

    from database import SessionLocal, engine
    from models import Order, OrderItem, Product, ProductVariant, Review, Store, StorefrontEvent, User

    pick, now = random.Random(1), datetime.now(timezone.utc)
    with SessionLocal() as db:
        if db.scalar(select(User.id).limit(1)):
            raise SystemExit("The database is not empty.")
        stores = []
        for number in range(SMALL_STORES + 1):
            owner = User(email=f"owner{number}@example.com", password_hash="unused")
            db.add(owner)
            db.flush()
            stores.append(Store(owner_id=owner.id, name=f"Shop {number}", slug=SLUG if not number else f"{SLUG}-{number}", description="Load test shop"))
            db.add(stores[-1])
        db.flush()
        for store in stores:
            count = PRODUCTS if store is stores[0] else SMALL_PRODUCTS
            rows = [
                {
                    "store_id": store.id,
                    "name": f"{pick.choice(WORDS)} {pick.choice(THINGS)} {number}".capitalize(),
                    "description": " ".join(pick.choices(WORDS, k=40)),
                    "category": pick.choice(CATEGORIES),
                    "price": pick.randint(100, 20_000) / 100,
                    "inventory": 1_000_000,
                }
                for number in range(count)
            ]
            ids = db.scalars(insert(Product).returning(Product.id), rows).all()
            db.execute(
                insert(ProductVariant),
                [
                    {"product_id": product, "name": size, "price": pick.choice([None, pick.randint(100, 20_000) / 100]), "inventory": 1_000_000}
                    for product in ids[::3]
                    for size in ("Small", "Medium", "Large")
                ],
            )
            if store is stores[0]:
                products = ids
        shop = stores[0].id
        orders = db.scalars(
            insert(Order).returning(Order.id),
            [
                {
                    "store_id": shop,
                    "order_number": f"L{number:07d}",
                    "buyer_name": "Load Buyer",
                    "buyer_email": f"buyer{number}@example.com",
                    "buyer_phone": f"555{number:07d}",
                    "delivery_address": "1 Long Street",
                    "status": "completed",
                    "total": 20,
                    "subtotal": 20,
                    "created_at": now - timedelta(minutes=number),
                }
                for number in range(ORDERS)
            ],
        ).all()
        db.execute(
            insert(OrderItem),
            [{"order_id": order, "product_id": pick.choice(products), "product_name": "Mug", "quantity": 1, "unit_price": 20} for order in orders],
        )
        db.execute(
            insert(Review),
            [
                {
                    "store_id": shop,
                    "product_id": pick.choice(products),
                    "order_id": order,
                    "rating": pick.randint(3, 5),
                    "title": "Good",
                    "body": "As described.",
                    "display_name": "Buyer",
                    "status": "approved",
                }
                for order in orders[:5_000]
            ],
        )
        for start in range(0, EVENTS, 10_000):
            db.execute(
                insert(StorefrontEvent),
                [
                    {
                        "store_id": shop,
                        "session_id": f"seed-session-{number // 5:09d}",
                        "event_type": "product_view",
                        "product_id": pick.choice(products),
                        "created_at": now - timedelta(seconds=number * 15),
                    }
                    for number in range(start, start + 10_000)
                ],
            )
        db.commit()
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
        connection.execute(text("ANALYZE"))
    print(f"Seeded {SMALL_STORES + 1} stores, {PRODUCTS} products in {SLUG}, {ORDERS} orders and {EVENTS} events.")


def run(url: str, workers: int, seconds: int) -> bool:
    require_local(url)
    import httpx2 as httpx

    catalog = f"/stores/{SLUG}/catalog"
    with httpx.Client(base_url=url, timeout=30) as client:
        page = client.get(catalog).raise_for_status().json()
        simple = [item["id"] for item in page["items"] if not item["variants"]]
        views = [item["id"] for item in page["items"]]
    timings, failures, lock = {name: [] for name in SCENARIOS}, {name: [] for name in SCENARIOS}, threading.Lock()
    deadline = time.monotonic() + seconds

    def call(client: httpx.Client, pick: random.Random, name: str) -> httpx.Response:
        # A visitor of its own for every request, so the per-visitor limits do not answer in place of the code measured.
        headers = {"CF-Connecting-IP": f"10.{pick.randrange(256)}.{pick.randrange(256)}.{pick.randrange(256)}"}
        if name == "event":
            data = {"session_id": f"load-{pick.getrandbits(64):016x}", "event_type": "product_view", "product_id": pick.choice(views)}
            return client.post(f"/stores/{SLUG}/events", json=data, headers=headers)
        if name == "checkout":
            data = {
                "buyer_name": "Load Buyer",
                "buyer_email": f"new{pick.getrandbits(48)}@example.com",
                "buyer_phone": f"556{pick.randrange(10**7):07d}",
                "delivery_address": "1 Long Street",
                "items": [{"product_id": pick.choice(simple), "quantity": 1}],
                "idempotency_key": f"{pick.getrandbits(128):032x}",
            }
            return client.post(f"/stores/{SLUG}/orders", json=data, headers=headers)
        if name == "tracking":
            number = pick.randrange(ORDERS)
            params = {"order_number": f"L{number:07d}", "email": f"buyer{number}@example.com", "phone": f"555{number:07d}"}
            return client.get(f"/stores/{SLUG}/orders/track", params=params, headers=headers)
        params = {
            "store page": {},
            "catalog, newest": {},
            "catalog, search": {"q": pick.choice(THINGS)},
            "catalog, filters": {"category": pick.choice(CATEGORIES), "min_price": 10, "max_price": 60, "in_stock": True},
            "catalog, by price": {"sort": pick.choice(["price", "price_desc"]), "offset": 24 * pick.randrange(10)},
        }[name]
        return client.get(f"/stores/{SLUG}" if name == "store page" else catalog, params=params, headers=headers)

    def work(number: int) -> None:
        pick = random.Random(time.time_ns() + number)
        with httpx.Client(base_url=url, timeout=30) as client:
            while time.monotonic() < deadline:
                name = pick.choices(list(SCENARIOS), [share for share, _ in SCENARIOS.values()])[0]
                started = time.perf_counter()
                try:
                    response = call(client, pick, name)
                    problem = "" if response.is_success else f"{response.status_code} {response.text[:200]}"
                except httpx.HTTPError as error:
                    problem = repr(error)
                spent = (time.perf_counter() - started) * 1000
                with lock:
                    timings[name].append(spent)
                    if problem:
                        failures[name].append(problem)

    threads = [threading.Thread(target=work, args=(number,)) for number in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    passed = True
    print(f"{workers} workers, {sum(map(len, timings.values())) / seconds:.0f} requests a second\n")
    print("| Scenario | Requests | p50 ms | p95 ms | p95 target | Errors |\n| --- | --- | --- | --- | --- | --- |")
    for name, (_, target) in SCENARIOS.items():
        times = sorted(timings[name]) or [0]
        p50, p95 = times[len(times) // 2], times[int(len(times) * 0.95)]
        passed = passed and p95 <= target and not failures[name]
        print(f"| {name} | {len(timings[name])} | {p50:.0f} | {p95:.0f} | {target} | {len(failures[name]) / len(times):.1%} |")
    for name, problems in failures.items():
        if problems:
            print(f"{name}: {problems[0]}")
    return passed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=["seed", "run"])
    parser.add_argument("--url", default="http://127.0.0.1:8000")
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--seconds", type=int, default=60)
    options = parser.parse_args()
    if options.step == "seed":
        seed()
    elif not run(options.url, options.workers, options.seconds):
        raise SystemExit("A target was missed or a request failed.")
