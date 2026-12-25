"""SQLite storage for storefront settings, accounts, and report bundles."""

from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import secrets
import sqlite3
import time


DATABASE_PATH = Path(os.getenv("DATABASE_PATH", Path(__file__).resolve().parent / "links.db"))
DEFAULT_SETTINGS = {
    "bundle_enabled": "0",
    "bundle_title": "Holiday report bundle",
    "bundle_quantity": "10",
    "bundle_price": "3999",
    "bundle_revision": "initial",
    "member_enabled": "1",
    "member_title": "Member report pack",
    "member_quantity": "3",
    "member_price": "1299",
    "member_revision": "initial",
    "cartrustai_enabled": "1",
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


def report_packs(settings):
    return {
        key: {
            "key": key,
            "enabled": settings[f"{key}_enabled"] == "1",
            "title": settings[f"{key}_title"],
            "quantity": int(settings[f"{key}_quantity"]),
            "price": int(settings[f"{key}_price"]),
            "revision": settings[f"{key}_revision"],
        }
        for key in BUNDLE_KEYS
    }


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
        current = report_packs(offer_settings(conn))[pack["key"]]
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
            SELECT links.id, links.report_hidden_at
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
