"""Shared by every update route: the blueprint, limits, audio/image helpers, visibility rules, notifications."""

from flask import Blueprint, request
import os
import re
import time
import random
import json
import logging
from datetime import timedelta
from models.db import db
import services.storage_service as storage
from services.jwt_service import verify_token
from routes.notification_helper import create_expire_notification, create_mention_notifications_bulk
from services.interest_service import get_user_interest_lookup, score_update_for_user


logger = logging.getLogger(__name__)

update_bp = Blueprint("update", __name__, url_prefix="/api")



_last_expire_check_time = 0

_EXPIRE_CHECK_COOLDOWN_SECONDS = 300



# Music is OFF until a licensed sounds library exists: no audio upload from a
# device, no reusing library sounds, no sounds list. Set MUSIC_ENABLED=1 to turn it back on.
MUSIC_ENABLED = os.environ.get("MUSIC_ENABLED", "0") == "1"

MENTION_REGEX = re.compile(r'(?<![A-Za-z0-9_])@([A-Za-z0-9_]{2,30})(?![A-Za-z0-9_])')

def extract_mentions(text):
    if not text:
        return []
    found = MENTION_REGEX.findall(str(text))
    out = []
    for u in found:
        u_lower = u.strip().lower()
        if u_lower and u_lower not in out:
            out.append(u_lower)
    return out

def resolve_mention_user_ids(cursor, usernames, exclude_ids=None):
    if not usernames:
        return []
    exclude = {int(x) for x in (exclude_ids or [])}
    placeholders = ','.join(['%s'] * len(usernames))
    cursor.execute(
        f"SELECT id, username FROM users WHERE LOWER(username) IN ({placeholders})",
        tuple(usernames)
    )
    rows = cursor.fetchall() or []
    result = []
    for r in rows:
        uid = int(r['id'])
        if uid in exclude:
            continue
        if uid not in result:
            result.append(uid)
    return result

def maybe_check_expired_updates():
    global _last_expire_check_time
    now = time.time()
    if now - _last_expire_check_time < _EXPIRE_CHECK_COOLDOWN_SECONDS:
        return
    _last_expire_check_time = now
    try:
        count = check_expired_updates()
        if count:
            print(f"🕒 Expire sweep: {count} notifications created")
    except Exception as e:
        print(f"Error running expire sweep: {e}")

def get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')

def _account_state(cursor, user_id):
    """Return (is_banned, is_deleted). Fast single-row read."""
    try:
        cursor.execute(
            "SELECT is_banned, is_admin_deleted FROM users WHERE id = %s",
            (user_id,)
        )
        row = cursor.fetchone()
        if not row:
            return True, True  # treat missing as unavailable
        return bool(row.get('is_banned')), bool(row.get('is_admin_deleted'))
    except Exception:
        return False, False

def parse_tags_json(raw):
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode('utf-8', errors='ignore')
    if isinstance(raw, str):
        try:
            val = json.loads(raw)
            return val if isinstance(val, list) else []
        except Exception:
            return []
    return []


UPDATE_CHILD_TABLES = (
    "likes", "update_views", "update_tags", "update_hashtags",
    "update_not_interested", "update_report",
)

def _delete_update_files(image_url, audio_urls):
    """Remove stored files of a deleted update (audio only if nobody else uses it)."""
    try:
        if image_url:
            storage.delete(image_url)
    except Exception as e:
        print(f"Error deleting story image: {e}")
    for url in audio_urls or []:
        try:
            storage.delete(url)
        except Exception as e:
            print(f"Error deleting story audio: {e}")

def hard_delete_update(cursor, update_id):
    """Permanently delete a update and everything hanging off it.
    Does NOT commit. Returns (image_url, orphan_audio_urls) so the caller can
    remove files after a successful commit via _delete_story_files()."""
    cursor.execute("SELECT image_url FROM updates WHERE id = %s", (update_id,))
    row = cursor.fetchone()
    image_url = row['image_url'] if row else None

    cursor.execute("SELECT audio_url FROM update_sounds WHERE story_id = %s", (update_id,))
    audio_urls = [r['audio_url'] for r in (cursor.fetchall() or []) if r.get('audio_url')]

    # replies (and their likes)
    try:
        cursor.execute("DELETE FROM reply_likes WHERE reply_id IN (SELECT id FROM replies WHERE story_id = %s)", (update_id,))
        cursor.execute("DELETE FROM replies WHERE story_id = %s", (update_id,))
    except Exception as e:
        print(f"hard_delete_story replies: {e}")

    for table in UPDATE_CHILD_TABLES:
        try:
            cursor.execute(f"DELETE FROM {table} WHERE story_id = %s", (update_id,))
        except Exception as e:
            print(f"hard_delete_story {table}: {e}")

    try:
        cursor.execute("DELETE FROM update_sounds WHERE story_id = %s", (update_id,))
    except Exception as e:
        print(f"hard_delete_story story_sounds: {e}")
    cursor.execute("DELETE FROM updates WHERE id = %s", (update_id,))

    orphan_audio = []
    for url in set(audio_urls):
        try:
            cursor.execute("SELECT COUNT(*) AS c FROM update_sounds WHERE audio_url = %s", (url,))
            c = cursor.fetchone()
            if not c or int(c['c']) == 0:
                orphan_audio.append(url)
        except Exception:
            pass
    return image_url, orphan_audio

