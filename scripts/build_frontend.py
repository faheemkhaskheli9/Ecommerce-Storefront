import hashlib
import os
import shutil
from pathlib import Path
from urllib.parse import urlsplit


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "dist"
API_URL = os.getenv("MARKETDAY_API_URL", "http://127.0.0.1:8000").strip().rstrip("/")
parsed_url = urlsplit(API_URL)

if parsed_url.scheme != "https" and not (parsed_url.scheme == "http" and parsed_url.hostname in {"localhost", "127.0.0.1"}):
    raise SystemExit("MARKETDAY_API_URL must be HTTPS in production")

if OUTPUT.exists():
    shutil.rmtree(OUTPUT)
OUTPUT.mkdir(parents=True)
for filename in (
    "index.html",
    "store.html",
    "admin.html",
    "reset-password.html",
    "styles.css",
    "store.css",
    "app.js",
    "store.js",
    "admin.js",
    "reset-password.js",
    "sw.js",
    "offline.html",
    "manifest.webmanifest",
    "icon-192.png",
    "icon-512.png",
):
    shutil.copy2(ROOT / filename, OUTPUT / filename)
(OUTPUT / "config.js").write_text(f"window.API_BASE_URL = {API_URL!r};\n", encoding="utf-8")
# Allow only the configured API origin to be called from the browser. Local development origins stay
# for a localhost build and are dropped from anything deployed.
headers = (ROOT / "_headers").read_text(encoding="utf-8")
# Product photos are PUT straight to R2 through a signed URL, so its storage origin must stay allowed.
extra = os.getenv("CSP_EXTRA_CONNECT_SRC", "").split()
connect = " ".join(["connect-src 'self'", API_URL, "https://*.r2.cloudflarestorage.com", *extra])
if parsed_url.hostname in {"localhost", "127.0.0.1"}:
    connect += " http://localhost:8000 http://127.0.0.1:8000"
start = headers.index("connect-src")
end = headers.index("\n", start)
headers = headers[:start] + connect + headers[end:]
(OUTPUT / "_headers").write_text(headers, encoding="utf-8")
# Version the service-worker cache by content so each deploy retires the previous cache.
digest = hashlib.sha256()
for filename in sorted(p.name for p in OUTPUT.iterdir() if p.suffix in {".html", ".css", ".js"} and p.name != "sw.js"):
    digest.update((OUTPUT / filename).read_bytes())
worker = (OUTPUT / "sw.js").read_text(encoding="utf-8")
(OUTPUT / "sw.js").write_text(worker.replace("marketday-static-v1", f"marketday-static-{digest.hexdigest()[:10]}"), encoding="utf-8")
(OUTPUT / "_redirects").write_text(f"/sitemap.xml {API_URL}/sitemap.xml 200\n", encoding="utf-8")
print(f"Built Cloudflare Pages files in {OUTPUT} with API URL {API_URL}")
