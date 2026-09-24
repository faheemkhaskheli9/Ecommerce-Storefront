# Marketday Storefront

A multi-store ecommerce MVP. It now has a merchant account flow, persistent tenant-scoped catalog, public storefronts, and cash-on-delivery orders. The dashboard frontend is static and deploys to Cloudflare Pages; the FastAPI service and PostgreSQL database deploy to Render.

## Try it locally

Requirements: Python 3.12+, Node.js (for JavaScript syntax checks), and a modern browser.

Terminal 1, from the repository root:

```bash
cd api
python -m venv .venv
# Windows: .venv\\Scripts\\activate
source .venv/bin/activate
pip install -r requirements.lock
alembic upgrade head
uvicorn main:app --reload
```

Terminal 2, from the repository root:

```bash
MARKETDAY_API_URL=http://127.0.0.1:8000 python scripts/build_frontend.py
python -m http.server 8788 --directory dist
```

Open `http://localhost:8788`. Create an account, create a shop, add a product, open its public storefront, and place a test cash-on-delivery order. The API uses a local SQLite database by default. Set `DATABASE_URL` to PostgreSQL to use the deployment database locally.

Run checks from the repository root:

```bash
cd api && pip install -r requirements.txt -r requirements-dev.txt && pytest -q
cd .. && node --check app.js && node --check store.js && python scripts/build_frontend.py
```

## Current features

- Merchant registration, sign-in, 30-day revocable sessions, shop creation, and multiple shops per account.
- Per-shop catalog management, product search, stock counts, photo upload/camera capture, and remove product.
- Public shop page with catalog search and a cart persisted in the shopper's browser.
- Cash-on-delivery checkout. The server calculates totals from its own product prices, validates stock, reduces inventory, and creates a tenant-scoped order.
- Merchant order list and status updates.
- Health endpoint checks database connectivity; Alembic migration initializes the schema.
- Responsive layout, Cloudflare Pages frontend build, Render Blueprint, and CI checks.

## Deployment

### Render API and PostgreSQL

1. In Render, create a Blueprint from this repository and select `render.yaml`.
2. Render provisions the FastAPI web service and PostgreSQL database. Keep the generated database connection string private.
3. Set the API service's `ALLOWED_ORIGINS` to the exact frontend origin, for example `https://your-pages-project.pages.dev`. Add your custom frontend domain as another comma-separated origin if you use one.
4. Wait for the migration pre-deploy command to succeed, then verify `https://<api-service>.onrender.com/health` returns `{"status":"ok","database":"ready"}`.

### Cloudflare Pages frontend

1. Create a Pages project connected to this GitHub repository.
2. Set the build command to `python3 scripts/build_frontend.py` and the build output directory to `dist`.
3. Set the Pages environment variable `MARKETDAY_API_URL` to the public Render API origin, such as `https://<api-service>.onrender.com`.
4. Redeploy Pages, then test registration, shop creation, product photo, public browsing, checkout, and merchant order status.
5. Add a custom domain in Cloudflare Pages when ready. Update `ALLOWED_ORIGINS` in Render to match the exact Pages and custom domain origins.

Cloudflare Pages supports a user-specified build command and output directory; Render Blueprints define Python services and databases. See [Cloudflare Pages build configuration](https://developers.cloudflare.com/pages/configuration/build-configuration/) and [Render Blueprint reference](https://render.com/docs/blueprint-spec).

## Known limits and next work

- Product photos are resized in the browser and temporarily stored as base64 in PostgreSQL. This is suitable for an early demo with small images only. Move product media to private-write/public-read Cloudflare R2 storage before real merchant use; enforce upload limits and tenant ownership there.
- Checkout currently supports cash on delivery only. There is no shipping/tax calculation, payment gateway, email confirmation, or buyer order lookup.
- Merchant password reset, email verification, team roles, store settings, and account recovery are not implemented yet.
- Messaging is still a local UI demo. Audio/video is a local camera/microphone preview; there is no connection to another user. WebRTC signaling, TURN, realtime messaging, and consent-governed private recording remain separate features.
- Google AdSense is not enabled. Add it only to eligible platform-owned pages after account/site approval and privacy setup. Keep it off storefronts by default and away from checkout/account/payment flows.
- Analytics currently show placeholder zeroes; do not treat them as sales data.

## Architecture

```text
Shopper / merchant browser
        │ HTTPS JSON API
        ▼
Cloudflare Pages static frontend ──► Render FastAPI service ──► Render PostgreSQL
```

The API applies tenant scoping on every merchant catalog/order operation. Public storefront reads expose published catalog data; checkout accepts product IDs and quantities only, then recalculates prices and stock on the server. The frontend never decides order totals.
