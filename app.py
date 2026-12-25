from flask import (
    Flask,
    abort,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
import json
import os
import re
import secrets
import stripe
import time
import unicodedata
from datetime import date, datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import urlopen
from werkzeug.security import check_password_hash, generate_password_hash

import store
from store import database, get_db_connection

# ---------------- APP SETUP ----------------
app = Flask(__name__)
app.config.update(
    SESSION_COOKIE_SECURE=os.getenv("BASE_URL", "").startswith("https://"),
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=256 * 1024,
)

# ---------------- STRIPE SETUP ----------------
stripe.api_key = os.getenv("STRIPE_SECRET_KEY") or os.getenv("STRIPE_KEY")
stripe_errors = stripe if hasattr(stripe, "StripeError") else stripe.error

LOW_STOCK_THRESHOLD = int(os.getenv("LOW_STOCK_THRESHOLD", "5"))


def get_base_url():
    base_url = os.getenv("BASE_URL")
    if base_url:
        return base_url.rstrip("/")
    return request.url_root.rstrip("/")


def require_stripe_key():
    if not stripe.api_key:
        abort(
            500,
            description=(
                "Stripe is not configured. Set STRIPE_SECRET_KEY "
                "(or STRIPE_KEY) before starting the app."
            ),
        )


def get_admin_password():
    return os.getenv("ADMIN_PASSWORD")


def is_admin_logged_in():
    return session.get("is_admin") is True


def require_admin():
    if not get_admin_password():
        abort(
            500,
            description="Admin is not configured. Set ADMIN_PASSWORD before using /admin.",
        )
    if not is_admin_logged_in():
        return redirect(url_for("admin_login"))
    return None


def normalize_vin(vin):
    return "".join(vin.upper().split()) if isinstance(vin, str) else ""


@app.template_filter("clean_url")
def normalize_link_url(url):
    """Remove invisible formatting characters commonly added during copy/paste."""
    return "".join(
        char
        for char in (url or "").strip()
        if unicodedata.category(char) != "Cf"
        and char not in "\r\n\t\ufffc\ufffd"
    )


@app.template_filter("safe_report_url")
def safe_report_url(url):
    url = normalize_link_url(url)
    try:
        parts = urlsplit(url)
        if parts.scheme not in {"https", "http"} or not parts.hostname or parts.username or parts.password:
            return ""
        if any(character.isspace() or character in "\\" for character in url):
            return ""
    except ValueError:
        return ""
    return url


def decode_vin(vin):
    normalized_vin = normalize_vin(vin)

    if len(normalized_vin) != 17:
        return {"ok": False, "message": "VIN must be 17 characters."}

    if any(char in normalized_vin for char in ("I", "O", "Q")):
        return {"ok": False, "message": 'VIN cannot contain the letters "I", "O", or "Q".'}

    if not re.fullmatch(r"[A-HJ-NPR-Z0-9]{17}", normalized_vin):
        return {"ok": False, "message": "Use only letters and numbers in the VIN."}

    api_url = (
        "https://vpic.nhtsa.dot.gov/api/vehicles/DecodeVinValues/"
        f"{normalized_vin}?format=json"
    )

    try:
        with urlopen(api_url, timeout=10) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return {"ok": False, "message": "Unable to verify VIN right now. Please try again."}

    results = payload.get("Results") or []
    if not results:
        return {"ok": False, "message": "VIN could not be decoded."}

    record = results[0]
    make = (record.get("Make") or "").strip()
    model = (record.get("Model") or "").strip()
    year = (record.get("ModelYear") or "").strip()
    error_code = (record.get("ErrorCode") or "").strip()
    error_text = (record.get("ErrorText") or "").strip()

    if error_code and error_code != "0":
        return {
            "ok": False,
            "message": error_text or "VIN could not be decoded.",
        }

    if not any([make, model, year]):
        return {"ok": False, "message": "VIN could not be verified."}

    vehicle_parts = [part for part in [year, make, model] if part]
    vehicle_label = " ".join(vehicle_parts)

    return {
        "ok": True,
        "vin": normalized_vin,
        "year": year,
        "make": make,
        "model": model,
        "vehicle_label": vehicle_label,
    }


def build_forward_url(base_url, vin):
    base_url = safe_report_url(base_url)
    if not base_url:
        abort(409, "This report link is unavailable. Contact support.")
    query_param = os.getenv("FORWARD_VIN_QUERY_PARAM", "").strip()
    if not query_param or not vin:
        return base_url

    split_url = urlsplit(base_url)
    query = dict(parse_qsl(split_url.query, keep_blank_values=True))
    query[query_param] = vin

    return urlunsplit(
        (
            split_url.scheme,
            split_url.netloc,
            split_url.path,
            urlencode(query),
            split_url.fragment,
        )
    )


def init_db():
    with database(write=True) as conn:
        migrate_db(conn)
        store.init_commerce(conn)


def migrate_db(conn):
    c = conn.cursor()
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            url TEXT,
            status TEXT DEFAULT 'unused',
            stripe_session_id TEXT
        )
        """
    )
    c.execute(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
        """
    )
    c.execute("PRAGMA table_info(links)")
    columns = [row[1] for row in c.fetchall()]
    if "stripe_session_id" not in columns:
        c.execute("ALTER TABLE links ADD COLUMN stripe_session_id TEXT")
    if "assigned_at" not in columns:
        c.execute("ALTER TABLE links ADD COLUMN assigned_at TEXT")
    if "assigned_vin" not in columns:
        c.execute("ALTER TABLE links ADD COLUMN assigned_vin TEXT")
    c.execute("SELECT id, url FROM links")
    for row_id, url in c.fetchall():
        cleaned_url = normalize_link_url(url)
        if cleaned_url != url:
            c.execute("UPDATE links SET url=? WHERE id=?", (cleaned_url, row_id))


