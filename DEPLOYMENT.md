# Deploy ClearVINReport on AWS

This guide assumes an existing Gunicorn deployment managed by
`clearvinreport.service`, with HTTPS already serving
`https://clearvinreport.org`. Run the AWS commands on the VM.

## 1. Push the release from your Mac

From the Vinsell checkout, review and stage the application and deployment
files. The repository tracks a sample `links.db`. Keep the live SQLite
database, its backups, local demo data, and credentials outside Git.

```sh
cd /Users/mattbook/Desktop/vinsell
git status --short
git add -- app.py store.py holiday_calendar.py tests/test_holiday_calendar.py DEPLOYMENT.md templates/admin.html \
  templates/admin_login.html templates/admin_links.html templates/commerce.html templates/index.html \
  templates/holiday_offer.html templates/storefront_ad.html templates/vin_scanner.html static/commerce.css \
  static/holiday-offer.css static/promotion-preview.js static/vin-scanner.css static/vin-scanner.js
git diff --cached --check
git diff --cached --name-only
```

Confirm the staged list contains the intended files before committing.
The local preview's demo user, sample reports, and simulated checkout live
outside the repository and are separate from the production database.

```sh
git commit -m "Schedule holiday promotions and expire used report access"
git push origin main
```

## 2. Confirm the service and database on the VM

```sh
sudo systemctl show clearvinreport.service \
  -p User -p Group -p WorkingDirectory -p ExecStart -p EnvironmentFiles
```

Use the reported working directory and existing Gunicorn Python environment.
Check the service configuration privately for `DATABASE_PATH`. When it is
unset, the app uses `links.db` beside `app.py`. An existing checkout can keep
its live database in place if the incoming code does not modify `links.db`.
A fresh checkout needs the live database path configured explicitly.

The examples below assume `~/Vinsell`. Replace the example database path with
the actual active database path.

```sh
cd ~/Vinsell
git remote -v
git status --short
git fetch origin main
git diff --name-status HEAD..origin/main
git rev-parse HEAD
git rev-parse origin/main
```

Record both commit IDs. Review any local changes to application files and keep
the existing local database intact. If the incoming list includes a database
change, keep the active database outside the repository before switching code.
Use the same Python environment as Gunicorn to verify the required imports and
SQLite version. This test can run without opening the production database.

```sh
/path/to/venv/bin/python -c 'import flask, stripe, sqlite3, sys; from zoneinfo import ZoneInfo; ZoneInfo("America/New_York"); print(sys.version, sqlite3.sqlite_version); assert sys.version_info >= (3, 9) and sqlite3.sqlite_version_info >= (3, 24, 0)'
```

## 3. Stop the service and take a database snapshot

Schedule a short maintenance window. Keep the database backup inaccessible
from the web. This snapshot includes committed changes even if SQLite uses a
write-ahead log. Continue only after `PRAGMA quick_check` prints `ok`.

```sh
sudo systemctl stop clearvinreport.service
umask 077
database_path=/absolute/path/to/live/links.db
backup_dir=$(mktemp -d "$HOME/vinsell-backup.XXXXXX")
test -f "$database_path" &&
  sudo sqlite3 -readonly "$database_path" ".backup '$backup_dir/links.db'" &&
  sudo chmod 600 "$backup_dir/links.db" &&
  sudo sqlite3 -readonly "$backup_dir/links.db" 'PRAGMA quick_check;'
```

If the incoming commit does not touch the database, keep the active path
unchanged. To move the database outside Git separately, use the snapshot
to create an external database. Substitute the service user and group
reported by systemd, and verify that the service can write to the parent
directory and that `DATABASE_PATH` points to the new file before starting.

```sh
sudo test ! -e /var/lib/vinsell/links.db &&
  sudo install -d -m 700 -o SERVICE_USER -g SERVICE_GROUP /var/lib/vinsell &&
  sudo install -m 600 -o SERVICE_USER -g SERVICE_GROUP \
    "$backup_dir/links.db" /var/lib/vinsell/links.db
```

Update to the exact release commit you reviewed in step 2.

```sh
git merge --ff-only RELEASE_COMMIT_ID
```

If Git stops because of local changes, resolve them with the original
database and backup intact. Keep the service stopped until its database path
is correct.

## 4. Configure the service and Stripe

Continue using the service's existing protected environment file where
available. The service needs these settings.