def check_expired_updates():
    """Notify owners, then hard-delete every expired, non-pinned update."""
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT s.id, s.user_id, s.image_url
                FROM updates s
                WHERE s.expires_at IS NOT NULL
                  AND s.expires_at <= NOW()
                  AND (s.fixed = 0 OR s.fixed IS NULL)
                  AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                LIMIT 200
            """)
            expired = cursor.fetchall() or []
        deleted = 0
        for update in expired:
            try:
                create_expire_notification(
                    user_id=update['user_id'], update_id=update['id'],
                    message="Your story has expired", image_url=update['image_url']
                )
            except Exception as e:
                print(f"expire notification failed: {e}")
            try:
                conn = db.get_connection()
                with conn.cursor() as cursor:
                    img, audio = hard_delete_update(cursor, update['id'])
                    conn.commit()
                _delete_update_files(img, audio)
                deleted += 1
            except Exception as e:
                print(f"Error hard-deleting expired story {update['id']}: {e}")
        return deleted
    except Exception as e:
        print(f"Error checking expired stories: {e}")
        return 0

def fire_mention_notifications(usernames, actor_id, update_id, actor_name,
                               update_image_url, reply_id=None, source='story',
                               exclude_ids=None):
    if not usernames:
        return (0, 0)
    excluded = set(exclude_ids or [])
    excluded.add(int(actor_id))
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            user_ids = resolve_mention_user_ids(cursor, usernames, exclude_ids=excluded)
        if not user_ids:
            return (0, 0)
        if source == 'reply':
            message = f"{actor_name or 'Someone'} mentioned you in a reply"
        else:
            message = f"{actor_name or 'Someone'} mentioned you in a story"
        created, skipped = create_mention_notifications_bulk(
            user_ids=user_ids, actor_id=actor_id, update_id=update_id,
            message=message, image_url=update_image_url,
            reply_id=reply_id, source=source,
        )
        return (created, skipped)
    except Exception as e:
        print(f"❌ fire_mention_notifications failed: {e}")
        return (0, 0)
    finally:
        db.return_connection(conn)

# =========================================================
# FEED RANKING HELPERS
#   - interest score blended with freshness (newer = higher)
#   - already-seen updates are pushed behind every unseen one
#   - one author's updates are spread apart (no up/down clusters)
# =========================================================
# TIMESTAMPS — always emit real UTC
# DB DATETIME/TIMESTAMP values come back naive, in the DB server's own
# time zone. Sent as plain isoformat() the browser could not know which
# zone that was (it assumed UTC), so update ages were off by the DB's UTC
# offset (e.g. "1h" on a brand-new update, or "now" for an hour-old one).
# The offset is measured from the database itself (NOW() vs UTC_TIMESTAMP()
# on the same instant), so it is right wherever the DB is configured.
# =========================================================
_DB_TZ_CACHE = {'offset': None, 'at': 0.0}

_DB_TZ_TTL = 300  # seconds

def _db_utc_offset():
    """timedelta = (DB local time) - (UTC), read from the database."""
    now = time.time()
    if _DB_TZ_CACHE['offset'] is not None and now - _DB_TZ_CACHE['at'] < _DB_TZ_TTL:
        return _DB_TZ_CACHE['offset']
    try:
        conn = db.get_connection()
        with conn.cursor() as c:
            c.execute("SELECT NOW() AS n, UTC_TIMESTAMP() AS u")
            row = c.fetchone()
        off = row['n'] - row['u']
        # snap to whole minutes (the two NOW() calls can differ by a few ms)
        off = timedelta(minutes=round(off.total_seconds() / 60.0))
        _DB_TZ_CACHE.update(offset=off, at=now)
        return off
    except Exception as e:
        print(f"_db_utc_offset error: {e}")
        return _DB_TZ_CACHE['offset'] if _DB_TZ_CACHE['offset'] is not None else timedelta(0)

def _utc_iso(dt):
    """DB datetime (naive, DB-local) -> ISO-8601 UTC string ending in 'Z'."""
    if not dt:
        return None
    try:
        if getattr(dt, 'tzinfo', None) is None:
            dt = dt - _db_utc_offset()
        else:
            dt = dt.astimezone(__import__('datetime').timezone.utc).replace(tzinfo=None)
        return dt.isoformat(timespec='seconds') + 'Z'
    except Exception:
        return None











