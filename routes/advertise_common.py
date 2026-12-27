"""Shared by the advertiser routes: the blueprint, banner/audio helpers, wallet and state helpers."""

from flask import Blueprint, request
import os, re
from datetime import datetime
from models.db import db
from services.jwt_service import verify_token
from config import STRIPE_SECRET_KEY, STRIPE_CURRENCY, FRONTEND_URL, IS_PRODUCTION
import stripe


stripe.api_key = STRIPE_SECRET_KEY

advertise_bp = Blueprint("advertise", __name__, url_prefix="/api/advertiser")

print("✅ advertise_routes.py LOADED — phase-7 build v2")


def _row_to_ad_audio(row):
    if not row or not row.get("audio_url"):
        return None
    return {
        "id": row["id"],
        "original_filename": row["original_filename"],
        "display_name": row["original_filename"],
        "filename": row["filename"],
        "audio_url": row["audio_url"],
        "mime_type": row["mime_type"],
        "file_size": row["file_size"],
        "duration": float(row["duration"]) if row.get("duration") is not None else None,
        "trim_start": float(row["trim_start"]) if row.get("trim_start") is not None else None,
        "trim_end": float(row["trim_end"]) if row.get("trim_end") is not None else None,
    }

def _get_sound_row(cursor, sound_id):
    cursor.execute(
        """
        SELECT id, original_filename, filename, audio_url,
               mime_type, file_size, duration, trim_start, trim_end
        FROM update_sounds WHERE id = %s LIMIT 1
        """,
        (sound_id,),
    )
    return cursor.fetchone()

def get_advertiser_id_from_request():
    auth = request.headers.get("Authorization")
    if not auth or not auth.startswith("Bearer "):
        return None
    data = verify_token(auth.split(" ")[1], role="advertiser")   # only advertiser tokens count here
    if not data:
        return None
    return data.get("id")

def price_to_cents(price):
    try:
        return int(round(float(price or 0) * 100))
    except (TypeError, ValueError):
        return 0

GLOBAL_REGION = "GLOBAL"

def _normalize_region(raw, default=GLOBAL_REGION):
    """'GLOBAL' or a 2-letter country code. Anything else -> default."""
    v = (raw or "").strip().upper()
    if not v:
        return default
    if v in ("GLOBAL", "ALL", "WORLD", "WORLDWIDE"):
        return GLOBAL_REGION
    if re.fullmatch(r"[A-Z]{2}", v):
        return v
    return default

def get_or_create_wallet(cursor, advertiser_id):
    cursor.execute(
        "SELECT id, advertiser_id, balance_cents FROM ad_wallets WHERE advertiser_id = %s",
        (advertiser_id,),
    )
    wallet = cursor.fetchone()
    if wallet:
        return wallet
    cursor.execute("INSERT INTO ad_wallets (advertiser_id, balance_cents) VALUES (%s, 0)", (advertiser_id,))
    return {"id": cursor.lastrowid, "advertiser_id": advertiser_id, "balance_cents": 0}

def _advertiser_state(cursor, advertiser_id):
    """
    Return (is_banned, is_deleted, payload_dict).
    payload_dict is None when the account is healthy.
    """
    cursor.execute("""
        SELECT is_banned, is_admin_deleted,
               ban_reason, banned_at, ban_expires_at,
               admin_delete_reason, admin_deleted_at
        FROM advertisers WHERE id = %s
    """, (advertiser_id,))
    row = cursor.fetchone()
    if not row:
        return True, True, {"status": "deleted", "reason": None, "deleted_at": None}
    if row.get("is_admin_deleted"):
        return False, True, {
            "status": "deleted",
            "reason": row.get("admin_delete_reason"),
            "deleted_at": row["admin_deleted_at"].isoformat() if row.get("admin_deleted_at") else None,
        }
    if row.get("is_banned"):
        return True, False, {
            "status": "banned",
            "reason": row.get("ban_reason"),
            "banned_at": row["banned_at"].isoformat() if row.get("banned_at") else None,
            "ban_expires_at": row["ban_expires_at"].isoformat() if row.get("ban_expires_at") else None,
            "is_permanent": row.get("ban_expires_at") is None,
        }
    return False, False, None

