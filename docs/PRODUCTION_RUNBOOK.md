# Production deployment and recovery runbook

## Before the first production release

1. Create a Render Blueprint from `render.yaml` and review the PostgreSQL plan, service names, and expected monthly cost in Render before confirming.
2. Set `ENVIRONMENT=production`, `ALLOWED_ORIGINS` to exact HTTPS origins (Cloudflare Pages and any verified storefront domains), `PUBLIC_APP_URL` to the storefront origin, and `API_PUBLIC_URL` to the API origin. The API and the email worker both refuse to start in production unless `PUBLIC_APP_URL` is an `https://` URL, because storefront links, email links, and the product feed's `link` column are absolute. Render generates `MEDIA_SIGNING_KEY`; do not replace it with a checked-in value.
3. Configure R2 credentials and public image origin if product uploads should be durable. Configure SMTP credentials for order emails. Keep all provider credentials in Render secrets.
4. Create the Cloudflare Pages project with build command `python3 scripts/build_frontend.py`, output directory `dist`, and `MARKETDAY_API_URL` set to the HTTPS Render API origin.
5. Set Cloudflare DNS to the Pages project. Use no cache or a bypass rule for API, authenticated, checkout, and real-time routes. Cache static assets and public images only.
6. Set the Pages/custom domain origin in Render `ALLOWED_ORIGINS`, redeploy the API, and run the release smoke test:

   ```bash
   API_BASE_URL=https://<api-host> FRONTEND_URL=https://<pages-host> python scripts/smoke_test.py
   ```

7. Exercise merchant sign-in, product CRUD/photo upload, CSV import/export, customer order placement/tracking, order status email, customer messaging, and an accepted audio/video call using a test account. Check that a recording requires both participants' consent and downloads only to the recording merchant's device. Fetch `/stores/{slug}/feeds/meta.csv` for the test store and confirm the `link` and `image_link` columns resolve to the production frontend and image origins.

## Release and migration checks

- For a tagged release, work through `docs/RELEASE_CHECKLIST.md`: the gates before tagging, the staging and production deploys, and the manual smoke test.
- Changes go through a pull request. CI runs Python tests and lint, JavaScript syntax checks, a frontend build, a clean Alembic upgrade, a check that `api/requirements.lock` (what Render installs) matches `api/requirements.txt`, tests against the locked versions, and `pip-audit` against the lockfile.
- The Render web service runs Alembic migrations as a pre-deploy command. Take/confirm a database backup before a release that changes schema or stored data.
- Check the deployment health endpoint and Render logs after rollout. The health endpoint checks database connectivity; it does not replace alerting or uptime monitoring.
- For a failed release, stop further deploys, inspect the failing check/log, and deploy the last known-good commit. Do not downgrade a production database automatically. Restore from a verified backup only after assessing writes made since the release.

## Recovery and operations

- Confirm database backup availability and perform a restore rehearsal before relying on the service for live orders.
- Keep an operator contact and incident notes outside this repository. Rotate SMTP, R2, and signing credentials in Render after suspected exposure; redeploy services that use the changed secret.
- Check `/health`, background worker logs, failed outbox rows, storage usage, and order completion status during routine operations.
- The background worker (Render service `marketday-email-worker`, `api/email_worker.py`) is the only scheduler. Besides sending mail it runs the unconfirmed-order auto-cancel sweep every 60 seconds, the abandoned-cart sweep every 5 minutes, and an hourly purge of storefront analytics events older than 180 days, rate-limit digests older than a day, and call-signalling rows older than two hours. The same hourly run deletes product images nothing has used for a day, taking candidates from the `media_cleanup` table only (it never lists the bucket); a failed delete is retried a day later. Once a day, and at every worker start, it also applies each store's own retention period to that store's messages, audit logs and analytics events (suspended stores and stores with a suspended owner are skipped; it logs `retention applied store=<id>` with row counts only; a run that fails outright is retried an hour later). None of that happens while the worker is down. The deletion is permanent: the only copies are a database backup and whatever CSV the merchant downloaded from Settings, which covers one day ahead at the time of the download. Before the first deploy of this worker, run `select slug, retention_days from stores where retention_days > 0`: those stores lose their older rows on the worker's first pass, so warn the owners or set the value to 0 first.
- Both services log to stdout with stdlib `logging` (`LOG_LEVEL`, default `INFO`). Watch for `ERROR`: an unhandled 500 logs the method, the route template, a request id and the exception type and code location, and the worker logs email retries at `WARNING` and a give-up at `ERROR` with the outbox id. Log lines deliberately carry no buyer data and no exception message, so reproducing a 500 means matching the request id the caller was given against the code location in the line.
- Configure Render/Cloudflare uptime alerts and error reporting in their dashboards; this repository does not provision external alerting accounts.
- Do not serve application secrets in frontend configuration. `config.js` contains only the public API origin.
- Leave `ADVANCE_PAYMENTS_ENABLED` unset for v1: checkout stays cash on delivery only. Set it to `1` on the API to bring back merchant-configured advance prepayment.
- Set `PLATFORM_ADMIN_EMAILS` on the API to the comma-separated addresses that may open the platform console at `admin.html`. Those accounts register and verify their email like any other user; the variable is the only thing that grants the role, so revoking access means editing it and redeploying the API. Keep the list short, use accounts that exist only for operations, and review `/admin/audit-logs` after any support or abuse action.

## Custom domains and sitemap

Merchants claim a domain in Store settings and publish a TXT record at `_marketday-challenge.<domain>`. After verification, configure that domain in Cloudflare Pages and include its HTTPS origin in Render `ALLOWED_ORIGINS`. The root of a verified domain routes to its store page. The Pages build proxies `/sitemap.xml` to the API, which lists published store URLs.

## Known operational constraints

- WebRTC has STUN configured, but this deployment does not provision TURN. Calls may fail for users on restrictive networks; configure a production TURN service before relying on calls for support.
- Calls and messages need both parties online for live updates. Calls use polling, not a managed media SFU.
- No payment provider, AdSense, automatic DNS changes, or automated database restore is provisioned by this runbook.
