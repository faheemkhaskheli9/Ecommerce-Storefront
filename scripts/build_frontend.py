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
for filename in ("index.html", "store.html", "admin.html", "reset-password.html", "styles.css", "store.css", "app.js",
                 "store.js", "admin.js", "sw.js", "offline.html", "manifest.webmanifest", "icon-192.png", "icon-512.png"):
    shutil.copy2(ROOT / filename, OUTPUT / filename)
(OUTPUT / "config.js").write_text(f"window.API_BASE_URL = {API_URL!r};\n", encoding="utf-8")
shutil.copy2(ROOT / "_headers", OUTPUT / "_headers")
(OUTPUT / "_redirects").write_text(f"/sitemap.xml {API_URL}/sitemap.xml 200\n", encoding="utf-8")
print(f"Built Cloudflare Pages files in {OUTPUT} with API URL {API_URL}")