init_db()
app.secret_key = store.session_secret()
PASSWORD_METHOD = "pbkdf2:sha256:600000"
DUMMY_PASSWORD_HASH = generate_password_hash(secrets.token_urlsafe(24), method=PASSWORD_METHOD)


@app.context_processor
def storefront_context():
    def csrf_token():
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        return session["csrf_token"]

    return {"csrf_token": csrf_token, "money": lambda cents: f"${Decimal(cents) / 100:.2f}"}


@app.before_request
def protect_forms():
    if request.method != "POST" or request.endpoint in {"stripe_webhook", "api_decode_vin"}:
        return
    expected = session.get("csrf_token", "")
    submitted = request.form.get("csrf_token", "")
    if not expected or not secrets.compare_digest(expected.encode(), submitted.encode()):
        abort(400, "Your form session expired. Refresh the page and try again.")


@app.after_request
def storefront_cache_policy(response):
    if request.endpoint != "static":
        response.headers["Cache-Control"] = "private, no-store"
    if request.path.startswith(("/account", "/admin", "/success")):
        response.headers["Referrer-Policy"] = "no-referrer"
    return response


def current_customer():
    customer_id = session.get("customer_id")
    if customer_id is None:
        return None
    with database() as conn:
        customer = conn.execute(
            "SELECT id, email, session_version FROM customers WHERE id=? AND status='active' AND session_version=?",
            (customer_id, session.get("customer_session_version", 0)),
        ).fetchone()
    if customer is None:
        session.pop("customer_id", None)
        session.pop("customer_session_version", None)
    return customer


def sign_in_customer(customer):
    session["customer_id"] = customer["id"]
    session["customer_session_version"] = customer["session_version"]
    session.pop("csrf_token", None)


def new_password_error(password, confirmation):
    if not 12 <= len(password) <= 128:
        return "Use a password between 12 and 128 characters."
    if password != confirmation:
        return "The passwords don’t match."
    return None


def stripe_checkout_configured():
    return bool(stripe.api_key)


def stripe_webhook_configured():
    return bool(os.getenv("STRIPE_WEBHOOK_SECRET"))


def visible_advertisement(offer):
    if offer["cartrustai_enabled"] != "1":
        return None
    ad = store.ad_settings(offer)
    checked_url = safe_report_url(ad["url"])
    if not checked_url or not all(ad[field] for field in ("title", "text", "button")):
        return None
    return {**ad, "url": checked_url}


def stripe_payload(value):
    # New Stripe SDKs expose objects rather than dicts.
    if hasattr(value, "to_dict_recursive"):
        return value.to_dict_recursive()
    return value if isinstance(value, dict) else value.to_dict()


# ---------------- HELPERS ----------------
def get_admin_dashboard_data():
    conn = get_db_connection()
    c = conn.cursor()
    c.execute("SELECT COUNT(*) FROM links WHERE status='unused'")
    available = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM links WHERE status='used'")
    used = c.fetchone()[0]
    c.execute("SELECT COUNT(*) FROM links")
    total = c.fetchone()[0]
    reserved = total - available - used
    outstanding_credits = c.execute(
        """
        SELECT COALESCE(SUM(quantity - (
            SELECT COUNT(*) FROM links WHERE bundle_order_id=bundle_orders.id AND status='used'
        )), 0) FROM bundle_orders WHERE status='paid'
        """
    ).fetchone()[0]
    c.execute(
        """
        SELECT links.id, links.url, links.status, links.stripe_session_id, links.assigned_at,
               links.assigned_vin, links.report_hidden_at, customers.id AS customer_id,
               customers.email AS customer_email, bundle_orders.title AS order_title,
               bundle_orders.stripe_session_id AS order_session
        FROM links LEFT JOIN bundle_orders ON bundle_orders.id=links.bundle_order_id
        LEFT JOIN customers ON customers.id=bundle_orders.customer_id
        ORDER BY
            CASE WHEN links.status = 'used' THEN 0 ELSE 1 END,
            links.assigned_at DESC,
            links.id DESC
        """
    )
    links = c.fetchall()
    conn.close()
    return {
        "available": available,
        "used": used,
        "total": total,
        "reserved": reserved,
        "outstanding_credits": outstanding_credits,
        "links": links,
        "low_stock_threshold": LOW_STOCK_THRESHOLD,
    }


# ---------------- ROUTES ----------------
@app.route("/")
def home():
    base = 385
    with database() as conn:
        total_sold = base + conn.execute("SELECT COUNT(*) FROM links WHERE status='used'").fetchone()[0]
        offer = store.offer_settings(conn)
        available = store.available_count(conn)
    packs = store.report_packs(offer, apply_schedule=True)
    return render_template(
        "index.html",
        total_sold=total_sold,
        advertisement=visible_advertisement(offer),
        public_pack=packs["bundle"],
        member_pack=packs["member"],
        available=available,
        payments_ready=stripe_checkout_configured(),
        customer=current_customer(),
    )


@app.route("/api/decode-vin", methods=["POST"])
def api_decode_vin():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify(ok=False, message="Provide a VIN."), 400
    result = decode_vin(payload.get("vin", ""))
    status_code = 200 if result["ok"] else 400
    return jsonify(result), status_code


