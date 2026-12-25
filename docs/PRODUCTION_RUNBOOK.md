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
- For a failed release, stop further deploys, inspect the failing check/log, and follow [Roll back a release](#roll-back-a-release). Do not downgrade a production database automatically.

## Recovery and operations

- Rehearse [Restore the database](#restore-the-database) before relying on the service for live orders, then every quarter.
- Keep an operator contact and incident notes outside this repository. Rotate SMTP, R2, and signing credentials in Render after suspected exposure; redeploy services that use the changed secret.
- Check `/health`, background worker logs, failed outbox rows, storage usage, and order completion status during routine operations.
- The background worker (Render service `marketday-email-worker`, `api/email_worker.py`) is the only scheduler. Besides sending mail it runs the unconfirmed-order auto-cancel sweep every 60 seconds, the abandoned-cart sweep every 5 minutes, and an hourly purge of storefront analytics events older than 180 days, rate-limit digests older than a day, and call-signalling rows older than two hours. The same hourly run deletes product images nothing has used for a day, taking candidates from the `media_cleanup` table only (it never lists the bucket); a failed delete is retried a day later. Once a day, and at every worker start, it also applies each store's own retention period to that store's messages, audit logs and analytics events (suspended stores and stores with a suspended owner are skipped; it logs `retention applied store=<id>` with row counts only; a run that fails outright is retried an hour later). None of that happens while the worker is down. The deletion is permanent: the only copies are a database backup and whatever CSV the merchant downloaded from Settings, which covers one day ahead at the time of the download. Before the first deploy of this worker, run `select slug, retention_days from stores where retention_days > 0`: those stores lose their older rows on the worker's first pass, so warn the owners or set the value to 0 first.
- Logs and alerts are described in [Monitoring and alerts](#monitoring-and-alerts).
- Do not serve application secrets in frontend configuration. `config.js` contains only the public API origin.
- Leave `ADVANCE_PAYMENTS_ENABLED` unset for v1: checkout stays cash on delivery only. Set it to `1` on the API to bring back merchant-configured advance prepayment.
- Set `PLATFORM_ADMIN_EMAILS` on the API to the comma-separated addresses that may open the platform console at `admin.html`. Those accounts register and verify their email like any other user; the variable is the only thing that grants the role, so revoking access means editing it and redeploying the API. Keep the list short, use accounts that exist only for operations, and review `/admin/audit-logs` after any support or abuse action.

## Restore the database

Never restore over the live database. Restore into a new one, check it, then switch.

**Choose the copy**

- Lost or damaged data in the last days: on the Render database's **Recovery** page, use **Point-in-Time Recovery** with a time just before the damage. It creates a new database and leaves the live one alone. The window is 3 days on a Hobby workspace and 7 days on Pro or higher, and the chosen time must be at least 10 minutes ago.
- Anything older, or a copy kept outside Render: a file made with `pg_dump`. Make one before every release that changes the schema:

  ```bash
  pg_dump "$LIVE_URL" -Fc --no-owner --no-privileges -f marketday-$(date +%F).dump
  ```

  `LIVE_URL` is the database's **External Database URL**. Use `pg_dump` of the server's major version or newer. The file holds buyers' personal data: store it encrypted, and delete it when it is no longer needed.

**Restore a dump into an empty database** (skip this for point-in-time recovery). `SCRATCH_URL` is a new, empty database, never the live one:

```bash
pg_restore --exit-on-error --no-owner --no-privileges -d "$SCRATCH_URL" marketday-<date>.dump
```

**Check the copy**

1. Compare the row counts. For a dump taken a moment ago they match, apart from rows written since; for an older copy, look for tables that are empty or far too small:

   ```bash
   psql "$LIVE_URL" -X -A -t -f scripts/table_counts.sql > live.txt
   psql "$SCRATCH_URL" -X -A -t -f scripts/table_counts.sql > restored.txt
   diff live.txt restored.txt
   ```

2. From `api/`, `DATABASE_URL="$SCRATCH_URL" alembic current` prints the revision the live database has.
3. Start only the API against the copy, on your own machine: `DATABASE_URL="$SCRATCH_URL" uvicorn main:app --port 8010`. `http://localhost:8010/health` says `"database":"ready"`, and `/stores/<slug>/catalog` lists the products of a known store. Do **not** start the worker: it would email real buyers from the copy.

**Switch to the copy** (a real recovery only)

1. Suspend `marketday-email-worker` and `marketday-api` in Render, so nothing more is written to the damaged database.
2. Decide what happens to orders placed after the restore point. They are not in the copy: export them from the old database first, and contact those buyers.
3. Set `DATABASE_URL` of **both** services to the new database's internal URL. `render.yaml` fills `DATABASE_URL` from the database named there, so change it in `render.yaml` as well, or the next Blueprint sync points the services back at the old one.
4. Mail that was waiting at the restore point would go out a second time. Mark it as failed in the copy, then resend by hand what is really missing:

   ```sql
   UPDATE email_outbox SET status = 'failed' WHERE status = 'pending';
   ```

5. Resume the API, run `scripts/smoke_test.py`, then resume the worker.
6. Keep the old database until the missing orders are settled.

**Every quarter**, and before the first live order: do a restore up to the end of "Check the copy", then delete the scratch database and the dump. Put a repeating reminder in the operator's calendar, and record each run here:

| Date | Copy used | Time taken | Result |
| --- | --- | --- | --- |
| | | | |

## Roll back a release

The API runs `alembic upgrade head` before each deploy, and a database migration is **not** undone when older code is deployed.

| The release | What to do |
| --- | --- |
| Added no migration | Use **Rollback** on the last good deploy of **both** services. Render then turns auto-deploy off; turn it on again after the fix. |
| Added a migration | Do not redeploy the older commit: it does not contain the new migration, so its pre-deploy step stops with `Can't locate revision identified by ...`. Revert the code and keep the migration files, as below. |

**Revert the code, keep the migration.** Older code runs on the newer schema as long as the migration only added things, which is the rule for this project: a column is dropped one release after the code stops using it.

```bash
git revert --no-commit <bad commit>        # add -m 1 for a merge commit
git checkout HEAD -- api/migrations/versions
git commit -m "Revert <release>"
```

Merge it through a pull request as usual. The pre-deploy step then has nothing to do.

**Undo the migration itself** only when the migration is the problem, and after taking a dump. Undoing one drops the columns and tables it added, with their data. Read its `downgrade()` first. Example: `20261024orderindexes` only adds two indexes to `orders`, and the revision before it is `20261006cartrecovery`:

```bash
cd api
export DATABASE_URL="$LIVE_URL"
alembic current                          # which revision is live
alembic downgrade 20261006cartrecovery   # from a checkout that still contains the newer files
```

This also undoes every migration after that one, so check the list with `alembic history -r 20261006cartrecovery:current` before running it. Do it with the API and worker suspended when a column the running code uses goes away, then deploy a commit without that migration.

## Monitoring and alerts

**What `/health` reports.** The API answers `503` when the database is unreachable. It always answers `200` when only the worker is in trouble, and says so in the `worker` field, because restarting a healthy API would not bring the worker back:

| `worker` | Meaning |
| --- | --- |
| `ok` | The worker finished a loop recently. |
| `stale` | Not seen for `WORKER_STALE_SECONDS` (API variable, default `600`). Order emails, auto-cancel and retention have stopped. |
| `unknown` | It has never run against this database. |

The worker writes its heartbeat at most every 30 seconds, after doing its work. A batch of slow image downloads or mail timeouts can hold it for a few minutes, so do not set the threshold under 300.

**Set up the alerts (once).** Use any uptime monitor that can check the page text, and send its alerts to an address and phone somebody reads:

1. API down: check `https://<api>/health` every minute and alert when it is not `200` twice in a row.
2. Worker stopped: check the same address every 5 minutes and alert when the text `"worker":"ok"` is missing.
3. Render, both services: turn on failed-deploy and crash notifications.
4. Errors (optional): create a project at a Sentry-compatible service, set its DSN as `SENTRY_DSN` on **both** services, and add an alert rule for new issues.

**When the worker is stale.** Open the platform console (`admin.html`): Diagnostics shows when the worker was last seen, how many emails wait and how old the oldest is. Then read the logs of `marketday-email-worker` and restart it. Waiting mail is sent when it comes back.

**Logs.** Both services write to stdout. `LOG_LEVEL` defaults to `INFO`. `LOG_FORMAT=json` (set in `render.yaml`) writes one JSON object per line with `time`, `level`, `logger`, `message` and every `name=value` pair of the message as its own field; anything else gives plain text. The API logs one line per request; uvicorn's own request line is off because it prints the query string. Watch for `ERROR`; the worker logs mail retries at `WARNING` and a give-up at `ERROR` with the outbox id.

**Finding a 500.** The error response and its `X-Request-Id` header carry a request id. Search the API logs for that id: the `unhandled error` line gives the route, the exception type and the `file:line` that raised it. With `SENTRY_DSN` set, the report has the same id in its `request_id` tag, plus the call stack.

**What is never logged or reported.** Buyer data, exception messages, request bodies, headers, query strings and local variables. Error reports are rebuilt from a short list of safe fields (`api/observability.py`), and emails and phone numbers in log text are masked.

## Custom domains and sitemap

Merchants claim a domain in Store settings and publish a TXT record at `_marketday-challenge.<domain>`. After verification, configure that domain in Cloudflare Pages and include its HTTPS origin in Render `ALLOWED_ORIGINS`. The root of a verified domain routes to its store page. The Pages build proxies `/sitemap.xml` to the API, which lists published store URLs.

## Known operational constraints

- WebRTC has STUN configured, but this deployment does not provision TURN. Calls may fail for users on restrictive networks; configure a production TURN service before relying on calls for support.
- Calls and messages need both parties online for live updates. Calls use polling, not a managed media SFU.
- No payment provider, AdSense, automatic DNS changes, or automated database restore is provisioned by this runbook.
