"""SQLite storage for storefront settings, accounts, and report bundles."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
import sqlite3
import time
from zoneinfo import ZoneInfo

from holiday_calendar import promotion_schedule


DATABASE_PATH = Path(os.getenv("DATABASE_PATH", Path(__file__).resolve().parent / "links.db"))
PROMOTION_TIMEZONE = ZoneInfo("America/New_York")
PROMOTION_MODES = {"manual", "automatic"}
REPORT_ACCESS_DAYS = 14
REPORT_WARNING_DAYS = 10
PROMOTION_THEMES = {
    "classic": "Classic",
    "winter": "Winter Snow",
    "new-year": "New Year's Day",
    "mlk": "Martin Luther King Jr. Day",
    "presidents-day": "Presidents Day",
    "memorial-day": "Memorial Day",
    "juneteenth": "Juneteenth",
    "independence-day": "Independence Day",
    "labor-day": "Labor Day",
    "columbus-day": "Columbus Day / Indigenous Peoples' Day",
    "veterans-day": "Veterans Day",
    "thanksgiving": "Thanksgiving",
    "christmas": "Christmas",
    "valentines": "Valentine's Day",
    "st-patricks": "St. Patrick's Day",
    "easter": "Easter",
    "halloween": "Halloween",
    "black-friday": "Black Friday",
    "cyber-monday": "Cyber Monday",
}
PROMOTION_ANIMATIONS = {
    "auto": "Match the holiday theme",
    "none": "No animation",
    "snow": "Snowfall",
    "shimmer": "Gold sweep",
    "confetti": "Confetti",
    "fireworks": "Fireworks",
    "hearts": "Floating hearts",
    "leaves": "Drifting autumn leaves",
    "sparkles": "Sparkles",
    "glow": "Soft glow",
}
PROMOTION_PALETTES = {
    "auto": "Match the holiday theme",
    "ice": "Ice blue",
    "gold": "Black and gold",
    "evergreen": "Evergreen",
    "rose": "Rose",
    "violet": "Violet",
    "patriot": "Red, white, and blue",
    "amber": "Autumn amber",
}
THEME_EFFECTS = dict.fromkeys(PROMOTION_THEMES, "glow")
THEME_EFFECTS.update({
    "classic": "none",
    "winter": "snow",
    "christmas": "snow",
    "new-year": "confetti",
    "independence-day": "fireworks",
    "black-friday": "shimmer",
    "cyber-monday": "sparkles",
    "valentines": "hearts",
    "st-patricks": "sparkles",
    "easter": "confetti",
    "halloween": "sparkles",
    "thanksgiving": "leaves",
    "columbus-day": "leaves",
    "labor-day": "confetti",
})
CARTRUSTAI_AD = {
    "label": "Free AI report review",
    "title": "Make your report easier to understand",
    "text": "After purchase, upload your report PDF to CarTrustAI for free AI-powered risk and buyer guidance.",
    "url": "https://www.cartrustai.com",
    "button": "Preview the free AI review",
    "theme": "classic",
    "price": "",
}
AD_FIELDS = {"label": 40, "title": 80, "text": 240, "url": 2048, "button": 48, "price": 40}
DEFAULT_SETTINGS = {
    "bundle_enabled": "0",
    "bundle_title": "Holiday report bundle",
    "bundle_quantity": "10",
    "bundle_price": "3999",
    "bundle_revision": "initial",
    "bundle_theme": "winter",
    "bundle_schedule": "manual",
    "bundle_animation": "auto",
    "bundle_palette": "auto",
    "bundle_description": "",
    "member_enabled": "1",
    "member_title": "Member report pack",
    "member_quantity": "3",
    "member_price": "1299",
    "member_revision": "initial",
    "member_theme": "classic",
    "member_animation": "auto",
    "member_palette": "auto",
    "member_description": "",
    "cartrustai_enabled": "1",
    "ad_source": "cartrustai",
    "ad_style_theme": "",
    "ad_animation": "auto",
    "ad_palette": "auto",
    **{f"ad_{key}": value for key, value in CARTRUSTAI_AD.items()},
}
BUNDLE_KEYS = ("member", "bundle")


def get_db_connection():
    conn = sqlite3.connect(DATABASE_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def database(write=False):
    conn = get_db_connection()
    try:
        with conn:
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def report_access(assigned_at, now=None):
    """Derive customer portal access from the recorded redemption time."""
    try:
        assigned = datetime.fromisoformat((assigned_at or "").replace("Z", "+00:00"))
    except ValueError:
        return {"expires_at": None, "expired": False, "expiring_soon": False, "available": True}
    if assigned.tzinfo is None:
        assigned = assigned.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc) if now is None else now
    expires = assigned + timedelta(days=REPORT_ACCESS_DAYS)
    expired = now >= expires
    return {
        "expires_at": expires.astimezone(timezone.utc).isoformat(timespec="seconds"),
        "expired": expired,
        "expiring_soon": not expired and now >= assigned + timedelta(days=REPORT_WARNING_DAYS),
        "available": not expired,
    }


def init_commerce(conn):
    conn.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS bundle_orders (
            id TEXT PRIMARY KEY,
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            title TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            amount_cents INTEGER NOT NULL,
            stripe_session_id TEXT NOT NULL UNIQUE,
            checkout_url TEXT NOT NULL,
            status TEXT NOT NULL CHECK(status IN ('pending', 'paid', 'expired')),
            created_at TEXT NOT NULL,
            paid_at TEXT,
            expires_at INTEGER NOT NULL
        )
    """)
    link_columns = {row["name"] for row in conn.execute("PRAGMA table_info(links)")}
    if "bundle_order_id" not in link_columns:
        conn.execute("ALTER TABLE links ADD COLUMN bundle_order_id TEXT REFERENCES bundle_orders(id)")
    if "report_hidden_at" not in link_columns:
        conn.execute("ALTER TABLE links ADD COLUMN report_hidden_at TEXT")
    # Older bundle orders held specific unused links. Only redeemed links
    # stay attached to an order. Single-report checkout holds are separate.
    conn.execute("""
        UPDATE links SET status='unused', bundle_order_id=NULL, stripe_session_id=NULL
        WHERE status='reserved' AND bundle_order_id IS NOT NULL
    """)
    customer_columns = {row["name"] for row in conn.execute("PRAGMA table_info(customers)")}
    if "status" not in customer_columns:
        conn.execute(
            "ALTER TABLE customers ADD COLUMN status TEXT NOT NULL DEFAULT 'active' "
            "CHECK(status IN ('active', 'suspended', 'archived'))"
        )
    if "session_version" not in customer_columns:
        conn.execute("ALTER TABLE customers ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS customer_admin_events (
            id INTEGER PRIMARY KEY,
            customer_id INTEGER NOT NULL REFERENCES customers(id),
            action TEXT NOT NULL,
            report_id INTEGER REFERENCES links(id),
            created_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS customer_admin_event_history ON customer_admin_events(customer_id, id)")
    conn.execute("CREATE INDEX IF NOT EXISTS links_bundle_order ON links(bundle_order_id)")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS report_open_activity (
            report_id INTEGER PRIMARY KEY REFERENCES links(id),
            open_count INTEGER NOT NULL,
            last_opened_at TEXT NOT NULL
        )
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS customer_order_history ON bundle_orders(customer_id, created_at)")
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS one_pending_bundle_per_customer
        ON bundle_orders(customer_id) WHERE status = 'pending'
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS login_attempts (
            email TEXT PRIMARY KEY,
            attempts INTEGER NOT NULL,
            expires_at INTEGER NOT NULL
        )
    """)


def session_secret():
    configured = os.getenv("FLASK_SECRET_KEY")
    if configured and configured != "change-this-admin-secret":
        return configured
    with database(write=True) as conn:
        conn.execute(
            "INSERT OR IGNORE INTO settings(key, value) VALUES ('session_secret', ?)",
            (secrets.token_hex(32),),
        )
        return conn.execute("SELECT value FROM settings WHERE key='session_secret'").fetchone()[0]


def offer_settings(conn):
    settings = DEFAULT_SETTINGS.copy()
    for row in conn.execute("SELECT key, value FROM settings WHERE key != 'session_secret'"):
        if row["key"] in settings:
            settings[row["key"]] = row["value"]
    return settings


def promotion_today():
    return datetime.now(PROMOTION_TIMEZONE).date()


def holiday_schedule(today=None):
    calendar = promotion_schedule(today if today is not None else promotion_today())
    return {
        key: {**event, "label": PROMOTION_THEMES[event["theme"]]} if event else None
        for key, event in calendar.items()
    }


def promotion_appearance(theme, animation, palette, fallback="classic"):
    if theme not in PROMOTION_THEMES:
        theme = fallback
    if animation not in PROMOTION_ANIMATIONS:
        animation = "auto"
    if palette not in PROMOTION_PALETTES:
        palette = "auto"
    return {
        "theme": theme,
        "theme_label": PROMOTION_THEMES[theme],
        "animation": animation,
        "effect": THEME_EFFECTS[theme] if animation == "auto" else animation,
        "palette": palette,
    }


def report_packs(settings, *, apply_schedule=False, today=None):
    schedule = settings["bundle_schedule"]
    if schedule not in PROMOTION_MODES:
        schedule = "manual"
    automatic = apply_schedule and schedule == "automatic"
    event = holiday_schedule(today)["active"] if automatic else None
    return {
        key: {
            "key": key,
            "enabled": settings[f"{key}_enabled"] == "1" and (
                key != "bundle" or not automatic or event is not None
            ),
            "title": settings[f"{key}_title"],
            "quantity": int(settings[f"{key}_quantity"]),
            "price": int(settings[f"{key}_price"]),
            "revision": settings[f"{key}_revision"],
            **promotion_appearance(
                event["theme"] if event and key == "bundle" else settings[f"{key}_theme"],
                settings[f"{key}_animation"],
                settings[f"{key}_palette"],
                fallback=DEFAULT_SETTINGS[f"{key}_theme"],
            ),
            "description": settings[f"{key}_description"],
            "schedule": schedule if key == "bundle" else "manual",
        }
        for key in BUNDLE_KEYS
    }


def ad_settings(settings):
    source = settings["ad_source"]
    fields = (
        {key: settings[f"ad_{key}"] for key in AD_FIELDS}
        if source == "custom" else CARTRUSTAI_AD.copy()
    )
    # Preserve the theme of older custom ads until an explicit style is saved.
    theme = settings["ad_style_theme"] or (settings["ad_theme"] if source == "custom" else "classic")
    appearance = promotion_appearance(theme, settings["ad_animation"], settings["ad_palette"])
    return {**fields, **appearance, "source": source}


def available_count(conn):
    return conn.execute("SELECT COUNT(*) FROM links WHERE status='unused'").fetchone()[0]


def first_available_report(conn, valid_url):
    available = conn.execute("SELECT id, url FROM links WHERE status='unused' ORDER BY id")
    return next((row for row in available if valid_url(row["url"])), None)


def save_settings(conn, values):
    conn.executemany(
        """
        INSERT INTO settings (key, value) VALUES (?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value
        """,
        values.items(),
    )


def record_login_attempt(email):
    now = int(time.time())
    with database(write=True) as conn:
        conn.execute("DELETE FROM login_attempts WHERE expires_at <= ?", (now,))
        row = conn.execute("SELECT attempts FROM login_attempts WHERE email=?", (email,)).fetchone()
        if row and row["attempts"] >= 10:
            return False
        conn.execute(
            """
            INSERT INTO login_attempts(email, attempts, expires_at) VALUES (?, 1, ?)
            ON CONFLICT(email) DO UPDATE SET attempts=attempts+1
            """,
            (email, now + 900),
        )
    return True


def pending_order(customer_id):
    with database() as conn:
        return conn.execute(
            "SELECT * FROM bundle_orders WHERE customer_id=? AND status='pending'", (customer_id,)
        ).fetchone()


def valid_customer_session(conn, customer):
    return conn.execute(
        "SELECT 1 FROM customers WHERE id=? AND status='active' AND session_version=?",
        (customer["id"], customer["session_version"]),
    ).fetchone() is not None


def log_customer_action(conn, customer_id, action, report_id=None):
    conn.execute(
        "INSERT INTO customer_admin_events(customer_id, action, report_id, created_at) VALUES (?, ?, ?, ?)",
        (customer_id, action, report_id, utc_now()),
    )


def reserve_single(checkout_id, valid_url):
    with database(write=True) as conn:
        link = first_available_report(conn, valid_url)
        if link is None:
            return False
        conn.execute("UPDATE links SET status='reserved', stripe_session_id=? WHERE id=?", (checkout_id, link["id"]))
        return True


def release_single(checkout_id):
    with database(write=True) as conn:
        conn.execute(
            "UPDATE links SET status='unused', stripe_session_id=NULL "
            "WHERE status='reserved' AND bundle_order_id IS NULL AND stripe_session_id=?",
            (checkout_id,),
        )


def fulfill_single(checkout, valid_url):
    checkout_id = checkout["id"]
    metadata = checkout.get("metadata") or {}
    with database(write=True) as conn:
        link = conn.execute(
            """
            SELECT id, url, status, assigned_vin FROM links
            WHERE stripe_session_id=? AND bundle_order_id IS NULL AND status IN ('used', 'reserved')
            ORDER BY status='used' DESC, id LIMIT 1
            """, (checkout_id,)
        ).fetchone()
        if link and link["status"] == "used":
            return link
        if not link and metadata.get("reserved_checkout") != "1":
            link = first_available_report(conn, valid_url)
        if not link or not valid_url(link["url"]):
            return None
        vin = metadata.get("vin", "")
        conn.execute(
            "UPDATE links SET status='used', stripe_session_id=?, assigned_at=?, assigned_vin=? WHERE id=?",
            (checkout_id, utc_now(), vin, link["id"]),
        )
        return {"url": link["url"], "assigned_vin": vin}


def create_bundle_order(customer, order_id, pack, checkout):
    quantity = pack["quantity"]
    with database(write=True) as conn:
        if not valid_customer_session(conn, customer):
            return "Your account changed. Sign in again before checking out."
        customer_id = customer["id"]
        current = report_packs(offer_settings(conn), apply_schedule=True)[pack["key"]]
        if not current["enabled"] or current["revision"] != pack["revision"]:
            return "The offer changed. Review the latest price before checking out."
        if conn.execute(
            "SELECT 1 FROM bundle_orders WHERE customer_id=? AND status='pending'", (customer_id,)
        ).fetchone():
            return "You already have a checkout in progress. Open My Reports to resume it."
        if available_count(conn) < quantity:
            return "There aren’t enough reports available for this bundle right now."
        conn.execute(
            """
            INSERT INTO bundle_orders
                (id, customer_id, title, quantity, amount_cents, stripe_session_id,
                 checkout_url, status, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
            """,
            (
                order_id, customer_id, pack["title"], quantity,
                pack["price"], checkout["id"], checkout["url"],
                utc_now(), checkout["expires_at"],
            ),
        )
    return None


def sync_bundle(checkout):
    metadata = checkout.get("metadata") or {}
    if metadata.get("type") != "vin_bundle":
        return None
    checkout_status = checkout.get("status")
    with database(write=True) as conn:
        order = conn.execute(
            "SELECT * FROM bundle_orders WHERE id=? AND stripe_session_id=?",
            (metadata.get("order_id"), checkout.get("id")),
        ).fetchone()
        if order is None:
            return None
        if order["status"] != "pending":
            return order["status"]
        if checkout_status == "complete" and checkout.get("payment_status") == "paid":
            if (
                checkout.get("mode") != "payment"
                or checkout.get("currency") != "usd"
                or checkout.get("amount_total") != order["amount_cents"]
            ):
                raise ValueError("Bundle payment does not match the stored order.")
            conn.execute(
                "UPDATE bundle_orders SET status='paid', paid_at=? WHERE id=?",
                (utc_now(), order["id"]),
            )
            return "paid"
        if checkout_status == "expired" and checkout.get("payment_status") == "unpaid":
            conn.execute("UPDATE bundle_orders SET status='expired' WHERE id=?", (order["id"],))
            return "expired"
    return "pending"


def order_history(conn, customer_id):
    return conn.execute(
        """
        SELECT bundle_orders.*,
            (SELECT COUNT(*) FROM links WHERE bundle_order_id=bundle_orders.id AND status='used') AS used
        FROM bundle_orders WHERE customer_id=? ORDER BY created_at DESC, id DESC
        """,
        (customer_id,),
    ).fetchall()


def claim_report(customer, vin, valid_url):
    with database(write=True) as conn:
        if not valid_customer_session(conn, customer):
            return None, "Sign in again to use your report credits."
        report = conn.execute(
            """
            SELECT links.id, links.report_hidden_at, links.assigned_at
            FROM links JOIN bundle_orders ON links.bundle_order_id=bundle_orders.id
            WHERE bundle_orders.customer_id=? AND bundle_orders.status='paid'
            AND links.status='used' AND links.assigned_vin=?
            ORDER BY links.report_hidden_at IS NOT NULL, links.id LIMIT 1
            """,
            (customer["id"], vin),
        ).fetchone()
        if report:
            if report["report_hidden_at"]:
                return None, "This report is unavailable. Contact support if you need access."
            if report_access(report["assigned_at"])["expired"]:
                return None, "This VIN’s report expired. You can still see it in Used History. No credit was used."
            return report["id"], None

        order = conn.execute(
            """
            SELECT id, stripe_session_id FROM bundle_orders
            WHERE customer_id=? AND status='paid' AND quantity > (
                SELECT COUNT(*) FROM links WHERE bundle_order_id=bundle_orders.id AND status='used'
            )
            ORDER BY paid_at, created_at, id LIMIT 1
            """,
            (customer["id"],),
        ).fetchone()
        if not order:
            return None, "You don’t have any report credits left."
        link = first_available_report(conn, valid_url)
        if not link:
            return None, "Reports are temporarily out of stock. Your credits are still available. Please try again after we restock."

        conn.execute(
            """
            UPDATE links SET status='used', assigned_vin=?, assigned_at=?,
                             stripe_session_id=?, bundle_order_id=?
            WHERE id=?
            """,
            (vin, utc_now(), order["stripe_session_id"], order["id"], link["id"]),
        )
        return link["id"], None


def record_report_open(conn, report_id):
    conn.execute(
        """
        INSERT INTO report_open_activity(report_id, open_count, last_opened_at) VALUES (?, 1, ?)
        ON CONFLICT(report_id) DO UPDATE SET open_count=open_count+1,
            last_opened_at=excluded.last_opened_at
        """,
        (report_id, utc_now()),
    )