@app.route("/buy", methods=["POST"])
def buy():
    require_stripe_key()

    with database() as conn:
        if store.first_available_report(conn, safe_report_url) is None:
            return commerce_error("No single reports are available right now.", 409)

    vin_result = decode_vin(request.form.get("vin", ""))
    if not vin_result["ok"]:
        return commerce_error(vin_result["message"], 400)

    metadata = {
        "type": "vin_report",
        "vin": vin_result["vin"],
        "vehicle": vin_result["vehicle_label"],
    }
    checkout_options = {}
    if stripe_webhook_configured():
        metadata["reserved_checkout"] = "1"
        checkout_options["expires_at"] = int(time.time()) + 31 * 60
    try:
        session_data = stripe.checkout.Session.create(
            mode="payment",
            payment_method_types=["card"],
            line_items=[
                {
                    "price_data": {
                        "currency": "usd",
                        "product_data": {"name": "Vehicle History Report"},
                        "unit_amount": 500,
                    },
                    "quantity": 1,
                }
            ],
            billing_address_collection="auto",
            metadata=metadata,
            success_url=f"{get_base_url()}/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{get_base_url()}/",
            **checkout_options,
        )
    except stripe_errors.StripeError:
        return commerce_error("Checkout is unavailable. Please try again.", 503)

    if metadata.get("reserved_checkout") and not store.reserve_single(session_data["id"], safe_report_url):
        expire_checkout(session_data["id"])
        return commerce_error("The last available report was just taken. Please try again later.", 409)

    return redirect(session_data["url"])


@app.route("/success")
def success():
    require_stripe_key()

    session_id = request.args.get("session_id")
    if not session_id:
        return "Invalid access", 403

    try:
        stripe_session = stripe_payload(stripe.checkout.Session.retrieve(session_id))
    except stripe_errors.StripeError:
        return "Unable to verify checkout. Please try again.", 400

    metadata = stripe_session.get("metadata") or {}
    if metadata.get("type") == "vin_bundle":
        status = sync_bundle_checkout(stripe_session)
        if not status:
            return commerce_error("This checkout could not be matched to an order.", 404)
        return redirect(url_for("account"))

    if metadata.get("type") != "vin_report" or stripe_session.get("payment_status") != "paid":
        return commerce_error("Payment has not been confirmed.", 403)
    report = store.fulfill_single(stripe_session, safe_report_url)
    if not report:
        return commerce_error("Your payment was received, but no report could be assigned. Please contact support with your receipt.", 409)
    return redirect(build_forward_url(report["url"], report["assigned_vin"] or metadata.get("vin", "")))


def commerce_error(message, status):
    return render_template("commerce.html", title="ClearVINReport", error=message), status


def sync_bundle_checkout(checkout):
    try:
        return store.sync_bundle(checkout)
    except ValueError:
        app.logger.error("Bundle payment validation failed for %s", checkout.get("id"))
        abort(409, "Checkout details did not match the order. Contact support.")


def expire_checkout(checkout_id):
    try:
        return stripe_payload(stripe.checkout.Session.expire(checkout_id))
    except stripe_errors.StripeError:
        app.logger.warning("Could not expire Checkout Session %s", checkout_id)
        return None


@app.route("/stripe/webhook", methods=["POST"])
def stripe_webhook():
    secret = os.getenv("STRIPE_WEBHOOK_SECRET")
    if not secret:
        abort(503)
    try:
        event = stripe.Webhook.construct_event(request.get_data(), request.headers.get("Stripe-Signature", ""), secret)
    except (ValueError, stripe_errors.SignatureVerificationError):
        abort(400)
    if event["type"] not in {"checkout.session.completed", "checkout.session.async_payment_succeeded", "checkout.session.expired"}:
        return "", 204
    checkout = stripe_payload(event["data"]["object"])
    metadata = checkout.get("metadata") or {}
    if metadata.get("type") == "vin_bundle":
        sync_bundle_checkout(checkout)
    elif metadata.get("type") == "vin_report" and metadata.get("reserved_checkout") == "1":
        if checkout.get("status") == "expired" and checkout.get("payment_status") == "unpaid":
            store.release_single(checkout["id"])
        elif checkout.get("payment_status") == "paid" and not store.fulfill_single(checkout, safe_report_url):
            abort(409, "The paid report could not be assigned.")
    return "", 204


@app.route('/account/<any("sign-in",register):mode>', methods=["GET", "POST"])
def customer_auth(mode):
    pack = request.args.get("pack")
    pack_anchor = {"bundle": "buy-credits", "member": "member-pack"}.get(pack)
    account_url = url_for("account", _anchor=pack_anchor)
    if current_customer():
        return redirect(account_url)
    registering = mode == "register"
    email = request.form.get("email", "").strip().lower()
    title = "Create your account" if registering else "Sign in"
    error = None
    if request.method == "POST":
        password = request.form.get("password", "")
        if len(email) > 254 or not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", email):
            error = "Enter a valid email address."
        elif len(password) > 128 or not password or (registering and len(password) < 12):
            error = "Use a password between 12 and 128 characters." if registering else "Incorrect email or password."
        elif not store.record_login_attempt(email):
            error = "Too many attempts. Try again in 15 minutes."
        elif registering:
            error = new_password_error(password, request.form.get("confirm_password"))
            if not error:
                password_hash = generate_password_hash(password, method=PASSWORD_METHOD)
                with database(write=True) as conn:
                    created = conn.execute(
                        "INSERT INTO customers (email, password_hash, created_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(email) DO NOTHING",
                        (email, password_hash, store.utc_now()),
                    )
                    if created.rowcount:
                        customer = {"id": created.lastrowid, "session_version": 0}
                    else:
                        error = "Couldn’t create an account with that email. Try signing in."
        else:
            with database() as conn:
                customer = conn.execute(
                    "SELECT id, password_hash, status, session_version FROM customers WHERE email=?", (email,)
                ).fetchone()
            password_hash = customer["password_hash"] if customer else DUMMY_PASSWORD_HASH
            if not check_password_hash(password_hash, password) or not customer:
                error = "Incorrect email or password."
            elif customer["status"] != "active":
                error = "This account is unavailable. Please contact support."
        if not error:
            sign_in_customer(customer)
            with database(write=True) as conn:
                conn.execute("DELETE FROM login_attempts WHERE email=?", (email,))
            return redirect(account_url)
    with database() as conn:
        packs = store.report_packs(store.offer_settings(conn))
    return render_template(
        "commerce.html", title=title, auth_mode=mode, auth_pack=pack if pack_anchor else None,
        email=email, error=error,
        member_pack=packs["member"] if stripe_checkout_configured() and packs["member"]["enabled"] else None,
    )


