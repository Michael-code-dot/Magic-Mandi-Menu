import os
import re
import io
import csv
import json
import gzip
import base64
import time
import atexit
import secrets
import threading
import calendar
from functools import wraps, lru_cache
from urllib.parse import quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation

from dotenv import load_dotenv
load_dotenv()

from flask import (
    Flask, render_template, request, redirect, g, session, url_for,
    make_response, Response, jsonify, render_template_string, flash
)
from flask_wtf import CSRFProtect
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from werkzeug.security import check_password_hash, generate_password_hash
import mysql.connector
from mysql.connector import pooling

app = Flask(__name__)
# Live template reloading only on your own computer (Render sets RENDER=true).
app.config["TEMPLATES_AUTO_RELOAD"] = os.getenv("RENDER") is None
app.config["MAX_CONTENT_LENGTH"] = 14 * 1024 * 1024     # reject uploads bigger than this
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 604800

# ---------------------------------------------------------------------------
# Required configuration. The app refuses to start if any of these are
# missing, instead of silently falling back to something insecure.
#
# ADMIN_PASSWORD_HASH / DEBASA_ADMIN_PASSWORD_HASH are password HASHES, not
# plaintext passwords. Generate them with generate_password_hash.py and put
# the output in your .env file / host's environment variable settings.
# ---------------------------------------------------------------------------
app.secret_key = os.getenv("FLASK_SECRET_KEY")
if not app.secret_key:
    raise RuntimeError(
        "FLASK_SECRET_KEY is not set. Generate one with:\n"
        '  python -c "import secrets; print(secrets.token_hex(32))"'
    )

ADMIN_PASSWORD_HASH = os.getenv("ADMIN_PASSWORD_HASH")
if not ADMIN_PASSWORD_HASH:
    raise RuntimeError(
        "ADMIN_PASSWORD_HASH is not set. Generate it with generate_password_hash.py"
    )

DEBASA_ADMIN_PASSWORD_HASH = os.getenv("DEBASA_ADMIN_PASSWORD_HASH")
if not DEBASA_ADMIN_PASSWORD_HASH:
    raise RuntimeError(
        "DEBASA_ADMIN_PASSWORD_HASH is not set. Generate it with generate_password_hash.py"
    )

# CSRF protection on every POST/PUT/PATCH/DELETE form. Every <form> in the
# templates needs: <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
csrf = CSRFProtect(app)

# Rate limiting, keyed by IP. No global default — applied explicitly to the
# two login routes below so brute-forcing the password is no longer free.
limiter = Limiter(get_remote_address, app=app, default_limits=[])

# ---------------------------------------------------------------------------
# Caches. Most scans are served straight from memory and never touch the
# database. Run gunicorn with ONE worker (several threads) so these caches
# are shared by every request and disabling the menu takes effect instantly.
# ---------------------------------------------------------------------------
MENU_CACHE = {"data": None, "timestamp": 0}
CACHE_DURATION = 60

SETTINGS_CACHE = {"data": None, "timestamp": 0}
SETTINGS_CACHE_SECONDS = 10

PAGE_CACHE = {}            # table key -> (timestamp, finished html)
PAGE_CACHE_SECONDS = 30
PAGE_CACHE_MAX = 200
CACHE_LOCK = threading.Lock()
STALE_PAGES = {}           # table key -> last good html, kept (even if old) for when the database is down
DB_DOWN_UNTIL = 0.0        # after a database failure, serve the saved page for a few seconds instead of retrying


SPECIAL_CACHE = {}              # restaurant id -> (time, special or None)
RESTAURANT_CACHE = {}           # slug -> (time, restaurant row or None)
TENANT_MENU_CACHE = {}          # restaurant id -> (time, dishes)


def invalidate_caches():
    """Call after any change to the menu or to the menu on/off switch."""
    MENU_CACHE["data"] = None
    SETTINGS_CACHE["data"] = None
    SPECIAL_CACHE.clear()
    RESTAURANT_CACHE.clear()
    TENANT_MENU_CACHE.clear()
    PAGE_CACHE.clear()

# Your WhatsApp number for the menu footer, digits only with the country code
# (Kenya: 2547XXXXXXXX, no + and no spaces). Set it as WHATSAPP_NUMBER in Render.
def _wa_number():
    n = re.sub(r"\D", "", os.getenv("WHATSAPP_NUMBER", "")
               or os.getenv("CONTACT_PHONE", "0759971119"))
    if n.startswith("0") and len(n) == 10:
        n = "254" + n[1:]
    return n


WHATSAPP_NUMBER = _wa_number()

DB_CONFIG = {
    "host": os.getenv("MYSQLHOST", "gateway01.us-east-1.prod.aws.tidbcloud.com"),
    "user": os.getenv("MYSQLUSER", "QxqMnupXAmoRSjG.root"),
    "password": os.getenv("MYSQLPASSWORD"),
    "database": os.getenv("MYSQLDATABASE", "magicmandi"),
    "port": int(os.getenv("MYSQLPORT", 4000)),
    "ssl_disabled": False,
    "connection_timeout": 5,   # never hang for minutes when the database is slow or waking up
}


def init_db():
    """Create tables if they don't exist. Runs once at startup, not per request."""
    db = mysql.connector.connect(**DB_CONFIG)
    cursor = db.cursor()

    # Existing menu table — preserve existing menu data
    cursor.execute('''CREATE TABLE IF NOT EXISTS menu (
        id INT AUTO_INCREMENT PRIMARY KEY,
        name VARCHAR(255),
        category VARCHAR(100),
        description TEXT,
        price DECIMAL(10,2),
        image VARCHAR(255)
    )''')

    # DEBASA QR: Restaurant menu access control
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS debasa_qr_settings (
            id INT PRIMARY KEY,
            restaurant_name VARCHAR(255) NOT NULL,
            menu_enabled BOOLEAN NOT NULL DEFAULT TRUE
        )
    """)

    cursor.execute("""
        INSERT IGNORE INTO debasa_qr_settings
            (id, restaurant_name, menu_enabled)
        VALUES (1, 'Magic Mandi and Grill Hotel', TRUE)
    """)

    # DEBASA QR: Hotel subscription records
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS debasa_subscription (
            id INT AUTO_INCREMENT PRIMARY KEY,
            customer_name VARCHAR(255) NOT NULL,
            monthly_fee DECIMAL(10,2) NOT NULL DEFAULT 1000.00,
            start_date DATE NOT NULL,
            expiry_date DATE NOT NULL,
            grace_days INT NOT NULL DEFAULT 7,
            status VARCHAR(30) NOT NULL DEFAULT 'active',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                ON UPDATE CURRENT_TIMESTAMP
        )
    ''')

    # DEBASA QR: Subscription payment history
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS debasa_subscription_payments (
            id INT AUTO_INCREMENT PRIMARY KEY,
            subscription_id INT NOT NULL,
            amount DECIMAL(10,2) NOT NULL,
            payment_date DATE NOT NULL,
            payment_reference VARCHAR(150) NOT NULL,
            confirmed_by VARCHAR(100) NOT NULL DEFAULT 'admin',
            notes TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,

            CONSTRAINT fk_debasa_subscription_payment
                FOREIGN KEY (subscription_id)
                REFERENCES debasa_subscription(id)
                ON DELETE RESTRICT,

            UNIQUE KEY unique_payment_reference (payment_reference)
        )
    ''')

    # DEBASA QR: anonymous QR-scan log (no names, phone numbers or IPs)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS menu_scans (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            scanned_at DATETIME NOT NULL,
            table_no VARCHAR(10) NULL,
            visitor_id CHAR(16) NOT NULL,
            is_new TINYINT(1) NOT NULL DEFAULT 1,
            device VARCHAR(20) NULL,
            os VARCHAR(20) NULL,
            browser VARCHAR(20) NULL,
            INDEX idx_scanned_at (scanned_at),
            INDEX idx_visitor (visitor_id)
        )
    ''')

    # DEBASA QR: anonymous customer ratings (1-5 stars + optional short comment)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS menu_ratings (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            rated_at DATETIME NOT NULL,
            visitor_id CHAR(16) NOT NULL,
            stars TINYINT NOT NULL,
            comment VARCHAR(300) NULL,
            table_no VARCHAR(10) NULL,
            INDEX idx_rated_at (rated_at),
            INDEX idx_rating_visitor (visitor_id)
        )
    ''')

    # DEBASA QR: anonymous feature events (e.g. who opened the AR menu)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS menu_events (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            event_at DATETIME NOT NULL,
            visitor_id CHAR(16) NOT NULL,
            kind VARCHAR(20) NOT NULL,
            table_no VARCHAR(10) NULL,
            INDEX idx_event_at (event_at),
            INDEX idx_event_kind (kind, event_at)
        )
    ''')

    # Today's special banner (one row) and the "finished for today" switch on dishes.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS menu_special (
            id INT PRIMARY KEY,
            title VARCHAR(80) NOT NULL DEFAULT '',
            details VARCHAR(200) NOT NULL DEFAULT '',
            price VARCHAR(30) NOT NULL DEFAULT '',
            active TINYINT(1) NOT NULL DEFAULT 0
        )
    ''')
    cursor.execute("INSERT IGNORE INTO menu_special (id) VALUES (1)")

    # More than one restaurant: each has a row here; its dishes carry restaurant_id.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS restaurants (
            id INT AUTO_INCREMENT PRIMARY KEY,
            slug VARCHAR(40) NOT NULL,
            name VARCHAR(80) NOT NULL,
            phone VARCHAR(20) NOT NULL DEFAULT '',
            logo VARCHAR(255) NOT NULL DEFAULT '',
            banner VARCHAR(255) NOT NULL DEFAULT '',
            enabled TINYINT(1) NOT NULL DEFAULT 1,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE KEY uq_restaurant_slug (slug)
        )
    ''')
    cursor.execute("INSERT IGNORE INTO restaurants (id, slug, name) VALUES (1, 'magic-mandi', 'Magic Mandi & Grill')")
    cursor.execute("SELECT COUNT(*) FROM information_schema.COLUMNS "
                   "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'menu' AND COLUMN_NAME = 'restaurant_id'")
    if not cursor.fetchone()[0]:
        cursor.execute("ALTER TABLE menu ADD COLUMN restaurant_id INT NOT NULL DEFAULT 1")
        cursor.execute("ALTER TABLE menu ADD INDEX idx_menu_restaurant (restaurant_id)")
    cursor.execute("SELECT COUNT(*) FROM information_schema.COLUMNS "
                   "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'menu' AND COLUMN_NAME = 'sold_out'")
    if not cursor.fetchone()[0]:
        cursor.execute("ALTER TABLE menu ADD COLUMN sold_out TINYINT(1) NOT NULL DEFAULT 0")
    cursor.execute("SELECT COUNT(*) FROM information_schema.COLUMNS "
                   "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'debasa_qr_settings' AND COLUMN_NAME = 'menu_override'")
    if not cursor.fetchone()[0]:
        cursor.execute("ALTER TABLE debasa_qr_settings ADD COLUMN menu_override TINYINT(1) NOT NULL DEFAULT 0")
    cursor.execute("SELECT COUNT(*) FROM information_schema.COLUMNS "
                   "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'debasa_qr_settings' AND COLUMN_NAME = 'main_subscription_id'")
    if not cursor.fetchone()[0]:
        cursor.execute("ALTER TABLE debasa_qr_settings ADD COLUMN main_subscription_id INT NULL")
    cursor.execute("SELECT COUNT(*) FROM information_schema.COLUMNS "
                   "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'menu_special' AND COLUMN_NAME = 'image'")
    if not cursor.fetchone()[0]:
        cursor.execute("ALTER TABLE menu_special ADD COLUMN image VARCHAR(255) NOT NULL DEFAULT ''")

    def _col(tbl, col, ddl):
        cursor.execute("SELECT COUNT(*) FROM information_schema.COLUMNS "
                       "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s", (tbl, col))
        if not cursor.fetchone()[0]:
            cursor.execute("ALTER TABLE %s ADD COLUMN %s %s" % (tbl, col, ddl))
    _col("debasa_subscription", "phone", "VARCHAR(20) NOT NULL DEFAULT ''")
    _col("debasa_subscription", "portal_token", "VARCHAR(40) NOT NULL DEFAULT ''")
    _col("debasa_qr_settings", "google_review_url", "VARCHAR(500) NOT NULL DEFAULT ''")
    _col("restaurants", "google_review_url", "VARCHAR(500) NOT NULL DEFAULT ''")
    _col("restaurants", "admin_pass_hash", "VARCHAR(255) NOT NULL DEFAULT ''")
    _col("restaurants", "theme", "VARCHAR(20) NOT NULL DEFAULT ''")
    _col("debasa_subscription", "restaurant_id", "INT NOT NULL DEFAULT 0")
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tenant_scans (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            restaurant_id INT NOT NULL,
            scanned_at DATETIME NOT NULL,
            table_no VARCHAR(10) NULL,
            visitor_id CHAR(16) NOT NULL,
            is_new TINYINT(1) NOT NULL DEFAULT 1,
            INDEX idx_ts_rest (restaurant_id, scanned_at)
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS tenant_ratings (
            id BIGINT AUTO_INCREMENT PRIMARY KEY,
            restaurant_id INT NOT NULL,
            rated_at DATETIME NOT NULL,
            visitor_id CHAR(16) NOT NULL,
            stars TINYINT NOT NULL,
            comment VARCHAR(300) NULL,
            table_no VARCHAR(10) NULL,
            INDEX idx_tr_rest (restaurant_id, rated_at)
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS signup_requests (
            id INT AUTO_INCREMENT PRIMARY KEY,
            hotel_name VARCHAR(80) NOT NULL,
            owner_name VARCHAR(80) NOT NULL,
            phone VARCHAR(20) NOT NULL,
            city VARCHAR(60) NOT NULL DEFAULT '',
            note VARCHAR(300) NOT NULL DEFAULT '',
            status VARCHAR(20) NOT NULL DEFAULT 'pending',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    db.commit()
    cursor.close()
    db.close()


init_db()

# Connection pool instead of opening/closing a fresh MySQL connection on
# every single request.
def _make_pool():
    # read/write timeouts stop a request from waiting for ~20 minutes on a connection
    # that TiDB has silently closed (that froze the site three times on 9-10 Dec).
    try:
        return pooling.MySQLConnectionPool(
            pool_name="magic_mandi_pool", pool_size=10,
            read_timeout=15, write_timeout=15, **DB_CONFIG)
    except (TypeError, AttributeError, ValueError):
        app.logger.warning("This mysql-connector version has no read_timeout; running without it")
        return pooling.MySQLConnectionPool(
            pool_name="magic_mandi_pool", pool_size=10, **DB_CONFIG)


db_pool = _make_pool()

POOL_IDLE_PING_SECONDS = 30


def get_pool_conn():
    """A pooled connection that is checked first if it has been idle for a while,
    so a connection that TiDB closed is replaced instead of hanging the request."""
    conn = db_pool.get_connection()
    try:
        raw = getattr(conn, "_cnx", None) or conn
        now = time.time()
        if now - getattr(raw, "_mm_last", 0) > POOL_IDLE_PING_SECONDS:
            try:
                conn.ping(reconnect=True, attempts=2, delay=0)
            except Exception:
                app.logger.warning("Pooled DB connection was dead; reconnecting")
                try:
                    conn.reconnect(attempts=2, delay=0)
                except Exception:
                    pass
        raw._mm_last = now
    except Exception:
        pass
    return conn


def get_db():
    if 'db' not in g:
        g.db = get_pool_conn()
    return g.db


@app.teardown_appcontext
def close_db(exception=None):
    db = g.pop('db', None)
    if db is not None and db.is_connected():
        db.close()


# ---------------------------------------------------------------------------
# Scan analytics. Each visit is put in a small in-memory buffer (no database
# work during the request) and written to MySQL in one batch every 15 seconds.
# Nothing personal is stored: no names, no phone numbers, no IP addresses --
# only the time, table number, device type and a random anonymous visitor id
# kept in a cookie.
#
# Only scans that come from a table QR code (the link has ?table=N) are
# recorded. Opening the plain menu link -- for example you testing on your
# own laptop or phone -- is NOT counted.
# ---------------------------------------------------------------------------
KENYA_TZ = timezone(timedelta(hours=3))      # East Africa Time, no daylight saving


def now_local():
    return datetime.now(KENYA_TZ).replace(tzinfo=None)


BOT_RE = re.compile(
    r"bot|crawl|spider|slurp|uptime|monitor|curl|wget|python-requests|"
    r"httpclient|headless|facebookexternalhit|lighthouse",
    re.I,
)

SCAN_BUFFER = []
SCAN_BUFFER_MAX = 5000
SCAN_LOCK = threading.Lock()
LAST_SEEN = {}
SCAN_DEDUPE_SECONDS = 1800    # the same phone refreshing within 30 min = one scan


def parse_user_agent(ua):
    if re.search(r"iPad|Tablet", ua) or (
        "Android" in ua and "Mobi" not in ua
    ):
        device = "Tablet"
    elif re.search(r"Mobi|iPhone|iPod|Android", ua):
        device = "Mobile"
    else:
        device = "Desktop"

    if re.search(r"iPhone|iPad|iPod", ua):
        os_name = "iOS"
    elif "Android" in ua:
        os_name = "Android"
    elif "Windows" in ua:
        os_name = "Windows"
    elif re.search(r"Macintosh|Mac OS X", ua):
        os_name = "macOS"
    elif "CrOS" in ua:
        os_name = "ChromeOS"
    elif "Linux" in ua:
        os_name = "Linux"
    else:
        os_name = "Other"

    if "Instagram" in ua:
        browser = "Instagram"
    elif re.search(r"FBAN|FBAV", ua):
        browser = "Facebook"
    elif re.search(r"musical_ly|Bytedance|TikTok", ua):
        browser = "TikTok"
    elif "SamsungBrowser" in ua:
        browser = "Samsung"
    elif re.search(r"EdgA|Edg/|EdgiOS", ua):
        browser = "Edge"
    elif re.search(r"OPR/|Opera", ua):
        browser = "Opera"
    elif re.search(r"Firefox|FxiOS", ua):
        browser = "Firefox"
    elif re.search(r"CriOS|Chrome", ua):
        browser = "Chrome"
    elif "Safari" in ua:
        browser = "Safari"
    else:
        browser = "Other"

    return device, os_name, browser


def get_visitor():
    vid = request.cookies.get("mm_vid", "")
    if re.fullmatch(r"[0-9a-f]{16}", vid):
        return vid, False
    return secrets.token_hex(8), True


def track_scan(table, vid, is_new):
    try:
        ua = request.headers.get("User-Agent", "")
        if not ua or BOT_RE.search(ua):
            return

        # not a real guest view: browser prefetch, HEAD checks, or the owner logged in
        if request.method != "GET" or session.get("debasa_admin_logged_in"):
            return
        purpose = (request.headers.get("Sec-Purpose", "") + request.headers.get("Purpose", "")
                   + request.headers.get("X-Moz", "")).lower()
        if "prefetch" in purpose or "prerender" in purpose:
            return

        table_no = table if (table and table.isalnum() and len(table) <= 10) else None

        # Only real table-QR scans count. The plain menu link (no ?table=N) is
        # what you open when testing on your own laptop/phone, so it is ignored.
        if table_no is None:
            return

        now = time.time()
        key = (vid, table_no)

        with SCAN_LOCK:
            last = LAST_SEEN.get(key)
            if last and now - last < SCAN_DEDUPE_SECONDS:
                return
            LAST_SEEN[key] = now

            if len(LAST_SEEN) > 5000:
                cutoff = now - SCAN_DEDUPE_SECONDS
                for k in [k for k, v in LAST_SEEN.items() if v < cutoff]:
                    del LAST_SEEN[k]
                if len(LAST_SEEN) > 20000:
                    LAST_SEEN.clear()

            if len(SCAN_BUFFER) < SCAN_BUFFER_MAX:
                device, os_name, browser = parse_user_agent(ua)
                SCAN_BUFFER.append(
                    (now_local(), table_no, vid, 1 if is_new else 0,
                     device, os_name, browser)
                )
    except Exception:
        app.logger.exception("SCAN TRACKING FAILED")


TENANT_SCAN_BUFFER = []


def track_tenant_scan(rid, table, vid, is_new):
    """Count a guest opening a hotel's own menu (kept apart from the main menu's numbers)."""
    try:
        ua = request.headers.get("User-Agent", "")
        if not ua or BOT_RE.search(ua):
            return
        if request.method != "GET" or session.get("debasa_admin_logged_in"):
            return
        purpose = (request.headers.get("Sec-Purpose", "") + request.headers.get("Purpose", "")
                   + request.headers.get("X-Moz", "")).lower()
        if "prefetch" in purpose or "prerender" in purpose:
            return
        table_no = table if (table and table.isalnum() and len(table) <= 10) else None
        now = time.time()
        key = (vid, rid, table_no or "")
        with SCAN_LOCK:
            last = LAST_SEEN.get(key)
            if last and now - last < SCAN_DEDUPE_SECONDS:
                return
            LAST_SEEN[key] = now
            if len(TENANT_SCAN_BUFFER) < SCAN_BUFFER_MAX:
                TENANT_SCAN_BUFFER.append((rid, now_local(), table_no, vid, 1 if is_new else 0))
    except Exception:
        app.logger.exception("TENANT SCAN TRACKING FAILED")


def flush_tenant_scans():
    with SCAN_LOCK:
        rows = TENANT_SCAN_BUFFER[:]
        del TENANT_SCAN_BUFFER[:]
    if not rows:
        return
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        cur.executemany("INSERT INTO tenant_scans (restaurant_id, scanned_at, table_no, visitor_id, is_new) "
                        "VALUES (%s, %s, %s, %s, %s)", rows)
        conn.commit()
        cur.close()
    except Exception:
        app.logger.exception("TENANT SCAN FLUSH FAILED")
        with SCAN_LOCK:
            TENANT_SCAN_BUFFER[:0] = rows[:SCAN_BUFFER_MAX]
    finally:
        if conn is not None:
            conn.close()


def flush_scans():
    try:
        flush_tenant_scans()
    except Exception:
        app.logger.exception("TENANT FLUSH WRAPPER FAILED")
    with SCAN_LOCK:
        rows = SCAN_BUFFER[:]
        del SCAN_BUFFER[:]

    if not rows:
        return

    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        cur.executemany(
            """
            INSERT INTO menu_scans
                (scanned_at, table_no, visitor_id, is_new, device, os, browser)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            rows,
        )
        conn.commit()
        cur.close()
    except Exception:
        app.logger.exception("SCAN FLUSH FAILED")
        with SCAN_LOCK:
            SCAN_BUFFER[:0] = rows[:SCAN_BUFFER_MAX]
    finally:
        if conn is not None:
            conn.close()


def _flush_loop():
    while True:
        time.sleep(15)
        try:
            flush_scans()
        except Exception:
            app.logger.exception("SCAN FLUSH LOOP ERROR")


def seed_last_seen():
    """After a restart, remember who scanned in the last 30 minutes so the
    same phone is not counted twice just because the server restarted."""
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        now_dt = now_local()
        cur.execute(
            "SELECT visitor_id, table_no, MAX(scanned_at) FROM menu_scans "
            "WHERE scanned_at >= %s GROUP BY visitor_id, table_no",
            (now_dt - timedelta(seconds=SCAN_DEDUPE_SECONDS),),
        )
        t_now = time.time()
        with SCAN_LOCK:
            for vid_, tbl_, seen_ in cur.fetchall():
                LAST_SEEN[(vid_, tbl_ or "")] = t_now - (now_dt - seen_).total_seconds()
        cur.close()
    except Exception:
        app.logger.exception("SCAN SEED FAILED")
    finally:
        if conn is not None:
            conn.close()


seed_last_seen()
threading.Thread(target=_flush_loop, daemon=True).start()
atexit.register(flush_scans)


# Friendly anonymous names, so you can recognise a returning guest at a glance
# ("Golden Falcon #7F") without storing anything personal.
_ADJ = ["Golden", "Silver", "Crimson", "Amber", "Jade", "Royal", "Swift", "Brave",
        "Sunny", "Misty", "Cosmic", "Velvet", "Coral", "Ivory", "Ember", "Azure",
        "Lucky", "Noble", "Gentle", "Bright", "Wild", "Calm", "Bold", "Spicy"]
_ANIMAL = ["Falcon", "Lion", "Leopard", "Zebra", "Eagle", "Gazelle", "Cheetah", "Giraffe",
           "Rhino", "Flamingo", "Hippo", "Antelope", "Heron", "Panther", "Ibis", "Oryx",
           "Buffalo", "Hawk", "Crane", "Jackal", "Meerkat", "Parrot", "Lynx", "Tortoise"]


GUEST_NUM = {}


def refresh_guest_numbers():
    """Guest 1 is the first phone ever recorded, Guest 2 the next, and so on."""
    try:
        cur = get_db().cursor()
        try:
            cur.execute("SELECT visitor_id FROM menu_scans GROUP BY visitor_id ORDER BY MIN(id)")
            GUEST_NUM.clear()
            for i, (v,) in enumerate(cur.fetchall(), 1):
                GUEST_NUM[v] = i
        finally:
            cur.close()
    except Exception:
        app.logger.exception("GUEST NUMBERS FAILED")


def guest_name(vid):
    n = GUEST_NUM.get(vid)
    if n is None:
        try:
            n = int(vid[:4], 16) % 900 + 100
        except Exception:
            return "Guest"
    return f"Guest {n}"


@lru_cache(maxsize=32)
def gzip_html(html):
    """Compress a page once; the cached page is the same string every time."""
    return gzip.compress(html.encode("utf-8"), compresslevel=6)


# ---------------------------------------------------------------------------
# Payment page shown to the HOTEL STAFF (never to guests) whenever the menu is
# switched off. Your bank / M-Pesa details live in Render's Environment tab, not
# in the code, so they never end up in GitHub. All of these are optional:
#   PAY_BANK_NAME  PAY_BANK_BRANCH  PAY_BANK_ACCOUNT_NAME  PAY_BANK_ACCOUNT_NUMBER
#   PAY_BUSINESS_NUMBER   (defaults below are Stanbic Bank / 600100 / 0100017448007)
#   CONTACT_PHONE (defaults to 0759971119 if not set)
# ---------------------------------------------------------------------------
def render_payment_required():
    restaurant_name = "Your hotel"
    sub = None

    try:
        settings = get_menu_settings()
        if settings:
            restaurant_name = settings["restaurant_name"]

        cursor = get_db().cursor(dictionary=True)
        try:
            cursor.execute("""
                SELECT monthly_fee, expiry_date, grace_days, status
                FROM debasa_subscription
                ORDER BY expiry_date DESC, id DESC
                LIMIT 1
            """)
            row = cursor.fetchone()
        finally:
            cursor.close()

        if row:
            expired = row["expiry_date"] < date.today()
            status = (row["status"] or "pending").lower()
            if status == "pending":
                label = "Awaiting payment"
            elif expired:
                label = "Expired"
            else:
                label = status.capitalize()
            sub = {
                "monthly_fee": row["monthly_fee"],
                "expiry_date": row["expiry_date"],
                "expired": expired,
                "status_label": label,
            }
    except Exception:
        app.logger.exception("PAYMENT PAGE DATA FAILED")

    env = os.getenv
    pay = {
        "bank_name": env("PAY_BANK_NAME", "Stanbic Bank").strip(),
        "bank_branch": env("PAY_BANK_BRANCH", "").strip(),
        "bank_account_name": env("PAY_BANK_ACCOUNT_NAME", "").strip(),
        "bank_number": env("PAY_BANK_ACCOUNT_NUMBER", "0100017448007").strip(),
        "business_number": env("PAY_BUSINESS_NUMBER", "600100").strip(),
    }
    contact_phone = env("CONTACT_PHONE", "0759971119").strip()

    return render_template(
        "subscription_required.html",
        restaurant_name=restaurant_name,
        sub=sub,
        pay=pay,
        contact_phone=contact_phone,
    ), 403


# ---------------------------------------------------------------------------
# Auth decorators — replace the repeated "if not session.get(...)" checks
# that were copy-pasted at the top of every protected route.
# ---------------------------------------------------------------------------
def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get('admin_logged_in'):
            return redirect(url_for('admin_login'))
        return view(*args, **kwargs)
    return wrapped


def debasa_admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get('debasa_admin_logged_in'):
            return redirect(url_for('debasa_admin_login'))
        return view(*args, **kwargs)
    return wrapped


def staff_required(view):
    """Hotel staff (the /admin login) or the DEBASA owner can open this page."""
    @wraps(view)
    def wrapped(*args, **kwargs):
        if session.get('admin_logged_in') or session.get('debasa_admin_logged_in'):
            return view(*args, **kwargs)
        return redirect(url_for('admin_login'))
    return wrapped


def _norm_name(text):
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower().replace("&", "and"))


def _main_subscription_state(cursor, main_id, menu_name=""):
    """Does the subscription that runs the MAIN menu still allow it to be on?

    Returns (allowed, reason, subscription_id, expiry_date). Never raises: if anything
    is wrong, or there is no subscription record at all, the menu is NOT switched off.
    A "pending" subscription (not yet confirmed paid) does not switch the menu off either.
    """
    try:
        row = None
        cols = "id, status, start_date, expiry_date, grace_days"
        if main_id:
            cursor.execute("SELECT " + cols + " FROM debasa_subscription WHERE id = %s", (main_id,))
            row = cursor.fetchone()
        if not row:
            cursor.execute("SELECT " + cols + ", customer_name FROM debasa_subscription ORDER BY id ASC")
            rows = cursor.fetchall()
            want = _norm_name(menu_name)
            row = next((r for r in rows if want and _norm_name(r.get("customer_name")) == want), None)
            if row is None and rows:
                row = rows[0]
        if not row:
            return True, "", None, None
        status = (row["status"] or "pending").lower()
        expiry = row["expiry_date"]
        grace = int(row.get("grace_days") or 0)
        if status == "pending":
            return True, "", row["id"], expiry
        if status != "active":
            return False, "Subscription is " + status, row["id"], expiry
        if date.today() > expiry + timedelta(days=grace):
            return False, "Subscription expired on " + expiry.strftime("%d %b %Y"), row["id"], expiry
        return True, "", row["id"], expiry
    except Exception:
        app.logger.exception("MAIN SUBSCRIPTION CHECK FAILED")
        return True, "", None, None


