# Release checklist

Run top to bottom for a tagged release. Scope and order come from
`docs/IMPLEMENTATION_PLAN.md`; the operational detail behind each deploy step is in
`docs/PRODUCTION_RUNBOOK.md`. Copy this file's lists into the release issue and tick
there — do not tick them in the repository.

Run the manual smoke test twice: once on staging, once on production after the deploy.
Stop at the first unexpected result and fix it before continuing.

## 1. Gates before tagging

- [ ] `alembic heads` on a fresh database — expected: exactly one head, and
      `upgrade head` / `downgrade base` / `upgrade head` all succeed.
- [ ] CI green on `main`, including the `api-postgres` job and `pip-audit` — expected:
      every job passes; the PostgreSQL-only stock race test runs rather than skipping.
- [ ] `docs/PRD.md`, `README.md` and `docs/PRODUCTION_RUNBOOK.md` read against the code —
      expected: no feature described as future that has shipped, and every known limit
      still true.
- [ ] Shipped issues commented with what landed; deferred issues labelled — expected:
      nothing open that is actually done, nothing closed that is not.
- [ ] `CHANGELOG.md` has an entry for this version — expected: features and known limits
      match the docs above.
- [ ] Production startup guard reviewed — expected: the API and the background worker both
      refuse to start in production without `ENVIRONMENT`, `MEDIA_SIGNING_KEY`, HTTPS
      `ALLOWED_ORIGINS` and an `https://` `PUBLIC_APP_URL`.
- [ ] Database backup taken and a restore rehearsed into a scratch database, following
      "Restore the database" in `docs/PRODUCTION_RUNBOOK.md` — expected:
      the restored copy serves `/health` with `"database":"ready"` and the row counts
      match the backup.
- [ ] Uptime alert configured on `/health` — expected: a deliberately failing check
      notifies the operator.

## 2. Deploy

- [ ] Deploy the API and background worker to staging — expected: the pre-deploy migration
      succeeds and `/health` returns `{"status":"ok","database":"ready","version":"<this
      version>"}`. Check `version`; a stale value means the old build is still live.
- [ ] `API_BASE_URL=... FRONTEND_URL=... python scripts/smoke_test.py` — expected: every
      line prints `OK` and the script exits 0.
- [ ] Manual smoke test (section 3) on staging — expected: every step matches.
- [ ] Soak staging with the worker running — expected: no `ERROR` lines in the logs, no
      rows stuck in the email outbox, auto-cancel and the hourly purge sweep both run.
- [ ] Tag the release and deploy production, then repeat the two checks above against the
      production hosts — expected: same results, `version` is the tagged version.

## 3. Manual smoke test

Use a throwaway merchant account and a throwaway buyer email on each environment.

- [ ] Register a merchant and confirm the verification email — expected: the email
      arrives, the link marks the account verified, and the dashboard drops the
      unverified notice.
- [ ] Create a shop, then a product with a photo — expected: the photo uploads to the
      configured media origin (not base64, not `.local-media/`) and renders on the
      product card.
- [ ] On the storefront, search, apply a category/price/option filter, sort, and press
      Load more — expected: results narrow to match, the filter state appears in the URL,
      a reload restores it, and Load more appends without repeating a product.
- [ ] Check out with a discount code — expected: the server's totals match the code's
      rules, an order number is issued, and the confirmation email arrives with the
      store's payment instructions.
- [ ] In the dashboard, confirm the order, save a courier and tracking number, then mark
      it completed — expected: the buyer's tracking page shows each state, tracking shows
      up there and in the orders CSV, and saving tracking alone sends no email.
- [ ] Place a second order, then cancel it from the tracking result before the shop
      confirms it — expected: the order reads cancelled, stock is restored, and the
      merchant is notified.
- [ ] Save a product while signed out, then sign in to a buyer account created with the
      checkout email — expected: the browser's saved list merges into the account, the
      guest orders appear in the account's history after the emailed confirmation link,
      and the saved list is the same on a second browser.
- [ ] Review the completed order's product, then approve it and add a merchant reply —
      expected: the review is pending until approved, then the rating summary, headline,
      text and reply all show on the storefront card, and all three actions are audited.
- [ ] Returns are off in 1.0 (`RETURNS_ENABLED` unset): look up the completed order —
      expected: no "Return this order" form, a direct `POST .../return` gets 409, and
      Store settings shows no Returns section.
- [ ] Open the buyer's message dialog and the merchant chat — expected: the call buttons
      are labelled beta, and a call between two browsers on the same network connects.
- [ ] Export the products and orders CSVs and open `/stores/{slug}/feeds/meta.csv` —
      expected: the exports download, and the feed's `link` and `image_link` columns
      point at the production frontend and image origins, not localhost.
- [ ] In the platform console, suspend the test store and reactivate it — expected: both
      actions require the operator's password, the suspension reason reaches the
      merchant, shoppers see the store frozen, and `/admin/audit-logs` records both.
- [ ] `curl -H 'CF-Connecting-IP: 1.2.3.4' <api>/health` from an unexpected network —
      expected: the spoofed header is not honoured; rate limiting still keys on the real
      client IP.
- [ ] Walk the storefront and checkout at a 375px viewport and with the keyboard only —
      expected: nothing overflows or overlaps, every control is reachable by Tab with a
      visible focus ring, and the product grid reports `aria-busy` while a page loads.

## 4. If a step fails

Stop further deploys, then fix forward or follow "Roll back a release" in
`docs/PRODUCTION_RUNBOOK.md`. If the release added a migration, deploying the older commit
fails; revert the code and keep the migration file. Do not downgrade a production database
automatically. Restore from a verified backup only after assessing the writes made since the
release.