@app.route("/account/sign-out", methods=["POST"])
def customer_logout():
    session.pop("customer_id", None)
    session.pop("customer_session_version", None)
    session.pop("csrf_token", None)
    return redirect(url_for("home"))


@app.route("/account/password", methods=["POST"])
def customer_change_password():
    customer = current_customer()
    if not customer:
        return redirect(url_for("customer_auth", mode="sign-in"))
    password = request.form.get("password", "")
    current_password = request.form.get("current_password", "")
    error = new_password_error(password, request.form.get("confirm_password"))
    with database() as conn:
        existing_hash = conn.execute(
            "SELECT password_hash FROM customers WHERE id=?", (customer["id"],)
        ).fetchone()[0]
    if not error and (len(current_password) > 128 or not check_password_hash(existing_hash, current_password)):
        error = "The current password is incorrect."
    if error:
        flash(error)
        return redirect(url_for("account"))
    new_hash = generate_password_hash(password, method=PASSWORD_METHOD)
    with database(write=True) as conn:
        updated = conn.execute(
            "UPDATE customers SET password_hash=?, session_version=session_version+1 "
            "WHERE id=? AND status='active' AND session_version=?",
            (new_hash, customer["id"], customer["session_version"]),
        ).rowcount
    if updated:
        sign_in_customer({**dict(customer), "session_version": customer["session_version"] + 1})
        flash("Password updated. Other sessions have been signed out.")
    return redirect(url_for("account"))


@app.route("/account")
def account():
    customer = current_customer()
    if not customer:
        return redirect(url_for("customer_auth", mode="sign-in"))
    with database() as conn:
        orders = store.order_history(conn, customer["id"])
        offer = store.offer_settings(conn)
        packs = store.report_packs(offer, apply_schedule=True)
        available = store.available_count(conn)
    paid_orders = [order for order in orders if order["status"] == "paid"]
    credits = sum(order["quantity"] - order["used"] for order in paid_orders)
    reports_used = sum(order["used"] for order in paid_orders)
    pending = next((order for order in orders if order["status"] == "pending"), None)
    return render_template(
        "commerce.html", title="My Reports", account_customer=customer, credits=credits,
        reports_used=reports_used, pending=pending, stock_available=available > 0,
        packs=[pack for pack in packs.values() if pack["enabled"]],
        available=available, payments_ready=stripe_checkout_configured(),
        advertisement=visible_advertisement(offer),
        now=int(time.time()),
    )


@app.route("/account/used-history")
def customer_used_history():
    customer = current_customer()
    if not customer:
        return redirect(url_for("customer_auth", mode="sign-in"))
    report_search = request.args.get("q", "").strip()[:120]
    from_date = request.args.get("from_date", "").strip()[:32]
    to_date = request.args.get("to_date", "").strip()[:32]
    date_error = None
    try:
        start = date.fromisoformat(from_date).isoformat() if from_date else ""
        end = date.fromisoformat(to_date).isoformat() if to_date else ""
        if start and end and start > end:
            date_error = "The end date must be on or after the start date."
    except ValueError:
        date_error = "Enter valid dates to filter your report history."

    reports = []
    if not date_error:
        with database() as conn:
            reports = conn.execute(
                """
                SELECT links.id, links.assigned_vin, links.assigned_at
                FROM links JOIN bundle_orders ON links.bundle_order_id=bundle_orders.id
                WHERE bundle_orders.customer_id=:customer_id AND bundle_orders.status='paid'
                AND links.status='used' AND links.report_hidden_at IS NULL
                AND (:query='' OR instr(lower(COALESCE(assigned_vin, '')), :query) > 0
                     OR CAST(links.id AS TEXT)=:query)
                AND (:start='' OR date(assigned_at)>=:start)
                AND (:end='' OR date(assigned_at)<=:end)
                ORDER BY assigned_at DESC, links.id DESC
                """, {"customer_id": customer["id"], "query": report_search.lower(),
                      "start": start, "end": end}
            ).fetchall()
    now = datetime.now(timezone.utc)
    reports = [{**dict(row), **store.report_access(row["assigned_at"], now)} for row in reports]
    return render_template(
        "commerce.html", title="Used History", account_customer=customer, used_history=True,
        reports=reports, report_search=report_search, from_date=from_date, to_date=to_date,
        date_error=date_error, report_access_days=store.REPORT_ACCESS_DAYS,
    )