def get_menu_settings():
    now = time.time()
    if (
        SETTINGS_CACHE["data"] is not None
        and now - SETTINGS_CACHE["timestamp"] < SETTINGS_CACHE_SECONDS
    ):
        return SETTINGS_CACHE["data"]

    cursor = get_db().cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT restaurant_name, menu_enabled, main_subscription_id, menu_override
            FROM debasa_qr_settings
            WHERE id = 1
        """)
        settings = cursor.fetchone()
        if settings:
            # The menu is on only if the owner switch is on AND the subscription is paid up.
            allowed, reason, sub_id, _exp = _main_subscription_state(cursor, settings.get("main_subscription_id"), settings.get("restaurant_name"))
            forced = bool(settings.get("menu_override"))
            settings["menu_enabled_manual"] = bool(settings["menu_enabled"])
            # on = owner switch on AND (subscription paid up OR the owner chose "turn on anyway")
            settings["menu_enabled"] = bool(settings["menu_enabled"]) and (allowed or forced)
            settings["sub_allowed"] = allowed
            settings["forced_on"] = bool(settings["menu_enabled"]) and not allowed and forced
            settings["auto_off_reason"] = "" if (allowed or forced) else reason
            settings["auto_reason_text"] = reason
            settings["sub_id"] = sub_id
    finally:
        cursor.close()

    SETTINGS_CACHE["data"] = settings
    SETTINGS_CACHE["timestamp"] = now
    return settings


def get_special(rid=1):
    """Today's special for a restaurant's menu banner, or None. Never breaks the menu page."""
    now = time.time()
    hit = SPECIAL_CACHE.get(rid)
    if hit and now - hit[0] < SETTINGS_CACHE_SECONDS:
        return hit[1]
    data = None
    try:
        cursor = get_db().cursor(dictionary=True)
        try:
            cursor.execute("SELECT title, details, price, image FROM menu_special WHERE id = %s AND active = 1", (rid,))
            row = cursor.fetchone()
        finally:
            cursor.close()
        if row and (row["title"] or "").strip():
            img = str(row.get("image") or "").strip()
            if not img:
                row["img"] = ""
            elif rid == 1 and not img.startswith("https://"):
                row["img"] = ("https://wsrv.nl/?url=cdn.jsdelivr.net/gh/Michael-code-dot/hotel-qr-redirect@main/image/"
                              + quote(img.lstrip("/")) + "&w=640&q=80&output=webp")
            else:
                row["img"] = _img_url(img)
            data = row
    except Exception:
        app.logger.exception("SPECIAL LOOKUP FAILED")
        return hit[1] if hit else None
    SPECIAL_CACHE[rid] = (now, data)
    return data


def get_menu():
    now = time.time()
    if (
        MENU_CACHE["data"] is not None
        and now - MENU_CACHE["timestamp"] < CACHE_DURATION
    ):
        return MENU_CACHE["data"]

    cursor = get_db().cursor(dictionary=True)
    try:
        cursor.execute("""
            SELECT id, name, category, description, price, image, sold_out
            FROM menu
            WHERE restaurant_id = 1
        """)
        menu = cursor.fetchall()
    finally:
        cursor.close()

    MENU_CACHE["data"] = menu
    MENU_CACHE["timestamp"] = now
    return menu


@app.route("/robots.txt")
def robots_txt():
    body = (
        "User-agent: *\n"
        "Allow: /\n"
        "Disallow: /admin\n"
        "Disallow: /debasa-admin\n"
        "Disallow: /api/\n\n"
        "Sitemap: " + request.url_root + "sitemap.xml\n"
    )
    return Response(body, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    root = request.url_root
    urls = [root]
    try:
        cur = get_db().cursor(dictionary=True)
        cur.execute("SELECT slug FROM restaurants WHERE id > 1 AND enabled = 1 ORDER BY id")
        for r in cur.fetchall():
            urls.append(root + "r/" + r["slug"])
        cur.close()
    except Exception:
        app.logger.exception("SITEMAP TENANTS FAILED")
    today_s = date.today().isoformat()
    xml = ['<?xml version="1.0" encoding="UTF-8"?>',
           '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">']
    for u in urls:
        xml.append("<url><loc>%s</loc><lastmod>%s</lastmod><changefreq>daily</changefreq></url>" % (u, today_s))
    xml.append("</urlset>")
    return Response("\n".join(xml), mimetype="application/xml")


@app.route("/health")
def health():
    # Lightweight, no database. Point an uptime monitor here (see notes).
    return "ok", 200


@app.route('/')
def index():
    table = request.args.get("table")
    vid, is_new = get_visitor()

    result = build_menu_page(table)

    # count it only when the real menu was shown (not the "menu off" page)
    if getattr(g, "menu_shown", False):
        track_scan(table, vid, is_new)

    if isinstance(result, str) and "gzip" in request.headers.get("Accept-Encoding", ""):
        response = make_response(gzip_html(result))
        response.headers["Content-Encoding"] = "gzip"
        response.headers["Content-Type"] = "text/html; charset=utf-8"
    else:
        response = make_response(result)

    response.headers["Vary"] = "Accept-Encoding"

    if is_new:
        response.set_cookie(
            "mm_vid", vid, max_age=60 * 60 * 24 * 365,
            httponly=True, samesite="Lax", secure=request.is_secure
        )

    return response


def build_menu_page(table):
    global DB_DOWN_UNTIL
    # Only cache sane table values so nobody can fill the cache with junk.
    cacheable = table is None or (table.isalnum() and len(table) <= 6)
    key = table or ""

    if cacheable:
        hit = PAGE_CACHE.get(key)
        if hit and time.time() - hit[0] < PAGE_CACHE_SECONDS:
            g.menu_shown = True
            return hit[1]

    # Database was just down: show the last good menu straight away, do not make
    # every customer wait for another failing connection attempt.
    if time.time() < DB_DOWN_UNTIL and key in STALE_PAGES:
        g.menu_shown = True
        return STALE_PAGES[key]

    # One thread rebuilds the page; the others wait and then reuse it.
    with CACHE_LOCK:
        if cacheable:
            hit = PAGE_CACHE.get(key)
            if hit and time.time() - hit[0] < PAGE_CACHE_SECONDS:
                g.menu_shown = True
                return hit[1]

        try:
            settings = get_menu_settings()

            if settings and not settings["menu_enabled"]:
                return render_template(
                    "menu_unavailable.html",
                    restaurant_name=settings["restaurant_name"]
                )

            menu = get_menu()

        except Exception:
            app.logger.exception("MENU PAGE FAILED")
            DB_DOWN_UNTIL = time.time() + 10
            if key in STALE_PAGES:
                g.menu_shown = True
                return STALE_PAGES[key]
            return "Menu temporarily unavailable. Please try again in a moment.", 503

        html = render_template("index.html", menu=menu, table=table, whatsapp=WHATSAPP_NUMBER,
                               special=get_special())
        g.menu_shown = True

        if cacheable and len(PAGE_CACHE) < PAGE_CACHE_MAX:
            PAGE_CACHE[key] = (time.time(), html)
            if len(STALE_PAGES) < PAGE_CACHE_MAX:
                STALE_PAGES[key] = html

        return html


# ---------------------------------------------------------------------------
# Customer ratings. Anonymous: a random visitor id from the cookie, 1-5 stars
# and an optional short comment. One rating per phone per 12 hours (a second
# tap changes the first one). The owner reads them at /debasa-admin/ratings.
# ---------------------------------------------------------------------------
@app.route("/event", methods=["POST"])
@csrf.exempt
@limiter.limit("60 per hour")
def log_event():
    data = request.get_json(silent=True) or {}
    kind = str(data.get("kind") or "")
    if kind not in ("ar_open", "ai_use", "g_tap"):
        return jsonify(ok=False), 400
    ua = request.headers.get("User-Agent", "")
    if not ua or BOT_RE.search(ua) or session.get("debasa_admin_logged_in"):
        return jsonify(ok=True)
    table = str(data.get("table") or "")
    table_no = table if (table.isalnum() and len(table) <= 10) else None
    vid, _ = get_visitor()
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        now = now_local()
        # the same phone opening it again within 5 minutes counts once
        cur.execute("SELECT id FROM menu_events WHERE visitor_id=%s AND kind=%s AND event_at >= %s LIMIT 1",
                    (vid, kind, now - timedelta(minutes=(30 if kind == "ai_use" else 5))))
        if not cur.fetchone():
            if not table_no:
                table_no = _last_table(cur, vid, now)
            cur.execute("INSERT INTO menu_events (event_at, visitor_id, kind, table_no) VALUES (%s, %s, %s, %s)",
                        (now, vid, kind, table_no))
            conn.commit()
        cur.close()
    except Exception:
        app.logger.exception("EVENT FAILED")
        return jsonify(ok=False), 503
    finally:
        if conn is not None:
            conn.close()
    return jsonify(ok=True)


@app.route("/rate", methods=["POST"])
@csrf.exempt                      # public, anonymous, and the page is cached for everyone
@limiter.limit("40 per hour")
def rate_menu():
    data = request.get_json(silent=True) or {}
    try:
        stars = int(data.get("stars"))
    except (TypeError, ValueError):
        stars = 0
    if stars < 1 or stars > 5:
        return jsonify(ok=False, error="Pick 1 to 5 stars."), 400

    comment = re.sub(r"\s+", " ", str(data.get("comment") or "")).strip()[:300] or None
    table = str(data.get("table") or "")
    table_no = table if (table.isalnum() and len(table) <= 10) else None

    vid, _ = get_visitor()
    ua = request.headers.get("User-Agent", "")
    if not ua or BOT_RE.search(ua):
        return jsonify(ok=True)

    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        now = now_local()
        try:
            rid = int(data.get("rid") or 1)
        except (TypeError, ValueError):
            rid = 1
        if rid > 1:
            cur.execute("SELECT id FROM restaurants WHERE id = %s AND enabled = 1", (rid,))
            if cur.fetchone():
                cur.execute("SELECT id FROM tenant_ratings WHERE restaurant_id=%s AND visitor_id=%s "
                            "AND rated_at >= %s ORDER BY id DESC LIMIT 1", (rid, vid, now - timedelta(hours=12)))
                trow = cur.fetchone()
                if trow:
                    cur.execute("UPDATE tenant_ratings SET stars=%s, comment=%s, rated_at=%s, "
                                "table_no=COALESCE(NULLIF(%s, ''), table_no) WHERE id=%s",
                                (stars, comment, now, table_no, trow[0]))
                else:
                    cur.execute("INSERT INTO tenant_ratings (restaurant_id, rated_at, visitor_id, stars, comment, table_no) "
                                "VALUES (%s, %s, %s, %s, %s, %s)", (rid, now, vid, stars, comment, table_no))
                conn.commit()
            cur.close()
            return jsonify(ok=True)
        cur.execute(
            "SELECT id FROM menu_ratings WHERE visitor_id=%s AND rated_at >= %s "
            "ORDER BY id DESC LIMIT 1", (vid, now - timedelta(hours=12)))
        row = cur.fetchone()
        if not table_no:
            table_no = _last_table(cur, vid, now)
        if row:
            cur.execute("UPDATE menu_ratings SET stars=%s, comment=%s, rated_at=%s, "
                        "table_no=COALESCE(NULLIF(%s, ''), table_no) WHERE id=%s",
                        (stars, comment, now, table_no, row[0]))
        else:
            cur.execute("INSERT INTO menu_ratings (rated_at, visitor_id, stars, comment, table_no) "
                        "VALUES (%s, %s, %s, %s, %s)", (now, vid, stars, comment, table_no))
        conn.commit()
        cur.close()
    except Exception:
        app.logger.exception("RATING FAILED")
        return jsonify(ok=False, error="Could not save. Please try again."), 503
    finally:
        if conn is not None:
            conn.close()
    return jsonify(ok=True)


_RATINGS_PAGE = """<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Customer ratings</title>
<style>
body{margin:0;background:#050403;color:#f4ead6;font:15px/1.5 system-ui,sans-serif;padding:20px}
.w{max-width:760px;margin:auto}h1{font-size:22px;margin:0 0 4px}a{color:#ffd24a}
.top{display:flex;gap:18px;align-items:center;flex-wrap:wrap;margin:18px 0}
.big{font-size:54px;font-weight:800;color:#ffd24a;line-height:1}.st{color:#ffd24a;letter-spacing:2px}
.bars div{display:flex;align-items:center;gap:8px;font-size:13px;margin:3px 0}
.bars i{display:block;height:8px;border-radius:4px;background:linear-gradient(90deg,#ff9f1a,#ffd24a)}
.bars span.n{min-width:70px;color:#b9a98a}.row{border:1px solid #2a2218;border-radius:12px;padding:12px 14px;margin:10px 0;background:#0e0b07}
.meta{color:#8f8267;font-size:12px}.c{margin-top:4px}
</style>
<div class="w"><h1>Customer ratings</h1><a href="{{ url_for('debasa_analytics') }}">&larr; Analytics</a>
<div class="top"><div><div class="big">{{ avg }}</div><div class="st">{{ stars_txt }}</div><div class="meta">{{ total }} rating{{ '' if total == 1 else 's' }}</div></div>
<div class="bars" style="flex:1;min-width:220px">
{% for n, c, pct in dist %}<div><span class="n">{{ n }} star{{ '' if n == 1 else 's' }}</span><i style="width:{{ pct }}%"></i><span>{{ c }}</span></div>{% endfor %}
</div></div>
<h3>Latest comments</h3>
{% for r in rows %}<div class="row"><div><span class="st">{{ '★' * r[1] }}{{ '☆' * (5 - r[1]) }}</span>
<span class="meta"> &middot; {{ r[0].strftime('%d %b %Y, %H:%M') }}{% if r[3] %} &middot; Table {{ r[3] }}{% endif %}</span></div>
{% if r[2] %}<div class="c">{{ r[2] }}</div>{% endif %}</div>
{% else %}<p class="meta">No ratings yet.</p>{% endfor %}</div>"""


# Owner tools: remove test or unwanted entries from the analytics page.
@app.route("/debasa-admin/feedback/remove", methods=["POST"])
@debasa_admin_required
@limiter.limit("60 per hour")
def feedback_remove():
    data = request.get_json(silent=True) or {}
    kind = str(data.get("kind") or "")
    mode = str(data.get("mode") or "one")     # one | noscan | all
    if kind == "rating":
        table, extra, tcol = "menu_ratings", "", "rated_at"
    elif kind in ("ar", "ai"):
        table, extra, tcol = "menu_events", " AND kind = '%s'" % ("ar_open" if kind == "ar" else "ai_use"), "event_at"
    else:
        return jsonify(ok=False), 400
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        if mode == "one":
            try:
                rid = int(data.get("id"))
            except (TypeError, ValueError):
                return jsonify(ok=False), 400
            cur.execute("DELETE FROM " + table + " WHERE id = %s" + extra, (rid,))
        elif mode == "noscan":
            cur.execute("DELETE FROM " + table + " WHERE visitor_id NOT IN (SELECT DISTINCT visitor_id FROM menu_scans)" + extra)
        elif mode == "all":
            cur.execute("DELETE FROM " + table + " WHERE 1 = 1" + extra)
        else:
            return jsonify(ok=False), 400
        removed = cur.rowcount
        conn.commit()
        cur.close()
    except Exception:
        app.logger.exception("FEEDBACK REMOVE FAILED")
        return jsonify(ok=False), 503
    finally:
        if conn is not None:
            conn.close()
    return jsonify(ok=True, removed=removed)


_LIVE_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Live menu controls</title>
{% include '_admin_theme.html' %}<style>
.wrap{max-width:760px}
body.ax .wrap h1{font:600 clamp(24px,3vw,32px)/1.1 var(--ax-font);letter-spacing:-.6px;margin:0 0 4px}
.sub{color:var(--ax-mute);margin:0 0 18px;font-size:13.5px}.wrap a{color:var(--ax-blue)}
.card{background:linear-gradient(180deg,var(--ax-card),var(--ax-card2));border:1px solid var(--ax-line);border-radius:22px;padding:20px;margin-bottom:18px;box-shadow:var(--ax-raise)}
h2{font:600 16px var(--ax-font);margin:0 0 12px}
label{display:block;font:500 11px var(--ax-mono);letter-spacing:.8px;text-transform:uppercase;color:var(--ax-mute);margin:12px 0 6px}
input[type=text]{width:100%;padding:0 16px;height:44px;border-radius:99px;border:1px solid var(--ax-line2);background:#fbfaf6;box-shadow:var(--ax-well);font:inherit;color:var(--ax-ink);outline:0}
input[type=text]:focus{border-color:var(--ax-blue);box-shadow:var(--ax-well),0 0 0 3px rgba(61,107,255,.18)}
.row{display:flex;gap:10px;flex-wrap:wrap;margin-top:16px}
button{display:inline-flex;align-items:center;justify-content:center;height:42px;padding:0 20px;border-radius:99px;border:1px solid #98501f;background:linear-gradient(180deg,#d98250,#b5622f);color:#fff;font:600 13.5px var(--ax-font);cursor:pointer;box-shadow:0 1px 0 rgba(255,255,255,.2) inset,0 8px 16px -8px rgba(0,0,0,.6);transition:transform .15s}
button:active{transform:translateY(1px)}
button.ghost{background:linear-gradient(180deg,#fff,#ece8de);color:var(--ax-ink);border-color:var(--ax-line2);box-shadow:var(--ax-raise-sm)}
.sw{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:14px 0;border-bottom:1px solid var(--ax-line)}
.sw:last-child{border:0}.nm{min-width:0;flex:1 1 100%;position:relative}.nm b{display:block;font-weight:600;overflow:hidden;text-overflow:ellipsis}.nm small{color:var(--ax-mute)}
.pair{display:flex;gap:10px;flex:1 1 100%;margin-top:6px;padding:4px;border-radius:99px;background:#e2ded3;box-shadow:var(--ax-well)}
.tg{flex:1;height:44px;padding:0 6px;font-size:14.5px;border-radius:99px;background:transparent;color:var(--ax-ink2);border:0;box-shadow:none;-webkit-tap-highlight-color:transparent;touch-action:manipulation}
.tg:active{transform:scale(.97)}
.tg.on.yes{background:linear-gradient(180deg,#34b27c,#1c8458);color:#fff;box-shadow:0 1px 0 rgba(255,255,255,.3) inset,0 6px 14px -6px rgba(28,132,88,.7)}
.tg.on.no{background:linear-gradient(180deg,#e8566e,#c13852);color:#fff;box-shadow:0 1px 0 rgba(255,255,255,.3) inset,0 6px 14px -6px rgba(193,56,82,.7)}
.sw.isoff .nm b{color:var(--ax-bad)}
.chips{display:flex;gap:8px;margin:10px 0 4px}.chip{flex:1;height:42px}.chip.on{background:linear-gradient(180deg,#d98250,#b5622f);color:#fff}.chip:not(.on){background:linear-gradient(180deg,#fff,#ece8de);color:var(--ax-ink);border-color:var(--ax-line2);box-shadow:var(--ax-raise-sm)}
.bar{position:sticky;top:0;z-index:5;background:#f4f2ea;border-radius:16px;padding:8px 0 4px}
.cats{display:flex;gap:8px;overflow-x:auto;padding:8px 2px 10px;scrollbar-width:none}.cats::-webkit-scrollbar{display:none}
.cat{flex:0 0 auto;height:36px;padding:0 16px;font-size:13px;background:linear-gradient(180deg,#fff,#ece8de);color:var(--ax-ink2);border:1px solid var(--ax-line2);box-shadow:var(--ax-raise-sm)}.cat.on{background:linear-gradient(180deg,#d98250,#b5622f);color:#fff;border-color:#98501f}
.msg{position:fixed;left:50%;top:14px;z-index:99;transform:translate(-50%,-14px);opacity:0;pointer-events:none;transition:.25s;max-width:90vw;text-align:center;background:var(--ax-dark);color:#fff;border-radius:99px;padding:12px 24px;font-size:15px;font-weight:600;box-shadow:0 14px 40px rgba(0,0,0,.4)}.msg.show{opacity:1;transform:translate(-50%,0)}.msg.ok{border-left:0;box-shadow:0 0 0 2px #34b27c,0 14px 40px rgba(0,0,0,.4)}.msg.bad{box-shadow:0 0 0 2px #e8566e,0 14px 40px rgba(0,0,0,.4)}
.st{position:absolute;right:0;top:2px;font-style:normal;font-size:13px;font-weight:700}
@keyframes fl{0%{background:var(--fc)}100%{background:transparent}}.sw.fy{--fc:rgba(35,146,95,.2);animation:fl .9s ease-out}.sw.fn{--fc:rgba(209,64,90,.2);animation:fl .9s ease-out}
button.busy{opacity:.7;pointer-events:none}button.done{background:linear-gradient(180deg,#34b27c,#1c8458)!important;border-color:#157049!important;color:#fff!important}
.dd{position:relative}.dd-btn{width:100%;display:flex;align-items:center;gap:12px;height:auto;min-height:62px;padding:6px 14px;border-radius:20px;background:#fbfaf6;color:var(--ax-ink);border:1px solid var(--ax-line2);box-shadow:var(--ax-well);font-weight:600;text-align:left}
.dd-ph{flex:0 0 46px;width:46px;height:46px;border-radius:12px;background:#e2ded3;overflow:hidden;display:block}.dd-ph img{width:100%;height:100%;object-fit:cover;display:block}
.dd-tx{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:15.5px}.dd-ar{color:var(--ax-mute)}
.dd-pop{display:none;position:absolute;left:0;right:0;top:calc(100% + 6px);z-index:30;background:var(--ax-card);border:1px solid var(--ax-line2);border-radius:20px;padding:12px;box-shadow:0 24px 50px -14px rgba(60,50,30,.5)}.dd.open .dd-pop{display:block}
.dd-list{max-height:52vh;overflow-y:auto;margin-top:8px;-webkit-overflow-scrolling:touch}
.dd-it{width:100%;display:flex;align-items:center;justify-content:flex-start;height:auto;gap:12px;padding:8px;margin:0;border:0;border-radius:14px;background:transparent;color:var(--ax-ink);text-align:left;font-weight:400;box-shadow:none}.dd-it:hover,.dd-it:active{background:rgba(255,255,255,.8)}
.dd-nm{min-width:0}.dd-nm b{display:block;font-size:15px;font-weight:600;overflow:hidden;text-overflow:ellipsis}.dd-nm small{color:var(--ax-mute)}
.chk{display:flex;align-items:center;gap:10px;margin-top:14px}.chk input{width:20px;height:20px;accent-color:#1c1b19}.chk label{margin:0!important;text-transform:none!important;letter-spacing:0!important;font:500 14px var(--ax-font)!important;color:var(--ax-ink)!important}
</style></head><body class="ax"><div class="ax-app"{% if not owner %} style="display:block"{% endif %}>{% if owner %}{% set active='live' %}{% include '_admin_rail.html' %}{% endif %}<main class="ax-main"{% if not owner %} style="padding-left:16px"{% endif %}><div class="wrap">
<h1>Live menu controls</h1><p class="sub">Changes show on the customer menu within a few seconds.</p>

<div class="card"><h2>🔥 Today's special</h2>
<label>Pick the dish</label>
<div class="dd" id="dd"><button type="button" class="dd-btn" id="ddBtn"><span class="dd-ph" id="ddPh">{% if sp.image %}<img src="{{ sp.image if sp.image.startswith('https://') else 'https://wsrv.nl/?url=cdn.jsdelivr.net/gh/Michael-code-dot/hotel-qr-redirect@main/image/' ~ (sp.image|urlencode) ~ '&w=120&h=120&fit=cover&q=70&output=webp' }}" alt="">{% endif %}</span><span class="dd-tx" id="ddTx">{{ sp.title or 'Choose a dish...' }}</span><span class="dd-ar">&#9662;</span></button>
<div class="dd-pop" id="ddPop"><input type="text" id="ddQ" placeholder="Search dishes..." autocomplete="off"><div class="dd-list" id="ddList">
{% for d in dishes %}<button type="button" class="dd-it" data-t="{{ d.name }}" data-p="{{ d.price_txt }}" data-i="{{ d.image or '' }}" data-th="{{ d.thumb or '' }}" data-d="{{ d.description }}" data-s="{{ (d.name ~ ' ' ~ d.category)|lower }}"><span class="dd-ph">{% if d.thumb %}<img src="{{ d.thumb }}" alt="" loading="lazy">{% endif %}</span><span class="dd-nm"><b>{{ d.name }}</b><small>{{ d.category }}{% if d.price_txt %} &middot; {{ d.price_txt }}{% endif %}</small></span></button>{% endfor %}
</div></div></div>
<input type="hidden" id="spT" value="{{ sp.title }}"><input type="hidden" id="spI" value="{{ sp.image or '' }}">
<label>Short details (optional)</label><input type="text" id="spD" maxlength="200" value="{{ sp.details }}" placeholder="e.g. Serves 3, with salad and drink">
<label>Price (optional)</label><input type="text" id="spP" maxlength="30" value="{{ sp.price }}" placeholder="e.g. KSh 2,500">
<div class="chk"><input type="checkbox" id="spA" {% if sp.active %}checked{% endif %}><label for="spA">Show it on the menu</label></div>
<div class="row"><button id="spSave" type="button">Save special</button><button id="spOff" type="button" class="ghost">Remove banner</button></div></div>

<div class="card"><h2>Available or not</h2><p class="sub" style="margin-top:0">Tap <b>Not available</b> when a dish is finished. It shows greyed out on the menu. Tap <b>Available</b> to bring it back.</p>
<div class="bar"><input type="text" id="q" placeholder="Search dishes...">
<div class="chips"><button type="button" class="chip tg2 on" data-f="all">All</button><button type="button" class="chip tg2" data-f="off">Not available <span id="offN"></span></button></div>
<div class="cats"><button type="button" class="cat on" data-c="">All dishes</button>{% for c in dishes|map(attribute='category')|unique|list %}<button type="button" class="cat" data-c="{{ c|lower }}">{{ c }}</button>{% endfor %}</div></div>
<div id="list">{% for d in dishes %}<div class="sw{% if d.sold_out %} isoff{% endif %}" data-c="{{ d.category|lower }}" data-n="{{ (d.name ~ ' ' ~ d.category)|lower }}" data-off="{{ 1 if d.sold_out else 0 }}"><div class="nm"><b>{{ d.name }}</b><small>{{ d.category }}</small><em class="st"></em></div><div class="pair"><button type="button" class="tg yes{% if not d.sold_out %} on{% endif %}" data-id="{{ d.id }}" data-v="0">Available</button><button type="button" class="tg no{% if d.sold_out %} on{% endif %}" data-id="{{ d.id }}" data-v="1">Not available</button></div></div>{% endfor %}</div>
<div class="row"><button type="button" id="allOn" class="ghost" style="width:100%;min-height:48px">Make every dish available again</button></div></div></div>
<p class="sub"><a href="/manage_menu" >Edit menu</a>{% if owner %} · <a href="/debasa-admin/analytics" >Analytics</a>{% endif %} · <a href="{{ '/debasa-admin/report' if owner else '/admin/report' }}" >Report</a></p>
</div></main></div><div class="msg" id="msg"></div>
<script>
var CSRF={{ csrf_token()|tojson }};
function say(t,ok){var m=document.getElementById("msg");m.textContent=t;m.className="msg show "+(ok===false?"bad":"ok");clearTimeout(say.t);say.t=setTimeout(function(){m.classList.remove("show")},2400)}
function st(r,t,c){var e=r.querySelector(".st");e.textContent=t;e.style.color=c;clearTimeout(e._t);if(c!=="#6b6b75")e._t=setTimeout(function(){e.textContent=""},2200)}
function flash(r,c){r.classList.remove("fy","fn");void r.offsetWidth;r.classList.add(c)}
function btnBusy(b,txt,fn){var o=b.textContent;b.textContent=txt;b.classList.add("busy");return function(ok,after){b.classList.remove("busy");b.textContent=ok?"\u2713 "+after:o;if(ok){b.classList.add("done");setTimeout(function(){b.classList.remove("done");b.textContent=o},1600)}}}
function post(url,body){return fetch(url,{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-CSRFToken":CSRF},body:JSON.stringify(body)}).then(function(r){return r.json()})}
function saveSp(active,btn){var end=btnBusy(btn,"Saving...");post("/debasa-admin/live/special",{title:spT.value,details:spD.value,price:spP.value,image:spI.value,active:active}).then(function(j){if(!j.ok){end(false);say(j.error||"Could not save",false);return}spA.checked=active;end(true,active?"Saved":"Removed");say(active?"\u2713 Special is live on the menu":"\u2713 Banner removed",true)}).catch(function(){end(false);say("No connection",false)})}
var dd=document.getElementById("dd");
ddBtn.onclick=function(){dd.classList.toggle("open");if(dd.classList.contains("open")){ddQ.value="";ddFilter();setTimeout(function(){ddQ.focus()},50)}};
function ddFilter(){var v=ddQ.value.toLowerCase();document.querySelectorAll("#ddList .dd-it").forEach(function(b){b.style.display=b.dataset.s.indexOf(v)<0?"none":""})}
ddQ.oninput=ddFilter;
document.getElementById("ddList").addEventListener("click",function(e){var b=e.target.closest(".dd-it");if(!b)return;
 spT.value=b.dataset.t;spI.value=b.dataset.i;ddTx.textContent=b.dataset.t;ddPh.innerHTML=b.dataset.th?'<img src="'+b.dataset.th+'" alt="">':"";
 if(b.dataset.p)spP.value=b.dataset.p;if(!spD.value.trim()&&b.dataset.d)spD.value=b.dataset.d.slice(0,200);
 dd.classList.remove("open");spA.checked=true});
document.addEventListener("click",function(e){if(!dd.contains(e.target))dd.classList.remove("open")});
spSave.onclick=function(){if(!spT.value.trim()){say("Pick a dish first",false);return}saveSp(spA.checked,spSave)};
spOff.onclick=function(){saveSp(false,spOff)};
var filt="all",cat="";
function count(){var n=document.querySelectorAll("#list .sw.isoff").length;offN.textContent=n?"("+n+")":""}
function apply(){var v=q.value.toLowerCase();document.querySelectorAll("#list .sw").forEach(function(r){var hide=r.dataset.n.indexOf(v)<0||(filt==="off"&&r.dataset.off!=="1")||(cat&&r.dataset.c!==cat);r.style.display=hide?"none":""})}
function setRow(r,off){r.dataset.off=off?"1":"0";r.classList.toggle("isoff",off);r.querySelector(".yes").classList.toggle("on",!off);r.querySelector(".no").classList.toggle("on",off);count();apply()}
document.getElementById("list").addEventListener("click",function(e){var b=e.target.closest(".tg");if(!b)return;var r=b.closest(".sw"),off=b.dataset.v==="1";
 if((r.dataset.off==="1")===off)return;
 setRow(r,off);if(navigator.vibrate)navigator.vibrate(15);st(r,"Saving...","#6b6b75");
 var body={id:+b.dataset.id,sold_out:off};
 post("/debasa-admin/live/soldout",body).catch(function(){return post("/debasa-admin/live/soldout",body)}).then(function(j){if(!j.ok){setRow(r,!off);st(r,"\u2715 Not saved","#c13852");flash(r,"fn");say("Could not save, try again",false);return}st(r,"\u2713 Saved","#1c8458");flash(r,off?"fn":"fy");say(off?"\u2713 Marked NOT available":"\u2713 Available again",true)}).catch(function(){setRow(r,!off);st(r,"\u2715 Not saved","#c13852");flash(r,"fn");say("No connection",false)})});
q.oninput=apply;
document.querySelectorAll(".tg2").forEach(function(c){c.onclick=function(){filt=c.dataset.f;document.querySelectorAll(".tg2").forEach(function(x){x.classList.toggle("on",x===c)});apply()}});
allOn.onclick=function(){if(!confirm("Make every dish available again?"))return;var end=btnBusy(allOn,"Saving...");post("/debasa-admin/live/soldout-all",{}).then(function(j){if(!j.ok){end(false);say("Could not save",false);return}end(true,"Done");document.querySelectorAll("#list .sw").forEach(function(r){setRow(r,false)});say("\u2713 All dishes available",true)}).catch(function(){end(false);say("No connection",false)})};
document.querySelectorAll(".cat").forEach(function(c){c.onclick=function(){cat=c.dataset.c;document.querySelectorAll(".cat").forEach(function(x){x.classList.toggle("on",x===c)});apply()}});
count();
</script></body></html>"""


@app.route("/debasa-admin/live")
@app.route("/admin/live")
@staff_required
def debasa_live():
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT title, details, price, active, image FROM menu_special WHERE id = 1")
        sp = cur.fetchone() or {"title": "", "details": "", "price": "", "active": 0, "image": ""}
        cur.execute("SELECT id, name, category, description, price, image, sold_out FROM menu WHERE restaurant_id = 1 ORDER BY category, name")
        dishes = cur.fetchall()
        for d in dishes:
            im = str(d.get("image") or "").strip()
            d["thumb"] = ("https://wsrv.nl/?url=cdn.jsdelivr.net/gh/Michael-code-dot/hotel-qr-redirect@main/image/"
                          + quote(im.lstrip("/")) + "&w=120&h=120&fit=cover&q=70&output=webp") if im and not im.startswith("https://") else im
            try:
                d["price_txt"] = "KSh {:,.0f}".format(float(d.get("price") or 0))
            except (TypeError, ValueError):
                d["price_txt"] = ""
            d["description"] = str(d.get("description") or "")[:200]
        cur.close()
    finally:
        if conn is not None:
            conn.close()
    return render_template_string(_LIVE_PAGE, sp=sp, dishes=dishes, owner=bool(session.get("debasa_admin_logged_in")))


@app.route("/debasa-admin/live/special", methods=["POST"])
@staff_required
@limiter.limit("60 per hour")
def debasa_live_special():
    data = request.get_json(silent=True) or {}
    title = str(data.get("title") or "").strip()[:80]
    details = str(data.get("details") or "").strip()[:200]
    price = str(data.get("price") or "").strip()[:30]
    image = str(data.get("image") or "").strip()[:255]
    if any(ch in image for ch in '<>"\'\\') or image.lower().startswith(("javascript:", "data:", "http:")):
        image = ""
    active = 1 if data.get("active") and title else 0
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        cur.execute("UPDATE menu_special SET title=%s, details=%s, price=%s, active=%s, image=%s WHERE id = 1",
                    (title, details, price, active, image))
        conn.commit()
        cur.close()
    except Exception:
        app.logger.exception("SPECIAL SAVE FAILED")
        return jsonify(ok=False, error="Could not save"), 503
    finally:
        if conn is not None:
            conn.close()
    invalidate_caches()
    return jsonify(ok=True)


@app.route("/debasa-admin/live/soldout", methods=["POST"])
@staff_required
@limiter.limit("300 per hour")
def debasa_live_soldout():
    data = request.get_json(silent=True) or {}
    try:
        dish_id = int(data.get("id"))
    except (TypeError, ValueError):
        return jsonify(ok=False), 400
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        cur.execute("UPDATE menu SET sold_out = %s WHERE id = %s", (1 if data.get("sold_out") else 0, dish_id))
        conn.commit()
        cur.close()
    except Exception:
        app.logger.exception("SOLDOUT SAVE FAILED")
        return jsonify(ok=False), 503
    finally:
        if conn is not None:
            conn.close()
    invalidate_caches()
    return jsonify(ok=True)


@app.route("/debasa-admin/live/soldout-all", methods=["POST"])
@staff_required
@limiter.limit("60 per hour")
def debasa_live_soldout_all():
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        cur.execute("UPDATE menu SET sold_out = 0 WHERE restaurant_id = 1")
        conn.commit()
        cur.close()
    except Exception:
        app.logger.exception("SOLDOUT ALL FAILED")
        return jsonify(ok=False), 503
    finally:
        if conn is not None:
            conn.close()
    invalidate_caches()
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# Call waiter. A guest taps the button, the table shows up on the staff screen
# (/debasa-admin/waiter) with a beep. Kept in memory on purpose: no database
# cost, instant, and a restart only clears calls that were already minutes old.
# ---------------------------------------------------------------------------
WAITER_CALLS = {}                 # table -> time the call was made
WAITER_LOCK = threading.Lock()
WAITER_EXPIRE = 30 * 60


def _waiter_clean():
    cut = time.time() - WAITER_EXPIRE
    for k in [k for k, t in WAITER_CALLS.items() if t < cut]:
        WAITER_CALLS.pop(k, None)


@app.route("/waiter-call", methods=["POST"])
@csrf.exempt
@limiter.limit("300 per hour")
def waiter_call():
    data = request.get_json(silent=True) or {}
    table = str(data.get("table") or "").strip()
    ua = request.headers.get("User-Agent", "")
    if not ua or BOT_RE.search(ua):
        return jsonify(ok=True)
    if not (table.isalnum() and 0 < len(table) <= 6):
        return jsonify(ok=False, error="table"), 400
    with WAITER_LOCK:
        _waiter_clean()
        again = table in WAITER_CALLS
        if not again and len(WAITER_CALLS) < 100:
            WAITER_CALLS[table] = time.time()
    return jsonify(ok=True, already=again)


@app.route("/debasa-admin/waiter.json")
@debasa_admin_required
def waiter_json():
    with WAITER_LOCK:
        _waiter_clean()
        now = time.time()
        calls = sorted(({"table": k, "secs": int(now - t)} for k, t in WAITER_CALLS.items()),
                       key=lambda c: -c["secs"])
    resp = jsonify(calls=calls)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/debasa-admin/waiter/done", methods=["POST"])
@debasa_admin_required
@limiter.limit("600 per hour")
def waiter_done():
    data = request.get_json(silent=True) or {}
    with WAITER_LOCK:
        WAITER_CALLS.pop(str(data.get("table") or ""), None)
    return jsonify(ok=True)


_WAITER_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Waiter calls</title>
<style>
:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;background:#000;color:#eaf2ff;font:16px/1.4 system-ui,Segoe UI,Roboto,sans-serif;padding:16px;min-height:100vh}
.top{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:16px}
h1{margin:0;font-size:22px;color:#5ef2ff}
button{font:inherit;font-weight:800;border-radius:999px;cursor:pointer}
.snd{padding:9px 14px;border:1px solid #4dff9d;background:transparent;color:#4dff9d}.snd.on{background:#4dff9d;color:#06210f}
.empty{margin-top:22vh;text-align:center;color:#6b7388;font-size:18px}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(210px,1fr));gap:14px}
.c{border:2px solid #ff5fd2;border-radius:20px;padding:18px;text-align:center;background:rgba(255,122,217,.1);box-shadow:0 0 26px -6px #ff5fd2;animation:pulse 1.4s ease-in-out infinite}
.c.old{border-color:#ff5252;background:rgba(255,82,82,.14);box-shadow:0 0 26px -4px #ff5252}
@keyframes pulse{50%{transform:scale(1.025)}}
.t{font-size:44px;font-weight:900;color:#fff;line-height:1.1}.s{margin:6px 0 14px;color:#b4bdd2;font-size:15px}
.c button{width:100%;padding:12px;border:0;background:#5ef2ff;color:#03121c;font-size:16px}
.st{position:fixed;left:0;right:0;bottom:0;padding:8px;text-align:center;font-size:12.5px;color:#6b7388;background:#000}
</style></head><body>
<div class="top"><h1>🔔 Waiter calls</h1><button class="snd" id="snd" type="button">Turn sound on</button></div>
<div id="list"></div><div class="st" id="st">Connecting...</div>
<script>
var CSRF={{ csrf_token()|tojson }}, known={}, ctx=null, soundOn=false, last=0;
function beep(){ if(!soundOn||!ctx) return; try{ [0,.28,.56].forEach(function(d){ var o=ctx.createOscillator(), g=ctx.createGain(); o.frequency.value=880; o.connect(g); g.connect(ctx.destination); g.gain.setValueAtTime(.0001,ctx.currentTime+d); g.gain.exponentialRampToValueAtTime(.5,ctx.currentTime+d+.02); g.gain.exponentialRampToValueAtTime(.0001,ctx.currentTime+d+.22); o.start(ctx.currentTime+d); o.stop(ctx.currentTime+d+.25); }); }catch(e){} if(navigator.vibrate) navigator.vibrate([300,150,300]); }
document.getElementById("snd").onclick=function(){ try{ ctx=ctx||new (window.AudioContext||window.webkitAudioContext)(); ctx.resume(); soundOn=true; this.textContent="Sound on 🔊"; this.classList.add("on"); beep(); }catch(e){} try{ if(navigator.wakeLock) navigator.wakeLock.request("screen"); }catch(e){} };
function mins(s){ return s<60 ? "just now" : Math.floor(s/60)+" min ago"; }
function draw(calls){ var box=document.getElementById("list"); box.textContent="";
  if(!calls.length){ var e=document.createElement("div"); e.className="empty"; e.textContent="No one is calling. All good ✅"; box.appendChild(e); return; }
  var g=document.createElement("div"); g.className="grid";
  calls.forEach(function(c){ var d=document.createElement("div"); d.className="c"+(c.secs>180?" old":"");
    var t=document.createElement("div"); t.className="t"; t.textContent="Table "+c.table;
    var s=document.createElement("div"); s.className="s"; s.textContent=mins(c.secs);
    var b=document.createElement("button"); b.type="button"; b.textContent="✔ Done, served";
    b.onclick=function(){ fetch("/debasa-admin/waiter/done",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-CSRFToken":CSRF},body:JSON.stringify({table:c.table})}).then(function(){ poll(); }); };
    d.appendChild(t); d.appendChild(s); d.appendChild(b); g.appendChild(d); }); box.appendChild(g); }
function poll(){ if(document.hidden) return;
  fetch("/debasa-admin/waiter.json",{credentials:"same-origin",cache:"no-store",headers:{Accept:"application/json"}}).then(function(r){ if(r.status===401||r.redirected){ throw new Error("login"); } return r.json(); }).then(function(j){
    var fresh=false; j.calls.forEach(function(c){ if(!known[c.table]) fresh=true; }); known={}; j.calls.forEach(function(c){ known[c.table]=1; });
    draw(j.calls); if(fresh) beep(); last=Date.now(); document.getElementById("st").textContent="Live · updated "+new Date().toLocaleTimeString([], {hour:"2-digit",minute:"2-digit",second:"2-digit"});
  }).catch(function(e){ document.getElementById("st").textContent= e.message==="login" ? "Please log in again" : "No connection, retrying..."; }); }
poll(); setInterval(poll,4000); document.addEventListener("visibilitychange",function(){ if(!document.hidden) poll(); });
</script></body></html>"""


@app.route("/debasa-admin/waiter")
@debasa_admin_required
def waiter_screen():
    return render_template_string(_WAITER_PAGE)


# ---------------------------------------------------------------------------
# More restaurants. Each one has its own menu page at /r/<name> with its own name,
# logo, banner, phone and dishes. The hotel keeps working at "/" exactly as before.
# You (the DEBASA admin) manage them at /debasa-admin/restaurants.
# ---------------------------------------------------------------------------
TENANT_IMG_BASE = "https://cdn.jsdelivr.net/gh/Michael-code-dot/hotel-qr-redirect@main/image/"
SLUG_RE = re.compile(r"[a-z0-9-]{1,40}")


def _clean_name(v):
    return re.sub(r"[^A-Za-z0-9 &'.\-]", "", str(v or "")).strip()[:60]


def _slugify(v):
    return re.sub(r"[^a-z0-9]+", "-", str(v or "").lower()).strip("-")[:40] or "restaurant"


def _img_url(v):
    v = str(v or "").strip()
    if not v:
        return ""
    if v.startswith("https://"):
        return v
    return TENANT_IMG_BASE + quote(v.lstrip("/"))


def _clean_phone(v):
    n = re.sub(r"\D", "", str(v or ""))
    if n.startswith("0") and len(n) == 10:
        n = "254" + n[1:]
    return n[:15]


def _initial_logo(name):
    from html import escape as _esc
    letter = (name.strip()[:1] or "M").upper()
    svg = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 200"><defs>'
           '<radialGradient id="g" cx="35%%" cy="30%%"><stop offset="0" stop-color="#ffe27a"/>'
           '<stop offset="1" stop-color="#ff7a1a"/></radialGradient></defs>'
           '<rect width="200" height="200" fill="url(#g)"/>'
           '<text x="100" y="138" font-size="110" font-weight="800" text-anchor="middle" '
           'font-family="Arial,sans-serif" fill="#03121c">%s</text></svg>') % _esc(letter)
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode()).decode()


def _brand_swap(page, name):
    """The menu template is written for the hotel; swap its name for this restaurant's."""
    esc = name.replace("&", "&amp;")
    for old, new in (
        ("MAGIC MANDI &amp; GRILL", esc.upper()),
        ("Magic Mandi &amp; Grill", esc),
        (" in Nairobi. \U0001F1F0\U0001F1EA", ". \U0001F1F0\U0001F1EA"),
        ("Magic Mandi & Grill Hotel", name),
        ("Magic Mandi & Grill", name),
        ("Magic Mandi", name),
        ("Taste the Legacy", "Welcome"),
    ):
        page = page.replace(old, new)
    return page



MENU_THEMES = {
    "ocean":   ("Ocean",   "--bg:#07111a;--panel:#0f1c2a;--red-1:#38bdf8;--red-2:#0284c7;--red-3:#0c4a6e;--gold-1:#e0f2fe;--gold-2:#67e8f9;--gold-3:#3b82f6;--line:rgba(103,232,249,.22)"),
    "emerald": ("Emerald", "--bg:#07120d;--panel:#0f1d16;--red-1:#34d399;--red-2:#059669;--red-3:#064e3b;--gold-1:#ecfccb;--gold-2:#facc15;--gold-3:#84cc16;--line:rgba(250,204,21,.22)"),
    "royal":   ("Royal",   "--bg:#0d0a16;--panel:#171226;--red-1:#a78bfa;--red-2:#7c3aed;--red-3:#4c1d95;--gold-1:#fde68a;--gold-2:#f59e0b;--gold-3:#f472b6;--line:rgba(167,139,250,.25)"),
    "rose":    ("Rose",    "--bg:#14080c;--panel:#1f0f15;--red-1:#fb7185;--red-2:#e11d48;--red-3:#881337;--gold-1:#ffe4e6;--gold-2:#fda4af;--gold-3:#f97316;--line:rgba(253,164,175,.25)"),
    "copper":  ("Copper",  "--bg:#120c08;--panel:#1d140d;--red-1:#fb923c;--red-2:#c2410c;--red-3:#7c2d12;--gold-1:#fde68a;--gold-2:#d97706;--gold-3:#b45309;--line:rgba(217,119,6,.28)"),
}


def _theme_css(key):
    t = MENU_THEMES.get(key or "")
    return t[1] if t else ""


def get_restaurant_by_slug(slug):
    now = time.time()
    hit = RESTAURANT_CACHE.get(slug)
    if hit and now - hit[0] < 15:
        return hit[1]
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT id, slug, name, phone, logo, banner, enabled, google_review_url, theme FROM restaurants WHERE slug = %s", (slug,))
        row = cur.fetchone()
    finally:
        cur.close()
    if len(RESTAURANT_CACHE) < 200:
        RESTAURANT_CACHE[slug] = (now, row)
    return row


def get_tenant_menu(rid):
    now = time.time()
    hit = TENANT_MENU_CACHE.get(rid)
    if hit and now - hit[0] < CACHE_DURATION:
        return hit[1]
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT id, name, category, description, price, image, sold_out FROM menu "
                    "WHERE restaurant_id = %s ORDER BY category, name", (rid,))
        rows = cur.fetchall()
    finally:
        cur.close()
    TENANT_MENU_CACHE[rid] = (now, rows)
    return rows


def _build_tenant_page(slug, table):
    rest = get_restaurant_by_slug(slug)
    if not rest or not rest["enabled"]:
        return None
    menu = get_tenant_menu(rest["id"])
    cats = []
    for m in menu:
        c = (m["category"] or "").strip()
        if c and c not in cats:
            cats.append(c)
    name = rest["name"]
    view = {"name": name, "logo_url": _img_url(rest["logo"]) or _initial_logo(name),
            "banner_url": _img_url(rest["banner"]),
            "id": rest["id"], "greview": rest.get("google_review_url") or "",
            "theme_css": _theme_css(rest.get("theme"))}
    page = render_template("index.html", menu=menu, table=table, whatsapp=_clean_phone(rest["phone"]),
                           special=get_special(rest["id"]), rest=view, categories=cats)
    return _brand_swap(page, name)


@app.route("/r/<slug>", strict_slashes=False)
def tenant_menu(slug):
    if slug == "magic-mandi":
        return redirect(url_for("index", **request.args))
    if not SLUG_RE.fullmatch(slug):
        return "Menu not found.", 404
    table = request.args.get("table")
    cacheable = table is None or (table.isalnum() and len(table) <= 6)
    key = "t:%s:%s" % (slug, table or "")
    page = None
    if cacheable:
        hit = PAGE_CACHE.get(key)
        if hit and time.time() - hit[0] < PAGE_CACHE_SECONDS:
            page = hit[1]
    if page is None:
        global DB_DOWN_UNTIL
        if time.time() < DB_DOWN_UNTIL and key in STALE_PAGES:
            page = STALE_PAGES[key]
        else:
            with CACHE_LOCK:
                try:
                    page = _build_tenant_page(slug, table)
                except Exception:
                    app.logger.exception("TENANT PAGE FAILED")
                    DB_DOWN_UNTIL = time.time() + 10
                    if key in STALE_PAGES:
                        page = STALE_PAGES[key]
                    else:
                        return "Menu temporarily unavailable. Please try again in a moment.", 503
                else:
                    if page is None:
                        return "This menu is not available.", 404
                    if cacheable and len(PAGE_CACHE) < PAGE_CACHE_MAX:
                        PAGE_CACHE[key] = (time.time(), page)
                        if len(STALE_PAGES) < PAGE_CACHE_MAX:
                            STALE_PAGES[key] = page
    if "gzip" in request.headers.get("Accept-Encoding", ""):
        response = make_response(gzip_html(page))
        response.headers["Content-Encoding"] = "gzip"
    else:
        response = make_response(page)
    response.headers["Content-Type"] = "text/html; charset=utf-8"
    response.headers["Vary"] = "Accept-Encoding"
    try:
        vid, is_new = get_visitor()
        trest = get_restaurant_by_slug(slug)
        if trest and trest["enabled"]:
            track_tenant_scan(trest["id"], table, vid, is_new)
            if is_new:
                response.set_cookie("mm_vid", vid, max_age=60 * 60 * 24 * 365,
                                    httponly=True, samesite="Lax", secure=request.is_secure)
    except Exception:
        app.logger.exception("TENANT VISIT TRACKING FAILED")
    return response


_REST_STYLE = r"""{% include '_admin_theme.html' %}<style>
.wrap{max-width:900px}
body.ax .wrap h1{font:600 clamp(24px,3vw,32px)/1.1 var(--ax-font);letter-spacing:-.6px;margin:0 0 4px;color:var(--ax-ink)}
h2{font:600 16px var(--ax-font);margin:0 0 12px}
.sub{color:var(--ax-mute);margin:0 0 18px;font-size:13.5px}.sub a,.wrap a:not(.ax-btn){color:var(--ax-blue)}
.card{background:linear-gradient(180deg,var(--ax-card),var(--ax-card2));border:1px solid var(--ax-line);border-radius:22px;padding:20px;margin-bottom:18px;box-shadow:var(--ax-raise)}
label{display:block;font:500 11px var(--ax-mono);letter-spacing:.8px;text-transform:uppercase;color:var(--ax-mute);margin:12px 0 6px}
input[type=text],input[type=number],textarea{width:100%;padding:0 16px;height:42px;border-radius:99px;border:1px solid var(--ax-line2);background:#fbfaf6;box-shadow:var(--ax-well);font:inherit;color:var(--ax-ink);outline:0}
textarea{min-height:84px;height:auto;padding:12px 16px;border-radius:18px}
input:focus,textarea:focus{border-color:var(--ax-blue);box-shadow:var(--ax-well),0 0 0 3px rgba(61,107,255,.18)}
.row{display:flex;gap:10px;flex-wrap:wrap;margin-top:16px}
button{display:inline-flex;align-items:center;justify-content:center;height:40px;padding:0 18px;border-radius:99px;border:1px solid #98501f;background:linear-gradient(180deg,#d98250,#b5622f);color:#fff;font:600 13px var(--ax-font);cursor:pointer;box-shadow:0 1px 0 rgba(255,255,255,.2) inset,0 8px 16px -8px rgba(0,0,0,.6);transition:transform .15s}
button:hover{transform:translateY(-1px)}button:active{transform:translateY(1px)}
button.ghost{background:linear-gradient(180deg,#fff,#ece8de);color:var(--ax-ink);border-color:var(--ax-line2);box-shadow:var(--ax-raise-sm)}
button.red{background:linear-gradient(180deg,#fff,#ece8de);color:var(--ax-bad);border-color:var(--ax-line2);box-shadow:var(--ax-raise-sm)}
button.red:hover{background:linear-gradient(180deg,#e8566e,#c13852);color:#fff}
.g2{display:grid;grid-template-columns:1fr 1fr;gap:12px}@media(max-width:520px){.g2{grid-template-columns:1fr}}
.r{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:14px 0;border-bottom:1px solid var(--ax-line)}.r:last-child{border:0}
.r small{color:var(--ax-mute);display:block}
.pill{display:inline-flex;align-items:center;height:24px;font:600 11.5px var(--ax-font);padding:0 11px;border-radius:99px;color:var(--ax-ok);background:#e4f4ec;border:1px solid #a9dcc3}.pill.off{color:var(--ax-bad);background:#fdeaee;border-color:#f0b9c4}
details{border-bottom:1px solid var(--ax-line);padding:12px 0}summary{cursor:pointer;display:flex;justify-content:space-between;gap:10px;font-weight:600;list-style:none}
.msg{position:fixed;left:50%;bottom:90px;transform:translateX(-50%);background:var(--ax-dark);color:#fff;border-radius:99px;padding:11px 20px;opacity:0;transition:.25s;pointer-events:none;z-index:99;box-shadow:0 12px 24px -10px #000}.msg.show{opacity:1}
.chk{display:flex;align-items:center;gap:10px;margin-top:14px}.chk input{width:20px;height:20px;accent-color:#1c1b19}.chk label{margin:0!important;text-transform:none!important;letter-spacing:0!important;font:500 14px var(--ax-font)!important;color:var(--ax-ink)!important}
.qrs{display:grid;grid-template-columns:repeat(auto-fill,minmax(150px,1fr));gap:14px;margin-top:14px}.qr{background:#fff;color:#000;border-radius:16px;padding:12px;text-align:center;font-weight:700;box-shadow:var(--ax-raise-sm)}.qr img{width:100%;height:auto}
code{background:#e7e3d8;padding:2px 7px;border-radius:7px;word-break:break-all;font:12.5px var(--ax-mono)}
@media print{body.ax{background:#fff!important}.noprint,.ax-rail{display:none!important}.ax-app{display:block}.ax-main{padding:0}.qrs{grid-template-columns:repeat(3,1fr)}}
</style>"""

_REST_LIST_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Restaurants</title>""" + _REST_STYLE + r"""</head><body class="ax"><div class="ax-app">{% set active='rest' %}{% include '_admin_rail.html' %}<main class="ax-main"><div class="wrap">
<h1>Restaurants on DEBASA QR</h1><p class="sub">Each restaurant gets its own menu link. Magic Mandi stays at the main address.</p>
<div class="card"><h2>Your restaurants</h2>
{% for r in rows %}<div class="r"><div><b>{{ r.name }}</b><small>{{ base }}/r/{{ r.slug }}{% if r.id == 1 %} (main menu is the home page){% endif %}</small></div>
<div>{% if r.id == 1 %}<span class="pill">Main</span>{% else %}<span class="pill {% if not r.enabled %}off{% endif %}">{{ 'Live' if r.enabled else 'Off' }}</span> <a href="/debasa-admin/restaurants/{{ r.id }}"><button type="button" class="ghost">Manage</button></a>{% endif %}</div></div>{% endfor %}</div>
<div class="card"><h2>Add a restaurant</h2>
<label>Restaurant name</label><input type="text" id="n" maxlength="60" placeholder="e.g. Pilau Palace">
<label>WhatsApp / phone (optional)</label><input type="text" id="p" maxlength="20" placeholder="e.g. 0712345678">
<div class="row"><button type="button" id="go">Create restaurant</button></div>
<p class="sub" style="margin-top:12px">After creating, open it to add the logo, banner, dishes and QR codes.</p></div>
<p class="sub"><a href="/debasa-admin/live">Live menu controls</a> · <a href="/debasa-admin/analytics">Analytics</a></p>
</div></main></div><div class="msg" id="msg"></div>
<script>
var CSRF={{ csrf_token()|tojson }};
function say(t){var m=document.getElementById("msg");m.textContent=t;m.classList.add("show");setTimeout(function(){m.classList.remove("show")},2600)}
document.getElementById("go").onclick=function(){var name=document.getElementById("n").value.trim();if(!name){say("Type the restaurant name");return}
fetch("/debasa-admin/restaurants/api",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-CSRFToken":CSRF},body:JSON.stringify({action:"create",name:name,phone:document.getElementById("p").value})}).then(function(r){return r.json()}).then(function(j){if(!j.ok){say(j.error||"Could not create");return}location.href="/debasa-admin/restaurants/"+j.id}).catch(function(){say("No connection")})};
</script></body></html>"""

_REST_MANAGE_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{{ r.name }}</title>""" + _REST_STYLE + r"""</head><body class="ax"><div class="ax-app">{% set active='rest' %}{% include '_admin_rail.html' %}<main class="ax-main"><div class="wrap">
<p class="sub noprint"><a href="/debasa-admin/restaurants">← All restaurants</a></p>
<h1>{{ r.name }}</h1><p class="sub">Menu link: <code>{{ base }}/r/{{ r.slug }}</code> · <a href="/r/{{ r.slug }}" target="_blank">Open menu</a></p>

<div class="card noprint"><h2>Table QR stickers</h2>
<p class="sub" style="margin-bottom:10px">Makes a print-ready page with one QR sticker for every table of this hotel. The QR opens this hotel's menu at that table.</p>
<form method="GET" action="/debasa-admin/restaurants/{{ r.id }}/stickers" class="row"><div><label>How many tables?</label><input type="number" name="n" value="10" min="1" max="200" style="width:110px"></div><button type="submit">Make stickers</button></form></div>
<div class="card noprint"><h2>Menu look</h2>
<p class="sub" style="margin-bottom:10px">Pick the colours guests see on this hotel's menu. Guests can also switch language (English, Kiswahili, Arabic, Somali) with the button at the top.</p>
<div class="row" id="thm"><button type="button" class="{{ '' if not r.theme else 'ghost' }}" data-t="">Classic gold</button>{% for k, v in themes.items() %}<button type="button" class="{{ '' if r.theme == k else 'ghost' }}" data-t="{{ k }}">{{ v[0] }}</button>{% endfor %}</div>
<p class="sub" id="thmM" style="margin-top:8px"></p></div>
<div class="card noprint"><h2>Hotel's own admin</h2>
<p class="sub" style="margin-bottom:8px">The hotel signs in at <code>{{ base }}/h/{{ r.slug }}/admin</code> to manage its own dishes and photos. {% if r.has_pw %}<b>A password is set.</b>{% else %}<b>No password yet, so the hotel cannot sign in.</b>{% endif %}</p>
<label>New password (6 or more characters)</label><input type="text" id="hp" maxlength="64" autocomplete="off">
<div class="row"><button type="button" id="hpS">Set password</button><button type="button" class="ghost" id="hpG">Make a random one</button>{% if r.has_pw %}<button type="button" class="red" id="hpR">Switch hotel login off</button>{% endif %}</div>
<p class="sub" id="hpM" style="margin-top:10px"></p></div>
<div class="card noprint"><h2>Details</h2>
<label>Name</label><input type="text" id="dn" maxlength="60" value="{{ r.name }}">
<label>WhatsApp / phone</label><input type="text" id="dp" maxlength="20" value="{{ r.phone }}">
<label>Logo (file inside the GitHub <code>image</code> folder, e.g. <code>{{ r.slug }}/logo.png</code>)</label><input type="text" id="dl" maxlength="255" value="{{ r.logo }}">
<label>Banner (e.g. <code>{{ r.slug }}/banner.jpg</code>, optional)</label><input type="text" id="db" maxlength="255" value="{{ r.banner }}">
<div class="chk"><input type="checkbox" id="de" {% if r.enabled %}checked{% endif %}><label for="de">Menu is live</label></div>
<div class="row"><button type="button" id="saveD">Save details</button></div>
<div class="row" style="margin-top:22px;padding-top:14px;border-top:1px solid rgba(255,255,255,.1)"><button type="button" id="delR" class="ghost" style="color:#ff8a8a;border-color:#ff8a8a">Delete this restaurant</button></div></div>

<div class="card noprint"><h2>🔥 Today's special</h2>
<label>Title</label><input type="text" id="spT" maxlength="80" value="{{ sp.title }}">
<label>Short details</label><input type="text" id="spD" maxlength="200" value="{{ sp.details }}">
<label>Price</label><input type="text" id="spP" maxlength="30" value="{{ sp.price }}">
<div class="chk"><input type="checkbox" id="spA" {% if sp.active %}checked{% endif %}><label for="spA">Show it on the menu</label></div>
<div class="row"><button type="button" id="saveS">Save special</button></div></div>

<div class="card noprint"><h2>Add a dish</h2>
<div class="g2"><div><label>Name</label><input type="text" id="an" maxlength="255"></div><div><label>Price (KSh)</label><input type="number" id="ap" min="1" step="any" inputmode="decimal"></div></div>
<div class="g2"><div><label>Category</label><input type="text" id="ac" maxlength="100" list="cats" placeholder="e.g. Mains"></div><div><label>Photo (e.g. {{ r.slug }}/pilau.jpg)</label><input type="text" id="ai" maxlength="255"></div></div>
<datalist id="cats">{% for c in cats %}<option value="{{ c }}">{% endfor %}</datalist>
<label>Description</label><textarea id="ad" maxlength="1000"></textarea>
<div class="row"><button type="button" id="addD">Add dish</button></div></div>

<div class="card noprint"><h2>Dishes ({{ dishes|length }})</h2>
{% for d in dishes %}<details data-id="{{ d.id }}"><summary><span>{{ d.name }}</span><span>KSh {{ '{:,.0f}'.format(d.price|float) }}{% if d.sold_out %} · <span class="pill off">Finished</span>{% endif %}</span></summary>
<div class="g2"><div><label>Name</label><input type="text" class="f-name" maxlength="255" value="{{ d.name }}"></div><div><label>Price</label><input type="number" class="f-price" step="any" value="{{ d.price|float }}"></div></div>
<div class="g2"><div><label>Category</label><input type="text" class="f-cat" maxlength="100" list="cats" value="{{ d.category }}"></div><div><label>Photo</label><input type="text" class="f-img" maxlength="255" value="{{ d.image or '' }}"></div></div>
<label>Description</label><textarea class="f-desc" maxlength="1000">{{ d.description or '' }}</textarea>
<div class="row"><button type="button" class="save">Save</button><button type="button" class="ghost fin">{{ 'Back on menu' if d.sold_out else 'Mark finished' }}</button><button type="button" class="red del">Delete</button></div></details>{% else %}<p class="sub">No dishes yet. Add the first one above.</p>{% endfor %}</div>

<div class="card"><h2>Table QR codes</h2>
<p class="sub noprint">Each QR opens the menu with the table number. Print and stick on the tables.</p>
<div class="row noprint" style="margin-top:0"><input type="number" id="tn" min="1" max="60" value="10" style="width:90px"><button type="button" id="mk">Make QR codes</button><button type="button" class="ghost" id="pr">Print</button></div>
<div class="qrs" id="qrs"></div></div>
</div></main></div><div class="msg" id="msg"></div>
<script>
var CSRF={{ csrf_token()|tojson }}, RID={{ r.id }}, BASE={{ (base ~ '/r/' ~ r.slug)|tojson }};
function say(t){var m=document.getElementById("msg");m.textContent=t;m.classList.add("show");setTimeout(function(){m.classList.remove("show")},2600)}
function hpApi(b){return fetch("/debasa-admin/restaurants/"+RID+"/password",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-CSRFToken":CSRF},body:JSON.stringify(b)}).then(function(r){return r.json()})}
var hpM=document.getElementById("hpM");
document.getElementById("hpS").onclick=function(){hpApi({password:document.getElementById("hp").value}).then(function(d){hpM.textContent=d.ok?"Saved. Password: "+d.password+" (send it to the hotel on WhatsApp)":d.error})};
document.getElementById("hpG").onclick=function(){hpApi({generate:1}).then(function(d){hpM.textContent=d.ok?"New password: "+d.password+" (send it to the hotel on WhatsApp, it is shown only now)":d.error})};
var hpR=document.getElementById("hpR");if(hpR)hpR.onclick=function(){if(confirm("Switch the hotel's own login off?"))hpApi({remove:1}).then(function(d){hpM.textContent=d.ok?"Hotel login switched off.":d.error})};
function api(b){b.rid=RID;return fetch("/debasa-admin/restaurants/api",{method:"POST",credentials:"same-origin",headers:{"Content-Type":"application/json","X-CSRFToken":CSRF},body:JSON.stringify(b)}).then(function(r){return r.json()})}
var thm=document.getElementById("thm");thm.onclick=function(e){var b=e.target.closest("button");if(!b)return;api({action:"theme",theme:b.dataset.t}).then(function(d){if(d&&d.ok!==false){[].forEach.call(thm.children,function(x){x.className="ghost"});b.className="";document.getElementById("thmM").textContent="Saved. The menu updates within a minute."}})};
function go(b,ok,reload){api(b).then(function(j){if(!j.ok){say(j.error||"Could not save");return}say(ok);if(reload)setTimeout(function(){location.reload()},500)}).catch(function(){say("No connection")})}
function v(id){return document.getElementById(id).value}
saveD.onclick=function(){go({action:"update",name:v("dn"),phone:v("dp"),logo:v("dl"),banner:v("db"),enabled:de.checked},"Saved",true)};
delR.onclick=function(){if(!confirm("Delete this restaurant and ALL its dishes? This cannot be undone."))return;if(!confirm("Last check: delete it for good?"))return;api({action:"delete_restaurant"}).then(function(j){if(!j.ok){say(j.error||"Could not delete");return}say("Deleted");setTimeout(function(){location.href="/debasa-admin/restaurants"},700)}).catch(function(){say("No connection")})};
saveS.onclick=function(){go({action:"special",title:v("spT"),details:v("spD"),price:v("spP"),active:spA.checked},"Special saved",false)};
addD.onclick=function(){go({action:"dish_add",name:v("an"),price:v("ap"),category:v("ac"),image:v("ai"),description:v("ad")},"Dish added",true)};
document.querySelectorAll("details").forEach(function(d){var id=+d.dataset.id;
 d.querySelector(".save").onclick=function(){go({action:"dish_update",id:id,name:d.querySelector(".f-name").value,price:d.querySelector(".f-price").value,category:d.querySelector(".f-cat").value,image:d.querySelector(".f-img").value,description:d.querySelector(".f-desc").value},"Saved",true)};
 d.querySelector(".fin").onclick=function(){go({action:"dish_finished",id:id,finished:/Mark/.test(this.textContent)},"Done",true)};
 d.querySelector(".del").onclick=function(){if(confirm("Delete this dish?"))go({action:"dish_delete",id:id},"Deleted",true)}});
mk.onclick=function(){var n=Math.max(1,Math.min(60,+tn.value||10)),h="";for(var i=1;i<=n;i++){var u=BASE+"?table="+i;h+='<div class="qr"><img alt="Table '+i+'" src="https://api.qrserver.com/v1/create-qr-code/?size=300x300&margin=6&data='+encodeURIComponent(u)+'"><div>Table '+i+'</div></div>'}document.getElementById("qrs").innerHTML=h};
pr.onclick=function(){if(!document.querySelector(".qr"))mk.onclick();setTimeout(function(){window.print()},900)};
</script></body></html>"""


def _rest_base():
    base = request.host_url.rstrip("/")
    if base.startswith("http://") and "localhost" not in base and "127.0.0.1" not in base:
        base = "https://" + base[len("http://"):]
    return base


@app.route("/debasa-admin/restaurants")
@debasa_admin_required
def debasa_restaurants():
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT id, slug, name, enabled FROM restaurants ORDER BY id")
        rows = cur.fetchall()
    finally:
        cur.close()
    return render_template_string(_REST_LIST_PAGE, rows=rows, base=_rest_base())


@app.route("/debasa-admin/restaurants/<int:rid>")
@debasa_admin_required
def debasa_restaurant(rid):
    if rid == 1:
        return redirect(url_for("debasa_restaurants"))
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT id, slug, name, phone, logo, banner, enabled, theme, (admin_pass_hash <> '') AS has_pw FROM restaurants WHERE id = %s", (rid,))
        r = cur.fetchone()
        if not r:
            return "Not found", 404
        cur.execute("SELECT title, details, price, active FROM menu_special WHERE id = %s", (rid,))
        sp = cur.fetchone() or {"title": "", "details": "", "price": "", "active": 0}
        cur.execute("SELECT id, name, category, description, price, image, sold_out FROM menu "
                    "WHERE restaurant_id = %s ORDER BY category, name", (rid,))
        dishes = cur.fetchall()
    finally:
        cur.close()
    cats = sorted({(d["category"] or "").strip() for d in dishes if (d["category"] or "").strip()})
    return render_template_string(_REST_MANAGE_PAGE, r=r, sp=sp, dishes=dishes, cats=cats, base=_rest_base(), themes=MENU_THEMES)


_STICKER_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Table stickers - {{ name }}</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#e9e6df;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#1d1b18}
.bar{max-width:820px;margin:14px auto;padding:0 14px;display:flex;gap:10px;flex-wrap:wrap;align-items:flex-end}
.bar label{display:block;font-size:12px;color:#6b6257;margin-bottom:3px}
.bar input{height:42px;width:100px;padding:0 10px;border:1px solid #cfc9bd;border-radius:10px;font:inherit}
.bar button,.bar a{height:42px;padding:0 18px;border-radius:99px;border:1px solid #98501f;background:#c4682f;color:#fff;font:600 14px system-ui;cursor:pointer;display:inline-flex;align-items:center;text-decoration:none}
.bar a{background:#fff;color:#1d1b18;border-color:#cfc9bd}
.note{max-width:820px;margin:0 auto 12px;padding:0 14px;color:#6b6257;font-size:13px}
.sheet{max-width:820px;margin:0 auto 30px;display:grid;grid-template-columns:repeat(2,1fr);gap:12px;padding:0 14px}
.st{background:#fff;border:1px dashed #b9b1a3;border-radius:6px;padding:14px 14px 12px;text-align:center;break-inside:avoid;page-break-inside:avoid}
.st .hn{font:700 15px Georgia,serif;margin-bottom:6px;min-height:20px}
.st .qr{width:100%;max-width:230px;margin:0 auto}.st .qr svg{width:100%;height:auto;display:block}
.st .sc{font:800 22px system-ui;letter-spacing:1px;margin-top:4px}
.st .tb{font:700 17px system-ui;letter-spacing:2px;margin-top:2px}
@media print{body{background:#fff}.bar,.note{display:none}.sheet{max-width:none;gap:6mm;padding:0;margin:0}.st{border:1px dashed #999;border-radius:0}
@page{size:A4;margin:8mm}.st{padding:6mm 5mm 5mm}.st .qr{max-width:56mm}.st .hn{font-size:13px;margin-bottom:3mm}.st .sc{font-size:19px}.st .tb{font-size:15px}}
</style></head><body>
<form class="bar" method="GET"><div><label>Tables</label><input type="number" name="n" value="{{ n }}" min="1" max="200"></div><div><label>Start at</label><input type="number" name="start" value="{{ start }}" min="1" max="500"></div><button type="submit">Update</button><button type="button" onclick="window.print()">Print / Save as PDF</button><a href="{{ back }}">Back</a></form>
<div class="note">Scan one sticker with your phone before you print. Print on A4 (6 per page), or choose "Save as PDF" and take it to the print shop. Link example: <code>{{ example }}</code></div>
<div class="sheet">{% for t in items %}<div class="st"><div class="hn">{{ name }}</div><div class="qr">{{ t.svg|safe }}</div><div class="sc">SCAN MENU</div><div class="tb">TABLE {{ t.n }}</div></div>{% endfor %}</div>
</body></html>"""


@app.route("/debasa-admin/restaurants/<int:rid>/stickers")
@debasa_admin_required
def debasa_restaurant_stickers(rid):
    import qrmini
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT id, slug, name FROM restaurants WHERE id = %s", (rid,))
        r = cur.fetchone()
    finally:
        cur.close()
    if not r:
        return "Not found", 404
    try:
        n = max(1, min(200, int(request.args.get("n", 10))))
        start = max(1, min(500, int(request.args.get("start", 1))))
    except ValueError:
        n, start = 10, 1
    base = os.getenv("QR_REDIRECT_BASE", "https://michael-code-dot.github.io/hotel-qr-redirect/")
    if not base.endswith("/"):
        base += "/"
    slug = "" if rid == 1 else re.sub(r"[^a-zA-Z0-9_-]", "", r["slug"] or "")

    def link(t):
        return "%s?r=%s&table=%d" % (base, slug, t) if slug else "%s?table=%d" % (base, t)
    items = [{"n": t, "svg": qrmini.svg(link(t))} for t in range(start, start + n)]
    resp = make_response(render_template_string(
        _STICKER_PAGE, name=r["name"], items=items, n=n, start=start, example=link(start),
        back=url_for("debasa_restaurant", rid=rid) if rid != 1 else url_for("debasa_restaurants")))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/debasa-admin/restaurants/api", methods=["POST"])
@debasa_admin_required
@limiter.limit("600 per hour")
def debasa_restaurants_api():
    d = request.get_json(silent=True) or {}
    action = str(d.get("action") or "")
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        if action == "create":
            name = _clean_name(d.get("name"))
            if len(name) < 2:
                return jsonify(ok=False, error="Type a restaurant name (letters and numbers)."), 400
            base_slug = _slugify(name)
            slug, n = base_slug, 1
            while True:
                cur.execute("SELECT COUNT(*) FROM restaurants WHERE slug = %s", (slug,))
                if not cur.fetchone()[0] and slug != "magic-mandi":
                    break
                n += 1
                slug = "%s-%d" % (base_slug[:36], n)
            cur.execute("INSERT INTO restaurants (slug, name, phone) VALUES (%s, %s, %s)",
                        (slug, name, _clean_phone(d.get("phone"))))
            rid = cur.lastrowid
            cur.execute("INSERT IGNORE INTO menu_special (id) VALUES (%s)", (rid,))
            conn.commit()
            invalidate_caches()
            return jsonify(ok=True, id=rid, slug=slug)

        try:
            rid = int(d.get("rid"))
        except (TypeError, ValueError):
            return jsonify(ok=False, error="Bad request"), 400
        if rid <= 1:
            return jsonify(ok=False, error="The main menu is managed in the old admin."), 400
        cur.execute("SELECT COUNT(*) FROM restaurants WHERE id = %s", (rid,))
        if not cur.fetchone()[0]:
            return jsonify(ok=False, error="Restaurant not found"), 404

        if action == "update":
            name = _clean_name(d.get("name"))
            if len(name) < 2:
                return jsonify(ok=False, error="Name is too short."), 400
            cur.execute("UPDATE restaurants SET name=%s, phone=%s, logo=%s, banner=%s, enabled=%s WHERE id=%s",
                        (name, _clean_phone(d.get("phone")), str(d.get("logo") or "").strip()[:255],
                         str(d.get("banner") or "").strip()[:255], 1 if d.get("enabled") else 0, rid))
        elif action == "theme":
            key = str(d.get("theme") or "")
            if key and key not in MENU_THEMES:
                return jsonify(ok=False, error="Unknown look."), 400
            cur.execute("UPDATE restaurants SET theme=%s WHERE id=%s", (key, rid))
        elif action == "special":
            title = str(d.get("title") or "").strip()[:80]
            cur.execute("INSERT IGNORE INTO menu_special (id) VALUES (%s)", (rid,))
            cur.execute("UPDATE menu_special SET title=%s, details=%s, price=%s, active=%s, image='' WHERE id=%s",
                        (title, str(d.get("details") or "").strip()[:200], str(d.get("price") or "").strip()[:30],
                         1 if d.get("active") and title else 0, rid))
        elif action in ("dish_add", "dish_update"):
            name = str(d.get("name") or "").strip()[:255]
            try:
                price = Decimal(str(d.get("price")))
                if not price.is_finite() or price <= 0 or price >= 10000000:
                    raise ValueError
            except (InvalidOperation, ValueError):
                price = None
            if not name or price is None:
                return jsonify(ok=False, error="Enter a name and a price above zero."), 400
            cat = (str(d.get("category") or "").strip() or "Menu")[:100]
            desc = str(d.get("description") or "").strip()[:1000]
            img = str(d.get("image") or "").strip()[:255]
            if action == "dish_add":
                cur.execute("INSERT INTO menu (name, category, description, price, image, restaurant_id) "
                            "VALUES (%s, %s, %s, %s, %s, %s)", (name, cat, desc, price, img, rid))
            else:
                cur.execute("UPDATE menu SET name=%s, category=%s, description=%s, price=%s, image=%s "
                            "WHERE id=%s AND restaurant_id=%s", (name, cat, desc, price, img, int(d.get("id")), rid))
        elif action == "dish_finished":
            cur.execute("UPDATE menu SET sold_out=%s WHERE id=%s AND restaurant_id=%s",
                        (1 if d.get("finished") else 0, int(d.get("id")), rid))
        elif action == "dish_delete":
            cur.execute("DELETE FROM menu WHERE id=%s AND restaurant_id=%s", (int(d.get("id")), rid))
        elif action == "delete_restaurant":
            cur.execute("DELETE FROM menu WHERE restaurant_id=%s", (rid,))
            cur.execute("DELETE FROM menu_special WHERE id=%s", (rid,))
            cur.execute("DELETE FROM restaurants WHERE id=%s", (rid,))
        else:
            return jsonify(ok=False, error="Unknown action"), 400
        conn.commit()
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Bad request"), 400
    except Exception:
        app.logger.exception("RESTAURANT API FAILED")
        return jsonify(ok=False, error="Could not save. Please try again."), 503
    finally:
        if conn is not None:
            conn.close()
    invalidate_caches()
    return jsonify(ok=True)


# ---------------------------------------------------------------------------
# Hotel self-service admin. Every hotel added at /debasa-admin/restaurants gets
# its own private page at /h/<name>/admin with its own password (you set it on
# the hotel's page). The hotel can add, edit and delete dishes, mark dishes
# finished, set today's special and upload photos. It only ever sees its own menu.
# ---------------------------------------------------------------------------
_HOTEL_LOGIN_PAGE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>{{ name }} admin</title>
{% include '_admin_theme.html' %}
<style>.cc{min-height:100vh;display:grid;place-items:center;padding:24px}.cc .bx{width:100%;max-width:420px}.cc .ico{width:60px;height:60px;border-radius:20px;margin:0 auto 14px;display:grid;place-items:center;font:600 26px var(--ax-serif);color:#fff;background:linear-gradient(145deg,#d98250,#a9561f);box-shadow:0 12px 20px -8px rgba(169,86,31,.7)}
.cc h2{text-align:center;font:500 28px var(--ax-serif)!important;margin:0}.cc .d{text-align:center;color:var(--ax-mute);margin:6px 0 22px}
.cc label{display:block;font:500 11px var(--ax-mono);letter-spacing:.8px;text-transform:uppercase;color:var(--ax-mute);margin:0 0 7px 4px}
.cc input{width:100%;height:48px;padding:0 18px;border-radius:99px;border:1px solid var(--ax-line2);background:#fbf5ea;box-shadow:var(--ax-well);outline:0;font:inherit}
.cc input:focus{border-color:var(--ax-blue);box-shadow:var(--ax-well),0 0 0 3px rgba(61,107,255,.18)}
.cc .err{margin:0 0 16px;padding:12px 16px;border-radius:14px;background:#fdeaee;border:1px solid #f0b9c4;color:#a42c43;font-weight:500}</style></head>
<body class="ax"><main class="cc"><div class="bx"><section class="ax-card ax-in" style="padding:30px">
<div class="ico">{{ name[:1]|upper }}</div><h2>{{ name }}</h2><p class="d">Menu admin sign in</p>
{% if error %}<div class="err" role="alert">{{ error }}</div>{% endif %}
<form method="POST"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
<label for="p">Password</label><input id="p" name="password" type="password" autocomplete="current-password" required autofocus>
<button class="ax-btn pri" type="submit" style="width:100%;height:48px;margin-top:16px">Sign in</button></form>
<p style="text-align:center;margin-top:18px;font-size:12px;color:var(--ax-mute)">Powered by DEBASA QR</p>
</section></div></main></body></html>"""

_HOTEL_ADMIN_PAGE = r"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>{{ r.name }} menu admin</title>
{% include '_admin_theme.html' %}
<style>
.hw{max-width:860px;margin:0 auto;padding:22px 16px 90px}
.hw .top{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:20px}
.hw .top h1{font:500 clamp(26px,5vw,36px) var(--ax-serif);margin:0;letter-spacing:-.4px}.hw .top p{margin:2px 0 0;color:var(--ax-mute);font-size:13px}.hw .sp{flex:1}
.hw .ax-card{margin-bottom:16px;padding:20px}.hw h2{font:500 20px var(--ax-serif)!important;margin:0 0 12px}
.hw label.l,.md label.l{display:block;font:500 11px var(--ax-mono);letter-spacing:.8px;text-transform:uppercase;color:var(--ax-mute);margin:12px 0 6px 4px}
.hw input[type=text],.hw input[type=number],.hw input[type=search],.hw select,.hw textarea,.md input[type=text],.md input[type=number],.md textarea{width:100%;height:44px;padding:0 16px;border-radius:99px;border:1px solid var(--ax-line2);background:#fbf5ea;box-shadow:var(--ax-well);outline:0;font:inherit;color:var(--ax-ink)}
.hw textarea,.md textarea{height:auto;min-height:80px;padding:12px 16px;border-radius:18px}
.hw input:focus,.hw select:focus,.hw textarea:focus,.md input:focus,.md textarea:focus{border-color:var(--ax-blue);box-shadow:var(--ax-well),0 0 0 3px rgba(61,107,255,.18)}
.dr{display:flex;gap:12px;align-items:center;padding:12px 0;border-top:1px solid var(--ax-line);flex-wrap:wrap}
.dr:first-child{border-top:0}
.dr .im{width:56px;height:56px;border-radius:14px;background:#e3d6bf;box-shadow:var(--ax-well);overflow:hidden;flex:none;display:grid;place-items:center;font-size:10px;color:var(--ax-mute)}.dr .im img{width:100%;height:100%;object-fit:cover}
.dr .in{flex:1;min-width:150px}.dr .in b{display:block}.dr .in small{color:var(--ax-mute)}
.dr.fin .in b{color:var(--ax-bad);text-decoration:line-through}
.dr .ac{display:flex;gap:8px;flex-wrap:wrap}
.ctg{font:600 11px var(--ax-mono);letter-spacing:1px;text-transform:uppercase;color:var(--ax-accent);margin:18px 0 2px}
.pair{display:flex;padding:3px;border-radius:99px;background:#e3d6bf;box-shadow:var(--ax-well)}
.pair button{height:34px;padding:0 13px;border:0;border-radius:99px;background:transparent;font:600 12px var(--ax-font);color:var(--ax-ink2);cursor:pointer}
.pair .on.y{background:linear-gradient(180deg,#34b27c,#1c8458);color:#fff}.pair .on.n{background:linear-gradient(180deg,#e8566e,#c13852);color:#fff}
.md{position:fixed;inset:0;z-index:100;background:rgba(42,33,24,.55);display:none;align-items:flex-end;justify-content:center;padding:0}
.md.open{display:flex}.md .bx{width:100%;max-width:560px;max-height:92vh;overflow:auto;background:linear-gradient(180deg,var(--ax-card),var(--ax-card2));border-radius:26px 26px 0 0;padding:22px;box-shadow:0 -20px 60px -20px #000}
@media(min-width:700px){.md{align-items:center;padding:16px}.md .bx{border-radius:26px}}
.msg{position:fixed;left:50%;top:14px;z-index:200;transform:translate(-50%,-14px);opacity:0;pointer-events:none;transition:.25s;background:var(--ax-dark);color:#fff;border-radius:99px;padding:11px 22px;font-weight:600;max-width:90vw;text-align:center}.msg.show{opacity:1;transform:translate(-50%,0)}
.ph{display:flex;gap:12px;align-items:center}.ph .pv{width:76px;height:76px;border-radius:16px;background:#e3d6bf;box-shadow:var(--ax-well);overflow:hidden;display:grid;place-items:center;font-size:11px;color:var(--ax-mute);flex:none}.ph .pv img{width:100%;height:100%;object-fit:cover}
.hint{font-size:12.5px;color:var(--ax-mute);margin:6px 4px 0}
</style></head><body class="ax"><div class="hw">
<div class="top"><div><h1>{{ r.name }}</h1><p>Menu admin</p></div><span class="sp"></span>
<a class="ax-btn" href="/r/{{ r.slug }}" target="_blank" rel="noopener">View menu</a>
<form method="POST" action="/h/{{ r.slug }}/admin/logout" style="display:contents"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}"><button class="ax-btn danger" type="submit">Log out</button></form></div>

<section class="ax-card"><h2>🔥 Today's special</h2>
<label class="l">Title</label><input type="text" id="spT" maxlength="80" value="{{ sp.title }}" placeholder="e.g. Chicken Mandi">
<label class="l">Short details (optional)</label><input type="text" id="spD" maxlength="200" value="{{ sp.details }}">
<label class="l">Price (optional)</label><input type="text" id="spP" maxlength="30" value="{{ sp.price }}" placeholder="e.g. KSh 700">
<div style="display:flex;gap:10px;align-items:center;margin-top:14px;flex-wrap:wrap"><label style="display:flex;gap:8px;align-items:center;font-weight:600"><input type="checkbox" id="spA" style="width:20px;height:20px;accent-color:#b5622f" {% if sp.active %}checked{% endif %}> Show it on the menu</label><span class="sp" style="flex:1"></span><button class="ax-btn pri" id="spS" type="button">Save special</button></div></section>

<section class="ax-card"><div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:6px"><h2 style="margin:0">Dishes <span style="color:var(--ax-mute);font-size:15px">({{ dishes|length }})</span></h2><span style="flex:1"></span><button class="ax-btn pri" id="addB" type="button">+ Add dish</button></div>
<input type="search" id="q" placeholder="Search dishes" style="margin:10px 0 4px">
<p class="hint">Tap <b>Finished</b> when a dish runs out. It shows greyed out on the menu. Tap <b>Available</b> to bring it back.</p>
<div id="list">
{% set ns = namespace(c='') %}{% for d in dishes %}{% if (d.category or 'Menu') != ns.c %}{% set ns.c = (d.category or 'Menu') %}<div class="ctg">{{ ns.c }}</div>{% endif %}
<div class="dr {% if d.sold_out %}fin{% endif %}" data-id="{{ d.id }}" data-s="{{ (d.name ~ ' ' ~ (d.category or ''))|lower }}">
 <div class="im">{% if d.image %}<img loading="lazy" alt="" src="{{ imgurl(d.image) }}">{% else %}No photo{% endif %}</div>
 <div class="in"><b>{{ d.name }}</b><small>KSh {{ '{:,.0f}'.format(d.price) }}</small></div>
 <div class="pair"><button type="button" class="y {% if not d.sold_out %}on{% endif %}" data-f="0">Available</button><button type="button" class="n {% if d.sold_out %}on{% endif %}" data-f="1">Finished</button></div>
 <div class="ac"><button class="ax-btn sm ed" type="button">Edit</button><button class="ax-btn sm danger dl" type="button">Delete</button></div>
</div>{% else %}<div class="ax-empty">No dishes yet. Tap <b>+ Add dish</b>.</div>{% endfor %}
</div></section>
<p style="text-align:center;font-size:12px;color:var(--ax-mute)">Powered by DEBASA QR · Need help? {{ contact }}</p></div>

<div class="md" id="md"><div class="bx"><h2 id="mt" style="font:500 24px var(--ax-serif)!important;margin:0 0 6px">Add dish</h2>
<label class="l">Dish name</label><input type="text" id="mn" maxlength="120">
<label class="l">Category</label><input type="text" id="mc" list="cl" maxlength="60" placeholder="e.g. Mains, Drinks"><datalist id="cl">{% for c in cats %}<option value="{{ c }}">{% endfor %}</datalist>
<label class="l">Price (KSh)</label><input type="number" id="mp" inputmode="decimal" min="1" step="1">
<label class="l">Description (optional)</label><textarea id="mdsc" maxlength="500"></textarea>
<label class="l">Photo</label><div class="ph"><div class="pv" id="pv">No photo</div><div><button type="button" class="ax-btn sm pri" id="upB">Upload photo</button><input type="file" id="upF" accept="image/*" style="display:none"> <button type="button" class="ax-btn sm" id="rmB">Remove</button></div></div>
<div class="hint" id="pm"></div>
<div style="display:flex;gap:10px;justify-content:flex-end;margin-top:20px"><button class="ax-btn" id="mx" type="button">Cancel</button><button class="ax-btn pri" id="ms" type="button">Save</button></div></div></div>
<div class="msg" id="msg"></div>
<script>
var CSRF={{ csrf_token()|tojson }},SLUG={{ r.slug|tojson }},DISHES={{ dishes_json|safe }},BASE={{ base|tojson }},UP={{ upload_enabled|tojson }};
function say(t){var m=document.getElementById('msg');m.textContent=t;m.classList.add('show');clearTimeout(say.t);say.t=setTimeout(function(){m.classList.remove('show')},2400)}
function api(b){return fetch('/h/'+SLUG+'/admin/api',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/json','X-CSRFToken':CSRF},body:JSON.stringify(b)}).then(function(r){return r.json().catch(function(){return{ok:false,error:'Something went wrong.'}})}).catch(function(){return{ok:false,error:'No connection. Try again.'}})}
function $(i){return document.getElementById(i)}
function imgurl(v){v=(v||'').trim();if(!v)return'';if(/^https?:/i.test(v))return v;return BASE+v.split('/').map(encodeURIComponent).join('/')}
$('spS').onclick=function(){api({action:'special',title:$('spT').value,details:$('spD').value,price:$('spP').value,active:$('spA').checked}).then(function(d){say(d.ok?'Special saved':d.error)})};
$('q').oninput=function(){var q=this.value.trim().toLowerCase();document.querySelectorAll('.dr').forEach(function(r){r.style.display=!q||r.dataset.s.indexOf(q)>-1?'':'none'})};
$('list').onclick=function(e){var row=e.target.closest('.dr');if(!row)return;var id=+row.dataset.id;
 var f=e.target.closest('[data-f]');if(f){var fin=f.dataset.f==='1';api({action:'dish_finished',id:id,finished:fin}).then(function(d){if(d.ok){row.classList.toggle('fin',fin);row.querySelector('.y').classList.toggle('on',!fin);row.querySelector('.n').classList.toggle('on',fin);say(fin?'Marked finished':'Available again')}else say(d.error)});return}
 if(e.target.closest('.ed')){open(DISHES.filter(function(x){return x.id===id})[0]);return}
 if(e.target.closest('.dl')){if(confirm('Delete this dish?'))api({action:'dish_delete',id:id}).then(function(d){if(d.ok){row.remove();say('Deleted')}else say(d.error)})}};
var cur=null,img='';
function show(){$('pv').innerHTML=img?'<img alt="" src="'+imgurl(img).replace(/"/g,'&quot;')+'">':'No photo'}
function open(d){cur=d||null;$('mt').textContent=d?'Edit dish':'Add dish';$('mn').value=d?d.name:'';$('mc').value=d?d.category:'';$('mp').value=d?d.price:'';$('mdsc').value=d?d.description:'';img=d?d.image:'';$('pm').textContent=UP?'':'Photo upload is not switched on yet. Ask DEBASA.';show();$('md').classList.add('open');$('mn').focus()}
$('addB').onclick=function(){open(null)};$('mx').onclick=function(){$('md').classList.remove('open')};
$('rmB').onclick=function(){img='';show()};
$('upB').onclick=function(){if(!UP){say('Photo upload is not switched on yet');return}$('upF').click()};
$('upF').onchange=function(){var f=this.files[0];if(!f)return;var fd=new FormData();fd.append('photo',f);fd.append('dish',$('mn').value);fd.append('csrf_token',CSRF);$('pm').textContent='Uploading and shrinking the photo...';$('upB').disabled=true;
 fetch('/h/'+SLUG+'/admin/upload-photo',{method:'POST',body:fd,credentials:'same-origin',headers:{'X-CSRFToken':CSRF}}).then(function(r){return r.json().catch(function(){return{ok:false,error:'Upload failed.'}})}).then(function(d){$('upB').disabled=false;$('upF').value='';if(d.ok){img=d.name;show();$('pm').textContent='Photo ready. Press Save.'}else $('pm').textContent=d.error||'Upload failed.'}).catch(function(){$('upB').disabled=false;$('pm').textContent='No connection.'})};
$('ms').onclick=function(){var b=$('ms');b.disabled=true;api({action:cur?'dish_update':'dish_add',id:cur?cur.id:0,name:$('mn').value,category:$('mc').value,price:$('mp').value,description:$('mdsc').value,image:img}).then(function(d){b.disabled=false;if(d.ok){say('Saved');setTimeout(function(){location.reload()},500)}else say(d.error)})};
</script></body></html>"""


def _hotel_get(slug):
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT id, slug, name, phone, enabled, admin_pass_hash FROM restaurants WHERE slug = %s AND id > 1", (slug,))
        return cur.fetchone()
    finally:
        cur.close()


def hotel_admin_required(view):
    @wraps(view)
    def wrapper(slug, *a, **kw):
        h = _hotel_get(slug)
        if not h or not h["admin_pass_hash"]:
            return "Not found", 404
        if session.get("hotel_rid") != h["id"]:
            return redirect(url_for("hotel_login", slug=slug))
        return view(slug, h, *a, **kw)
    return wrapper


@app.route("/h/<slug>/admin/login", methods=["GET", "POST"])
@limiter.limit("8 per minute", methods=["POST"])
def hotel_login(slug):
    h = _hotel_get(slug)
    if not h or not h["admin_pass_hash"]:
        return "Not found", 404
    error = None
    if request.method == "POST":
        if h["enabled"] and check_password_hash(h["admin_pass_hash"], request.form.get("password", "")):
            session["hotel_rid"] = h["id"]
            return redirect(url_for("hotel_admin", slug=slug))
        error = "Wrong password." if h["enabled"] else "This menu is switched off. Please contact DEBASA."
    return render_template_string(_HOTEL_LOGIN_PAGE, name=h["name"], error=error)


@app.route("/h/<slug>/admin/logout", methods=["POST"])
def hotel_logout(slug):
    session.pop("hotel_rid", None)
    return redirect(url_for("hotel_login", slug=slug))


@app.route("/h/<slug>/admin")
@hotel_admin_required
def hotel_admin(slug, h):
    if not h["enabled"]:
        session.pop("hotel_rid", None)
        return redirect(url_for("hotel_login", slug=slug))
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT id, name, category, description, price, image, sold_out FROM menu "
                    "WHERE restaurant_id = %s ORDER BY category, name", (h["id"],))
        dishes = cur.fetchall()
        cur.execute("SELECT title, details, price, active FROM menu_special WHERE id = %s", (h["id"],))
        sp = cur.fetchone() or {"title": "", "details": "", "price": "", "active": 0}
    finally:
        cur.close()
    cats = sorted({(d["category"] or "").strip() for d in dishes if (d["category"] or "").strip()})
    dj = json.dumps([{"id": d["id"], "name": d["name"], "category": d["category"] or "",
                      "description": d["description"] or "", "price": float(d["price"]),
                      "image": d["image"] or ""} for d in dishes]).replace("</", "<\\/")
    resp = make_response(render_template_string(
        _HOTEL_ADMIN_PAGE, r=h, dishes=dishes, sp=sp, cats=cats, dishes_json=dj,
        imgurl=_img_url, base=TENANT_IMG_BASE, upload_enabled=photo_upload_enabled(),
        contact=os.getenv("CONTACT_PHONE", "0759971119")))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/h/<slug>/admin/api", methods=["POST"])
@hotel_admin_required
@limiter.limit("300 per hour")
def hotel_admin_api(slug, h):
    if not h["enabled"]:
        return jsonify(ok=False, error="This menu is switched off. Please contact DEBASA."), 403
    d = request.get_json(silent=True) or {}
    action = str(d.get("action") or "")
    rid = h["id"]
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        if action == "special":
            title = str(d.get("title") or "").strip()[:80]
            cur.execute("INSERT IGNORE INTO menu_special (id) VALUES (%s)", (rid,))
            cur.execute("UPDATE menu_special SET title=%s, details=%s, price=%s, active=%s, image='' WHERE id=%s",
                        (title, str(d.get("details") or "").strip()[:200], str(d.get("price") or "").strip()[:30],
                         1 if d.get("active") and title else 0, rid))
        elif action in ("dish_add", "dish_update"):
            name = str(d.get("name") or "").strip()[:255]
            try:
                price = Decimal(str(d.get("price")))
                if not price.is_finite() or price <= 0 or price >= 10000000:
                    raise ValueError
            except (InvalidOperation, ValueError):
                price = None
            if not name or price is None:
                return jsonify(ok=False, error="Enter a name and a price above zero."), 400
            cat = (str(d.get("category") or "").strip() or "Menu")[:100]
            desc = str(d.get("description") or "").strip()[:1000]
            img = str(d.get("image") or "").strip()[:255]
            if img and not (img.startswith(slug + "/") and ".." not in img):
                img = ""
            if action == "dish_add":
                cur.execute("SELECT COUNT(*) FROM menu WHERE restaurant_id = %s", (rid,))
                if cur.fetchone()[0] >= 400:
                    return jsonify(ok=False, error="Too many dishes. Please contact DEBASA."), 400
                cur.execute("INSERT INTO menu (name, category, description, price, image, restaurant_id) "
                            "VALUES (%s, %s, %s, %s, %s, %s)", (name, cat, desc, price, img, rid))
            else:
                cur.execute("UPDATE menu SET name=%s, category=%s, description=%s, price=%s, image=%s "
                            "WHERE id=%s AND restaurant_id=%s", (name, cat, desc, price, img, int(d.get("id")), rid))
        elif action == "dish_finished":
            cur.execute("UPDATE menu SET sold_out=%s WHERE id=%s AND restaurant_id=%s",
                        (1 if d.get("finished") else 0, int(d.get("id")), rid))
        elif action == "dish_delete":
            cur.execute("DELETE FROM menu WHERE id=%s AND restaurant_id=%s", (int(d.get("id")), rid))
        else:
            return jsonify(ok=False, error="Unknown action"), 400
        conn.commit()
    except (TypeError, ValueError):
        return jsonify(ok=False, error="Bad request"), 400
    except Exception:
        app.logger.exception("HOTEL ADMIN API FAILED")
        return jsonify(ok=False, error="Could not save. Please try again."), 503
    finally:
        if conn is not None:
            conn.close()
    invalidate_caches()
    return jsonify(ok=True)


@app.route("/h/<slug>/admin/upload-photo", methods=["POST"])
@hotel_admin_required
@limiter.limit("60 per hour")
def hotel_upload_photo(slug, h):
    if not photo_upload_enabled():
        return jsonify(ok=False, error="Photo upload is not switched on yet. Please contact DEBASA."), 503
    file = request.files.get("photo")
    if file is None or not file.filename:
        return jsonify(ok=False, error="Please choose a photo."), 400
    stem = photo_slug(request.form.get("dish", "").strip() or os.path.splitext(file.filename)[0])
    try:
        data = prepare_photo(file)
        name = "%s/%s_%s.jpg" % (slug, stem, secrets.token_hex(3))
        github_save_photo(name, data)
    except PhotoError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        app.logger.exception("HOTEL PHOTO UPLOAD FAILED")
        return jsonify(ok=False, error="Something went wrong while saving the photo."), 500
    return jsonify(ok=True, name=name, kb=round(len(data) / 1024))


@app.route("/debasa-admin/restaurants/<int:rid>/password", methods=["POST"])
@debasa_admin_required
def debasa_hotel_password(rid):
    if rid <= 1:
        return jsonify(ok=False, error="Not for the main menu."), 400
    d = request.get_json(silent=True) or {}
    pw = str(d.get("password") or "").strip()
    if d.get("generate"):
        pw = "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(8))
    if d.get("remove"):
        new_hash = ""
    elif len(pw) < 6 or len(pw) > 64:
        return jsonify(ok=False, error="Use 6 or more characters."), 400
    else:
        new_hash = generate_password_hash(pw)
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        cur.execute("UPDATE restaurants SET admin_pass_hash=%s WHERE id=%s", (new_hash, rid))
        conn.commit()
    except Exception:
        app.logger.exception("HOTEL PASSWORD FAILED")
        return jsonify(ok=False, error="Could not save."), 503
    finally:
        if conn is not None:
            conn.close()
    invalidate_caches()
    return jsonify(ok=True, password=pw if new_hash else "")


@app.route("/debasa-admin/ratings")
@debasa_admin_required
def debasa_ratings():
    conn = None
    try:
        conn = get_pool_conn()
        cur = conn.cursor()
        cur.execute("SELECT stars, COUNT(*) FROM menu_ratings GROUP BY stars")
        counts = {int(k): int(v) for k, v in cur.fetchall()}
        cur.execute("SELECT rated_at, stars, comment, table_no FROM menu_ratings "
                    "ORDER BY id DESC LIMIT 100")
        rows = cur.fetchall()
        cur.close()
    finally:
        if conn is not None:
            conn.close()
    total = sum(counts.values())
    avg = round(sum(k * v for k, v in counts.items()) / total, 1) if total else 0
    top = max(counts.values()) if counts else 1
    dist = [(n, counts.get(n, 0), round(100 * counts.get(n, 0) / top)) for n in (5, 4, 3, 2, 1)]
    full = int(round(avg))
    return render_template_string(_RATINGS_PAGE, avg=avg, total=total, dist=dist, rows=rows,
                                  stars_txt="★" * full + "☆" * (5 - full))


@app.route('/admin/login', methods=['GET', 'POST'])
@limiter.limit("5 per minute", methods=["POST"])
def admin_login():
    error = None
    if request.method == 'POST':
        entered_password = request.form.get('password', '').strip()
        if check_password_hash(ADMIN_PASSWORD_HASH, entered_password):
            session.clear()
            session['admin_logged_in'] = True
            return redirect(url_for('admin'))
        else:
            error = 'Incorrect password. Please try again.'
    return render_template('admin_login.html', error=error)


@app.route('/admin/logout')
def admin_logout():
    session.pop('admin_logged_in', None)
    return redirect(url_for('admin_login'))


@app.route("/debasa-admin/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def debasa_admin_login():
    error = None

    if request.method == "POST":
        entered_password = request.form.get("password", "").strip()

        if check_password_hash(DEBASA_ADMIN_PASSWORD_HASH, entered_password):
            session.clear()
            session["debasa_admin_logged_in"] = True
            return redirect(url_for("debasa_subscription"))

        error = "Incorrect DEBASA admin password. Please try again."

    return render_template("debasa_admin_login.html", error=error)


@app.route("/debasa-admin/logout")
def debasa_admin_logout():
    session.pop("debasa_admin_logged_in", None)
    return redirect(url_for("debasa_admin_login"))


@app.route("/admin")
@admin_required
def admin():
    if not restaurant_menu_is_enabled():
        return render_payment_required()
    page = render_template("admin.html")
    link = '<a href="/admin/live" class="button button-secondary">Finished dishes &amp; today\'s special</a>'
    marker = re.search(r'<a [^>]*>\s*Manage menu\s*</a>', page)
    if marker:
        page = page[:marker.end()] + "\n" + link + page[marker.end():]
    else:
        page = page.replace("</body>", '<div style="position:fixed;left:16px;bottom:16px;z-index:50">' + link + "</div></body>", 1)
    return page



def record_payment(cursor, subscription_id, amount, note):
    """Save one payment line (shows in the income chart). Never blocks a renewal."""
    try:
        ref = "AUTO-%s-%s" % (subscription_id, int(time.time() * 1000))
        cursor.execute(
            """INSERT INTO debasa_subscription_payments
               (subscription_id, amount, payment_date, payment_reference, confirmed_by, notes)
               VALUES (%s, %s, %s, %s, 'admin', %s)""",
            (subscription_id, amount, date.today(), ref, note))
    except Exception:
        app.logger.exception("PAYMENT RECORD FAILED")

@app.route("/debasa-admin/subscriptions")
@debasa_admin_required
def debasa_subscription():
    subscriptions = []
    total_subscriptions = 0
    active_subscriptions = 0
    renewals_due = 0
    database_error = False

    today = date.today()
    renewal_cutoff = today + timedelta(days=7)

    cursor = None

    try:
        database = get_db()
        cursor = database.cursor(dictionary=True)

        cursor.execute("""
            SELECT
                id,
                customer_name,
                monthly_fee,
                start_date,
                expiry_date,
                grace_days,
                status,
                created_at
            FROM debasa_subscription
            ORDER BY expiry_date ASC, id DESC
        """)

        rows = cursor.fetchall()

        for item in rows:
            start_date = item["start_date"]
            expiry_date = item["expiry_date"]
            grace_days = int(item.get("grace_days") or 0)
            grace_end_date = expiry_date + timedelta(days=grace_days)

            subscription_status = (item.get("status") or "pending").lower()

            if subscription_status == "pending":
                display_status = "pending"
            elif subscription_status != "active":
                display_status = subscription_status
            elif today < start_date:
                display_status = "upcoming"
            elif today > grace_end_date:
                display_status = "expired"
            elif today > expiry_date:
                display_status = "grace_period"
            elif expiry_date <= renewal_cutoff:
                display_status = "expiring_soon"
            else:
                display_status = "active"

            item["display_status"] = display_status
            subscriptions.append(item)

            if display_status == "active":
                active_subscriptions += 1

            if display_status in ("expiring_soon", "grace_period"):
                renewals_due += 1

        total_subscriptions = len(subscriptions)

    except Exception:
        app.logger.exception("DEBASA SUBSCRIPTION DASHBOARD ERROR")
        database_error = True

    finally:
        if cursor is not None:
            cursor.close()

    income = []
    collected_month = 0
    collected_total = 0
    try:
        icur = get_db().cursor(dictionary=True)
        icur.execute("""
            SELECT DATE_FORMAT(payment_date, '%Y-%m') AS ym, SUM(amount) AS total
            FROM debasa_subscription_payments
            GROUP BY ym ORDER BY ym
        """)
        by_month = {r["ym"]: float(r["total"] or 0) for r in icur.fetchall()}
        icur.close()
        y, mth = today.year, today.month
        keys = []
        for _ in range(6):
            keys.append((y, mth))
            mth -= 1
            if mth == 0:
                y, mth = y - 1, 12
        for (yy, mm) in reversed(keys):
            k = "%04d-%02d" % (yy, mm)
            income.append({"label": calendar.month_abbr[mm], "amount": by_month.get(k, 0.0)})
        collected_month = by_month.get("%04d-%02d" % (today.year, today.month), 0.0)
        collected_total = sum(by_month.values())
    except Exception:
        app.logger.exception("INCOME QUERY FAILED")

    menu_enabled = True
    restaurant_name = "Magic Mandi and Grill Hotel"
    auto_off = ""
    forced_on = ""
    main_sub_id = None
    tenants = []
    try:
        tcur = get_db().cursor(dictionary=True)
        tcur.execute("SELECT id, slug, name, enabled FROM restaurants WHERE id > 1 ORDER BY id")
        tenants = tcur.fetchall()
        tcur.close()
    except Exception:
        app.logger.exception("TENANT LIST FAILED")

    try:
        settings_cursor = get_db().cursor(dictionary=True)
        settings_cursor.execute("""
            SELECT restaurant_name, menu_enabled
            FROM debasa_qr_settings
            WHERE id = 1
        """)
        menu_settings = settings_cursor.fetchone()
        settings_cursor.close()

        if menu_settings:
            menu_enabled = bool(menu_settings["menu_enabled"])
            restaurant_name = menu_settings["restaurant_name"]

    except Exception:
        app.logger.exception("Unable to load restaurant menu status")

    try:
        SETTINGS_CACHE["data"] = None
        eff = get_menu_settings()
        if eff:
            main_sub_id = eff.get("sub_id")
            if eff.get("menu_enabled_manual") and not eff.get("menu_enabled"):
                auto_off = eff.get("auto_off_reason") or "Subscription is not active"
                menu_enabled = False
            if eff.get("forced_on"):
                forced_on = eff.get("auto_reason_text") or "Subscription is not active"
    except Exception:
        app.logger.exception("AUTO-OFF STATUS FAILED")

    return render_template(
        "subscription.html",
        subscriptions=subscriptions,
        total_subscriptions=total_subscriptions,
        active_subscriptions=active_subscriptions,
        renewals_due=renewals_due,
        database_error=database_error,
        menu_enabled=menu_enabled,
        restaurant_name=restaurant_name,
        auto_off=auto_off,
        forced_on=forced_on,
        tenants=tenants,
        main_sub_id=main_sub_id,
        income=income,
        collected_month=collected_month,
        collected_total=collected_total
    )


@app.route("/debasa-admin/restaurants/<int:rid>/toggle", methods=["POST"])
@debasa_admin_required
def toggle_restaurant_menu(rid):
    if rid <= 1:
        return redirect(url_for("debasa_subscription"))
    database = get_db()
    cursor = database.cursor()
    try:
        cursor.execute("UPDATE restaurants SET enabled = 1 - enabled WHERE id = %s", (rid,))
        database.commit()
        invalidate_caches()
    except Exception:
        database.rollback()
        app.logger.exception("TENANT TOGGLE FAILED")
        return "Unable to update menu status.", 500
    finally:
        cursor.close()
    return redirect(url_for("debasa_subscription"))


@app.route("/debasa-admin/subscriptions/<int:subscription_id>/main", methods=["POST"])
@debasa_admin_required
def set_main_subscription(subscription_id):
    database = get_db()
    cursor = database.cursor()
    try:
        cursor.execute("SELECT id FROM debasa_subscription WHERE id = %s", (subscription_id,))
        if not cursor.fetchone():
            return "Subscription not found.", 404
        cursor.execute("UPDATE debasa_qr_settings SET main_subscription_id = %s WHERE id = 1", (subscription_id,))
        database.commit()
        invalidate_caches()
    except Exception:
        database.rollback()
        app.logger.exception("SET MAIN SUBSCRIPTION FAILED")
        return "Unable to save.", 500
    finally:
        cursor.close()
    return redirect(url_for("debasa_subscription"))


# =====================================================================
#  GROWTH: renewal reminders, M-Pesa code payments, owner link,
#  hotel signup requests and the Google review link
# =====================================================================
_PAY_CONTACT = os.getenv("CONTACT_PHONE", "0759971119")
_GREVIEW_CACHE = {"t": 0.0, "v": ""}


def _pay_text():
    return os.getenv("PAY_INSTRUCTIONS",
                     "Pay by M-Pesa and send the M-Pesa code to %s." % _PAY_CONTACT)


def get_google_review_url():
    """Google review link for the main menu. Never raises, so the menu can't break."""
    now = time.time()
    if now - _GREVIEW_CACHE["t"] < 60:
        return _GREVIEW_CACHE["v"]
    val = ""
    try:
        cur = get_db().cursor()
        try:
            cur.execute("SELECT google_review_url FROM debasa_qr_settings WHERE id = 1")
            row = cur.fetchone()
        finally:
            cur.close()
        val = (row[0] or "").strip() if row else ""
        if not val.startswith("https://"):
            val = ""
    except Exception:
        app.logger.warning("google_review_url not available yet")
    _GREVIEW_CACHE["t"] = now
    _GREVIEW_CACHE["v"] = val
    return val


@app.context_processor
def _inject_growth():
    return {"google_review": get_google_review_url}


def _sub_state(expiry, grace, status, today=None):
    """(label, css_key, days_left) for one subscription."""
    today = today or date.today()
    days = (expiry - today).days
    if status == "pending":
        return "Awaiting payment", "pending", days
    if status != "active":
        return str(status or "inactive").title(), "expired", days
    if days > 7:
        return "Active", "active", days
    if days >= 0:
        return "Expires soon", "expiring_soon", days
    if -days <= (grace or 0):
        return "Grace period", "grace_period", days
    return "Expired", "expired", days


def _add_months(start, months):
    month_index = start.month - 1 + months
    y = start.year + month_index // 12
    m = month_index % 12 + 1
    d = min(start.day, calendar.monthrange(y, m)[1])
    return date(y, m, d)


def _reminder_text(name, expiry, days, fee):
    fee_t = "{:,.0f}".format(float(fee))
    if days > 1:
        when = "expires on %s (%d days left)" % (expiry.strftime("%d %b %Y"), days)
    elif days == 1:
        when = "expires tomorrow (%s)" % expiry.strftime("%d %b %Y")
    elif days == 0:
        when = "expires today"
    else:
        when = "expired %d day%s ago (%s)" % (-days, "" if days == -1 else "s", expiry.strftime("%d %b %Y"))
    return ("Hello %s, your DEBASA QR menu subscription %s. To keep your menu online please renew "
            "(KSh %s per month). %s Thank you!") % (name, when, fee_t, _pay_text())


def _ensure_token(cur, conn, sub_id):
    cur.execute("SELECT portal_token FROM debasa_subscription WHERE id = %s", (sub_id,))
    row = cur.fetchone()
    if not row:
        return None
    tok = (row[0] if not isinstance(row, dict) else row["portal_token"]) or ""
    if not tok:
        tok = secrets.token_urlsafe(18)
        cur.execute("UPDATE debasa_subscription SET portal_token = %s WHERE id = %s", (tok, sub_id))
        conn.commit()
    return tok


@app.route("/debasa-admin/growth")
@debasa_admin_required
def debasa_growth():
    show_all = request.args.get("all") == "1"
    today = date.today()
    rows, signups, payments, hotels, income = [], [], [], [], []
    allsubs, bars = [], []
    late_amt = mrr = 0.0
    late_n = 0
    inc_total = inc_month = 0.0
    error = False
    try:
        cur = get_db().cursor(dictionary=True)
        cur.execute("SELECT id, customer_name, monthly_fee, expiry_date, grace_days, status, phone "
                    "FROM debasa_subscription ORDER BY expiry_date ASC, id DESC")
        for r in cur.fetchall():
            label, key, days = _sub_state(r["expiry_date"], r["grace_days"], r["status"], today)
            if not show_all and key == "active" and days > 10:
                continue
            phone = _clean_phone(r.get("phone"))
            msg = _reminder_text(r["customer_name"], r["expiry_date"], days, r["monthly_fee"])
            r.update(label=label, key=key, days=days, phone_clean=phone,
                     wa=("https://wa.me/%s?text=%s" % (phone, quote(msg))) if phone else "",
                     msg=msg, fee_i=int(r["monthly_fee"]))
            rows.append(r)
        cur.execute("SELECT id, hotel_name, owner_name, phone, city, note, created_at "
                    "FROM signup_requests WHERE status = 'pending' ORDER BY id DESC LIMIT 50")
        signups = cur.fetchall()
        cur.execute("SELECT p.id, p.amount, p.payment_date, p.payment_reference, p.notes, s.customer_name "
                    "FROM debasa_subscription_payments p JOIN debasa_subscription s ON s.id = p.subscription_id "
                    "ORDER BY p.payment_date DESC, p.id DESC LIMIT 30")
        payments = cur.fetchall()
        cur.execute("SELECT id, customer_name, monthly_fee, expiry_date, grace_days, status FROM debasa_subscription ORDER BY customer_name")
        allsubs = cur.fetchall()
        for x in allsubs:
            lab, k, dd = _sub_state(x["expiry_date"], x["grace_days"], x["status"], today)
            if k in ("expired", "grace_period"):
                late_amt += float(x["monthly_fee"]); late_n += 1
            if k in ("active", "expiring_soon", "grace_period"):
                mrr += float(x["monthly_fee"])
        first = today.replace(day=1)
        for i in range(5, -1, -1):
            y, m = first.year, first.month - i
            while m <= 0:
                m += 12; y -= 1
            ms = date(y, m, 1)
            me = date(y + (m == 12), (m % 12) + 1, 1)
            cur.execute("SELECT COALESCE(SUM(amount),0) AS t FROM debasa_subscription_payments WHERE payment_date >= %s AND payment_date < %s", (ms, me))
            bars.append({"label": ms.strftime("%b"), "amount": float(cur.fetchone()["t"])})
        cur.execute("SELECT id, slug, name, enabled, google_review_url FROM restaurants WHERE id > 1 ORDER BY id")
        hotels = cur.fetchall()
        month_start = today.replace(day=1)
        cur.execute("SELECT s.id, s.customer_name, "
                    "COALESCE(SUM(p.amount), 0) AS total, "
                    "COALESCE(SUM(CASE WHEN p.payment_date >= %s THEN p.amount ELSE 0 END), 0) AS this_month, "
                    "COUNT(p.id) AS n, MAX(p.payment_date) AS last_paid "
                    "FROM debasa_subscription s LEFT JOIN debasa_subscription_payments p ON p.subscription_id = s.id "
                    "GROUP BY s.id, s.customer_name ORDER BY total DESC, s.id", (month_start,))
        income = cur.fetchall()
        inc_total = sum(float(i["total"]) for i in income)
        inc_month = sum(float(i["this_month"]) for i in income)
        cur.close()
        for h in hotels:
            try:
                h["st"] = tenant_stats(h["id"])
            except Exception:
                h["st"] = None
    except Exception:
        app.logger.exception("GROWTH PAGE FAILED")
        error = True
    return render_template_string(_GROWTH_PAGE, rows=rows, signups=signups, payments=payments, error=error, hotels=hotels, income=income, inc_total=inc_total, inc_month=inc_month, base=request.url_root.rstrip("/"),
                                  allsubs=allsubs, bars=bars, late_amt=late_amt, late_n=late_n, mrr=mrr, today=today.isoformat(),
                                  show_all=show_all, greview=get_google_review_url(),
                                  signup_url=request.url_root + "signup")


@app.route("/debasa-admin/subscriptions/<int:subscription_id>/phone", methods=["POST"])
@debasa_admin_required
def set_subscription_phone(subscription_id):
    phone = _clean_phone(request.form.get("phone"))
    conn = get_pool_conn()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE debasa_subscription SET phone = %s WHERE id = %s", (phone, subscription_id))
        conn.commit()
        cur.close()
        flash("Phone saved.", "success")
    except Exception:
        conn.rollback()
        app.logger.exception("SAVE PHONE FAILED")
        flash("Could not save the phone number.", "error")
    finally:
        conn.close()
    return redirect(url_for("debasa_growth", all=request.args.get("all")))


@app.route("/debasa-admin/subscriptions/<int:subscription_id>/pay", methods=["POST"])
@debasa_admin_required
def record_subscription_payment(subscription_id):
    method = request.form.get("method", "mpesa")
    if method not in ("mpesa", "cash", "bank"):
        method = "mpesa"
    record_only = request.form.get("record_only") == "1"
    code = re.sub(r"[^A-Za-z0-9]", "", request.form.get("code", "")).upper()
    try:
        months = int(request.form.get("months", "1"))
    except ValueError:
        months = 0
    try:
        pay_date = datetime.strptime(request.form.get("pay_date") or "", "%Y-%m-%d").date()
    except ValueError:
        pay_date = date.today()
    if pay_date > date.today() or pay_date < date.today() - timedelta(days=800):
        flash("The payment date must be today or a past date (within about 2 years).", "error")
        return redirect(url_for("debasa_growth"))
    if code and (len(code) < 6 or len(code) > 20):
        flash("The code must be 6 to 20 letters and numbers. Leave it empty if you have none.", "error")
        return redirect(url_for("debasa_growth"))
    if months not in (1, 3, 6, 12):
        months = 1
    conn = get_pool_conn()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT id, customer_name, monthly_fee, expiry_date, status FROM debasa_subscription "
                    "WHERE id = %s", (subscription_id,))
        sub = cur.fetchone()
        if not sub:
            flash("Subscription not found.", "error")
            return redirect(url_for("debasa_growth"))
        if not code:
            if method == "mpesa" and not record_only:
                flash("Enter the M-Pesa code, or choose Cash / Bank, or tick 'Past payment'.", "error")
                return redirect(url_for("debasa_growth"))
            code = ("%s%d%s%s" % (method[:1].upper(), subscription_id, pay_date.strftime("%y%m%d"),
                                  secrets.token_hex(2).upper()))
        cur.execute("SELECT COUNT(*) AS c FROM debasa_subscription_payments WHERE payment_reference = %s", (code,))
        if cur.fetchone()["c"]:
            flash("That code was already recorded. Each code can only be used once.", "error")
            return redirect(url_for("debasa_growth"))
        try:
            amount = Decimal(request.form.get("amount") or "")
            if not amount.is_finite() or amount <= 0 or amount > Decimal("99999999"):
                raise InvalidOperation
        except InvalidOperation:
            amount = sub["monthly_fee"] * months
        label = {"mpesa": "M-Pesa", "cash": "Cash", "bank": "Bank"}[method]
        note = "%s, %d month%s%s" % (label, months, "" if months == 1 else "s", ", past payment" if record_only else "")
        cur.execute("INSERT INTO debasa_subscription_payments "
                    "(subscription_id, amount, payment_date, payment_reference, confirmed_by, notes) "
                    "VALUES (%s, %s, %s, %s, 'admin', %s)", (subscription_id, amount, pay_date, code, note))
        if record_only:
            msg = "Recorded KSh %s for %s on %s. The expiry date was not changed." % (
                "{:,.0f}".format(amount), sub["customer_name"], pay_date.strftime("%d %b %Y"))
        else:
            start = max(date.today(), sub["expiry_date"])
            new_expiry = _add_months(start, months)
            new_status = sub["status"] if sub["status"] == "cancelled" else "active"
            cur.execute("UPDATE debasa_subscription SET expiry_date = %s, status = %s WHERE id = %s",
                        (new_expiry, new_status, subscription_id))
            cur.execute("UPDATE debasa_qr_settings SET menu_override = 0 WHERE id = 1")
            msg = "Recorded %s. %s now runs until %s." % (code, sub["customer_name"], new_expiry.strftime("%d %b %Y"))
        conn.commit()
        cur.close()
        invalidate_caches()
        flash(msg, "success")
    except Exception:
        conn.rollback()
        app.logger.exception("RECORD PAYMENT FAILED")
        flash("Could not record the payment. Nothing was changed.", "error")
    finally:
        conn.close()
    return redirect(url_for("debasa_growth"))


_RECEIPT_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex,nofollow"><title>Receipt {{ no }}</title>
<style>
*{box-sizing:border-box}body{margin:0;background:#e9e6df;font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif;color:#1d1b18}
.bar{max-width:640px;margin:16px auto 0;padding:0 16px;display:flex;gap:10px;flex-wrap:wrap}
.bar button,.bar a{height:44px;padding:0 20px;border-radius:99px;border:1px solid #98501f;background:#c4682f;color:#fff;font:600 14px system-ui;cursor:pointer;display:inline-flex;align-items:center;text-decoration:none}
.bar a{background:#fff;color:#1d1b18;border-color:#cfc9bd}
.sheet{max-width:640px;margin:16px auto 40px;background:#fff;border-radius:16px;padding:34px 34px 28px;box-shadow:0 20px 50px -24px rgba(0,0,0,.35)}
.hd{display:flex;justify-content:space-between;gap:16px;align-items:flex-start;border-bottom:2px solid #c4682f;padding-bottom:16px}
.logo{font:700 24px Georgia,serif;letter-spacing:-.5px}.logo small{display:block;font:600 10px system-ui;letter-spacing:2.2px;color:#8a7d6c;margin-top:3px}
.ttl{text-align:right}.ttl b{display:block;font:700 18px Georgia,serif;letter-spacing:1px}.ttl span{color:#6b6257;font-size:13px}
.paid{display:inline-block;margin:18px 0 6px;padding:5px 14px;border:2px solid #1c8458;color:#1c8458;border-radius:8px;font:800 14px system-ui;letter-spacing:2px;transform:rotate(-3deg)}
table{width:100%;border-collapse:collapse;margin-top:10px}td{padding:11px 0;border-bottom:1px solid #eee7da;vertical-align:top}
td:first-child{color:#7a6f61;width:38%;font-size:13px;text-transform:uppercase;letter-spacing:.8px}td:last-child{font-weight:600}
.amt td{border-bottom:0;padding-top:16px}.amt td:last-child{font:700 26px Georgia,serif;color:#b5622f}
.ft{margin-top:22px;padding-top:14px;border-top:1px dashed #cfc9bd;color:#6b6257;font-size:13px;display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap}
@media print{body{background:#fff}.bar{display:none}.sheet{box-shadow:none;margin:0;max-width:none;border-radius:0}@page{size:A5;margin:10mm}}
</style></head><body>
<div class="bar"><button onclick="window.print()">Save as PDF / Print</button><a href="{{ back }}">Back</a></div>
<div class="sheet">
<div class="hd"><div class="logo">DEBASA QR<small>DIGITAL QR MENUS · MOMBASA</small></div><div class="ttl"><b>PAYMENT RECEIPT</b><span>No. {{ no }}</span></div></div>
<div class="paid">PAID</div>
<table>
<tr><td>Received from</td><td>{{ p.customer_name }}</td></tr>
<tr><td>Date</td><td>{{ p.payment_date.strftime('%d %B %Y') }}</td></tr>
<tr><td>For</td><td>{{ p.notes or 'Subscription' }}</td></tr>
<tr><td>Reference / M-Pesa code</td><td>{{ p.payment_reference }}</td></tr>
{% if p.expiry_date %}<tr><td>Menu active until</td><td>{{ p.expiry_date.strftime('%d %B %Y') }}</td></tr>{% endif %}
<tr class="amt"><td>Amount received</td><td>KSh {{ '{:,.0f}'.format(p.amount) }}</td></tr>
</table>
<div class="ft"><span>Thank you for choosing DEBASA QR.</span><span>Joseph Mwema · {{ phone }}</span></div>
</div></body></html>"""


@app.route("/debasa-admin/payments/<int:payment_id>/receipt")
@debasa_admin_required
def payment_receipt(payment_id):
    conn = get_pool_conn()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT p.id, p.amount, p.payment_date, p.payment_reference, p.notes, "
                    "s.customer_name, s.expiry_date FROM debasa_subscription_payments p "
                    "JOIN debasa_subscription s ON s.id = p.subscription_id WHERE p.id = %s", (payment_id,))
        p = cur.fetchone()
        cur.close()
    finally:
        conn.close()
    if not p:
        return "Payment not found", 404
    resp = make_response(render_template_string(
        _RECEIPT_PAGE, p=p, no="R-%05d" % p["id"], phone=os.getenv("CONTACT_PHONE", "0759971119"),
        back=url_for("debasa_growth")))
    resp.headers["Cache-Control"] = "no-store"
    return resp


@app.route("/debasa-admin/payments/<int:payment_id>/delete", methods=["POST"])
@debasa_admin_required
def delete_subscription_payment(payment_id):
    conn = get_pool_conn()
    try:
        cur = conn.cursor()
        cur.execute("DELETE FROM debasa_subscription_payments WHERE id = %s", (payment_id,))
        conn.commit()
        cur.close()
        flash("Payment removed. The expiry date was not changed.", "success")
    except Exception:
        conn.rollback()
        app.logger.exception("DELETE PAYMENT FAILED")
        flash("Could not remove the payment.", "error")
    finally:
        conn.close()
    return redirect(url_for("debasa_growth"))


@app.route("/debasa-admin/payments.csv")
@debasa_admin_required
def payments_csv():
    cur = get_db().cursor()
    try:
        cur.execute("SELECT p.payment_date, s.customer_name, p.amount, p.payment_reference, p.notes "
                    "FROM debasa_subscription_payments p JOIN debasa_subscription s ON s.id = p.subscription_id "
                    "ORDER BY p.payment_date DESC, p.id DESC")
        data = cur.fetchall()
    finally:
        cur.close()
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Date", "Hotel", "Amount (KSh)", "Reference", "Notes"])
    for r in data:
        w.writerow([r[0], r[1], r[2], r[3], r[4] or ""])
    return Response(out.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=debasa-payments.csv"})


@app.route("/debasa-admin/subscriptions/<int:subscription_id>/owner-link")
@debasa_admin_required
def subscription_owner_link(subscription_id):
    conn = get_pool_conn()
    try:
        cur = conn.cursor()
        tok = _ensure_token(cur, conn, subscription_id)
        cur.close()
    finally:
        conn.close()
    if not tok:
        return "Subscription not found.", 404
    return redirect("/owner/" + tok)


@app.route("/owner/<token>")
@limiter.limit("120 per hour")
def owner_portal(token):
    if not re.fullmatch(r"[A-Za-z0-9_\-]{16,40}", token or ""):
        return "Not found", 404
    try:
        cur = get_db().cursor(dictionary=True)
        cur.execute("SELECT id, customer_name, monthly_fee, expiry_date, grace_days, status, restaurant_id FROM debasa_subscription "
                    "WHERE portal_token = %s", (token,))
        sub = cur.fetchone()
        if not sub:
            cur.close()
            return "This link is not valid. Please ask DEBASA for a new one.", 404
        cur.execute("SELECT amount, payment_date, payment_reference FROM debasa_subscription_payments "
                    "WHERE subscription_id = %s ORDER BY id DESC LIMIT 6", (sub["id"],))
        pays = cur.fetchall()
        cur.close()
    except Exception:
        app.logger.exception("OWNER PORTAL FAILED")
        return "Temporarily unavailable. Please try again in a moment.", 503
    label, key, days = _sub_state(sub["expiry_date"], sub["grace_days"], sub["status"])
    stats = None
    try:
        eff = get_menu_settings()
        if eff and eff.get("sub_id") == sub["id"]:
            d = analytics_data("30", None, None, None, None)
            k, fb = d["kpi"], d["feedback"]
            stats = {"scans": k["period_scans"], "phones": k["period_visitors"],
                     "returning": k["period_returning_pct"], "peak": k["peak_hour"],
                     "rating": fb["rating"]["avg"], "reviews": fb["rating"]["total"]}
        else:
            trid = int(sub.get("restaurant_id") or 0)
            if trid <= 1:
                cur2 = get_db().cursor()
                cur2.execute("SELECT id FROM restaurants WHERE id > 1 AND LOWER(name) = LOWER(%s) LIMIT 1", (sub["customer_name"],))
                m = cur2.fetchone()
                cur2.close()
                trid = int(m[0]) if m else 0
            if trid > 1:
                stats = tenant_stats(trid)
    except Exception:
        app.logger.exception("OWNER PORTAL STATS FAILED")
    resp = make_response(render_template_string(
        _OWNER_PAGE, s=sub, label=label, key=key, days=days, pays=pays, stats=stats,
        pay_text=_pay_text(), contact=_PAY_CONTACT, fee_t="{:,.0f}".format(float(sub["monthly_fee"]))))
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    resp.headers["Cache-Control"] = "private, no-store"
    return resp


@app.route("/signup", methods=["GET", "POST"])
@limiter.limit("6 per hour", methods=["POST"])
def public_signup():
    sent, error = False, ""
    if request.method == "POST":
        if request.form.get("website"):       # honeypot: real people leave this empty
            return redirect(url_for("public_signup"))
        name = _clean_name(request.form.get("hotel_name"))
        owner = _clean_name(request.form.get("owner_name"))
        phone = _clean_phone(request.form.get("phone"))
        city = _clean_name(request.form.get("city"))
        note = re.sub(r"\s+", " ", request.form.get("note", "")).strip()[:300]
        if len(name) < 2 or len(owner) < 2 or len(phone) < 9:
            error = "Please type the hotel name, your name and a phone number we can reach."
        else:
            try:
                conn = get_pool_conn()
                try:
                    cur = conn.cursor()
                    cur.execute("INSERT INTO signup_requests (hotel_name, owner_name, phone, city, note) "
                                "VALUES (%s, %s, %s, %s, %s)", (name, owner, phone, city, note))
                    conn.commit()
                    cur.close()
                finally:
                    conn.close()
                sent = True
            except Exception:
                app.logger.exception("SIGNUP FAILED")
                error = "Sorry, we could not save that. Please try again in a moment."
    return render_template_string(_SIGNUP_PAGE, sent=sent, error=error, contact=_PAY_CONTACT)


@app.route("/debasa-admin/signups/<int:signup_id>/<action>", methods=["POST"])
@debasa_admin_required
def review_signup(signup_id, action):
    if action not in ("approve", "reject"):
        return "Not found", 404
    conn = get_pool_conn()
    try:
        cur = conn.cursor(dictionary=True)
        cur.execute("SELECT id, hotel_name, phone, status FROM signup_requests WHERE id = %s", (signup_id,))
        s = cur.fetchone()
        if not s or s["status"] != "pending":
            flash("That request was already handled.", "error")
            return redirect(url_for("debasa_growth"))
        if action == "reject":
            cur.execute("UPDATE signup_requests SET status = 'rejected' WHERE id = %s", (signup_id,))
            conn.commit()
            flash("Request rejected.", "success")
            return redirect(url_for("debasa_growth"))
        base_slug = _slugify(s["hotel_name"])
        slug, n = base_slug, 1
        while True:
            cur.execute("SELECT COUNT(*) AS c FROM restaurants WHERE slug = %s", (slug,))
            if not cur.fetchone()["c"] and slug != "magic-mandi":
                break
            n += 1
            slug = "%s-%d" % (base_slug[:36], n)
        cur.execute("INSERT INTO restaurants (slug, name, phone) VALUES (%s, %s, %s)", (slug, s["hotel_name"], s["phone"]))
        rid = cur.lastrowid
        cur.execute("INSERT IGNORE INTO menu_special (id) VALUES (%s)", (rid,))
        today = date.today()
        cur.execute("INSERT INTO debasa_subscription (customer_name, monthly_fee, start_date, expiry_date, grace_days, status, phone, restaurant_id) "
                    "VALUES (%s, %s, %s, %s, %s, 'pending', %s, %s)",
                    (s["hotel_name"], Decimal("1000"), today, today + timedelta(days=14), 7, s["phone"], rid))
        cur.execute("UPDATE signup_requests SET status = 'approved' WHERE id = %s", (signup_id,))
        conn.commit()
        invalidate_caches()
        flash("Approved. Menu link: /r/%s. Add their dishes from Restaurants, then Activate the subscription once they pay." % slug, "success")
    except Exception:
        conn.rollback()
        app.logger.exception("REVIEW SIGNUP FAILED")
        flash("Could not process that request. Nothing was changed.", "error")
    finally:
        conn.close()
    return redirect(url_for("debasa_growth"))


def tenant_stats(rid, days=30):
    """Scan and rating numbers for one hotel's own menu (last N days)."""
    since = now_local() - timedelta(days=days)
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT COUNT(*) AS c, COUNT(DISTINCT visitor_id) AS u, SUM(CASE WHEN is_new = 0 THEN 1 ELSE 0 END) AS back "
                    "FROM tenant_scans WHERE restaurant_id = %s AND scanned_at >= %s", (rid, since))
        k = cur.fetchone() or {}
        scans = int(k.get("c") or 0)
        cur.execute("SELECT HOUR(scanned_at) AS h, COUNT(*) AS c FROM tenant_scans "
                    "WHERE restaurant_id = %s AND scanned_at >= %s GROUP BY HOUR(scanned_at) ORDER BY c DESC LIMIT 1",
                    (rid, since))
        pk = cur.fetchone()
        cur.execute("SELECT COUNT(*) AS c, AVG(stars) AS a FROM tenant_ratings "
                    "WHERE restaurant_id = %s AND rated_at >= %s", (rid, since))
        r = cur.fetchone() or {}
    finally:
        cur.close()
    return {"scans": scans, "phones": int(k.get("u") or 0),
            "returning": round(100 * int(k.get("back") or 0) / scans) if scans else 0,
            "peak": ("%02d:00" % pk["h"]) if pk else "-",
            "reviews": int(r.get("c") or 0), "rating": round(float(r.get("a") or 0), 1)}


@app.route("/debasa-admin/growth/google/<int:rid>", methods=["POST"])
@debasa_admin_required
def save_tenant_google(rid):
    url = request.form.get("url", "").strip()[:500]
    if url and not url.startswith("https://"):
        flash("The Google review link must start with https://", "error")
        return redirect(url_for("debasa_growth"))
    conn = get_pool_conn()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE restaurants SET google_review_url = %s WHERE id = %s AND id > 1", (url, rid))
        conn.commit()
        cur.close()
        invalidate_caches()
        flash("Hotel Google link saved." if url else "Hotel Google link removed.", "success")
    except Exception:
        conn.rollback()
        app.logger.exception("SAVE TENANT GOOGLE FAILED")
        flash("Could not save the link.", "error")
    finally:
        conn.close()
    return redirect(url_for("debasa_growth"))


@app.route("/debasa-admin/growth/google", methods=["POST"])
@debasa_admin_required
def save_google_review():
    url = request.form.get("url", "").strip()[:500]
    if url and not url.startswith("https://"):
        flash("The Google review link must start with https://", "error")
        return redirect(url_for("debasa_growth"))
    conn = get_pool_conn()
    try:
        cur = conn.cursor()
        cur.execute("UPDATE debasa_qr_settings SET google_review_url = %s WHERE id = 1", (url,))
        conn.commit()
        cur.close()
        _GREVIEW_CACHE["t"] = 0.0
        invalidate_caches()
        flash("Google review link saved." if url else "Google review link removed.", "success")
    except Exception:
        conn.rollback()
        app.logger.exception("SAVE GOOGLE LINK FAILED")
        flash("Could not save the link.", "error")
    finally:
        conn.close()
    return redirect(url_for("debasa_growth"))



_GX_HEAD = r"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><meta name="theme-color" content="#efece3">
{% include '_admin_theme.html' %}
<style>
:root{--bg:#e8e4da;--line:rgba(60,50,30,.12);--hi:rgba(60,50,30,.22);--tx:#1b1a17;--t2:#4a4740;--mu:#8b867a;--c1:#ff6b3d;--c2:#3d6bff;--c3:#23925f;--t:#ff6b3d;--ok:#23925f;--amber:#c98200;--red:#d1405a;--s:Geist,Inter,system-ui,sans-serif;--f:Geist,Inter,system-ui,sans-serif;--m:"Geist Mono",ui-monospace,monospace;--ease:cubic-bezier(.2,.8,.2,1)}
*{box-sizing:border-box;margin:0;padding:0}
body{color:var(--tx);font:400 15px/1.5 var(--f);min-height:100vh;-webkit-font-smoothing:antialiased;overflow-x:hidden}
a{color:inherit;text-decoration:none}button,input,select,textarea{font:inherit;color:inherit}
.w{position:relative;z-index:1;max-width:980px;margin:0 auto;padding:26px 18px 90px}
.ax-main .w{margin:0;padding:0 0 20px;max-width:1000px}
.top{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:22px}
.brand{font:600 22px var(--f);letter-spacing:-.5px;margin-right:auto}
.pill{display:inline-flex;align-items:center;gap:8px;height:36px;padding:0 16px;border-radius:99px;border:1px solid var(--ax-line2);background:linear-gradient(180deg,#fff,#ece8de);box-shadow:var(--ax-raise-sm);font-weight:600;font-size:13px;transition:.2s var(--ease)}
.pill:hover{transform:translateY(-1px)}
h1{font:600 clamp(26px,4vw,34px)/1.1 var(--f);letter-spacing:-.8px;margin:6px 0 6px}
h1 i{font-style:normal;color:var(--ax-accent)}
h2{font:600 17px var(--f);margin:34px 0 12px;display:flex;align-items:center;gap:12px;letter-spacing:-.2px}
h2::after{content:"";flex:1;height:1px;background:var(--line)}
.sub{color:var(--mu);max-width:600px}
.card{background:linear-gradient(180deg,var(--ax-card),var(--ax-card2));border:1px solid var(--line);border-radius:22px;padding:18px 20px;margin:12px 0;box-shadow:var(--ax-raise)}
.row{display:flex;gap:14px;align-items:center;flex-wrap:wrap}
.nm{font:600 18px/1.2 var(--f);letter-spacing:-.3px}
.mono{font:500 11px var(--m);letter-spacing:.8px;text-transform:uppercase;color:var(--mu)}
.chip{padding:0 11px;height:24px;display:inline-flex;align-items:center;border-radius:99px;font:600 11px var(--f);border:1px solid;color:var(--st,var(--tx));border-color:color-mix(in srgb,var(--st,#888) 35%,transparent);background:color-mix(in srgb,var(--st,#888) 13%,#fff)}
.active{--st:var(--ok)}.expiring_soon{--st:var(--amber)}.grace_period{--st:#d85a2a}.expired{--st:var(--red)}.pending{--st:#7b6fd0}
.btn{display:inline-flex;align-items:center;justify-content:center;gap:7px;height:38px;padding:0 18px;border-radius:99px;border:1px solid var(--ax-line2);background:linear-gradient(180deg,#fff,#ece8de);box-shadow:var(--ax-raise-sm);font-weight:600;font-size:13px;cursor:pointer;transition:.2s var(--ease);white-space:nowrap;color:var(--ax-ink)}
.btn:hover{transform:translateY(-1px)}.btn:active{transform:translateY(1px)}
.btn.pri{color:#fff;border-color:#98501f;background:linear-gradient(180deg,#d98250,#b5622f);box-shadow:0 1px 0 rgba(255,255,255,.2) inset,0 8px 16px -8px rgba(0,0,0,.6)}
.btn.wa{color:#fff;border-color:#157049;background:linear-gradient(180deg,#34b27c,#1c8458);box-shadow:0 1px 0 rgba(255,255,255,.3) inset,0 8px 16px -8px rgba(28,132,88,.6)}
.btn.bad{color:var(--red)}
.btn.ok{color:#fff;border-color:#157049;background:linear-gradient(180deg,#34b27c,#1c8458)}
input,select,textarea{background:#fbfaf6;border:1px solid var(--ax-line2);border-radius:99px;height:40px;padding:0 16px;outline:0;box-shadow:var(--ax-well);transition:.2s}
textarea{height:auto;padding:12px 16px;border-radius:18px}
input:focus,select:focus,textarea:focus{border-color:var(--ax-blue);box-shadow:var(--ax-well),0 0 0 3px rgba(61,107,255,.18)}
form.inl{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.pay{margin-top:14px;padding-top:14px;border-top:1px dashed var(--ax-line2)}
.toast{padding:12px 18px;border-radius:14px;margin:8px 0;border:1px solid var(--ax-line2);background:#fff;box-shadow:var(--ax-raise-sm)}
.toast.success{border-left:4px solid var(--ok)}.toast.error{border-left:4px solid var(--red)}
.empty{color:var(--mu);padding:14px 4px}
.tab{color:var(--mu);font-size:13px}
.gk{display:grid;grid-template-columns:repeat(4,1fr);gap:14px;margin:14px 0}.gk .card{margin:0}.gkn{font:500 30px var(--s);margin:6px 0 2px;letter-spacing:-.5px}.gkd{background:linear-gradient(160deg,#3a2e25,#211a15)!important;color:#f6eee1}.gkd .mono,.gkd .tab{color:#bfae9a}.gb{display:flex;align-items:flex-end;gap:12px;height:140px}.gb>div{flex:1;display:flex;flex-direction:column;align-items:center;justify-content:flex-end;gap:4px;height:100%}.gb i{display:block;width:70%;border-radius:8px 8px 3px 3px;background:linear-gradient(180deg,#e89a6c,#b5622f)}
@media(max-width:820px){.gk{grid-template-columns:1fr 1fr}}
@media(max-width:620px){.card{padding:16px}}
</style></head><body class="ax"><div class="w">"""

_GROWTH_PAGE = _GX_HEAD.replace('<body class="ax"><div class="w">', '<body class="ax"><div class="ax-app">{% set active=\'growth\' %}{% include \'_admin_rail.html\' %}<main class="ax-main"><div class="w">') + r"""

{% with msgs = get_flashed_messages(with_categories=true) %}{% for cat, m in msgs %}<div class="toast {{ cat }}">{{ m }}</div>{% endfor %}{% endwith %}
<h1>Growth <i>desk</i></h1>
<p class="sub">Renewals, payments, new hotels and reviews.</p>
{% if error %}<div class="toast error">Could not load. Check the database connection.</div>{% endif %}

<div class="gk">
  <div class="card gkd"><div class="mono">Collected this month</div><div class="gkn">KSh {{ '{:,.0f}'.format(inc_month) }}</div><div class="tab">All time KSh {{ '{:,.0f}'.format(inc_total) }}</div></div>
  <div class="card"><div class="mono">Monthly income expected</div><div class="gkn">KSh {{ '{:,.0f}'.format(mrr) }}</div><div class="tab">From live hotels</div></div>
  <div class="card"><div class="mono">Late or expired</div><div class="gkn" style="color:var(--red)">{{ late_n }}</div><div class="tab">KSh {{ '{:,.0f}'.format(late_amt) }} waiting</div></div>
  <div class="card"><div class="mono">New requests</div><div class="gkn">{{ signups|length }}</div><div class="tab"><a href="#req" style="color:var(--ax-blue);font-weight:600">Open</a></div></div>
</div>
{% if bars %}{% set mx = namespace(v=1) %}{% for b in bars %}{% if b.amount > mx.v %}{% set mx.v = b.amount %}{% endif %}{% endfor %}
<div class="card"><div class="row" style="margin-bottom:10px"><b>Income, last 6 months</b><a class="btn" style="margin-left:auto" href="/debasa-admin/payments.csv">Download payments (CSV)</a></div>
<div class="gb">{% for b in bars %}<div><span class="mono">{{ '{:,.0f}'.format(b.amount) }}</span><i style="height:{{ [ (b.amount / mx.v * 90) | round | int, 4 ] | max }}px"></i><span class="mono">{{ b.label }}</span></div>{% endfor %}</div></div>{% endif %}

<h2>Record a payment</h2>
<div class="card">
  <p class="tab" style="margin-bottom:10px">Use this for any payment: new M-Pesa, cash, or a <b>past payment</b> (for example last month). Tick "Past payment" if the hotel already paid and the expiry date is already right.</p>
  <form class="inl" id="qp" method="POST" action="">
    <input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <select id="qpS" required style="flex:1 1 200px"><option value="">Choose hotel</option>{% for x in allsubs %}<option value="{{ x.id }}" data-fee="{{ x.monthly_fee|int }}">{{ x.customer_name }}</option>{% endfor %}</select>
    <select name="method"><option value="mpesa">M-Pesa</option><option value="cash">Cash</option><option value="bank">Bank</option></select>
    <input name="code" placeholder="M-Pesa code (optional for cash)" maxlength="20" style="flex:1 1 200px;text-transform:uppercase">
    <input name="amount" id="qpA" placeholder="Amount" inputmode="numeric" style="width:120px">
    <input name="pay_date" type="date" value="{{ today }}" max="{{ today }}" title="Payment date">
    <select name="months"><option value="1">1 month</option><option value="3">3 months</option><option value="6">6 months</option><option value="12">12 months</option></select>
    <label style="display:flex;gap:7px;align-items:center;font-weight:600;font-size:13px"><input type="checkbox" name="record_only" value="1" style="width:18px;height:18px;accent-color:#b5622f"> Past payment (don't change expiry)</label>
    <button class="btn pri" type="submit">Record payment</button>
  </form>
</div>
<script>(function(){var f=document.getElementById('qp'),s=document.getElementById('qpS'),a=document.getElementById('qpA');s.addEventListener('change',function(){if(!s.value)return;f.action='/debasa-admin/subscriptions/'+s.value+'/pay';var o=s.options[s.selectedIndex];if(!a.value)a.placeholder='Amount (default KSh '+o.dataset.fee+')'});f.addEventListener('submit',function(e){if(!s.value){e.preventDefault();s.focus()}})})();</script>

<h2>Renewals</h2>
<div class="row" style="margin-bottom:8px" id="rf"><button type="button" class="btn pri" data-f="all">All</button><button type="button" class="btn" data-f="expired">Expired</button><button type="button" class="btn" data-f="grace_period">Grace</button><button type="button" class="btn" data-f="expiring_soon">Due soon</button><button type="button" class="btn" data-f="active">Active</button></div>
<script>(function(){var bar=document.getElementById('rf');bar.addEventListener('click',function(e){var b=e.target.closest('button');if(!b)return;[].forEach.call(bar.children,function(x){x.classList.remove('pri')});b.classList.add('pri');var f=b.dataset.f;document.querySelectorAll('.card[data-k]').forEach(function(c){c.style.display=(f==='all'||c.dataset.k===f)?'':'none'})})})();</script>
<div class="row" style="margin-bottom:6px"><span class="mono">{{ 'All accounts' if show_all else 'Due within 10 days, or already late' }}</span>
  <a class="pill" href="?all={{ '0' if show_all else '1' }}">{{ 'Show only due' if show_all else 'Show all' }}</a></div>
{% for r in rows %}
<div class="card {{ r.key }}" data-k="{{ r.key }}">
  <div class="row"><div><div class="nm">{{ r.customer_name }}</div>
    <div class="mono">KSh {{ '{:,.0f}'.format(r.monthly_fee) }} · {{ r.expiry_date.strftime('%d %b %Y') }} · {% if r.days < 0 %}{{ -r.days }} day(s) late{% else %}{{ r.days }} day(s) left{% endif %}</div></div>
    <span class="chip" style="margin-left:auto">{{ r.label }}</span></div>
  <div class="row" style="margin-top:14px">
    <form class="inl" method="POST" action="/debasa-admin/subscriptions/{{ r.id }}/phone"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
      <input name="phone" value="{{ r.phone_clean }}" placeholder="Owner phone 07…" inputmode="tel" style="width:170px"><button class="btn" type="submit">Save</button></form>
    {% if r.wa %}<a class="btn wa" href="{{ r.wa }}" target="_blank" rel="noopener">💬 Send reminder</a>{% else %}<span class="mono">Add a phone to send a reminder</span>{% endif %}
    <a class="btn" href="/debasa-admin/subscriptions/{{ r.id }}/owner-link" target="_blank" rel="noopener">🔗 Owner link</a>
  </div>
  <form class="inl pay" method="POST" action="/debasa-admin/subscriptions/{{ r.id }}/pay"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <input name="code" placeholder="M-Pesa code e.g. SLK4X9ABCD" required maxlength="20" style="flex:1 1 210px;text-transform:uppercase">
    <select name="months"><option value="1">1 month</option><option value="3">3 months</option><option value="6">6 months</option><option value="12">12 months</option></select>
    <input name="amount" placeholder="Amount (optional)" inputmode="numeric" style="width:150px">
    <button class="btn pri" type="submit" onclick="return confirm('Record this payment and renew {{ r.customer_name|e }}?')">✓ Record payment</button>
  </form>
</div>
{% else %}<div class="empty">Nobody is due. 🎉</div>{% endfor %}

<h2 id="req">New hotel requests</h2>
<p class="sub" style="margin-bottom:8px">Hotels fill the form at <b>{{ signup_url }}</b>. Share that link on WhatsApp or print it.</p>
{% for s in signups %}
<div class="card"><div class="row"><div><div class="nm">{{ s.hotel_name }}</div>
  <div class="mono">{{ s.owner_name }} · {{ s.phone }}{% if s.city %} · {{ s.city }}{% endif %}</div>
  {% if s.note %}<div class="tab" style="margin-top:6px">“{{ s.note }}”</div>{% endif %}</div>
  <div class="row" style="margin-left:auto">
    <a class="btn wa" href="https://wa.me/{{ s.phone }}" target="_blank" rel="noopener">💬 Chat</a>
    <form method="POST" action="/debasa-admin/signups/{{ s.id }}/approve"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}"><button class="btn ok" type="submit">✓ Approve</button></form>
    <form method="POST" action="/debasa-admin/signups/{{ s.id }}/reject" onsubmit="return confirm('Reject this request?')"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}"><button class="btn bad" type="submit">✕</button></form>
  </div></div></div>
{% else %}<div class="empty">No new requests.</div>{% endfor %}

<h2>Google reviews</h2>
<div class="card"><p class="tab" style="margin-bottom:10px">Guests who rate 4 or 5 stars on the main menu are invited to leave a Google review. Paste the hotel's Google review link (it starts with https://).</p>
  <form class="inl" method="POST" action="/debasa-admin/growth/google"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <input name="url" value="{{ greview }}" placeholder="https://g.page/r/…/review" style="flex:1 1 320px"><button class="btn pri" type="submit">Save</button></form></div>

<h2>Hotel menus</h2>
<p class="sub" style="margin-bottom:8px">Each hotel has its own link. Make the table QR from <b>link?table=5</b> (change 5 to the table number), so scans are counted per table.</p>
{% for h in hotels %}
<div class="card"><div class="row"><div><div class="nm">{{ h.name }}</div>
  <div class="mono">{{ base }}/r/{{ h.slug }}{% if not h.enabled %} · off{% endif %}</div></div>
  <a class="btn" style="margin-left:auto" href="/r/{{ h.slug }}" target="_blank" rel="noopener">Open menu</a></div>
  {% if h.st %}<div class="mono" style="margin-top:10px">Last 30 days · {{ h.st.scans }} scans · {{ h.st.phones }} phones · {{ h.st.returning }}% came back · busiest {{ h.st.peak }}{% if h.st.reviews %} · {{ h.st.rating }}/5 from {{ h.st.reviews }} ratings{% endif %}</div>{% endif %}
  <form class="inl pay" method="POST" action="/debasa-admin/growth/google/{{ h.id }}"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
    <input name="url" value="{{ h.google_review_url }}" placeholder="This hotel's Google review link (https://…)" style="flex:1 1 280px"><button class="btn pri" type="submit">Save</button></form>
</div>
{% else %}<div class="empty">No hotels added yet.</div>{% endfor %}

<h2>Income</h2>
<div class="row" style="gap:12px">
  <div class="card" style="flex:1 1 200px"><div class="mono">This month</div><div class="nm" style="font-size:38px">KSh {{ '{:,.0f}'.format(inc_month) }}</div></div>
  <div class="card" style="flex:1 1 200px"><div class="mono">All time</div><div class="nm" style="font-size:38px">KSh {{ '{:,.0f}'.format(inc_total) }}</div></div>
</div>
{% for i in income %}<div class="card" style="padding:12px 18px"><div class="row"><b>{{ i.customer_name }}</b>
  <span class="mono">{{ i.n }} payment(s){% if i.last_paid %} · last {{ i.last_paid.strftime('%d %b %Y') }}{% endif %}</span>
  <span style="margin-left:auto;text-align:right"><b>KSh {{ '{:,.0f}'.format(i.total) }}</b><div class="mono">this month {{ '{:,.0f}'.format(i.this_month) }}</div></span></div></div>
{% else %}<div class="empty">No hotels yet.</div>{% endfor %}

<h2>Recent payments</h2>
{% for p in payments %}<div class="card" style="padding:12px 18px"><div class="row"><b>{{ p.customer_name }}</b><span class="mono">{{ p.payment_reference }} · {{ p.payment_date.strftime('%d %b %Y') }}{% if p.notes %} · {{ p.notes }}{% endif %}</span>
  <b style="margin-left:auto">KSh {{ '{:,.0f}'.format(p.amount) }}</b>
  <a class="btn" style="height:30px;padding:0 12px" href="/debasa-admin/payments/{{ p.id }}/receipt" target="_blank">Receipt</a>
  <form method="POST" action="/debasa-admin/payments/{{ p.id }}/delete" onsubmit="return confirm('Remove this payment record? The expiry date will not change.')" style="margin:0"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}"><button class="btn bad" style="height:30px;padding:0 12px" type="submit">Remove</button></form></div></div>
{% else %}<div class="empty">No payments recorded yet.</div>{% endfor %}
</div></main></div></body></html>"""

_OWNER_PAGE = _GX_HEAD.replace("<head>", '<head><meta name="robots" content="noindex,nofollow"><title>Your DEBASA QR account</title>') + r"""
<div class="top"><span class="brand">DEBASA</span><span class="mono">Owner view</span></div>
<h1>{{ s.customer_name }}</h1>
<div class="row"><span class="chip {{ key }}">{{ label }}</span>
  <span class="mono">{% if days < 0 %}{{ -days }} day(s) overdue{% else %}{{ days }} day(s) left{% endif %} · until {{ s.expiry_date.strftime('%d %b %Y') }}</span></div>

{% if key in ('expiring_soon','grace_period','expired','pending') %}
<div class="card" style="margin-top:22px;border-color:color-mix(in srgb,var(--amber) 50%,transparent)">
  <div class="nm">Renew your menu</div>
  <p class="sub" style="margin-top:6px">Monthly fee: <b>KSh {{ fee_t }}</b>. {{ pay_text }}</p>
  <a class="btn wa" style="margin-top:12px" href="https://wa.me/{{ contact | replace('+','') }}" target="_blank" rel="noopener">💬 Message DEBASA</a>
</div>{% endif %}

{% if stats %}
<h2>Last 30 days</h2>
<div class="row" style="gap:12px">
  <div class="card" style="flex:1 1 150px"><div class="mono">Menu scans</div><div class="nm" style="font-size:40px">{{ stats.scans }}</div></div>
  <div class="card" style="flex:1 1 150px"><div class="mono">Different phones</div><div class="nm" style="font-size:40px">{{ stats.phones }}</div></div>
  <div class="card" style="flex:1 1 150px"><div class="mono">Came back</div><div class="nm" style="font-size:40px">{{ stats.returning }}%</div></div>
  <div class="card" style="flex:1 1 150px"><div class="mono">Busiest hour</div><div class="nm" style="font-size:40px">{{ stats.peak }}</div></div>
  {% if stats.reviews %}<div class="card" style="flex:1 1 150px"><div class="mono">Rating</div><div class="nm" style="font-size:40px">{{ stats.rating }}<span style="font-size:20px;color:var(--mu)"> / 5</span></div><div class="mono">{{ stats.reviews }} reviews</div></div>{% endif %}
</div>{% endif %}

<h2>Payments</h2>
{% for p in pays %}<div class="card" style="padding:12px 18px"><div class="row"><span class="mono">{{ p.payment_date.strftime('%d %b %Y') }} · {{ p.payment_reference }}</span><b style="margin-left:auto">KSh {{ '{:,.0f}'.format(p.amount) }}</b></div></div>
{% else %}<div class="empty">No payments yet.</div>{% endfor %}
<p class="mono" style="margin-top:40px">Questions? {{ contact }}</p>
</div></body></html>"""

_SIGNUP_PAGE = _GX_HEAD.replace("<head>", '<head><title>Get your QR menu | DEBASA</title><meta name="description" content="Put your restaurant menu on a QR code. Photos, prices, live availability and analytics for hotels and restaurants in Kenya.">') + r"""
<div class="top"><span class="brand">DEBASA</span><span class="mono">QR menus</span></div>
{% if sent %}
<h1>Thank <i>you</i></h1><p class="sub">We got your request and will contact you on WhatsApp or by phone very soon.</p>
{% else %}
<h1>Your menu,<br><i>on a QR code</i></h1>
<p class="sub">Photos, prices, live availability and scan reports for your guests and your team. Tell us about your place and we will set it up.</p>
{% if error %}<div class="toast error" style="margin-top:16px">{{ error }}</div>{% endif %}
<form method="POST" class="card" style="margin-top:22px;display:grid;gap:12px"><input type="hidden" name="csrf_token" value="{{ csrf_token() }}">
  <input name="hotel_name" placeholder="Hotel or restaurant name" required maxlength="60">
  <input name="owner_name" placeholder="Your name" required maxlength="60">
  <input name="phone" placeholder="Phone / WhatsApp, e.g. 0712345678" required inputmode="tel" maxlength="20">
  <input name="city" placeholder="Town or city" maxlength="60">
  <textarea name="note" rows="3" maxlength="300" placeholder="Anything we should know? (optional)"></textarea>
  <input name="website" tabindex="-1" autocomplete="off" style="position:absolute;left:-9999px" aria-hidden="true">
  <button class="btn pri" type="submit" style="padding:14px">Request my QR menu</button>
</form>
<p class="mono" style="margin-top:18px">Or call / WhatsApp {{ contact }}</p>
{% endif %}
</div></body></html>"""



@app.route("/debasa-admin/menu-control", methods=["POST"])
@debasa_admin_required
def toggle_debasa_menu():
    database = get_db()
    cursor = database.cursor()

    try:
        SETTINGS_CACHE["data"] = None
        eff = get_menu_settings()
        if not eff:
            return "Restaurant settings not found.", 404

        if eff["menu_enabled"]:
            # switch OFF by hand
            cursor.execute("UPDATE debasa_qr_settings SET menu_enabled = 0, menu_override = 0 WHERE id = 1")
        else:
            # switch ON by hand; if the subscription has run out, this keeps it on anyway
            # until the next renewal
            override = 0 if eff.get("sub_allowed", True) else 1
            cursor.execute("UPDATE debasa_qr_settings SET menu_enabled = 1, menu_override = %s WHERE id = 1",
                           (override,))

        database.commit()
        invalidate_caches()

    except Exception:
        database.rollback()
        app.logger.exception("Menu control update failed")
        return "Unable to update menu status.", 500

    finally:
        cursor.close()

    return redirect(url_for("debasa_subscription"))


@app.route(
    "/debasa-admin/subscriptions/<int:subscription_id>/activate",
    methods=["POST"]
)
@debasa_admin_required
def activate_debasa_subscription(subscription_id):
    database = get_db()
    cursor = database.cursor()

    try:
        # Activate only a subscription that is currently pending.
        cursor.execute(
            """
            UPDATE debasa_subscription
            SET status = 'active'
            WHERE id = %s
              AND status = 'pending'
            """,
            (subscription_id,)
        )

        if cursor.rowcount == 0:
            database.rollback()
            return (
                "Subscription not found or is not pending. "
                "Refresh the dashboard and try again."
            ), 400

        try:
            cursor.execute("SELECT monthly_fee, start_date, expiry_date FROM debasa_subscription WHERE id = %s", (subscription_id,))
            r = cursor.fetchone()
            if r:
                months = max(1, round((r[2] - r[1]).days / 30.0))
                record_payment(cursor, subscription_id, r[0] * months, "Activated (%d month%s)" % (months, "" if months == 1 else "s"))
        except Exception:
            app.logger.exception("ACTIVATE PAYMENT LOOKUP FAILED")

        cursor.execute("UPDATE debasa_qr_settings SET menu_override = 0 WHERE id = 1")
        database.commit()
        invalidate_caches()

    except Exception:
        database.rollback()
        app.logger.exception("Subscription activation failed")
        return "Unable to activate the subscription.", 500

    finally:
        cursor.close()

    return redirect(url_for("debasa_subscription"))


@app.route(
    "/debasa-admin/subscriptions/<int:subscription_id>/renew",
    methods=["GET", "POST"]
)
@debasa_admin_required
def renew_debasa_subscription(subscription_id):
    cursor = None

    try:
        database = get_db()
        cursor = database.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT id, customer_name, expiry_date
            FROM debasa_subscription
            WHERE id = %s
            """,
            (subscription_id,)
        )

        subscription = cursor.fetchone()

        if subscription is None:
            return "Subscription not found.", 404

        error = None

        if request.method == "POST":
            try:
                months = int(request.form.get("months", ""))

                if months not in (1, 3, 6, 12):
                    raise ValueError

            except (ValueError, TypeError):
                error = "Please select a valid renewal period."

            if error is None:
                current_expiry = subscription["expiry_date"]
                today = date.today()

                # Preserve any remaining subscription time.
                renewal_start = max(today, current_expiry)

                month_index = renewal_start.month - 1 + months
                new_year = renewal_start.year + month_index // 12
                new_month = month_index % 12 + 1

                last_day = calendar.monthrange(new_year, new_month)[1]
                new_day = min(renewal_start.day, last_day)

                new_expiry = date(new_year, new_month, new_day)

                cursor.execute(
                    """
                    UPDATE debasa_subscription
                    SET expiry_date = %s
                    WHERE id = %s
                    """,
                    (new_expiry, subscription_id)
                )

                try:
                    cursor.execute("SELECT monthly_fee FROM debasa_subscription WHERE id = %s", (subscription_id,))
                    fr = cursor.fetchone()
                    if fr:
                        record_payment(cursor, subscription_id, fr["monthly_fee"] * months, "Renewed %d month%s" % (months, "" if months == 1 else "s"))
                except Exception:
                    app.logger.exception("RENEW PAYMENT LOOKUP FAILED")

                cursor.execute("UPDATE debasa_qr_settings SET menu_override = 0 WHERE id = 1")
                database.commit()
                invalidate_caches()

                return redirect(url_for("debasa_subscription"))

        return render_template(
            "subscription_renew.html",
            subscription=subscription,
            error=error
        )

    except Exception:
        if 'database' in locals():
            database.rollback()

        app.logger.exception("DEBASA SUBSCRIPTION RENEWAL ERROR")

        return (
            "Unable to process the renewal. Check the server logs for details."
        ), 500

    finally:
        if cursor:
            cursor.close()


@app.route("/debasa-admin/subscriptions/new", methods=["GET", "POST"])
@debasa_admin_required
def create_debasa_subscription():
    error = None

    if request.method == "POST":
        customer_name = request.form.get("customer_name", "").strip()
        start_date_text = request.form.get("start_date", "").strip()
        expiry_date_text = request.form.get("expiry_date", "").strip()

        try:
            monthly_fee = Decimal(request.form.get("monthly_fee", ""))
            grace_days = int(request.form.get("grace_days", "7"))

            start_date = date.fromisoformat(start_date_text)
            expiry_date = date.fromisoformat(expiry_date_text)

            if not customer_name:
                raise ValueError("Enter a hotel or restaurant name.")

            if not monthly_fee.is_finite() or monthly_fee <= 0:
                raise ValueError("Monthly fee must be greater than zero.")

            if monthly_fee > Decimal("99999999.99"):
                raise ValueError("Monthly fee is too high.")

            if not 0 <= grace_days <= 90:
                raise ValueError("Grace period must be between 0 and 90 days.")

            if expiry_date <= start_date:
                raise ValueError("Expiry date must be after start date.")

            database = get_db()
            cursor = database.cursor()

            try:
                cursor.execute(
                    """
                    INSERT INTO debasa_subscription
                    (
                        customer_name,
                        monthly_fee,
                        start_date,
                        expiry_date,
                        grace_days,
                        status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        customer_name,
                        monthly_fee,
                        start_date,
                        expiry_date,
                        grace_days,
                        "pending"
                    )
                )

                database.commit()
                invalidate_caches()

            except Exception:
                database.rollback()
                raise

            finally:
                cursor.close()

            return redirect(url_for("debasa_subscription"))

        except (ValueError, InvalidOperation):
            error = (
                "Please check the hotel name, monthly fee, dates, "
                "and grace period. The expiry date must be after "
                "the start date."
            )

        except Exception:
            app.logger.exception("DEBASA SUBSCRIPTION CREATE ERROR")
            error = (
                "Unable to save the subscription. Check the database "
                "connection and confirm the subscription tables exist."
            )

    return render_template("subscription_form.html", error=error)


@app.route(
    "/debasa-admin/subscriptions/<int:subscription_id>/edit",
    methods=["GET", "POST"]
)
@debasa_admin_required
def edit_debasa_subscription(subscription_id):
    cursor = None
    error = None

    try:
        database = get_db()
        cursor = database.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT id, customer_name, monthly_fee, start_date,
                   expiry_date, grace_days
            FROM debasa_subscription
            WHERE id = %s
            """,
            (subscription_id,)
        )
        subscription = cursor.fetchone()

        if not subscription:
            return "Subscription not found.", 404

        if request.method == "POST":
            customer_name = request.form.get("customer_name", "").strip()

            try:
                monthly_fee = Decimal(request.form.get("monthly_fee", ""))
                grace_days = int(request.form.get("grace_days", "7"))
                start_date = date.fromisoformat(request.form.get("start_date", ""))
                expiry_date = date.fromisoformat(request.form.get("expiry_date", ""))

                if not customer_name:
                    raise ValueError("Enter a hotel or restaurant name.")

                if not monthly_fee.is_finite() or monthly_fee <= 0:
                    raise ValueError("Monthly fee must be greater than zero.")

                if monthly_fee > Decimal("99999999.99"):
                    raise ValueError("Monthly fee is too high.")

                if not 0 <= grace_days <= 90:
                    raise ValueError("Grace period must be between 0 and 90 days.")

                if expiry_date <= start_date:
                    raise ValueError("Expiry date must be after start date.")

            except (ValueError, InvalidOperation):
                error = (
                    "Check the hotel name, monthly fee, dates, "
                    "and grace period. Expiry must be after start."
                )

            if not error:
                cursor.execute(
                    """
                    UPDATE debasa_subscription
                    SET customer_name = %s,
                        monthly_fee = %s,
                        start_date = %s,
                        expiry_date = %s,
                        grace_days = %s
                    WHERE id = %s
                    """,
                    (
                        customer_name,
                        monthly_fee,
                        start_date,
                        expiry_date,
                        grace_days,
                        subscription_id
                    )
                )

                cursor.execute("UPDATE debasa_qr_settings SET menu_override = 0 WHERE id = 1")
                database.commit()
                invalidate_caches()
                return redirect(url_for("debasa_subscription"))

        return render_template(
            "subscription_edit.html",
            subscription=subscription,
            error=error
        )

    except Exception:
        if 'database' in locals():
            database.rollback()

        app.logger.exception("DEBASA SUBSCRIPTION EDIT ERROR")
        return (
            "Unable to process the subscription. Check the server logs for details."
        ), 500

    finally:
        if cursor:
            cursor.close()


@app.route(
    "/debasa-admin/subscriptions/<int:subscription_id>/delete",
    methods=["POST"]
)
@debasa_admin_required
def delete_debasa_subscription(subscription_id):
    database = get_db()
    cursor = database.cursor()

    try:
        cursor.execute(
            "SELECT id FROM debasa_subscription WHERE id = %s",
            (subscription_id,)
        )

        if cursor.fetchone() is None:
            return "Subscription not found.", 404

        cursor.execute(
            "DELETE FROM debasa_subscription WHERE id = %s",
            (subscription_id,)
        )

        database.commit()
        invalidate_caches()

    except Exception:
        database.rollback()
        app.logger.exception("Subscription deletion failed")
        return "Unable to delete this subscription. It has payment records, so it is kept for your accounts.", 500

    finally:
        cursor.close()

    return redirect(url_for("debasa_subscription"))


def _tbl_sql(alias, col):
    """SQL for table_no that fills in a missing table from the same phone's last scan
    (within 12 hours before it), so a rating or AR/AI use from a scanned table never says 'No table'."""
    return ("COALESCE(NULLIF({a}.table_no, ''), (SELECT s.table_no FROM menu_scans s "
            "WHERE s.visitor_id = {a}.visitor_id AND s.table_no IS NOT NULL AND s.table_no <> '' "
            "AND s.scanned_at <= {a}.{c} AND s.scanned_at >= DATE_SUB({a}.{c}, INTERVAL 12 HOUR) "
            "ORDER BY s.scanned_at DESC LIMIT 1)) AS table_no").format(a=alias, c=col)


def _last_table(cur, vid, when):
    """The table this phone last scanned in the 12 hours before `when` (or None)."""
    try:
        flush_scans()
        cur.execute("SELECT table_no FROM menu_scans WHERE visitor_id = %s AND table_no IS NOT NULL "
                    "AND table_no <> '' AND scanned_at <= %s AND scanned_at >= %s "
                    "ORDER BY scanned_at DESC LIMIT 1", (vid, when, when - timedelta(hours=12)))
        row = cur.fetchone()
        return row[0] if row else None
    except Exception:
        return None


ANALYTICS_RANGES = {
    "today": "Today", "yesterday": "Yesterday", "7": "Last 7 days",
    "30": "Last 30 days", "90": "Last 90 days", "month": "This month", "all": "All time",
    "custom": "Custom dates",
}


def analytics_data(range_key="30", table_f=None, guest_f=None, date_from=None, date_to=None):
    """Everything the analytics page shows, computed from the menu_scans table."""
    if range_key not in ANALYTICS_RANGES:
        range_key = "30"
    cust_from = cust_to = None
    if range_key == "custom":
        try:
            cust_from = datetime.strptime(str(date_from or ""), "%Y-%m-%d")
            cust_to = datetime.strptime(str(date_to or ""), "%Y-%m-%d")
            if cust_to < cust_from:
                cust_from, cust_to = cust_to, cust_from
        except ValueError:
            range_key, cust_from, cust_to = "30", None, None
    flush_scans()                       # include scans still waiting in memory
    refresh_guest_numbers()

    now = now_local()
    d0 = datetime.combine(now.date(), datetime.min.time())
    yesterday0 = d0 - timedelta(days=1)
    week0 = d0 - timedelta(days=d0.weekday())          # this Monday
    month0 = d0.replace(day=1)
    year0 = d0.replace(month=1, day=1)
    last30 = d0 - timedelta(days=29)
    five_min = now - timedelta(minutes=5)
    one_hour = now - timedelta(hours=1)

    # the period used by the charts, the lists and the latest-scans table
    far_future = datetime(2100, 1, 1)
    if range_key == "today":
        r_from, r_to = d0, far_future
    elif range_key == "yesterday":
        r_from, r_to = yesterday0, d0
    elif range_key == "7":
        r_from, r_to = d0 - timedelta(days=6), far_future
    elif range_key == "month":
        r_from, r_to = month0, far_future
    elif range_key == "all":
        r_from, r_to = datetime(2000, 1, 1), far_future
    elif range_key == "90":
        r_from, r_to = d0 - timedelta(days=89), far_future
    elif range_key == "custom":
        r_from, r_to = cust_from, cust_to + timedelta(days=1)
    else:
        r_from, r_to = last30, far_future

    cur = get_db().cursor(dictionary=True)
    try:
        def one(sql, params=()):
            cur.execute(sql, params)
            return cur.fetchone() or {}

        def many(sql, params=()):
            cur.execute(sql, params)
            return cur.fetchall()

        def num(value):
            return int(value or 0)

        k = one(
            """
            SELECT COUNT(*) AS total,
                   COUNT(DISTINCT visitor_id) AS visitors,
                   SUM(scanned_at >= %s) AS today,
                   SUM(scanned_at >= %s AND scanned_at < %s) AS yesterday,
                   SUM(scanned_at >= %s) AS week,
                   SUM(scanned_at >= %s) AS month,
                   SUM(scanned_at >= %s) AS year,
                   SUM(scanned_at >= %s) AS last5,
                   SUM(scanned_at >= %s) AS last_hour,
                   SUM(is_new = 0) AS returning_scans,
                   SUM(scanned_at >= %s) AS last30
            FROM menu_scans
            """,
            (d0, yesterday0, d0, week0, month0, year0,
             five_min, one_hour, last30),
        )

        def uniq(since):
            r = one(
                "SELECT COUNT(DISTINCT visitor_id) AS c FROM menu_scans "
                "WHERE scanned_at >= %s", (since,)
            )
            return num(r.get("c"))

        total = num(k.get("total"))
        last30_total = num(k.get("last30"))

        # ---- trend series ------------------------------------------------
        def series(rows, keys, labels):
            by_key = {r["k"]: r for r in rows}
            return {
                "labels": labels,
                "scans": [num(by_key.get(x, {}).get("s")) for x in keys],
                "visitors": [num(by_key.get(x, {}).get("u")) for x in keys],
            }

        # the daily chart follows the chosen period (at most 120 days, ending today)
        if range_key in ("today", "yesterday"):
            chart_from, chart_to = last30, d0
        elif range_key == "all":
            chart_from, chart_to = d0 - timedelta(days=89), d0
        else:
            chart_from = max(r_from, d0 - timedelta(days=119))
            chart_to = min(r_to - timedelta(days=1), d0)
        if chart_to < chart_from:
            chart_from = chart_to
        n_days = (chart_to.date() - chart_from.date()).days + 1
        day_keys = [(chart_from + timedelta(days=i)).date() for i in range(n_days)]
        day_rows = many(
            """
            SELECT DATE(scanned_at) AS k, COUNT(*) AS s,
                   COUNT(DISTINCT visitor_id) AS u
            FROM menu_scans WHERE scanned_at >= %s AND scanned_at < %s
            GROUP BY DATE(scanned_at)
            """, (chart_from, chart_to + timedelta(days=1)))
        days = series(day_rows, day_keys, [d.strftime("%d %b") for d in day_keys])

        week_keys = [(week0 + timedelta(weeks=i - 11)).date() for i in range(12)]
        week_rows = many(
            """
            SELECT DATE_SUB(DATE(scanned_at),
                            INTERVAL WEEKDAY(scanned_at) DAY) AS k,
                   COUNT(*) AS s, COUNT(DISTINCT visitor_id) AS u
            FROM menu_scans WHERE scanned_at >= %s
            GROUP BY k
            """, (week0 - timedelta(weeks=11),))
        weeks = series(week_rows, week_keys, [d.strftime("%d %b") for d in week_keys])

        month_keys = []
        y, m = now.year, now.month
        for _ in range(12):
            month_keys.append(y * 100 + m)
            m -= 1
            if m == 0:
                y, m = y - 1, 12
        month_keys.reverse()
        first_month = date(month_keys[0] // 100, month_keys[0] % 100, 1)
        month_rows = many(
            """
            SELECT YEAR(scanned_at) * 100 + MONTH(scanned_at) AS k,
                   COUNT(*) AS s, COUNT(DISTINCT visitor_id) AS u
            FROM menu_scans WHERE scanned_at >= %s
            GROUP BY k
            """, (datetime.combine(first_month, datetime.min.time()),))
        months = series(
            month_rows, month_keys,
            [date(x // 100, x % 100, 1).strftime("%b %Y") for x in month_keys],
        )

        year_rows = many(
            """
            SELECT YEAR(scanned_at) AS k, COUNT(*) AS s,
                   COUNT(DISTINCT visitor_id) AS u
            FROM menu_scans GROUP BY YEAR(scanned_at)
            """)
        first_year = min([r["k"] for r in year_rows] + [now.year])
        year_keys = list(range(first_year, now.year + 1))
        years = series(year_rows, year_keys, [str(x) for x in year_keys])

        # ---- patterns (last 30 days) --------------------------------------
        hour_rows = {
            r["k"]: num(r["c"]) for r in many(
                "SELECT HOUR(scanned_at) AS k, COUNT(*) AS c FROM menu_scans "
                "WHERE scanned_at >= %s AND scanned_at < %s GROUP BY k", (r_from, r_to))
        }
        hours = [hour_rows.get(h, 0) for h in range(24)]

        wd_rows = {
            r["k"]: num(r["c"]) for r in many(
                "SELECT WEEKDAY(scanned_at) AS k, COUNT(*) AS c FROM menu_scans "
                "WHERE scanned_at >= %s AND scanned_at < %s GROUP BY k", (r_from, r_to))
        }
        weekdays = [wd_rows.get(i, 0) for i in range(7)]

        def breakdown(column):
            rows = many(
                f"SELECT COALESCE({column}, 'Unknown') AS k, COUNT(*) AS c "
                "FROM menu_scans WHERE scanned_at >= %s AND scanned_at < %s "
                "GROUP BY k ORDER BY c DESC LIMIT 8", (r_from, r_to))
            return {"labels": [r["k"] for r in rows],
                    "values": [num(r["c"]) for r in rows]}

        tables_rows = many(
            "SELECT table_no AS k, COUNT(*) AS c FROM menu_scans "
            "WHERE table_no IS NOT NULL AND scanned_at >= %s AND scanned_at < %s "
            "GROUP BY table_no ORDER BY c DESC LIMIT 15", (r_from, r_to))
        tables = {"labels": ["Table " + str(r["k"]) for r in tables_rows],
                  "values": [num(r["c"]) for r in tables_rows]}
        no_table = num(one(
            "SELECT COUNT(*) AS c FROM menu_scans "
            "WHERE table_no IS NULL AND scanned_at >= %s AND scanned_at < %s", (r_from, r_to)
        ).get("c"))

        best = one(
            "SELECT DATE(scanned_at) AS d, COUNT(*) AS c FROM menu_scans "
            "GROUP BY DATE(scanned_at) ORDER BY c DESC LIMIT 1")
        period = one(
            "SELECT COUNT(*) AS c, COUNT(DISTINCT visitor_id) AS u, SUM(is_new = 0) AS back, "
            "MIN(scanned_at) AS mn FROM menu_scans WHERE scanned_at >= %s AND scanned_at < %s", (r_from, r_to))
        p_start = (period.get("mn") or r_from) if range_key == "all" else r_from
        p_end = min(r_to - timedelta(days=1), d0) if r_to < far_future else d0
        period_days = max(1, (p_end.date() - p_start.date()).days + 1)

        extra, extra_p = "", []
        if table_f:
            extra += " AND table_no = %s"; extra_p.append(table_f)
        if guest_f:
            extra += " AND visitor_id = %s"; extra_p.append(guest_f)

        recent_rows = many(
            "SELECT scanned_at, table_no, visitor_id, is_new, device, os, browser "
            "FROM menu_scans WHERE scanned_at >= %s AND scanned_at < %s" + extra +
            " ORDER BY id DESC LIMIT 100", tuple([r_from, r_to] + extra_p))

        guest_rows = many(
            "SELECT visitor_id, COUNT(*) AS scans, MIN(scanned_at) AS first_seen, "
            "MAX(scanned_at) AS last_seen, SUM(is_new = 0) AS back, "
            "GROUP_CONCAT(DISTINCT table_no ORDER BY table_no SEPARATOR ', ') AS tbls, "
            "MAX(device) AS device, MAX(os) AS os, MAX(browser) AS browser "
            "FROM menu_scans WHERE scanned_at >= %s AND scanned_at < %s "
            "GROUP BY visitor_id ORDER BY last_seen DESC LIMIT 40", (r_from, r_to))

        tstat_rows = many(
            "SELECT table_no, COUNT(*) AS scans, COUNT(DISTINCT visitor_id) AS guests, "
            "MAX(scanned_at) AS last_seen FROM menu_scans "
            "WHERE table_no IS NOT NULL AND scanned_at >= %s AND scanned_at < %s "
            "GROUP BY table_no ORDER BY scans DESC LIMIT 30", (r_from, r_to))
        thour_rows = many(
            "SELECT table_no, HOUR(scanned_at) AS h, COUNT(*) AS c FROM menu_scans "
            "WHERE table_no IS NOT NULL AND scanned_at >= %s AND scanned_at < %s "
            "GROUP BY table_no, h", (r_from, r_to))

        # customer ratings + AR menu views (kept separate so analytics never breaks)
        rating_counts, rating_rows, ar_sum, ar_rows, dev = {}, [], {}, [], {}
        ai_sum, ai_rows = {}, []
        try:
            for r in many("SELECT stars, COUNT(*) AS c FROM menu_ratings "
                          "WHERE rated_at >= %s AND rated_at < %s GROUP BY stars", (r_from, r_to)):
                rating_counts[int(r["stars"])] = int(r["c"])
            rating_rows = many(
                "SELECT r.id, r.rated_at, r.stars, r.comment, r.visitor_id, " + _tbl_sql("r", "rated_at") +
                " FROM menu_ratings r WHERE r.rated_at >= %s AND r.rated_at < %s ORDER BY r.id DESC LIMIT 300", (r_from, r_to))
            ar_sum = one(
                "SELECT COUNT(*) AS total, COUNT(DISTINCT visitor_id) AS guests, "
                "SUM(event_at >= %s) AS today FROM menu_events "
                "WHERE kind = 'ar_open' AND event_at >= %s AND event_at < %s", (d0, r_from, r_to))
            ar_rows = many(
                "SELECT e.id, e.event_at, e.visitor_id, " + _tbl_sql("e", "event_at") +
                " FROM menu_events e WHERE e.kind = 'ar_open' AND e.event_at >= %s AND e.event_at < %s "
                "ORDER BY e.id DESC LIMIT 300", (r_from, r_to))
            g_sum = one(
                "SELECT COUNT(*) AS total, COUNT(DISTINCT visitor_id) AS guests, "
                "SUM(event_at >= %s) AS today FROM menu_events "
                "WHERE kind = 'g_tap' AND event_at >= %s AND event_at < %s", (d0, r_from, r_to))
            ai_sum = one(
                "SELECT COUNT(*) AS total, COUNT(DISTINCT visitor_id) AS guests, "
                "SUM(event_at >= %s) AS today FROM menu_events "
                "WHERE kind = 'ai_use' AND event_at >= %s AND event_at < %s", (d0, r_from, r_to))
            ai_rows = many(
                "SELECT e.id, e.event_at, e.visitor_id, " + _tbl_sql("e", "event_at") +
                " FROM menu_events e WHERE e.kind = 'ai_use' AND e.event_at >= %s AND e.event_at < %s "
                "ORDER BY e.id DESC LIMIT 300", (r_from, r_to))
            ids = list({r["visitor_id"] for r in rating_rows} | {r["visitor_id"] for r in ar_rows} | {r["visitor_id"] for r in ai_rows})
            if ids:
                for r in many(
                        "SELECT visitor_id, MAX(device) AS device, MAX(os) AS os FROM menu_scans "
                        "WHERE visitor_id IN (" + ",".join(["%s"] * len(ids)) + ") GROUP BY visitor_id",
                        tuple(ids)):
                    dev[r["visitor_id"]] = " · ".join(x for x in (r["device"], r["os"]) if x)
        except Exception:
            app.logger.exception("FEEDBACK STATS FAILED")

        # these also need the cursor, so they must run before it is closed
        visitors_today = uniq(d0)
        visitors_week = uniq(week0)
        visitors_month = uniq(month0)
        devices = breakdown("device")
        systems = breakdown("os")
        browsers = breakdown("browser")
    finally:
        cur.close()

    peak_hour = None
    if any(hours):
        h = hours.index(max(hours))
        peak_hour = f"{h:02d}:00 - {(h + 1) % 24:02d}:00"

    best_hour = {}
    for r in thour_rows:
        t = r["table_no"]
        if t not in best_hour or r["c"] > best_hour[t][1]:
            best_hour[t] = (r["h"], r["c"])

    table_stats = [{
        "table": r["table_no"],
        "scans": num(r["scans"]),
        "guests": num(r["guests"]),
        "last": r["last_seen"].strftime("%d %b, %H:%M"),
        "busy": (f"{best_hour[r['table_no']][0]:02d}:00" if r["table_no"] in best_hour else "-"),
    } for r in tstat_rows]

    guests = [{
        "id": r["visitor_id"],
        "name": guest_name(r["visitor_id"]),
        "scans": num(r["scans"]),
        "first": r["first_seen"].strftime("%d %b, %H:%M"),
        "last": r["last_seen"].strftime("%d %b, %H:%M"),
        "returning": num(r["back"]) > 0,
        "tables": r["tbls"] or "-",
        "phone": " · ".join(x for x in (r["device"], r["os"], r["browser"]) if x) or "-",
    } for r in guest_rows]

    recent = [{
        "time": r["scanned_at"].strftime("%d %b, %H:%M"),
        "table": r["table_no"] or "-",
        "visitor": (r["visitor_id"] or "")[:6].upper(),
        "id": r["visitor_id"],
        "name": guest_name(r["visitor_id"]),
        "returning": not r["is_new"],
        "device": r["device"] or "-",
        "os": r["os"] or "-",
        "browser": r["browser"] or "-",
    } for r in recent_rows]

    rating_total = sum(rating_counts.values())
    feedback = {
        "rating": {
            "total": rating_total,
            "avg": round(sum(k * v for k, v in rating_counts.items()) / rating_total, 1) if rating_total else 0,
            "dist": [rating_counts.get(n, 0) for n in (5, 4, 3, 2, 1)],
            "recent": [{
                "rid": int(r["id"]),
                "time": r["rated_at"].strftime("%d %b, %H:%M"),
                "stars": int(r["stars"]),
                "comment": r["comment"] or "",
                "table": r["table_no"] or "-",
                "id": r["visitor_id"],
                "name": guest_name(r["visitor_id"]),
                "phone": dev.get(r["visitor_id"], ""),
            } for r in rating_rows],
        },
        "ar": {
            "total": num(ar_sum.get("total")),
            "today": num(ar_sum.get("today")),
            "guests": num(ar_sum.get("guests")),
            "recent": [{
                "rid": int(r["id"]),
                "time": r["event_at"].strftime("%d %b, %H:%M"),
                "table": r["table_no"] or "-",
                "id": r["visitor_id"],
                "name": guest_name(r["visitor_id"]),
                "phone": dev.get(r["visitor_id"], ""),
            } for r in ar_rows],
        },
        "g": {
            "total": num(g_sum.get("total")),
            "today": num(g_sum.get("today")),
            "guests": num(g_sum.get("guests")),
        },
        "ai": {
            "total": num(ai_sum.get("total")),
            "today": num(ai_sum.get("today")),
            "guests": num(ai_sum.get("guests")),
            "recent": [{
                "rid": int(r["id"]),
                "time": r["event_at"].strftime("%d %b, %H:%M"),
                "table": r["table_no"] or "-",
                "id": r["visitor_id"],
                "name": guest_name(r["visitor_id"]),
                "phone": dev.get(r["visitor_id"], ""),
            } for r in ai_rows],
        },
    }

    return {
        "feedback": feedback,
        "generated": now.strftime("%d %b %Y, %H:%M"),
        "table_stats": table_stats,
        "guests": guests,
        "filter_table": table_f,
        "filter_guest": guest_name(guest_f) if guest_f else None,
        "filter_guest_id": guest_f,
        "range": range_key,
        "range_label": (ANALYTICS_RANGES[range_key] if range_key != "custom"
                        else cust_from.strftime("%d %b %Y") + " to " + cust_to.strftime("%d %b %Y")),
        "range_from": cust_from.strftime("%Y-%m-%d") if cust_from else "",
        "range_to": cust_to.strftime("%Y-%m-%d") if cust_to else "",
        "ranges": ANALYTICS_RANGES,
        "kpi": {
            "total": total,
            "today": num(k.get("today")),
            "yesterday": num(k.get("yesterday")),
            "week": num(k.get("week")),
            "month": num(k.get("month")),
            "year": num(k.get("year")),
            "last5": num(k.get("last5")),
            "last_hour": num(k.get("last_hour")),
            "visitors_all": num(k.get("visitors")),
            "visitors_today": visitors_today,
            "visitors_week": visitors_week,
            "visitors_month": visitors_month,
            "returning_pct": round(100 * num(k.get("returning_scans")) / total) if total else 0,
            "avg_per_day": round(num(period.get("c")) / period_days, 1),
            "period_scans": num(period.get("c")),
            "period_visitors": num(period.get("u")),
            "period_returning_pct": round(100 * num(period.get("back")) / num(period.get("c"))) if num(period.get("c")) else 0,
            "period_days": period_days,
            "peak_hour": peak_hour or "-",
            "best_day": (
                f"{best['d'].strftime('%d %b %Y')} ({num(best['c'])})"
                if best else "-"
            ),
        },
        "trend": {"days": days, "weeks": weeks, "months": months, "years": years},
        "hours": hours,
        "weekdays": weekdays,
        "tables": tables,
        "no_table": no_table,
        "devices": devices,
        "systems": systems,
        "browsers": browsers,
        "recent": recent,
    }


# ---------------------------------------------------------------------------
# Report for the restaurant: scans, guests, ratings, AR and Ask AI for a chosen period.
# Opens as a clean page that prints / saves as PDF, with a ready WhatsApp message.
# Both the owner and the hotel staff can open it.
# ---------------------------------------------------------------------------
_WEEKDAY_NAMES = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]


@app.route("/debasa-admin/report")
@app.route("/admin/report")
@staff_required
def menu_report():
    try:
        data = analytics_data(request.args.get("range", "30"), None, None,
                              request.args.get("from"), request.args.get("to"))
    except Exception:
        app.logger.exception("REPORT FAILED")
        return "Unable to build the report. Check the server logs.", 500
    restaurant_name = "Magic Mandi and Grill Hotel"
    try:
        settings = get_menu_settings()
        if settings:
            restaurant_name = settings["restaurant_name"]
    except Exception:
        pass
    k = data["kpi"]
    fb = data["feedback"]
    wd = data["weekdays"]
    best_weekday = _WEEKDAY_NAMES[wd.index(max(wd))] if any(wd) else "-"
    hours = data["hours"]
    hmax = max(hours) or 1
    comments = [r for r in fb["rating"]["recent"] if r["comment"]][:8]
    top_tables = data["table_stats"][:6]
    ratings_total = fb["rating"]["total"]
    lines = [
        "*%s - menu report*" % restaurant_name,
        data["range_label"],
        "",
        "Menu scans: %s from %s different phones" % (k["period_scans"], k["period_visitors"]),
        "Guests who came back: %s%%" % k["period_returning_pct"],
        "Busiest hour: %s | Busiest day: %s" % (k["peak_hour"], best_weekday),
    ]
    if ratings_total:
        lines.append("Rating: %s/5 from %s reviews" % (fb["rating"]["avg"], ratings_total))
    lines.append("3D/AR dish views: %s | Ask AI used by %s guests" % (fb["ar"]["total"], fb["ai"]["guests"]))
    if top_tables:
        lines.append("Busiest tables: " + ", ".join("%s (%s)" % (t["table"], t["scans"]) for t in top_tables[:3]))
    lines += ["", "Sent by DEBASA QR"]
    summary = "\n".join(lines)
    return render_template_string(
        _REPORT_PAGE, d=data, k=k, fb=fb, name=restaurant_name, best_weekday=best_weekday,
        hours=hours, hmax=hmax, comments=comments, top_tables=top_tables, summary=summary,
        ranges=ANALYTICS_RANGES, base=("/admin/report" if request.path.startswith("/admin") else "/debasa-admin/report"),
        contact=os.getenv("CONTACT_PHONE", "0759971119"),
    )


_REPORT_PAGE = r"""<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{{ name }} - menu report</title>
<style>
:root{--g:#ff6b3d;--g2:#ffd9c9;--ink:#1b1a17;--mut:#8b867a}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(1200px 700px at 20% -10%,#fbf9f3,transparent 60%),linear-gradient(180deg,#f2efe7,#e8e4da);background-attachment:fixed;color:var(--ink);font:15px/1.5 Geist,Inter,-apple-system,"Segoe UI",system-ui,sans-serif}
.bar{position:sticky;top:0;z-index:9;background:rgba(242,239,231,.9);backdrop-filter:blur(10px);border-bottom:1px solid rgba(60,50,30,.12);color:#1b1a17;padding:12px 16px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.bar a,.bar button,.bar select,.bar input{font:inherit;font-size:13px;font-weight:600;border-radius:999px;border:1px solid rgba(60,50,30,.2);background:linear-gradient(180deg,#fff,#ece8de);color:#1b1a17;padding:9px 15px;text-decoration:none;cursor:pointer;box-shadow:0 1px 0 #fff inset,0 1px 2px rgba(60,50,30,.14),0 6px 14px -8px rgba(60,50,30,.35)}
.bar a.on,.bar .pr{background:linear-gradient(180deg,#d98250,#b5622f);color:#fff;border-color:#98501f}
.bar .go{background:linear-gradient(180deg,#34b27c,#1c8458);border-color:#157049;color:#fff}
.bar input[type=date]{border-radius:10px;padding:6px 8px;color-scheme:light}
.page{max-width:820px;margin:22px auto;background:linear-gradient(180deg,#fdfcf8,#f8f6f0);border:1px solid rgba(60,50,30,.12);border-radius:26px;padding:38px 36px 28px;box-shadow:0 1px 0 #fff inset,0 24px 50px -24px rgba(60,50,30,.45)}
.head{display:flex;justify-content:space-between;align-items:flex-end;gap:14px;border-bottom:1px solid rgba(60,50,30,.15);padding-bottom:14px;flex-wrap:wrap}
.head small{color:var(--mut);letter-spacing:2px;text-transform:uppercase;font-size:11px}
h1{margin:2px 0 0;font:600 30px/1.1 Geist,Inter,system-ui,sans-serif;letter-spacing:-.8px}.per{font-weight:700;color:var(--g)}
.grid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin:22px 0}
.k{border:1px solid rgba(60,50,30,.12);border-radius:18px;padding:16px;background:linear-gradient(180deg,#fff,#f3f0e7);box-shadow:0 1px 0 #fff inset,0 8px 16px -12px rgba(60,50,30,.4)}
.k b{display:block;font:600 30px/1.1 Geist,Inter,system-ui,sans-serif;letter-spacing:-1px;color:var(--ink)}.k span{color:var(--mut);font-size:12.5px}
h2{font:600 17px Geist,Inter,system-ui,sans-serif;margin:28px 0 12px}
.dist div{display:flex;align-items:center;gap:8px;margin:4px 0;font-size:13px}.dist i{display:block;height:9px;border-radius:5px;background:linear-gradient(90deg,#ff9a6c,#ff6b3d)}
.dist .n{min-width:48px;color:var(--mut)}
.stars{color:#ff8a3d;letter-spacing:2px}
.hrs{display:flex;align-items:flex-end;gap:3px;height:110px;margin-top:6px}.hrs div{flex:1;background:linear-gradient(180deg,#ff9a6c,#ff6b3d);border-radius:4px 4px 0 0;min-height:2px}
.hl{display:flex;gap:3px;font-size:10px;color:var(--mut)}.hl span{flex:1;text-align:center}
table{width:100%;border-collapse:collapse;font-size:14px}th,td{padding:8px 6px;border-bottom:1px solid rgba(60,50,30,.1);text-align:left}th{color:var(--mut);font-size:12px;text-transform:uppercase;letter-spacing:1px}
.q{border-left:3px solid #ff9a6c;background:#fff;padding:8px 12px;margin:8px 0;border-radius:0 8px 8px 0}.q small{color:var(--mut)}
.two{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.foot{margin-top:28px;border-top:1px solid rgba(60,50,30,.12);padding-top:12px;color:var(--mut);font-size:12px;display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px}
@media(max-width:640px){.page{margin:0;padding:22px 16px}.grid{grid-template-columns:1fr 1fr}.two{grid-template-columns:1fr}h1{font-size:23px}}
@media print{body{background:#fff}.bar{display:none}.page{margin:0;box-shadow:none;border:0;border-radius:0;background:#fff;max-width:none;padding:0}@page{margin:14mm}}
</style></head><body>
<div class="bar">
{% for key, label in ranges.items() if key != 'custom' %}<a href="{{ base }}?range={{ key }}" class="{{ 'on' if key == d.range else '' }}">{{ label }}</a>{% endfor %}
<form method="get" action="{{ base }}" style="display:flex;gap:6px;align-items:center;margin:0"><input type="hidden" name="range" value="custom"><input type="date" name="from" value="{{ d.range_from }}" required><span>to</span><input type="date" name="to" value="{{ d.range_to }}" required><button type="submit" class="{{ 'on' if d.range == 'custom' else '' }}">Apply</button></form>
<span style="flex:1"></span>
<a class="go" id="wa" href="https://wa.me/?text={{ summary|urlencode }}" target="_blank" rel="noopener">Send on WhatsApp</a>
<button type="button" id="cp">Copy summary</button>
<button type="button" class="pr" onclick="window.print()">Print / Save PDF</button>
</div>
<div class="page">
<div class="head"><div><small>Menu performance report</small><h1>{{ name }}</h1></div><div style="text-align:right"><div class="per">{{ d.range_label }}</div><small>Made {{ d.generated }}</small></div></div>

<div class="grid">
<div class="k"><b>{{ k.period_scans }}</b><span>Menu scans</span></div>
<div class="k"><b>{{ k.period_visitors }}</b><span>Different phones</span></div>
<div class="k"><b>{{ k.period_returning_pct }}%</b><span>Scans from returning guests</span></div>
<div class="k"><b>{{ k.avg_per_day }}</b><span>Average scans per day</span></div>
<div class="k"><b style="font-size:22px">{{ k.peak_hour }}</b><span>Busiest hour</span></div>
<div class="k"><b style="font-size:22px">{{ best_weekday }}</b><span>Busiest day of the week</span></div>
</div>

<h2>Guest ratings</h2>
{% if fb.rating.total %}
<div class="two"><div><b style="font:600 44px Geist,Inter,system-ui,sans-serif">{{ fb.rating.avg }}</b> <span class="stars">{{ '★' * (fb.rating.avg|round|int) }}{{ '☆' * (5 - (fb.rating.avg|round|int)) }}</span><div style="color:var(--mut)">{{ fb.rating.total }} review{{ '' if fb.rating.total == 1 else 's' }}</div></div>
<div class="dist">{% for i in range(5) %}<div><span class="n">{{ 5 - i }} {{ 'star' if i == 4 else 'stars' }}</span><i style="width:{{ (100 * fb.rating.dist[i] / fb.rating.total)|round|int }}%;min-width:{{ 3 if fb.rating.dist[i] else 0 }}px"></i><span>{{ fb.rating.dist[i] }}</span></div>{% endfor %}</div></div>
{% if comments %}<div style="margin-top:12px">{% for c in comments %}<div class="q"><span class="stars">{{ '★' * c.stars }}</span> {{ c.comment }}<br><small>{{ c.time }}{% if c.table != '-' %} &middot; Table {{ c.table }}{% endif %}</small></div>{% endfor %}</div>{% endif %}
{% else %}<p style="color:var(--mut)">No ratings in this period.</p>{% endif %}

<h2>Features guests used</h2>
<div class="grid" style="margin-top:6px">
<div class="k"><b>{{ fb.ar.total }}</b><span>3D / AR dish views ({{ fb.ar.guests }} guests)</span></div>
<div class="k"><b>{{ fb.ai.guests }}</b><span>Guests used Ask AI</span></div>
<div class="k"><b>{{ d.no_table }}</b><span>Scans without a table</span></div>
</div>

<h2>When guests scan (by hour)</h2>
<div class="hrs">{% for v in hours %}<div style="height:{{ (100 * v / hmax)|round|int }}%" title="{{ '%02d' % loop.index0 }}:00 - {{ v }}"></div>{% endfor %}</div>
<div class="hl">{% for v in hours %}<span>{{ loop.index0 if loop.index0 % 3 == 0 else '' }}</span>{% endfor %}</div>

{% if top_tables %}<h2>Busiest tables</h2>
<table><tr><th>Table</th><th>Scans</th><th>Guests</th><th>Busiest at</th></tr>
{% for t in top_tables %}<tr><td>Table {{ t.table }}</td><td>{{ t.scans }}</td><td>{{ t.guests }}</td><td>{{ t.busy }}</td></tr>{% endfor %}</table>{% endif %}

<div class="foot"><span>DEBASA QR &middot; Powered by DEBASA</span><span>{{ contact }}</span></div>
</div>
<script>
var S={{ summary|tojson }};
document.getElementById("cp").onclick=function(){var b=this;(navigator.clipboard?navigator.clipboard.writeText(S):Promise.reject()).then(function(){b.textContent="Copied";setTimeout(function(){b.textContent="Copy summary"},1500)}).catch(function(){prompt("Copy this message:",S)})};
</script></body></html>"""


@app.route("/debasa-admin/analytics")
@debasa_admin_required
def debasa_analytics():
    try:
        tf = request.args.get("table", "").strip()
        gf = request.args.get("guest", "").strip().lower()
        data = analytics_data(
            request.args.get("range", "all"),
            tf if (tf.isalnum() and len(tf) <= 10) else None,
            gf if re.fullmatch(r"[0-9a-f]{16}", gf) else None,
            request.args.get("from"), request.args.get("to"),
        )
    except Exception:
        app.logger.exception("ANALYTICS ERROR")
        return "Unable to load analytics. Check the server logs.", 500

    restaurant_name = "Magic Mandi and Grill Hotel"
    try:
        settings = get_menu_settings()
        if settings:
            restaurant_name = settings["restaurant_name"]
    except Exception:
        pass

    return render_template(
        "analytics.html", data=data, restaurant_name=restaurant_name
    )


@app.route("/debasa-admin/analytics.json")
@debasa_admin_required
def debasa_analytics_json():
    """Live numbers for the dashboard, so it can update without reloading."""
    try:
        tf = request.args.get("table", "").strip()
        gf = request.args.get("guest", "").strip().lower()
        data = analytics_data(
            request.args.get("range", "all"),
            tf if (tf.isalnum() and len(tf) <= 10) else None,
            gf if re.fullmatch(r"[0-9a-f]{16}", gf) else None,
            request.args.get("from"), request.args.get("to"),
        )
    except Exception:
        app.logger.exception("ANALYTICS JSON ERROR")
        return jsonify(error=True), 500

    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/debasa-admin/analytics/reset", methods=["POST"])
@debasa_admin_required
def debasa_analytics_reset():
    """Wipe every recorded scan (after the owner types RESET)."""
    if request.form.get("confirm", "").strip().upper() != "RESET":
        return redirect(url_for("debasa_analytics", msg="noreset"))

    with SCAN_LOCK:
        del SCAN_BUFFER[:]
        LAST_SEEN.clear()

    db = get_db()
    cur = db.cursor()
    try:
        cur.execute("DELETE FROM menu_scans")
        db.commit()
    finally:
        cur.close()
    return redirect(url_for("debasa_analytics", msg="reset"))


@app.route("/debasa-admin/analytics/clean-notable", methods=["POST"])
@debasa_admin_required
def debasa_analytics_clean_notable():
    """Remove old scans that have no table number (your own testing)."""
    db = get_db()
    cur = db.cursor()
    try:
        cur.execute("DELETE FROM menu_scans WHERE table_no IS NULL")
        db.commit()
    finally:
        cur.close()
    return redirect(url_for("debasa_analytics", msg="cleaned"))


@app.route("/debasa-admin/analytics.csv")
@debasa_admin_required
def debasa_analytics_csv():
    flush_scans()
    refresh_guest_numbers()

    cur = get_db().cursor()
    try:
        cur.execute(
            "SELECT scanned_at, table_no, visitor_id, is_new, device, os, browser "
            "FROM menu_scans ORDER BY id DESC LIMIT 100000"
        )
        rows = cur.fetchall()
    finally:
        cur.close()

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["scanned_at", "table", "guest", "visitor_id", "new_visitor",
                     "device", "os", "browser"])
    for r in rows:
        writer.writerow([r[0], r[1] or "", guest_name(r[2]), r[2], "yes" if r[3] else "no",
                         r[4] or "", r[5] or "", r[6] or ""])

    return Response(
        out.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=menu-scans.csv"},
    )


# ---------------------------------------------------------------------------
# Owner tools: better dish descriptions, menu backup, printable table QR codes
# ---------------------------------------------------------------------------
from descriptions_data import DESCRIPTIONS

_GENERIC_DESC = re.compile(r"^\s*(delicious|tasty|freshly)\b.*\bfreshly prepared\.?\s*$", re.I)


def _desc_key(row):
    """The key used in descriptions_data.py: the photo file name, or the dish name."""
    img = (row.get("image") or "").strip().split("?")[0].rsplit("/", 1)[-1]
    stem = img.rsplit(".", 1)[0].lower() if img else ""
    name = re.sub(r"[^a-z0-9()]+", "_", (row.get("name") or "").lower()).strip("_")
    for k in (stem, name):
        if k and k in DESCRIPTIONS:
            return k
    return None


def _description_plan(replace_all=False):
    cur = get_db().cursor(dictionary=True)
    try:
        cur.execute("SELECT id, name, description, image FROM menu WHERE restaurant_id = 1 ORDER BY category, name")
        rows = cur.fetchall()
    finally:
        cur.close()
    plan = []
    for r in rows:
        k = _desc_key(r)
        new = DESCRIPTIONS.get(k) if k else None
        old = (r["description"] or "").strip()
        generic = (not old) or bool(_GENERIC_DESC.match(old))
        plan.append({
            "id": r["id"], "name": r["name"], "old": old, "new": new,
            "apply": bool(new) and new != old and (generic or replace_all),
            "kept": bool(new) and new != old and not generic and not replace_all,
        })
    return plan


@app.route("/debasa-admin/descriptions", methods=["GET", "POST"])
@debasa_admin_required
def debasa_descriptions():
    replace_all = request.values.get("replace_all") == "1"
    plan = _description_plan(replace_all)

    if request.method == "POST":
        todo = [(x["new"], x["id"]) for x in plan if x["apply"]]
        if todo:
            db = get_db()
            cur = db.cursor()
            try:
                cur.executemany("UPDATE menu SET description=%s WHERE id=%s", todo)
                db.commit()
            finally:
                cur.close()
            invalidate_caches()
        return redirect(url_for("debasa_descriptions", done=len(todo)))

    return render_template(
        "descriptions.html", plan=plan, replace_all=replace_all,
        n_apply=sum(1 for x in plan if x["apply"]),
        n_kept=sum(1 for x in plan if x["kept"]),
        n_none=sum(1 for x in plan if not x["new"]),
        done=request.args.get("done"),
    )


@app.route("/debasa-admin/backup.csv")
@debasa_admin_required
def debasa_backup_csv():
    cur = get_db().cursor()
    try:
        cur.execute("SELECT id, name, category, description, price, image FROM menu WHERE restaurant_id = 1 ORDER BY id")
        rows = cur.fetchall()
    finally:
        cur.close()
    out = io.StringIO()
    out.write("\ufeff")                       # so Excel shows special characters correctly
    w = csv.writer(out)
    w.writerow(["id", "name", "category", "description", "price", "image"])
    for r in rows:
        w.writerow(["" if v is None else v for v in r])
    stamp = now_local().strftime("%Y-%m-%d")
    return Response(
        out.getvalue(), mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename=menu-backup-{stamp}.csv"},
    )


@app.route("/debasa-admin/qr")
@debasa_admin_required
def debasa_qr():
    name = "Magic Mandi and Grill Hotel"
    try:
        settings = get_menu_settings()
        if settings:
            name = settings["restaurant_name"]
    except Exception:
        pass
    return render_template("qr_tables.html", restaurant_name=name)


def restaurant_menu_is_enabled():
    settings = get_menu_settings()
    return settings is not None and bool(settings["menu_enabled"])


@app.route("/manage_menu")
@admin_required
def manage_menu():
    database = get_db()
    cursor = database.cursor(dictionary=True)

    try:
        cursor.execute("""
            SELECT menu_enabled
            FROM debasa_qr_settings
            WHERE id = 1
        """)
        settings = cursor.fetchone()

        effective = get_menu_settings()
        if (not settings or not settings["menu_enabled"]
                or not (effective and effective["menu_enabled"])):
            return render_payment_required()
    finally:
        cursor.close()

    menu = []
    try:
        database = get_db()
        cursor = database.cursor(dictionary=True)
        cursor.execute("SELECT * FROM menu WHERE restaurant_id = 1")
        menu = cursor.fetchall()
        cursor.close()

        if not menu:
            ins_cursor = database.cursor()
            ins_cursor.execute("""
                INSERT INTO menu (name, category, description, price, image) VALUES 
                ('Grilled Chicken', 'Main Meal', 'Delicious grilled chicken served with fries.', 700.00, 'images/chicken.jpg'),
                ('Cheese Pizza', 'Fast Food', 'Fresh pizza prepared with cheese.', 900.00, 'images/pizza.jpg'),
                ('Fresh Juice', 'Drinks', 'Fresh passion and orange juice.', 250.00, 'images/juice.jpg')
            """)
            database.commit()
            ins_cursor.close()

            fetch_cursor = database.cursor(dictionary=True)
            fetch_cursor.execute("SELECT * FROM menu WHERE restaurant_id = 1")
            menu = fetch_cursor.fetchall()
            fetch_cursor.close()
    except Exception:
        app.logger.exception("DATABASE ERROR IN MANAGE_MENU")
        menu = [
            {'id': 1, 'name': 'Grilled Chicken', 'category': 'Main Meal', 'price': 700.00},
            {'id': 2, 'name': 'Cheese Pizza', 'category': 'Fast Food', 'price': 900.00},
            {'id': 3, 'name': 'Fresh Juice', 'category': 'Drinks', 'price': 250.00}
        ]

    return render_template("manage_menu.html", menu=menu)


# ---------------------------------------------------------------------------
# GitHub photo picker. Add Menu / Edit Menu show the photos that are already in
# your GitHub "image" folder, so you pick one instead of typing its file name.
# The list is cached for 10 minutes (GitHub limits anonymous requests). The
# "Refresh" button in the picker forces a fresh list right after you upload.
# Optional: set GITHUB_TOKEN in Render to raise GitHub's limit (not required).
# ---------------------------------------------------------------------------
GITHUB_IMAGE_REPO = "Michael-code-dot/hotel-qr-redirect"
GITHUB_IMAGE_RAW = (
    f"https://raw.githubusercontent.com/{GITHUB_IMAGE_REPO}/refs/heads/main/image/"
)
PHOTO_LIST_CACHE = {"names": [], "timestamp": 0}
PHOTO_LIST_SECONDS = 600
PHOTO_LIST_LOCK = threading.Lock()


def github_photo_names():
    now = time.time()
    if (
        PHOTO_LIST_CACHE["names"]
        and now - PHOTO_LIST_CACHE["timestamp"] < PHOTO_LIST_SECONDS
    ):
        return PHOTO_LIST_CACHE["names"]

    with PHOTO_LIST_LOCK:
        now = time.time()
        if (
            PHOTO_LIST_CACHE["names"]
            and now - PHOTO_LIST_CACHE["timestamp"] < PHOTO_LIST_SECONDS
        ):
            return PHOTO_LIST_CACHE["names"]

        headers = {
            "User-Agent": "magic-mandi-menu",
            "Accept": "application/vnd.github+json",
        }
        token = os.getenv("GITHUB_TOKEN", "").strip()
        if token:
            headers["Authorization"] = "Bearer " + token

        try:
            request_obj = Request(
                f"https://api.github.com/repos/{GITHUB_IMAGE_REPO}/contents/image",
                headers=headers,
            )
            with urlopen(request_obj, timeout=8) as response:
                items = json.load(response)

            PHOTO_LIST_CACHE["names"] = sorted(
                i["name"] for i in items
                if i.get("type") == "file"
                and i["name"].lower().endswith((".jpg", ".jpeg", ".png", ".webp"))
            )
            PHOTO_LIST_CACHE["timestamp"] = time.time()
        except Exception:
            app.logger.exception("GITHUB PHOTO LIST FAILED")
            # keep showing the last good list; try again in about a minute
            PHOTO_LIST_CACHE["timestamp"] = time.time() - PHOTO_LIST_SECONDS + 60

        return PHOTO_LIST_CACHE["names"]


@app.route("/admin/photos.json")
@admin_required
def admin_photo_list():
    if request.args.get("refresh"):
        PHOTO_LIST_CACHE["timestamp"] = 0
    return jsonify(names=github_photo_names(), base=GITHUB_IMAGE_RAW)


# ---------------------------------------------------------------------------
# Upload a photo straight to GitHub. In Add Menu / Edit Menu press "Upload new
# photo": the photo is shrunk (about 1000 px wide, under ~220 KB, still sharp)
# and saved into your GitHub image folder for you, so you no longer open GitHub.
# Needs GITHUB_TOKEN in Render (a fine-grained token limited to the photo repo
# with "Contents: Read and write"). Needs Pillow in requirements.txt.
# ---------------------------------------------------------------------------
class PhotoError(Exception):
    pass


def photo_upload_enabled():
    return bool(os.getenv("GITHUB_TOKEN", "").strip())


def photo_slug(text):
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")[:60] or "photo"


def prepare_photo(file_storage):
    try:
        from PIL import Image, ImageOps
    except ImportError:
        raise PhotoError(
            "Photo upload needs Pillow. Add the line  Pillow  to requirements.txt and redeploy."
        )

    Image.MAX_IMAGE_PIXELS = 60_000_000
    raw = file_storage.read()
    if not raw:
        raise PhotoError("No photo was received. Please choose a photo.")

    try:
        img = Image.open(io.BytesIO(raw))
        if img.format == "JPEG":
            img.draft("RGB", (2000, 2000))      # decode small: saves memory
        img.load()
    except Exception:
        raise PhotoError("That file is not a photo we can read. Use a JPG or PNG.")

    img = ImageOps.exif_transpose(img)
    if img.mode in ("RGBA", "LA", "P"):
        img = img.convert("RGBA")
        background = Image.new("RGB", img.size, (255, 255, 255))
        background.paste(img, mask=img.split()[-1])
        img = background
    else:
        img = img.convert("RGB")

    img.thumbnail((1000, 1000), Image.LANCZOS)

    data = b""
    for size_limit in (1000, 900, 800):
        if max(img.size) > size_limit:
            img.thumbnail((size_limit, size_limit), Image.LANCZOS)
        for quality in (86, 82, 78, 74, 70, 65):
            out = io.BytesIO()
            img.save(out, "JPEG", quality=quality, optimize=True, progressive=True)
            data = out.getvalue()
            if len(data) <= 220_000:
                return data
    return data


def github_save_photo(name, data):
    token = os.getenv("GITHUB_TOKEN", "").strip()
    body = json.dumps({
        "message": f"Add menu photo {name}",
        "content": base64.b64encode(data).decode("ascii"),
        "branch": "main",
    }).encode("utf-8")

    request_obj = Request(
        f"https://api.github.com/repos/{GITHUB_IMAGE_REPO}/contents/image/{quote(name)}",
        data=body,
        method="PUT",
        headers={
            "Authorization": "Bearer " + token,
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "User-Agent": "magic-mandi-menu",
        },
    )

    try:
        with urlopen(request_obj, timeout=30):
            pass
    except HTTPError as exc:
        app.logger.error("GITHUB UPLOAD HTTP %s: %s", exc.code, exc.read()[:300])
        if exc.code == 401:
            raise PhotoError("GitHub rejected the token. It may be wrong or expired. Make a new one and update GITHUB_TOKEN in Render.")
        if exc.code in (403, 404):
            raise PhotoError("GitHub says the token cannot write to the photo repository. It needs access to hotel-qr-redirect with Contents: Read and write.")
        if exc.code == 422:
            raise PhotoError("A photo with that name already exists. Try again.")
        raise PhotoError("GitHub could not save the photo. Please try again in a minute.")
    except Exception:
        app.logger.exception("GITHUB UPLOAD FAILED")
        raise PhotoError("Could not reach GitHub. Check your internet and try again.")


@app.route("/admin/upload-photo", methods=["POST"])
@admin_required
def admin_upload_photo():
    if not photo_upload_enabled():
        return jsonify(ok=False, error="Photo upload is not set up yet. Add GITHUB_TOKEN in Render."), 503
    if not restaurant_menu_is_enabled():
        return jsonify(ok=False, error="Menu management is paused. Please contact DEBASA Systems."), 403

    file = request.files.get("photo")
    if file is None or not file.filename:
        return jsonify(ok=False, error="Please choose a photo."), 400

    dish = request.form.get("dish", "").strip()
    stem = photo_slug(dish or os.path.splitext(file.filename)[0])

    try:
        data = prepare_photo(file)

        existing = {n.lower() for n in github_photo_names()}
        name = stem + ".jpg"
        counter = 2
        while name.lower() in existing:
            name = f"{stem}_{counter}.jpg"
            counter += 1

        github_save_photo(name, data)
    except PhotoError as exc:
        return jsonify(ok=False, error=str(exc)), 400
    except Exception:
        app.logger.exception("PHOTO UPLOAD FAILED")
        return jsonify(ok=False, error="Something went wrong while saving the photo."), 500

    with PHOTO_LIST_LOCK:
        if name not in PHOTO_LIST_CACHE["names"]:
            PHOTO_LIST_CACHE["names"] = sorted(PHOTO_LIST_CACHE["names"] + [name])

    return jsonify(ok=True, name=name, kb=round(len(data) / 1024))


@app.errorhandler(413)
def upload_too_large(_error):
    if request.path == "/admin/upload-photo":
        return jsonify(ok=False, error="That photo is too big. Choose one under 14 MB."), 413
    return "That upload is too large.", 413


@app.route("/add_menu", methods=["GET", "POST"])
@admin_required
def add_menu():
    if not restaurant_menu_is_enabled():
        return render_payment_required()

    error = None

    if request.method == "POST":
        name = request.form.get("name", "").strip()
        category = request.form.get("category", "").strip()
        description = request.form.get("description", "").strip()
        image = request.form.get("image", "").strip()

        try:
            price = Decimal(request.form.get("price", ""))
            if not price.is_finite() or price <= 0:
                raise ValueError
            if not name or not category:
                raise ValueError
        except (InvalidOperation, ValueError):
            error = "Enter a name, category, and a price greater than zero."

        if not error:
            database = get_db()
            cursor = database.cursor()
            cursor.execute("""
                INSERT INTO menu (name, category, description, price, image)
                VALUES (%s, %s, %s, %s, %s)
            """, (name, category, description, price, image))
            database.commit()
            cursor.close()

            invalidate_caches()
            return redirect(url_for("manage_menu"))

    return render_template("add_menu.html", error=error, photo_base=GITHUB_IMAGE_RAW, upload_enabled=photo_upload_enabled())


@app.route("/edit_menu/<int:item_id>", methods=["GET", "POST"])
@admin_required
def edit_menu(item_id):
    if not restaurant_menu_is_enabled():
        return render_payment_required()

    database = get_db()
    cursor = database.cursor(dictionary=True)
    error = None

    if request.method == "POST":
        name = request.form.get("name", "").strip()

        try:
            price = Decimal(request.form.get("price", ""))
            if not price.is_finite() or price <= 0 or not name:
                raise ValueError
        except (InvalidOperation, ValueError):
            error = "Enter a name and a price greater than zero."

        if not error:
            # name and price always change; category, description and image only
            # when the form sends them (older forms that don't are left alone).
            fields = ["name=%s", "price=%s"]
            values = [name, price]
            for column in ("category", "description", "image"):
                value = request.form.get(column)
                if value is not None:
                    fields.append(column + "=%s")
                    values.append(value.strip())
            values.append(item_id)
            cursor.execute(
                "UPDATE menu SET " + ", ".join(fields) + " WHERE id=%s",
                tuple(values)
            )
            database.commit()
            cursor.close()

            invalidate_caches()
            return redirect(url_for("manage_menu"))

    cursor.execute("SELECT * FROM menu WHERE id=%s", (item_id,))
    item = cursor.fetchone()
    cursor.close()

    if not item:
        item = {'id': item_id, 'name': 'Sample Dish', 'price': 500.00}

    return render_template("edit_menu.html", item=item, error=error, photo_base=GITHUB_IMAGE_RAW, upload_enabled=photo_upload_enabled())


@app.route("/delete_menu/<int:item_id>", methods=["POST"])
@admin_required
def delete_menu(item_id):
    if not restaurant_menu_is_enabled():
        return render_payment_required()

    try:
        database = get_db()
        cursor = database.cursor()
        cursor.execute("DELETE FROM menu WHERE id=%s", (item_id,))
        database.commit()
        cursor.close()
        invalidate_caches()
    except Exception:
        app.logger.exception("DELETE MENU ITEM FAILED")

    return redirect(url_for("manage_menu"))


if __name__ == '__main__':
    port = int(os.environ.get("PORT", 5000))
    debug_mode = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug_mode)