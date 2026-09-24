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

- Merchant registration, sign-in, 30-day revocable sessions, email-based one-time password reset, shop creation, and multiple shops per account.
- Per-shop catalog management, create/edit/remove products, merchant-defined categories, per-option SKU/price/stock, webcam/file photo capture, and previews.
- Public shop page with catalog search, a browser-persisted cart, and buyer order tracking by order number, email, and phone.
- Cash-on-delivery checkout with configured USD/PKR currency, product options, delivery fees, tax rates, and discount codes. The server validates the code and computes all totals from stored settings and product prices.
- Merchant store profile/settings, order list and status updates, and tenant-scoped in-app notifications.
- Transactional order confirmation, merchant new-order, and customer status emails queued in a database outbox. A worker retries temporary SMTP errors with backoff; configure SMTP credentials to deliver them.
- Store template/color themes plus editable search title/description and canonical metadata on public storefronts.
- Merchant overview shows tenant-scoped completed sales and order totals; product and order analytics are aggregated from stored records; the health endpoint checks database connectivity.
- Responsive layout, Cloudflare Pages frontend build, Render Blueprint, and CI checks.

## Deployment

### Render API and PostgreSQL

1. In Render, create a Blueprint from this repository and select `render.yaml`.
2. Render provisions the FastAPI web service and PostgreSQL database. Keep the generated database connection string private.
3. Set `PUBLIC_APP_URL` to the public frontend origin for password-reset links. Set `ALLOWED_ORIGINS` to the exact frontend origin, for example `https://your-pages-project.pages.dev`. Add your custom frontend domain as another comma-separated origin if you use one.
4. Set `PUBLIC_APP_URL` to the public frontend origin so password-reset links point to the deployed app. Configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, and `SMTP_FROM_EMAIL` on the API and email worker. Use SMTP credentials from a transactional email provider. Do not put these credentials in frontend settings.
5. Wait for the migration pre-deploy command to succeed, then verify `https://<api-service>.onrender.com/health` returns `{"status":"ok","database":"ready"}`. The email worker must be running for queued transactional mail to be sent.

### Cloudflare Pages frontend

1. Create a Pages project connected to this GitHub repository.
2. Set the build command to `python3 scripts/build_frontend.py` and the build output directory to `dist`.
3. Set the Pages environment variable `MARKETDAY_API_URL` to the public Render API origin, such as `https://<api-service>.onrender.com`.
4. Redeploy Pages, then test registration, shop creation, product photo, public browsing, checkout, and merchant order status.
5. Add a custom domain in Cloudflare Pages when ready. Update `ALLOWED_ORIGINS` in Render to match the exact Pages and custom domain origins.\n6. After deployment, run `API_BASE_URL=https://<api>.onrender.com FRONTEND_URL=https://<site>.pages.dev python scripts/smoke_test.py`.

Cloudflare Pages supports a user-specified build command and output directory; Render Blueprints define Python services and databases. See [Cloudflare Pages build configuration](https://developers.cloudflare.com/pages/configuration/build-configuration/) and [Render Blueprint reference](https://render.com/docs/blueprint-spec).

## Product photos with Cloudflare R2

Product photos are resized to a JPEG in the browser and uploaded directly to Cloudflare R2 with a short-lived, server-signed URL. The API verifies the merchant owns the store, limits the declared image size to 2 MB, checks the stored object's size/type before accepting its key, and stores only that key in PostgreSQL. The bucket should allow public reads for product images; browser uploads remain private and signed.

1. Create an R2 bucket and an R2 API token restricted to that bucket with object read/write permissions. Keep the access key and secret in Render's environment only.
2. Set Render variables `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, and `R2_BUCKET_NAME`.
3. Connect the bucket to a public custom domain and set `R2_PUBLIC_BASE_URL` to its HTTPS origin (for example `https://images.example.com`). Do not expose the S3 endpoint as the public image URL.
4. Configure the bucket CORS policy with the exact Cloudflare Pages/custom storefront origins, `PUT` as an allowed method, and `Content-Type` as an allowed header. Add both the Pages preview origin and production domain if both are used.
5. Set `API_PUBLIC_URL` to the public Render API origin and redeploy. `MEDIA_SIGNING_KEY` is generated by the Render blueprint.

The API issues ten-minute, single-object presigned PUT URLs. The browser must send the signed `Content-Type` header unchanged. Direct R2 uploads require the bucket CORS rule above. Local development does not need R2 credentials: the API issues equivalent temporary upload links and saves images under `.local-media/`; set `API_PUBLIC_URL` if the local frontend uses a different API origin. Do not rely on local media storage for deployment because it is ephemeral.

See [R2 presigned URLs](https://developers.cloudflare.com/r2/api/s3/presigned-urls/), [R2 CORS](https://developers.cloudflare.com/r2/buckets/cors/), and [R2 custom domains](https://developers.cloudflare.com/r2/buckets/public-buckets/).

## Known limits and next work

- Product photos use R2 when configured, with local filesystem storage for development. Existing base64 product photos are removed by the migration and must be uploaded again.
- Checkout currently supports cash on delivery only; online payment is not implemented. Tax and delivery are merchant-configured amounts; the platform does not determine legal tax obligations. Tax and delivery are merchant-configured amounts; the platform does not determine legal tax obligations.
- Transactional email depends on SMTP configuration and a running worker. Failed delivery attempts are retried up to eight times; messages are then marked failed for operator follow-up.
- Password reset is available by email when SMTP and `PUBLIC_APP_URL` are configured. Email verification and team roles are not implemented yet.
- Messaging and audio/video remain local demos; they do not connect customers and merchants. Real-time messaging, WebRTC signaling/TURN, and consent-governed private recording are not implemented.
- Google AdSense is not enabled. Add it only to eligible platform-owned pages after account/site approval and privacy setup. Keep it off storefronts by default and away from checkout/account/payment flows.
- Analytics currently show completed sales and order totals. Payment provider settlement and payout analytics are not included.

## Architecture

```text
Shopper / merchant browser
        │ HTTPS JSON API
        ▼
Cloudflare Pages static frontend ──► Render FastAPI service ──► Render PostgreSQL
```

The API applies tenant scoping on every merchant catalog/order operation. Public storefront reads expose published catalog data; checkout accepts product IDs and quantities only, then recalculates prices and stock on the server. The frontend never decides order totals.