@app.route("/account/buy-bundle", methods=["POST"])
def buy_bundle():
    customer = current_customer()
    if not customer:
        return redirect(url_for("customer_auth", mode="sign-in"))
    if not stripe_checkout_configured():
        return commerce_error("Bundle checkout is unavailable right now.", 503)
    if store.pending_order(customer["id"]):
        flash("You already have a checkout in progress.")
        return redirect(url_for("account"))
    with database() as conn:
        pack = store.report_packs(store.offer_settings(conn), apply_schedule=True).get(request.form.get("pack"))
        available = store.available_count(conn)
    if not pack or not pack["enabled"] or request.form.get("revision") != pack["revision"]:
        flash("This offer changed. Review the current offers before checking out.")
        return redirect(url_for("account"))
    if available < pack["quantity"]:
        flash("There aren’t enough reports available for this pack right now.")
        return redirect(url_for("account"))

    order_id = secrets.token_urlsafe(24)
    try:
        checkout = stripe.checkout.Session.create(
            mode="payment",
            payment_method_types=["card"],
            customer_email=customer["email"],
            line_items=[{
                "price_data": {
                    "currency": "usd",
                    "product_data": {
                        "name": f'{pack["title"]} ({pack["quantity"]} report credits)',
                        "description": "Each credit can be used for a VIN report when inventory is available.",
                    },
                    "unit_amount": pack["price"],
                },
                "quantity": 1,
            }],
            metadata={"type": "vin_bundle", "order_id": order_id},
            expires_at=int(time.time()) + 31 * 60,
            success_url=f"{get_base_url()}/success?session_id={{CHECKOUT_SESSION_ID}}",
            cancel_url=f"{get_base_url()}/account",
        )
    except stripe_errors.StripeError:
        flash("Couldn’t open checkout. Please try again.")
        return redirect(url_for("account"))
    error = store.create_bundle_order(customer, order_id, pack, checkout)
    if error:
        expire_checkout(checkout["id"])
        flash(error)
        return redirect(url_for("account"))
    return redirect(checkout["url"])


@app.route("/account/checkout", methods=["POST"])
def sync_customer_checkout():
    customer = current_customer()
    if not customer:
        return redirect(url_for("customer_auth", mode="sign-in"))
    order = store.pending_order(customer["id"])
    if order:
        if request.form.get("order_id") != order["id"]:
            return redirect(url_for("account"))
        try:
            checkout = stripe_payload(stripe.checkout.Session.retrieve(order["stripe_session_id"]))
            if request.form.get("action") == "cancel" and checkout["status"] == "open":
                checkout = expire_checkout(checkout["id"]) or stripe_payload(
                    stripe.checkout.Session.retrieve(checkout["id"])
                )
            status = sync_bundle_checkout(checkout)
            if status == "paid":
                flash("Payment confirmed. Your report credits are available in My Reports.")
            elif status == "expired":
                flash("This checkout is closed. You can start a new order.")
            elif status == "pending":
                flash("Stripe has not confirmed a payment or cancellation yet.")
            else:
                flash("This checkout could not be matched to your order. Please contact support.")
        except stripe_errors.StripeError:
            flash("Couldn’t reach Stripe. Please try again.")
    return redirect(url_for("account"))


@app.route("/account/redeem", methods=["POST"])
def redeem_report():
    customer = current_customer()
    if not customer:
        return redirect(url_for("customer_auth", mode="sign-in"))
    result = decode_vin(request.form.get("vin", ""))
    if result["ok"]:
        report_id, error = store.claim_report(customer, result["vin"], safe_report_url)
        if report_id:
            return redirect(url_for("open_customer_report", report_id=report_id), code=303)
    else:
        error = result["message"]
    flash(error)
    return redirect(url_for("account"))


@app.route("/account/reports/<int:report_id>")
def open_customer_report(report_id):
    customer = current_customer()
    if not customer:
        return redirect(url_for("customer_auth", mode="sign-in"))
    # HEAD and explicit prefetch requests should not count as customer opens.
    purpose = f'{request.headers.get("Sec-Purpose", "")} {request.headers.get("Purpose", "")}'.lower()
    track_open = request.method == "GET" and "prefetch" not in purpose
    with database(write=track_open) as conn:
        if not store.valid_customer_session(conn, customer):
            return redirect(url_for("customer_auth", mode="sign-in"))
        report = conn.execute(
            """
            SELECT url, assigned_vin, assigned_at FROM links JOIN bundle_orders ON links.bundle_order_id=bundle_orders.id
            WHERE links.id=? AND bundle_orders.customer_id=? AND links.status='used'
            AND bundle_orders.status='paid' AND links.report_hidden_at IS NULL
            """, (report_id, customer["id"])
        ).fetchone()
        if not report:
            abort(404)
        if store.report_access(report["assigned_at"])["expired"]:
            return render_template(
                "commerce.html", title="Report expired", account_customer=customer,
                error="This report is outside your 14-day access window.",
                report_expired=True,
            ), 410
        target = build_forward_url(report["url"], report["assigned_vin"])
        if track_open:
            store.record_report_open(conn, report_id)
    return redirect(target)


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if not get_admin_password():
        abort(
            500,
            description="Admin is not configured. Set ADMIN_PASSWORD before using /admin.",
        )

    error = None
    if request.method == "POST":
        password = request.form.get("password", "")
        if not store.record_login_attempt("admin"):
            return render_template("admin_login.html", error="Too many attempts. Try again in 15 minutes."), 429
        if secrets.compare_digest(password.encode(), get_admin_password().encode()):
            session["is_admin"] = True
            session.pop("csrf_token", None)
            with database(write=True) as conn:
                conn.execute("DELETE FROM login_attempts WHERE email='admin'")
            return redirect(url_for("admin"))
        error = "Incorrect password."

    return render_template("admin_login.html", error=error)


@app.route("/admin/logout", methods=["POST"])
def admin_logout():
    session.pop("is_admin", None)
    session.pop("csrf_token", None)
    return redirect(url_for("admin_login"))