| Variable | Production value |
| --- | --- |
| `DATABASE_PATH` | Absolute path to the live SQLite file |
| `BASE_URL` | `https://clearvinreport.org` |
| `FLASK_SECRET_KEY` | A stable, high-entropy secret |
| `ADMIN_PASSWORD` | A strong, unique admin password |
| `STRIPE_SECRET_KEY` | Live API key for the intended Stripe account. Keep the existing key that powers single-report checkout. `STRIPE_KEY` is also supported. |
| `STRIPE_WEBHOOK_SECRET` | Optional and recommended. Signing secret of the matching live webhook destination. |
| `LOW_STOCK_THRESHOLD` | Optional. Defaults to `5` available report links |

If the systemd unit needs a new `EnvironmentFile=` or an updated path, use
`sudo systemctl edit clearvinreport.service` to update its drop-in. Reload
systemd after changing the unit. Keep secrets in a protected file or your
existing secret store. A changed Flask secret signs everyone out once.

The same Stripe API key powers the $5 checkout and both packs. A pack starts
checkout when its switch is on, its schedule allows it, and enough links
are available. ClearVINReport checks the Stripe Checkout Session before
adding credits. On return from Stripe, a paid pack credits the customer's
account. If the customer closes checkout or does not land on the return
page, they can sign in and recover the purchase from **My Reports**.

For fulfillment when the customer leaves checkout, configure an HTTPS Stripe webhook destination pointing to
`https://clearvinreport.org/stripe/webhook`. Use account events and snapshot
payloads for these Checkout events.

- `checkout.session.completed`
- `checkout.session.async_payment_succeeded`
- `checkout.session.expired`