def ensure_advertiser_tables():
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS advertiser_appeals (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    advertiser_id INT NOT NULL,
                    related_type ENUM('ban','delete') NOT NULL,
                    message TEXT NOT NULL,
                    status ENUM('pending','reviewed','resolved','rejected') DEFAULT 'pending',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                    INDEX idx_adv (advertiser_id),
                    INDEX idx_status (status),
                    INDEX idx_created (created_at)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS advertiser_settings (
                    advertiser_id INT PRIMARY KEY,
                    two_factor TINYINT(1) DEFAULT 0
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS advertiser_2fa_codes (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    advertiser_id INT NOT NULL,
                    email VARCHAR(254) NOT NULL,
                    code VARCHAR(6) NOT NULL,
                    used TINYINT(1) DEFAULT 0,
                    attempts INT DEFAULT 0,
                    expires_at DATETIME NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_adv (advertiser_id),
                    INDEX idx_email (email)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS ad_reset_pass (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    advertiser_id INT NOT NULL,
                    email VARCHAR(254) NOT NULL,
                    code VARCHAR(6) NOT NULL,
                    used TINYINT(1) DEFAULT 0,
                    expires_at DATETIME NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_adv (advertiser_id),
                    INDEX idx_email (email)
                )
            """)
            conn.commit()
            # per-item read flag on campaign history (idempotent migration)
            try:
                cursor.execute("""
                    SELECT COUNT(*) AS c FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'ad_campaign_history'
                      AND COLUMN_NAME = 'is_read'
                """)
                if int((cursor.fetchone() or {}).get("c") or 0) == 0:
                    cursor.execute("ALTER TABLE ad_campaign_history ADD COLUMN is_read TINYINT(1) NOT NULL DEFAULT 0")
                    # anything the old single-marker scheme already counted as seen stays read
                    cursor.execute("""
                        UPDATE ad_campaign_history h
                        JOIN advertisers a ON a.id = h.advertiser_id
                        SET h.is_read = 1
                        WHERE h.id <= COALESCE(a.last_seen_history_id, 0)
                    """)
                    conn.commit()
            except Exception as e:
                print(f"⚠️ ad_campaign_history.is_read migration: {e}")
            # make sure region columns can hold 'GLOBAL'
            for _tbl in ("ads", "ad_campaign_history"):
                try:
                    cursor.execute("""
                        SELECT CHARACTER_MAXIMUM_LENGTH AS n, DATA_TYPE AS t FROM information_schema.COLUMNS
                        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = 'region'
                    """, (_tbl,))
                    _c = cursor.fetchone()
                    if _c and (_c.get("t") in ("char", "varchar")) and int(_c.get("n") or 0) < 8:
                        cursor.execute(f"ALTER TABLE {_tbl} MODIFY region VARCHAR(8) NOT NULL DEFAULT 'GLOBAL'")
                        conn.commit()
                except Exception as e:
                    print(f"⚠️ {_tbl}.region migration: {e}")
    except Exception as e:
        print(f"⚠️ ensure_advertiser_tables: {e}")
    finally:
        db.return_connection(conn)

try:
    ensure_advertiser_tables()
except Exception as _e:    # database not reachable at start-up: the server still starts, /health reports it
    print(f"⚠️ ensure_advertiser_tables skipped: {_e}")

def _db_now(cursor):
    """The database's own clock. Campaign start/end times are compared with NOW() in SQL, so every
    time the app writes or compares one it must use this same clock (the app server and the database
    can sit in different time zones once hosted)."""
    cursor.execute("SELECT NOW() AS n")
    return cursor.fetchone()["n"]

def _archive_campaign(cursor, ad_row, end_reason):
    if not ad_row:
        return
    price_cents = price_to_cents(ad_row.get("price"))
    target = int(ad_row.get("target") or 0)
    clicks = int(ad_row.get("clicks") or 0)
    billable = int(ad_row.get("billable_clicks") or 0)
    spent = int(ad_row.get("campaign_spent_cents") or 0)
    started_at = ad_row.get("start_at")
    ended_at = _db_now(cursor)

    if started_at:
        cursor.execute(
            "SELECT COUNT(*) AS c FROM ad_impressions WHERE ad_id = %s AND created_at >= %s",
            (ad_row["id"], started_at),
        )
        impressions = int(cursor.fetchone()["c"] or 0)
    else:
        impressions = 0

    duration_days = None
    if started_at:
        try:
            total_sec = max(0, int((ended_at - started_at).total_seconds()))
            duration_days = total_sec // 86400
        except Exception:
            duration_days = None

    cursor.execute(
        """
        INSERT INTO ad_campaign_history
            (ad_id, advertiser_id, business_name, type, region, description,
             link, image_url, cpc_cents, target_clicks, clicks,
             billable_clicks, spent_cents, impressions, end_reason,
             started_at, ended_at, duration_days)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """,
        (ad_row["id"], ad_row["advertiser_id"], ad_row["business_name"],
         ad_row.get("type"), ad_row.get("region"), ad_row.get("description"),
         ad_row.get("link"), ad_row.get("image_url"),
         price_cents, target, clicks, billable, spent, impressions,
         end_reason, started_at, ended_at, duration_days),
    )

    cursor.execute(
        """
        UPDATE ads
        SET clicks = 0, billable_clicks = 0, campaign_spent_cents = 0,
            start_at = NULL, end_at = NULL, status = 2, updated_at = NOW()
        WHERE id = %s
        """,
        (ad_row["id"],),
    )

def _archive_expired_campaigns(cursor, advertiser_id=None):
    # status 1 past its end time, or status 3: older versions marked a finished campaign "expired" (3)
    # WITHOUT archiving it, which left its clicks and spend on the row and no history entry.
    where = "((status = 1 AND end_at IS NOT NULL AND end_at <= NOW()) OR status = 3)"
    params = []
    if advertiser_id is not None:
        where += " AND advertiser_id = %s"
        params.append(advertiser_id)
    cursor.execute(
        f"""
        SELECT id, advertiser_id, business_name, type, region, description,
               link, image_url, price, target, clicks, billable_clicks,
               campaign_spent_cents, start_at, end_at, status
        FROM ads WHERE {where}
        """,
        params,
    )
    expired = cursor.fetchall()
    conn = cursor.connection
    done = 0
    for ad in expired:
        try:
            conn.begin()
            # lock the row and look again: another request may have archived it a moment ago
            cursor.execute(
                """
                SELECT id, advertiser_id, business_name, type, region, description,
                       link, image_url, price, target, clicks, billable_clicks,
                       campaign_spent_cents, start_at, end_at, status
                FROM ads
                WHERE id = %s
                  AND ((status = 1 AND end_at IS NOT NULL AND end_at <= NOW()) OR status = 3)
                FOR UPDATE
                """,
                (ad["id"],),
            )
            fresh = cursor.fetchone()
            if not fresh:
                conn.rollback()
                continue
            _archive_campaign(cursor, fresh, "expired")
            conn.commit()
            done += 1
        except Exception as e:
            conn.rollback()
            print(f"archive expired campaign {ad.get('id')} failed: {e}")
    return done

def _return_base():
    """Origin Stripe should send the browser back to.

    localStorage is per-origin (localhost vs 127.0.0.1, different port...). If
    Stripe returns the user to a different origin than the one they paid from,
    the token is not there and they look logged out. So prefer the origin the
    request actually came from, when it is a known/local frontend origin.
    """
    from urllib.parse import urlparse
    base = (FRONTEND_URL or "").rstrip("/")
    if IS_PRODUCTION and base:
        return base        # hosted: never build the return link from a request header
    origin = (request.headers.get("Origin") or "").rstrip("/")
    if not origin:
        ref = request.headers.get("Referer") or ""
        u = urlparse(ref)
        if u.scheme and u.netloc:
            origin = f"{u.scheme}://{u.netloc}"
    if not origin:
        return base
    try:
        o, b = urlparse(origin), urlparse(base)
        local = {"localhost", "127.0.0.1", "[::1]", "::1"}
        if origin == base or (o.hostname in local and b.hostname in local) or (o.hostname and o.hostname == b.hostname):
            return origin
    except Exception:
        pass
    return base

def _credit_topup_transaction(cursor, session_id, expected_advertiser_id=None, paid_cents=None, currency=None):
    """Credit one paid top-up exactly once.

    The webhook and the /wallet/topup/success redirect can arrive at the same moment. The status flip
    (0 -> 1) is one atomic UPDATE: only the request that wins it adds money, the other one sees
    rowcount 0 and adds nothing. paid_cents / currency are what Stripe says was paid; if given they
    must match what we recorded when the session was created.
    Returns (credited_now, balance_cents).
    """
    cursor.execute(
        """
        SELECT id, advertiser_id, amount_cents, status
        FROM wallet_transactions
        WHERE stripe_session_id = %s AND type = 'topup'
        """,
        (session_id,),
    )
    txn = cursor.fetchone()
    if not txn:
        return False, 0
    if expected_advertiser_id and int(txn["advertiser_id"]) != int(expected_advertiser_id):
        return False, 0

    def _balance():
        cursor.execute("SELECT balance_cents FROM ad_wallets WHERE advertiser_id = %s", (txn["advertiser_id"],))
        w = cursor.fetchone()
        return w["balance_cents"] if w else 0

    if txn["status"] == 1:
        return False, _balance()
    if paid_cents is not None and int(paid_cents) != int(txn["amount_cents"]):
        print(f"topup {session_id}: Stripe says {paid_cents} paid but {txn['amount_cents']} was recorded - not credited")
        return False, _balance()
    if currency and str(currency).lower() != str(STRIPE_CURRENCY).lower():
        print(f"topup {session_id}: currency {currency} is not {STRIPE_CURRENCY} - not credited")
        return False, _balance()

    conn = cursor.connection
    conn.begin()          # the flag flip and the money must succeed or fail together (connections autocommit)
    try:
        cursor.execute(
            "UPDATE wallet_transactions SET status = 1 WHERE id = %s AND status = 0",
            (txn["id"],),
        )
        if cursor.rowcount == 0:          # the other request got there first
            conn.rollback()
            return False, _balance()
        cursor.execute(
            "UPDATE ad_wallets SET balance_cents = balance_cents + %s WHERE advertiser_id = %s",
            (txn["amount_cents"], txn["advertiser_id"]),
        )
        new_balance = _balance()
        cursor.execute(
            "UPDATE wallet_transactions SET balance_after_cents = %s WHERE id = %s",
            (new_balance, txn["id"]),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return True, new_balance

def _sget(obj, key, default=None):
    """Read a field from a Stripe object OR a plain dict.
    Newer stripe-python versions return StripeObject instances that are no longer
    dict subclasses, so `obj.get(...)` raises AttributeError('get')."""
    if obj is None:
        return default
    try:
        val = obj[key]
    except Exception:
        val = getattr(obj, key, default)
    return default if val is None else val