@app.route("/admin")
def admin():
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response

    message = request.args.get("message")
    dashboard = get_admin_dashboard_data()
    with database() as conn:
        offer = store.offer_settings(conn)
    ad_preview = store.ad_settings(offer)
    return render_template(
        "admin.html", message=message, offer=offer, packs=store.report_packs(offer).values(),
        themes=store.PROMOTION_THEMES, payments_ready=stripe_checkout_configured(),
        animations=store.PROMOTION_ANIMATIONS, palettes=store.PROMOTION_PALETTES,
        theme_effects=store.THEME_EFFECTS,
        holiday_schedule=store.holiday_schedule(),
        ad_preview=ad_preview, ad_cartrustai=store.CARTRUSTAI_AD,
        ad_saved_theme=ad_preview["theme"], ad_saved_palette=ad_preview["palette"],
        ad_saved_animation=ad_preview["animation"],
        stripe_api_configured=stripe_checkout_configured(),
        stripe_webhook_configured=stripe_webhook_configured(), **dashboard
    )


@app.route("/admin/storefront", methods=["POST"])
def admin_storefront():
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response

    key = request.form.get("pack", "")
    if key not in store.BUNDLE_KEYS:
        abort(400)
    title = request.form.get("title", "").strip()
    quantity = request.form.get("quantity", "")
    price = request.form.get("price", "")
    if (
        not 1 <= len(title) <= 80
        or not re.fullmatch(r"[0-9]{1,3}", quantity)
        or not 2 <= int(quantity) <= 100
        or not re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,2})?", price)
        or Decimal(price) < Decimal("0.50")
    ):
        flash("Enter a title, 2–100 report credits, and a total price of at least $0.50.")
        return redirect(url_for("admin", _anchor="storefront"))

    values = {
        f"{key}_title": title,
        f"{key}_quantity": str(int(quantity)),
        f"{key}_price": str(int(Decimal(price) * 100)),
    }
    with database(write=True) as conn:
        previous = store.offer_settings(conn)
        if key == "bundle":
            schedule = request.form.get("schedule", previous["bundle_schedule"])
            if schedule not in store.PROMOTION_MODES:
                flash("Choose Manual or Automatic U.S. holidays.")
                return redirect(url_for("admin", _anchor="storefront"))
            values["bundle_schedule"] = schedule
        if any(previous[field] != value for field, value in values.items()):
            values[f"{key}_revision"] = secrets.token_urlsafe(16)
        theme = request.form.get("theme", previous[f"{key}_theme"])
        animation = request.form.get("animation", previous[f"{key}_animation"])
        palette = request.form.get("palette", previous[f"{key}_palette"])
        description = request.form.get("description", previous[f"{key}_description"]).strip()
        if (
            theme not in store.PROMOTION_THEMES
            or animation not in store.PROMOTION_ANIMATIONS
            or palette not in store.PROMOTION_PALETTES
            or len(description) > 200
        ):
            flash("Choose a valid theme, animation, and palette. Keep the description under 200 characters.")
            return redirect(url_for("admin", _anchor="storefront"))
        values.update({f"{key}_theme": theme, f"{key}_animation": animation,
                       f"{key}_palette": palette, f"{key}_description": description})
        store.save_settings(conn, values)
    flash("Offer saved." if stripe_checkout_configured() else "Offer saved. Checkout opens after Stripe is configured.")
    return redirect(url_for("admin", _anchor="storefront"))


@app.route("/admin/storefront/visibility", methods=["POST"])
def admin_storefront_visibility():
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response

    target = request.form.get("target")
    if target not in {*store.BUNDLE_KEYS, "ad"}:
        abort(400)
    wants_json = request.accept_mimetypes.best == "application/json"
    enabled = request.form.get("enabled") == "1"
    setting = "cartrustai_enabled" if target == "ad" else f"{target}_enabled"
    value = "1" if enabled else "0"
    with database(write=True) as conn:
        current = store.offer_settings(conn)
        if target == "ad" and enabled and visible_advertisement({**current, setting: value}) is None:
            message = "Save the advertisement title, description, button and destination before turning it on."
            if wants_json:
                return jsonify(message=message), 409
            flash(message)
            return redirect(url_for("admin", _anchor="storefront"))
        values = {setting: value}
        if target != "ad" and current[setting] != value:
            values[f"{target}_revision"] = secrets.token_urlsafe(16)
        store.save_settings(conn, values)
    label = {"ad": "Advertisement", "bundle": "Holiday promotion", "member": "Member pack"}[target]
    message = f"{label} turned {'on' if enabled else 'off'}."
    if wants_json:
        return jsonify(enabled=enabled, message=message)
    flash(message)
    return redirect(url_for("admin", _anchor="storefront"))