Use the signing secret for this specific destination in
`STRIPE_WEBHOOK_SECRET`. Configure a separate destination and key set for
Stripe test mode on staging. Stripe requires HTTPS for a registered live
endpoint. [Stripe webhook setup](https://docs.stripe.com/webhooks)

With the webhook configured, a single-report checkout also holds a link
until payment or expiration. The existing return from Stripe can fulfill
a single-report purchase when the webhook is unavailable. Keep any
working live webhook configuration in place when deploying. To release
the portal before selling packs, switch off both offers under
**Storefront controls**. Activate the offers after verifying Stripe in
staging.

```sh
sudo systemctl daemon-reload
sudo systemctl start clearvinreport.service
sudo systemctl is-active clearvinreport.service
sudo journalctl -u clearvinreport.service -n 40 --no-pager
curl -fsS https://clearvinreport.org/ -o /dev/null
curl -fsS https://clearvinreport.org/account/sign-in -o /dev/null
curl -fsS https://clearvinreport.org/admin/login -o /dev/null
curl -fsS https://clearvinreport.org/static/vin-scanner.js -o /dev/null
```

Startup migrates the active SQLite database. The migration returns unused
links previously held for bundle orders to the shared pool. It preserves
used links, order records, credit balances, and guest checkout holds.
Check `PRAGMA quick_check;` and confirm the Used and Available counts in
the admin portal. Available may increase after migration. Older used links
can show **Not recorded** for data that was never saved.

## 5. Verify purchases and mobile scanning

Run the following checks with Stripe test-mode payments and a separate staging
database before enabling live bundle sales.

1. Start with 13 available links and enable both offers under
   **Admin → Storefront controls**. Verify $39.99 for 10 reports and $12.99 for
   the three-report member pack.
2. Register a customer, start a 10-pack checkout, and finish the test payment.
   Verify that **My Reports** shows 10 credits and zero reports used. Repeat
   with a separate test order where the customer closes the checkout return
   page, signs in, and recovers the purchase in **My Reports**. Credits
   should be added only once. If a staging webhook is configured, confirm
   successful delivery in Stripe's webhook log and verify that credits
   appear even before the customer returns. The 13 links should remain
   available throughout pack checkout and payment.
3. Redeem a VIN. The credit balance and shared stock should each drop by one.
   Open **Used History**, find the report by VIN and date, verify the time
   shown is when the link was assigned, then reopen it. Reopening should
   leave credits and stock unchanged. Test an empty pool in staging. A
   previously used report should still open, and a new VIN request should
   leave the credit balance unchanged. Add a test link and retry the new VIN.
4. In **Customers & orders**, search by email, VIN, or payment reference.
   Open the customer’s profile, confirm the purchase total and payment date,
   then test hiding and restoring the report in the customer's history.
   Suspend and restore the test account and verify access with a separate
   browser session. The customer portal should show balances and report
   usage, while the admin portal retains transaction details.
5. Open the trusted HTTPS URL directly in iPhone Safari and Android Chrome.
   Tap the scan control, allow camera access, and scan a physical VIN barcode.
   Test horizontal and vertical barcodes. Verify **Take photo**, **Choose
   photo**, and **Copy VIN** on the homepage and in My Reports. Try closing
   the scanner and declining camera access, then enter a VIN manually. A
   plain HTTP LAN address typically cannot access the phone camera. If a Content Security
   Policy is configured, allow the scanner's pinned jsDelivr script and
   confirm `Permissions-Policy` permits same-origin camera access.
   [WebKit camera security requirements](https://webkit.org/blog/7763/a-closer-look-into-webrtc/)

The holiday offer starts disabled. The member offer starts enabled, subject
to payment configuration and available inventory. Turning an offer off
removes it from the storefront and My Reports and blocks new checkouts.
An existing checkout keeps the quoted price until
payment, cancellation, or expiry.

In **Storefront controls**, the visibility switches save independently of the
offer and ad editors. Choose a seasonal theme, save the bundle's price and
credit quantity, and turn on the offer when checkout is verified. The holiday
editor previews the selected theme and lets you override its animation and
color palette. Choose **No animation** to keep the card static. The member
pack and either advertisement preset have independent appearance settings.

The holiday bundle defaults to **Manual** for existing installations. Choose
**Automatic U.S. holidays** in the bundle's Schedule dropdown, save, and
keep its visibility switch on. Automatic mode uses New York time and hides
the bundle between events. Most events run three days on either side of the
holiday. Christmas runs December 18–27, and New Year's runs December 28–
January 5. The closer holiday takes priority when windows overlap. Admin
shows the effective current and upcoming dates. The original manual design
can be restored by switching back to Manual.

Enabled member and holiday offers appear on the homepage and in **My Reports** even
when checkout is temporarily unavailable. Customers sign in to buy either pack. The
advertisement switch separately controls the CarTrustAI preset or a custom
linked card on the homepage and in **My Reports**.

Before opening bundle checkout, the app checks that the requested number of
links is available at that moment. Payment grants credits. All unused
links stay in the shared inventory until a customer redeems a credit.
Multiple customers may therefore hold more credits than the pool currently
contains. The admin dashboard flags low stock when available links drop
below the configured threshold and shows how many unused credits are outstanding.
Add inventory from **Admin → Add new links** so customers can redeem their
credits.

## 6. Manage customer support

- Use **Customers & orders** to reconcile purchased, redeemed, and remaining
  credits. The redemption log shows the VIN, assigned URL, redemption time, and
  associated Stripe order. Portal opens count redirects issued by the app,
  starting with this release. They cannot confirm the external provider loaded
  the report. Use **Check Stripe payment** on a pending order to recover a
  completed purchase. Resolve or cancel pending checkouts before suspending
  or archiving the customer.
- Reset passwords only after confirming the customer’s identity. Set a new
  password through the admin portal and share it through a verified channel.
- Suspend a customer to block access temporarily. Archiving removes sign-in
  access while retaining payment and report history. Review outstanding
  payments and credits before archiving.
- Hide a report to remove its link from the customer portal. The assignment
  remains in the order history and the link stays used. Contact the report
  provider if a previously shared external URL needs to be revoked.
- Used History warns 10 days after redemption and stops opening the link
  after 14 days. The redemption, dates, and credit deduction remain in
  history. This covers customer portal access to timestamped reports.
  External report URLs follow the provider's own access policy.
- Issue refunds and handle disputes through Stripe. The app does not
  automatically adjust report credits when Stripe refunds a payment.
  Review report usage and account access when reconciling a refund.
  [Stripe refund instructions](https://docs.stripe.com/refunds)

## 7. Roll back code while keeping payment records

If a payment or account problem appears, disable the affected offer in
**Storefront controls** where possible. Keep any configured webhook and order records
available for pending checkouts and paid balances. Fix forward whenever a
release already has live bundle activity. An older version without the
account portal cannot fulfill or display those purchases.

If a code rollback is necessary, use the commit IDs recorded in step 2.
Review and revert the specific release commit in a clean development
checkout, push the revert, then fast-forward the AWS checkout and restart
`clearvinreport.service`. Recheck the payment flow before enabling an offer.
Keep the live database for a code rollback. A database recovery is a separate
operation and requires reconciling any orders and assigned reports created
after the chosen backup.
