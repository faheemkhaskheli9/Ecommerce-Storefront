"""Smoke-check a deployed API and Cloudflare Pages frontend."""
import os
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def check(url: str, expected_status: int = 200) -> None:
    request = Request(url, headers={"User-Agent": "Marketday-smoke-test/1.0"})
    try:
        with urlopen(request, timeout=15) as response:
            if response.status != expected_status:
                raise RuntimeError(f"{url} returned HTTP {response.status}")
            print(f"OK {response.status} {url}")
    except (HTTPError, URLError, TimeoutError) as error:
        raise RuntimeError(f"Smoke check failed for {url}: {error}") from error


def main() -> int:
    api = os.getenv("API_BASE_URL", "").rstrip("/")
    frontend = os.getenv("FRONTEND_URL", "").rstrip("/")
    if not api or not frontend:
        print("Set API_BASE_URL and FRONTEND_URL.", file=sys.stderr)
        return 2
    check(f"{api}/health")
    check(f"{api}/sitemap.xml")
    check(f"{frontend}/")
    check(f"{frontend}/store.html")
    check(f"{frontend}/reset-password.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