@app.route("/admin/cartrustai", methods=["POST"])
def admin_cartrustai():
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response

    source = request.form.get("source")
    if source not in {"cartrustai", "custom"}:
        abort(400)
    values = {"ad_source": source}
    if source == "custom":
        fields = {field: request.form.get(f"ad_{field}", "").strip() for field in store.AD_FIELDS}
        if (
            not all(fields[field] for field in ("title", "text", "url", "button"))
            or any(len(fields[field]) > maximum for field, maximum in store.AD_FIELDS.items())
            or not safe_report_url(fields["url"])
        ):
            flash("Enter valid ad text, a button label, an HTTP or HTTPS link, and a theme.")
            return redirect(url_for("admin", _anchor="storefront"))
        values.update({f"ad_{field}": value for field, value in fields.items()})
    with database(write=True) as conn:
        previous = store.offer_settings(conn)
        existing_style = store.ad_settings(previous)
        previous_theme = previous["ad_style_theme"] or (
            previous["ad_theme"] if source == "custom" else "classic"
        )
        theme = request.form.get("ad_style_theme", request.form.get("ad_theme", previous_theme))
        animation = request.form.get("ad_animation", existing_style["animation"])
        palette = request.form.get("ad_palette", existing_style["palette"])
        if (
            theme not in store.PROMOTION_THEMES
            or animation not in store.PROMOTION_ANIMATIONS
            or palette not in store.PROMOTION_PALETTES
        ):
            flash("Choose a valid theme, animation, and palette for the advertisement.")
            return redirect(url_for("admin", _anchor="storefront"))
        values.update(ad_style_theme=theme, ad_animation=animation, ad_palette=palette)
        store.save_settings(conn, values)
    flash("Advertisement saved. Its visibility switch controls both pages.")
    return redirect(url_for("admin", _anchor="storefront"))


@app.route("/admin/customers")
def admin_customers():
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response
    search = request.args.get("email", "").strip().lower()[:254]
    filter_status = request.args.get("status", "all")
    if filter_status not in {"all", "active", "suspended", "archived"}:
        filter_status = "all"
    page = min(max(request.args.get("page", 1, type=int), 1), 1000000)
    with database() as conn:
        customers = conn.execute(
            """
            SELECT customers.id, customers.email, customers.created_at, customers.status,
                   COUNT(bundle_orders.id) AS orders,
                   COALESCE(SUM(CASE WHEN bundle_orders.status='paid' THEN bundle_orders.quantity ELSE 0 END), 0)
                       AS credits_purchased,
                   (SELECT COUNT(*) FROM links JOIN bundle_orders AS redeemed
                    ON links.bundle_order_id=redeemed.id
                    WHERE redeemed.customer_id=customers.id AND redeemed.status='paid' AND links.status='used')
                       AS credits_used
            FROM customers LEFT JOIN bundle_orders ON bundle_orders.customer_id=customers.id
            WHERE (customers.status=:status OR :status='all') AND (
                :search='' OR instr(customers.email, :search) > 0
                OR CAST(customers.id AS TEXT)=:identifier
                OR EXISTS (
                    SELECT 1 FROM bundle_orders AS found
                    LEFT JOIN links ON links.bundle_order_id=found.id
                    WHERE found.customer_id=customers.id AND (
                        instr(lower(found.id), :search) > 0
                        OR instr(lower(found.stripe_session_id), :search) > 0
                        OR instr(lower(found.title), :search) > 0
                        OR CAST(links.id AS TEXT)=:identifier
                        OR instr(lower(links.assigned_vin), :search) > 0
                        OR instr(lower(links.url), :search) > 0
                    )
                )
            )
            GROUP BY customers.id ORDER BY customers.id DESC LIMIT 51 OFFSET :offset
            """, {"search": search, "identifier": search.removeprefix("#"),
                  "status": filter_status, "offset": (page - 1) * 50}
        ).fetchall()
    return render_template(
        "commerce.html", title="Customers",
        admin_customers=[{**dict(row), "credits": row["credits_purchased"] - row["credits_used"]}
                         for row in customers[:50]],
        search=search, page=page, more=len(customers) > 50, filter_status=filter_status,
    )


@app.route("/admin/customers/<int:customer_id>")
def admin_customer(customer_id):
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response
    with database() as conn:
        conn.execute("BEGIN")
        customer = conn.execute(
            "SELECT id, email, created_at, status FROM customers WHERE id=?", (customer_id,)
        ).fetchone()
        if not customer:
            abort(404)
        orders = store.order_history(conn, customer_id)
        reports = conn.execute(
            """
            SELECT links.id, links.url, links.assigned_vin, links.assigned_at, links.bundle_order_id,
                   links.report_hidden_at, bundle_orders.stripe_session_id AS order_session,
                   bundle_orders.title AS order_title, COALESCE(report_open_activity.open_count, 0) AS open_count,
                   report_open_activity.last_opened_at
            FROM links JOIN bundle_orders ON bundle_orders.id=links.bundle_order_id
            LEFT JOIN report_open_activity ON report_open_activity.report_id=links.id
            WHERE bundle_orders.customer_id=? AND links.status='used' ORDER BY assigned_at DESC, links.id DESC
            """, (customer_id,)
        ).fetchall()
        activity = conn.execute(
            "SELECT action, report_id, created_at FROM customer_admin_events "
            "WHERE customer_id=? ORDER BY id DESC LIMIT 25", (customer_id,)
        ).fetchall()
    paid_orders = [order for order in orders if order["status"] == "paid"]
    credits_purchased = sum(order["quantity"] for order in paid_orders)
    credits_used = sum(order["used"] for order in paid_orders)
    now = datetime.now(timezone.utc)
    reports = [{**dict(row), **store.report_access(row["assigned_at"], now)} for row in reports]
    return render_template(
        "commerce.html", title="Customer details", admin_customer=customer, orders=orders,
        reports=reports, credits=credits_purchased - credits_used, credits_purchased=credits_purchased,
        credits_used=credits_used, activity=activity,
    )


