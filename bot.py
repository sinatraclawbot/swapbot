import returning
import os
import re
import hashlib
import hmac
import json
import queue
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from urllib.parse import parse_qsl
from zoneinfo import ZoneInfo
import telebot
import psycopg2
from psycopg2.extensions import TRANSACTION_STATUS_IDLE
from psycopg2.pool import ThreadedConnectionPool
from flask import Flask, jsonify, request
from telebot.types import (
    ReplyKeyboardMarkup,
    KeyboardButton,
    InlineKeyboardMarkup,
    InlineKeyboardButton,
    WebAppInfo,
)
from voicedate import group_contact, group_profile, handoff_code, publish_event, publish_invite, redeem_mate
from group_worker import (
    IS_STAGING,
    cleanup_archive_channels,
    create_order_group,
    delete_order_group,
    ensure_dispute_channel,
    ensure_gift_channel,
    ensure_withdrawal_channel,
    send_dispute_to_channel,
    send_gift_to_channel,
    send_withdrawal_to_channel,
)

BOT_TOKEN = os.getenv("STAGING_BOT_TOKEN" if IS_STAGING else "BOT_TOKEN")
DATABASE_URL = os.getenv("STAGING_DATABASE_URL" if IS_STAGING else "DATABASE_URL")
RENDER_EXTERNAL_URL = os.getenv("STAGING_EXTERNAL_URL" if IS_STAGING else "RENDER_EXTERNAL_URL")
ADMIN_CHANNEL_ID = None if IS_STAGING else os.getenv("ADMIN_CHANNEL_ID")
ANALYTICS_API_TOKEN = None if IS_STAGING else os.getenv("ANALYTICS_API_TOKEN")
ADMIN_TELEGRAM_ID_RAW = os.getenv("STAGING_ADMIN_TELEGRAM_ID" if IS_STAGING else "ADMIN_TELEGRAM_ID")
ADMIN_TELEGRAM_ID = int(ADMIN_TELEGRAM_ID_RAW) if ADMIN_TELEGRAM_ID_RAW else None
FULL_ADMIN_IDS = set() if IS_STAGING else {5411302547, 1287765735}
if ADMIN_TELEGRAM_ID is not None:
    FULL_ADMIN_IDS.add(ADMIN_TELEGRAM_ID)

if not BOT_TOKEN:
    raise RuntimeError("BOT_TOKEN is not set")
if not DATABASE_URL:
    raise RuntimeError("DATABASE_URL is not set")
if not RENDER_EXTERNAL_URL:
    raise RuntimeError("RENDER_EXTERNAL_URL is not set")

def signing_key_from_env(name):
    configured = os.getenv(name)
    if configured is None:
        return BOT_TOKEN.encode("utf-8")  # Legacy compatibility until cutover.
    if len(configured.encode("utf-8")) < 32 or configured == BOT_TOKEN:
        raise RuntimeError(f"{name} must be an independent random signing key")
    return configured.encode("utf-8")


WEBAPP_SIGNING_KEY = signing_key_from_env("WEBAPP_SIGNING_KEY")
ANALYTICS_SIGNING_KEY = signing_key_from_env("ANALYTICS_SIGNING_KEY")
if WEBAPP_SIGNING_KEY == ANALYTICS_SIGNING_KEY and WEBAPP_SIGNING_KEY != BOT_TOKEN.encode("utf-8"):
    raise RuntimeError("Mini App and analytics signing keys must be distinct")

WEBHOOK_HEADER_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET")
WEBHOOK_PATH_SECRET = os.getenv("TELEGRAM_WEBHOOK_PATH_SECRET") or hashlib.sha256(
    BOT_TOKEN.encode("utf-8")
).hexdigest()[:32]
WEBHOOK_URL = f"{RENDER_EXTERNAL_URL}/webhook/{WEBHOOK_PATH_SECRET}"
WHITELIST_PATH = os.path.join(os.path.dirname(__file__), "whitelist_hashes.txt")

bot = telebot.TeleBot(BOT_TOKEN)
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 7 * 1024 * 1024


@app.after_request
def protect_sensitive_responses(response):
    # Mini App launch links can carry bearer credentials while legacy clients
    # are supported. Keep them out of downstream referrers and shared caches.
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "no-store"
    return response


user_data = {}
admin_topups = {}
pending_disputes = {}
group_creation_queue = queue.Queue()
group_creation_pending = set()
group_creation_pending_lock = threading.Lock()
group_deletion_queue = queue.Queue()
dispute_channel_queue = queue.Queue()
gift_channel_queue = queue.Queue()
withdrawal_channel_queue = queue.Queue()
lead_dispatch_queue = queue.Queue()
voice_events = queue.Queue()
COMMISSION_RATE = Decimal("0.30")
LOW_BALANCE_THRESHOLD = Decimal("500.00")
LOW_BALANCE_REMINDER_INTERVAL_HOURS = 2
LOW_BALANCE_CHECK_INTERVAL_SECONDS = 300
LEAD_FOLLOWUP_DELAY_HOURS = 8
LEAD_FOLLOWUP_CHECK_INTERVAL_SECONDS = 300
ARCHIVE_CHANNEL_CLEANUP_INTERVAL_SECONDS = 21600
DATE_CREATOR_REWARD_CHECK_INTERVAL_SECONDS = 300
DATE_CREATOR_IMMEDIATE_RATE = Decimal("0.03")
DATE_CREATOR_CYCLE_RATE = Decimal("0.015")
DATE_CREATOR_LOYALTY_RATE = Decimal("0.02")
DB_POOL_MIN_CONNECTIONS = 1
DB_POOL_MAX_CONNECTIONS = 12
_db_pool = None
_db_pool_lock = threading.Lock()
BOT_TIMEZONE = ZoneInfo("Asia/Jerusalem")


def normalize_contact_phone(value):
    if re.fullmatch(r"M[0-9]{6,19}", str(value or "").strip()):
        return None
    digits = "".join(character for character in str(value or "") if character.isdigit())
    if digits.startswith("00"):
        digits = digits[2:]
    if digits.startswith("0") and len(digits) in (9, 10):
        digits = "972" + digits[1:]
    if digits.startswith("972") and len(digits) == 12:
        return digits
    return digits if len(digits) >= 8 else None


def contact_fingerprint(normalized_phone):
    if not normalized_phone:
        return None
    return hashlib.sha256(normalized_phone.encode("utf-8")).hexdigest()


def load_whitelisted_fingerprints():
    if IS_STAGING:
        return set()
    try:
        with open(WHITELIST_PATH, "r", encoding="utf-8") as whitelist_file:
            return sorted({line.strip() for line in whitelist_file if line.strip()})
    except FileNotFoundError:
        log("WHITELIST FILE NOT FOUND", WHITELIST_PATH)
        return []


def log(*args):
    print(*args, flush=True)


def answer_callback_safely(callback_id, text=None, show_alert=False):
    try:
        bot.answer_callback_query(callback_id, text=text, show_alert=show_alert)
        return True
    except Exception as e:
        log("CALLBACK ANSWER EXPIRED", repr(e))
        return False


class PooledConnection:
    def __init__(self, pool, connection):
        self._pool = pool
        self._connection = connection
        self._returned = False

    def __getattr__(self, name):
        return getattr(self._connection, name)

    def close(self):
        if self._returned:
            return
        self._returned = True
        close_connection = bool(self._connection.closed)
        if not close_connection:
            try:
                if self._connection.get_transaction_status() != TRANSACTION_STATUS_IDLE:
                    self._connection.rollback()
            except Exception:
                close_connection = True
        self._pool.putconn(self._connection, close=close_connection)


def get_conn():
    global _db_pool
    if _db_pool is None:
        with _db_pool_lock:
            if _db_pool is None:
                _db_pool = ThreadedConnectionPool(
                    DB_POOL_MIN_CONNECTIONS,
                    DB_POOL_MAX_CONNECTIONS,
                    dsn=DATABASE_URL,
                    connect_timeout=5,
                    application_name="swapbot",
                )
    return PooledConnection(_db_pool, _db_pool.getconn())


def ensure_balance_schema():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            ALTER TABLE masters
            ADD COLUMN IF NOT EXISTS balance NUMERIC(14, 2) NOT NULL DEFAULT 0,
            ADD COLUMN IF NOT EXISTS last_low_balance_reminder_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS last_circle_target_reminder_at TIMESTAMPTZ
            """
        )
        cur.execute(
            """
            ALTER TABLE orders
            ADD COLUMN IF NOT EXISTS paid_amount NUMERIC(14, 2),
            ADD COLUMN IF NOT EXISTS commission_amount NUMERIC(14, 2),
            ADD COLUMN IF NOT EXISTS master_balance_after NUMERIC(14, 2),
            ADD COLUMN IF NOT EXISTS accepted_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS meeting_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS lead_followup_reminded_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS dispute_comment TEXT,
            ADD COLUMN IF NOT EXISTS dispute_blacklisted BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS dispute_opened_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS gift_client_will_return BOOLEAN,
            ADD COLUMN IF NOT EXISTS voice_source TEXT,
            ADD COLUMN IF NOT EXISTS normalized_contact_phone TEXT,
            ADD COLUMN IF NOT EXISTS history_key TEXT,
            ADD COLUMN IF NOT EXISTS history_mate TEXT,
            ADD COLUMN IF NOT EXISTS history_whitelisted BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS is_returning_client BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS is_blacklisted_contact BOOLEAN NOT NULL DEFAULT FALSE,
            ADD COLUMN IF NOT EXISTS address_text TEXT,
            ADD COLUMN IF NOT EXISTS source TEXT NOT NULL DEFAULT 'Telegram Bot',
            ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS order_status_history (
                id BIGSERIAL PRIMARY KEY,
                order_id BIGINT NOT NULL,
                old_status TEXT,
                new_status TEXT NOT NULL,
                payment_status TEXT,
                actor_telegram_id BIGINT,
                actor_name TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_order_status_history_order
            ON order_status_history (order_id, created_at)
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_log (
                id BIGSERIAL PRIMARY KEY,
                actor_telegram_id BIGINT,
                actor_name TEXT,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT,
                old_value TEXT,
                new_value TEXT,
                details TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS app_settings (
                setting_key TEXT PRIMARY KEY,
                setting_value TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS cycle_progress_likes (
                telegram_id BIGINT PRIMARY KEY,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS cycle_participants (
                telegram_id BIGINT NOT NULL,
                cycle_start TIMESTAMPTZ NOT NULL,
                cycle_end TIMESTAMPTZ NOT NULL,
                source TEXT NOT NULL,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                joined_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (telegram_id, cycle_start)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS circle_creation_requests (
                id BIGSERIAL PRIMARY KEY,
                telegram_id BIGINT NOT NULL,
                cycle_start TIMESTAMPTZ NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE (telegram_id, cycle_start)
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS cycle_personal_targets (
                telegram_id BIGINT NOT NULL,
                target_cycle_start TIMESTAMPTZ NOT NULL,
                target_cycle_end TIMESTAMPTZ NOT NULL,
                target_amount NUMERIC(14, 2) NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (telegram_id, target_cycle_start),
                CONSTRAINT cycle_personal_target_positive CHECK (target_amount > 0)
            )
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_cycle_personal_targets_cycle
            ON cycle_personal_targets (target_cycle_start, target_cycle_end)
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS date_creator_wallets (
                telegram_id BIGINT PRIMARY KEY,
                available_balance NUMERIC(14, 2) NOT NULL DEFAULT 0,
                first_confirmed_value_at TIMESTAMPTZ,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS date_creator_rewards (
                order_id BIGINT PRIMARY KEY,
                creator_telegram_id BIGINT NOT NULL,
                value_amount NUMERIC(14, 2) NOT NULL,
                immediate_reward NUMERIC(14, 2) NOT NULL,
                cycle_reward NUMERIC(14, 2) NOT NULL,
                loyalty_reward NUMERIC(14, 2) NOT NULL,
                cycle_start TIMESTAMPTZ NOT NULL,
                cycle_end TIMESTAMPTZ NOT NULL,
                cycle_status TEXT NOT NULL DEFAULT 'FROZEN',
                loyalty_status TEXT NOT NULL DEFAULT 'FROZEN',
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_date_creator_rewards_cycle
            ON date_creator_rewards (cycle_end, cycle_status)
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS date_creator_withdrawals (
                id BIGSERIAL PRIMARY KEY,
                creator_telegram_id BIGINT NOT NULL,
                amount NUMERIC(14, 2) NOT NULL,
                status TEXT NOT NULL DEFAULT 'PENDING',
                requested_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                reviewed_at TIMESTAMPTZ,
                reviewed_by_telegram_id BIGINT,
                reviewed_by_name TEXT
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS personas (
                id BIGSERIAL PRIMARY KEY,
                name TEXT NOT NULL,
                hair_color TEXT,
                age INTEGER,
                photo_1 BYTEA,
                photo_1_mime TEXT,
                photo_2 BYTEA,
                photo_2_mime TEXT,
                created_by_telegram_id BIGINT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                CONSTRAINT personas_age_range CHECK (age IS NULL OR age BETWEEN 18 AND 99)
            )
            """
        )
        cur.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_personas_name_lower
            ON personas ((LOWER(name)))
            """
        )
        cur.execute(
            """
            ALTER TABLE personas
            ADD COLUMN IF NOT EXISTS attitude TEXT
            """
        )
        for persona_name in PERSONA_OPTIONS.values():
            cur.execute(
                """
                INSERT INTO personas (name)
                SELECT %s
                WHERE NOT EXISTS (
                    SELECT 1 FROM personas WHERE LOWER(name) = LOWER(%s)
                )
                """,
                (persona_name, persona_name),
            )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS client_blacklist (
                client_telegram_id BIGINT PRIMARY KEY,
                client_username TEXT,
                reason TEXT NOT NULL,
                order_id BIGINT,
                added_by_telegram_id BIGINT,
                added_by_name TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute("""
            ALTER TABLE personas ADD COLUMN IF NOT EXISTS owner_telegram_id BIGINT;
            CREATE TABLE IF NOT EXISTS persona_value_rewards (
                order_id BIGINT PRIMARY KEY,
                owner_telegram_id BIGINT NOT NULL,
                reward_amount NUMERIC(14, 2) NOT NULL
            );
            WITH migration AS (
                INSERT INTO app_settings (setting_key, setting_value)
                VALUES ('persona_owners_v1', '5411302547')
                ON CONFLICT DO NOTHING RETURNING 1
            )
            UPDATE personas SET owner_telegram_id=5411302547
            WHERE LOWER(BTRIM(name)) <> 'personal'
              AND EXISTS (SELECT 1 FROM migration);
        """)
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS known_clients (
                client_fingerprint TEXT PRIMARY KEY,
                first_seen_order_id BIGINT,
                source TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS blacklisted_contacts (
                client_fingerprint TEXT PRIMARY KEY,
                reason TEXT NOT NULL,
                order_id BIGINT,
                added_by_telegram_id BIGINT,
                added_by_name TEXT,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """
        )
        cur.execute(
            """
            SELECT cb.reason, cb.order_id, cb.added_by_telegram_id, cb.added_by_name,
                   o.normalized_contact_phone, o.contact_text
            FROM client_blacklist cb
            JOIN orders o ON o.id = cb.order_id
            WHERE cb.is_active = TRUE
            """
        )
        for reason, order_id, added_by_id, added_by_name, normalized_phone, contact_text in cur.fetchall():
            fingerprint = contact_fingerprint(
                normalized_phone or normalize_contact_phone(contact_text)
            )
            if fingerprint:
                cur.execute(
                    """
                    INSERT INTO blacklisted_contacts (
                        client_fingerprint, reason, order_id,
                        added_by_telegram_id, added_by_name, is_active, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, TRUE, NOW())
                    ON CONFLICT (client_fingerprint) DO NOTHING
                    """,
                    (fingerprint, reason, order_id, added_by_id, added_by_name),
                )
        whitelisted_fingerprints = load_whitelisted_fingerprints()
        if whitelisted_fingerprints:
            cur.executemany(
                """
                INSERT INTO known_clients (client_fingerprint, source)
                VALUES (%s, 'Historical whitelist')
                ON CONFLICT (client_fingerprint) DO NOTHING
                """,
                [(fingerprint,) for fingerprint in whitelisted_fingerprints],
            )
        cur.execute(
            """
            UPDATE orders
            SET profile_name = 'Masha Body2Body'
            WHERE profile_name = 'Masha Tantra'
            """
        )
        cur.execute(
            """
            UPDATE orders
            SET profile_name = 'Shibari BDSM'
            WHERE profile_name = 'Shibari Fetish'
            """
        )
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES ('statistics_started_at_gift_v1', NOW()::TEXT)
            ON CONFLICT (setting_key) DO NOTHING
            """
        )
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES ('lead_reminders_started_at_v1', NOW()::TEXT)
            ON CONFLICT (setting_key) DO NOTHING
            """
        )
        cur.execute(
            """
            INSERT INTO order_status_history (
                order_id, old_status, new_status, payment_status, actor_name
            )
            SELECT id, NULL, COALESCE(order_status, status, 'NEW'), payment_status, 'Migration'
            FROM orders o
            WHERE NOT EXISTS (
                SELECT 1 FROM order_status_history h WHERE h.order_id = o.id
            )
            """
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()


def notify_admin(text: str):
    if not ADMIN_CHANNEL_ID:
        log("ADMIN_CHANNEL_ID NOT SET")
        return
    try:
        bot.send_message(ADMIN_CHANNEL_ID, text)
        log("ADMIN NOTIFIED", text[:80])
    except Exception as e:
        log("ADMIN NOTIFY ERROR", repr(e))


def is_admin(user_id: int):
    return user_id in FULL_ADMIN_IDS


def actor_name(user):
    if not user:
        return "System"
    username = getattr(user, "username", None)
    full_name = " ".join(
        part for part in [getattr(user, "first_name", None), getattr(user, "last_name", None)] if part
    )
    return f"@{username}" if username else (full_name or str(getattr(user, "id", "Unknown")))


def add_audit(
    cur,
    actor_id,
    actor_display,
    action,
    entity_type,
    entity_id=None,
    old_value=None,
    new_value=None,
    details=None,
):
    cur.execute(
        """
        INSERT INTO audit_log (
            actor_telegram_id, actor_name, action, entity_type,
            entity_id, old_value, new_value, details
        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            actor_id,
            actor_display,
            action,
            entity_type,
            str(entity_id) if entity_id is not None else None,
            str(old_value) if old_value is not None else None,
            str(new_value) if new_value is not None else None,
            details,
        ),
    )


def add_status_history(cur, order_id, old_status, new_status, payment_status, user=None):
    cur.execute(
        """
        INSERT INTO order_status_history (
            order_id, old_status, new_status, payment_status,
            actor_telegram_id, actor_name
        ) VALUES (%s, %s, %s, %s, %s, %s)
        """,
        (
            order_id,
            old_status,
            new_status,
            payment_status,
            getattr(user, "id", None),
            actor_name(user),
        ),
    )


def correct_gift_amount(order_id, new_amount, actor_id=None, actor_display="System"):
    new_amount = Decimal(new_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if new_amount <= 0:
        raise ValueError("Value amount must be greater than zero")

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT paid_amount, commission_amount, master_telegram_id,
                   payment_status, order_status, client_telegram_id
            FROM orders
            WHERE id = %s
            FOR UPDATE
            """,
            (order_id,),
        )
        order = cur.fetchone()
        if not order:
            raise ValueError("Date request not found")

        old_amount, old_commission, master_id, payment_status, order_status, creator_id = order
        if payment_status not in ("GIFT", "PAID"):
            raise ValueError("Value has not been recorded for this request")
        if master_id is None:
            raise ValueError("No Swapper is assigned to this request")

        old_amount = Decimal(old_amount or 0).quantize(Decimal("0.01"))
        old_commission = Decimal(old_commission or 0).quantize(Decimal("0.01"))
        new_commission = (new_amount * COMMISSION_RATE).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if (
            actor_id is None
            and old_amount == new_amount
            and old_commission == new_commission
            and payment_status == "GIFT"
        ):
            return {
                "old_amount": old_amount,
                "new_amount": new_amount,
                "old_commission": old_commission,
                "new_commission": new_commission,
                "balance_adjustment": Decimal("0"),
                "new_balance": None,
                "master_id": master_id,
            }
        balance_adjustment = old_commission - new_commission

        cur.execute(
            """
            UPDATE masters
            SET balance = balance + %s
            WHERE telegram_id = %s
            RETURNING balance
            """,
            (balance_adjustment, master_id),
        )
        balance_row = cur.fetchone()
        if not balance_row:
            raise ValueError("Swapper account not found")
        new_balance = balance_row[0]
        old_balance = Decimal(new_balance) - balance_adjustment

        cur.execute(
            """
            UPDATE orders
            SET payment_status = 'GIFT',
                paid_amount = %s,
                commission_amount = %s,
                master_balance_after = %s
            WHERE id = %s
            """,
            (new_amount, new_commission, new_balance, order_id),
        )
        adjust_date_creator_reward(
            cur, order_id, new_amount, actor_id, actor_display
        )
        update_persona_value_reward(cur, order_id, new_amount, actor_id, actor_display)
        cur.execute(
            """
            INSERT INTO order_status_history (
                order_id, old_status, new_status, payment_status,
                actor_telegram_id, actor_name
            ) VALUES (%s, %s, %s, 'GIFT', %s, %s)
            """,
            (order_id, order_status, order_status, actor_id, actor_display),
        )
        add_audit(
            cur, actor_id, actor_display, "EDIT_GIFT", "order", order_id,
            old_amount, new_amount,
            f"commission={old_commission}->{new_commission}; balance_adjustment={balance_adjustment}",
        )
        add_audit(
            cur, actor_id, actor_display, "GIFT_BALANCE_CORRECTION",
            "master_balance", master_id, old_balance, new_balance,
            f"order_id={order_id}; adjustment={balance_adjustment}",
        )
        conn.commit()
        return {
            "old_amount": old_amount,
            "new_amount": new_amount,
            "old_commission": old_commission,
            "new_commission": new_commission,
            "balance_adjustment": balance_adjustment,
            "new_balance": new_balance,
            "master_id": master_id,
        }
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def apply_order_904_duplicate_charge_fix():
    """Refund the duplicate 3000/1000 Value charge once after #904 is normalized to 1500."""
    correction_key = "order_904_duplicate_charge_refund_v1"
    refund = Decimal("900.00")
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT 1 FROM app_settings WHERE setting_key = %s",
            (correction_key,),
        )
        if cur.fetchone():
            return False

        cur.execute(
            """
            SELECT master_telegram_id, paid_amount, commission_amount, payment_status
            FROM orders
            WHERE id = 904
            FOR UPDATE
            """
        )
        order = cur.fetchone()
        if not order:
            raise ValueError("Date request #904 not found")
        master_id, gift_amount, commission, payment_status = order
        if (
            payment_status != "GIFT"
            or Decimal(gift_amount or 0) != Decimal("1500.00")
            or Decimal(commission or 0) != Decimal("450.00")
        ):
            raise ValueError("Date request #904 is not normalized to Value 1500 / fee 450")

        cur.execute(
            "SELECT balance FROM masters WHERE telegram_id = %s FOR UPDATE",
            (master_id,),
        )
        balance_row = cur.fetchone()
        if not balance_row:
            raise ValueError("Swapper account for #904 not found")
        old_balance = Decimal(balance_row[0])
        new_balance = old_balance + refund

        cur.execute(
            "UPDATE masters SET balance = %s WHERE telegram_id = %s",
            (new_balance, master_id),
        )
        cur.execute(
            "UPDATE orders SET master_balance_after = %s WHERE id = 904",
            (new_balance,),
        )
        add_audit(
            cur,
            None,
            "System correction requested by admin",
            "DUPLICATE_GIFT_REFUND",
            "master_balance",
            master_id,
            old_balance,
            new_balance,
            "order_id=904; refund=900.00; duplicate Value entries were 3000 and 1000",
        )
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (%s, NOW()::TEXT)
            """,
            (correction_key,),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def remove_swapper_8649754773_once():
    correction_key = "remove_swapper_8649754773_v1"
    master_id = 8649754773
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT 1 FROM app_settings WHERE setting_key = %s",
            (correction_key,),
        )
        if cur.fetchone():
            return False

        cur.execute(
            """
            SELECT balance, is_active, is_online
            FROM masters
            WHERE telegram_id = %s
            FOR UPDATE
            """,
            (master_id,),
        )
        row = cur.fetchone()
        if not row:
            raise ValueError(f"Swapper {master_id} not found")

        balance, was_active, was_online = row
        cur.execute(
            """
            UPDATE masters
            SET is_active = FALSE,
                is_online = FALSE
            WHERE telegram_id = %s
            """,
            (master_id,),
        )
        add_audit(
            cur,
            None,
            "System removal requested by admin",
            "REMOVE_SWAPPER",
            "master",
            master_id,
            f"active={was_active}; online={was_online}; balance={balance}",
            f"active=False; online=False; balance={balance}",
            "Removed from active Swappers; historical orders and financial records preserved",
        )
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (%s, NOW()::TEXT)
            """,
            (correction_key,),
        )
        conn.commit()
        return True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def parse_admin_balance_command(message, command_name):
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return None

    parts = message.text.split()
    if len(parts) != 3:
        bot.send_message(message.chat.id, f"Usage: /{command_name} MASTER_ID AMOUNT")
        return None

    try:
        master_id = int(parts[1])
        amount = Decimal(parts[2].replace(",", ".")).quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP,
        )
    except (ValueError, InvalidOperation):
        bot.send_message(message.chat.id, "MASTER_ID or AMOUNT is invalid")
        return None

    return master_id, amount


def main_menu(user_id=None, mate_code=None):
    markup = ReplyKeyboardMarkup(resize_keyboard=True)
    persona_token = create_webapp_access_token(user_id, 7 * 24 * 60 * 60) if user_id else ""
    if mate_code:
        markup.add(KeyboardButton(
            "Swap · Mate",
            web_app=WebAppInfo(url=f"{RENDER_EXTERNAL_URL.rstrip('/')}/create-date?vd={mate_code}"),
        ))
    markup.add(
        KeyboardButton(
            "Swap",
            web_app=WebAppInfo(url=f"{RENDER_EXTERNAL_URL.rstrip('/')}/create-date"),
        )
    )
    markup.add(
        KeyboardButton(
            "Create Persona",
            web_app=WebAppInfo(
                url=f"{RENDER_EXTERNAL_URL.rstrip('/')}/create-persona?token={persona_token}"
            ),
        )
    )
    markup.add(
        KeyboardButton(
            "💼 My Wallet",
            web_app=WebAppInfo(
                url=f"{RENDER_EXTERNAL_URL.rstrip('/')}/wallet?token={persona_token}"
            ),
        )
    )
    if user_id is None or not is_cycle_participant(user_id):
        markup.add(KeyboardButton("➕ Create Circle"))
    if user_id is not None and is_admin(user_id):
        markup.add(KeyboardButton("Admin Panel"))
    return markup


def send_main_menu(chat_id: int, text: str):
    bot.send_message(chat_id, text, reply_markup=main_menu(chat_id))


@bot.message_handler(func=lambda message: message.text in ("Statistics", "Lead History"))
def replace_removed_menu_buttons(message):
    send_main_menu(
        message.chat.id,
        "✅ Menu updated. Statistics and Lead History were removed.",
    )


def send_cycle_progress_button(chat_id: int):
    if not is_cycle_participant(chat_id):
        keyboard = InlineKeyboardMarkup()
        keyboard.add(
            InlineKeyboardButton("➕ Create Circle", callback_data="create_circle_request")
        )
        bot.send_message(
            chat_id,
            "🔒 Circle 1 is private. Create your own Circle or request access:",
            reply_markup=keyboard,
        )
        return
    access_token = create_webapp_access_token(chat_id, 7 * 24 * 60 * 60)
    keyboard = InlineKeyboardMarkup()
    keyboard.add(
        InlineKeyboardButton(
            "🎯 Open My Target",
            web_app=WebAppInfo(
                url=(
                    f"{RENDER_EXTERNAL_URL.rstrip('/')}/cycle-progress"
                    f"?token={access_token}"
                )
            ),
        )
    )
    bot.send_message(
        chat_id,
        "⚡ Follow the shared Value target for Circle 1 (8→8):",
        reply_markup=keyboard,
    )


def submit_circle_creation_request(user, chat_id):
    cycle_start, _ = date_creator_cycle_bounds()
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO circle_creation_requests (telegram_id, cycle_start)
            VALUES (%s, %s)
            ON CONFLICT (telegram_id, cycle_start) DO NOTHING
            RETURNING id
            """,
            (user.id, cycle_start),
        )
        created = cur.fetchone() is not None
        if created:
            add_audit(
                cur,
                user.id,
                actor_name(user),
                "REQUEST_CREATE_CIRCLE",
                "cycle",
                cycle_start.date().isoformat(),
                None,
                "PENDING",
                "User is not a participant in the private Circle",
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
    if created:
        username = f"@{user.username}" if getattr(user, "username", None) else "—"
        notify_admin(
            f"➕ Create Circle request\n"
            f"User: {actor_name(user)}\n"
            f"Username: {username}\n"
            f"Telegram ID: {user.id}\n"
            f"Cycle: {cycle_start.strftime('%d %b %Y')}"
        )
        send_main_menu(chat_id, "✅ Create Circle request sent to the admins.")
    else:
        send_main_menu(chat_id, "⏳ Your Create Circle request is already pending.")


@bot.message_handler(func=lambda message: message.text == "➕ Create Circle")
def create_circle_request_message(message):
    if is_cycle_participant(message.from_user.id):
        send_main_menu(message.chat.id, "You already have access to Circle 1.")
        return
    submit_circle_creation_request(message.from_user, message.chat.id)


@bot.callback_query_handler(func=lambda call: call.data == "create_circle_request")
def create_circle_request_callback(call):
    if is_cycle_participant(call.from_user.id):
        bot.answer_callback_query(call.id, "You already have access to Circle 1")
        send_cycle_progress_button(call.message.chat.id)
        return
    bot.answer_callback_query(call.id, "Request sent")
    submit_circle_creation_request(call.from_user, call.message.chat.id)


def start_swap_from_chat(message):
    if IS_STAGING or message.chat.type != "private" or message.chat.id != message.from_user.id:
        return False
    code = handoff_code(message.text, message.from_user.id)
    if not code:
        return False
    bot.send_message(
        message.chat.id,
        "Нажмите «Swap · Mate» на клавиатуре, чтобы открыть форму с контактом из Voice. "
        "Ссылка действует 5 минут и заполняет Mate один раз.",
        reply_markup=main_menu(message.from_user.id, mate_code=code),
    )
    return True


def cancel_pending_flow_for_command(message):
    text = (getattr(message, "text", None) or "").strip()
    if not text.startswith("/"):
        return False
    try:
        bot.clear_step_handler_by_chat_id(message.chat.id)
    except Exception as error:
        log("CLEAR STEP HANDLER ERROR", message.chat.id, repr(error))
    command = text.split()[0].split("@", 1)[0].lower()
    if command == "/start":
        if start_swap_from_chat(message):
            return True
        send_main_menu(message.chat.id, "Welcome. Tap 'Swap'")
        send_cycle_progress_button(message.chat.id)
    elif command in ("/cancel", "/menu"):
        send_main_menu(message.chat.id, "✅ Previous action cancelled.")
    else:
        send_main_menu(
            message.chat.id,
            "✅ Previous action cancelled. Send your command once more.",
        )
    return True


def broadcast_cycle_progress_invitation():
    """Send the launch invitation once; invoked only after explicit confirmation."""
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='cycle_progress_broadcast_v1'"
        )
        if cur.fetchone():
            log("CYCLE PROGRESS BROADCAST", "already completed")
            return
        cur.execute(
            """
            SELECT telegram_id FROM masters WHERE is_active = TRUE
            UNION
            SELECT client_telegram_id FROM orders WHERE client_telegram_id IS NOT NULL
            UNION
            SELECT telegram_id FROM date_creator_wallets
            """
        )
        recipient_ids = {int(row[0]) for row in cur.fetchall() if row[0]}
        recipient_ids.update(FULL_ADMIN_IDS)
    finally:
        cur.close()
        conn.close()

    sent = 0
    failed = 0
    for user_id in sorted(recipient_ids):
        try:
            access_token = create_webapp_access_token(user_id, 7 * 24 * 60 * 60)
            keyboard = InlineKeyboardMarkup()
            keyboard.add(
                InlineKeyboardButton(
                    "🎯 Check Cycle Progress",
                    web_app=WebAppInfo(
                        url=(
                            f"{RENDER_EXTERNAL_URL.rstrip('/')}/cycle-progress"
                            f"?token={access_token}"
                        )
                    ),
                )
            )
            bot.send_message(
                user_id,
                "🚀 We made something cool!\n\n"
                "Open the new Cycle Progress to follow our shared 8→8 Value target "
                "live. If you like it, tap ❤️ Like inside the Mini App!",
                reply_markup=keyboard,
            )
            sent += 1
        except Exception as error:
            failed += 1
            log("CYCLE PROGRESS BROADCAST USER ERROR", user_id, repr(error))
        time.sleep(0.06)

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES ('cycle_progress_broadcast_v1', %s)
            ON CONFLICT (setting_key) DO NOTHING
            """,
            (json.dumps({"sent": sent, "failed": failed, "at": datetime.now(BOT_TIMEZONE).isoformat()}),),
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()
    log("CYCLE PROGRESS BROADCAST COMPLETE", f"sent={sent}", f"failed={failed}")


def broadcast_cycle_balance_sprint():
    """Send the requested one-time personalized cycle update to funded creators."""
    broadcast_key = "cycle_balance_sprint_2026_11_03_v1"
    cycle_start, cycle_end = date_creator_cycle_bounds()
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (%s, %s)
            ON CONFLICT (setting_key) DO NOTHING
            RETURNING setting_key
            """,
            (broadcast_key, json.dumps({"status": "sending"})),
        )
        if not cur.fetchone():
            conn.rollback()
            log("CYCLE BALANCE SPRINT", "already sent or in progress")
            return
        conn.commit()

        cur.execute(
            """
            SELECT COALESCE(SUM(o.paid_amount), 0), COUNT(*)
            FROM orders o
            WHERE UPPER(COALESCE(o.payment_status, '')) IN ('GIFT', 'PAID')
              AND COALESCE((
                  SELECT MIN(h.created_at)
                  FROM order_status_history h
                  WHERE h.order_id=o.id
                    AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
              ), o.created_at) >= %s
              AND COALESCE((
                  SELECT MIN(h.created_at)
                  FROM order_status_history h
                  WHERE h.order_id=o.id
                    AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
              ), o.created_at) < %s
            """,
            (cycle_start, cycle_end),
        )
        current_value, value_dates = cur.fetchone()
        cur.execute(
            """
            SELECT setting_value
            FROM app_settings
            WHERE setting_key='date_creator_cycle_limit_v1'
            """
        )
        target_row = cur.fetchone()
        cur.execute(
            """
            SELECT
                w.telegram_id,
                w.available_balance,
                COALESCE(SUM(r.cycle_reward) FILTER (WHERE r.cycle_status='FROZEN'), 0),
                COALESCE(SUM(r.loyalty_reward) FILTER (WHERE r.loyalty_status='FROZEN'), 0),
                COALESCE(SUM(r.value_amount) FILTER (
                    WHERE r.cycle_start=%s AND r.cycle_end=%s
                ), 0)
            FROM date_creator_wallets w
            LEFT JOIN date_creator_rewards r ON r.creator_telegram_id=w.telegram_id
            GROUP BY w.telegram_id, w.available_balance
            HAVING w.available_balance <> 0
                OR COALESCE(SUM(r.cycle_reward) FILTER (WHERE r.cycle_status='FROZEN'), 0) <> 0
                OR COALESCE(SUM(r.loyalty_reward) FILTER (WHERE r.loyalty_status='FROZEN'), 0) <> 0
            ORDER BY w.telegram_id
            """,
            (cycle_start, cycle_end),
        )
        recipients = cur.fetchall()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    current_value = Decimal(current_value or 0)
    try:
        target_value = Decimal(target_row[0]) if target_row else Decimal("0")
    except (InvalidOperation, ValueError):
        target_value = Decimal("0")
    remaining = max(Decimal("0"), target_value - current_value)
    percent = (
        (current_value / target_value * Decimal("100"))
        if target_value > 0 else Decimal("0")
    )
    now = datetime.now(BOT_TIMEZONE)
    seconds_left = max(0, int((cycle_end - now).total_seconds()))
    days_left, day_remainder = divmod(seconds_left, 86400)
    hours_left = day_remainder // 3600
    fractional_days = Decimal(str(seconds_left / 86400)) if seconds_left else Decimal("0")
    daily_needed = (
        remaining / fractional_days
        if remaining > 0 and fractional_days > 0 else Decimal("0")
    )
    target_text = format_money(target_value) if target_value > 0 else "Not set"
    sent = 0
    failed = 0
    for creator_id, available, cycle_frozen, loyalty_frozen, personal_value in recipients:
        try:
            access_token = create_webapp_access_token(creator_id, 7 * 24 * 60 * 60)
            keyboard = InlineKeyboardMarkup()
            keyboard.add(
                InlineKeyboardButton(
                    "🎯 Open Live Cycle Progress",
                    web_app=WebAppInfo(
                        url=(
                            f"{RENDER_EXTERNAL_URL.rstrip('/')}/cycle-progress"
                            f"?token={access_token}"
                        )
                    ),
                )
            )
            bot.send_message(
                creator_id,
                f"⚡ <b>8→8 CYCLE · FINAL SPRINT</b> ⚡\n\n"
                f"👛 <b>Your wallet</b>\n"
                f"✅ Available: <b>{format_money(available)} LP</b>\n"
                f"🧉 Cycle bonus frozen: <b>{format_money(cycle_frozen)} LP</b>\n"
                f"⏳ 90-day reward frozen: <b>{format_money(loyalty_frozen)} LP</b>\n"
                f"🎁 Your Value this cycle: <b>{format_money(personal_value)} LP</b>\n\n"
                f"🎯 <b>Team target</b>\n"
                f"📈 Progress: <b>{format_money(current_value)} / {target_text} LP</b>\n"
                f"🔥 Complete: <b>{percent.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%</b>\n"
                f"💰 Still needed: <b>{format_money(remaining)} LP</b>\n"
                f"📊 Needed pace: <b>{format_money(daily_needed)} LP/day</b>\n"
                f"⏱ Time left: <b>{days_left}d {hours_left}h</b> · until "
                f"{cycle_end.strftime('%d %b, %H:%M')}\n"
                f"💎 Confirmed Value Swaps: <b>{int(value_dates or 0)}</b>\n\n"
                "🚀 <b>Time to push!</b> Every confirmed Value now moves the whole team "
                "closer to the finish. Let’s make these last days count! 🔥",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            sent += 1
        except Exception as error:
            failed += 1
            log("CYCLE BALANCE SPRINT USER ERROR", creator_id, repr(error))
        time.sleep(0.06)

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            UPDATE app_settings
            SET setting_value=%s
            WHERE setting_key=%s
            """,
            (
                json.dumps({
                    "status": "completed",
                    "sent": sent,
                    "failed": failed,
                    "at": datetime.now(BOT_TIMEZONE).isoformat(),
                }),
                broadcast_key,
            ),
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()
    log("CYCLE BALANCE SPRINT COMPLETE", f"sent={sent}", f"failed={failed}")


def run_cycle_balance_sprint_broadcast():
    try:
        broadcast_cycle_balance_sprint()
    except Exception as error:
        log("CYCLE BALANCE SPRINT ERROR", repr(error))
        notify_admin(f"❌ CYCLE BALANCE SPRINT ERROR: {repr(error)}")


def broadcast_swapper_admin_cycle_sprint():
    """Send the requested follow-up to funded Swappers and every admin once."""
    broadcast_key = "cycle_sprint_swappers_admins_2026_11_03_v1"
    cycle_start, cycle_end = date_creator_cycle_bounds()
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (%s, %s)
            ON CONFLICT (setting_key) DO NOTHING
            RETURNING setting_key
            """,
            (broadcast_key, json.dumps({"status": "sending"})),
        )
        if not cur.fetchone():
            conn.rollback()
            log("SWAPPER ADMIN CYCLE SPRINT", "already sent or in progress")
            return
        conn.commit()
        cur.execute(
            """
            SELECT COALESCE(SUM(o.paid_amount), 0), COUNT(*)
            FROM orders o
            WHERE UPPER(COALESCE(o.payment_status, '')) IN ('GIFT', 'PAID')
              AND COALESCE((
                  SELECT MIN(h.created_at) FROM order_status_history h
                  WHERE h.order_id=o.id
                    AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
              ), o.created_at) >= %s
              AND COALESCE((
                  SELECT MIN(h.created_at) FROM order_status_history h
                  WHERE h.order_id=o.id
                    AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
              ), o.created_at) < %s
            """,
            (cycle_start, cycle_end),
        )
        current_value, value_dates = cur.fetchone()
        cur.execute(
            "SELECT setting_value FROM app_settings "
            "WHERE setting_key='date_creator_cycle_limit_v1'"
        )
        target_row = cur.fetchone()
        cur.execute(
            """
            SELECT
                m.telegram_id,
                m.balance,
                COALESCE(SUM(o.paid_amount), 0)
            FROM masters m
            LEFT JOIN orders o
              ON o.master_telegram_id=m.telegram_id
             AND UPPER(COALESCE(o.payment_status, '')) IN ('GIFT', 'PAID')
             AND COALESCE((
                 SELECT MIN(h.created_at) FROM order_status_history h
                 WHERE h.order_id=o.id
                   AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
             ), o.created_at) >= %s
             AND COALESCE((
                 SELECT MIN(h.created_at) FROM order_status_history h
                 WHERE h.order_id=o.id
                   AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
             ), o.created_at) < %s
            WHERE m.is_active=TRUE AND m.balance <> 0
            GROUP BY m.telegram_id, m.balance
            ORDER BY m.telegram_id
            """,
            (cycle_start, cycle_end),
        )
        recipients = {
            int(telegram_id): {
                "balance": Decimal(balance or 0),
                "personal_value": Decimal(personal_value or 0),
                "admin": int(telegram_id) in FULL_ADMIN_IDS,
            }
            for telegram_id, balance, personal_value in cur.fetchall()
        }
        for admin_id in FULL_ADMIN_IDS:
            recipients.setdefault(
                int(admin_id),
                {"balance": None, "personal_value": Decimal("0"), "admin": True},
            )["admin"] = True
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    current_value = Decimal(current_value or 0)
    try:
        target_value = Decimal(target_row[0]) if target_row else Decimal("0")
    except (InvalidOperation, ValueError):
        target_value = Decimal("0")
    remaining = max(Decimal("0"), target_value - current_value)
    percent = (
        current_value / target_value * Decimal("100")
        if target_value > 0 else Decimal("0")
    )
    seconds_left = max(0, int((cycle_end - datetime.now(BOT_TIMEZONE)).total_seconds()))
    days_left, day_remainder = divmod(seconds_left, 86400)
    hours_left = day_remainder // 3600
    fractional_days = Decimal(str(seconds_left / 86400)) if seconds_left else Decimal("0")
    daily_needed = (
        remaining / fractional_days
        if remaining > 0 and fractional_days > 0 else Decimal("0")
    )
    target_text = format_money(target_value) if target_value > 0 else "Not set"
    sent = 0
    failed = 0
    for user_id, details in sorted(recipients.items()):
        try:
            access_token = create_webapp_access_token(user_id, 7 * 24 * 60 * 60)
            keyboard = InlineKeyboardMarkup()
            keyboard.add(
                InlineKeyboardButton(
                    "🎯 Open Live Cycle Progress",
                    web_app=WebAppInfo(
                        url=(
                            f"{RENDER_EXTERNAL_URL.rstrip('/')}/cycle-progress"
                            f"?token={access_token}"
                        )
                    ),
                )
            )
            if details["balance"] is None:
                personal_section = "🛡 <b>Admin team overview</b>"
            else:
                personal_section = (
                    f"🔄 <b>Your Swapper wallet</b>\n"
                    f"💼 Balance: <b>{format_money(details['balance'])} LP</b>\n"
                    f"🎁 Your Value this cycle: "
                    f"<b>{format_money(details['personal_value'])} LP</b>"
                )
                if details["admin"]:
                    personal_section += "\n🛡 Admin access: <b>YES</b>"
            bot.send_message(
                user_id,
                f"⚡ <b>8→8 CYCLE · FINAL SPRINT</b> ⚡\n\n"
                f"{personal_section}\n\n"
                f"🎯 <b>Team target</b>\n"
                f"📈 Progress: <b>{format_money(current_value)} / {target_text} LP</b>\n"
                f"🔥 Complete: <b>{percent.quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)}%</b>\n"
                f"💰 Still needed: <b>{format_money(remaining)} LP</b>\n"
                f"📊 Needed pace: <b>{format_money(daily_needed)} LP/day</b>\n"
                f"⏱ Time left: <b>{days_left}d {hours_left}h</b> · until "
                f"{cycle_end.strftime('%d %b, %H:%M')}\n"
                f"💎 Confirmed Value Swaps: <b>{int(value_dates or 0)}</b>\n\n"
                "🚀 <b>Let’s push!</b> Every confirmed Value matters. "
                "The finish line is close — time to turn up the pace! 🔥",
                parse_mode="HTML",
                reply_markup=keyboard,
            )
            sent += 1
        except Exception as error:
            failed += 1
            log("SWAPPER ADMIN CYCLE SPRINT USER ERROR", user_id, repr(error))
        time.sleep(0.06)

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE app_settings SET setting_value=%s WHERE setting_key=%s",
            (
                json.dumps({
                    "status": "completed",
                    "sent": sent,
                    "failed": failed,
                    "at": datetime.now(BOT_TIMEZONE).isoformat(),
                }),
                broadcast_key,
            ),
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()
    log("SWAPPER ADMIN CYCLE SPRINT COMPLETE", f"sent={sent}", f"failed={failed}")


def run_swapper_admin_cycle_sprint_broadcast():
    try:
        broadcast_swapper_admin_cycle_sprint()
    except Exception as error:
        log("SWAPPER ADMIN CYCLE SPRINT ERROR", repr(error))
        notify_admin(f"❌ SWAPPER ADMIN CYCLE SPRINT ERROR: {repr(error)}")


def request_mate(chat_id, order_id=None):
    # The stored Telegram group is authoritative. Do not trust a forwarded button.
    if IS_STAGING or not re.fullmatch(r"-100[0-9]+", str(chat_id)):
        return None
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute(
            """SELECT id, contact_text, client_telegram_id, master_telegram_id, profile_name, voice_source
               FROM orders WHERE tg_group_id IN (%s, %s) AND order_status IN ('IN_CHAT','DISPUTE')
               AND master_telegram_id IS NOT NULL LIMIT 2""",
            (int(chat_id), int(str(chat_id)[4:])),
        )
        rows = cur.fetchall()
        cur.close()
    finally:
        conn.close()
    if len(rows) != 1 or (order_id is not None and rows[0][0] != order_id):
        return None
    row = rows[0]
    return row if row[5] != "" and re.fullmatch(r"M[0-9]{6,18}", row[1] or "") else None


def mate_room_url(group_id, order_id):
    return f"https://t.me/Swapdatebot/mateprofile?startapp=m_{str(group_id)[4:]}_{order_id}"


def order_group_keyboard(order_id: int, group_id=None):
    kb = InlineKeyboardMarkup()
    if group_id:
        try:
            order = request_mate(group_id, order_id)
            if order:
                kb.add(InlineKeyboardButton(f"Mate ID · {order[1]}", url=mate_room_url(group_id, order_id)))
        except Exception as exc:
            log("MATE BUTTON ERROR", type(exc).__name__)
    kb.add(InlineKeyboardButton("🎁 Value", callback_data=f"gift_{order_id}"))
    kb.add(InlineKeyboardButton("⚠️ Dispute", callback_data=f"dispute_{order_id}"))
    return kb


def send_and_pin_group_card(chat_id, text, reply_markup):
    message = bot.send_message(chat_id, text, reply_markup=reply_markup)
    try:
        bot.pin_chat_message(
            chat_id,
            message.message_id,
            disable_notification=True,
        )
        log("GROUP STATUS CARD PINNED", chat_id, message.message_id)
    except Exception as e:
        log("PIN GROUP STATUS CARD ERROR", chat_id, repr(e))
        notify_admin(f"❌ Could not pin status card in group {chat_id}: {repr(e)}")
    return message


def build_group_status_text(
    order_id: int,
    order_status: str,
    payment_status: str,
    paid_amount=None,
    commission=None,
    master_balance=None,
    creator_reward=None,
):
    payment_status_text = {
        "GIFT": "VALUE",
        "PAID": "VALUE",
        "NO_GIFT": "NO_VALUE",
    }.get(payment_status, payment_status)
    payment_details = ""
    if paid_amount is not None:
        payment_details = f"""
🎁 Total Value: {paid_amount} LP
🔄 Swapper fee (30%): {commission} LP
📅 Swap Creator fee (3%): {creator_reward['immediate_reward'] if creator_reward else 0} LP
💼 Swapper balance: {master_balance} LP
"""

    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("SELECT is_returning_client FROM orders WHERE id=%s", (order_id,))
        row = cur.fetchone()
        returning_label = "🔁 Returning Client: YES" if row and row[0] else ""
        cur.close()
    finally:
        conn.close()
    return f"""📦 Swap Request #{order_id}

{returning_label}
Order status: {order_status}
Payment status: {payment_status_text}
{payment_details}

Use buttons below:"""


def date_type_keyboard():
    kb = InlineKeyboardMarkup(row_width=2)
    buttons = [
        "Lap Dance",
        "Erotic Massage",
        "Tantra Massage",
        "Sugar Date",
        "Romantic Meeting",
        "Watch Adult Content Together",
        "4-Hand Massage",
        "Domina",
        "Champagne Date",
        "Private Video Call",
        "Other",
    ]
    for b in buttons:
        kb.add(InlineKeyboardButton(b, callback_data=f"dt_{b}"))
    return kb


def format_keyboard():
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("Incall", callback_data="fmt_Incall"))
    kb.add(InlineKeyboardButton("Outcall", callback_data="fmt_Outcall"))
    return kb


def time_choice_label(value, reference_date):
    if value.date() == reference_date:
        return value.strftime("%H:%M")
    if value.date() == reference_date + timedelta(days=1):
        return value.strftime("Tomorrow %H:%M")
    return value.strftime("%d.%m %H:%M")


def start_time_keyboard(now=None):
    current_time = now or datetime.now(BOT_TIMEZONE)
    rounded_time = current_time.replace(second=0, microsecond=0)
    if current_time.second or current_time.microsecond:
        rounded_time += timedelta(minutes=1)
    kb = InlineKeyboardMarkup(row_width=2)
    offsets = (5, 15, 30, 45, 60, 90, 120, 180, 240, 360)
    buttons = []
    for minutes in offsets:
        value = rounded_time + timedelta(minutes=minutes)
        buttons.append(
            InlineKeyboardButton(
                time_choice_label(value, current_time.date()),
                callback_data=f"starttime_{int(value.timestamp())}",
            )
        )
    kb.add(*buttons)
    return kb


def end_time_keyboard(start_at):
    kb = InlineKeyboardMarkup(row_width=2)
    durations = (30, 45, 60, 90, 120, 180, 240, 360)
    buttons = []
    for minutes in durations:
        value = start_at + timedelta(minutes=minutes)
        buttons.append(
            InlineKeyboardButton(
                time_choice_label(value, start_at.date()),
                callback_data=f"endtime_{int(value.timestamp())}",
            )
        )
    kb.add(*buttons)
    return kb


PERSONA_OPTIONS = {
    "diana_gfe": "Diana GFE",
    "elina_fetish": "Elina Fetish",
    "amina_fetish": "Amina Fetish",
    "masha_tantra": "Masha Body2Body",
    "natali_gfe": "Natali GFE",
    "google_nuru_b2b": "Google Nuru Body2Body",
    "shibari_fetish": "Shibari BDSM",
    "amanda_sugar": "Amanda Sugar",
    "maya_b2b": "Maya Body2Body",
    "other": "Other",
    "personal": "Personal",
}

PERSONA_ATTITUDES = {
    "Sassy",
    "Cuddly",
    "Dominant",
    "Ice",
    "Fatal goth",
    "Innocent",
    "Seductive",
}


def load_active_persona_names():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT name FROM personas WHERE is_active = TRUE ORDER BY LOWER(name), id"
        )
        return [row[0] for row in cur.fetchall()]
    finally:
        cur.close()
        conn.close()


def verify_telegram_webapp_user(init_data, max_age_seconds=3600):
    values = dict(parse_qsl(init_data or "", keep_blank_values=True))
    received_hash = values.pop("hash", "")
    if not received_hash:
        raise ValueError("Telegram authorization is missing")
    data_check_string = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode("utf-8"), hashlib.sha256).digest()
    expected_hash = hmac.new(
        secret_key,
        data_check_string.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected_hash, received_hash):
        raise ValueError("Telegram authorization is invalid")
    auth_date = int(values.get("auth_date", "0"))
    if auth_date <= 0 or abs(int(time.time()) - auth_date) > max_age_seconds:
        raise ValueError("Telegram authorization expired")
    user = json.loads(values.get("user", "{}"))
    user_id = int(user.get("id", 0))
    if user_id <= 0:
        raise ValueError("Telegram user is missing")
    return user_id, user


def create_webapp_access_token(user_id, ttl_seconds=3600):
    expires_at = int(time.time()) + ttl_seconds
    payload = f"{int(user_id)}:{expires_at}"
    signature = hmac.new(
        WEBAPP_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{int(user_id)}.{expires_at}.{signature}"


def verify_webapp_access_token(token):
    try:
        user_id_raw, expires_raw, received_signature = (token or "").split(".", 2)
        user_id = int(user_id_raw)
        expires_at = int(expires_raw)
    except (TypeError, ValueError):
        raise ValueError("Mini App authorization is missing")
    payload = f"{user_id}:{expires_at}"
    expected_signature = hmac.new(
        WEBAPP_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected_signature.encode("ascii"), received_signature.encode("utf-8")):
        raise ValueError("Mini App authorization is invalid")
    if expires_at < int(time.time()):
        raise ValueError("Mini App authorization expired. Reopen the bot menu.")
    return user_id, {"id": user_id}


def verify_webapp_request(form):
    init_data = form.get("init_data")
    if init_data:
        return verify_telegram_webapp_user(init_data)
    return verify_webapp_access_token(form.get("access_token"))


def analytics_api_authorized():
    authorization = request.headers.get("Authorization", "")
    bearer_token = (
        authorization[7:].strip()
        if authorization.lower().startswith("bearer ")
        else ""
    )
    supplied_token = bearer_token or request.headers.get("X-Analytics-Key", "").strip()
    if not supplied_token:
        return False
    if ANALYTICS_API_TOKEN and hmac.compare_digest(
        supplied_token.encode("utf-8"),
        ANALYTICS_API_TOKEN.encode("utf-8"),
    ):
        return True
    try:
        admin_id_raw, expires_raw, received_signature = supplied_token.split(".", 2)
        admin_id = int(admin_id_raw)
        expires_at = int(expires_raw)
    except (TypeError, ValueError):
        return False
    if expires_at < int(time.time()) or not is_admin(admin_id):
        return False
    payload = f"analytics:{admin_id}:{expires_at}"
    expected_signature = hmac.new(
        ANALYTICS_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected_signature.encode("ascii"), received_signature.encode("utf-8"))


def create_analytics_access_token(admin_id, ttl_seconds=30 * 24 * 60 * 60):
    expires_at = int(time.time()) + ttl_seconds
    payload = f"analytics:{int(admin_id)}:{expires_at}"
    signature = hmac.new(
        ANALYTICS_SIGNING_KEY, payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return f"{int(admin_id)}.{expires_at}.{signature}", expires_at


def canonical_persona_name(value):
    """Merge historical/free-text persona spellings into the current list."""
    raw_name = " ".join(str(value or "").replace("\u00a0", " ").split()).strip()
    if not raw_name:
        return "Unknown"

    lookup = "".join(character for character in raw_name.casefold() if character.isalnum())
    aliases = {
        "diana": "Diana GFE",
        "dianagfe": "Diana GFE",
        "elina": "Elina Fetish",
        "elinafetish": "Elina Fetish",
        "amina": "Amina Fetish",
        "aminafetish": "Amina Fetish",
        "masha": "Masha Body2Body",
        "mashatantra": "Masha Body2Body",
        "mashabody2body": "Masha Body2Body",
        "natali": "Natali GFE",
        "nataligfe": "Natali GFE",
        "googlenuru": "Google Nuru Body2Body",
        "googlenurub2b": "Google Nuru Body2Body",
        "googlenurubody2body": "Google Nuru Body2Body",
        "nuru": "Google Nuru Body2Body",
        "nurub2b": "Google Nuru Body2Body",
        "nurubody2body": "Google Nuru Body2Body",
        "shibari": "Shibari BDSM",
        "shibarifetish": "Shibari BDSM",
        "shibaribdsm": "Shibari BDSM",
        "amanda": "Amanda Sugar",
        "amandasugar": "Amanda Sugar",
        "maya": "Maya Body2Body",
        "mayab2b": "Maya Body2Body",
        "mayabody2body": "Maya Body2Body",
        "other": "Other",
        "personal": "Personal",
    }
    return aliases.get(lookup, raw_name)


def persona_keyboard():
    kb = InlineKeyboardMarkup(row_width=2)
    active_names = set(load_active_persona_names())
    kb.add(
        *[
            InlineKeyboardButton(label, callback_data=f"persona_{key}")
            for key, label in PERSONA_OPTIONS.items()
            if label in active_names
        ]
    )
    return kb


def period_keyboard(prefix):
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("Today", callback_data=f"{prefix}_today"),
        InlineKeyboardButton("7 days", callback_data=f"{prefix}_7d"),
        InlineKeyboardButton("30 days", callback_data=f"{prefix}_30d"),
        InlineKeyboardButton("From 8th", callback_data=f"{prefix}_all"),
    )
    return kb


def period_condition(period, column="o.created_at"):
    statistics_start = f"""
        GREATEST(
            (SELECT setting_value::TIMESTAMPTZ
             FROM app_settings
             WHERE setting_key = 'statistics_started_at_gift_v1'),
            {wallet_cycle_start_sql()}
        )
    """
    if period == "today":
        return f"{column} >= GREATEST(CURRENT_DATE, {statistics_start})", "Today"
    if period == "7d":
        return f"{column} >= GREATEST(NOW() - INTERVAL '7 days', {statistics_start})", "Last 7 days"
    if period == "30d":
        return f"{column} >= GREATEST(NOW() - INTERVAL '30 days', {statistics_start})", "Last 30 days"
    return f"{column} >= {statistics_start}", "Current cycle (from the 8th)"


def format_money(value):
    return f"{Decimal(value or 0).quantize(Decimal('0.01'))}"


def wallet_cycle_start_sql():
    return """
        CASE
            WHEN EXTRACT(DAY FROM (NOW() AT TIME ZONE 'Asia/Jerusalem')) >= 8
            THEN (
                date_trunc('month', NOW() AT TIME ZONE 'Asia/Jerusalem')
                + INTERVAL '7 days'
            ) AT TIME ZONE 'Asia/Jerusalem'
            ELSE (
                date_trunc('month', NOW() AT TIME ZONE 'Asia/Jerusalem')
                - INTERVAL '1 month'
                + INTERVAL '7 days'
            ) AT TIME ZONE 'Asia/Jerusalem'
        END
    """


def date_creator_cycle_bounds(moment=None):
    local_now = (moment or datetime.now(BOT_TIMEZONE)).astimezone(BOT_TIMEZONE)
    if local_now.day >= 8:
        start_year, start_month = local_now.year, local_now.month
    elif local_now.month == 1:
        start_year, start_month = local_now.year - 1, 12
    else:
        start_year, start_month = local_now.year, local_now.month - 1
    cycle_start = datetime(start_year, start_month, 8, tzinfo=BOT_TIMEZONE)
    if start_month == 12:
        cycle_end = datetime(start_year + 1, 1, 8, tzinfo=BOT_TIMEZONE)
    else:
        cycle_end = datetime(start_year, start_month + 1, 8, tzinfo=BOT_TIMEZONE)
    return cycle_start, cycle_end


def next_date_creator_cycle_bounds(moment=None):
    _, current_end = date_creator_cycle_bounds(moment)
    return date_creator_cycle_bounds(current_end + timedelta(seconds=1))


def migrate_recent_targets_to_current_cycle_once():
    """Move targets saved after rollover from the former 'next Circle' UI."""
    cycle_start, cycle_end = date_creator_cycle_bounds()
    next_start, next_end = next_date_creator_cycle_bounds()
    migration_key = f"personal_targets_current_circle_v1:{cycle_start.date().isoformat()}"
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT 1 FROM app_settings WHERE setting_key=%s FOR UPDATE",
            (migration_key,),
        )
        if cur.fetchone():
            conn.rollback()
            return 0
        cur.execute(
            """
            SELECT telegram_id, target_amount, updated_at
            FROM cycle_personal_targets
            WHERE target_cycle_start=%s
              AND target_cycle_end=%s
              AND updated_at >= %s
            """,
            (next_start, next_end, cycle_start),
        )
        rows = cur.fetchall()
        for telegram_id, amount, updated_at in rows:
            cur.execute(
                """
                INSERT INTO cycle_personal_targets (
                    telegram_id, target_cycle_start, target_cycle_end,
                    target_amount, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (telegram_id, target_cycle_start) DO UPDATE
                SET target_cycle_end=EXCLUDED.target_cycle_end,
                    target_amount=EXCLUDED.target_amount,
                    updated_at=EXCLUDED.updated_at
                """,
                (telegram_id, cycle_start, cycle_end, amount, updated_at, updated_at),
            )
        if rows:
            cur.execute(
                """
                DELETE FROM cycle_personal_targets
                WHERE target_cycle_start=%s
                  AND target_cycle_end=%s
                  AND updated_at >= %s
                """,
                (next_start, next_end, cycle_start),
            )
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (%s, %s)
            """,
            (migration_key, str(len(rows))),
        )
        conn.commit()
        return len(rows)
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def get_cycle_team_target(cur, cycle_start, cycle_end):
    cur.execute(
        """
        SELECT COALESCE(SUM(target_amount), 0), COUNT(*)
        FROM cycle_personal_targets
        WHERE target_cycle_start=%s AND target_cycle_end=%s
        """,
        (cycle_start, cycle_end),
    )
    personal_total, contributors = cur.fetchone()
    personal_total = Decimal(personal_total or 0)
    if personal_total > 0:
        return personal_total, int(contributors or 0), "personal_targets"
    cur.execute(
        "SELECT setting_value FROM app_settings "
        "WHERE setting_key='date_creator_cycle_limit_v1'"
    )
    fallback = cur.fetchone()
    try:
        fallback_total = Decimal(fallback[0]) if fallback else Decimal("0")
    except (InvalidOperation, ValueError):
        fallback_total = Decimal("0")
    return fallback_total, 0, "admin_fallback" if fallback_total > 0 else "not_set"


def is_cycle_participant(telegram_id):
    if telegram_id is None:
        return False
    if is_admin(int(telegram_id)):
        return True
    cycle_start, cycle_end = date_creator_cycle_bounds()
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT EXISTS(
                SELECT 1
                FROM cycle_participants
                WHERE telegram_id=%s
                  AND cycle_start=%s
                  AND cycle_end=%s
                  AND is_active=TRUE
            )
            """,
            (int(telegram_id), cycle_start, cycle_end),
        )
        return bool(cur.fetchone()[0])
    finally:
        cur.close()
        conn.close()


def bootstrap_notified_cycle_participants():
    """Snapshot the users included in the approved cycle broadcasts."""
    cycle_start, cycle_end = date_creator_cycle_bounds()
    setting_key = f"cycle_participants_bootstrap_{cycle_start.date().isoformat()}_v1"
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT 1 FROM app_settings WHERE setting_key=%s",
            (setting_key,),
        )
        if cur.fetchone():
            return
        participant_ids = set(FULL_ADMIN_IDS)
        cur.execute(
            """
            SELECT m.telegram_id
            FROM masters m
            WHERE m.is_active=TRUE
              AND (
                  m.balance <> 0
                  OR EXISTS (
                      SELECT 1
                      FROM orders o
                      WHERE o.master_telegram_id=m.telegram_id
                        AND UPPER(COALESCE(o.payment_status,'')) IN ('GIFT','PAID')
                        AND o.created_at >= %s AND o.created_at < %s
                  )
              )
            """,
            (cycle_start, cycle_end),
        )
        participant_ids.update(int(row[0]) for row in cur.fetchall() if row[0])
        cur.execute(
            """
            SELECT w.telegram_id
            FROM date_creator_wallets w
            LEFT JOIN date_creator_rewards r ON r.creator_telegram_id=w.telegram_id
            GROUP BY w.telegram_id, w.available_balance
            HAVING w.available_balance <> 0
                OR COALESCE(SUM(r.cycle_reward) FILTER (WHERE r.cycle_status='FROZEN'), 0) <> 0
                OR COALESCE(SUM(r.loyalty_reward) FILTER (WHERE r.loyalty_status='FROZEN'), 0) <> 0
                OR COALESCE(SUM(r.value_amount) FILTER (
                    WHERE r.cycle_start=%s AND r.cycle_end=%s
                ), 0) <> 0
            """,
            (cycle_start, cycle_end),
        )
        participant_ids.update(int(row[0]) for row in cur.fetchall() if row[0])
        for telegram_id in participant_ids:
            cur.execute(
                """
                INSERT INTO cycle_participants (
                    telegram_id, cycle_start, cycle_end, source
                )
                VALUES (%s, %s, %s, 'approved_cycle_notification')
                ON CONFLICT (telegram_id, cycle_start) DO UPDATE
                SET is_active=TRUE, cycle_end=EXCLUDED.cycle_end
                """,
                (telegram_id, cycle_start, cycle_end),
            )
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (%s, %s)
            """,
            (
                setting_key,
                json.dumps({
                    "participants": len(participant_ids),
                    "at": datetime.now(BOT_TIMEZONE).isoformat(),
                }),
            ),
        )
        conn.commit()
        log("CYCLE PARTICIPANTS BOOTSTRAPPED", len(participant_ids))
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def update_persona_value_reward(cur, order_id, value, actor_id, actor_display, *, confirm=False):
    # Both callers hold the order row lock. Corrections keep the original recipient.
    cur.execute(
        "SELECT owner_telegram_id, reward_amount FROM persona_value_rewards WHERE order_id=%s",
        (order_id,),
    )
    existing = cur.fetchone()
    if existing:
        owner_id, previous = existing
    elif confirm:
        cur.execute("""
            SELECT CASE WHEN LOWER(BTRIM(o.profile_name)) = 'personal'
                        THEN o.client_telegram_id
                        ELSE COALESCE(p.owner_telegram_id, p.created_by_telegram_id)
                   END
            FROM orders o
            LEFT JOIN personas p ON LOWER(p.name)=LOWER(o.profile_name)
            WHERE o.id=%s
        """, (order_id,))
        recipient = cur.fetchone()
        if not recipient or not recipient[0]:
            return
        owner_id, previous = recipient[0], Decimal("0")
    else:
        return  # No retroactive rewards when an old Swap is edited.
    amount = (Decimal(value) * Decimal("0.10")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    cur.execute("""
        INSERT INTO persona_value_rewards (order_id, owner_telegram_id, reward_amount)
        VALUES (%s, %s, %s)
        ON CONFLICT (order_id) DO UPDATE SET reward_amount=EXCLUDED.reward_amount
    """, (order_id, owner_id, amount))
    if amount == previous:
        return
    cur.execute("""
        INSERT INTO date_creator_wallets (telegram_id, available_balance)
        VALUES (%s, %s)
        ON CONFLICT (telegram_id) DO UPDATE
        SET available_balance=date_creator_wallets.available_balance + EXCLUDED.available_balance,
            updated_at=NOW()
    """, (owner_id, amount - previous))
    add_audit(
        cur, actor_id, actor_display, "PERSONA_VALUE_REWARD",
        "order", order_id, previous, amount, f"owner_telegram_id={owner_id}",
    )


def add_date_creator_reward(cur, order_id, creator_id, value_amount, actor=None):
    if not creator_id:
        return None
    value_amount = Decimal(value_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    now = datetime.now(BOT_TIMEZONE)
    cycle_start, cycle_end = date_creator_cycle_bounds(now)
    immediate_reward = (value_amount * DATE_CREATOR_IMMEDIATE_RATE).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    cycle_reward = (value_amount * DATE_CREATOR_CYCLE_RATE).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    loyalty_reward = (value_amount * DATE_CREATOR_LOYALTY_RATE).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    cur.execute(
        """
        INSERT INTO date_creator_wallets (telegram_id, first_confirmed_value_at)
        VALUES (%s, %s)
        ON CONFLICT (telegram_id) DO NOTHING
        """,
        (creator_id, now),
    )
    cur.execute(
        """
        INSERT INTO cycle_participants (
            telegram_id, cycle_start, cycle_end, source
        )
        VALUES (%s, %s, %s, 'confirmed_value_notification')
        ON CONFLICT (telegram_id, cycle_start) DO UPDATE
        SET is_active=TRUE, cycle_end=EXCLUDED.cycle_end
        """,
        (creator_id, cycle_start, cycle_end),
    )
    cur.execute(
        """
        SELECT first_confirmed_value_at
        FROM date_creator_wallets
        WHERE telegram_id = %s
        FOR UPDATE
        """,
        (creator_id,),
    )
    first_confirmed_at = cur.fetchone()[0] or now
    loyalty_unlocked = now >= first_confirmed_at + timedelta(days=90)
    loyalty_status = "UNLOCKED" if loyalty_unlocked else "FROZEN"
    cur.execute(
        """
        INSERT INTO date_creator_rewards (
            order_id, creator_telegram_id, value_amount,
            immediate_reward, cycle_reward, loyalty_reward,
            cycle_start, cycle_end, cycle_status, loyalty_status
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'FROZEN', %s)
        ON CONFLICT (order_id) DO NOTHING
        RETURNING order_id
        """,
        (
            order_id, creator_id, value_amount, immediate_reward, cycle_reward,
            loyalty_reward, cycle_start, cycle_end, loyalty_status,
        ),
    )
    if not cur.fetchone():
        return None
    available_credit = immediate_reward + (loyalty_reward if loyalty_unlocked else Decimal("0"))
    cur.execute(
        """
        UPDATE date_creator_wallets
        SET available_balance = available_balance + %s, updated_at = NOW()
        WHERE telegram_id = %s
        RETURNING available_balance
        """,
        (available_credit, creator_id),
    )
    available_balance = cur.fetchone()[0]
    add_audit(
        cur,
        getattr(actor, "id", None),
        actor_name(actor),
        "DATE_CREATOR_REWARD_CREATED",
        "order",
        order_id,
        None,
        available_credit,
        f"creator={creator_id}; value={value_amount}; immediate={immediate_reward}; "
        f"cycle_frozen={cycle_reward}; loyalty={loyalty_reward}; loyalty_status={loyalty_status}",
    )
    return {
        "creator_id": creator_id,
        "immediate_reward": immediate_reward,
        "cycle_reward": cycle_reward,
        "loyalty_reward": loyalty_reward,
        "loyalty_status": loyalty_status,
        "available_balance": available_balance,
    }


def adjust_date_creator_reward(cur, order_id, new_value_amount, actor_id, actor_display):
    cur.execute(
        """
        SELECT creator_telegram_id, value_amount, immediate_reward, cycle_reward,
               loyalty_reward, cycle_status, loyalty_status
        FROM date_creator_rewards
        WHERE order_id = %s
        FOR UPDATE
        """,
        (order_id,),
    )
    reward = cur.fetchone()
    if not reward:
        return None
    (
        creator_id, old_value, old_immediate, old_cycle, old_loyalty,
        cycle_status, loyalty_status,
    ) = reward
    new_value = Decimal(new_value_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    new_immediate = (new_value * DATE_CREATOR_IMMEDIATE_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    new_cycle = (new_value * DATE_CREATOR_CYCLE_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    new_loyalty = (new_value * DATE_CREATOR_LOYALTY_RATE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    available_adjustment = new_immediate - Decimal(old_immediate)
    if cycle_status == "EARNED":
        available_adjustment += new_cycle - Decimal(old_cycle)
    if loyalty_status == "UNLOCKED":
        available_adjustment += new_loyalty - Decimal(old_loyalty)
    cur.execute(
        """
        UPDATE date_creator_rewards
        SET value_amount=%s, immediate_reward=%s, cycle_reward=%s,
            loyalty_reward=%s, updated_at=NOW()
        WHERE order_id=%s
        """,
        (new_value, new_immediate, new_cycle, new_loyalty, order_id),
    )
    cur.execute(
        """
        UPDATE date_creator_wallets
        SET available_balance=available_balance + %s, updated_at=NOW()
        WHERE telegram_id=%s
        RETURNING available_balance
        """,
        (available_adjustment, creator_id),
    )
    new_balance = cur.fetchone()[0]
    add_audit(
        cur, actor_id, actor_display, "DATE_CREATOR_REWARD_CORRECTED", "order", order_id,
        old_value, new_value,
        f"creator={creator_id}; available_adjustment={available_adjustment}; balance={new_balance}",
    )
    return available_adjustment


def process_date_creator_rewards_once():
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT DISTINCT cycle_start, cycle_end
            FROM date_creator_rewards
            WHERE cycle_status='FROZEN' AND cycle_end <= NOW()
            ORDER BY cycle_end
            """
        )
        completed_cycles = cur.fetchall()
        for cycle_start, cycle_end in completed_cycles:
            cycle_limit, _, _ = get_cycle_team_target(cur, cycle_start, cycle_end)
            cur.execute(
                """
                SELECT COALESCE(SUM(o.paid_amount), 0)
                FROM orders o
                WHERE UPPER(COALESCE(o.payment_status, '')) IN ('GIFT', 'PAID')
                  AND COALESCE(
                      (
                          SELECT MIN(h.created_at)
                          FROM order_status_history h
                          WHERE h.order_id=o.id
                            AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
                      ),
                      o.created_at
                  ) >= %s
                  AND COALESCE(
                      (
                          SELECT MIN(h.created_at)
                          FROM order_status_history h
                          WHERE h.order_id=o.id
                            AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
                      ),
                      o.created_at
                  ) < %s
                """,
                (cycle_start, cycle_end),
            )
            cycle_value = Decimal(cur.fetchone()[0] or 0)
            target_met = cycle_limit > 0 and cycle_value >= cycle_limit
            if target_met:
                cur.execute(
                    """
                    SELECT creator_telegram_id, SUM(cycle_reward)
                    FROM date_creator_rewards
                    WHERE cycle_start=%s AND cycle_end=%s AND cycle_status='FROZEN'
                    GROUP BY creator_telegram_id
                    """,
                    (cycle_start, cycle_end),
                )
                for creator_id, reward_total in cur.fetchall():
                    cur.execute(
                        """
                        UPDATE date_creator_wallets
                        SET available_balance=available_balance + %s, updated_at=NOW()
                        WHERE telegram_id=%s
                        """,
                        (reward_total, creator_id),
                    )
                cycle_status = "EARNED"
            else:
                cycle_status = "EXPIRED"
            cur.execute(
                """
                UPDATE date_creator_rewards
                SET cycle_status=%s, updated_at=NOW()
                WHERE cycle_start=%s AND cycle_end=%s AND cycle_status='FROZEN'
                """,
                (cycle_status, cycle_start, cycle_end),
            )
            add_audit(
                cur, None, "System", "DATE_CREATOR_CYCLE_CLOSED", "reward_cycle",
                cycle_start.isoformat(), "FROZEN", cycle_status,
                f"cycle_value={cycle_value}; global_limit={cycle_limit}",
            )

        cur.execute(
            """
            SELECT r.creator_telegram_id, SUM(r.loyalty_reward)
            FROM date_creator_rewards r
            JOIN date_creator_wallets w ON w.telegram_id=r.creator_telegram_id
            WHERE r.loyalty_status='FROZEN'
              AND w.first_confirmed_value_at + INTERVAL '90 days' <= NOW()
            GROUP BY r.creator_telegram_id
            """
        )
        loyalty_unlocks = cur.fetchall()
        for creator_id, reward_total in loyalty_unlocks:
            cur.execute(
                """
                UPDATE date_creator_wallets
                SET available_balance=available_balance + %s, updated_at=NOW()
                WHERE telegram_id=%s
                """,
                (reward_total, creator_id),
            )
            cur.execute(
                """
                UPDATE date_creator_rewards
                SET loyalty_status='UNLOCKED', updated_at=NOW()
                WHERE creator_telegram_id=%s AND loyalty_status='FROZEN'
                """,
                (creator_id,),
            )
            add_audit(
                cur, None, "System", "DATE_CREATOR_LOYALTY_UNLOCKED",
                "date_creator_wallet", creator_id, "FROZEN", reward_total,
                "90 days completed",
            )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()


def date_creator_reward_worker():
    while True:
        try:
            process_date_creator_rewards_once()
        except Exception as e:
            log("SWAP CREATOR REWARD WORKER ERROR", repr(e))
        time.sleep(DATE_CREATOR_REWARD_CHECK_INTERVAL_SECONDS)


def master_statistics(master_id, period):
    condition, label = period_condition(period)
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            f"""
            SELECT
                COUNT(*) FILTER (WHERE o.master_telegram_id IS NOT NULL),
                COUNT(*) FILTER (WHERE o.payment_status = 'GIFT'),
                COALESCE(SUM(o.paid_amount) FILTER (WHERE o.payment_status = 'GIFT'), 0),
                COALESCE(AVG(o.paid_amount) FILTER (WHERE o.payment_status = 'GIFT'), 0),
                COALESCE(m.balance, 0)
            FROM masters m
            LEFT JOIN orders o
              ON o.master_telegram_id = m.telegram_id
             AND {condition}
            WHERE m.telegram_id = %s
            GROUP BY m.telegram_id, m.balance
            """,
            (master_id,),
        )
        row = cur.fetchone()
    finally:
        cur.close()
        conn.close()

    if not row:
        return None, label
    accepted, paid_leads, revenue, average, balance = row
    conversion = (Decimal(paid_leads) * 100 / Decimal(accepted)) if accepted else Decimal("0")
    return {
        "accepted": accepted,
        "paid_leads": paid_leads,
        "conversion": conversion.quantize(Decimal("0.01")),
        "revenue": revenue,
        "average": average,
        "balance": balance,
    }, label


def master_statistics_text(master_id, period):
    stats, label = master_statistics(master_id, period)
    if not stats:
        return "🔄 Swapper account not found"
    return f"""📊 Swapper statistics — {label}

Accepted Swaps: {stats['accepted']}
🎁 Value leads: {stats['paid_leads']}
Conversion: {stats['conversion']}%
Revenue: {format_money(stats['revenue'])} LP
Average check: {format_money(stats['average'])} LP
Balance/debt: {format_money(stats['balance'])} LP"""


@bot.message_handler(commands=["mate"], chat_types=["group", "supergroup"])
def request_mate_command(message):
    order = request_mate(message.chat.id)
    if order:
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton(f"Mate ID · {order[1]}", url=mate_room_url(message.chat.id, order[0])))
        bot.send_message(message.chat.id, f"Swap Request #{order[0]}", reply_markup=kb)


def current_mate_member(group, actor):
    member = bot.get_chat_member(group, actor)
    return member.status in {"member", "administrator", "creator"} or (
        member.status == "restricted" and getattr(member, "is_member", False) is True
    )


@bot.callback_query_handler(func=lambda call: (call.data or "").startswith("requestmate_"))
def reveal_request_mate(call):
    # Upgrade old pinned keyboards on demand without touching Value or Dispute.
    try:
        message = call.message
        group = message.chat
        if group.type in {"group", "supergroup"}:
            order = request_mate(group.id, int(call.data.split("_")[1]))
            if order and current_mate_member(group.id, call.from_user.id):
                url = mate_room_url(group.id, order[0])
                try:
                    markup = message.reply_markup
                    for row in markup.keyboard:
                        for button in row:
                            if button.callback_data == call.data:
                                button.callback_data = None
                                button.url = url
                    bot.edit_message_reply_markup(group.id, message.message_id, reply_markup=markup)
                except Exception as exc:
                    log("MATE KEYBOARD UPDATE ERROR", type(exc).__name__)
                try:
                    return bot.answer_callback_query(call.id, url=url, cache_time=0)
                except Exception:
                    return bot.answer_callback_query(call.id, "Нажмите Mate ID ещё раз или отправьте /mate", cache_time=0)
    except Exception as exc:
        log("MATE LINK ERROR", type(exc).__name__)
    bot.answer_callback_query(call.id, "Профиль недоступен для этой заявки.", show_alert=True, cache_time=0)


@bot.message_handler(commands=["start"])
def start(message):
    try:
        if start_swap_from_chat(message):
            return True
        send_main_menu(message.chat.id, "Welcome. Tap 'Swap'")
        send_cycle_progress_button(message.chat.id)
    except Exception as e:
        log("START ERROR", repr(e))


@bot.message_handler(commands=["progress"])
def cycle_progress_command(message):
    try:
        send_cycle_progress_button(message.chat.id)
    except Exception as e:
        log("CYCLE PROGRESS BUTTON ERROR", repr(e))


@bot.message_handler(commands=["id"])
def get_id(message):
    try:
        bot.send_message(message.chat.id, f"Your Telegram ID: {message.chat.id}")
        bot.send_message(message.chat.id, "Menu:", reply_markup=main_menu(message.from_user.id))
    except Exception as e:
        log("ID ERROR", repr(e))


@bot.message_handler(commands=["users"])
def registered_users_list(message):
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            WITH known_users AS (
                SELECT telegram_id, NULL::TEXT AS username, 'Swapper'::TEXT AS role
                FROM masters
                UNION ALL
                SELECT client_telegram_id, NULLIF(client_username, ''), 'Swap Creator'
                FROM orders
                WHERE client_telegram_id IS NOT NULL
                UNION ALL
                SELECT telegram_id, NULL::TEXT, 'Swap Creator'
                FROM date_creator_wallets
            )
            SELECT telegram_id,
                   MAX(username) FILTER (WHERE username IS NOT NULL) AS username,
                   STRING_AGG(DISTINCT role, ' + ' ORDER BY role) AS roles
            FROM known_users
            WHERE telegram_id IS NOT NULL
            GROUP BY telegram_id
            ORDER BY telegram_id
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()

    users = {
        int(telegram_id): {"username": username, "roles": roles}
        for telegram_id, username, roles in rows
    }
    for admin_id in FULL_ADMIN_IDS:
        entry = users.setdefault(int(admin_id), {"username": None, "roles": ""})
        role_set = {role.strip() for role in entry["roles"].split("+") if role.strip()}
        role_set.add("Admin")
        entry["roles"] = " + ".join(sorted(role_set))

    lines = [f"👥 Registered users: {len(users)}", ""]
    for index, (telegram_id, data) in enumerate(sorted(users.items()), 1):
        username = f"@{data['username'].lstrip('@')}" if data["username"] else "—"
        lines.append(f"{index}. {telegram_id} · {username} · {data['roles']}")

    chunks = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > 3800:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    for chunk in chunks:
        bot.send_message(message.chat.id, chunk)


@bot.message_handler(commands=["analytics_api"])
def issue_analytics_api_access(message):
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    token, expires_at = create_analytics_access_token(message.from_user.id)
    expires_text = datetime.fromtimestamp(expires_at, BOT_TIMEZONE).strftime(
        "%Y-%m-%d %H:%M %Z"
    )
    base_url = RENDER_EXTERNAL_URL.rstrip("/")
    bot.send_message(
        message.chat.id,
        f"🤖 <b>Admin Analytics API</b>\n\n"
        f"Endpoint:\n<code>{base_url}/api/admin/analytics</code>\n\n"
        f"OpenAPI schema:\n<code>{base_url}/api/admin/analytics/openapi.json</code>\n\n"
        f"Bearer token (valid until {expires_text}):\n<code>{token}</code>\n\n"
        "Send this token only to the trusted analytics agent. "
        "Use header: <code>Authorization: Bearer TOKEN</code>",
        parse_mode="HTML",
    )


def circle_1_member_report_chunks():
    cycle_start, cycle_end = date_creator_cycle_bounds()
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT
                p.telegram_id,
                p.source,
                p.joined_at,
                (m.telegram_id IS NOT NULL) AS is_swapper,
                (w.telegram_id IS NOT NULL OR creator.client_telegram_id IS NOT NULL)
                    AS is_creator,
                creator.client_username
            FROM cycle_participants p
            LEFT JOIN masters m
              ON m.telegram_id=p.telegram_id AND m.is_active=TRUE
            LEFT JOIN date_creator_wallets w ON w.telegram_id=p.telegram_id
            LEFT JOIN LATERAL (
                SELECT o.client_telegram_id, o.client_username
                FROM orders o
                WHERE o.client_telegram_id=p.telegram_id
                ORDER BY o.created_at DESC, o.id DESC
                LIMIT 1
            ) creator ON TRUE
            WHERE p.cycle_start=%s AND p.cycle_end=%s AND p.is_active=TRUE
            ORDER BY p.joined_at, p.telegram_id
            """,
            (cycle_start, cycle_end),
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    lines = [
        f"⭕ <b>Circle 1 members</b>",
        f"📅 {cycle_start.strftime('%d %b %Y')} → {cycle_end.strftime('%d %b %Y')}",
        f"👥 Total: <b>{len(rows)}</b>",
        "",
    ]
    for index, (telegram_id, source, joined_at, is_swapper, is_creator, username) in enumerate(rows, 1):
        roles = []
        if is_admin(int(telegram_id)):
            roles.append("Admin")
        if is_swapper:
            roles.append("Swapper")
        if is_creator:
            roles.append("Swap Creator")
        if not roles:
            roles.append("Member")
        user_label = f"@{username}" if username else "no username"
        lines.append(
            f"{index}. <code>{telegram_id}</code> · {user_label}\n"
            f"   {' + '.join(roles)} · {source}"
        )
    chunks = []
    current = ""
    for line in lines:
        candidate = f"{current}\n{line}" if current else line
        if len(candidate) > 3500:
            chunks.append(current)
            current = line
        else:
            current = candidate
    if current:
        chunks.append(current)
    return chunks


def send_circle_1_members(chat_id):
    for chunk in circle_1_member_report_chunks():
        bot.send_message(chat_id, chunk, parse_mode="HTML")


@bot.message_handler(commands=["circle_members"])
def circle_1_members_command(message):
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    send_circle_1_members(message.chat.id)


def broadcast_circle_1_members_once():
    cycle_start, _ = date_creator_cycle_bounds()
    setting_key = f"circle_1_members_sent_{cycle_start.date().isoformat()}_v1"
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT 1 FROM app_settings WHERE setting_key=%s", (setting_key,))
        if cur.fetchone():
            return
    finally:
        cur.close()
        conn.close()
    sent = 0
    failed = 0
    for admin_id in sorted(FULL_ADMIN_IDS):
        try:
            send_circle_1_members(admin_id)
            sent += 1
        except Exception as error:
            failed += 1
            log("CIRCLE 1 MEMBERS SEND ERROR", admin_id, repr(error))
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (%s, %s)
            ON CONFLICT (setting_key) DO NOTHING
            """,
            (
                setting_key,
                json.dumps({
                    "sent": sent,
                    "failed": failed,
                    "at": datetime.now(BOT_TIMEZONE).isoformat(),
                }),
            ),
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()
    log("CIRCLE 1 MEMBERS SENT", f"sent={sent}", f"failed={failed}")


def send_registered_announcement(message, once_key=None):
    from html import escape

    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT telegram_id FROM masters WHERE is_active
                UNION SELECT client_telegram_id FROM orders
                UNION SELECT telegram_id FROM date_creator_wallets
                UNION SELECT telegram_id FROM cycle_participants WHERE is_active
            """)
            users = {int(row[0]) for row in cur.fetchall() if row[0] and row[0] > 0}
            users.update(FULL_ADMIN_IDS)
            if once_key:
                cur.execute("""
                    INSERT INTO app_settings (setting_key, setting_value)
                    VALUES (%s,'sending') ON CONFLICT DO NOTHING RETURNING 1
                """, (once_key,))
                if not cur.fetchone():
                    return None
        conn.commit()
    finally:
        conn.close()
    sent = 0
    for user_id in sorted(users):
        try:
            bot.send_message(user_id, escape(message), parse_mode="HTML")
            sent += 1
        except Exception:
            pass
        time.sleep(0.08)
    summary = f"Broadcast complete: {sent} delivered, {len(users)-sent} failed."
    log(summary)
    return summary


@bot.message_handler(commands=["broadcast"], chat_types=["private"])
def admin_broadcast(message):
    if not message.from_user or message.from_user.id not in FULL_ADMIN_IDS:
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not 1 <= len(parts[1].strip()) <= 4000:
        bot.reply_to(message, "Usage: /broadcast Your announcement (up to 4000 characters)")
        return
    bot.reply_to(message, send_registered_announcement(parts[1].strip()))


def broadcast_wallet_update_once():
    send_registered_announcement(
        "🎉 Good news: SwapBot just got an update!\n\n"
        "🔄 Start a new request with Swap.\n"
        "🎯 Track your progress and see how much time is left in My Wallet.\n\n"
        "✨ Send /start to refresh your menu and check it out!",
        once_key="wallet_update_announcement_20261204",
    )


def broadcast_simplified_menu_once():
    """Replace Telegram's cached Reply Keyboard after the requested menu cleanup."""
    setting_key = "simplified_menu_stats_history_removed_v1"
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT 1 FROM app_settings WHERE setting_key=%s", (setting_key,))
        if cur.fetchone():
            return
        cur.execute(
            """
            SELECT telegram_id FROM masters WHERE is_active=TRUE
            UNION
            SELECT client_telegram_id FROM orders WHERE client_telegram_id IS NOT NULL
            UNION
            SELECT telegram_id FROM date_creator_wallets
            UNION
            SELECT telegram_id FROM cycle_participants WHERE is_active=TRUE
            """
        )
        recipient_ids = {int(row[0]) for row in cur.fetchall() if row[0]}
        recipient_ids.update(FULL_ADMIN_IDS)
    finally:
        cur.close()
        conn.close()
    sent = 0
    failed = 0
    for user_id in sorted(recipient_ids):
        try:
            bot.send_message(
                user_id,
                "✨ Menu updated",
                reply_markup=main_menu(user_id),
            )
            sent += 1
        except Exception as error:
            failed += 1
            log("SIMPLIFIED MENU SEND ERROR", user_id, repr(error))
        time.sleep(0.06)
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES (%s, %s)
            ON CONFLICT (setting_key) DO NOTHING
            """,
            (
                setting_key,
                json.dumps({
                    "sent": sent,
                    "failed": failed,
                    "at": datetime.now(BOT_TIMEZONE).isoformat(),
                }),
            ),
        )
        conn.commit()
    finally:
        cur.close()
        conn.close()
    log("SIMPLIFIED MENU BROADCAST COMPLETE", f"sent={sent}", f"failed={failed}")


def run_simplified_menu_broadcast():
    try:
        broadcast_simplified_menu_once()
    except Exception as error:
        log("SIMPLIFIED MENU BROADCAST ERROR", repr(error))
        notify_admin(f"❌ SIMPLIFIED MENU BROADCAST ERROR: {repr(error)}")


@bot.message_handler(commands=["balance"])
@bot.message_handler(func=lambda message: message.text in ("Wallet", "💼 Wallet"))
def get_balance(message):
    try:
        parts = message.text.split()
        target_id = message.from_user.id
        if len(parts) == 2:
            if not is_admin(message.from_user.id):
                bot.send_message(message.chat.id, "Access denied")
                return
            target_id = int(parts[1])

        conn = get_conn()
        cur = conn.cursor()
        cycle_start = wallet_cycle_start_sql()
        cur.execute(
            f"""
            SELECT
                m.balance,
                COALESCE(SUM(o.paid_amount), 0) AS total_gift,
                {cycle_start} AS cycle_started_at
            FROM masters m
            LEFT JOIN orders o
              ON o.master_telegram_id = m.telegram_id
             AND o.payment_status = 'GIFT'
             AND EXISTS (
                 SELECT 1
                 FROM order_status_history gift_history
                 WHERE gift_history.order_id = o.id
                   AND gift_history.payment_status = 'GIFT'
                   AND gift_history.created_at >= {cycle_start}
             )
            WHERE m.telegram_id = %s
            GROUP BY m.telegram_id, m.balance
            """,
            (target_id,),
        )
        swapper_row = cur.fetchone()
        cycle_start_at, cycle_end_at = date_creator_cycle_bounds()
        cur.execute(
            """
            SELECT
                w.available_balance,
                w.first_confirmed_value_at,
                COALESCE(SUM(r.cycle_reward) FILTER (WHERE r.cycle_status='FROZEN'), 0),
                COALESCE(SUM(r.loyalty_reward) FILTER (WHERE r.loyalty_status='FROZEN'), 0),
                COALESCE((
                    SELECT SUM(o.paid_amount)
                    FROM orders o
                    WHERE o.client_telegram_id=w.telegram_id
                      AND UPPER(COALESCE(o.payment_status, '')) IN ('GIFT', 'PAID')
                      AND COALESCE((
                          SELECT MIN(h.created_at)
                          FROM order_status_history h
                          WHERE h.order_id=o.id
                            AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
                      ), o.created_at) >= %s
                      AND COALESCE((
                          SELECT MIN(h.created_at)
                          FROM order_status_history h
                          WHERE h.order_id=o.id
                            AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
                      ), o.created_at) < %s
                ), 0),
                COALESCE((
                    SELECT SUM(x.amount)
                    FROM date_creator_withdrawals x
                    WHERE x.creator_telegram_id=w.telegram_id AND x.status='PENDING'
                ), 0)
            FROM date_creator_wallets w
            LEFT JOIN date_creator_rewards r ON r.creator_telegram_id=w.telegram_id
            WHERE w.telegram_id=%s
            GROUP BY w.telegram_id, w.available_balance, w.first_confirmed_value_at
            """,
            (cycle_start_at, cycle_end_at, target_id),
        )
        creator_row = cur.fetchone()
        cur.execute(
            """
            SELECT
                COALESCE(SUM(o.paid_amount), 0)
            FROM orders o
            WHERE UPPER(COALESCE(o.payment_status, '')) IN ('GIFT', 'PAID')
              AND COALESCE((
                  SELECT MIN(h.created_at)
                  FROM order_status_history h
                  WHERE h.order_id=o.id
                    AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
              ), o.created_at) >= %s
              AND COALESCE((
                  SELECT MIN(h.created_at)
                  FROM order_status_history h
                  WHERE h.order_id=o.id
                    AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
              ), o.created_at) < %s
            """,
            (cycle_start_at, cycle_end_at),
        )
        global_cycle_value = cur.fetchone()[0]
        global_cycle_limit, _, _ = get_cycle_team_target(
            cur, cycle_start_at, cycle_end_at
        )
        cur.close()
        conn.close()

        sections = [f"💼 Wallet{' · ' + str(target_id) if target_id != message.from_user.id else ''}"]
        if not swapper_row and not creator_row:
            sections.append("No available balance yet.")
        if swapper_row:
            balance, total_gift, cycle_started_at = swapper_row
            cycle_label = cycle_started_at.astimezone(BOT_TIMEZONE).strftime("%Y-%m-%d")
            sections.append(
                f"🔄 Swapper\nBalance: {balance} LP\n"
                f"🎁 Total Value: {total_gift} LP\n"
                f"📅 Value cycle: since {cycle_label}"
            )
        if creator_row:
            (
                available, first_confirmed, cycle_frozen, loyalty_frozen,
                creator_cycle_value, pending_withdrawals,
            ) = creator_row
            first_label = first_confirmed.astimezone(BOT_TIMEZONE).strftime("%Y-%m-%d")
            creator_cycle_label = (
                f"{cycle_start_at.astimezone(BOT_TIMEZONE).strftime('%d %b')} → "
                f"{cycle_end_at.astimezone(BOT_TIMEZONE).strftime('%d %b')}"
            )
            limit_text = (
                f"{format_money(global_cycle_limit)} LP"
                if Decimal(global_cycle_limit or 0) > 0 else "Not set"
            )
            sections.append(
                f"📅 Swap Creator\n"
                f"🗓 Cycle: {creator_cycle_label}\n"
                f"✅ Available balance: {format_money(available)} LP\n"
                f"💸 Pending withdrawals: {format_money(pending_withdrawals)} LP\n"
                f"🧊 Frozen cycle bonus (1.5%): {format_money(cycle_frozen)} LP\n"
                f"⏳ Frozen 90-day reward (2%): {format_money(loyalty_frozen)} LP\n"
                f"🎁 Your cycle Value: {format_money(creator_cycle_value)} LP\n"
                f"🌐 Global cycle Value: {format_money(global_cycle_value)} / {limit_text}\n"
                f"🚀 Started: {first_label}"
            )
        wallet_keyboard = None
        if target_id == message.from_user.id:
            wallet_keyboard = InlineKeyboardMarkup()
            wallet_keyboard.add(
                InlineKeyboardButton("💸 Withdrawal", callback_data="date_creator_withdrawal")
            )
        bot.send_message(
            message.chat.id,
            "\n\n".join(sections),
            reply_markup=wallet_keyboard,
        )
    except Exception as e:
        log("BALANCE ERROR", repr(e))
        notify_admin(f"❌ BALANCE ERROR: {repr(e)}")


@bot.message_handler(commands=["withdraw"])
@bot.message_handler(func=lambda message: message.text == "💸 Withdrawal")
def start_date_creator_withdrawal(message):
    send_date_creator_withdrawal_prompt(message.from_user.id, message.chat.id)


@bot.callback_query_handler(func=lambda call: call.data == "date_creator_withdrawal")
def start_date_creator_withdrawal_from_wallet(call):
    send_date_creator_withdrawal_prompt(call.from_user.id, call.message.chat.id)
    bot.answer_callback_query(call.id)


def send_date_creator_withdrawal_prompt(user_id, chat_id):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT available_balance FROM date_creator_wallets WHERE telegram_id=%s",
            (user_id,),
        )
        row = cur.fetchone()
    finally:
        cur.close()
        conn.close()
    if not row:
        bot.send_message(chat_id, "No available balance to withdraw yet.")
        return
    available = Decimal(row[0] or 0)
    if available <= 0:
        bot.send_message(chat_id, "No available balance to withdraw.")
        return
    msg = bot.send_message(
        chat_id,
        f"💸 Available for withdrawal: {format_money(available)} LP\n"
        "Enter the amount you want to withdraw:",
    )
    bot.register_next_step_handler(msg, submit_date_creator_withdrawal)


def submit_date_creator_withdrawal(message):
    if cancel_pending_flow_for_command(message):
        return
    try:
        amount = Decimal(message.text.strip().replace(",", ".")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, AttributeError):
        msg = bot.send_message(message.chat.id, "Enter a positive amount, for example 100")
        bot.register_next_step_handler(msg, submit_date_creator_withdrawal)
        return

    creator_id = message.from_user.id
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            UPDATE date_creator_wallets
            SET available_balance=available_balance-%s, updated_at=NOW()
            WHERE telegram_id=%s AND available_balance >= %s
            RETURNING available_balance
            """,
            (amount, creator_id, amount),
        )
        balance_row = cur.fetchone()
        if not balance_row:
            conn.rollback()
            bot.send_message(message.chat.id, "Not enough available balance.")
            return
        remaining_balance = balance_row[0]
        cur.execute(
            """
            INSERT INTO date_creator_withdrawals (creator_telegram_id, amount)
            VALUES (%s, %s)
            RETURNING id
            """,
            (creator_id, amount),
        )
        withdrawal_id = cur.fetchone()[0]
        add_audit(
            cur, creator_id, actor_name(message.from_user),
            "DATE_CREATOR_WITHDRAWAL_REQUESTED", "withdrawal", withdrawal_id,
            None, amount,
            f"reserved_from_available_balance; remaining={remaining_balance}",
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    keyboard = InlineKeyboardMarkup(row_width=2)
    keyboard.add(
        InlineKeyboardButton("✅ Approve", callback_data=f"dcwd_approve_{withdrawal_id}"),
        InlineKeyboardButton("❌ Reject", callback_data=f"dcwd_reject_{withdrawal_id}"),
    )
    request_text = (
        f"💸 Withdrawal request #{withdrawal_id}\n\n"
        f"Swap Creator: {actor_name(message.from_user)}\n"
        f"Telegram ID: {creator_id}\n"
        f"Amount: {format_money(amount)} LP\n"
        f"Remaining available balance: {format_money(remaining_balance)} LP"
    )
    sent_to_admin = False
    for admin_id in FULL_ADMIN_IDS:
        try:
            bot.send_message(admin_id, request_text, reply_markup=keyboard)
            sent_to_admin = True
        except Exception as e:
            log("WITHDRAWAL ADMIN NOTIFY ERROR", withdrawal_id, admin_id, repr(e))
    notify_admin(request_text)
    withdrawal_channel_queue.put((withdrawal_id, "REQUESTED"))
    bot.send_message(
        message.chat.id,
        f"✅ Withdrawal request #{withdrawal_id} for {format_money(amount)} LP sent to admins.\n"
        f"The amount is reserved until a decision.{'' if sent_to_admin else ' Admin notification is pending.'}",
    )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("dcwd_approve_") or call.data.startswith("dcwd_reject_")
)
def review_date_creator_withdrawal(call):
    if not require_admin_callback(call):
        return
    parts = call.data.split("_")
    action = parts[1]
    withdrawal_id = int(parts[2])
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT creator_telegram_id, amount, status
            FROM date_creator_withdrawals
            WHERE id=%s
            FOR UPDATE
            """,
            (withdrawal_id,),
        )
        row = cur.fetchone()
        if not row:
            conn.rollback()
            bot.answer_callback_query(call.id, "Withdrawal request not found", show_alert=True)
            return
        creator_id, amount, status = row
        if status != "PENDING":
            conn.rollback()
            bot.answer_callback_query(call.id, f"Already {status.lower()}", show_alert=True)
            return
        new_status = "APPROVED" if action == "approve" else "REJECTED"
        if new_status == "REJECTED":
            cur.execute(
                """
                UPDATE date_creator_wallets
                SET available_balance=available_balance+%s, updated_at=NOW()
                WHERE telegram_id=%s
                """,
                (amount, creator_id),
            )
        cur.execute(
            """
            UPDATE date_creator_withdrawals
            SET status=%s, reviewed_at=NOW(), reviewed_by_telegram_id=%s,
                reviewed_by_name=%s
            WHERE id=%s
            """,
            (new_status, call.from_user.id, actor_name(call.from_user), withdrawal_id),
        )
        add_audit(
            cur, call.from_user.id, actor_name(call.from_user),
            f"DATE_CREATOR_WITHDRAWAL_{new_status}", "withdrawal", withdrawal_id,
            "PENDING", new_status,
            f"creator={creator_id}; amount={amount}; "
            f"{'reserved amount kept for payout' if new_status == 'APPROVED' else 'reserved amount refunded'}",
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    decision = "approved ✅" if new_status == "APPROVED" else "rejected ❌"
    withdrawal_channel_queue.put((withdrawal_id, new_status))
    try:
        bot.send_message(
            creator_id,
            f"💸 Withdrawal request #{withdrawal_id} for {format_money(amount)} LP was {decision}."
            + (" The reserved amount was returned to your Wallet." if new_status == "REJECTED" else ""),
        )
    except Exception as e:
        log("WITHDRAWAL CREATOR NOTIFY ERROR", withdrawal_id, repr(e))
    try:
        bot.edit_message_text(
            f"{call.message.text}\n\nDecision: {decision}\nAdmin: {actor_name(call.from_user)}",
            call.message.chat.id,
            call.message.message_id,
        )
    except Exception as e:
        log("WITHDRAWAL ADMIN MESSAGE EDIT ERROR", withdrawal_id, repr(e))
    bot.answer_callback_query(call.id, f"Withdrawal {new_status.lower()}")


@bot.message_handler(commands=["setbalance"])
def set_master_balance(message):
    parsed = parse_admin_balance_command(message, "setbalance")
    if not parsed:
        return
    master_id, amount = parsed

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT balance FROM masters WHERE telegram_id = %s FOR UPDATE", (master_id,))
        current = cur.fetchone()
        if not current:
            conn.rollback()
            bot.send_message(message.chat.id, "🔄 Swapper account not found")
            return
        old_balance = current[0]
        cur.execute(
            "UPDATE masters SET balance = %s WHERE telegram_id = %s RETURNING balance",
            (amount, master_id),
        )
        row = cur.fetchone()
        add_audit(
            cur, message.from_user.id, actor_name(message.from_user),
            "SET_BALANCE", "master_balance", master_id, old_balance, row[0],
        )
        conn.commit()
        bot.send_message(message.chat.id, f"✅ Swapper {master_id} balance set to {row[0]} LP")
    finally:
        cur.close()
        conn.close()


@bot.message_handler(commands=["addbalance"])
def add_master_balance(message):
    parsed = parse_admin_balance_command(message, "addbalance")
    if not parsed:
        return
    master_id, amount = parsed

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute("SELECT balance FROM masters WHERE telegram_id = %s FOR UPDATE", (master_id,))
        current = cur.fetchone()
        if not current:
            conn.rollback()
            bot.send_message(message.chat.id, "🔄 Swapper account not found")
            return
        old_balance = current[0]
        cur.execute(
            """
            UPDATE masters
            SET balance = balance + %s
            WHERE telegram_id = %s
            RETURNING balance
            """,
            (amount, master_id),
        )
        row = cur.fetchone()
        add_audit(
            cur, message.from_user.id, actor_name(message.from_user),
            "ADD_BALANCE", "master_balance", master_id, old_balance, row[0],
        )
        conn.commit()
        bot.send_message(message.chat.id, f"💼 Swapper {master_id} balance: {row[0]} LP")
    finally:
        cur.close()
        conn.close()


@bot.message_handler(commands=["balances"])
def list_master_balances(message):
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT telegram_id, balance, is_active, is_online
            FROM masters
            WHERE is_active = TRUE
            ORDER BY telegram_id
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()

    if not rows:
        bot.send_message(message.chat.id, "🔄 No Swappers found")
        return

    lines = ["💼🔄 Swapper balances:"]
    for telegram_id, balance, is_active, is_online in rows:
        status = "active" if is_active else "inactive"
        online = "online" if is_online else "offline"
        lines.append(f"{telegram_id}: {balance} LP — {status}, {online}")

    chunk = ""
    for line in lines:
        candidate = f"{chunk}\n{line}" if chunk else line
        if len(candidate) > 3500:
            bot.send_message(message.chat.id, chunk)
            chunk = line
        else:
            chunk = candidate
    if chunk:
        bot.send_message(message.chat.id, chunk)


@bot.message_handler(commands=["stats"])
def show_master_statistics(message):
    text = master_statistics_text(message.from_user.id, "all")
    bot.send_message(message.chat.id, text, reply_markup=period_keyboard("mstats"))


@bot.callback_query_handler(func=lambda call: call.data.startswith("mstats_"))
def change_master_statistics_period(call):
    period = call.data.split("_", 1)[1]
    text = master_statistics_text(call.from_user.id, period)
    bot.edit_message_text(
        text,
        call.message.chat.id,
        call.message.message_id,
        reply_markup=period_keyboard("mstats"),
    )
    bot.answer_callback_query(call.id)


def lead_card(order_id, viewer_id, admin_access=False):
    conn = get_conn()
    cur = conn.cursor()
    try:
        ownership = (
            "TRUE"
            if admin_access
            else "o.master_telegram_id = %s AND o.created_at >= ("
                 "SELECT setting_value::TIMESTAMPTZ FROM app_settings "
                 "WHERE setting_key = 'statistics_started_at_gift_v1')"
        )
        params = (order_id,) if admin_access else (order_id, viewer_id)
        cur.execute(
            f"""
            SELECT
                o.id,
                COALESCE(o.profile_name, o.contact_text, '—'),
                o.client_username,
                o.created_at,
                COALESCE(o.order_status, o.status, '—'),
                o.price,
                o.meeting_at,
                o.time_from,
                o.time_to,
                o.source,
                o.paid_amount,
                o.payment_status,
                o.master_telegram_id,
                o.dispute_comment,
                o.dispute_blacklisted,
                o.is_returning_client,
                o.is_blacklisted_contact,
                o.gift_client_will_return,
                o.incall_outcall,
                o.address_text
            FROM orders o
            WHERE o.id = %s
              AND {ownership}
            """,
            params,
        )
        row = cur.fetchone()
        if not row:
            return None

        cur.execute(
            """
            SELECT old_status, new_status, payment_status, actor_name, created_at
            FROM order_status_history
            WHERE order_id = %s
            ORDER BY created_at
            """,
            (order_id,),
        )
        history = cur.fetchall()
    finally:
        cur.close()
        conn.close()

    (
        lead_id, client_name, username, created_at, status, price, meeting_at,
        time_from, time_to, source, paid_amount, payment_status, master_id,
        dispute_comment, dispute_blacklisted, is_returning_client, is_blacklisted_contact,
        gift_client_will_return, format_type, address_text,
    ) = row
    meeting = meeting_at.strftime("%Y-%m-%d %H:%M") if meeting_at else f"{time_from or '—'}–{time_to or '—'}"
    username_text = f"@{username}" if username else "—"
    history_lines = []
    for old_status, new_status, hist_payment, hist_actor, changed_at in history:
        transition = f"{old_status or '—'} → {new_status}"
        hist_payment_text = {
            "GIFT": "VALUE",
            "PAID": "VALUE",
            "NO_GIFT": "NO_VALUE",
        }.get(hist_payment, hist_payment or "—")
        history_lines.append(
            f"{changed_at.strftime('%Y-%m-%d %H:%M')} — {transition}"
            f" ({hist_payment_text}, {hist_actor or 'System'})"
        )
    history_text = "\n".join(history_lines) if history_lines else "No history"
    dispute_details = ""
    if dispute_comment:
        blacklist_text = "YES 🚫" if dispute_blacklisted else "NO"
        dispute_details = (
            f"\nDispute reason: {dispute_comment}"
            f"\nContact blacklisted: {blacklist_text}"
        )
    returning_details = "\n🔁 Returning Client: YES" if is_returning_client else ""
    blacklist_details = "\n🚫 Blacklisted contact: YES" if is_blacklisted_contact else ""
    return_prediction = {
        True: "YES ✅",
        False: "NO ❌",
        None: "Not answered",
    }[gift_client_will_return]
    final_amount_text = f"{format_money(paid_amount)} LP" if paid_amount is not None else "—"
    difference_text = (
        f"{format_money(Decimal(paid_amount) - Decimal(price or 0))} LP"
        if paid_amount is not None
        else "—"
    )
    payment_status_text = {
        "GIFT": "VALUE",
        "PAID": "VALUE",
        "NO_GIFT": "NO_VALUE",
    }.get(payment_status, payment_status or "—")

    return f"""📋 Lead #{lead_id}

Persona: {client_name}
Swap Creator: {username_text}
Created: {created_at.strftime('%Y-%m-%d %H:%M')}
Status: {status}
Payment: {payment_status_text}
Requested Value: {format_money(price)} LP
Final Value: {final_amount_text}
Difference: {difference_text}
Expected Mate to return: {return_prediction}
Meeting: {meeting}
Format: {format_type or '—'}
Address: {address_text or '—'}
Source: {source or 'Telegram Bot'}
🔄 Swapper ID: {master_id or '—'}
{returning_details}
{blacklist_details}
{dispute_details}

Status history:
{history_text}"""


@bot.message_handler(commands=["leads"])
def show_master_leads(message):
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT id, created_at, COALESCE(order_status, status, '—'),
                   COALESCE(paid_amount, price, 0)
            FROM orders
            WHERE master_telegram_id = %s
              AND created_at >= (
                  SELECT setting_value::TIMESTAMPTZ FROM app_settings
                  WHERE setting_key = 'statistics_started_at_gift_v1'
              )
            ORDER BY created_at DESC, id DESC
            LIMIT 20
            """,
            (message.from_user.id,),
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()

    if not rows:
        bot.send_message(message.chat.id, "You have no accepted leads")
        return
    kb = InlineKeyboardMarkup(row_width=1)
    for order_id, created_at, status, amount in rows:
        kb.add(
            InlineKeyboardButton(
                f"#{order_id} · {created_at.strftime('%Y-%m-%d')} · {status} · {format_money(amount)}",
                callback_data=f"lead_{order_id}",
            )
        )
    bot.send_message(message.chat.id, "📚 Your latest leads:", reply_markup=kb)


@bot.callback_query_handler(func=lambda call: call.data.startswith("lead_"))
def open_master_lead(call):
    order_id = int(call.data.split("_", 1)[1])
    text = lead_card(order_id, call.from_user.id)
    if not text:
        bot.answer_callback_query(call.id, "Lead not found or access denied")
        return
    bot.send_message(call.message.chat.id, text)
    bot.answer_callback_query(call.id)


def admin_panel_keyboard(user_id):
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("System statistics", callback_data="adm_stats"),
        InlineKeyboardButton("💼 Wallets", callback_data="adm_masters"),
        InlineKeyboardButton("TOP revenue", callback_data="adm_top_rev"),
        InlineKeyboardButton("TOP Value leads", callback_data="adm_top_date"),
        InlineKeyboardButton("TOP conversion", callback_data="adm_top_conv"),
    )
    kb.add(
        InlineKeyboardButton(
            "📔 Swap Journal",
            web_app=WebAppInfo(
                url=f"{RENDER_EXTERNAL_URL.rstrip('/')}/monthly-leads?token="
                f"{create_webapp_access_token(user_id)}"
            ),
        )
    )
    kb.add(InlineKeyboardButton("💃 Revenue by Persona", callback_data="adm_persona_rev"))
    kb.add(
        InlineKeyboardButton(
            "✏️ Edit Persona",
            web_app=WebAppInfo(
                url=f"{RENDER_EXTERNAL_URL.rstrip('/')}/edit-persona?token="
                f"{create_webapp_access_token(user_id)}"
            ),
        )
    )
    kb.add(InlineKeyboardButton("✏️ Edit Value", callback_data="adm_edit_gift"))
    kb.add(InlineKeyboardButton("💰 Top Up Swapper Balance", callback_data="adm_topup"))
    kb.add(InlineKeyboardButton("⭕ Circle 1 Members", callback_data="adm_circle_members"))
    return kb


def require_admin_callback(call):
    if is_admin(call.from_user.id):
        return True
    bot.answer_callback_query(call.id, "Access denied")
    return False


@bot.callback_query_handler(func=lambda call: call.data == "adm_circle_members")
def show_circle_1_members_callback(call):
    if not require_admin_callback(call):
        return
    bot.answer_callback_query(call.id, "Loading Circle 1 members")
    send_circle_1_members(call.message.chat.id)


@bot.callback_query_handler(func=lambda call: call.data == "adm_creator_limit")
def start_date_creator_limit(call):
    if not require_admin_callback(call):
        return
    bot.answer_callback_query(call.id, "This button was removed", show_alert=True)
    bot.send_message(
        call.message.chat.id,
        "✅ Swap Creator Limit was removed. Team Target is now built from Swappers' personal targets.",
        reply_markup=admin_panel_keyboard(call.from_user.id),
    )


def save_date_creator_limit(message):
    if cancel_pending_flow_for_command(message):
        return
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    try:
        amount = Decimal(message.text.strip().replace(",", ".")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, AttributeError):
        msg = bot.send_message(message.chat.id, "Enter a positive limit, for example 50000")
        bot.register_next_step_handler(msg, save_date_creator_limit)
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT setting_value FROM app_settings WHERE setting_key='date_creator_cycle_limit_v1'"
        )
        old_row = cur.fetchone()
        old_value = old_row[0] if old_row else None
        cur.execute(
            """
            INSERT INTO app_settings (setting_key, setting_value)
            VALUES ('date_creator_cycle_limit_v1', %s)
            ON CONFLICT (setting_key) DO UPDATE
            SET setting_value=EXCLUDED.setting_value
            """,
            (str(amount),),
        )
        add_audit(
            cur, message.from_user.id, actor_name(message.from_user),
            "SET_DATE_CREATOR_CYCLE_LIMIT", "app_setting",
            "date_creator_cycle_limit_v1", old_value, amount,
            "Global Value target for the 1.5% Swap Creator cycle reward",
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()
    bot.send_message(
        message.chat.id,
        f"✅ Global Swap Creator limit set to {format_money(amount)} LP for cycle 8→8.",
    )


@bot.message_handler(commands=["admin"])
@bot.message_handler(func=lambda message: message.text == "Admin Panel")
def show_admin_panel(message):
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    bot.send_message(
        message.chat.id,
        "🛠 Admin Panel",
        reply_markup=admin_panel_keyboard(message.from_user.id),
    )


@bot.callback_query_handler(func=lambda call: call.data == "adm_crm")
def show_admin_crm(call):
    if not require_admin_callback(call):
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT id, created_at, COALESCE(order_status, status, '—'),
                   price, paid_amount, master_telegram_id
            FROM orders
            ORDER BY created_at DESC, id DESC
            LIMIT 20
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()

    if not rows:
        bot.send_message(call.message.chat.id, "📋 CRM is empty")
        bot.answer_callback_query(call.id)
        return

    kb = InlineKeyboardMarkup(row_width=1)
    for order_id, created_at, status, initial_price, paid_amount, master_id in rows:
        paid_text = format_money(paid_amount) if paid_amount is not None else "—"
        difference_text = (
            format_money(Decimal(paid_amount) - Decimal(initial_price or 0))
            if paid_amount is not None
            else "—"
        )
        kb.add(
            InlineKeyboardButton(
                f"#{order_id} · {created_at.strftime('%Y-%m-%d')} · "
                f"{status} · {format_money(initial_price)}→{paid_text} · "
                f"Δ {difference_text} · 🔄 {master_id or '—'}",
                callback_data=f"adm_lead_{order_id}",
            )
        )
    bot.send_message(call.message.chat.id, "📋 CRM — latest Swap Requests:", reply_markup=kb)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == "adm_stats")
def show_admin_statistics(call):
    if not require_admin_callback(call):
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cycle_start = wallet_cycle_start_sql()
        cur.execute(
            f"""
            SELECT
                COUNT(*),
                COUNT(*) FILTER (WHERE master_telegram_id IS NOT NULL),
                COALESCE(SUM(paid_amount) FILTER (WHERE payment_status = 'GIFT'), 0),
                COALESCE(AVG(paid_amount) FILTER (WHERE payment_status = 'GIFT'), 0)
            FROM orders
            WHERE created_at >= {cycle_start}
            """
        )
        total_leads, dates, revenue, average = cur.fetchone()
        cur.execute(
            "SELECT COALESCE(SUM(GREATEST(-balance, 0)), 0) FROM masters WHERE is_active = TRUE"
        )
        debt = cur.fetchone()[0]
    finally:
        cur.close()
        conn.close()

    text = f"""📈 System statistics — current cycle from the 8th

Total leads: {total_leads}
Swaps assigned: {dates}
Revenue: {format_money(revenue)} LP
🔄 Swappers debt: {format_money(debt)} LP
Average check: {format_money(average)} LP"""
    bot.send_message(call.message.chat.id, text)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == "adm_persona_rev")
def show_admin_persona_revenue(call):
    if not require_admin_callback(call):
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cycle_start = wallet_cycle_start_sql()
        cur.execute(
            f"""
            SELECT
                profile_name,
                COALESCE(paid_amount, 0)
            FROM orders
            WHERE created_at >= {cycle_start}
              AND UPPER(COALESCE(payment_status, '')) IN ('GIFT', 'PAID')
            """
        )
        order_rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()

    totals_by_persona = {}
    for stored_persona, paid_amount in order_rows:
        persona = canonical_persona_name(stored_persona)
        summary = totals_by_persona.setdefault(
            persona, {"gift_leads": 0, "revenue": Decimal("0")}
        )
        summary["gift_leads"] += 1
        summary["revenue"] += Decimal(paid_amount or 0)
    rows = sorted(
        (
            (
                persona,
                summary["gift_leads"],
                summary["revenue"],
                summary["revenue"] / summary["gift_leads"],
            )
            for persona, summary in totals_by_persona.items()
        ),
        key=lambda row: (-row[2], -row[1], row[0].casefold()),
    )

    lines = ["💃 Revenue by Persona — current cycle from the 8th"]
    if not rows:
        lines.append("No Value leads in this cycle")
    else:
        for index, (persona, gift_leads, revenue, average_check) in enumerate(rows, start=1):
            lines.append(
                f"{index}. {persona} — {format_money(revenue)} LP, "
                f"{gift_leads} Value leads, avg {format_money(average_check)} LP"
            )
    bot.send_message(call.message.chat.id, "\n".join(lines))
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == "adm_masters")
def show_admin_masters(call):
    if not require_admin_callback(call):
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT telegram_id, balance, is_active, is_online
            FROM masters
            WHERE is_active = TRUE
            ORDER BY telegram_id
            """
        )
        swapper_rows = cur.fetchall()
        cur.execute(
            """
            SELECT telegram_id, available_balance
            FROM date_creator_wallets
            ORDER BY telegram_id
            """
        )
        creator_rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    if not swapper_rows and not creator_rows:
        bot.send_message(call.message.chat.id, "💼 No Wallets found")
        bot.answer_callback_query(call.id)
        return
    buttons = []
    for master_id, balance, active, online in swapper_rows:
        state = "🟢" if active and online else "⚪️"
        buttons.append(
            InlineKeyboardButton(
                f"{state} 🔄 Swapper {master_id} · {format_money(balance)} LP",
                callback_data=f"adm_master_{master_id}",
            )
        )
    for creator_id, available_balance in creator_rows:
        buttons.append(
            InlineKeyboardButton(
                f"📅 Swap Creator {creator_id} · "
                f"{format_money(available_balance)} LP",
                callback_data=f"adm_creator_wallet_{creator_id}",
            )
        )
    for offset in range(0, len(buttons), 80):
        kb = InlineKeyboardMarkup(row_width=1)
        for button in buttons[offset:offset + 80]:
            kb.add(button)
        title = "💼 All Wallets:" if offset == 0 else "💼 Wallets (continued):"
        bot.send_message(call.message.chat.id, title, reply_markup=kb)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_creator_wallet_"))
def show_admin_creator_wallet(call):
    if not require_admin_callback(call):
        return
    creator_id = int(call.data.rsplit("_", 1)[1])
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT
                w.available_balance,
                w.first_confirmed_value_at,
                COALESCE(SUM(r.value_amount), 0),
                COALESCE(SUM(r.immediate_reward), 0),
                COALESCE(SUM(r.cycle_reward) FILTER (WHERE r.cycle_status='FROZEN'), 0),
                COALESCE(SUM(r.loyalty_reward) FILTER (WHERE r.loyalty_status='FROZEN'), 0),
                COUNT(r.order_id)
            FROM date_creator_wallets w
            LEFT JOIN date_creator_rewards r ON r.creator_telegram_id=w.telegram_id
            WHERE w.telegram_id=%s
            GROUP BY w.telegram_id, w.available_balance, w.first_confirmed_value_at
            """,
            (creator_id,),
        )
        row = cur.fetchone()
        cur.execute(
            """
            SELECT COALESCE(SUM(amount), 0)
            FROM date_creator_withdrawals
            WHERE creator_telegram_id=%s AND status='PENDING'
            """,
            (creator_id,),
        )
        pending = cur.fetchone()[0]
    finally:
        cur.close()
        conn.close()
    if not row:
        bot.answer_callback_query(call.id, "Swap Creator wallet not found")
        return
    available, started, total_value, immediate_total, cycle_frozen, loyalty_frozen, dates = row
    started_text = (
        started.astimezone(BOT_TIMEZONE).strftime("%Y-%m-%d") if started else "—"
    )
    bot.send_message(
        call.message.chat.id,
        f"📅 Swap Creator Wallet {creator_id}\n\n"
        f"✅ Available balance: {format_money(available)} LP\n"
        f"💸 Pending withdrawals: {format_money(pending)} LP\n"
        f"🎁 Confirmed Value: {format_money(total_value)} LP ({dates} Swaps)\n"
        f"💰 Earned immediate fee (3%): {format_money(immediate_total)} LP\n"
        f"🧉 Frozen cycle bonus (1.5%): {format_money(cycle_frozen)} LP\n"
        f"⏳ Frozen 90-day reward (2%): {format_money(loyalty_frozen)} LP\n"
        f"🚀 Started: {started_text}",
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_master_"))
def show_admin_master_card(call):
    if not require_admin_callback(call):
        return
    master_id = int(call.data.rsplit("_", 1)[1])
    stats, _ = master_statistics(master_id, "all")
    if not stats:
        bot.answer_callback_query(call.id, "Swapper not found")
        return
    text = f"""🔄👤 Swapper {master_id}

Accepted Swaps: {stats['accepted']}
🎁 Value leads: {stats['paid_leads']}
Conversion: {stats['conversion']}%
Revenue: {format_money(stats['revenue'])} LP
Average check: {format_money(stats['average'])} LP
Balance/debt: {format_money(stats['balance'])} LP"""
    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("Latest leads", callback_data=f"adm_mleads_{master_id}"))
    bot.send_message(call.message.chat.id, text, reply_markup=kb)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_mleads_"))
def show_admin_master_leads(call):
    if not require_admin_callback(call):
        return
    master_id = int(call.data.rsplit("_", 1)[1])
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT id, created_at, COALESCE(order_status, status, '—')
            FROM orders
            WHERE master_telegram_id = %s
              AND created_at >= (
                  SELECT setting_value::TIMESTAMPTZ FROM app_settings
                  WHERE setting_key = 'statistics_started_at_gift_v1'
              )
            ORDER BY created_at DESC, id DESC LIMIT 20
            """,
            (master_id,),
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    kb = InlineKeyboardMarkup(row_width=1)
    for order_id, created_at, status in rows:
        kb.add(
            InlineKeyboardButton(
                f"#{order_id} · {created_at.strftime('%Y-%m-%d')} · {status}",
                callback_data=f"adm_lead_{order_id}",
            )
        )
    bot.send_message(call.message.chat.id, f"📚 Leads of Swapper {master_id}:", reply_markup=kb)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_lead_"))
def open_admin_lead(call):
    if not require_admin_callback(call):
        return
    order_id = int(call.data.rsplit("_", 1)[1])
    text = lead_card(order_id, call.from_user.id, admin_access=True)
    bot.send_message(call.message.chat.id, text or "Lead not found")
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_top_"))
def show_admin_top(call):
    if not require_admin_callback(call):
        return
    ranking = call.data.rsplit("_", 1)[1]
    order_expression = {
        "rev": "revenue DESC, paid_leads DESC",
        "date": "paid_leads DESC, revenue DESC",
        "conv": "conversion DESC, paid_leads DESC",
    }.get(ranking, "revenue DESC")
    conn = get_conn()
    cur = conn.cursor()
    try:
        cycle_start = wallet_cycle_start_sql()
        cur.execute(
            f"""
            SELECT * FROM (
                SELECT
                    m.telegram_id,
                    COUNT(o.id) FILTER (WHERE o.payment_status = 'GIFT') AS paid_leads,
                    COALESCE(SUM(o.paid_amount) FILTER (WHERE o.payment_status = 'GIFT'), 0) AS revenue,
                    CASE WHEN COUNT(o.id) = 0 THEN 0
                         ELSE 100.0 * COUNT(o.id) FILTER (WHERE o.payment_status = 'GIFT') / COUNT(o.id)
                    END AS conversion
                FROM masters m
                LEFT JOIN orders o
                  ON o.master_telegram_id = m.telegram_id
                 AND o.created_at >= {cycle_start}
                WHERE m.is_active = TRUE
                GROUP BY m.telegram_id
            ) ranked
            ORDER BY {order_expression}
            LIMIT 10
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    titles = {"rev": "revenue", "date": "Value leads", "conv": "conversion"}
    lines = [
        f"🏆🔄 TOP Swappers by {titles.get(ranking, 'revenue')} — current cycle from the 8th"
    ]
    for index, (master_id, paid_leads, revenue, conversion) in enumerate(rows, start=1):
        lines.append(
            f"{index}. {master_id} — {format_money(revenue)} LP, "
            f"{paid_leads} Value leads, {Decimal(conversion or 0).quantize(Decimal('0.01'))}%"
        )
    bot.send_message(call.message.chat.id, "\n".join(lines))
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == "adm_audit")
def show_admin_audit(call):
    if not require_admin_callback(call):
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT actor_name, action, entity_type, entity_id,
                   old_value, new_value, created_at
            FROM audit_log ORDER BY created_at DESC LIMIT 30
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()
    lines = ["🧾 Latest audit operations:"]
    for actor, action, entity_type, entity_id, old, new, created_at in rows:
        lines.append(
            f"{created_at.strftime('%Y-%m-%d %H:%M')} · {actor or 'System'} · {action}\n"
            f"{entity_type} {entity_id or ''}: {old or '—'} → {new or '—'}"
        )
    bot.send_message(call.message.chat.id, "\n\n".join(lines) if rows else "Audit log is empty")
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data == "adm_edit_gift")
def start_admin_edit_gift(call):
    if not require_admin_callback(call):
        return
    msg = bot.send_message(call.from_user.id, "✏️ Enter Date request ID:")
    bot.register_next_step_handler(msg, receive_admin_edit_gift_order)
    bot.answer_callback_query(call.id)


def receive_admin_edit_gift_order(message):
    if cancel_pending_flow_for_command(message):
        return
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    try:
        order_id = int(message.text.strip().lstrip("#"))
    except (ValueError, AttributeError):
        msg = bot.send_message(message.chat.id, "Enter a valid numeric Date request ID:")
        bot.register_next_step_handler(msg, receive_admin_edit_gift_order)
        return
    msg = bot.send_message(message.chat.id, f"🎁 Enter the correct Value amount for #{order_id} (LP):")
    bot.register_next_step_handler(msg, receive_admin_edit_gift_amount, order_id)


def receive_admin_edit_gift_amount(message, order_id):
    if cancel_pending_flow_for_command(message):
        return
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    try:
        amount = Decimal(message.text.strip().replace(",", "."))
        result = correct_gift_amount(
            order_id,
            amount,
            actor_id=message.from_user.id,
            actor_display=actor_name(message.from_user),
        )
    except (ValueError, InvalidOperation) as e:
        bot.send_message(message.chat.id, f"❌ Value was not changed: {e}")
        return
    except Exception as e:
        log("EDIT GIFT ERROR", repr(e))
        notify_admin(f"❌ EDIT VALUE ERROR for #{order_id}: {repr(e)}")
        bot.send_message(message.chat.id, "❌ Could not update Value. Check the admin log.")
        return

    bot.send_message(
        message.chat.id,
        f"""✅ Value corrected for Date request #{order_id}

🎁 Value: {format_money(result['old_amount'])} → {format_money(result['new_amount'])} LP
💸 Fee: {format_money(result['old_commission'])} → {format_money(result['new_commission'])} LP
💼 Swapper {result['master_id']} balance: {format_money(result['new_balance'])} LP""",
    )
    notify_admin(
        f"✏️ Value corrected for Date request #{order_id}\n"
        f"Value: {format_money(result['old_amount'])} → {format_money(result['new_amount'])} LP\n"
        f"Swapper: {result['master_id']}"
    )


@bot.callback_query_handler(func=lambda call: call.data == "adm_topup")
def choose_topup_swapper(call):
    if not require_admin_callback(call):
        return
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT telegram_id, balance, is_active
            FROM masters
            WHERE is_active = TRUE
            ORDER BY telegram_id
            LIMIT 50
            """
        )
        rows = cur.fetchall()
    finally:
        cur.close()
        conn.close()

    if not rows:
        bot.send_message(call.message.chat.id, "🔄 No Swappers found")
        bot.answer_callback_query(call.id)
        return

    kb = InlineKeyboardMarkup(row_width=1)
    for master_id, balance, is_active in rows:
        state = "🟢" if is_active else "⚪️"
        kb.add(
            InlineKeyboardButton(
                f"{state} {master_id} · {format_money(balance)} LP",
                callback_data=f"adm_topup_master_{master_id}",
            )
        )
    bot.send_message(call.message.chat.id, "💰 Choose a Swapper to top up:", reply_markup=kb)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_topup_master_"))
def request_topup_amount(call):
    if not require_admin_callback(call):
        return
    master_id = int(call.data.rsplit("_", 1)[1])
    admin_topups.pop(call.from_user.id, None)
    msg = bot.send_message(
        call.from_user.id,
        f"💵 Enter the top-up amount for Swapper {master_id} (LP):",
    )
    bot.register_next_step_handler(msg, receive_topup_amount, master_id)
    bot.answer_callback_query(call.id)


def receive_topup_amount(message, master_id):
    if cancel_pending_flow_for_command(message):
        return
    if not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    try:
        amount = Decimal(message.text.strip().replace(",", ".")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        if amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, AttributeError):
        msg = bot.send_message(message.chat.id, "Enter a positive amount, for example 500")
        bot.register_next_step_handler(msg, receive_topup_amount, master_id)
        return

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            "SELECT balance FROM masters WHERE telegram_id = %s AND is_active = TRUE",
            (master_id,),
        )
        row = cur.fetchone()
    finally:
        cur.close()
        conn.close()
    if not row:
        bot.send_message(message.chat.id, "🔄 Swapper account not found")
        return

    old_balance = Decimal(row[0])
    new_balance = old_balance + amount
    admin_topups[message.from_user.id] = {
        "master_id": master_id,
        "amount": amount,
    }
    kb = InlineKeyboardMarkup(row_width=2)
    kb.add(
        InlineKeyboardButton("✅ Confirm Top Up", callback_data=f"adm_topup_confirm_{master_id}"),
        InlineKeyboardButton("❌ Cancel", callback_data=f"adm_topup_cancel_{master_id}"),
    )
    bot.send_message(
        message.chat.id,
        f"""💰 Confirm balance top up

🔄 Swapper: {master_id}
💼 Current balance: {format_money(old_balance)} LP
➕ Top-up amount: {format_money(amount)} LP
✅ Balance after top up: {format_money(new_balance)} LP""",
        reply_markup=kb,
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_topup_cancel_"))
def cancel_topup(call):
    if not require_admin_callback(call):
        return
    admin_topups.pop(call.from_user.id, None)
    bot.edit_message_text("Top up cancelled", call.message.chat.id, call.message.message_id)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("adm_topup_confirm_"))
def confirm_topup(call):
    if not require_admin_callback(call):
        return
    master_id = int(call.data.rsplit("_", 1)[1])
    pending = admin_topups.get(call.from_user.id)
    if not pending or pending["master_id"] != master_id:
        bot.answer_callback_query(call.id, "Top-up request expired. Start again.", show_alert=True)
        return
    amount = pending["amount"]

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT balance FROM masters
            WHERE telegram_id = %s AND is_active = TRUE
            FOR UPDATE
            """,
            (master_id,),
        )
        row = cur.fetchone()
        if not row:
            conn.rollback()
            bot.answer_callback_query(call.id, "Swapper account not found", show_alert=True)
            return
        old_balance = Decimal(row[0])
        new_balance = old_balance + amount
        cur.execute(
            "UPDATE masters SET balance = %s WHERE telegram_id = %s",
            (new_balance, master_id),
        )
        add_audit(
            cur,
            call.from_user.id,
            actor_name(call.from_user),
            "ADMIN_TOP_UP",
            "master_balance",
            master_id,
            old_balance,
            new_balance,
            f"top_up_amount={amount}",
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    admin_topups.pop(call.from_user.id, None)
    bot.edit_message_text(
        f"""✅ Balance topped up

🔄 Swapper: {master_id}
➕ Added: {format_money(amount)} LP
💼 Balance: {format_money(old_balance)} → {format_money(new_balance)} LP""",
        call.message.chat.id,
        call.message.message_id,
    )
    bot.answer_callback_query(call.id, "Balance topped up")
    try:
        bot.send_message(
            master_id,
            f"💰 Your balance was topped up by {format_money(amount)} LP.\n"
            f"💼 New balance: {format_money(new_balance)} LP",
        )
    except Exception as e:
        log("TOP UP NOTIFICATION ERROR", master_id, repr(e))
    notify_admin(
        f"💰 Swapper balance topped up\n"
        f"Admin: {actor_name(call.from_user)}\n"
        f"Swapper: {master_id}\n"
        f"Amount: {format_money(amount)} LP\n"
        f"Balance: {format_money(old_balance)} → {format_money(new_balance)} LP"
    )


@bot.message_handler(func=lambda message: message.text in ("Create Date", "Swap"))
def create_order(message):
    send_main_menu(message.chat.id, "Tap Swap to open the Mini App.")


@bot.message_handler(func=lambda message: message.text == "Create Persona")
def open_create_persona(message):
    send_main_menu(message.chat.id, "Tap Create Persona to open the Mini App.")


def get_contact(message):
    user_data[message.chat.id]["contact_text"] = message.text
    user_data[message.chat.id]["date_type"] = "—"
    msg = bot.send_message(message.chat.id, "Enter Value (LP):")
    bot.register_next_step_handler(msg, get_price)


@bot.callback_query_handler(func=lambda call: call.data.startswith("dt_"))
def select_date_type(call):
    try:
        date_type = call.data.replace("dt_", "")
        user_data[call.from_user.id]["date_type"] = date_type

        msg = bot.send_message(call.from_user.id, "Enter Value (LP):")
        bot.register_next_step_handler(msg, get_price)
        bot.answer_callback_query(call.id)
    except Exception as e:
        log("DATE TYPE ERROR", repr(e))
        notify_admin(f"❌ DATE TYPE ERROR: {repr(e)}")


def get_price(message):
    if cancel_pending_flow_for_command(message):
        return
    try:
        user_data[message.chat.id]["price"] = int(message.text)
    except ValueError:
        msg = bot.send_message(message.chat.id, "Enter Value as a number, for example 288")
        bot.register_next_step_handler(msg, get_price)
        return

    bot.send_message(
        message.chat.id,
        "Select format:",
        reply_markup=format_keyboard(),
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith("fmt_"))
def select_format(call):
    try:
        fmt = call.data.replace("fmt_", "")
        user_data[call.from_user.id]["format_type"] = fmt

        time_picker_keyboard = InlineKeyboardMarkup()
        time_picker_keyboard.add(
            InlineKeyboardButton(
                "🎡 Open time roulette",
                web_app=WebAppInfo(url=f"{RENDER_EXTERNAL_URL.rstrip('/')}/time-picker"),
            )
        )
        bot.send_message(
            call.from_user.id,
            "🕐 Choose start and end time with the roulette:",
            reply_markup=time_picker_keyboard,
        )
        bot.answer_callback_query(call.id)
    except Exception as e:
        log("FORMAT ERROR", repr(e))
        notify_admin(f"❌ FORMAT ERROR: {repr(e)}")


@bot.message_handler(content_types=["web_app_data"])
def receive_time_picker(message):
    try:
        payload = json.loads(message.web_app_data.data)
    except (TypeError, ValueError, json.JSONDecodeError) as e:
        bot.send_message(message.chat.id, f"❌ Invalid Mini App response: {e}.")
        return

    if payload.get("type") == "wallet_withdrawal":
        send_date_creator_withdrawal_prompt(message.from_user.id, message.chat.id)
        return

    try:
        if payload.get("start_wall") and payload.get("end_wall"):
            start_at = datetime.fromisoformat(payload["start_wall"]).replace(
                tzinfo=BOT_TIMEZONE
            )
            end_at = datetime.fromisoformat(payload["end_wall"]).replace(
                tzinfo=BOT_TIMEZONE
            )
        else:
            start_at = datetime.fromtimestamp(int(payload["start_ts"]), BOT_TIMEZONE)
            end_at = datetime.fromtimestamp(int(payload["end_ts"]), BOT_TIMEZONE)
        now = datetime.now(BOT_TIMEZONE)
        if start_at < now + timedelta(minutes=4):
            raise ValueError("Start time must be at least 5 minutes from now")
        if start_at > now + timedelta(days=7):
            raise ValueError("Start time cannot be more than 7 days ahead")
        if end_at < start_at + timedelta(minutes=30):
            raise ValueError("End time must be at least 30 minutes after start")
        if end_at > start_at + timedelta(hours=24):
            raise ValueError("Swap duration cannot exceed 24 hours")
    except (KeyError, TypeError, ValueError) as e:
        bot.send_message(message.chat.id, f"❌ Invalid Date request: {e}. Open Swap again.")
        return

    today = now.date()
    if payload.get("type") == "create_date":
        contact = str(payload.get("contact", "")).strip()
        if len(contact) < 3 or len(contact) > 200:
            bot.send_message(message.chat.id, "❌ Mate must contain 3–200 characters.")
            return
        try:
            price = Decimal(str(payload.get("price", "")).replace(",", ".")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            if price <= 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            bot.send_message(message.chat.id, "❌ Enter a positive Value amount.")
            return
        format_type = payload.get("format")
        if format_type not in ("Incall", "Outcall"):
            bot.send_message(message.chat.id, "❌ Select Incall or Outcall.")
            return
        address_text = " ".join(str(payload.get("address", "")).split()).strip()
        if format_type == "Outcall" and not 3 <= len(address_text) <= 300:
            bot.send_message(message.chat.id, "❌ Enter a valid Outcall address.")
            return
        if format_type == "Incall":
            address_text = ""
        persona = payload.get("persona")
        if persona not in load_active_persona_names():
            bot.send_message(message.chat.id, "❌ Select a Persona from the list.")
            return
        user_data[message.from_user.id] = {
            "contact_text": contact,
            "voice_source": str(payload.get("voice_source") or "")[:97],
            "date_type": "—",
            "price": price,
            "format_type": format_type,
            "address_text": address_text,
            "meeting_at": start_at,
            "time_from": time_choice_label(start_at, today),
            "time_to": time_choice_label(end_at, today),
        }
        save_order(message, persona, message.from_user)
        return

    data = user_data.get(message.from_user.id)
    if payload.get("type") != "date_time":
        bot.send_message(message.chat.id, "❌ Unexpected Mini App response.")
        return
    if data is None:
        bot.send_message(message.chat.id, "Time selection expired. Tap Swap again.")
        return
    data["meeting_at"] = start_at
    data["time_from"] = time_choice_label(start_at, today)
    data["time_to"] = time_choice_label(end_at, today)
    bot.send_message(
        message.chat.id,
        f"✅ Time selected: {data['time_from']}–{data['time_to']}",
    )
    bot.send_message(
        message.chat.id,
        "Select Persona:",
        reply_markup=persona_keyboard(),
    )


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("starttime_") and call.data[10:].isdigit()
)
def select_start_time(call):
    if call.from_user.id not in user_data:
        bot.answer_callback_query(call.id, "Time selection expired. Open Swap and try again.", show_alert=True)
        return
    start_at = datetime.fromtimestamp(int(call.data[10:]), BOT_TIMEZONE)
    minimum_start = datetime.now(BOT_TIMEZONE) + timedelta(minutes=4)
    if start_at < minimum_start:
        bot.answer_callback_query(call.id, "This time has passed. Select format again.", show_alert=True)
        return
    today = datetime.now(BOT_TIMEZONE).date()
    user_data[call.from_user.id]["meeting_at"] = start_at
    user_data[call.from_user.id]["time_from"] = time_choice_label(start_at, today)
    bot.edit_message_text(
        f"🕐 Start time: {start_at.strftime('%H:%M')}\n\n"
        "Select end time (minimum duration is 30 minutes):",
        call.message.chat.id,
        call.message.message_id,
        reply_markup=end_time_keyboard(start_at),
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("endtime_") and call.data[8:].isdigit()
)
def select_end_time(call):
    data = user_data.get(call.from_user.id)
    if not data or "meeting_at" not in data:
        bot.answer_callback_query(call.id, "Time selection expired. Swap again.", show_alert=True)
        return
    end_at = datetime.fromtimestamp(int(call.data[8:]), BOT_TIMEZONE)
    start_at = data["meeting_at"]
    if end_at < start_at + timedelta(minutes=30):
        bot.answer_callback_query(call.id, "End time must be at least 30 minutes later", show_alert=True)
        return
    data["time_to"] = time_choice_label(end_at, datetime.now(BOT_TIMEZONE).date())
    bot.edit_message_text(
        f"✅ Time selected: {data['time_from']}–{data['time_to']}",
        call.message.chat.id,
        call.message.message_id,
    )
    bot.send_message(
        call.from_user.id,
        "Select Persona:",
        reply_markup=persona_keyboard(),
    )
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(func=lambda call: call.data.startswith("persona_"))
def select_persona(call):
    persona_key = call.data[len("persona_"):]
    persona = PERSONA_OPTIONS.get(persona_key)
    if persona is None or call.from_user.id not in user_data:
        bot.answer_callback_query(call.id, "Persona selection expired. Swap again.", show_alert=True)
        return
    if persona not in load_active_persona_names():
        bot.answer_callback_query(call.id, "This Persona is no longer available. Open Swap again.", show_alert=True)
        return
    bot.answer_callback_query(call.id, f"Persona: {persona}")
    save_order(call.message, persona, call.from_user)


def save_order(message, selected_persona=None, selected_user=None):
    try:
        data = user_data[message.chat.id]
        data["profile_name"] = selected_persona or message.text.strip()
        order_user = selected_user or message.from_user
        normalized_phone = normalize_contact_phone(data["contact_text"])
        client_fingerprint = contact_fingerprint(normalized_phone)

        identity = (order_user.id, data["contact_text"], data.get("voice_source"))
        chat = None if IS_STAGING else returning.verified_chat(*identity)
        mate = data["contact_text"] if chat else None
        key = returning.lookup([identity]).get(chat) if chat else returning.history_key(client_fingerprint)
        listed = key in HISTORICAL_KEYS
        conn = get_conn()
        cur = conn.cursor()
        if mate and not key:
            cur.execute("""SELECT history_key FROM orders WHERE history_mate=%s
                           AND history_key IS NOT NULL ORDER BY id DESC LIMIT 1""", (mate,))
            prior = cur.fetchone()
            key = prior[0] if prior else None
            listed = key in HISTORICAL_KEYS
        cur.execute("""SELECT EXISTS(SELECT 1 FROM orders WHERE
                       (history_key=%s OR history_mate=%s OR normalized_contact_phone=%s)
                       AND UPPER(payment_status) IN ('GIFT','PAID'))""", (key, mate, normalized_phone))
        is_returning_client = bool(cur.fetchone()[0] or listed)
        is_blacklisted_contact = False
        if client_fingerprint:
            cur.execute(
                """
                SELECT 1 FROM blacklisted_contacts
                WHERE client_fingerprint = %s AND is_active = TRUE
                """,
                (client_fingerprint,),
            )
            is_blacklisted_contact = cur.fetchone() is not None
        data["is_returning_client"] = is_returning_client
        data["is_blacklisted_contact"] = is_blacklisted_contact

        cur.execute(
            """
            INSERT INTO orders (
                service_type,
                price,
                client_telegram_id,
                client_username,
                contact_text,
                voice_source,
                incall_outcall,
                address_text,
                time_from,
                time_to,
                meeting_at,
                profile_name,
                normalized_contact_phone,
                history_key, history_mate, history_whitelisted,
                is_returning_client,
                is_blacklisted_contact,
                status,
                order_status,
                payment_status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'NEW', 'NEW', 'NO_GIFT')
            RETURNING id
            """,
            (
                data["date_type"],
                data["price"],
                message.chat.id,
                order_user.username,
                data["contact_text"],
                data.get("voice_source", ""),
                data["format_type"],
                data.get("address_text") or None,
                data["time_from"],
                data["time_to"],
                data["meeting_at"],
                data["profile_name"],
                normalized_phone,
                key, mate, listed,
                is_returning_client,
                is_blacklisted_contact,
            ),
        )

        order_id = cur.fetchone()[0]
        if client_fingerprint:
            cur.execute(
                """
                INSERT INTO known_clients (
                    client_fingerprint, first_seen_order_id, source, updated_at
                )
                VALUES (%s, %s, 'Telegram Bot', NOW())
                ON CONFLICT (client_fingerprint) DO UPDATE
                SET updated_at = NOW()
                """,
                (client_fingerprint, order_id),
            )
        add_status_history(cur, order_id, None, "NEW", "NO_GIFT", order_user)
        add_audit(
            cur,
            order_user.id,
            actor_name(order_user),
            "CREATE_LEAD",
            "order",
            order_id,
            None,
            "NEW",
            f"returning_client={str(is_returning_client).lower()}; "
            f"blacklisted_contact={str(is_blacklisted_contact).lower()}",
        )
        conn.commit()
        cur.close()
        conn.close()

        if not IS_STAGING and data.get("voice_source"):
            voice_events.put(("submitted", (order_id, data["contact_text"], message.chat.id,
                                             None, None, data["voice_source"])))
        lead_dispatch_queue.put((order_id, dict(data)))

        user_data.pop(message.chat.id, None)

        send_main_menu(
            message.chat.id,
            f"Date request #{order_id} created and sent.",
        )

        returning_label = "\n🔁 Returning Client: YES" if is_returning_client else ""
        blacklist_label = "\n🚫 Blacklisted contact: YES" if is_blacklisted_contact else ""
        address_label = (
            f"Address: {data['address_text']}\n"
            if data.get("address_text") else ""
        )
        notify_admin(f"""🆕 New Swap Request #{order_id}

Swap Creator TG ID: {message.chat.id}
Swap Creator username: @{order_user.username if order_user.username else 'none'}
Mate: {data['contact_text']}
Value: {data['price']} LP
Format: {data['format_type']}
{address_label}Time: {data['time_from']}-{data['time_to']}
Persona: {data['profile_name']}
{returning_label}
{blacklist_label}
""")

    except Exception as e:
        log("SAVE ORDER ERROR", repr(e))
        notify_admin(f"❌ Error creating swap request: {repr(e)}")
        user_data.pop(message.chat.id, None)
        try:
            send_main_menu(message.chat.id, f"Error: {e}")
        except Exception as send_err:
            log("SEND ERROR IN SAVE ORDER", repr(send_err))


def send_order_to_masters(order_id, data):
    conn = get_conn()
    cur = conn.cursor()

    cur.execute(
        """
        SELECT telegram_id
        FROM masters
        WHERE is_active = TRUE
          AND is_online = TRUE
        """
    )
    masters = cur.fetchall()

    returning_label = "\n🔁 Returning Client" if data.get("is_returning_client") else ""
    blacklist_label = "\n🚫 Blacklisted contact" if data.get("is_blacklisted_contact") else ""
    address_label = f"Address: {data['address_text']}\n" if data.get("address_text") else ""
    text = f"""🆕 New Swap Request #{order_id}

Mate: {data['contact_text']}
Value: {data['price']} LP
Format: {data['format_type']}
{address_label}Time: {data['time_from']}-{data['time_to']}
Persona: {data['profile_name']}
{returning_label}
{blacklist_label}
"""

    kb = InlineKeyboardMarkup()
    kb.add(InlineKeyboardButton("✅ Accept", callback_data=f"accept_{order_id}"))

    for master in masters:
        telegram_id = master[0]
        try:
            bot.send_message(telegram_id, text, reply_markup=kb)
            log("ORDER SENT TO MASTER", telegram_id)
        except Exception as e:
            log("SEND ORDER ERROR TO MASTER", telegram_id, repr(e))
            notify_admin(f"❌ Could not send request #{order_id} to Swapper {telegram_id}: {repr(e)}")

    notify_admin("📨 Date request sent to Swappers:\n\n" + text)

    cur.close()
    conn.close()


def voice_outcome(order_id):
    if IS_STAGING:
        return None
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id, contact_text, client_telegram_id, master_telegram_id, profile_name,
                              voice_source, payment_status, order_status
                       FROM orders WHERE id = %s AND NULLIF(voice_source, '') IS NOT NULL""", (order_id,))
        row = cur.fetchone()
        cur.close()
    finally:
        conn.close()
    if row and row[3]:
        if row[6] in ("GIFT", "PAID"):
            return "value", row[:6]
        if "DISPUTE" in row[6:]:
            return "disputed", row[:6]
    return None


def voice_event_worker():
    while True:
        event, order = voice_events.get()
        try:
            if event == "outcome":
                result = voice_outcome(order[0])
                if not result:
                    continue
                event, order = result
            if not publish_event(order, event):
                log("VOICE SWAP EVENT NOT CONFIRMED", order[0], event)
        except Exception as exc:
            log("VOICE SWAP EVENT ERROR", order[0], type(exc).__name__)
        finally:
            voice_events.task_done()


def lead_dispatch_worker():
    while True:
        order_id, data = lead_dispatch_queue.get()
        try:
            send_order_to_masters(order_id, data)
        except Exception as e:
            log("LEAD DISPATCH WORKER ERROR", order_id, repr(e))
            notify_admin(f"❌ Could not dispatch request #{order_id}: {repr(e)}")
        finally:
            lead_dispatch_queue.task_done()


def complete_accepted_order_group(order_id, master_id, client_id):
    try:
        invite_link, group_chat_id = create_order_group(order_id)
        group_chat_id = int(f"-100{group_chat_id}")

        notify_admin(f"""✅ Group created for Swap Request #{order_id}

🔄 Swapper TG ID: {master_id}
Swap Creator TG ID: {client_id}
Group ID: {group_chat_id}
Invite: {invite_link}
""")

        try:
            send_main_menu(
                client_id,
                f"✅ Swapper accepted swap request #{order_id}\nHere is your chat link:\n{invite_link}",
            )
        except Exception as e:
            log("SEND TO CLIENT ERROR", repr(e))
            notify_admin(f"❌ Could not send invite to Swap Creator for request #{order_id}: {repr(e)}")

        try:
            bot.send_message(
                master_id,
                f"✅ Date request #{order_id} is yours\nHere is your chat link:\n{invite_link}",
            )
        except Exception as e:
            log("SEND TO MASTER ERROR", repr(e))
            notify_admin(f"❌ Could not send invite to Swapper for request #{order_id}: {repr(e)}")

        try:
            send_and_pin_group_card(
                group_chat_id,
                build_group_status_text(order_id, "IN_CHAT", "NO_GIFT"),
                order_group_keyboard(order_id, group_chat_id),
            )
            notify_admin(f"📨 Status card sent to group for request #{order_id}")
        except Exception as e:
            log("SEND STATUS CARD TO GROUP ERROR", repr(e))

        try:
            order = request_mate(group_chat_id, order_id)
            if order and order[5] and not publish_invite(order, invite_link):
                log("VOICE GROUP LINK NOT CONFIRMED", order_id)
        except Exception as e:
            log("VOICE GROUP LINK ERROR", order_id, type(e).__name__)
            notify_admin(f"❌ Could not send status card to group for request #{order_id}: {repr(e)}")
    except Exception as e:
        log("GROUP CREATION WORKER ERROR", order_id, repr(e))
        notify_admin(f"❌ GROUP CREATION ERROR for request #{order_id}: {repr(e)}")
        try:
            bot.send_message(
                master_id,
                f"❌ Could not create the group for request #{order_id}. The admin has been notified.",
            )
        except Exception as send_error:
            log("GROUP CREATION FAILURE MESSAGE ERROR", order_id, repr(send_error))


def group_creation_worker():
    while True:
        order_id, master_id, client_id = group_creation_queue.get()
        try:
            complete_accepted_order_group(order_id, master_id, client_id)
        finally:
            with group_creation_pending_lock:
                group_creation_pending.discard(order_id)
            group_creation_queue.task_done()


def queue_group_creation(order_id, master_id, client_id):
    with group_creation_pending_lock:
        if order_id in group_creation_pending:
            return False
        group_creation_pending.add(order_id)
    group_creation_queue.put((order_id, master_id, client_id))
    return True


def group_deletion_worker():
    while True:
        order_id, group_chat_id = group_deletion_queue.get()
        try:
            for attempt in range(1, 4):
                try:
                    delete_order_group(order_id, group_chat_id)
                    log("SWAP REQUEST GROUP DELETED", order_id, group_chat_id)
                    break
                except Exception as e:
                    log(
                        "SWAP REQUEST GROUP DELETE ERROR",
                        order_id,
                        group_chat_id,
                        f"attempt={attempt}",
                        repr(e),
                    )
                    if attempt == 3:
                        notify_admin(
                            f"❌ Could not delete Telegram group for Swap Request #{order_id}. "
                            "The lead and its history remain in CRM."
                        )
                    else:
                        time.sleep(2 * attempt)
        finally:
            group_deletion_queue.task_done()


def queue_group_deletion(order_id, group_chat_id):
    if group_chat_id:
        group_deletion_queue.put((order_id, group_chat_id))


def dispute_channel_worker():
    while True:
        order_id = dispute_channel_queue.get()
        try:
            send_dispute_to_channel(order_id)
            log("DISPUTE SENT TO CHANNEL", order_id)
        except Exception as e:
            log("DISPUTE CHANNEL SEND ERROR", order_id, repr(e))
            notify_admin(f"❌ Could not send Dispute #{order_id} to the Disputes channel")
        finally:
            dispute_channel_queue.task_done()


def gift_channel_worker():
    while True:
        order_id = gift_channel_queue.get()
        try:
            send_gift_to_channel(order_id)
            log("GIFT SENT TO CHANNEL", order_id)
        except Exception as e:
            log("GIFT CHANNEL SEND ERROR", order_id, repr(e))
            notify_admin(f"❌ Could not send Value #{order_id} to the Values channel")
        finally:
            gift_channel_queue.task_done()


def withdrawal_channel_worker():
    while True:
        withdrawal_id, event = withdrawal_channel_queue.get()
        try:
            send_withdrawal_to_channel(withdrawal_id, event)
            log("WITHDRAWAL SENT TO CHANNEL", withdrawal_id, event)
        except Exception as e:
            log("WITHDRAWAL CHANNEL SEND ERROR", withdrawal_id, event, repr(e))
            notify_admin(
                f"❌ Could not send Withdrawal #{withdrawal_id} ({event}) to the Withdrawals group"
            )
        finally:
            withdrawal_channel_queue.task_done()


def prepare_withdrawal_channel():
    try:
        invite_link, _, _, created = ensure_withdrawal_channel()
        if created:
            for admin_id in FULL_ADMIN_IDS:
                try:
                    bot.send_message(
                        admin_id,
                        "💸 SwapDate Withdrawals admin group created. "
                        f"Open and join it here:\n{invite_link}",
                    )
                except Exception as e:
                    log("WITHDRAWAL GROUP INVITE ERROR", admin_id, repr(e))
        log("WITHDRAWAL GROUP READY", invite_link)
    except Exception as e:
        log("WITHDRAWAL GROUP SETUP ERROR", repr(e))
        notify_admin(f"❌ Could not prepare the Withdrawals group: {repr(e)}")


def prepare_gift_channel():
    try:
        invite_link, _, _, created = ensure_gift_channel()
        if created:
            for admin_id in FULL_ADMIN_IDS:
                try:
                    bot.send_message(
                        admin_id,
                        "🎁 SwapDate Values channel created. "
                        f"Open and join it here:\n{invite_link}",
                    )
                except Exception as e:
                    log("GIFT CHANNEL INVITE ERROR", admin_id, repr(e))
        log("GIFT CHANNEL READY", invite_link)
    except Exception as e:
        log("GIFT CHANNEL SETUP ERROR", repr(e))
        notify_admin(f"❌ Could not prepare the Values channel: {repr(e)}")


def prepare_dispute_channel():
    try:
        invite_link, _, _, created = ensure_dispute_channel()
        if created:
            for admin_id in FULL_ADMIN_IDS:
                try:
                    bot.send_message(
                        admin_id,
                        "⚠️ SwapDate Disputes channel created. "
                        f"Open and join it here:\n{invite_link}",
                    )
                except Exception as e:
                    log("DISPUTE CHANNEL INVITE ERROR", admin_id, repr(e))
        log("DISPUTE CHANNEL READY", invite_link)
    except Exception as e:
        log("DISPUTE CHANNEL SETUP ERROR", repr(e))
        notify_admin(f"❌ Could not prepare the Disputes channel: {repr(e)}")


def archive_channel_cleanup_worker():
    time.sleep(20)
    while True:
        try:
            deleted_counts = cleanup_archive_channels()
            log("ARCHIVE CHANNELS CLEANED", deleted_counts)
        except Exception as e:
            log("ARCHIVE CHANNEL CLEANUP ERROR", repr(e))
            notify_admin(f"❌ Could not clean old Values/Disputes channel messages: {repr(e)}")
        time.sleep(ARCHIVE_CHANNEL_CLEANUP_INTERVAL_SECONDS)


@bot.callback_query_handler(func=lambda call: call.data.startswith("accept_"))
def accept_order(call):
    try:
        log("ACCEPT HANDLER FIRED", call.data, call.from_user.id)

        order_id = int(call.data.split("_")[1])
        master_id = call.from_user.id

        conn = get_conn()
        cur = conn.cursor()

        cur.execute(
            """
            SELECT order_status, payment_status, status, master_telegram_id,
                   client_telegram_id, tg_group_id
            FROM orders
            WHERE id = %s
            FOR UPDATE
            """,
            (order_id,),
        )
        previous = cur.fetchone()
        if not previous:
            conn.rollback()
            cur.close()
            conn.close()
            answer_callback_safely(call.id, "Request not found")
            return
        (
            old_status,
            old_payment_status,
            legacy_status,
            assigned_master_id,
            existing_client_id,
            existing_group_id,
        ) = previous

        cur.execute(
            """
            UPDATE orders
            SET status = 'ASSIGNED',
                order_status = 'ASSIGNED',
                master_telegram_id = %s,
                accepted_at = NOW()
            WHERE id = %s
              AND status = 'NEW'
            RETURNING client_telegram_id, payment_status, contact_text, voice_source
            """,
            (master_id, order_id),
        )

        row = cur.fetchone()

        if not row:
            conn.rollback()
            cur.close()
            conn.close()
            if (
                assigned_master_id == master_id
                and existing_group_id is None
                and (old_status == "ASSIGNED" or legacy_status == "ASSIGNED")
            ):
                queued = queue_group_creation(order_id, master_id, existing_client_id)
                answer_callback_safely(
                    call.id,
                    "Accepted — creating the group…" if queued else "Group creation is already running",
                )
                notify_admin(
                    f"🔄 Recovered group creation for request #{order_id}\n"
                    f"🔄 Swapper TG ID: {master_id}\nSwap Creator TG ID: {existing_client_id}"
                )
                return
            answer_callback_safely(call.id, "This request was already taken")
            notify_admin(f"⚠️ Accept attempt for already taken request #{order_id}")
            return

        client_id, payment_status, mate, source = row
        add_status_history(cur, order_id, "NEW", "ASSIGNED", payment_status, call.from_user)
        add_audit(
            cur, master_id, actor_name(call.from_user), "ACCEPT_LEAD",
            "order", order_id, "NEW", "ASSIGNED",
        )
        conn.commit()
        cur.close()
        conn.close()

        if not IS_STAGING and source:
            voice_events.put(("assigned", (order_id, mate, client_id, master_id, None, source)))
        queue_group_creation(order_id, master_id, client_id)
        answer_callback_safely(call.id, "Accepted — creating the group…")
        try:
            bot.send_message(master_id, f"✅ Request #{order_id} accepted. Creating the group…")
        except Exception as e:
            log("ACCEPT CONFIRMATION MESSAGE ERROR", order_id, repr(e))
        notify_admin(
            f"✅ Swapper accepted request #{order_id}\n"
            f"🔄 Swapper TG ID: {master_id}\nSwap Creator TG ID: {client_id}"
        )

    except Exception as e:
        log("ACCEPT ERROR", repr(e))
        notify_admin(f"❌ ACCEPT ERROR: {repr(e)}")


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("gift_") or call.data.startswith("paid_")
)
def mark_paid(call):
    try:
        order_id = int(call.data.split("_")[1])
        master_id = call.from_user.id

        conn = get_conn()
        cur = conn.cursor()

        cur.execute(
            """
            SELECT payment_status, master_telegram_id
            FROM orders
            WHERE id = %s
            """,
            (order_id,),
        )
        row = cur.fetchone()
        cur.close()
        conn.close()

        if not row:
            bot.answer_callback_query(call.id, "Request not found")
            return

        payment_status, assigned_master_id = row
        if assigned_master_id != master_id:
            bot.answer_callback_query(call.id, "Only the assigned Swapper can send Value")
            return

        if payment_status in ("PAID", "GIFT"):
            bot.answer_callback_query(call.id, "Value was already recorded")
            return

        msg = bot.send_message(
            master_id,
            f"Enter the total Value amount for request #{order_id} (LP):",
        )
        bot.register_next_step_handler(
            msg,
            save_paid_amount,
            order_id,
            call.message.chat.id,
        )
        bot.answer_callback_query(call.id, "Enter the total amount in private chat")

    except Exception as e:
        log("GIFT ERROR", repr(e))
        notify_admin(f"❌ VALUE ERROR: {repr(e)}")


def save_paid_amount(message, order_id, source_group_id):
    if cancel_pending_flow_for_command(message):
        return
    try:
        raw_amount = message.text.strip().replace(",", ".")
        paid_amount = Decimal(raw_amount).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if paid_amount <= 0:
            raise InvalidOperation
    except (InvalidOperation, AttributeError):
        msg = bot.send_message(message.chat.id, "Enter a positive amount, for example 288")
        bot.register_next_step_handler(msg, save_paid_amount, order_id, source_group_id)
        return

    master_id = message.from_user.id
    commission = (paid_amount * COMMISSION_RATE).quantize(
        Decimal("0.01"),
        rounding=ROUND_HALF_UP,
    )

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT payment_status, master_telegram_id, tg_group_id, order_status,
                   client_telegram_id
            FROM orders
            WHERE id = %s
            FOR UPDATE
            """,
            (order_id,),
        )
        row = cur.fetchone()

        if not row:
            conn.rollback()
            bot.send_message(master_id, "Request not found")
            return

        payment_status, assigned_master_id, group_chat_id, order_status, creator_id = row
        if assigned_master_id != master_id:
            conn.rollback()
            bot.send_message(master_id, "You are not the assigned Swapper for this request")
            return

        if payment_status in ("PAID", "GIFT"):
            conn.rollback()
            bot.send_message(master_id, "Value was already recorded; balance was not charged again")
            return

        cur.execute(
            "SELECT balance FROM masters WHERE telegram_id = %s FOR UPDATE",
            (master_id,),
        )
        balance_row = cur.fetchone()
        if not balance_row:
            conn.rollback()
            bot.send_message(master_id, "Swapper account not found")
            return
        old_balance = balance_row[0]

        cur.execute(
            """
            UPDATE masters
            SET balance = balance - %s
            WHERE telegram_id = %s
              AND is_active = TRUE
            RETURNING balance
            """,
            (commission, master_id),
        )
        master_row = cur.fetchone()
        if not master_row:
            conn.rollback()
            bot.send_message(master_id, "Active Swapper account not found")
            return

        master_balance = master_row[0]
        cur.execute(
            """
            UPDATE orders
            SET payment_status = 'GIFT',
                paid_amount = %s,
                commission_amount = %s,
                master_balance_after = %s
            WHERE id = %s
            """,
            (paid_amount, commission, master_balance, order_id),
        )
        add_status_history(
            cur, order_id, order_status, order_status, "GIFT", message.from_user
        )
        add_audit(
            cur, master_id, actor_name(message.from_user), "MARK_GIFT",
            "order", order_id, payment_status, "GIFT",
            f"total={paid_amount}; commission={commission}",
        )
        add_audit(
            cur, master_id, actor_name(message.from_user), "COMMISSION_CHARGED",
            "master_balance", master_id, old_balance, master_balance,
            f"order_id={order_id}; commission={commission}",
        )
        creator_reward = add_date_creator_reward(
            cur, order_id, creator_id, paid_amount, message.from_user
        )
        update_persona_value_reward(
            cur, order_id, paid_amount, master_id, actor_name(message.from_user),
            confirm=True,
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        cur.close()
        conn.close()

    if group_chat_id and not str(group_chat_id).startswith("-100"):
        group_chat_id = int(f"-100{group_chat_id}")

    voice_events.put(("outcome", (order_id,)))
    status_text = build_group_status_text(
        order_id,
        order_status or "IN_CHAT",
        "GIFT",
        paid_amount,
        commission,
        master_balance,
        creator_reward,
    )

    send_and_pin_group_card(
        group_chat_id or source_group_id,
        status_text,
        order_group_keyboard(order_id, group_chat_id or source_group_id),
    )
    bot.send_message(
        master_id,
        f"Payment saved. Fee charged: {commission} LP. Balance: {master_balance} LP",
    )
    if creator_reward:
        try:
            bot.send_message(
                creator_id,
                f"💼 Swap Creator reward for Swap #{order_id}\n"
                f"✅ Available now (3%): {creator_reward['immediate_reward']} LP\n"
                f"🧊 Cycle bonus (1.5%): {creator_reward['cycle_reward']} LP frozen\n"
                f"⏳ 90-day reward (2%): {creator_reward['loyalty_reward']} LP "
                f"{'available' if creator_reward['loyalty_status'] == 'UNLOCKED' else 'frozen'}",
            )
        except Exception as e:
            log("SWAP CREATOR REWARD MESSAGE ERROR", order_id, repr(e))
    return_question_keyboard = InlineKeyboardMarkup(row_width=2)
    return_question_keyboard.add(
        InlineKeyboardButton("✅ Yes", callback_data=f"again_yes_{order_id}"),
        InlineKeyboardButton("❌ No", callback_data=f"again_no_{order_id}"),
    )
    bot.send_message(
        master_id,
        f"🔮 Swap Request #{order_id}\nDo you think this Mate will come again?",
        reply_markup=return_question_keyboard,
    )

    notify_admin(
        f"🎁 Date request #{order_id}: marked as VALUE\n"
        f"Value total: {paid_amount} LP\n"
        f"🔄 Swapper fee (30%): {commission} LP\n"
        f"📅 Swap Creator fee (3%): "
        f"{creator_reward['immediate_reward'] if creator_reward else 0} LP\n"
        f"💼 Swapper balance: {master_balance} LP"
    )
    gift_channel_queue.put(order_id)
    queue_group_deletion(order_id, group_chat_id or source_group_id)


@bot.callback_query_handler(
    func=lambda call: (
        call.data.startswith("again_yes_") or call.data.startswith("again_no_")
    ) and call.data.rsplit("_", 1)[-1].isdigit()
)
def save_gift_return_prediction(call):
    order_id = int(call.data.rsplit("_", 1)[-1])
    will_return = call.data.startswith("again_yes_")
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT master_telegram_id, payment_status, gift_client_will_return
            FROM orders
            WHERE id = %s
            FOR UPDATE
            """,
            (order_id,),
        )
        order = cur.fetchone()
        if not order:
            conn.rollback()
            bot.answer_callback_query(call.id, "Request not found", show_alert=True)
            return
        master_id, payment_status, old_prediction = order
        if call.from_user.id != master_id and not is_admin(call.from_user.id):
            conn.rollback()
            bot.answer_callback_query(call.id, "Only the assigned Swapper can answer", show_alert=True)
            return
        if payment_status not in ("GIFT", "PAID"):
            conn.rollback()
            bot.answer_callback_query(call.id, "Value has not been recorded", show_alert=True)
            return
        cur.execute(
            "UPDATE orders SET gift_client_will_return = %s WHERE id = %s",
            (will_return, order_id),
        )
        add_audit(
            cur,
            call.from_user.id,
            actor_name(call.from_user),
            "SET_CLIENT_RETURN_PREDICTION",
            "order",
            order_id,
            old_prediction,
            will_return,
        )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log("GIFT RETURN PREDICTION ERROR", repr(e))
        bot.answer_callback_query(call.id, "Could not save the answer", show_alert=True)
        return
    finally:
        cur.close()
        conn.close()

    answer = "YES ✅" if will_return else "NO ❌"
    bot.edit_message_text(
        f"🔮 Swap Request #{order_id}\nDo you think this Mate will come again?\n\nAnswer: {answer}",
        call.message.chat.id,
        call.message.message_id,
    )
    bot.answer_callback_query(call.id, "Answer saved")


@bot.callback_query_handler(func=lambda call: call.data.startswith("done_"))
def mark_done(call):
    try:
        order_id = int(call.data.split("_")[1])

        conn = get_conn()
        cur = conn.cursor()

        cur.execute(
            "SELECT order_status, payment_status FROM orders WHERE id = %s FOR UPDATE",
            (order_id,),
        )
        previous = cur.fetchone()
        if not previous:
            conn.rollback()
            cur.close()
            conn.close()
            bot.answer_callback_query(call.id, "Request not found")
            return
        old_status, old_payment_status = previous

        cur.execute(
            """
            UPDATE orders
            SET order_status = 'DONE',
                closed_at = NOW()
            WHERE id = %s
            RETURNING tg_group_id, payment_status
            """,
            (order_id,),
        )
        row = cur.fetchone()

        add_status_history(
            cur, order_id, old_status, "DONE", old_payment_status, call.from_user
        )
        add_audit(
            cur, call.from_user.id, actor_name(call.from_user), "MARK_DONE",
            "order", order_id, old_status, "DONE",
        )

        conn.commit()
        cur.close()
        conn.close()

        group_chat_id = row[0] if row else None
        payment_status = row[1] if row else "GIFT"

        if group_chat_id and not str(group_chat_id).startswith("-100"):
            group_chat_id = int(f"-100{group_chat_id}")

        notify_admin(f"✅ Date request #{order_id}: completed")

        bot.answer_callback_query(call.id, "Request completed")

        final_text = build_group_status_text(order_id, "DONE", payment_status)

        try:
            bot.edit_message_text(
                chat_id=call.message.chat.id,
                message_id=call.message.message_id,
                text=final_text,
            )
        except Exception as e:
            log("EDIT DONE CARD ERROR", repr(e))

        if group_chat_id and group_chat_id != call.message.chat.id:
            try:
                bot.send_message(group_chat_id, final_text)
            except Exception as e:
                log("SEND DONE CARD TO GROUP ERROR", repr(e))

    except Exception as e:
        log("DONE ERROR", repr(e))
        notify_admin(f"❌ DONE ERROR: {repr(e)}")


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("dispute_") and call.data[8:].isdigit()
)
def start_dispute(call):
    try:
        order_id = int(call.data.split("_")[1])
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                SELECT order_status, payment_status, master_telegram_id, client_telegram_id
                FROM orders
                WHERE id = %s
                """,
                (order_id,),
            )
            order = cur.fetchone()
        finally:
            cur.close()
            conn.close()
        if not order:
            bot.answer_callback_query(call.id, "Request not found")
            return
        order_status, payment_status, master_id, operator_id = order
        if call.from_user.id not in (master_id, operator_id) and not is_admin(call.from_user.id):
            bot.answer_callback_query(
                call.id,
                "Only the Swap Creator, assigned Swapper, or an admin can open Dispute",
                show_alert=True,
            )
            return
        if payment_status in ("GIFT", "PAID"):
            bot.answer_callback_query(call.id, "Value was already recorded", show_alert=True)
            return
        if payment_status == "DISPUTE" or order_status == "DISPUTE":
            bot.answer_callback_query(call.id, "Dispute is already open")
            return

        try:
            msg = bot.send_message(
                call.from_user.id,
                f"📝 Why did Swap Request #{order_id} go to Dispute?\n"
                "Enter a required reason in this private chat:",
            )
        except Exception:
            bot.answer_callback_query(
                call.id,
                "Open the bot in private chat, press Start, then try again",
                show_alert=True,
            )
            return
        bot.register_next_step_handler(
            msg,
            receive_dispute_comment,
            order_id,
            call.message.chat.id,
            call.message.message_id,
        )
        bot.answer_callback_query(call.id, "Enter the reason in private chat")
    except Exception as e:
        log("START DISPUTE ERROR", repr(e))
        notify_admin(f"❌ START DISPUTE ERROR: {repr(e)}")


def receive_dispute_comment(message, order_id, source_chat_id, source_message_id):
    if cancel_pending_flow_for_command(message):
        return
    comment = (message.text or "").strip()
    if len(comment) < 3:
        msg = bot.send_message(message.chat.id, "Please enter a meaningful comment (at least 3 characters):")
        bot.register_next_step_handler(
            msg,
            receive_dispute_comment,
            order_id,
            source_chat_id,
            source_message_id,
        )
        return
    if len(comment) > 1000:
        msg = bot.send_message(message.chat.id, "Comment is too long. Maximum: 1000 characters.")
        bot.register_next_step_handler(
            msg,
            receive_dispute_comment,
            order_id,
            source_chat_id,
            source_message_id,
        )
        return

    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT master_telegram_id, client_telegram_id, payment_status, order_status
            FROM orders WHERE id = %s
            """,
            (order_id,),
        )
        order = cur.fetchone()
    finally:
        cur.close()
        conn.close()
    if not order:
        bot.send_message(message.chat.id, "Request not found")
        return
    master_id, operator_id, payment_status, order_status = order
    if message.from_user.id not in (master_id, operator_id) and not is_admin(message.from_user.id):
        bot.send_message(message.chat.id, "Access denied")
        return
    if payment_status in ("GIFT", "PAID", "DISPUTE") or order_status == "DISPUTE":
        bot.send_message(message.chat.id, "This request can no longer be moved to Dispute")
        return

    pending_disputes[message.from_user.id] = {
        "order_id": order_id,
        "comment": comment,
        "source_chat_id": source_chat_id,
        "source_message_id": source_message_id,
    }
    kb = InlineKeyboardMarkup(row_width=1)
    can_manage_blacklist = message.from_user.id == master_id or is_admin(message.from_user.id)
    if can_manage_blacklist:
        kb.add(
            InlineKeyboardButton(
                "🚫 Add contact to blacklist",
                callback_data=f"dsp_bl_yes_{order_id}",
            ),
            InlineKeyboardButton(
                "✅ Dispute without blacklist",
                callback_data=f"dsp_bl_no_{order_id}",
            ),
        )
        confirmation_question = "Should this contact be added to the blacklist?"
    else:
        kb.add(
            InlineKeyboardButton(
                "✅ Confirm Dispute",
                callback_data=f"dsp_bl_no_{order_id}",
            ),
        )
        confirmation_question = "Confirm this Dispute?"
    kb.add(
        InlineKeyboardButton(
            "❌ Cancel Dispute",
            callback_data=f"dsp_cancel_{order_id}",
        ),
    )
    bot.send_message(
        message.chat.id,
        f"""⚠️ Confirm Dispute for Swap Request #{order_id}

📝 Reason:
{comment}

{confirmation_question}""",
        reply_markup=kb,
    )


@bot.callback_query_handler(func=lambda call: call.data.startswith("dsp_cancel_"))
def cancel_dispute(call):
    pending_disputes.pop(call.from_user.id, None)
    bot.edit_message_text("Dispute cancelled", call.message.chat.id, call.message.message_id)
    bot.answer_callback_query(call.id)


@bot.callback_query_handler(
    func=lambda call: call.data.startswith("dsp_bl_yes_") or call.data.startswith("dsp_bl_no_")
)
def finalize_dispute(call):
    add_to_blacklist = call.data.startswith("dsp_bl_yes_")
    order_id = int(call.data.rsplit("_", 1)[1])
    pending = pending_disputes.get(call.from_user.id)
    if not pending or pending["order_id"] != order_id:
        bot.answer_callback_query(call.id, "Dispute request expired. Start again.", show_alert=True)
        return

    comment = pending["comment"]
    conn = get_conn()
    cur = conn.cursor()
    try:
        cur.execute(
            """
            SELECT order_status, payment_status, tg_group_id,
                   client_telegram_id, client_username, master_telegram_id,
                   normalized_contact_phone, contact_text
            FROM orders
            WHERE id = %s
            FOR UPDATE
            """,
            (order_id,),
        )
        order = cur.fetchone()
        if not order:
            conn.rollback()
            bot.answer_callback_query(call.id, "Request not found", show_alert=True)
            return
        (
            old_status,
            old_payment_status,
            group_chat_id,
            client_id,
            client_username,
            master_id,
            normalized_phone,
            contact_text,
        ) = order
        if call.from_user.id not in (master_id, client_id) and not is_admin(call.from_user.id):
            conn.rollback()
            bot.answer_callback_query(call.id, "Access denied", show_alert=True)
            return
        if add_to_blacklist and call.from_user.id != master_id and not is_admin(call.from_user.id):
            conn.rollback()
            bot.answer_callback_query(
                call.id,
                "Only the Swapper or an admin can add contacts to blacklist",
                show_alert=True,
            )
            return
        if old_payment_status in ("GIFT", "PAID", "DISPUTE") or old_status == "DISPUTE":
            conn.rollback()
            pending_disputes.pop(call.from_user.id, None)
            bot.answer_callback_query(call.id, "Status already changed", show_alert=True)
            return

        cur.execute(
            """
            UPDATE orders
            SET payment_status = 'DISPUTE',
                order_status = 'DISPUTE',
                dispute_comment = %s,
                dispute_blacklisted = %s,
                is_blacklisted_contact = %s,
                dispute_opened_at = NOW()
            WHERE id = %s
            """,
            (comment, add_to_blacklist, add_to_blacklist, order_id),
        )
        if add_to_blacklist:
            contact_hash = contact_fingerprint(
                normalized_phone or normalize_contact_phone(contact_text)
            )
            if not contact_hash:
                conn.rollback()
                bot.answer_callback_query(
                    call.id,
                    "The contact does not contain a valid phone number",
                    show_alert=True,
                )
                return
            cur.execute(
                """
                INSERT INTO blacklisted_contacts (
                    client_fingerprint, reason, order_id,
                    added_by_telegram_id, added_by_name, is_active, updated_at
                ) VALUES (%s, %s, %s, %s, %s, TRUE, NOW())
                ON CONFLICT (client_fingerprint) DO UPDATE
                SET reason = EXCLUDED.reason,
                    order_id = EXCLUDED.order_id,
                    added_by_telegram_id = EXCLUDED.added_by_telegram_id,
                    added_by_name = EXCLUDED.added_by_name,
                    is_active = TRUE,
                    updated_at = NOW()
                """,
                (
                    contact_hash,
                    comment,
                    order_id,
                    call.from_user.id,
                    actor_name(call.from_user),
                ),
            )
        add_status_history(
            cur, order_id, old_status, "DISPUTE", "DISPUTE", call.from_user
        )
        add_audit(
            cur,
            call.from_user.id,
            actor_name(call.from_user),
            "OPEN_DISPUTE",
            "order",
            order_id,
            f"{old_status}/{old_payment_status}",
            "DISPUTE/DISPUTE",
            f"comment={comment}; contact_blacklisted={add_to_blacklist}",
        )
        if add_to_blacklist:
            add_audit(
                cur,
                call.from_user.id,
                actor_name(call.from_user),
                "BLACKLIST_CONTACT",
                "contact_fingerprint",
                contact_hash,
                "active=False",
                "active=True",
                f"order_id={order_id}; reason={comment}",
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log("DISPUTE ERROR", repr(e))
        notify_admin(f"❌ DISPUTE ERROR: {repr(e)}")
        bot.answer_callback_query(call.id, "Could not open Dispute", show_alert=True)
        return
    finally:
        cur.close()
        conn.close()

    voice_events.put(("outcome", (order_id,)))
    pending_disputes.pop(call.from_user.id, None)
    if group_chat_id and not str(group_chat_id).startswith("-100"):
        group_chat_id = int(f"-100{group_chat_id}")
    blacklist_text = "YES 🚫" if add_to_blacklist else "NO"
    dispute_actor = actor_name(call.from_user)
    dispute_actor_text = f"{dispute_actor} (TG ID: {call.from_user.id})"
    dispute_text = (
        build_group_status_text(order_id, "DISPUTE", "DISPUTE")
        + f"\n📝 Dispute reason:\n{comment}"
        + f"\n\n👆 Dispute pushed by: {dispute_actor_text}"
        + f"\n🚫 Contact blacklisted: {blacklist_text}"
    )

    bot.edit_message_text(
        f"""✅ Dispute opened for Swap Request #{order_id}

📝 Reason:
{comment}

👆 Dispute pushed by: {dispute_actor_text}
🚫 Contact blacklisted: {blacklist_text}""",
        call.message.chat.id,
        call.message.message_id,
    )
    bot.answer_callback_query(call.id, "Dispute opened")
    try:
        bot.edit_message_text(
            chat_id=pending["source_chat_id"],
            message_id=pending["source_message_id"],
            text=dispute_text,
        )
    except Exception as e:
        log("EDIT DISPUTE CARD ERROR", repr(e))
        if group_chat_id:
            try:
                bot.send_message(group_chat_id, dispute_text)
            except Exception as send_error:
                log("SEND DISPUTE CARD TO GROUP ERROR", repr(send_error))

    notify_admin(
        f"⚠️ Date request #{order_id}: dispute opened\n"
        f"By: {dispute_actor_text}\n"
        f"Swap Creator TG ID: {client_id}\n"
        f"Reason: {comment}\n"
        f"Contact blacklisted: {blacklist_text}"
    )
    dispute_channel_queue.put(order_id)
    queue_group_deletion(order_id, group_chat_id or pending["source_chat_id"])


@app.route("/wallet", methods=["GET"])
def wallet_page():
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>SwapDate Wallet</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{color-scheme:light dark;--accent:var(--tg-theme-button-color,#7065ff);--text:var(--tg-theme-text-color,#f8f8ff);--hint:var(--tg-theme-hint-color,#a9abc0);--card:var(--tg-theme-secondary-bg-color,#181a27);--bg:var(--tg-theme-bg-color,#0d0f18)}*{box-sizing:border-box}body{min-height:100dvh;margin:0;padding:18px 15px calc(28px + env(safe-area-inset-bottom));font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--text);background:radial-gradient(circle at 15% 0%,color-mix(in srgb,var(--accent) 32%,transparent),transparent 38%),radial-gradient(circle at 100% 45%,rgba(0,211,255,.17),transparent 42%),var(--bg)}.wrap{width:min(100%,480px);margin:auto}.loading,.error{padding:34vh 18px;text-align:center}.spinner{width:46px;height:46px;margin:0 auto 15px;border:4px solid color-mix(in srgb,var(--hint) 20%,transparent);border-top-color:var(--accent);border-radius:50%;animation:spin .8s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}.hidden{display:none!important}.head{display:flex;align-items:center;justify-content:space-between;margin-bottom:15px}.title small{display:block;color:var(--hint);font-size:12px;font-weight:750;letter-spacing:.12em;text-transform:uppercase}.title h1{margin:3px 0 0;font-size:27px;letter-spacing:-.04em}.refresh{width:43px;height:43px;border:1px solid color-mix(in srgb,var(--hint) 20%,transparent);border-radius:14px;color:var(--text);background:color-mix(in srgb,var(--card) 88%,transparent);font-size:20px}.hero{position:relative;overflow:hidden;padding:23px 20px;border-radius:25px;background:linear-gradient(135deg,#7568ff,#4f7cff 52%,#16c7d9);box-shadow:0 22px 50px rgba(70,91,255,.28)}.hero:before,.hero:after{content:"";position:absolute;border:1px solid rgba(255,255,255,.17);border-radius:50%}.hero:before{width:190px;height:190px;right:-70px;top:-105px}.hero:after{width:115px;height:115px;right:-24px;bottom:-78px}.hero-label{position:relative;color:rgba(255,255,255,.74);font-size:13px;font-weight:700}.balance{position:relative;margin:7px 0 14px;color:#fff;font-size:39px;font-weight:900;letter-spacing:-.055em}.balance small{font-size:15px;letter-spacing:0;opacity:.78}.chips{position:relative;display:flex;flex-wrap:wrap;gap:7px}.chip{padding:6px 10px;border:1px solid rgba(255,255,255,.2);border-radius:99px;color:#fff;background:rgba(11,18,54,.15);font-size:11px;font-weight:800}.section{margin:19px 2px 9px;color:var(--hint);font-size:12px;font-weight:800;letter-spacing:.1em;text-transform:uppercase}.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}.card{min-width:0;padding:16px;border:1px solid color-mix(in srgb,var(--hint) 13%,transparent);border-radius:19px;background:linear-gradient(145deg,color-mix(in srgb,var(--card) 98%,white 2%),color-mix(in srgb,var(--card) 88%,transparent));box-shadow:0 10px 30px rgba(0,0,0,.11)}.card.wide{grid-column:1/-1}.card .icon{font-size:21px}.card b{display:block;margin:8px 0 4px;font-size:19px;overflow-wrap:anywhere}.card span{color:var(--hint);font-size:12px;line-height:1.35}.role{margin-top:10px;padding:17px;border-radius:21px;border:1px solid color-mix(in srgb,var(--accent) 18%,transparent);background:color-mix(in srgb,var(--card) 92%,transparent)}.role-head{display:flex;justify-content:space-between;gap:10px;align-items:center}.role-head strong{font-size:17px}.role-balance{font-size:17px;font-weight:850}.rows{margin-top:13px;border-top:1px solid color-mix(in srgb,var(--hint) 13%,transparent)}.row{display:flex;justify-content:space-between;gap:15px;padding:11px 0;border-bottom:1px solid color-mix(in srgb,var(--hint) 11%,transparent);font-size:13px}.row span:first-child{color:var(--hint)}.row b{text-align:right}.progress{height:9px;margin:13px 0 8px;overflow:hidden;border-radius:99px;background:color-mix(in srgb,var(--hint) 16%,transparent)}.progress i{display:block;width:0;height:100%;border-radius:inherit;background:linear-gradient(90deg,#7768ff,#1dd5e6,#5ef3a5);transition:width 1s ease}.target-entry{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:8px;margin-top:13px}.target-entry input{min-width:0;width:100%;height:46px;padding:0 12px;border:1px solid color-mix(in srgb,var(--hint) 25%,transparent);border-radius:13px;color:var(--text);background:var(--bg);font:inherit;font-size:16px}.target-entry button{min-height:46px;padding:0 15px;border:0;border-radius:13px;color:#fff;background:linear-gradient(135deg,#7568ff,#16c7d9);font:inherit;font-weight:800}.target-note{min-height:18px;margin-top:8px;color:var(--hint);font-size:12px}.action{position:sticky;bottom:max(7px,env(safe-area-inset-bottom));width:100%;min-height:52px;margin-top:14px;border:0;border-radius:17px;color:var(--tg-theme-button-text-color,#fff);background:linear-gradient(135deg,#ff557e,#815cff);box-shadow:0 14px 34px rgba(139,83,255,.28);font:inherit;font-size:16px;font-weight:850}.empty{padding:28px 18px;text-align:center;color:var(--hint)}.error{color:#ff7777}
</style></head><body><div class="wrap"><div id="loading" class="loading"><div class="spinner"></div>Opening your wallet…</div><div id="error" class="error hidden"></div><main id="content" class="hidden"><div class="head"><div class="title"><small>SwapDate</small><h1>My Wallet</h1></div><button id="refresh" class="refresh" type="button">↻</button></div><section class="hero"><div id="heroLabel" class="hero-label">Combined balance</div><div class="balance"><span id="heroBalance">0.00</span> <small>LP</small></div><div id="chips" class="chips"></div></section><div class="section">Quick view</div><div id="quick" class="grid"></div><div id="roles"></div><section id="myTargetPanel" class="role hidden"><strong>🎯 My Target</strong><p id="myTargetDeadline"></p><p id="myTargetPace"></p><p id="myTargetPercent"></p><progress id="myTargetBar" aria-label="My Target progress" max="100" value="0" style="width:100%;accent-color:var(--tg-theme-button-color,#6c63ff)"></progress></section><div id="targetPlan"></div><button id="withdraw" class="action hidden" type="button">💸 Request Withdrawal</button></main></div>
<script>
let targetDeadlineTimer;
const tg=window.Telegram.WebApp;tg.ready();tg.expand();const token=new URLSearchParams(location.search).get('token')||'',loading=document.getElementById('loading'),content=document.getElementById('content'),error=document.getElementById('error'),withdraw=document.getElementById('withdraw');const money=v=>new Intl.NumberFormat('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}).format(Number(v||0));function card(icon,value,label,wide=''){return `<div class="card ${wide}"><div class="icon">${icon}</div><b>${money(value)} LP</b><span>${label}</span></div>`}function row(label,value){return `<div class="row"><span>${label}</span><b>${value}</b></div>`}async function load(){loading.classList.remove('hidden');content.classList.add('hidden');error.classList.add('hidden');try{const form=new FormData();form.append('init_data',tg.initData);form.append('access_token',token);const response=await fetch('/api/wallet',{method:'POST',body:form}),data=await response.json();if(!response.ok)throw new Error(data.error||'Could not load wallet');document.getElementById('heroLabel').textContent=data.hero_label;document.getElementById('heroBalance').textContent=money(data.hero_balance);document.getElementById('chips').innerHTML=data.roles.map(role=>`<span class="chip">${role}</span>`).join('')||'<span class="chip">No wallet yet</span>';document.getElementById('quick').innerHTML=card('💸',data.pending_withdrawals,'Pending withdrawals');let roles='';if(data.swapper){roles+=`<div class="section">Swapper wallet</div><section class="role"><div class="role-head"><strong>🔄 Swapper</strong><div class="role-balance">${money(data.swapper.balance)} LP</div></div><div class="rows"></div></section>`}if(data.date_creator){roles+=`<div class="section">Swap Creator wallet</div><section class="role"><div class="role-head"><strong>📅 Swap Creator</strong><div class="role-balance">${money(data.date_creator.available)} LP</div></div><div class="rows">${row('Available now',money(data.date_creator.available)+' LP')}${row('Frozen cycle bonus · 1.5%',money(data.date_creator.cycle_frozen)+' LP')}${row('Frozen 90-day reward · 2%',money(data.date_creator.loyalty_frozen)+' LP')}${row('Started',data.date_creator.started)}</div></section>`}document.getElementById('roles').innerHTML=roles||'<div class="empty">No wallet activity yet. Your wallet will appear after the first balance operation.</div>';renderWalletTargets(data);renderTargetPlan(data);withdraw.classList.toggle('hidden',!data.can_withdraw);loading.classList.add('hidden');content.classList.remove('hidden')}catch(e){loading.classList.add('hidden');error.textContent=e.message;error.classList.remove('hidden')}}document.getElementById('refresh').addEventListener('click',load);withdraw.addEventListener('click',()=>{withdraw.disabled=true;withdraw.textContent='Opening withdrawal…';tg.sendData(JSON.stringify({type:'wallet_withdrawal'}));setTimeout(()=>tg.close(),220)});
</script><script>
function renderWalletTargets(data){
  const panel=document.getElementById('myTargetPanel');
  panel.classList.toggle('hidden',!data.next_circle&&!data.circle);
  const personalTarget=Number(data.next_circle?.personal_target||0);
  const earned=Number(data.swapper?.cycle_value||0);
  const reduceMotion=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  const plans=[
    ['My Target', personalTarget>0 ? 100*earned/personalTarget : null, !!data.next_circle],
    ['Circle Target',data.circle?.target_set ? Number(data.circle.percent) : null, !!data.circle]
  ];
  const clock=data.circle||data.next_circle;
  panel.replaceChildren();
  const deadline=document.createElement('p');
  deadline.id='myTargetDeadline';
  panel.append(deadline);
  const paces=[];
  for(const [label,percent,visible] of plans){
    if(!visible)continue;
    const personal=label==='My Target';
    const title=document.createElement('strong');
    title.textContent=(label==='My Target'?'🎯 ':'🤝 ')+label;
    const status=document.createElement('p');
    const active=percent!==null&&Number.isFinite(percent);
    status.textContent=active?percent.toFixed(1)+'% complete':'Target not set';
    const bar=document.createElement('progress');
    bar.max=100;
    bar.value=active?Math.max(0,Math.min(100,percent)):0;
    bar.style.width='100%';
    bar.style.accentColor=label==='My Target'?'var(--tg-theme-button-color,#6c63ff)':'#19a987';
    bar.setAttribute('aria-label',label+' progress');
    const pace=document.createElement('p');
    panel.append(title,status);
    if(personal){
      const reached=active&&earned>=personalTarget;
      const track=document.createElement('div'), fill=document.createElement('div');
      track.style.cssText='height:14px;border-radius:999px;overflow:hidden;background:rgba(128,128,128,.22)';
      track.setAttribute('role','progressbar');
      track.setAttribute('aria-label','My Target progress');
      track.setAttribute('aria-valuenow',String(bar.value));
      track.setAttribute('aria-valuetext',status.textContent);
      fill.style.cssText='height:100%;border-radius:inherit;background:linear-gradient(90deg,#7258ff,#26cfab);transform-origin:left';
      fill.style.width=bar.value+'%';
      track.append(fill);
      if(!reduceMotion&&bar.value>0)fill.animate?.([{transform:'scaleX(0)'},{transform:'scaleX(1)'}],{duration:850,easing:'cubic-bezier(.16,1,.3,1)'});
      const amounts=document.createElement('div');
      amounts.className='rows';
      amounts.innerHTML=row('⚡ Confirmed Value',money(earned)+' LP')+
        row('🏁 Left to target',active?money(Math.max(0,personalTarget-earned))+' LP':'Set a target first');
      const cheer=document.createElement('p');
      cheer.textContent=reached?'🏆 Target hit! Every extra LP takes you beyond your goal.':
        active&&percent>=90?'🔥 Final stretch — you’re almost there!':
        active&&percent>=50?'🚀 Halfway or better. Keep the momentum!':
        active?'⚡ Every confirmed Value moves you closer.':'🎯 Set your goal to see how much is left.';
      panel.append(track,amounts,cheer,pace);
    }else{
      panel.append(bar,pace);
    }
    if(active)paces.push([pace,percent]);
  }
  clearInterval(targetDeadlineTimer);
  if(!clock)return;
  const start=new Date(clock.start),end=new Date(clock.deadline);
  if(!(end>start))return;
  const label=end.toLocaleString('en-GB',{timeZone:'Asia/Jerusalem',day:'numeric',month:'short',hour:'2-digit',minute:'2-digit',timeZoneName:'short'});
  const tick=()=>{
    const now=Date.now(),mins=Math.max(0,Math.ceil((end-now)/60000));
    deadline.textContent='Deadline: '+label+' · '+(mins?Math.floor(mins/1440)+'d '+Math.floor(mins%1440/60)+'h '+mins%60+'m left':'Cycle ended');
    const expected=100*Math.min(1,Math.max(0,(now-start)/(end-start)));
    for(const [pace,percent] of paces){
      const delta=percent-expected,gap=Math.abs(delta).toFixed(1);
      pace.textContent=gap==='0.0'?'🟢 On pace':(delta>0?'🟢 Ahead':'🟠 Behind')+' by '+gap+' percentage points';
    }
  };
  tick();
  targetDeadlineTimer=setInterval(tick,1000);
}
function renderTargetPlan(data){if(!data.next_circle){document.getElementById('targetPlan').innerHTML='';return}document.getElementById('targetPlan').innerHTML=`<div class="section">Personal Target Settings</div><section class="role"><div class="role-head"><strong>🎯 Personal Target</strong><div class="role-balance">${money(data.next_circle.personal_target)} LP</div></div><div class="rows">${row('Current Circle',data.next_circle.label)}${row('Swappers joined',String(data.next_circle.contributors))}</div><div class="target-entry"><input id="personalTarget" type="number" min="0.01" max="10000000" step="0.01" inputmode="decimal" placeholder="Your target in LP" value="${Number(data.next_circle.personal_target)>0?data.next_circle.personal_target:''}"><button id="saveTarget" type="button" onclick="savePersonalTarget()">${Number(data.next_circle.personal_target)>0?'✏️ Update':'➕ Add'} Target</button></div><div id="targetNote" class="target-note">Your target counts toward the current Circle team target immediately.</div></section>`}async function savePersonalTarget(){const input=document.getElementById('personalTarget'),button=document.getElementById('saveTarget'),note=document.getElementById('targetNote'),amount=input?.value.trim();if(!amount||Number(amount)<=0){note.textContent='Enter a positive target amount.';return}button.disabled=true;button.textContent='Saving…';note.textContent='';try{const form=new FormData();form.append('init_data',tg.initData);form.append('access_token',token);form.append('amount',amount);const response=await fetch('/api/wallet/personal-target',{method:'POST',body:form}),result=await response.json();if(!response.ok)throw new Error(result.error||'Could not save target');note.textContent='✅ Personal target saved.';tg.HapticFeedback?.notificationOccurred('success');setTimeout(load,650)}catch(e){note.textContent=e.message;button.disabled=false;button.textContent='🎯 Save Target'}}load();
</script></body></html>""", 200, {"Content-Type":"text/html; charset=utf-8","Cache-Control":"no-store"}


@app.route("/api/wallet", methods=["POST"])
def wallet_api():
    try:
        user_id, _ = verify_webapp_request(request.form)
        cycle_start, cycle_end = date_creator_cycle_bounds()
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                SELECT m.balance, COALESCE(SUM(o.paid_amount), 0)
                FROM masters m
                LEFT JOIN orders o
                  ON o.master_telegram_id=m.telegram_id
                 AND UPPER(COALESCE(o.payment_status,'')) IN ('GIFT','PAID')
                 AND COALESCE((
                     SELECT MIN(h.created_at) FROM order_status_history h
                     WHERE h.order_id=o.id
                       AND UPPER(COALESCE(h.payment_status,'')) IN ('GIFT','PAID')
                 ), o.created_at) >= %s
                 AND COALESCE((
                     SELECT MIN(h.created_at) FROM order_status_history h
                     WHERE h.order_id=o.id
                       AND UPPER(COALESCE(h.payment_status,'')) IN ('GIFT','PAID')
                 ), o.created_at) < %s
                WHERE m.telegram_id=%s AND m.is_active=TRUE
                GROUP BY m.telegram_id, m.balance
                """,
                (cycle_start, cycle_end, user_id),
            )
            swapper_row = cur.fetchone()
            cur.execute(
                """
                SELECT
                    w.available_balance, w.first_confirmed_value_at,
                    COALESCE(SUM(r.cycle_reward) FILTER (WHERE r.cycle_status='FROZEN'), 0),
                    COALESCE(SUM(r.loyalty_reward) FILTER (WHERE r.loyalty_status='FROZEN'), 0),
                    COALESCE(SUM(r.value_amount) FILTER (
                        WHERE r.cycle_start=%s AND r.cycle_end=%s
                    ), 0),
                    COALESCE((
                        SELECT SUM(x.amount) FROM date_creator_withdrawals x
                        WHERE x.creator_telegram_id=w.telegram_id AND x.status='PENDING'
                    ), 0)
                FROM date_creator_wallets w
                LEFT JOIN date_creator_rewards r ON r.creator_telegram_id=w.telegram_id
                WHERE w.telegram_id=%s
                GROUP BY w.telegram_id, w.available_balance, w.first_confirmed_value_at
                """,
                (cycle_start, cycle_end, user_id),
            )
            creator_row = cur.fetchone()
            cur.execute(
                """
                SELECT COALESCE(SUM(o.paid_amount), 0), COUNT(*)
                FROM orders o
                WHERE UPPER(COALESCE(o.payment_status,'')) IN ('GIFT','PAID')
                  AND COALESCE((
                      SELECT MIN(h.created_at) FROM order_status_history h
                      WHERE h.order_id=o.id
                        AND UPPER(COALESCE(h.payment_status,'')) IN ('GIFT','PAID')
                  ), o.created_at) >= %s
                  AND COALESCE((
                      SELECT MIN(h.created_at) FROM order_status_history h
                      WHERE h.order_id=o.id
                        AND UPPER(COALESCE(h.payment_status,'')) IN ('GIFT','PAID')
                  ), o.created_at) < %s
                """,
                (cycle_start, cycle_end),
            )
            global_value, value_dates = cur.fetchone()
            target, target_contributors, target_source = get_cycle_team_target(
                cur, cycle_start, cycle_end
            )
            target_cycle_start, target_cycle_end = cycle_start, cycle_end
            cur.execute(
                """
                SELECT target_amount
                FROM cycle_personal_targets
                WHERE telegram_id=%s AND target_cycle_start=%s
                """,
                (user_id, target_cycle_start),
            )
            personal_target_row = cur.fetchone()
            cur.execute(
                """
                SELECT COALESCE(SUM(target_amount), 0), COUNT(*)
                FROM cycle_personal_targets
                WHERE target_cycle_start=%s AND target_cycle_end=%s
                """,
                (target_cycle_start, target_cycle_end),
            )
            next_combined_target, next_target_contributors = cur.fetchone()
        finally:
            cur.close()
            conn.close()

        swapper_balance = Decimal(swapper_row[0] or 0) if swapper_row else Decimal("0")
        swapper_value = Decimal(swapper_row[1] or 0) if swapper_row else Decimal("0")
        if creator_row:
            available, started, cycle_frozen, loyalty_frozen, creator_value, pending = creator_row
            available = Decimal(available or 0)
            cycle_frozen = Decimal(cycle_frozen or 0)
            loyalty_frozen = Decimal(loyalty_frozen or 0)
            creator_value = Decimal(creator_value or 0)
            pending = Decimal(pending or 0)
        else:
            available = cycle_frozen = loyalty_frozen = creator_value = pending = Decimal("0")
            started = None
        global_value = Decimal(global_value or 0)
        target = Decimal(target or 0)
        personal_target = Decimal(personal_target_row[0]) if personal_target_row else Decimal("0")
        next_combined_target = Decimal(next_combined_target or 0)
        remaining = max(Decimal("0"), target - global_value)
        percent = global_value / target * Decimal("100") if target > 0 else Decimal("0")
        roles = []
        if swapper_row:
            roles.append("🔄 Swapper")
        if creator_row:
            roles.append("📅 Swap Creator")
        if is_admin(user_id):
            roles.append("🛡 Admin")
        combined_balance = swapper_balance + available
        if swapper_row and creator_row:
            hero_label = "Combined Swapper + Swap Creator balance"
        elif creator_row:
            hero_label = "Available Swap Creator balance"
            combined_balance = available
        elif swapper_row:
            hero_label = "Swapper balance"
            combined_balance = swapper_balance
        else:
            hero_label = "Wallet balance"
        response = jsonify(
            hero_label=hero_label,
            hero_balance=format_money(combined_balance),
            roles=roles,
            personal_cycle_value=format_money(creator_value + swapper_value),
            pending_withdrawals=format_money(pending),
            can_withdraw=bool(creator_row and available > 0),
            cycle_label=(
                f"{cycle_start.strftime('%d %b')} → {cycle_end.strftime('%d %b %Y')}"
            ),
            swapper=(
                {"balance": format_money(swapper_balance), "cycle_value": format_money(swapper_value)}
                if swapper_row else None
            ),
            date_creator=(
                {
                    "available": format_money(available),
                    "cycle_frozen": format_money(cycle_frozen),
                    "loyalty_frozen": format_money(loyalty_frozen),
                    "cycle_value": format_money(creator_value),
                    "started": started.astimezone(BOT_TIMEZONE).strftime("%d %b %Y") if started else "—",
                }
                if creator_row else None
            ),
            next_circle=(
                {
                    "label": (
                        f"{target_cycle_start.strftime('%d %b')} → "
                        f"{target_cycle_end.strftime('%d %b %Y')}"
                    ),
                    "personal_target": format_money(personal_target),
                    "start": target_cycle_start.isoformat(),
                    "deadline": target_cycle_end.isoformat(),
                    "combined_target": format_money(next_combined_target),
                    "contributors": int(next_target_contributors or 0),
                }
                if swapper_row else None
            ),
            circle=(
                {
                    "current": format_money(global_value),
                    "target": format_money(target),
                    "remaining": format_money(remaining),
                    "percent": str(percent.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)),
                    "target_set": target > 0,
                    "target_source": target_source,
                    "target_contributors": target_contributors,
                    "deadline": cycle_end.isoformat(),
                    "start": cycle_start.isoformat(),
                    "value_dates": int(value_dates or 0),
                }
                if is_cycle_participant(user_id) else None
            ),
        )
        response.headers["Cache-Control"] = "no-store"
        return response
    except ValueError as error:
        return jsonify(error=str(error)), 401
    except Exception as error:
        log("WALLET API ERROR", repr(error))
        return jsonify(error="Could not load wallet"), 500


@app.route("/api/wallet/personal-target", methods=["POST"])
def wallet_personal_target_api():
    try:
        user_id, user = verify_webapp_request(request.form)
        try:
            amount = Decimal(
                str(request.form.get("amount", "")).strip().replace(",", ".")
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        except (InvalidOperation, ValueError):
            raise ValueError("Enter a valid personal target")
        if amount <= 0 or amount > Decimal("10000000"):
            raise ValueError("Personal target must be between 0.01 and 10,000,000 LP")
        target_cycle_start, target_cycle_end = date_creator_cycle_bounds()
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                SELECT 1 FROM masters
                WHERE telegram_id=%s AND is_active=TRUE
                """,
                (user_id,),
            )
            if not cur.fetchone():
                conn.rollback()
                return jsonify(error="Only active Swappers can add a personal target"), 403
            cur.execute(
                """
                SELECT target_amount
                FROM cycle_personal_targets
                WHERE telegram_id=%s AND target_cycle_start=%s
                FOR UPDATE
                """,
                (user_id, target_cycle_start),
            )
            previous = cur.fetchone()
            old_amount = previous[0] if previous else None
            cur.execute(
                """
                INSERT INTO cycle_personal_targets (
                    telegram_id, target_cycle_start, target_cycle_end, target_amount
                )
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (telegram_id, target_cycle_start) DO UPDATE
                SET target_cycle_end=EXCLUDED.target_cycle_end,
                    target_amount=EXCLUDED.target_amount,
                    updated_at=NOW()
                """,
                (user_id, target_cycle_start, target_cycle_end, amount),
            )
            add_audit(
                cur,
                user_id,
                (
                    f"@{user.get('username')}"
                    if isinstance(user, dict) and user.get("username")
                    else str(user_id)
                ),
                "SET_PERSONAL_TARGET",
                "cycle_personal_target",
                f"{user_id}:{target_cycle_start.date().isoformat()}",
                old_amount,
                amount,
                "Target contributes to the current Circle team target",
            )
            cur.execute(
                """
                SELECT COALESCE(SUM(target_amount), 0), COUNT(*)
                FROM cycle_personal_targets
                WHERE target_cycle_start=%s AND target_cycle_end=%s
                """,
                (target_cycle_start, target_cycle_end),
            )
            combined, contributors = cur.fetchone()
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()
        notify_admin(
            f"🎯 Personal target updated\n"
            f"Swapper: {user_id}\n"
            f"Personal target: {format_money(amount)} LP\n"
            f"Current Circle team target: {format_money(combined)} LP\n"
            f"Contributors: {int(contributors or 0)}"
        )
        return jsonify(
            personal_target=format_money(amount),
            combined_target=format_money(combined),
            contributors=int(contributors or 0),
            next_circle=(
                f"{target_cycle_start.strftime('%d %b')} → "
                f"{target_cycle_end.strftime('%d %b %Y')}"
            ),
        )
    except ValueError as error:
        return jsonify(error=str(error)), 400
    except Exception as error:
        log("PERSONAL TARGET API ERROR", repr(error))
        return jsonify(error="Could not save personal target"), 500


@app.route("/api/admin/analytics/openapi.json", methods=["GET"])
def analytics_openapi_schema():
    return jsonify({
        "openapi": "3.0.3",
        "info": {
            "title": "SwapDate Admin Analytics API",
            "version": "1.0.0",
            "description": "Read-only aggregated analytics. Mate contact data is never returned.",
        },
        "servers": [{"url": RENDER_EXTERNAL_URL.rstrip("/")}],
        "components": {
            "securitySchemes": {
                "bearerAuth": {"type": "http", "scheme": "bearer"}
            }
        },
        "security": [{"bearerAuth": []}],
        "paths": {
            "/api/admin/analytics": {
                "get": {
                    "summary": "Get admin analytics",
                    "parameters": [
                        {"name": "start", "in": "query", "schema": {"type": "string", "format": "date"}},
                        {"name": "end", "in": "query", "schema": {"type": "string", "format": "date"}},
                        {"name": "operator_id", "in": "query", "schema": {"type": "integer"}},
                        {"name": "swapper_id", "in": "query", "schema": {"type": "integer"}},
                        {"name": "persona", "in": "query", "schema": {"type": "string"}},
                    ],
                    "responses": {
                        "200": {"description": "Analytics report"},
                        "401": {"description": "Missing or invalid API token"},
                    },
                }
            }
        },
    })


@app.route("/api/admin/analytics", methods=["GET"])
def admin_analytics_api():
    if not analytics_api_authorized():
        return jsonify(error="Unauthorized"), 401
    report_stage = "request parsing"
    report_warnings = []
    try:
        default_start, default_end = date_creator_cycle_bounds()
        start_value = (request.args.get("start") or "").strip()
        end_value = (request.args.get("end") or "").strip()
        if bool(start_value) != bool(end_value):
            raise ValueError("Provide both start and end dates")
        if start_value:
            try:
                period_start = datetime.strptime(start_value, "%Y-%m-%d").replace(
                    tzinfo=BOT_TIMEZONE
                )
                selected_end = datetime.strptime(end_value, "%Y-%m-%d").replace(
                    tzinfo=BOT_TIMEZONE
                )
            except ValueError:
                raise ValueError("Dates must use YYYY-MM-DD")
            if selected_end < period_start:
                raise ValueError("End date cannot be before start date")
            period_end = selected_end + timedelta(days=1)
        else:
            period_start, period_end = default_start, default_end
        if period_end - period_start > timedelta(days=366):
            raise ValueError("Period cannot exceed 366 days")

        filters = []
        filter_params = []
        operator_value = (request.args.get("operator_id") or "").strip()
        swapper_value = (request.args.get("swapper_id") or "").strip()
        persona_value = (request.args.get("persona") or "").strip()
        if operator_value:
            try:
                operator_id = int(operator_value)
            except ValueError:
                raise ValueError("operator_id must be an integer")
            filters.append("o.client_telegram_id=%s")
            filter_params.append(operator_id)
        if swapper_value:
            try:
                swapper_id = int(swapper_value)
            except ValueError:
                raise ValueError("swapper_id must be an integer")
            filters.append("o.master_telegram_id=%s")
            filter_params.append(swapper_id)
        if persona_value:
            if len(persona_value) > 100:
                raise ValueError("persona is too long")
            filters.append("LOWER(COALESCE(o.profile_name,''))=LOWER(%s)")
            filter_params.append(persona_value)
        filter_sql = " AND " + " AND ".join(filters) if filters else ""

        report_stage = "database connection"
        conn = get_conn()
        cur = conn.cursor()
        try:
            report_stage = "order events query"
            cur.execute(
                f"""
                WITH order_events AS (
                    SELECT
                        o.id, o.created_at, o.client_telegram_id, o.client_username,
                        o.master_telegram_id, o.profile_name, o.order_status,
                        o.payment_status, o.paid_amount,
                        COALESCE((
                            SELECT MIN(h.created_at)
                            FROM order_status_history h
                            WHERE h.order_id=o.id
                              AND UPPER(COALESCE(h.payment_status,'')) IN ('GIFT','PAID')
                        ), o.created_at) AS gift_at,
                        COALESCE(o.dispute_opened_at, o.created_at) AS dispute_at
                    FROM orders o
                )
                SELECT o.id, o.created_at, o.client_telegram_id, o.client_username,
                       o.master_telegram_id, o.profile_name, o.order_status,
                       o.payment_status, o.paid_amount, o.gift_at, o.dispute_at
                FROM order_events o
                WHERE (
                    (o.created_at >= %s AND o.created_at < %s)
                    OR (
                        UPPER(COALESCE(o.payment_status,'')) IN ('GIFT','PAID')
                        AND o.gift_at >= %s AND o.gift_at < %s
                    )
                    OR (
                        (o.payment_status='DISPUTE' OR o.order_status='DISPUTE')
                        AND o.dispute_at >= %s AND o.dispute_at < %s
                    )
                )
                {filter_sql}
                ORDER BY o.created_at, o.id
                """,
                (
                    period_start, period_end,
                    period_start, period_end,
                    period_start, period_end,
                    *filter_params,
                ),
            )
            order_rows = cur.fetchall()

            def optional_query(name, sql, default, one=False):
                savepoint = f"analytics_{name}"
                cur.execute(f"SAVEPOINT {savepoint}")
                try:
                    cur.execute(sql)
                    result = cur.fetchone() if one else cur.fetchall()
                    cur.execute(f"RELEASE SAVEPOINT {savepoint}")
                    return result
                except Exception as query_error:
                    cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
                    cur.execute(f"RELEASE SAVEPOINT {savepoint}")
                    report_warnings.append(f"{name} unavailable")
                    log("ADMIN ANALYTICS OPTIONAL QUERY ERROR", name, repr(query_error))
                    return default

            report_stage = "wallet queries"
            swapper_wallet_rows = optional_query(
                "swapper_wallets",
                """
                SELECT telegram_id, balance, is_online
                FROM masters
                WHERE is_active=TRUE
                ORDER BY telegram_id
                """,
                [],
            )
            creator_wallet_rows = optional_query(
                "date_creator_wallets",
                """
                SELECT telegram_id, available_balance
                FROM date_creator_wallets
                ORDER BY telegram_id
                """,
                [],
            )
            frozen_cycle_total, frozen_loyalty_total = optional_query(
                "date_creator_rewards",
                """
                SELECT
                    COALESCE(SUM(cycle_reward) FILTER (WHERE cycle_status='FROZEN'), 0),
                    COALESCE(SUM(loyalty_reward) FILTER (WHERE loyalty_status='FROZEN'), 0)
                FROM date_creator_rewards
                """,
                (Decimal("0"), Decimal("0")),
                one=True,
            )
        finally:
            cur.close()
            conn.close()

        report_stage = "report aggregation"

        def normalized_event_time(value):
            if value is None:
                return None
            # Older installations may still return TIMESTAMP values without a
            # timezone. They represent local bot time; comparing them directly
            # with the timezone-aware report bounds raises TypeError.
            if value.tzinfo is None:
                return value.replace(tzinfo=BOT_TIMEZONE)
            return value.astimezone(BOT_TIMEZONE)

        def in_period(value):
            normalized = normalized_event_time(value)
            return normalized is not None and period_start <= normalized < period_end

        daily = {}
        cursor_day = period_start.date()
        while cursor_day < period_end.date():
            daily[cursor_day.isoformat()] = {
                "date": cursor_day.isoformat(),
                "created_dates": 0,
                "value_dates": 0,
                "value_usdt": Decimal("0"),
                "disputes": 0,
            }
            cursor_day += timedelta(days=1)
        swappers = {}
        creators = {}
        personas = {}
        total_leads = assigned_dates = value_dates = disputes = 0
        total_value = Decimal("0")

        def person_bucket(container, key, label):
            return container.setdefault(key, {
                "id": key,
                "label": label,
                "created_dates": 0,
                "value_dates": 0,
                "value_usdt": Decimal("0"),
                "disputes": 0,
            })

        for (
            order_id, created_at, creator_id, creator_username, master_id,
            stored_persona, order_status, payment_status, paid_amount,
            gift_at, dispute_at,
        ) in order_rows:
            creator_label = f"@{creator_username}" if creator_username else str(creator_id or "Unknown")
            creator_key = str(creator_id or creator_label)
            swapper_key = str(master_id) if master_id is not None else "unassigned"
            persona = canonical_persona_name(stored_persona)
            creator_stats = person_bucket(creators, creator_key, creator_label)
            swapper_stats = person_bucket(swappers, swapper_key, swapper_key)
            persona_stats = personas.setdefault(persona, {
                "persona": persona,
                "created_dates": 0,
                "value_dates": 0,
                "value_usdt": Decimal("0"),
                "disputes": 0,
            })
            if in_period(created_at):
                created_at = normalized_event_time(created_at)
                total_leads += 1
                assigned_dates += int(master_id is not None)
                day = daily[created_at.astimezone(BOT_TIMEZONE).date().isoformat()]
                day["created_dates"] += 1
                creator_stats["created_dates"] += 1
                swapper_stats["created_dates"] += 1
                persona_stats["created_dates"] += 1
            is_value = str(payment_status or "").upper() in ("GIFT", "PAID")
            if is_value and in_period(gift_at):
                gift_at = normalized_event_time(gift_at)
                amount = Decimal(paid_amount or 0)
                value_dates += 1
                total_value += amount
                day = daily[gift_at.astimezone(BOT_TIMEZONE).date().isoformat()]
                day["value_dates"] += 1
                day["value_usdt"] += amount
                for stats in (creator_stats, swapper_stats, persona_stats):
                    stats["value_dates"] += 1
                    stats["value_usdt"] += amount
            is_dispute = payment_status == "DISPUTE" or order_status == "DISPUTE"
            if is_dispute and in_period(dispute_at):
                dispute_at = normalized_event_time(dispute_at)
                disputes += 1
                day = daily[dispute_at.astimezone(BOT_TIMEZONE).date().isoformat()]
                day["disputes"] += 1
                creator_stats["disputes"] += 1
                swapper_stats["disputes"] += 1
                persona_stats["disputes"] += 1

        def serialize_stats(values, sort_key="value_usdt"):
            result = []
            for item in values:
                converted = dict(item)
                converted["value_usdt"] = format_money(item["value_usdt"])
                converted["conversion_percent"] = str(
                    (Decimal(item["value_dates"]) * Decimal("100") /
                     Decimal(item["created_dates"]))
                    .quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                    if item["created_dates"] else Decimal("0.00")
                )
                result.append(converted)
            return sorted(
                result,
                key=lambda item: (
                    -Decimal(item[sort_key]) if sort_key == "value_usdt"
                    else -int(item[sort_key]),
                    str(item.get("label") or item.get("persona") or ""),
                ),
            )

        swapper_debt = sum(
            (max(-Decimal(balance or 0), Decimal("0"))
             for _, balance, _ in swapper_wallet_rows),
            Decimal("0"),
        )
        creator_available = sum(
            (Decimal(balance or 0) for _, balance in creator_wallet_rows),
            Decimal("0"),
        )
        average_value = total_value / value_dates if value_dates else Decimal("0")
        conversion = (
            Decimal(value_dates) * Decimal("100") / Decimal(total_leads)
            if total_leads else Decimal("0")
        )
        daily_output = []
        for item in daily.values():
            serialized = dict(item)
            serialized["value_usdt"] = format_money(item["value_usdt"])
            daily_output.append(serialized)
        response = jsonify({
            "generated_at": datetime.now(BOT_TIMEZONE).isoformat(),
            "timezone": "Asia/Jerusalem",
            "warnings": report_warnings,
            "period": {
                "start": period_start.isoformat(),
                "end_exclusive": period_end.isoformat(),
            },
            "filters": {
                "operator_id": operator_value or None,
                "swapper_id": swapper_value or None,
                "persona": persona_value or None,
            },
            "summary": {
                "created_dates": total_leads,
                "assigned_dates": assigned_dates,
                "value_dates": value_dates,
                "disputes": disputes,
                "total_value_usdt": format_money(total_value),
                "average_value_usdt": format_money(average_value),
                "conversion_percent": str(conversion.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            },
            "wallet_totals": {
                "swapper_wallets": len(swapper_wallet_rows),
                "swapper_debt_usdt": format_money(swapper_debt),
                "date_creator_wallets": len(creator_wallet_rows),
                "date_creator_available_usdt": format_money(creator_available),
                "date_creator_cycle_frozen_usdt": format_money(frozen_cycle_total),
                "date_creator_loyalty_frozen_usdt": format_money(frozen_loyalty_total),
            },
            "daily": daily_output,
            "top_swappers": serialize_stats(swappers.values()),
            "top_date_creators": serialize_stats(creators.values()),
            "personas": serialize_stats(personas.values()),
            "wallets": {
                "swappers": [
                    {"telegram_id": int(telegram_id), "balance_usdt": format_money(balance), "online": bool(online)}
                    for telegram_id, balance, online in swapper_wallet_rows
                ],
                "date_creators": [
                    {"telegram_id": int(telegram_id), "available_usdt": format_money(balance)}
                    for telegram_id, balance in creator_wallet_rows
                ],
            },
        })
        response.headers["Cache-Control"] = "no-store"
        return response
    except ValueError as error:
        return jsonify(error=str(error)), 400
    except Exception as error:
        error_id = secrets.token_hex(4)
        log("ADMIN ANALYTICS API ERROR", error_id, report_stage, repr(error))
        return jsonify(
            error="Could not build analytics report",
            error_id=error_id,
            stage=report_stage,
        ), 500


@app.route("/cycle-progress", methods=["GET"])
def cycle_progress_page():
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>My Target</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{color-scheme:light dark;--accent:var(--tg-theme-button-color,#6c63ff);--text:var(--tg-theme-text-color,#f7f7fb);--hint:var(--tg-theme-hint-color,#a6a7b7);--card:var(--tg-theme-secondary-bg-color,#171925);--bg:var(--tg-theme-bg-color,#0d0e16)}*{box-sizing:border-box}body{min-height:100vh;margin:0;padding:18px 16px calc(28px + env(safe-area-inset-bottom));overflow-x:hidden;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--text);background:radial-gradient(circle at 20% 0%,color-mix(in srgb,var(--accent) 27%,transparent),transparent 35%),radial-gradient(circle at 100% 35%,rgba(41,203,255,.16),transparent 38%),var(--bg)}.wrap{width:min(100%,480px);margin:auto}.hero{text-align:center}.eyebrow{display:inline-flex;gap:7px;align-items:center;padding:7px 12px;border:1px solid color-mix(in srgb,var(--accent) 38%,transparent);border-radius:999px;color:var(--hint);background:color-mix(in srgb,var(--card) 80%,transparent);font-size:12px;font-weight:750;letter-spacing:.08em;text-transform:uppercase}.hero h1{margin:13px 0 5px;font-size:27px;letter-spacing:-.04em}.cycle{color:var(--hint);font-size:14px}.ring-wrap{position:relative;width:270px;height:270px;margin:22px auto 18px;filter:drop-shadow(0 22px 35px color-mix(in srgb,var(--accent) 25%,transparent))}.ring{width:100%;height:100%;transform:rotate(-90deg)}.track,.progress{fill:none;stroke-width:15}.track{stroke:color-mix(in srgb,var(--hint) 17%,transparent)}.progress{stroke:url(#gradient);stroke-linecap:round;stroke-dasharray:691.15;stroke-dashoffset:691.15;transition:stroke-dashoffset 1.35s cubic-bezier(.2,.85,.25,1)}.ring-core{position:absolute;inset:34px;display:flex;flex-direction:column;align-items:center;justify-content:center;border:1px solid color-mix(in srgb,var(--accent) 24%,transparent);border-radius:50%;background:linear-gradient(145deg,color-mix(in srgb,var(--card) 92%,white 4%),color-mix(in srgb,var(--bg) 94%,black));box-shadow:inset 0 0 34px color-mix(in srgb,var(--accent) 12%,transparent)}.percent{font-size:48px;font-weight:850;line-height:1;letter-spacing:-.06em}.label{margin-top:8px;color:var(--hint);font-size:13px;font-weight:650}.pulse{position:absolute;inset:-5px;border:1px solid color-mix(in srgb,var(--accent) 28%,transparent);border-radius:50%;animation:pulse 2.5s ease-out infinite}@keyframes pulse{0%{transform:scale(.94);opacity:.7}75%,100%{transform:scale(1.08);opacity:0}}.money{margin:0 0 16px;text-align:center;font-size:19px;font-weight:800}.money span{color:var(--hint);font-weight:600}.bar{height:10px;overflow:hidden;border-radius:99px;background:color-mix(in srgb,var(--hint) 16%,transparent)}.bar>i{display:block;width:0;height:100%;border-radius:inherit;background:linear-gradient(90deg,#7b61ff,#23d5ff,#56f39a);box-shadow:0 0 14px color-mix(in srgb,var(--accent) 55%,transparent);transition:width 1.25s cubic-bezier(.2,.85,.25,1)}.grid{display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:14px}.card{padding:15px;border:1px solid color-mix(in srgb,var(--hint) 13%,transparent);border-radius:18px;background:linear-gradient(145deg,color-mix(in srgb,var(--card) 96%,white 2%),color-mix(in srgb,var(--card) 88%,transparent));box-shadow:0 10px 28px rgba(0,0,0,.12)}.card b{display:block;margin-bottom:6px;font-size:19px}.card small{color:var(--hint);font-size:12px}.wide{grid-column:1/-1;display:flex;justify-content:space-between;gap:10px;align-items:center}.countdown{text-align:right;font-variant-numeric:tabular-nums}.status{margin-top:12px;padding:14px 15px;border-radius:17px;text-align:center;font-weight:750;background:color-mix(in srgb,var(--accent) 14%,var(--card));border:1px solid color-mix(in srgb,var(--accent) 26%,transparent)}.info{margin:13px 5px 0;color:var(--hint);font-size:12px;line-height:1.5;text-align:center}.loading,.error{padding:70px 18px;text-align:center}.spinner{width:44px;height:44px;margin:0 auto 16px;border:4px solid color-mix(in srgb,var(--hint) 20%,transparent);border-top-color:var(--accent);border-radius:50%;animation:spin .8s linear infinite}@keyframes spin{to{transform:rotate(360deg)}}.error{color:#ff7676}.hidden{display:none}.spark{position:fixed;z-index:-1;width:5px;height:5px;border-radius:50%;background:#56f39a;animation:float 5s ease-in-out infinite}@keyframes float{50%{transform:translateY(-28px) scale(1.5);opacity:.35}}
</style></head><body><div class="wrap"><div id="loading" class="loading"><div class="spinner"></div>Calculating Circle 1…</div><div id="error" class="error hidden"></div><main id="content" class="hidden"><section class="hero"><div class="eyebrow">⚡ Circle 1 · live target</div><h1>My Target</h1><div id="cycle" class="cycle"></div></section><div class="ring-wrap"><div class="pulse"></div><svg class="ring" viewBox="0 0 250 250" aria-label="Circle 1 completion"><defs><linearGradient id="gradient"><stop offset="0%" stop-color="#7b61ff"/><stop offset="55%" stop-color="#23d5ff"/><stop offset="100%" stop-color="#56f39a"/></linearGradient></defs><circle class="track" cx="125" cy="125" r="110"/><circle id="ring" class="progress" cx="125" cy="125" r="110"/></svg><div class="ring-core"><div id="percent" class="percent">0%</div><div class="label">TARGET COMPLETE</div></div></div><div class="bar"><i id="bar"></i></div><div class="grid"><div class="card"><b id="values">—</b><small>confirmed Value Swaps</small></div><div class="card wide"><div><b id="days">—</b><small>time left in Circle 1</small></div><div id="countdown" class="countdown">—</div></div><div class="card wide"><div><b id="pace">—</b><small id="paceNote">schedule status</small></div></div></div><div id="status" class="status"></div><p class="info">The schedule assumes the target is completed evenly throughout Circle 1 (8→8). Data updates after every confirmed Value.</p></main></div>
<script>
const tg=window.Telegram.WebApp;tg.ready();tg.expand();const token=new URLSearchParams(location.search).get('token')||'';const $=id=>document.getElementById(id);function money(v){return new Intl.NumberFormat('en-US',{minimumFractionDigits:2,maximumFractionDigits:2}).format(v)+' LP'}function post(){const form=new FormData();form.append('init_data',tg.initData);form.append('access_token',token);return fetch('/api/cycle-progress',{method:'POST',body:form}).then(async r=>{const data=await r.json().catch(()=>({}));if(!r.ok)throw new Error(data.error||`Request failed (${r.status})`);return data})}function tick(end){const render=()=>{const s=Math.max(0,Math.floor((new Date(end)-Date.now())/1000)),d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);$('days').textContent=d+' days';$('countdown').textContent=`${String(h).padStart(2,'0')}h ${String(m).padStart(2,'0')}m`};render();setInterval(render,30000)}post().then(data=>{$('loading').classList.add('hidden');$('content').classList.remove('hidden');$('cycle').textContent=data.cycle_label;$('values').textContent=data.value_dates;$('pace').textContent=data.target_set?`${data.pace_ahead?'🟢 Ahead':'🔴 Behind'} ${money(Math.abs(data.pace_difference))}`:'—';$('paceNote').textContent=data.target_set?`Expected now: ${money(data.expected_value)} (${data.expected_percent}%)`:'schedule status';const visual=Math.min(100,Math.max(0,data.percent));requestAnimationFrame(()=>{ $('ring').style.strokeDashoffset=691.15*(1-visual/100);$('bar').style.width=visual+'%';let n=0;const timer=setInterval(()=>{n=Math.min(data.percent,n+Math.max(.3,data.percent/45));$('percent').textContent=n.toFixed(n<10?1:0)+'%';if(n>=data.percent)clearInterval(timer)},24)});$('status').textContent=data.status_text;tick(data.cycle_end);for(let i=0;i<12;i++){const s=document.createElement('i');s.className='spark';s.style.left=(Math.random()*100)+'vw';s.style.top=(15+Math.random()*75)+'vh';s.style.animationDelay=(Math.random()*4)+'s';document.body.appendChild(s)}}).catch(e=>{$('loading').classList.add('hidden');$('error').classList.remove('hidden');$('error').textContent=e.message});
</script>
</body></html>""", 200, {"Content-Type":"text/html; charset=utf-8","Cache-Control":"no-store"}


@app.route("/api/cycle-progress", methods=["POST"])
def cycle_progress_api():
    try:
        user_id, _ = verify_webapp_request(request.form)
        if not is_cycle_participant(user_id):
            return jsonify(error="Circle 1 is private. Tap Create Circle in the bot menu."), 403
        cycle_start, cycle_end = date_creator_cycle_bounds()
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                SELECT COALESCE(SUM(o.paid_amount), 0), COUNT(*)
                FROM orders o
                WHERE UPPER(COALESCE(o.payment_status, '')) IN ('GIFT', 'PAID')
                  AND COALESCE((
                      SELECT MIN(h.created_at)
                      FROM order_status_history h
                      WHERE h.order_id=o.id
                        AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
                  ), o.created_at) >= %s
                  AND COALESCE((
                      SELECT MIN(h.created_at)
                      FROM order_status_history h
                      WHERE h.order_id=o.id
                        AND UPPER(COALESCE(h.payment_status, '')) IN ('GIFT', 'PAID')
                  ), o.created_at) < %s
                """,
                (cycle_start, cycle_end),
            )
            current_value, value_dates = cur.fetchone()
            target_value, target_contributors, target_source = get_cycle_team_target(
                cur, cycle_start, cycle_end
            )
            cur.execute("SELECT COUNT(*) FROM cycle_progress_likes")
            like_count = int(cur.fetchone()[0] or 0)
            cur.execute(
                "SELECT EXISTS(SELECT 1 FROM cycle_progress_likes WHERE telegram_id=%s)",
                (user_id,),
            )
            liked = bool(cur.fetchone()[0])
        finally:
            cur.close()
            conn.close()

        current_value = Decimal(current_value or 0)
        target_value = Decimal(target_value or 0)
        target_set = target_value > 0
        percent = (
            (current_value / target_value * Decimal("100"))
            if target_set else Decimal("0")
        )
        remaining = max(Decimal("0"), target_value - current_value)
        now = datetime.now(BOT_TIMEZONE)
        cycle_seconds = max(1.0, (cycle_end - cycle_start).total_seconds())
        elapsed_seconds = min(
            cycle_seconds,
            max(0.0, (now - cycle_start).total_seconds()),
        )
        elapsed_ratio = Decimal(str(elapsed_seconds / cycle_seconds))
        expected_value = target_value * elapsed_ratio if target_set else Decimal("0")
        expected_percent = elapsed_ratio * Decimal("100")
        pace_difference = current_value - expected_value
        seconds_remaining = max(0.0, (cycle_end - now).total_seconds())
        days_remaining = Decimal(str(seconds_remaining / 86400))
        required_daily_value = (
            remaining / days_remaining
            if target_set and remaining > 0 and days_remaining > 0
            else Decimal("0")
        )
        if not target_set:
            status_text = "🎯 The cycle target has not been set yet"
        elif current_value >= target_value:
            status_text = "🏆 Target achieved — amazing teamwork!"
        elif pace_difference < 0:
            status_text = "⏱ Behind schedule — time to increase the daily pace"
        elif percent >= 75:
            status_text = "🔥 Final stretch — the target is close!"
        elif percent >= 40:
            status_text = "⚡ Great pace — keep the momentum!"
        else:
            status_text = "🚀 The cycle is moving — every Value counts!"
        return jsonify(
            cycle_label=(
                f"Circle 1 · {cycle_start.strftime('%d %b %Y')} → "
                f"{cycle_end.strftime('%d %b %Y')}"
            ),
            cycle_end=cycle_end.isoformat(),
            current_value=float(current_value),
            target_value=float(target_value),
            remaining_value=float(remaining),
            percent=float(percent.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)),
            expected_value=float(expected_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            expected_percent=float(expected_percent.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)),
            pace_difference=float(pace_difference.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            pace_ahead=pace_difference >= 0,
            required_daily_value=float(required_daily_value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            value_dates=int(value_dates or 0),
            like_count=like_count,
            liked=liked,
            target_set=target_set,
            target_source=target_source,
            target_contributors=target_contributors,
            status_text=status_text,
        )
    except ValueError as error:
        return jsonify(error=str(error)), 401
    except Exception as error:
        log("CYCLE PROGRESS API ERROR", repr(error))
        return jsonify(error="Could not load cycle progress"), 500


@app.route("/api/cycle-progress/like", methods=["POST"])
def cycle_progress_like_api():
    try:
        user_id, _ = verify_webapp_request(request.form)
        if not is_cycle_participant(user_id):
            return jsonify(error="Circle 1 is private"), 403
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                INSERT INTO cycle_progress_likes (telegram_id)
                VALUES (%s)
                ON CONFLICT (telegram_id) DO NOTHING
                """,
                (user_id,),
            )
            cur.execute("SELECT COUNT(*) FROM cycle_progress_likes")
            like_count = int(cur.fetchone()[0] or 0)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            cur.close()
            conn.close()
        return jsonify(liked=True, like_count=like_count)
    except ValueError as error:
        return jsonify(error=str(error)), 401
    except Exception as error:
        log("CYCLE PROGRESS LIKE ERROR", repr(error))
        return jsonify(error="Could not save your like"), 500


@app.route("/monthly-leads", methods=["GET"])
def monthly_leads_page():
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Swap Journal</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{color-scheme:light dark}*{box-sizing:border-box}body{margin:0;padding:12px 12px calc(18px + env(safe-area-inset-bottom));font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--tg-theme-text-color,#111);background:var(--tg-theme-bg-color,#fff)}h1{margin:0 0 4px;font-size:22px}.sub{margin:0 0 12px;color:var(--tg-theme-hint-color,#777);font-size:14px}.picker{display:grid;grid-template-columns:1fr;gap:8px;padding:10px;border-radius:15px;background:var(--tg-theme-secondary-bg-color,#f3f3f3)}input,select,button{width:100%;min-width:0;min-height:44px;border-radius:12px;font:inherit;font-size:16px}input,select{padding:7px 10px;border:1px solid var(--tg-theme-hint-color,#999);color:var(--tg-theme-text-color,#111);background:var(--tg-theme-bg-color,#fff)}button{padding:8px 16px;border:0;font-weight:750;color:var(--tg-theme-button-text-color,#fff);background:var(--tg-theme-button-color,#2481cc)}.custom{display:grid;grid-template-columns:1fr 1fr;gap:8px}.hidden{display:none}.error{min-height:18px;margin:7px 2px;color:#d63333;font-size:13px;font-weight:650}.summary{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:8px 0 14px}.stat{padding:12px;border-radius:14px;text-align:center;background:var(--tg-theme-secondary-bg-color,#f3f3f3)}.stat strong{display:block;font-size:22px}.section{margin:14px 0 7px;font-size:19px}.lead{margin:7px 0;padding:11px;border-radius:14px;background:var(--tg-theme-secondary-bg-color,#f3f3f3);line-height:1.38;font-size:14px}.lead b{font-size:16px}.muted{color:var(--tg-theme-hint-color,#777)}.empty{padding:14px;text-align:center;color:var(--tg-theme-hint-color,#777)}.chart-wrap{overflow-x:auto;padding:10px 6px 6px;border-radius:14px;background:var(--tg-theme-secondary-bg-color,#f3f3f3)}.chart{display:flex;align-items:flex-end;gap:5px;min-width:720px;height:180px;border-bottom:1px solid var(--tg-theme-hint-color,#999)}.day{display:flex;flex:1;min-width:18px;height:100%;flex-direction:column;justify-content:flex-end;align-items:center}.bar{width:100%;min-height:2px;border-radius:5px 5px 0 0;background:var(--tg-theme-button-color,#2481cc)}.day small{height:27px;padding-top:4px;font-size:9px;color:var(--tg-theme-hint-color,#777)}.chart-note{margin-top:7px;font-size:12px;color:var(--tg-theme-hint-color,#777)}
.bars{display:flex;align-items:flex-end;gap:2px;width:100%;height:145px}.bar-col{display:flex;flex:1;height:100%;flex-direction:column;justify-content:flex-end;align-items:center}.bar-col .count{height:14px;font-size:9px;font-weight:700}.bar-col .bar{width:100%;min-height:0}.bar.gift{background:#2fbf71}.bar.dispute{background:#ef5350}.legend{display:flex;gap:14px;margin:7px 2px 0;font-size:12px;font-weight:650}.legend i{display:inline-block;width:10px;height:10px;margin-right:4px;border-radius:3px}.legend .gift{background:#2fbf71}.legend .dispute{background:#ef5350}
.stat{position:relative}.info{position:absolute;top:6px;right:6px;width:22px;min-width:22px;min-height:22px;height:22px;padding:0;border-radius:50%;font-size:13px;line-height:22px;background:var(--tg-theme-button-color,#2481cc)}.section-info{position:static;display:inline-block;margin-left:5px;vertical-align:2px}.help{position:fixed;z-index:20;inset:0;display:flex;align-items:center;justify-content:center;padding:20px;background:rgba(0,0,0,.45)}.help.hidden{display:none}.help-box{position:relative;width:min(100%,380px);padding:20px;border-radius:18px;background:var(--tg-theme-bg-color,#fff);box-shadow:0 10px 35px rgba(0,0,0,.25)}.help-box h3{margin:0 30px 8px 0}.help-box p{margin:0;line-height:1.45}.help-close{position:absolute;top:8px;right:8px;width:32px;min-width:32px;min-height:32px;height:32px;padding:0;border-radius:50%;font-size:20px}
</style></head><body>
<h1>📔 Swap Journal</h1><p class="sub">Choose an 8→8 cycle or any custom date range</p>
<div class="picker"><select id="mode"><option value="cycle">Cycle 8 → 8</option><option value="custom">Custom dates</option></select><input id="month" type="month"><div id="custom" class="custom hidden"><input id="startDate" type="date" aria-label="Start date"><input id="endDate" type="date" aria-label="End date"></div><select id="operator"><option value="">All Swap Creators</option></select><select id="swapper"><option value="">All Swappers</option></select><select id="persona"><option value="">All Personas</option><option value="__unknown__">Unknown</option></select><button id="load">Show</button></div>
<div id="error" class="error"></div><div id="content"></div><div id="help" class="help hidden"><div class="help-box"><button id="helpClose" class="help-close" type="button">×</button><h3 id="helpTitle"></h3><p id="helpText"></p></div></div>
<script>
const tg=window.Telegram.WebApp;tg.ready();tg.expand();const accessToken=new URLSearchParams(location.search).get('token')||'',modeInput=document.getElementById('mode'),monthInput=document.getElementById('month'),customInput=document.getElementById('custom'),startInput=document.getElementById('startDate'),endInput=document.getElementById('endDate'),operatorInput=document.getElementById('operator'),swapperInput=document.getElementById('swapper'),personaInput=document.getElementById('persona'),error=document.getElementById('error'),content=document.getElementById('content');
const now=new Date(),today=`${now.getFullYear()}-${String(now.getMonth()+1).padStart(2,'0')}-${String(now.getDate()).padStart(2,'0')}`;monthInput.value=today.slice(0,7);endInput.value=today;const weekAgo=new Date(now);weekAgo.setDate(now.getDate()-7);startInput.value=`${weekAgo.getFullYear()}-${String(weekAgo.getMonth()+1).padStart(2,'0')}-${String(weekAgo.getDate()).padStart(2,'0')}`;
function esc(value){return String(value??'—').replace(/[&<>"']/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]))}
function postForm(url,form){return new Promise((resolve,reject)=>{const xhr=new XMLHttpRequest();xhr.open('POST',url);xhr.onload=()=>{let result={};try{result=JSON.parse(xhr.responseText||'{}')}catch(_){result={error:'Invalid server response'}}if(xhr.status>=200&&xhr.status<300)resolve(result);else reject(new Error(result.error||`Request failed (${xhr.status})`))};xhr.onerror=()=>reject(new Error('Connection failed. Reopen the Mini App and try again.'));xhr.send(form)})}
function giftCard(item){return `<div class="lead"><b>🎁 #${esc(item.id)} · ${esc(item.gift)} LP</b><br>Client: ${esc(item.contact)}<br>Swap Creator: ${esc(item.operator)}<br>Persona: ${esc(item.persona)}<br>Swapper: ${esc(item.swapper)}<br><span class="muted">Confirmed: ${esc(item.event_at)}</span></div>`}
function disputeCard(item){return `<div class="lead"><b>⚠️ #${esc(item.id)}</b><br>Client: ${esc(item.contact)}<br>Swap Creator: ${esc(item.operator)}<br>Persona: ${esc(item.persona)}<br>Swapper: ${esc(item.swapper)}<br>Reason: ${esc(item.reason)}<br><span class="muted">Opened: ${esc(item.event_at)}</span></div>`}
function chart(days){const max=Math.max(1,...days.flatMap(day=>[day.gifts,day.disputes])),width=Math.max(720,days.length*34),height=value=>value?Math.max(4,value/max*115):0;return `<div class="chart-wrap"><div class="chart" style="min-width:${width}px">${days.map(day=>`<div class="day" title="${esc(day.date)}: ${day.gifts} Value, ${day.disputes} Dispute"><div class="bars"><div class="bar-col"><span class="count">${day.gifts||''}</span><div class="bar gift" style="height:${height(day.gifts)}px"></div></div><div class="bar-col"><span class="count">${day.disputes||''}</span><div class="bar dispute" style="height:${height(day.disputes)}px"></div></div></div><small>${esc(day.label)}</small></div>`).join('')}</div><div class="legend"><span><i class="gift"></i>Value</span><span><i class="dispute"></i>Dispute</span></div><div class="chart-note">Daily results by date</div></div>`}
function fillSelect(select,items,allLabel){const selected=select.value;select.innerHTML=`<option value="">${allLabel}</option>`+items.map(item=>`<option value="${esc(item.value)}">${esc(item.label)}</option>`).join('');if([...select.options].some(option=>option.value===selected))select.value=selected}
const helpCopy={leads:['All Swap leads','Swap Requests created during the selected period after applying the Swap Creator, Swapper and Persona filters.'],gifts:['Value Swaps','Swap Requests whose Value was confirmed during the selected period. The LP value is the sum of their final Value amounts.'],disputes:['Disputes','Requests where a Dispute was opened during the selected period after applying the selected filters.'],conversion:['Value conversion','Value Swaps divided by Swap Requests created in the selected period, multiplied by 100.'],bestDay:['Best day','The calendar date with the highest number of Swap Requests created in the selected period.'],bestHour:['Best hour','The one-hour interval with the highest number of Swap Requests created. Time is shown in Israel time.'],chart:['Work by days','For every date, green shows confirmed Values and red shows opened Disputes. Numbers above the bars are daily totals.']};
function info(key,extra=''){return `<button type="button" class="info ${extra}" data-help="${key}" aria-label="How this is calculated">i</button>`}
async function load(){error.textContent='';content.innerHTML='<div class="empty">Loading…</div>';try{const form=new FormData();form.append('init_data',tg.initData);form.append('access_token',accessToken);form.append('mode',modeInput.value);form.append('month',monthInput.value);form.append('start_date',startInput.value);form.append('end_date',endInput.value);form.append('operator',operatorInput.value);form.append('swapper',swapperInput.value);form.append('persona',personaInput.value);const data=await postForm('/api/monthly-leads',form);fillSelect(operatorInput,data.filters.operators,'All Swap Creators');fillSelect(swapperInput,data.filters.swappers,'All Swappers');fillSelect(personaInput,data.filters.personas,'All Personas');content.innerHTML=`<div class="empty">Period: ${esc(data.cycle_label)}</div><div class="summary"><div class="stat">${info('leads')}<strong>${data.overall.total_leads}</strong>All Swap leads</div><div class="stat">${info('gifts')}<strong>${data.gifts.length}</strong>Value Swaps<br><span class="muted">${esc(data.total_gift)} LP</span></div><div class="stat">${info('disputes')}<strong>${data.disputes.length}</strong>Disputes</div><div class="stat">${info('conversion')}<strong>${esc(data.overall.conversion)}%</strong>Value conversion</div><div class="stat">${info('bestDay')}<strong>${esc(data.overall.best_day)}</strong>Best day<br><span class="muted">${data.overall.best_day_count} leads</span></div><div class="stat">${info('bestHour')}<strong>${esc(data.overall.best_hour)}</strong>Best hour<br><span class="muted">${data.overall.best_hour_count} leads</span></div></div><h2 class="section">📊 Work by days ${info('chart','section-info')}</h2>${chart(data.daily)}<h2 class="section">🎁 Value Swaps</h2>${data.gifts.length?data.gifts.map(giftCard).join(''):'<div class="empty">No Values</div>'}<h2 class="section">⚠️ Dispute leads</h2>${data.disputes.length?data.disputes.map(disputeCard).join(''):'<div class="empty">No Disputes</div>'}`}catch(e){content.innerHTML='';error.textContent=e.message}}
const help=document.getElementById('help'),helpTitle=document.getElementById('helpTitle'),helpText=document.getElementById('helpText');function closeHelp(){help.classList.add('hidden')}content.addEventListener('click',event=>{const button=event.target.closest('.info');if(!button)return;const copy=helpCopy[button.dataset.help];if(!copy)return;helpTitle.textContent=copy[0];helpText.textContent=copy[1];help.classList.remove('hidden')});document.getElementById('helpClose').addEventListener('click',closeHelp);help.addEventListener('click',event=>{if(event.target===help)closeHelp()});
modeInput.addEventListener('change',()=>{const custom=modeInput.value==='custom';monthInput.classList.toggle('hidden',custom);customInput.classList.toggle('hidden',!custom)});document.getElementById('load').addEventListener('click',load);load();
</script></body></html>""", 200, {"Content-Type":"text/html; charset=utf-8","Cache-Control":"no-store"}


@app.route("/api/monthly-leads", methods=["POST"])
def monthly_leads_api():
    try:
        user_id, _ = verify_webapp_request(request.form)
        if not is_admin(user_id):
            return jsonify(error="Admin access required"), 403
        mode = (request.form.get("mode") or "cycle").strip().lower()
        month_value = (request.form.get("month") or "").strip()
        if mode == "custom":
            try:
                month_start = datetime.strptime(
                    (request.form.get("start_date") or "").strip(), "%Y-%m-%d"
                ).replace(tzinfo=BOT_TIMEZONE)
                selected_end = datetime.strptime(
                    (request.form.get("end_date") or "").strip(), "%Y-%m-%d"
                ).replace(tzinfo=BOT_TIMEZONE)
            except ValueError:
                raise ValueError("Select valid start and end dates")
            if selected_end < month_start:
                raise ValueError("End date cannot be before start date")
            month_end = selected_end + timedelta(days=1)
            if month_end - month_start > timedelta(days=366):
                raise ValueError("Custom period cannot exceed 366 days")
            period_label = (
                f"{month_start.strftime('%Y-%m-%d')} → "
                f"{selected_end.strftime('%Y-%m-%d')}"
            )
        elif mode == "cycle":
            try:
                month_start = datetime.strptime(month_value, "%Y-%m").replace(
                    day=8, tzinfo=BOT_TIMEZONE
                )
            except ValueError:
                raise ValueError("Select a valid month")
            if month_start.month == 12:
                month_end = month_start.replace(year=month_start.year + 1, month=1, day=8)
            else:
                month_end = month_start.replace(month=month_start.month + 1, day=8)
            period_label = (
                f"{month_start.strftime('%Y-%m-%d')} → "
                f"{month_end.strftime('%Y-%m-%d')}"
            )
        else:
            raise ValueError("Select a valid report mode")
        if month_start.year < 2020 or month_start.year > datetime.now(BOT_TIMEZONE).year + 1:
            raise ValueError("Selected period is outside the allowed range")

        operator_filter = (request.form.get("operator") or "").strip()
        swapper_filter = (request.form.get("swapper") or "").strip()
        persona_filter = (request.form.get("persona") or "").strip()
        filter_sql = ""
        filter_params = []
        if operator_filter.startswith("username:"):
            operator_username = operator_filter.split(":", 1)[1].strip().lower()
            if not operator_username:
                raise ValueError("Select a valid Swap Creator")
            filter_sql += " AND LOWER(COALESCE(o.client_username, '')) = %s"
            filter_params.append(operator_username)
        elif operator_filter.startswith("id:"):
            try:
                operator_id = int(operator_filter.split(":", 1)[1])
            except ValueError:
                raise ValueError("Select a valid Swap Creator")
            filter_sql += " AND o.client_telegram_id = %s"
            filter_params.append(operator_id)
        elif operator_filter:
            raise ValueError("Select a valid Swap Creator")
        if swapper_filter:
            try:
                swapper_id = int(swapper_filter)
            except ValueError:
                raise ValueError("Select a valid Swapper")
            filter_sql += " AND o.master_telegram_id = %s"
            filter_params.append(swapper_id)
        if persona_filter:
            if persona_filter == "__unknown__":
                filter_sql += """
                    AND NOT EXISTS (
                        SELECT 1 FROM personas p
                        WHERE p.is_active = TRUE
                          AND LOWER(p.name) = LOWER(COALESCE(o.profile_name, ''))
                    )
                """
            elif len(persona_filter) > 100:
                raise ValueError("Select a valid Persona")
            else:
                filter_sql += """
                    AND LOWER(COALESCE(o.profile_name, '')) = LOWER(%s)
                    AND EXISTS (
                        SELECT 1 FROM personas p
                        WHERE p.is_active = TRUE AND LOWER(p.name) = LOWER(%s)
                    )
                """
                filter_params.extend((persona_filter, persona_filter))

        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                SELECT DISTINCT client_username, client_telegram_id
                FROM orders
                WHERE NULLIF(client_username, '') IS NOT NULL
                   OR client_telegram_id IS NOT NULL
                """
            )
            operator_rows = cur.fetchall()
            cur.execute(
                """
                SELECT DISTINCT master_telegram_id
                FROM orders
                WHERE master_telegram_id IS NOT NULL
                ORDER BY master_telegram_id
                """
            )
            swapper_rows = cur.fetchall()
            cur.execute(
                """
                SELECT name
                FROM personas
                WHERE is_active = TRUE
                ORDER BY LOWER(name), id
                """
            )
            persona_rows = cur.fetchall()
            cur.execute(
                f"""
                SELECT o.id, o.client_username, o.client_telegram_id, o.contact_text,
                       o.profile_name, o.master_telegram_id, o.paid_amount,
                       COALESCE(gift_history.created_at, o.created_at) AS event_at
                FROM orders o
                LEFT JOIN LATERAL (
                    SELECT created_at
                    FROM order_status_history
                    WHERE order_id=o.id AND UPPER(COALESCE(payment_status,'')) IN ('GIFT','PAID')
                    ORDER BY created_at DESC, id DESC LIMIT 1
                ) gift_history ON TRUE
                WHERE UPPER(COALESCE(o.payment_status,'')) IN ('GIFT','PAID')
                  AND COALESCE(gift_history.created_at, o.created_at) >= %s
                  AND COALESCE(gift_history.created_at, o.created_at) < %s
                  {filter_sql}
                ORDER BY event_at DESC, o.id DESC
                """,
                (month_start, month_end, *filter_params),
            )
            gift_rows = cur.fetchall()
            cur.execute(
                f"""
                SELECT o.id, o.client_username, o.client_telegram_id, o.contact_text,
                       o.profile_name, o.master_telegram_id, o.dispute_comment,
                       COALESCE(o.dispute_opened_at, o.created_at) AS event_at
                FROM orders o
                WHERE (o.payment_status='DISPUTE' OR o.order_status='DISPUTE')
                  AND COALESCE(o.dispute_opened_at, o.created_at) >= %s
                  AND COALESCE(o.dispute_opened_at, o.created_at) < %s
                  {filter_sql}
                ORDER BY event_at DESC, o.id DESC
                """,
                (month_start, month_end, *filter_params),
            )
            dispute_rows = cur.fetchall()
            cur.execute(
                f"""
                SELECT o.created_at
                FROM orders o
                WHERE o.created_at >= %s AND o.created_at < %s
                  {filter_sql}
                ORDER BY o.created_at
                """,
                (month_start, month_end, *filter_params),
            )
            lead_created_rows = cur.fetchall()
        finally:
            cur.close()
            conn.close()

        def operator_label(username, telegram_id):
            return f"@{username}" if username else str(telegram_id or "—")

        operator_options_by_value = {}
        for username, telegram_id in operator_rows:
            if telegram_id is not None:
                value = f"id:{telegram_id}"
                label = f"@{username}" if username else str(telegram_id)
            elif username:
                value = f"username:{username.lower()}"
                label = f"@{username}"
            else:
                continue
            operator_options_by_value[value] = {"value": value, "label": label}
        operator_options = sorted(
            operator_options_by_value.values(), key=lambda item: item["label"].lower()
        )
        swapper_options = [
            {"value": str(row[0]), "label": str(row[0])} for row in swapper_rows
        ]
        persona_options = [
            {"value": row[0], "label": row[0]} for row in persona_rows
        ]
        persona_options.append({"value": "__unknown__", "label": "Unknown"})
        active_personas_by_name = {row[0].lower(): row[0] for row in persona_rows}

        def persona_label(profile_name):
            return active_personas_by_name.get((profile_name or "").lower(), "Unknown")

        gifts = [
            {
                "id": row[0], "operator": operator_label(row[1], row[2]),
                "contact": row[3] or "—", "persona": persona_label(row[4]),
                "swapper": row[5] or "—", "gift": format_money(row[6] or 0),
                "event_at": row[7].astimezone(BOT_TIMEZONE).strftime("%Y-%m-%d %H:%M"),
            }
            for row in gift_rows
        ]
        disputes = [
            {
                "id": row[0], "operator": operator_label(row[1], row[2]),
                "contact": row[3] or "—", "persona": persona_label(row[4]),
                "swapper": row[5] or "—", "reason": row[6] or "—",
                "event_at": row[7].astimezone(BOT_TIMEZONE).strftime("%Y-%m-%d %H:%M"),
            }
            for row in dispute_rows
        ]
        total_gift = sum((Decimal(row[6] or 0) for row in gift_rows), Decimal("0"))

        cycle_days = []
        day_cursor = month_start.date()
        while day_cursor < month_end.date():
            cycle_days.append({
                "date": day_cursor.isoformat(),
                "label": day_cursor.strftime("%d.%m"),
                "leads": 0,
                "gifts": 0,
                "disputes": 0,
            })
            day_cursor += timedelta(days=1)
        days_by_date = {item["date"]: item for item in cycle_days}
        hour_counts = [0] * 24

        for (created_at,) in lead_created_rows:
            local_created_at = created_at.astimezone(BOT_TIMEZONE)
            day = days_by_date.get(local_created_at.date().isoformat())
            if day:
                day["leads"] += 1
            hour_counts[local_created_at.hour] += 1
        for row in gift_rows:
            day = days_by_date.get(row[7].astimezone(BOT_TIMEZONE).date().isoformat())
            if day:
                day["gifts"] += 1
        for row in dispute_rows:
            day = days_by_date.get(row[7].astimezone(BOT_TIMEZONE).date().isoformat())
            if day:
                day["disputes"] += 1

        total_leads = len(lead_created_rows)
        best_day_data = max(cycle_days, key=lambda item: item["leads"])
        best_hour_number = max(range(24), key=lambda hour: hour_counts[hour])
        if total_leads:
            best_day_date = datetime.strptime(best_day_data["date"], "%Y-%m-%d")
            best_day = best_day_date.strftime("%d.%m %a")
            best_hour = f"{best_hour_number:02d}:00–{(best_hour_number + 1) % 24:02d}:00"
            conversion = (
                Decimal(len(gift_rows)) * Decimal("100") / Decimal(total_leads)
            ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            best_day = "—"
            best_hour = "—"
            conversion = Decimal("0.00")
        return jsonify(
            month=month_value,
            cycle_label=period_label,
            gifts=gifts,
            disputes=disputes,
            total_gift=format_money(total_gift),
            overall={
                "total_leads": total_leads,
                "conversion": str(conversion),
                "best_day": best_day,
                "best_day_count": best_day_data["leads"] if total_leads else 0,
                "best_hour": best_hour,
                "best_hour_count": hour_counts[best_hour_number] if total_leads else 0,
            },
            daily=cycle_days,
            filters={
                "operators": operator_options,
                "swappers": swapper_options,
                "personas": persona_options,
            },
        )
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        log("MONTHLY LEADS API ERROR", repr(e))
        return jsonify(error="Could not load monthly leads"), 500


@app.route("/create-persona", methods=["GET"])
def create_persona_page():
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>Create Persona</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body { margin:0; padding:12px 12px calc(16px + env(safe-area-inset-bottom)); min-height:100dvh;
      font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; color:var(--tg-theme-text-color,#111);
      background:var(--tg-theme-bg-color,#fff); overflow-x:hidden; }
    h1 { margin:0 0 4px; font-size:22px; }
    .sub { margin:0 0 10px; color:var(--tg-theme-hint-color,#777); font-size:14px; }
    .card { padding:12px; border-radius:16px; background:var(--tg-theme-secondary-bg-color,#f3f3f3); }
    label { display:block; margin:10px 0 5px; font-size:14px; font-weight:700; }
    label:first-child { margin-top:0; }
    input, select { display:block; width:100%; min-width:0; min-height:44px; padding:8px 10px; border-radius:12px;
      border:1px solid var(--tg-theme-hint-color,#999); font:inherit; font-size:16px;
      color:var(--tg-theme-text-color,#111); background:var(--tg-theme-bg-color,#fff); }
    .row { display:grid; grid-template-columns:minmax(0,1fr) minmax(0,1fr); gap:8px; }
    .photos { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:8px; }
    .photos img { display:none; width:100%; height:115px; object-fit:cover; border-radius:12px; }
    .note { margin-top:5px; color:var(--tg-theme-hint-color,#777); font-size:11px; }
    .hidden { display:none; }
    .error { min-height:18px; margin:7px 2px 0; color:#d63333; font-size:13px; font-weight:650; }
    button { position:sticky; bottom:max(6px,env(safe-area-inset-bottom)); width:100%; min-height:48px; margin-top:4px;
      border:0; border-radius:14px; font:inherit; font-size:17px; font-weight:800;
      color:var(--tg-theme-button-text-color,#fff); background:var(--tg-theme-button-color,#2481cc); }
    button:disabled { opacity:.55; }
  </style>
</head>
<body>
  <h1>💃 Create Persona</h1>
  <p class="sub">Add profile details and 1–2 photos</p>
  <div class="card">
    <label for="name">Name</label>
    <input id="name" maxlength="50" placeholder="Persona name" autocomplete="off">
    <div class="row">
      <div><label for="hair">Hair color</label>
        <select id="hair"><option value="">Select</option><option>Blonde</option><option>Brunette</option>
          <option>Black</option><option>Brown</option><option>Red</option><option>Other</option></select></div>
      <div><label for="age">Age</label><select id="age"><option value="">Select</option></select></div>
    </div>
    <label for="attitude">Attitude</label>
    <select id="attitude"><option value="">Select</option><option value="Sassy">Sassy — дерзкая, с характером</option><option value="Cuddly">Cuddly — ласковая, любит обниматься</option><option value="Dominant">Dominant — доминантная, любит брать инициативу</option><option value="Ice">Ice — холодная, неприступная</option><option value="Fatal goth">Fatal goth — роковая готка</option><option value="Innocent">Innocent — невинная, наивная</option><option value="Seductive">Seductive — соблазнительная</option><option value="Other">Other — свой вариант</option></select>
    <input id="attitudeCustom" class="hidden" maxlength="50" placeholder="Enter custom Attitude" autocomplete="off">
    <label for="photos">Content photos</label>
    <input id="photos" type="file" accept="image/*" multiple>
    <div class="note">Choose one or two photos. They will be compressed before upload.</div>
    <div class="photos"><img id="preview1"><img id="preview2"></div>
  </div>
  <div id="error" class="error"></div>
  <button id="create" type="button">✨ Create Persona</button>
  <script>
    const tg=window.Telegram.WebApp; tg.ready(); tg.expand();
    const accessToken=new URLSearchParams(window.location.search).get('token')||'';
    const nameInput=document.getElementById('name'), hairInput=document.getElementById('hair');
    const ageInput=document.getElementById('age'), attitudeInput=document.getElementById('attitude'), attitudeCustomInput=document.getElementById('attitudeCustom'), photosInput=document.getElementById('photos');
    const error=document.getElementById('error'), createButton=document.getElementById('create');
    for(let age=18;age<=70;age++) ageInput.add(new Option(String(age),String(age)));
    attitudeInput.addEventListener('change',()=>attitudeCustomInput.classList.toggle('hidden',attitudeInput.value!=='Other'));
    photosInput.addEventListener('change',()=>{
      const files=[...photosInput.files].slice(0,2);
      [document.getElementById('preview1'),document.getElementById('preview2')].forEach((img,index)=>{
        if(files[index]){img.src=URL.createObjectURL(files[index]);img.style.display='block';}
        else{img.removeAttribute('src');img.style.display='none';}
      });
      if(photosInput.files.length>2) error.textContent='Maximum two photos.';
    });
    function postForm(url,form){
      return new Promise((resolve,reject)=>{const xhr=new XMLHttpRequest();xhr.open('POST',url);xhr.onload=()=>{let result={};try{result=JSON.parse(xhr.responseText||'{}');}catch(_){result={error:'Invalid server response'};}if(xhr.status>=200&&xhr.status<300)resolve(result);else reject(new Error(result.error||`Upload failed (${xhr.status})`));};xhr.onerror=()=>reject(new Error('Upload connection failed. Please try again.'));xhr.send(form);});
    }
    async function decodePhoto(file){
      if(window.createImageBitmap){try{return await createImageBitmap(file);}catch(_){}}
      return await new Promise((resolve,reject)=>{const url=URL.createObjectURL(file);const image=new Image();image.onload=()=>{URL.revokeObjectURL(url);resolve(image);};image.onerror=()=>{URL.revokeObjectURL(url);reject(new Error('This photo format cannot be opened. Choose another photo.'));};image.src=url;});
    }
    async function compressPhoto(file){
      const image=await decodePhoto(file);
      const width=image.width||image.naturalWidth, height=image.height||image.naturalHeight;
      const scale=Math.min(1,1280/Math.max(width,height));
      const canvas=document.createElement('canvas'); canvas.width=Math.round(width*scale); canvas.height=Math.round(height*scale);
      canvas.getContext('2d').drawImage(image,0,0,canvas.width,canvas.height); if(image.close)image.close();
      const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/jpeg',0.82));
      if(!blob) throw new Error('Could not process a photo');
      return blob;
    }
    createButton.addEventListener('click',async()=>{
      error.textContent=''; const name=nameInput.value.trim(), hair=hairInput.value, age=ageInput.value, attitude=attitudeInput.value==='Other'?attitudeCustomInput.value.trim():attitudeInput.value;
      const files=[...photosInput.files];
      if(name.length<2){error.textContent='Enter the Persona name.';return;}
      if(!hair){error.textContent='Select hair color.';return;}
      if(!age){error.textContent='Select age.';return;}
      if(!attitude){error.textContent='Select or enter Attitude.';return;}
      if(files.length<1||files.length>2){error.textContent='Choose one or two photos.';return;}
      createButton.disabled=true; createButton.textContent='Uploading…';
      try{
        const form=new FormData(); form.append('init_data',tg.initData); form.append('access_token',accessToken); form.append('name',name);
        form.append('hair_color',hair); form.append('age',age); form.append('attitude',attitude);
        for(const file of files) form.append('photos',await compressPhoto(file),'persona.jpg');
        await postForm('/api/personas',form);
        createButton.textContent='✅ Persona created'; setTimeout(()=>tg.close(),700);
      }catch(e){error.textContent=e.message;createButton.disabled=false;createButton.textContent='✨ Create Persona';}
    });
  </script>
</body>
</html>""", 200, {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
    }


@app.route("/edit-persona", methods=["GET"])
def edit_persona_page():
    return """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>Edit Persona</title><script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
:root{color-scheme:light dark}*{box-sizing:border-box}body{margin:0;padding:12px 12px calc(16px + env(safe-area-inset-bottom));min-height:100dvh;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;color:var(--tg-theme-text-color,#111);background:var(--tg-theme-bg-color,#fff)}
h1{margin:0 0 4px;font-size:22px}.sub{margin:0 0 10px;color:var(--tg-theme-hint-color,#777);font-size:14px}.card{padding:12px;border-radius:16px;background:var(--tg-theme-secondary-bg-color,#f3f3f3)}label{display:block;margin:10px 0 5px;font-size:14px;font-weight:700}label:first-child{margin-top:0}input,select{display:block;width:100%;min-width:0;min-height:44px;padding:8px 10px;border-radius:12px;border:1px solid var(--tg-theme-hint-color,#999);font:inherit;font-size:16px;color:var(--tg-theme-text-color,#111);background:var(--tg-theme-bg-color,#fff)}
.row{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px}.hidden{display:none}.note{margin-top:5px;color:var(--tg-theme-hint-color,#777);font-size:11px}.error{min-height:18px;margin:7px 2px 0;color:#d63333;font-size:13px;font-weight:650}button{position:sticky;bottom:max(6px,env(safe-area-inset-bottom));width:100%;min-height:48px;margin-top:4px;border:0;border-radius:14px;font:inherit;font-size:17px;font-weight:800;color:var(--tg-theme-button-text-color,#fff);background:var(--tg-theme-button-color,#2481cc)}button:disabled{opacity:.55}
</style></head><body>
<h1>✏️ Edit Persona</h1><p class="sub">Change any field; all other details stay the same</p>
<div class="card">
<label for="persona">Persona</label><select id="persona"><option value="">Loading…</option></select>
<label for="name">Name</label><input id="name" maxlength="50">
<div class="row"><div><label for="hair">Hair color</label><select id="hair"><option value="">Select</option><option>Blonde</option><option>Brunette</option><option>Black</option><option>Brown</option><option>Red</option><option>Other</option></select></div>
<div><label for="age">Age</label><select id="age"><option value="">Select</option></select></div></div>
<label for="attitude">Attitude</label><select id="attitude"><option value="">Select</option><option value="Sassy">Sassy — дерзкая, с характером</option><option value="Cuddly">Cuddly — ласковая, любит обниматься</option><option value="Dominant">Dominant — доминантная, любит брать инициативу</option><option value="Ice">Ice — холодная, неприступная</option><option value="Fatal goth">Fatal goth — роковая готка</option><option value="Innocent">Innocent — невинная, наивная</option><option value="Seductive">Seductive — соблазнительная</option><option value="Other">Other — свой вариант</option></select><input id="attitudeCustom" class="hidden" maxlength="50" placeholder="Enter custom Attitude" autocomplete="off">
<label for="photos">Replace photos (optional)</label><input id="photos" type="file" accept="image/*" multiple>
<div id="photoNote" class="note">Choose new photos only if you want to replace the existing ones.</div>
</div><div id="error" class="error"></div><button id="save" type="button">💾 Save Persona</button>
<script>
const tg=window.Telegram.WebApp;tg.ready();tg.expand();
const accessToken=new URLSearchParams(window.location.search).get('token')||'';
const personaInput=document.getElementById('persona'),nameInput=document.getElementById('name'),hairInput=document.getElementById('hair'),ageInput=document.getElementById('age'),attitudeInput=document.getElementById('attitude'),attitudeCustomInput=document.getElementById('attitudeCustom'),photosInput=document.getElementById('photos'),photoNote=document.getElementById('photoNote'),error=document.getElementById('error'),saveButton=document.getElementById('save');
const archiveButton=document.createElement('button');
archiveButton.type='button';archiveButton.className='hidden';archiveButton.style.position='static';saveButton.after(archiveButton);
function showArchiveAction(){
  const item=personas.find(p=>String(p.id)===personaInput.value);
  archiveButton.classList.toggle('hidden',!item||item.name.trim().toLowerCase()==='personal');
  archiveButton.textContent=item?.is_active?'📦 Archive Persona':'↩️ Restore Persona';
}
personaInput.addEventListener('change',showArchiveAction);
archiveButton.addEventListener('click',async()=>{
  const item=personas.find(p=>String(p.id)===personaInput.value);
  if(!item)return;
  const action=item.is_active?'Archive':'Restore';
  if(!window.confirm(action+' '+item.name+'? Existing Swaps will be kept.'))return;
  error.textContent='';
  archiveButton.disabled=saveButton.disabled=personaInput.disabled=true;
  try{
    const form=new FormData();
    form.append('init_data',tg.initData);form.append('access_token',accessToken);form.append('action',action.toLowerCase());
    await postForm(`/api/personas/${item.id}/archive`,form);
    await loadPersonas();
    personaInput.value=String(item.id);
    personaInput.dispatchEvent(new Event('change'));
  }catch(e){error.textContent=e.message}
  finally{archiveButton.disabled=saveButton.disabled=personaInput.disabled=false}
});
let personas=[];for(let age=18;age<=70;age++)ageInput.add(new Option(String(age),String(age)));
const presetAttitudes=new Set(['Sassy','Cuddly','Dominant','Ice','Fatal goth','Innocent','Seductive']);function toggleCustomAttitude(){attitudeCustomInput.classList.toggle('hidden',attitudeInput.value!=='Other')}
function showPersona(){const item=personas.find(p=>String(p.id)===personaInput.value);if(!item)return;nameInput.value=item.name;hairInput.value=item.hair_color||'';ageInput.value=item.age||'';if(item.attitude&&presetAttitudes.has(item.attitude)){attitudeInput.value=item.attitude;attitudeCustomInput.value=''}else if(item.attitude){attitudeInput.value='Other';attitudeCustomInput.value=item.attitude}else{attitudeInput.value='';attitudeCustomInput.value=''}toggleCustomAttitude();photoNote.textContent=`Existing photos: ${item.photo_count}. Choose new photos only to replace them.`;photosInput.value='';}
personaInput.addEventListener('change',showPersona);
attitudeInput.addEventListener('change',toggleCustomAttitude);
function postForm(url,form){return new Promise((resolve,reject)=>{const xhr=new XMLHttpRequest();xhr.open('POST',url);xhr.onload=()=>{let result={};try{result=JSON.parse(xhr.responseText||'{}')}catch(_){result={error:'Invalid server response'}}if(xhr.status>=200&&xhr.status<300)resolve(result);else reject(new Error(result.error||`Request failed (${xhr.status})`))};xhr.onerror=()=>reject(new Error('Connection failed. Please reopen the Mini App and try again.'));xhr.send(form)})}
async function loadPersonas(){try{const form=new FormData();form.append('init_data',tg.initData);form.append('access_token',accessToken);const result=await postForm('/api/personas/manage',form);personas=result.personas;personaInput.innerHTML='<option value="">Select Persona</option>';personas.forEach(item=>personaInput.add(new Option(item.is_active===false?'📦 Archived · '+item.name:item.name,String(item.id))))}catch(e){error.textContent=e.message}}
async function decodePhoto(file){if(window.createImageBitmap){try{return await createImageBitmap(file)}catch(_){}}return await new Promise((resolve,reject)=>{const url=URL.createObjectURL(file),image=new Image();image.onload=()=>{URL.revokeObjectURL(url);resolve(image)};image.onerror=()=>{URL.revokeObjectURL(url);reject(new Error('This photo format cannot be opened. Choose another photo.'))};image.src=url})}
async function compressPhoto(file){const image=await decodePhoto(file),width=image.width||image.naturalWidth,height=image.height||image.naturalHeight,scale=Math.min(1,1280/Math.max(width,height)),canvas=document.createElement('canvas');canvas.width=Math.round(width*scale);canvas.height=Math.round(height*scale);canvas.getContext('2d').drawImage(image,0,0,canvas.width,canvas.height);if(image.close)image.close();const blob=await new Promise(resolve=>canvas.toBlob(resolve,'image/jpeg',.82));if(!blob)throw new Error('Could not process a photo');return blob}
saveButton.addEventListener('click',async()=>{error.textContent='';const id=personaInput.value,name=nameInput.value.trim(),hair=hairInput.value,age=ageInput.value,attitude=attitudeInput.value==='Other'?attitudeCustomInput.value.trim():attitudeInput.value,files=[...photosInput.files];if(!id){error.textContent='Select a Persona.';return}if(files.length>2){error.textContent='Maximum two photos.';return}saveButton.disabled=true;saveButton.textContent='Saving…';try{const form=new FormData();form.append('init_data',tg.initData);form.append('access_token',accessToken);form.append('name',name);form.append('hair_color',hair);form.append('age',age);form.append('attitude',attitude);for(const file of files)form.append('photos',await compressPhoto(file),'persona.jpg');await postForm(`/api/personas/${id}`,form);saveButton.textContent='✅ Persona updated';setTimeout(()=>tg.close(),700)}catch(e){error.textContent=e.message;saveButton.disabled=false;saveButton.textContent='💾 Save Persona'}});
loadPersonas();
</script></body></html>""", 200, {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
    }


@app.route("/api/personas/manage", methods=["POST"])
def manage_personas_api():
    try:
        user_id, _ = verify_webapp_request(request.form)
        if not is_admin(user_id):
            return jsonify(error="Admin access required"), 403
        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                SELECT id, name, hair_color, age, attitude,
                       (CASE WHEN photo_1 IS NULL THEN 0 ELSE 1 END +
                        CASE WHEN photo_2 IS NULL THEN 0 ELSE 1 END) AS photo_count,
                       is_active
                FROM personas
                ORDER BY is_active DESC, LOWER(name), id
                """
            )
            personas = [
                {"id": row[0], "name": row[1], "hair_color": row[2], "age": row[3], "attitude": row[4], "photo_count": row[5], "is_active": row[6]}
                for row in cur.fetchall()
            ]
        finally:
            cur.close()
            conn.close()
        return jsonify(personas=personas)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        log("MANAGE PERSONAS API ERROR", repr(e))
        return jsonify(error="Could not load Personas"), 500


@app.route("/api/personas/<int:persona_id>/archive", methods=["POST"])
def archive_persona_api(persona_id):
    try:
        user_id, telegram_user = verify_webapp_request(request.form)
        if not is_admin(user_id):
            return jsonify(error="Admin access required"), 403
        action = request.form.get("action")
        if action not in ("archive", "restore"):
            return jsonify(error="Invalid archive action"), 400
        active = action == "restore"
        conn = get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT name, is_active FROM personas WHERE id=%s FOR UPDATE", (persona_id,))
                row = cur.fetchone()
                if row is None:
                    return jsonify(error="Persona not found"), 404
                if row[0].strip().casefold() == "personal":
                    return jsonify(error="The Personal option cannot be archived or restored"), 400
                if row[1] != active:
                    cur.execute("UPDATE personas SET is_active=%s, updated_at=NOW() WHERE id=%s", (active, persona_id))
                    add_audit(cur, user_id, telegram_user.get("username") or str(user_id),
                              "RESTORE_PERSONA" if active else "ARCHIVE_PERSONA", "persona", persona_id,
                              "active" if row[1] else "archived", "active" if active else "archived",
                              "Changed in Edit Persona")
            conn.commit()
        finally:
            conn.close()
        return jsonify(ok=True, is_active=active)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        log("PERSONA ARCHIVE API ERROR", type(e).__name__)
        return jsonify(error="Could not change Persona archive status"), 500



@app.route("/api/personas/<int:persona_id>", methods=["POST"])
def update_persona_api(persona_id):
    try:
        user_id, telegram_user = verify_webapp_request(request.form)
        if not is_admin(user_id):
            return jsonify(error="Admin access required"), 403
        submitted_name = " ".join((request.form.get("name") or "").split()).strip()
        submitted_hair = " ".join((request.form.get("hair_color") or "").split()).strip()
        submitted_attitude = " ".join((request.form.get("attitude") or "").split()).strip()
        submitted_age_text = (request.form.get("age") or "").strip()
        submitted_age = int(submitted_age_text) if submitted_age_text else None
        if submitted_name and not 2 <= len(submitted_name) <= 50:
            raise ValueError("Name must contain 2–50 characters")
        if submitted_hair and not 2 <= len(submitted_hair) <= 30:
            raise ValueError("Select a valid hair color")
        if submitted_age is not None and not 18 <= submitted_age <= 99:
            raise ValueError("Age must be between 18 and 99")
        if submitted_attitude and (
            submitted_attitude == "Other" or (
                submitted_attitude not in PERSONA_ATTITUDES
                and not 2 <= len(submitted_attitude) <= 50
            )
        ):
            raise ValueError("Select a valid Attitude")
        uploaded_files = [item for item in request.files.getlist("photos") if item.filename]
        if len(uploaded_files) > 2:
            raise ValueError("Maximum two photos")
        photos = []
        for uploaded in uploaded_files:
            photo = uploaded.read(3 * 1024 * 1024 + 1)
            if not photo or len(photo) > 3 * 1024 * 1024:
                raise ValueError("Each photo must be smaller than 3 MB")
            if photo.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif photo.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif photo.startswith(b"RIFF") and photo[8:12] == b"WEBP":
                mime = "image/webp"
            else:
                raise ValueError("Photos must be JPEG, PNG, or WebP")
            photos.append((photo, mime))

        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute("SELECT name, hair_color, age, attitude FROM personas WHERE id = %s FOR UPDATE", (persona_id,))
            existing = cur.fetchone()
            if not existing:
                conn.rollback()
                return jsonify(error="Persona not found"), 404
            old_name, old_hair, old_age, old_attitude = existing
            name = submitted_name or old_name
            hair_color = submitted_hair or old_hair
            age = submitted_age if submitted_age is not None else old_age
            attitude = submitted_attitude or old_attitude
            if photos:
                while len(photos) < 2:
                    photos.append((None, None))
                cur.execute(
                    """
                    UPDATE personas
                    SET name=%s, hair_color=%s, age=%s, attitude=%s,
                        photo_1=%s, photo_1_mime=%s, photo_2=%s, photo_2_mime=%s,
                        updated_at=NOW()
                    WHERE id=%s
                    """,
                    (name, hair_color, age, attitude, photos[0][0], photos[0][1], photos[1][0], photos[1][1], persona_id),
                )
            else:
                cur.execute(
                    "UPDATE personas SET name=%s, hair_color=%s, age=%s, attitude=%s, updated_at=NOW() WHERE id=%s",
                    (name, hair_color, age, attitude, persona_id),
                )
            if old_name.casefold() != name.casefold():
                cur.execute("UPDATE orders SET profile_name=%s WHERE LOWER(profile_name)=LOWER(%s)", (name, old_name))
            add_audit(
                cur, user_id,
                f"@{telegram_user.get('username')}" if telegram_user.get("username") else str(user_id),
                "EDIT_PERSONA", "persona", persona_id,
                f"name={old_name}; hair={old_hair}; age={old_age}; attitude={old_attitude}",
                f"name={name}; hair={hair_color}; age={age}; attitude={attitude}",
                f"photos_replaced={bool(photos)}",
            )
            conn.commit()
        except psycopg2.IntegrityError:
            conn.rollback()
            return jsonify(error="A Persona with this name already exists"), 409
        finally:
            cur.close()
            conn.close()
        try:
            bot.send_message(user_id, f"✅ Persona {old_name} updated to {name}.")
        except Exception as e:
            log("PERSONA UPDATED CONFIRMATION ERROR", user_id, repr(e))
        return jsonify(ok=True, persona_id=persona_id, name=name)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        log("UPDATE PERSONA API ERROR", repr(e))
        return jsonify(error="Could not update Persona"), 500


@app.route("/api/personas", methods=["POST"])
def create_persona_api():
    try:
        user_id, telegram_user = verify_webapp_request(request.form)
        name = " ".join((request.form.get("name") or "").split()).strip()
        hair_color = " ".join((request.form.get("hair_color") or "").split()).strip()
        attitude = " ".join((request.form.get("attitude") or "").split()).strip()
        age = int(request.form.get("age", "0"))
        if len(name) < 2 or len(name) > 50:
            raise ValueError("Name must contain 2–50 characters")
        if len(hair_color) < 2 or len(hair_color) > 30:
            raise ValueError("Select a valid hair color")
        if age < 18 or age > 99:
            raise ValueError("Age must be between 18 and 99")
        if attitude == "Other" or (
            attitude not in PERSONA_ATTITUDES and not 2 <= len(attitude) <= 50
        ):
            raise ValueError("Select a valid Attitude")
        uploaded_files = [item for item in request.files.getlist("photos") if item.filename]
        if len(uploaded_files) not in (1, 2):
            raise ValueError("Choose one or two photos")
        photos = []
        for uploaded in uploaded_files:
            photo = uploaded.read(3 * 1024 * 1024 + 1)
            if not photo or len(photo) > 3 * 1024 * 1024:
                raise ValueError("Each photo must be smaller than 3 MB")
            if photo.startswith(b"\xff\xd8\xff"):
                mime = "image/jpeg"
            elif photo.startswith(b"\x89PNG\r\n\x1a\n"):
                mime = "image/png"
            elif photo.startswith(b"RIFF") and photo[8:12] == b"WEBP":
                mime = "image/webp"
            else:
                raise ValueError("Photos must be JPEG, PNG, or WebP")
            photos.append((photo, mime))
        while len(photos) < 2:
            photos.append((None, None))

        conn = get_conn()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                INSERT INTO personas (
                    name, hair_color, age, attitude,
                    photo_1, photo_1_mime, photo_2, photo_2_mime,
                    created_by_telegram_id
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    name, hair_color, age, attitude,
                    photos[0][0], photos[0][1], photos[1][0], photos[1][1],
                    user_id,
                ),
            )
            persona_id = cur.fetchone()[0]
            add_audit(
                cur, user_id,
                f"@{telegram_user.get('username')}" if telegram_user.get("username") else str(user_id),
                "CREATE_PERSONA", "persona", persona_id, None, name,
                f"hair_color={hair_color}; age={age}; attitude={attitude}; photos={len(uploaded_files)}",
            )
            conn.commit()
        except psycopg2.IntegrityError:
            conn.rollback()
            return jsonify(error="A Persona with this name already exists"), 409
        finally:
            cur.close()
            conn.close()

        try:
            bot.send_message(user_id, f"✅ Persona {name} created and added to Swap.")
        except Exception as e:
            log("PERSONA CREATED CONFIRMATION ERROR", user_id, repr(e))
        return jsonify(ok=True, persona_id=persona_id, name=name)
    except ValueError as e:
        return jsonify(error=str(e)), 400
    except Exception as e:
        log("CREATE PERSONA API ERROR", repr(e))
        return jsonify(error="Could not create Persona"), 500


@app.route("/mate-profile", methods=["GET"])
def launch_mate_profile():
    return mate_profile_page(None, None)


@app.route("/mate-profile/<group>/<int:order_id>", methods=["GET", "POST"])
def mate_profile_page(group, order_id):
    headers = {"Cache-Control": "private, no-store", "Referrer-Policy": "no-referrer",
               "X-Content-Type-Options": "nosniff"}
    if request.method == "GET":
        from pathlib import Path
        return Path(__file__).with_name("mate_profile.html").read_text(encoding="utf-8"), 200, headers
    try:
        actor, user = verify_telegram_webapp_user(request.form.get("init_data"), 900)
        before = int(request.form.get("before", 0))
        if not re.fullmatch(r"-100[0-9]{1,15}", group) or not 0 <= before <= 2147483647:
            raise ValueError()
        order = request_mate(int(group), order_id)
        if order and order[5]:
            if current_mate_member(int(group), actor):
                action = request.form.get("action", "read")
                note = None
                if action == "add":
                    if actor != order[3]:
                        return jsonify(ok=False), 403, headers
                    text = request.form.get("text", "").strip()
                    nonce = request.form.get("nonce", "")
                    if before or not 1 <= len(text) <= 2000 or "\x00" in text or not re.fullmatch("[a-f0-9]{32}", nonce):
                        return jsonify(ok=False), 400, headers
                    name = "@" + user["username"] if user.get("username") else user.get("first_name", "Сваппер")
                    note = dict(text=text, nonce=nonce, name=name)
                elif action != "read":
                    return jsonify(ok=False), 400, headers
                profile = group_profile(order, actor, before, note)
                if profile and request_mate(int(group), order_id) == order:
                    return jsonify(profile), 200, headers
    except Exception as exc:
        log("PRIVATE PROFILE CHECK", type(exc).__name__)
    return jsonify(ok=False), 403, headers


@app.route("/voicedate/home", methods=["POST"])
def swap_home():
    from voicedate import signing_key

    key = signing_key()
    if IS_STAGING or not key or not request.content_length or request.content_length > 256:
        return jsonify(ok=False), 403
    raw = request.get_data()
    proof = hmac.new(key, b"home:" + raw, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(proof, request.headers.get("X-Swap-Proof", "")):
        return jsonify(ok=False), 403
    payload = json.loads(raw)
    actor = int(payload["actor"])
    if actor <= 0 or abs(time.time() - int(payload["ts"])) > 30:
        return jsonify(ok=False), 403
    conn = get_conn()
    try:
        cur = conn.cursor()
        cur.execute("""SELECT id, order_status, tg_group_id, profile_name,
                              TO_CHAR(meeting_at AT TIME ZONE 'Asia/Jerusalem', 'DD.MM.YYYY HH24:MI'),
                              RIGHT(time_to, 5), incall_outcall
                       FROM orders
                       WHERE master_telegram_id=%s AND order_status IN ('ASSIGNED','IN_CHAT','DISPUTE')
                         AND voice_source IS NOT NULL AND voice_source <> ''
                       ORDER BY id DESC""", (actor,))
        orders = []
        for ident, state, group, persona, start, end, kind in cur.fetchall():
            gid = str(group).removeprefix("-100")
            url = f"https://t.me/c/{gid}/1" if gid.isdecimal() and state != "ASSIGNED" else None
            orders.append(dict(
                id=ident, state=state, url=url, persona=persona,
                start=start, end=end if re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", end or "") else None,
                format=kind if kind in ("Incall", "Outcall") else None,
            ))
        result = {"orders": orders}
        view = payload.get("view")
        if view in ("history", "stats"):
            period = payload.get("period")
            page = payload.get("page", 0)
            if period not in ("today", "7d", "30d", "cycle", "all") or not isinstance(page, int) or not 0 <= page <= 100000:
                return jsonify(ok=False), 400
            condition = "TRUE" if period == "all" else period_condition(period)[0]
            scope = f"""FROM orders o WHERE o.master_telegram_id=%s
                        AND o.voice_source IS NOT NULL AND o.voice_source <> '' AND {condition}"""
            report = dict(view=view, period=period, page=page)
            if view == "stats":
                cur.execute(f"""SELECT profile_name, COUNT(*),
                                COUNT(*) FILTER (WHERE payment_status='GIFT'),
                                COALESCE(SUM(paid_amount) FILTER (WHERE payment_status='GIFT'),0),
                                COUNT(*) FILTER (WHERE payment_status='DISPUTE' OR order_status='DISPUTE')
                                {scope} GROUP BY profile_name ORDER BY 2 DESC, 1""", (actor,))
                groups = cur.fetchall()
                report.update(accepted=sum(r[1] for r in groups), value=sum(r[2] for r in groups),
                              revenue=format_money(sum(r[3] for r in groups)), disputes=sum(r[4] for r in groups),
                              personas=[dict(name=n, accepted=a, value=v, revenue=format_money(lp))
                                        for n, a, v, lp, _ in groups[:10]])
            else:
                cur.execute(f"""SELECT id, profile_name, order_status, payment_status,
                                CASE WHEN payment_status='GIFT' THEN paid_amount END,
                                TO_CHAR(created_at AT TIME ZONE 'Asia/Jerusalem','DD.MM.YYYY HH24:MI'),
                                TO_CHAR(meeting_at AT TIME ZONE 'Asia/Jerusalem','DD.MM.YYYY HH24:MI'),
                                RIGHT(time_to,5), incall_outcall, COUNT(*) OVER()
                                {scope} ORDER BY created_at DESC, id DESC LIMIT 20 OFFSET %s""", (actor, page*20))
                rows = cur.fetchall()
                report.update(total=rows[0][-1] if rows else 0, rows=[
                    dict(id=i, persona=n, state=s, payment=pay, amount=format_money(lp) if lp is not None else None,
                         created=created, start=start, end=end if re.fullmatch(r"[0-2][0-9]:[0-5][0-9]", end or "") else None,
                         format=kind if kind in ("Incall", "Outcall") else None)
                    for i, n, s, pay, lp, created, start, end, kind, _ in rows])
            result["report"] = report
        cur.close()
    finally:
        conn.close()
    return jsonify(**result), 200, {"Cache-Control": "private, no-store"}


@app.route("/voicedate/mate", methods=["POST"])
def voicedate_mate():
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    if IS_STAGING:
        return jsonify(ok=False), 404, headers
    payload = redeem_mate(request.headers.get("X-Swap-Code", ""))
    if not payload:
        return jsonify(ok=False), 410, headers
    return jsonify(payload), 200, headers


@app.route("/create-date", methods=["GET"])
def create_date_page():
    html = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>Swap</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root { color-scheme: light dark; }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 12px 12px calc(14px + env(safe-area-inset-bottom));
      width: 100%; min-height: 100dvh; overflow-x: hidden;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      color: var(--tg-theme-text-color, #111);
      background: var(--tg-theme-bg-color, #fff);
    }
    h1 { margin: 0 0 3px; font-size: 22px; }
    .subtitle { margin: 0 0 10px; font-size: 14px; color: var(--tg-theme-hint-color, #777); }
    .card {
      width: 100%; padding: 12px; border-radius: 16px;
      background: var(--tg-theme-secondary-bg-color, #f3f3f3);
    }
    label.field { display: block; min-width: 0; margin: 10px 0 5px; font-size: 14px; font-weight: 700; }
    label.field:first-child { margin-top: 0; }
    input, select {
      display: block; width: 100%; min-width: 0; max-width: 100%; min-height: 44px; padding: 8px 10px;
      border: 1px solid color-mix(in srgb, var(--tg-theme-hint-color, #888) 55%, transparent);
      border-radius: 12px; font: inherit; font-size: 16px;
      color: var(--tg-theme-text-color, #111);
      background: var(--tg-theme-bg-color, #fff);
    }
    .format { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 7px; }
    .format input { position: absolute; opacity: 0; pointer-events: none; }
    .format span {
      display: block; padding: 10px 6px; border-radius: 12px; text-align: center;
      font-weight: 700; border: 1px solid var(--tg-theme-hint-color, #aaa);
    }
    .format input:checked + span {
      color: var(--tg-theme-button-text-color, #fff);
      background: var(--tg-theme-button-color, #2481cc);
      border-color: var(--tg-theme-button-color, #2481cc);
    }
    .times { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); gap: 7px; }
    .times label { min-width: 0; margin-top: 10px; }
    .times input { min-width: 0; padding-left: 7px; padding-right: 4px; }
    input[type="time"] { color-scheme: inherit; }
    input[type="time"]::-webkit-date-and-time-value { color: var(--tg-theme-text-color, #111); }
    .note { margin-top: 5px; color: var(--tg-theme-hint-color, #777); font-size: 11px; }
    .error { min-height: 18px; margin: 7px 2px 0; color: #d63333; font-size: 13px; font-weight: 650; }
    button {
      position: sticky; bottom: max(6px, env(safe-area-inset-bottom)); z-index: 5;
      width: 100%; min-height: 48px; margin-top: 4px; border: 0; border-radius: 14px;
      font: inherit; font-size: 17px; font-weight: 800;
      color: var(--tg-theme-button-text-color, #fff);
      background: var(--tg-theme-button-color, #2481cc);
    }
    button:disabled { opacity: .55; }
    @media (max-width: 360px) {
      body { padding-left: 8px; padding-right: 8px; }
      .card { padding: 10px; }
      .times { grid-template-columns: 1fr; gap: 0; }
      .times label + label { margin-top: 7px; }
    }
    @media (max-height: 650px) {
      h1 { font-size: 19px; }
      .subtitle { display: none; }
      body { padding-top: 7px; }
      .card { padding-top: 9px; padding-bottom: 9px; }
      label.field { margin-top: 7px; }
      input, select { min-height: 40px; }
      .format span { padding-top: 8px; padding-bottom: 8px; }
    }
    body{--page:#f7f5fb;--panel:#fff;--ink:#242033;--dim:#69647e;--edge:#e5dff0;--accent:#6942cd;color-scheme:light;background:var(--page);color:var(--ink);max-width:660px;margin:auto;padding:16px 16px calc(24px + env(safe-area-inset-bottom))}
    body.dark{--page:#14131b;--panel:#211f2d;--ink:#f4f2fa;--dim:#b4afc6;--edge:#383547;--accent:#b7a0ff;color-scheme:dark}
    header{isolation:isolate;position:relative;overflow:hidden;padding:19px 21px;border-radius:24px;color:white;background:radial-gradient(ellipse at 92% 4%,#a484ff,transparent 67%),linear-gradient(128deg,#5534c4,#7547ed 62%,#472ba7);box-shadow:0 8px 20px #5229b81b}
    header small{font-size:12px;font-weight:670;letter-spacing:.05em}
    header h1{font-size:26px;letter-spacing:-1px;margin:5px 0 0}
    header .ribbon{position:absolute;width:74%;height:125%;bottom:-26%;right:-10%;fill:none;stroke:#f0dcff77;stroke-width:.65;z-index:-1;mask-image:linear-gradient(to right,transparent,#000 45%)}
    .card{border:1px solid var(--edge);margin-top:13px;border-radius:21px;background:var(--panel);padding:16px}
    .card h2{font-size:17px;margin:0 0 12px;letter-spacing:-.4px}
    .card h2 span{font-size:13px;color:var(--accent);margin-right:9px}
    input,select{color:var(--ink);background:var(--page);border:1px solid var(--edge);font-weight:480}
    input:focus,select:focus,.format input:focus-visible+span{outline:2px solid var(--accent);outline-offset:1px}
    input[type="time"]::-webkit-date-and-time-value{color:var(--ink)}
    .note{color:var(--dim);font-size:12px;line-height:1.45}
    .format{margin-bottom:14px}
    .format span{border-color:var(--edge);border-radius:14px;font-size:14px}
    .format input:checked+span,button{background:#7045df;color:white;border-color:transparent}
    button{font-size:16px;box-shadow:0 5px 20px #39267c24;position:static;margin:0;border-radius:16px}
    .error:empty{min-height:8px}
    .dark .error{color:#ff93a5}
    @media(min-width:360px){.card:first-of-type{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:8px 10px}.card:first-of-type>*{grid-column:1/-1}.card:first-of-type h2,.card:first-of-type label.field{margin:0}.card:first-of-type #price,.card:first-of-type label[for=price]{grid-column:1}.card:first-of-type #persona,.card:first-of-type label[for=persona]{grid-column:2}.card:first-of-type label[for=persona]{grid-row:4}.card:first-of-type #persona{grid-row:5}}
  </style>
</head>
<body>
  <header><small>Swapdatebot</small><h1>New Swap request</h1></header>
  <div class="card">
    <h2><span>01</span>Request details</h2>
    <label class="field" for="contact">Mate</label>
    <input id="contact" type="text" maxlength="200" placeholder="Phone, @username or Mate" autocomplete="off">

    <label class="field" for="price">Value (LP)</label>
    <input id="price" type="number" min="0.01" step="0.01" inputmode="decimal" placeholder="288">

    <label class="field" for="persona">Persona</label>
    <select id="persona"><option value="">Select Persona</option></select>
    <div class="note" id="personaMatch" role="status" hidden></div>
  </div>
  <div class="card">
    <h2><span>02</span>Format &amp; time</h2>
    <div class="format">
      <label><input type="radio" name="format" value="Incall" checked><span>Incall</span></label>
      <label><input type="radio" name="format" value="Outcall"><span>Outcall</span></label>
    </div>

    <div id="addressField" hidden>
      <label class="field" for="address">Address</label>
      <input id="address" type="text" maxlength="300" placeholder="Enter the Outcall address" autocomplete="street-address">
    </div>

    <div class="times">
      <label class="field" for="start">Start time
        <input id="start" type="time" step="300">
      </label>
      <label class="field" for="end">End time
        <input id="end" type="time" step="300">
      </label>
    </div>
    <div class="note">Start: at least +5 min · Duration: at least 30 min</div>

  </div>
  <div id="error" class="error"></div>
  <button id="create" type="button">Create Swap request →</button>

  <script>
    const tg = window.Telegram.WebApp;
    tg.ready();
    tg.expand();

    const wave='<svg class="ribbon" viewBox="0 0 340 160" preserveAspectRatio="none" aria-hidden="true">'+Array.from({length:32},(_,i)=>'<path d="M-10 '+(84+i*2)+' C110 '+(260-i*6)+' 135 '+(-130+i*9)+' 218 '+(60+i*2)+' S328 '+(16+i*3)+' 355 '+(8+i*3)+'"/>').join('')+'</svg>';
    document.querySelector('header').insertAdjacentHTML('afterbegin',wave);
    const personas = __PERSONA_OPTIONS__;
    const contactInput = document.getElementById('contact');
    function closestPersona(source, choices) {
      if (!source || !choices.length) return '';
      if (choices.includes(source)) return source;
      const letters = 'a b v g d e zh z i y k l m n o p r s t u f kh ts ch sh shch - y - e yu ya'.split(' ');
      const normalize = name => name.toLowerCase().replace(/ё/g,'е').replace(/[а-я]/g,
        c => letters[c.charCodeAt(0)-1072].replace('-', '')).normalize('NFKD')
        .replace(/\\p{M}/gu,'').replace(/[^\\p{L}\\p{N}]+/gu,' ').trim();
      const target = normalize(source);
      if (!target) return '';
      function similarity(a, b) {
        let row = Array.from({length:b.length+1}, (_,i)=>i);
        for (let i=0; i<a.length; i++) {
          const next = [i+1];
          for (let j=0; j<b.length; j++)
            next.push(Math.min(row[j+1]+1, next[j]+1, row[j]+Number(a[i]!==b[j])));
          row = next;
        }
        return 1 - row[b.length]/Math.max(a.length,b.length);
      }
      let best = '', high = -1;
      for (const choice of choices) {
        const name = normalize(choice);
        if (!name) continue;
        if (name === target) return choice;
        const full = similarity(target.replaceAll(' ',''),name.replaceAll(' ',''));
        const shared = target.split(' ').some(word => word.length >= 3 && name.split(' ').includes(word));
        const firstMatches = target.split(' ')[0] === name.split(' ')[0];
        const score = shared ? Math.max(full, (firstMatches ? .81 : .68) + .18*full) : full;
        if (score > high) { high = score; best = choice; }
      }
      return best;
    }
    let voiceSource = "";
    async function prefillMate() {
      const code = new URLSearchParams(location.search).get('vd');
      if (!code) return;
      history.replaceState(null, '', location.pathname + location.hash);
      contactInput.readOnly = true;
      createButton.disabled = true;
      contactInput.placeholder = 'Загрузка Mate…';
      try {
        const result = await fetch('/voicedate/mate', {
          method: 'POST', headers: {'X-Swap-Code': code}, cache: 'no-store',
          signal: AbortSignal.timeout(12000)
        });
        if (!result.ok) throw Error();
        const data = await result.json();
        if (!data.mate) throw Error();
        contactInput.value = data.mate;
        voiceSource = data.source || "";
        contactInput.addEventListener("input", () => { voiceSource = ""; }, {once:true});
        if (data.persona && !personaInput.value) {
          const selected = closestPersona(data.persona, personas);
          personaInput.value = selected;
          if (selected !== data.persona) {
            const note = document.getElementById('personaMatch');
            note.textContent = selected
              ? 'В чате «' + data.persona + '». Выбрана похожая персона «' + selected + '». Проверьте перед отправкой.'
              : 'В чате «' + data.persona + '». Выберите персону вручную.';
            note.hidden = false;
            personaInput.addEventListener('change', () => { note.hidden = true; }, {once:true});
          }
        }
      } catch {
        error.textContent = 'Не удалось заполнить Mate. Вернитесь в Voice и нажмите Swap ещё раз или введите контакт вручную.';
      } finally {
        contactInput.placeholder = 'Phone, @username or Mate';
        contactInput.readOnly = false;
        createButton.disabled = false;
      }
    }
    const priceInput = document.getElementById('price');
    const addressField = document.getElementById('addressField');
    const addressInput = document.getElementById('address');
    const startInput = document.getElementById('start');
    const endInput = document.getElementById('end');
    const personaInput = document.getElementById('persona');
    const error = document.getElementById('error');
    const createButton = document.getElementById('create');
    function syncColorScheme() {
      const scheme = tg.colorScheme === 'dark' ? 'dark' : 'light';
      document.body.classList.toggle('dark',scheme==='dark');
      document.documentElement.style.colorScheme = scheme;
      startInput.style.colorScheme = scheme;
      endInput.style.colorScheme = scheme;
    }
    syncColorScheme();
    tg.onEvent('themeChanged', syncColorScheme);
    personas.forEach(name => personaInput.add(new Option(name, name)));
    function syncFormat() {
      const isOutcall = document.querySelector('input[name="format"]:checked')?.value === 'Outcall';
      addressField.hidden = !isOutcall;
      addressInput.required = isOutcall;
      if (!isOutcall) addressInput.value = '';
    }
    document.querySelectorAll('input[name="format"]').forEach(input => input.addEventListener('change', syncFormat));
    syncFormat();

    function roundUpFiveMinutes(date) {
      const result = new Date(date.getTime());
      result.setSeconds(0, 0);
      result.setMinutes(Math.ceil(result.getMinutes() / 5) * 5);
      if (result < date) result.setMinutes(result.getMinutes() + 5);
      return result;
    }
    function timeValue(date) {
      return String(date.getHours()).padStart(2, '0') + ':' +
             String(date.getMinutes()).padStart(2, '0');
    }
    function wallValue(date) {
      return `${date.getFullYear()}-${String(date.getMonth()+1).padStart(2,'0')}-${String(date.getDate()).padStart(2,'0')}T${timeValue(date)}`;
    }
    function dateFromTime(value, reference) {
      const parts = value.split(':').map(Number);
      const result = new Date(reference.getTime());
      result.setHours(parts[0], parts[1], 0, 0);
      return result;
    }
    function selectedStart() {
      const now = new Date();
      let start = dateFromTime(startInput.value, now);
      if (start.getTime() < now.getTime() + 4 * 60000) start.setDate(start.getDate() + 1);
      return start;
    }
    function selectedEnd(start) {
      let end = dateFromTime(endInput.value, start);
      if (end <= start) end.setDate(end.getDate() + 1);
      return end;
    }
    function initializeTime() {
      const start = roundUpFiveMinutes(new Date(Date.now() + 5 * 60000));
      startInput.value = timeValue(start);
      endInput.value = timeValue(new Date(start.getTime() + 60 * 60000));
    }
    startInput.addEventListener('change', () => {
      if (!startInput.value) return;
      endInput.value = timeValue(new Date(selectedStart().getTime() + 30 * 60000));
    });
    createButton.addEventListener('click', () => {
      error.textContent = '';
      const contact = contactInput.value.trim();
      const price = priceInput.value.trim();
      const format = document.querySelector('input[name="format"]:checked')?.value;
      const address = addressInput.value.trim();
      const persona = personaInput.value;
      if (contact.length < 3) { error.textContent = 'Enter the Mate.'; return; }
      if (!price || Number(price) <= 0) { error.textContent = 'Enter a positive Value amount.'; return; }
      if (format === 'Outcall' && address.length < 3) { error.textContent = 'Enter the Outcall address.'; addressInput.focus(); return; }
      if (!startInput.value || !endInput.value) { error.textContent = 'Choose Start and End time.'; return; }
      if (!persona) { error.textContent = 'Select a Persona.'; return; }
      const start = selectedStart();
      const end = selectedEnd(start);
      if (start.getTime() < Date.now() + 4 * 60000) {
        error.textContent = 'Start must be at least 5 minutes from now.';
        initializeTime();
        return;
      }
      if (end.getTime() < start.getTime() + 30 * 60000) {
        error.textContent = 'Duration must be at least 30 minutes.';
        return;
      }
      createButton.disabled = true;
      tg.sendData(JSON.stringify({
        type: 'create_date', contact, price, format, address, persona, voice_source: voiceSource,
        start_wall: wallValue(start), end_wall: wallValue(end),
        start_ts: Math.floor(start.getTime() / 1000),
        end_ts: Math.floor(end.getTime() / 1000)
      }));
      setTimeout(() => tg.close(), 180);
    });
    initializeTime();
    prefillMate();
  </script>
</body>
</html>"""
    return html.replace(
        "__PERSONA_OPTIONS__",
        json.dumps(load_active_persona_names(), ensure_ascii=False).replace("<", "\\u003c"),
    ), 200, {
        "Referrer-Policy": "no-referrer",
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store",
    }


@app.route("/time-picker", methods=["GET"])
def time_picker_page():
    return """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <title>Time roulette</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root { color-scheme: light; }
    * { box-sizing: border-box; }
    body {
      margin: 0; padding: 24px 18px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      color: var(--tg-theme-text-color, #111);
      background: var(--tg-theme-bg-color, #fff);
    }
    h1 { margin: 0 0 8px; font-size: 23px; }
    p { margin: 0 0 22px; color: var(--tg-theme-hint-color, #777); line-height: 1.4; }
    label { display: block; margin: 18px 0 7px; font-weight: 700; }
    input {
      width: 100%; min-height: 54px; padding: 12px;
      border: 1px solid var(--tg-theme-hint-color, #aaa); border-radius: 14px;
      font: inherit; font-size: 18px;
      color: var(--tg-theme-text-color, #111);
      background: var(--tg-theme-secondary-bg-color, #f3f3f3);
    }
    input[type="time"] { color-scheme: inherit; }
    input[type="time"]::-webkit-date-and-time-value { color: var(--tg-theme-text-color, #111); }
    .note { margin-top: 10px; font-size: 13px; }
    .error { min-height: 22px; margin-top: 14px; color: #d63333; font-weight: 600; }
    button {
      width: 100%; min-height: 54px; margin-top: 8px; border: 0; border-radius: 14px;
      font: inherit; font-size: 18px; font-weight: 750;
      color: var(--tg-theme-button-text-color, #fff);
      background: var(--tg-theme-button-color, #2481cc);
    }
  </style>
</head>
<body>
  <h1>🎡 Choose time</h1>
  <p>Tap a field to open the time roulette.</p>
  <label for="start">Start</label>
  <input id="start" type="time" step="300">
  <div class="note">Earliest start: 5 minutes from now</div>
  <label for="end">End</label>
  <input id="end" type="time" step="300">
  <div class="note">Minimum duration: 30 minutes</div>
  <div id="error" class="error"></div>
  <button id="confirm" type="button">✅ Confirm time</button>
  <script>
    const tg = window.Telegram.WebApp;
    tg.ready();
    tg.expand();
    const startInput = document.getElementById('start');
    const endInput = document.getElementById('end');
    const error = document.getElementById('error');
    function syncColorScheme() {
      const scheme = tg.colorScheme === 'dark' ? 'dark' : 'light';
      document.documentElement.style.colorScheme = scheme;
      startInput.style.colorScheme = scheme;
      endInput.style.colorScheme = scheme;
    }
    syncColorScheme();
    tg.onEvent('themeChanged', syncColorScheme);

    function roundUpFiveMinutes(date) {
      const result = new Date(date.getTime());
      result.setSeconds(0, 0);
      result.setMinutes(Math.ceil(result.getMinutes() / 5) * 5);
      if (result < date) result.setMinutes(result.getMinutes() + 5);
      return result;
    }
    function timeValue(date) {
      return String(date.getHours()).padStart(2, '0') + ':' +
             String(date.getMinutes()).padStart(2, '0');
    }
    function wallValue(date) {
      return `${date.getFullYear()}-${String(date.getMonth()+1).padStart(2,'0')}-${String(date.getDate()).padStart(2,'0')}T${timeValue(date)}`;
    }
    function dateFromTime(value, reference) {
      const parts = value.split(':').map(Number);
      const result = new Date(reference.getTime());
      result.setHours(parts[0], parts[1], 0, 0);
      return result;
    }
    function selectedStart() {
      const now = new Date();
      let start = dateFromTime(startInput.value, now);
      if (start.getTime() < now.getTime() + 4 * 60000) {
        start.setDate(start.getDate() + 1);
      }
      return start;
    }
    function selectedEnd(start) {
      let end = dateFromTime(endInput.value, start);
      if (end <= start) end.setDate(end.getDate() + 1);
      return end;
    }
    function initialize() {
      const minimumStart = roundUpFiveMinutes(new Date(Date.now() + 5 * 60000));
      const defaultEnd = new Date(minimumStart.getTime() + 60 * 60000);
      startInput.value = timeValue(minimumStart);
      endInput.value = timeValue(defaultEnd);
    }
    startInput.addEventListener('change', () => {
      const start = selectedStart();
      if (Number.isNaN(start.getTime())) return;
      const minimumEnd = new Date(start.getTime() + 30 * 60000);
      endInput.value = timeValue(minimumEnd);
    });
    document.getElementById('confirm').addEventListener('click', () => {
      error.textContent = '';
      if (!startInput.value || !endInput.value) {
        error.textContent = 'Choose both start and end time.';
        return;
      }
      const start = selectedStart();
      const end = selectedEnd(start);
      const now = new Date();
      if (Number.isNaN(start.getTime()) || Number.isNaN(end.getTime())) {
        error.textContent = 'Choose both start and end time.';
        return;
      }
      if (start.getTime() < now.getTime() + 4 * 60000) {
        error.textContent = 'Start must be at least 5 minutes from now.';
        initialize();
        return;
      }
      if (end.getTime() < start.getTime() + 30 * 60000) {
        error.textContent = 'End must be at least 30 minutes after start.';
        return;
      }
      tg.sendData(JSON.stringify({
        type: 'date_time',
        start_wall: wallValue(start),
        end_wall: wallValue(end),
        start_ts: Math.floor(start.getTime() / 1000),
        end_ts: Math.floor(end.getTime() / 1000)
      }));
      setTimeout(() => tg.close(), 150);
    });
    initialize();
  </script>
</body>
</html>""", 200, {"Content-Type": "text/html; charset=utf-8"}


@app.route("/", methods=["GET"])
def index():
    return "Bot is running", 200


@app.route(f"/webhook/{WEBHOOK_PATH_SECRET}", methods=["POST"])
def webhook():
    if WEBHOOK_HEADER_SECRET:
        supplied_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not hmac.compare_digest(supplied_secret.encode("utf-8"), WEBHOOK_HEADER_SECRET.encode("utf-8")):
            return "Forbidden", 403
    try:
        json_str = request.get_data().decode("utf-8")
        update = telebot.types.Update.de_json(json_str)
        bot.process_new_updates([update])
    except Exception as e:
        log("WEBHOOK ERROR", type(e).__name__)
    return "OK", 200


def setup_webhook(max_attempts=12, retry_delay=10):
    for attempt in range(1, max_attempts + 1):
        try:
            options = {"secret_token": WEBHOOK_HEADER_SECRET} if WEBHOOK_HEADER_SECRET else {}
            if not bot.set_webhook(url=WEBHOOK_URL, **options):
                raise RuntimeError("Telegram rejected webhook registration")
            log("WEBHOOK SET", f"attempt {attempt}")
            notify_admin("✅ Swapbot restarted and webhook is set")
            return
        except Exception as e:
            log(
                "SET WEBHOOK ERROR",
                f"attempt {attempt}/{max_attempts}",
                type(e).__name__,
            )
            if attempt < max_attempts:
                time.sleep(retry_delay)

    notify_admin("❌ Could not set webhook after repeated attempts")


def send_missing_circle_target_reminders():
    cycle_start, cycle_end = date_creator_cycle_bounds()
    conn = get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE masters
                SET last_circle_target_reminder_at = NOW()
                WHERE telegram_id IN (
                    SELECT m.telegram_id FROM masters m
                    WHERE m.is_active = TRUE
                      AND (
                          m.last_circle_target_reminder_at IS NULL
                          OR m.last_circle_target_reminder_at < %s
                          OR m.last_circle_target_reminder_at <= NOW() - INTERVAL '24 hours'
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM cycle_personal_targets t
                          WHERE t.telegram_id = m.telegram_id
                            AND t.target_cycle_start = %s
                            AND t.target_cycle_end = %s
                            AND t.target_amount > 0
                      )
                    FOR UPDATE OF m SKIP LOCKED
                )
                RETURNING telegram_id
                """,
                (cycle_start, cycle_start, cycle_end),
            )
            recipients = cur.fetchall()
        conn.commit()
    finally:
        conn.close()
    for (telegram_id,) in recipients:
        try:
            bot.send_message(
                telegram_id,
                f"🎯 Your target for the {cycle_start:%d %b} → {cycle_end:%d %b} Circle "
                "is still missing. Open 💼 My Wallet → Add Target and set your goal in LP.",
            )
        except Exception as error:
            log("CIRCLE TARGET REMINDER SEND ERROR", telegram_id, type(error).__name__)



def send_low_balance_reminders():
    while True:
        conn = None
        cur = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE masters
                SET last_low_balance_reminder_at = NULL
                WHERE balance >= %s
                  AND last_low_balance_reminder_at IS NOT NULL
                """,
                (LOW_BALANCE_THRESHOLD,),
            )
            cur.execute(
                """
                UPDATE masters
                SET last_low_balance_reminder_at = NOW()
                WHERE telegram_id IN (
                    SELECT telegram_id
                    FROM masters
                    WHERE is_active = TRUE
                      AND balance < %s
                      AND (
                          last_low_balance_reminder_at IS NULL
                          OR last_low_balance_reminder_at <= NOW() - (%s * INTERVAL '1 hour')
                      )
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING telegram_id, balance
                """,
                (LOW_BALANCE_THRESHOLD, LOW_BALANCE_REMINDER_INTERVAL_HOURS),
            )
            swappers = cur.fetchall()
            conn.commit()

            for telegram_id, balance in swappers:
                try:
                    bot.send_message(
                        telegram_id,
                        f"""🚨 Hey, Swapper! Your wallet has started a diet 🥲

💼 Balance: {format_money(balance)} LP
🎯 Minimum comfortable balance: {format_money(LOW_BALANCE_THRESHOLD)} LP

Time to feed the wallet before it starts asking other wallets for snacks 🍔💸
Please contact an admin to top up your balance.""",
                    )
                    log("LOW BALANCE REMINDER SENT", telegram_id, format_money(balance))
                except Exception as e:
                    log("LOW BALANCE REMINDER SEND ERROR", telegram_id, repr(e))
        except Exception as e:
            if conn is not None:
                conn.rollback()
            log("LOW BALANCE REMINDER LOOP ERROR", repr(e))
        finally:
            if cur is not None:
                cur.close()
            if conn is not None:
                conn.close()

        try:
            send_missing_circle_target_reminders()
        except Exception as error:
            log("CIRCLE TARGET REMINDER LOOP ERROR", type(error).__name__)
        time.sleep(LOW_BALANCE_CHECK_INTERVAL_SECONDS)


def send_unresolved_lead_reminders():
    while True:
        conn = None
        cur = None
        try:
            conn = get_conn()
            cur = conn.cursor()
            cur.execute(
                """
                UPDATE orders
                SET lead_followup_reminded_at = NOW()
                WHERE id IN (
                    SELECT id
                    FROM orders
                    WHERE master_telegram_id IS NOT NULL
                      AND lead_followup_reminded_at IS NULL
                      AND created_at >= (
                          SELECT setting_value::TIMESTAMPTZ
                          FROM app_settings
                          WHERE setting_key = 'lead_reminders_started_at_v1'
                      )
                      AND created_at <= NOW() - (%s * INTERVAL '1 hour')
                      AND COALESCE(payment_status, 'NO_GIFT') NOT IN ('GIFT', 'PAID', 'DISPUTE')
                      AND COALESCE(order_status, status, 'NEW') <> 'DISPUTE'
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING id, master_telegram_id, invite_link
                """,
                (LEAD_FOLLOWUP_DELAY_HOURS,),
            )
            leads = cur.fetchall()
            conn.commit()

            for order_id, master_id, invite_link in leads:
                group_line = f"\n👉 Open group: {invite_link}" if invite_link else ""
                try:
                    bot.send_message(
                        master_id,
                        f"""⏰ Hey, Swapper! What happened with Swap Request #{order_id}? 👀

It has been 8 hours, but the lead still has no 🎁 Value and no ⚠️ Dispute.
Please check the chat and update the status — this lead is starting to feel forgotten 🥲{group_line}""",
                    )
                    log("UNRESOLVED LEAD REMINDER SENT", order_id, master_id)
                except Exception as e:
                    log("UNRESOLVED LEAD REMINDER SEND ERROR", order_id, master_id, repr(e))
                    try:
                        cur.execute(
                            "UPDATE orders SET lead_followup_reminded_at = NULL WHERE id = %s",
                            (order_id,),
                        )
                        conn.commit()
                    except Exception as reset_error:
                        conn.rollback()
                        log("UNRESOLVED LEAD REMINDER RESET ERROR", order_id, repr(reset_error))
        except Exception as e:
            if conn is not None:
                conn.rollback()
            log("UNRESOLVED LEAD REMINDER LOOP ERROR", repr(e))
        finally:
            if cur is not None:
                cur.close()
            if conn is not None:
                conn.close()

        time.sleep(LEAD_FOLLOWUP_CHECK_INTERVAL_SECONDS)


ensure_balance_schema()
HISTORICAL_KEYS = {returning.history_key(value) for value in load_whitelisted_fingerprints()}
returning.backfill(get_conn(), HISTORICAL_KEYS, IS_STAGING)
if not IS_STAGING:
    try:
        migrated_targets = migrate_recent_targets_to_current_cycle_once()
        if migrated_targets:
            log("PERSONAL TARGETS MOVED TO CURRENT CIRCLE", migrated_targets)
            notify_admin(
                f"✅ {migrated_targets} personal target(s) moved to the current Circle. "
                "The combined team target was recalculated."
            )
    except Exception as e:
        log("PERSONAL TARGET CURRENT CIRCLE MIGRATION ERROR", repr(e))
        notify_admin(f"❌ PERSONAL TARGET MIGRATION ERROR: {repr(e)}")
    try:
        bootstrap_notified_cycle_participants()
    except Exception as e:
        log("CYCLE PARTICIPANTS BOOTSTRAP ERROR", repr(e))
        notify_admin(f"❌ CYCLE PARTICIPANTS BOOTSTRAP ERROR: {repr(e)}")
    try:
        correction_904 = correct_gift_amount(
            904,
            Decimal("1500.00"),
            actor_display="System correction requested by admin",
        )
        if correction_904["new_balance"] is not None:
            log("ORDER 904 GIFT CORRECTED", "1500.00 LP")
    except Exception as e:
        log("ORDER 904 GIFT CORRECTION ERROR", repr(e))
        notify_admin(f"❌ ORDER 904 VALUE CORRECTION ERROR: {repr(e)}")
    try:
        if apply_order_904_duplicate_charge_fix():
            log("ORDER 904 DUPLICATE GIFT REFUND APPLIED", "900.00 LP")
    except Exception as e:
        log("ORDER 904 DUPLICATE GIFT REFUND ERROR", repr(e))
        notify_admin(f"❌ ORDER 904 DUPLICATE VALUE REFUND ERROR: {repr(e)}")
    try:
        if remove_swapper_8649754773_once():
            log("SWAPPER REMOVED", 8649754773)
            notify_admin("✅ Swapper 8649754773 removed from active Swappers")
    except Exception as e:
        log("REMOVE SWAPPER 8649754773 ERROR", repr(e))
        notify_admin(f"❌ REMOVE SWAPPER 8649754773 ERROR: {repr(e)}")
    threading.Thread(target=run_simplified_menu_broadcast, daemon=True).start()
    threading.Thread(target=broadcast_wallet_update_once, daemon=True).start()
    threading.Thread(target=broadcast_circle_1_members_once, daemon=True).start()
    threading.Thread(target=broadcast_cycle_progress_invitation, daemon=True).start()
    threading.Thread(target=run_cycle_balance_sprint_broadcast, daemon=True).start()
    threading.Thread(target=run_swapper_admin_cycle_sprint_broadcast, daemon=True).start()
threading.Thread(target=setup_webhook, daemon=True).start()
threading.Thread(target=send_low_balance_reminders, daemon=True).start()
threading.Thread(target=send_unresolved_lead_reminders, daemon=True).start()
threading.Thread(target=date_creator_reward_worker, daemon=True).start()
threading.Thread(target=voice_event_worker, daemon=True).start()
threading.Thread(target=lead_dispatch_worker, daemon=True).start()
threading.Thread(target=group_creation_worker, daemon=True).start()
threading.Thread(target=group_deletion_worker, daemon=True).start()
threading.Thread(target=dispute_channel_worker, daemon=True).start()
threading.Thread(target=prepare_dispute_channel, daemon=True).start()
threading.Thread(target=gift_channel_worker, daemon=True).start()
threading.Thread(target=prepare_gift_channel, daemon=True).start()
threading.Thread(target=withdrawal_channel_worker, daemon=True).start()
threading.Thread(target=prepare_withdrawal_channel, daemon=True).start()
threading.Thread(target=archive_channel_cleanup_worker, daemon=True).start()

if __name__ == "__main__":
    port = int(os.getenv("PORT", "10000"))
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
