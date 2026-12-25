"""Smoke-check a deployed API and Cloudflare Pages frontend."""

import os
import sys
import json
import secrets
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def request_json(url: str, method: str = "GET", payload: dict | None = None, token: str | None = None, expected_status: int = 200) -> dict:
    headers = {"User-Agent": "Marketday-smoke-test/1.0"}
    body = None
    if payload is not None:
        body = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(request, timeout=15) as response:
            if response.status != expected_status:
                raise RuntimeError(f"{url} returned HTTP {response.status}")
            print(f"OK {response.status} {url}")
            return json.loads(response.read().decode() or "{}")
    except (HTTPError, URLError, TimeoutError) as error:
        raise RuntimeError(f"Smoke check failed for {url}: {error}") from error


def check(url: str, expected_status: int = 200) -> None:
    # Pages and the sitemap are HTML/XML, so only the status is checked here, not a JSON body.
    try:
        with urlopen(Request(url, headers={"User-Agent": "Marketday-smoke-test/1.0"}), timeout=15) as response:
            if response.status != expected_status:
                raise RuntimeError(f"{url} returned HTTP {response.status}")
            print(f"OK {response.status} {url}")
    except (HTTPError, URLError, TimeoutError) as error:
        raise RuntimeError(f"Smoke check failed for {url}: {error}") from error


def happy_path(api: str) -> None:
    suffix = secrets.token_hex(4)
    email = f"smoke-{suffix}@example.com"
    session = request_json(f"{api}/auth/register", "POST", {"email": email, "password": f"smoke-password-{suffix}"}, expected_status=201)
    token = session["token"]
    slug = f"smoke-{suffix}"
    request_json(f"{api}/stores", "POST", {"name": f"Smoke {suffix}", "slug": slug, "description": "Automated smoke test store."}, token, 201)
    product = request_json(f"{api}/stores/{slug}/products", "POST", {"name": "Smoke product", "price": "9.99", "inventory": 2, "category": "Smoke"}, token, 201)
    order = request_json(
        f"{api}/stores/{slug}/orders",
        "POST",
        {
            "buyer_name": "Smoke Buyer",
            "buyer_email": f"buyer-{suffix}@example.com",
            "buyer_phone": "555-0100",
            "delivery_address": "1 Smoke Test Way",
            "idempotency_key": f"smoke-{suffix}-order",
            "items": [{"product_id": product["id"], "quantity": 1}],
        },
        expected_status=201,
    )
    query = f"order_number={order['order_number']}&email=buyer-{suffix}%40example.com&phone=555-0100"
    request_json(f"{api}/stores/{slug}/orders/track?{query}")


def main() -> int:
    api = os.getenv("API_BASE_URL", "").rstrip("/")
    frontend = os.getenv("FRONTEND_URL", "").rstrip("/")
    if not api or not frontend:
        print("Set API_BASE_URL and FRONTEND_URL.", file=sys.stderr)
        return 2
    request_json(f"{api}/health")
    check(f"{api}/sitemap.xml")
    check(f"{frontend}/")
    check(f"{frontend}/store.html")
    check(f"{frontend}/reset-password.html")
    if os.getenv("SMOKE_HAPPY_PATH") == "1":
        happy_path(api)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