@app.route("/admin/customers/<int:customer_id>/manage", methods=["POST"])
def admin_manage_customer(customer_id):
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response

    action = request.form.get("action")
    target = url_for("admin_customer", customer_id=customer_id)
    password_hash = None
    if action == "reset_password":
        password = request.form.get("password", "")
        error = new_password_error(password, request.form.get("confirm_password"))
        if error:
            flash(error)
            return redirect(target)
        password_hash = generate_password_hash(password, method=PASSWORD_METHOD)

    with database(write=True) as conn:
        customer = conn.execute("SELECT email, status FROM customers WHERE id=?", (customer_id,)).fetchone()
        if customer is None:
            abort(404)
        report_id = None
        if action in {"suspend", "restore", "archive"}:
            if action == "archive" and request.form.get("confirmation", "").strip().lower() != customer["email"]:
                flash("Enter the customer's email to confirm archive.")
                return redirect(target)
            if action != "restore" and conn.execute(
                "SELECT 1 FROM bundle_orders WHERE customer_id=? AND status='pending'", (customer_id,)
            ).fetchone():
                flash("Check or cancel the pending Stripe checkout before removing access.")
                return redirect(target)
            status = {"suspend": "suspended", "restore": "active", "archive": "archived"}[action]
            conn.execute(
                "UPDATE customers SET status=?, session_version=session_version+1 WHERE id=?",
                (status, customer_id),
            )
            notice = f"Account is now {status}."
        elif action == "reset_password":
            conn.execute(
                "UPDATE customers SET password_hash=?, session_version=session_version+1 WHERE id=?",
                (password_hash, customer_id),
            )
            conn.execute("DELETE FROM login_attempts WHERE email=?", (customer["email"],))
            notice = "Password reset. Existing customer sessions were signed out."
        elif action in {"hide_report", "restore_report"}:
            report_id = request.form.get("report_id", type=int)
            hidden_at = store.utc_now() if action == "hide_report" else None
            updated = conn.execute(
                """
                UPDATE links SET report_hidden_at=? WHERE id=? AND status='used' AND bundle_order_id IN
                    (SELECT id FROM bundle_orders WHERE customer_id=? AND status='paid')
                """,
                (hidden_at, report_id, customer_id),
            ).rowcount
            if not updated:
                abort(404)
            notice = "Report hidden from the customer portal." if hidden_at else "Report restored to the customer portal."
        else:
            abort(400)
        store.log_customer_action(conn, customer_id, action, report_id)
    flash(notice)
    return redirect(target)


@app.route("/admin/customers/<int:customer_id>/reports/<int:report_id>")
def admin_open_customer_report(customer_id, report_id):
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response
    with database() as conn:
        report = conn.execute(
            """
            SELECT links.url, links.assigned_vin FROM links JOIN bundle_orders ON bundle_orders.id=links.bundle_order_id
            WHERE links.id=? AND bundle_orders.customer_id=? AND links.status='used'
            """, (report_id, customer_id)
        ).fetchone()
    if not report:
        abort(404)
    return redirect(build_forward_url(report["url"], report["assigned_vin"]))


@app.route("/admin/customers/<int:customer_id>/check-payment", methods=["POST"])
def admin_check_payment(customer_id):
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response
    order = store.pending_order(customer_id)
    if order and request.form.get("order_id") == order["id"]:
        try:
            checkout = stripe_payload(stripe.checkout.Session.retrieve(order["stripe_session_id"]))
            if request.form.get("action") == "cancel" and checkout["status"] == "open":
                checkout = expire_checkout(checkout["id"]) or stripe_payload(
                    stripe.checkout.Session.retrieve(checkout["id"])
                )
            status = sync_bundle_checkout(checkout)
            flash(f"Stripe checkout status: {status or 'unmatched'}.")
        except stripe_errors.StripeError:
            flash("Couldn’t reach Stripe. Please try again.")
    return redirect(url_for("admin_customer", customer_id=customer_id))


@app.route("/admin/links/<link_status>")
def admin_links(link_status):
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response

    if link_status not in {"available", "used"}:
        abort(404)

    conn = get_db_connection()
    if link_status == "used":
        rows = conn.execute(
            """
            SELECT id, url, stripe_session_id, assigned_at, assigned_vin
            FROM links
            WHERE status = 'used'
            ORDER BY assigned_at DESC, id DESC
            LIMIT 20
            """
        ).fetchall()
        title = "Last 20 used links"
        description = "The most recently assigned links, newest first."
    else:
        rows = conn.execute(
            """
            SELECT id, url, stripe_session_id, assigned_at, assigned_vin
            FROM links
            WHERE status = 'unused'
            ORDER BY id ASC
            """
        ).fetchall()
        title = "All available links"
        description = "Every link currently ready for a future paid order."
    conn.close()

    return render_template(
        "admin_links.html",
        rows=rows,
        link_status=link_status,
        title=title,
        description=description,
    )


@app.route("/admin/add-links", methods=["POST"])
def admin_add_links():
    redirect_response = require_admin()
    if redirect_response:
        return redirect_response

    raw_links = request.form.get("links", "")
    lines = [normalize_link_url(line) for line in raw_links.splitlines()]
    cleaned_links = [line for line in lines if line]

    if not cleaned_links:
        return redirect(url_for("admin", message="Paste at least one link."))
    if any(not safe_report_url(link) for link in cleaned_links):
        return redirect(url_for("admin", message="Each report link must be a complete HTTP or HTTPS URL."))

    with database(write=True) as conn:
        existing = {row["url"] for row in conn.execute("SELECT url FROM links")}
        new_links = [link for link in dict.fromkeys(cleaned_links) if link not in existing]
        conn.executemany("INSERT INTO links (url, status) VALUES (?, 'unused')", [(link,) for link in new_links])

    skipped = len(cleaned_links) - len(new_links)
    note = f" Skipped {skipped} duplicate(s)." if skipped else ""

    return redirect(
        url_for("admin", message=f"Added {len(new_links)} new link(s).{note}")
    )


# ---------------- RUN ----------------
if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5001, debug=True)
