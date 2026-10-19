# Vinsell production deployment

This repository deploys from the `main` branch of:

`https://github.com/pristinetap-bot/Vinsell.git`

The production `links.db` contains live inventory and must never be replaced by
the copy in Git. The application supports `DATABASE_PATH` so the VM database can
live outside the checkout.

## 1. Prepare and push from the Mac

Run these commands from `/Users/mattbook/Desktop/vinsell`:

```bash
git status --short
git diff --check
PYTHONPYCACHEPREFIX=/tmp/vinsell-pycache python3 -m py_compile app.py
```

Stage only the application files. Do not use `git add .` because `links.db` and
`.DS_Store` are already tracked in the repository.

```bash
git add app.py templates/admin.html templates/admin_links.html DEPLOYMENT.md
git diff --cached --stat
git diff --cached --check
git commit -m "Add admin link assignment audit pages"
git push origin main
```

Confirm that neither database nor macOS metadata is in the commit:

```bash
git show --stat --oneline HEAD
```

The output must not include `links.db` or `.DS_Store`.

## 2. Identify the VM service and application directory

SSH into the VM, then change to the existing Vinsell checkout. The examples
below use `/path/to/Vinsell`; replace it with the real path.

```bash
cd /path/to/Vinsell
git remote -v
git branch --show-current
git status --short
```

Before continuing, confirm the remote is `pristinetap-bot/Vinsell.git` and the
branch is `main`. If `git status` shows application-code changes, stop and review
them before pulling.

Find the service name if it is not already known:

```bash
systemctl list-units --type=service | grep -i vinsell
```

In later commands, replace `vinsell.service` with the actual service name.

## 3. Stop the app and protect the live database

```bash
sudo systemctl stop vinsell.service
cd /path/to/Vinsell
cp links.db "$HOME/links.db.backup-$(date +%Y%m%d-%H%M%S)"
```

Create a persistent database directory outside the Git checkout. Replace
`VM_SERVICE_USER` with the Linux user shown by `systemctl cat vinsell.service`.

```bash
sudo install -d -o VM_SERVICE_USER -g VM_SERVICE_USER /var/lib/vinsell
sudo cp links.db /var/lib/vinsell/links.db
sudo chown VM_SERVICE_USER:VM_SERVICE_USER /var/lib/vinsell/links.db
sudo chmod 600 /var/lib/vinsell/links.db
```

Do not remove the original database yet. It is an additional rollback copy.

## 4. Configure production environment variables

Edit the existing systemd service:

```bash
sudo systemctl edit vinsell.service
```

Add this override, using the real production domain and secrets:

```ini
[Service]
Environment="DATABASE_PATH=/var/lib/vinsell/links.db"
Environment="ADMIN_PASSWORD=use-a-long-unique-production-password"
Environment="FLASK_SECRET_KEY=use-a-long-random-secret"
Environment="STRIPE_SECRET_KEY=sk_live_your_real_key"
Environment="BASE_URL=https://your-production-domain.example"
```

Do not commit these values to Git. Then reload systemd:

```bash
sudo systemctl daemon-reload
```

## 5. Pull the release

```bash
cd /path/to/Vinsell
git fetch origin
git status --short
git pull --ff-only origin main
```

If the pull reports a conflict involving `links.db`, stop. Do not discard or
overwrite the VM database. The application will use `/var/lib/vinsell/links.db`
after the service restarts.

## 6. Start and verify

```bash
sudo systemctl start vinsell.service
sudo systemctl status vinsell.service --no-pager
sudo journalctl -u vinsell.service -n 100 --no-pager
```

The first start automatically adds `assigned_at` and `assigned_vin` columns to
the live database. It preserves every existing row.

Verify the database directly:

```bash
sqlite3 /var/lib/vinsell/links.db "PRAGMA table_info(links);"
sqlite3 /var/lib/vinsell/links.db "SELECT status, COUNT(*) FROM links GROUP BY status;"
```

Then verify in the browser:

1. Open `https://your-production-domain.example/admin`.
2. Log in with the production `ADMIN_PASSWORD`.
3. Confirm the Available, Used, and Total counts match the pre-deployment VM.
4. Click Available and confirm all unused links appear.
5. Click Used and confirm no more than the newest 20 rows appear.
6. Confirm old used rows display `Not recorded` when historical details are unavailable.
7. Add one test inventory link only if it is safe to do so.
8. Complete a Stripe test-mode purchase in staging before relying on a live charge.

## 7. Roll back if verification fails

Code rollback:

```bash
cd /path/to/Vinsell
git log --oneline -5
git revert HEAD
git push origin main
sudo systemctl restart vinsell.service
```

Do not restore the database merely to roll back the code; the added columns are
backward-compatible. Restore the timestamped database backup only if the live
database itself was damaged, and only while the service is stopped.

## 8. Stop tracking database files after the successful migration

Only do this after production is confirmed to use
`DATABASE_PATH=/var/lib/vinsell/links.db`. On the Mac:

```bash
cd /Users/mattbook/Desktop/vinsell
git rm --cached links.db .DS_Store
git commit -m "Stop tracking local database and macOS metadata"
git push origin main
```

This removes those files from future Git commits without deleting the Mac's
working copies. The next VM pull may remove the old database inside the checkout,
which is safe only because production must already be using the external copy.
The database remains in earlier Git history; rotate or remove any sensitive test
data that may previously have been committed.

## Historical records

Existing used links keep their current status. If they do not already have a
Stripe session ID, their exact assignment time and VIN cannot be reconstructed
reliably and the admin page shows `Not recorded`. New assignments record time,
VIN, Stripe Checkout Session ID, and the assigned report URL.

For reliable payment delivery, add a verified Stripe webhook before treating
this as the final production flow. The current `/success` flow depends on the
customer returning to the site after payment.
