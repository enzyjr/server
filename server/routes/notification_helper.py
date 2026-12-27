# routes/notification_helper.py

import sys
import traceback
from models.db import db


def _log(msg):
    """Force every diagnostic to stderr so it appears alongside Flask's
    request log (which is stderr by default). Using plain print() to
    stdout made these messages invisible in a lot of shells."""
    try:
        print(msg, file=sys.stderr, flush=True)
    except Exception:
        pass


def _normalize_image_url(image_url):
    if not image_url:
        return None
    if '/uploads/' in image_url and not image_url.startswith('/static/'):
        image_url = image_url.replace('/uploads/', '/static/uploads/')
    if not image_url.startswith('/') and not image_url.startswith('http'):
        image_url = '/' + image_url
    return image_url


def _release_connection(conn):
    if not conn:
        return
    try:
        db.return_connection(conn)
    except Exception as e:
        _log(f"❌ failed to return connection: {e}")


# =========================================================
# SETTINGS GATE
# =========================================================
# Before writing any notification row we ask the recipient's
# user_settings row whether they want that kind of notification.
# If the column doesn't exist yet (older DB), we fall back to the
# `default` — usually True, except for the top-level "notifications"
# master switch, which defaults to whatever the caller passes.

_PREF_COLUMN_MAP = {
    'like':          'notify_likes',
    'follow':        'notify_followers',
    'reply':         'notify_replies',
    'reply_like':    'notify_replies',      # same toggle as replies
    'tag':           'notify_tags',
    'mention':       'notify_mentions',
}


def _user_allows(cursor, user_id, pref_key, default=True):
    """
    Return True if `user_id` has `pref_key` turned on in user_settings.
    Safe default: return `default` if the row/column is missing or the
    query fails for any reason — this keeps the app functional on older
    installs where new pref columns haven't been added yet.
    """
    if user_id is None:
        return False
    try:
        cursor.execute(
            f"""
            SELECT {pref_key} AS pref
            FROM user_settings
            WHERE user_id = %s
            LIMIT 1
            """,
            (user_id,)
        )
        row = cursor.fetchone()
        if not row:
            return bool(default)
        val = row.get('pref')
        if val is None:
            return bool(default)
        return bool(int(val))
    except Exception as e:
        # Column likely missing — allow and log once
        _log(f"⚠️ _user_allows({pref_key}) fallback to {default}: {e}")
        return bool(default)


def _user_allows_kind(cursor, user_id, notif_type, default=True):
    pref_key = _PREF_COLUMN_MAP.get(notif_type)
    if not pref_key:
        return bool(default)
    return _user_allows(cursor, user_id, pref_key, default=default)


def _filter_users_by_kind(cursor, user_ids, notif_type, default=True):
    """Return the subset of user_ids who have opted into `notif_type`."""
    if not user_ids:
        return []
    allowed = []
    for uid in user_ids:
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            continue
        if _user_allows_kind(cursor, uid_int, notif_type, default=default):
            allowed.append(uid_int)
    return allowed


# =========================================================
# LIKE
# =========================================================

def create_like_notification(user_id, actor_id, update_id, message, image_url=None):
    conn = None
    try:
        image_url = _normalize_image_url(image_url)
        conn = db.get_connection()
        with conn.cursor() as cursor:
            # Respect recipient's notification preference
            if not _user_allows_kind(cursor, user_id, 'like', default=True):
                _log(f"🔕 like_notification skipped (user={user_id} opted out)")
                return True

            cursor.execute(
                """
                SELECT id FROM like_notifications
                WHERE user_id = %s AND actor_id = %s AND story_id = %s
                AND created_at > DATE_SUB(NOW(), INTERVAL 1 HOUR)
                """,
                (user_id, actor_id, update_id)
            )
            if cursor.fetchone():
                _log(f"ℹ️ like_notification duplicate (user={user_id} story={update_id})")
                return True

            cursor.execute(
                """
                INSERT INTO like_notifications (user_id, actor_id, story_id, message, image_url)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (user_id, actor_id, update_id, message, image_url)
            )
        conn.commit()
        _log(f"✅ like_notification created user={user_id} actor={actor_id} story={update_id}")
        return True
    except Exception as e:
        _log(f"❌ create_like_notification failed: {e}")
        traceback.print_exc(file=sys.stderr)
        if conn:
            try: conn.rollback()
            except Exception: pass
        return False
    finally:
        _release_connection(conn)


# =========================================================
# FOLLOW
# =========================================================

def create_follow_notification(user_id, actor_id, message, image_url=None):
    """
    Insert an "added you" notification (a follow row in the database).

    No duplicate-guard window here by design: follow_user() already
    refuses a duplicate add at the `followers` table level before
    calling us.
    """
    conn = None
    try:
        image_url = _normalize_image_url(image_url)

        _log(f"🔔 [FOLLOW-NOTIF] attempt user={user_id} actor={actor_id} message='{message}'")

        conn = db.get_connection()
        with conn.cursor() as cursor:
            if not _user_allows_kind(cursor, user_id, 'follow', default=True):
                _log(f"🔕 [FOLLOW-NOTIF] skipped (user={user_id} opted out)")
                return True

            cursor.execute(
                """
                INSERT INTO follow_notifications (user_id, actor_id, message, image_url)
                VALUES (%s, %s, %s, %s)
                """,
                (user_id, actor_id, message, image_url)
            )
            new_id = getattr(cursor, 'lastrowid', None)

        conn.commit()
        _log(f"✅ [FOLLOW-NOTIF] created id={new_id} user={user_id} actor={actor_id}")
        return True
    except Exception as e:
        _log(f"❌ [FOLLOW-NOTIF] failed: {e}")
        traceback.print_exc(file=sys.stderr)
        if conn:
            try: conn.rollback()
            except Exception: pass
        return False
    finally:
        _release_connection(conn)


# =========================================================
# EXPIRE  (removed)
# =========================================================
# Update-expiry notices are no longer created or shown. The function stays as a
# harmless no-op so any code that still imports / calls it keeps working.

def create_expire_notification(user_id, update_id, message, image_url=None):
    return True


# =========================================================
# REPLY
# =========================================================

def create_reply_notification(user_id, actor_id, update_id, reply_id,
                              message, image_url=None, source='story'):
    """
    Insert a reply notification.

    `source` distinguishes:
      - 'update'  → someone replied to a top-level update
      - 'reply'  → someone replied to a reply (reply-of-reply)

    Dedupes per (user, actor, update, reply) within 1 hour.
    """
    conn = None
    try:
        image_url = _normalize_image_url(image_url)
        _log(f"🔔 [REPLY-NOTIF] attempt user={user_id} actor={actor_id} "
             f"story={update_id} reply={reply_id} source={source}")

        conn = db.get_connection()
        with conn.cursor() as cursor:
            if not _user_allows_kind(cursor, user_id, 'reply', default=True):
                _log(f"🔕 [REPLY-NOTIF] skipped (user={user_id} opted out)")
                return True

            cursor.execute(
                """
                SELECT id FROM reply_notifications
                WHERE user_id = %s AND actor_id = %s
                  AND story_id = %s AND reply_id = %s
                  AND created_at > DATE_SUB(NOW(), INTERVAL 1 HOUR)
                """,
                (user_id, actor_id, update_id, reply_id)
            )
            if cursor.fetchone():
                _log(f"ℹ️ reply_notification duplicate (user={user_id} reply={reply_id})")
                return True

            cursor.execute(
                """
                INSERT INTO reply_notifications
                    (user_id, actor_id, story_id, reply_id, source, message, image_url)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                (user_id, actor_id, update_id, reply_id, source, message, image_url)
            )
            new_id = getattr(cursor, 'lastrowid', None)

        conn.commit()
        _log(f"✅ [REPLY-NOTIF] created id={new_id} user={user_id} "
             f"actor={actor_id} reply={reply_id} source={source}")
        return True
    except Exception as e:
        _log(f"❌ [REPLY-NOTIF] failed: {e}")
        traceback.print_exc(file=sys.stderr)
        if conn:
            try: conn.rollback()
            except Exception: pass
        return False
    finally:
        _release_connection(conn)


# =========================================================
# REPLY LIKE
# =========================================================

def create_reply_like_notification(user_id, actor_id, update_id, reply_id,
                                   message, image_url=None):
    """
    Notify a reply author that someone liked their reply.
    Dedupes per (user, actor, reply) within 1 hour.
    """
    conn = None
    try:
        image_url = _normalize_image_url(image_url)
        _log(f"🔔 [REPLY-LIKE-NOTIF] attempt user={user_id} actor={actor_id} reply={reply_id}")

        conn = db.get_connection()
        with conn.cursor() as cursor:
            # Reply-likes share the "replies" toggle
            if not _user_allows_kind(cursor, user_id, 'reply_like', default=True):
                _log(f"🔕 [REPLY-LIKE-NOTIF] skipped (user={user_id} opted out)")
                return True

            cursor.execute(
                """
                SELECT id FROM reply_like_notifications
                WHERE user_id = %s AND actor_id = %s AND reply_id = %s
                AND created_at > DATE_SUB(NOW(), INTERVAL 1 HOUR)
                """,
                (user_id, actor_id, reply_id)
            )
            if cursor.fetchone():
                _log(f"ℹ️ reply_like_notification duplicate (user={user_id} reply={reply_id})")
                return True

            cursor.execute(
                """
                INSERT INTO reply_like_notifications
                    (user_id, actor_id, story_id, reply_id, message, image_url)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (user_id, actor_id, update_id, reply_id, message, image_url)
            )
            new_id = getattr(cursor, 'lastrowid', None)

        conn.commit()
        _log(f"✅ [REPLY-LIKE-NOTIF] created id={new_id} user={user_id} actor={actor_id} reply={reply_id}")
        return True
    except Exception as e:
        _log(f"❌ [REPLY-LIKE-NOTIF] failed: {e}")
        traceback.print_exc(file=sys.stderr)
        if conn:
            try: conn.rollback()
            except Exception: pass
        return False
    finally:
        _release_connection(conn)


# =========================================================
# TAG
# =========================================================

def create_tag_notification(user_id, actor_id, update_id, message, image_url=None):
    conn = None
    try:
        image_url = _normalize_image_url(image_url)
        conn = db.get_connection()
        with conn.cursor() as cursor:
            if not _user_allows_kind(cursor, user_id, 'tag', default=True):
                _log(f"🔕 tag_notification skipped (user={user_id} opted out)")
                return True

            cursor.execute(
                """
                SELECT id FROM tag_notifications
                WHERE user_id = %s AND actor_id = %s AND story_id = %s
                """,
                (user_id, actor_id, update_id)
            )
            if cursor.fetchone():
                _log(f"ℹ️ tag_notification already exists (user={user_id} story={update_id})")
                return True

            cursor.execute(
                """
                INSERT INTO tag_notifications (user_id, actor_id, story_id, message, image_url)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (user_id, actor_id, update_id, message, image_url)
            )
            new_id = getattr(cursor, 'lastrowid', None)

        conn.commit()
        _log(f"✅ tag_notification created id={new_id} user={user_id} actor={actor_id} story={update_id}")
        return True
    except Exception as e:
        _log(f"❌ create_tag_notification failed: {e}")
        traceback.print_exc(file=sys.stderr)
        if conn:
            try: conn.rollback()
            except Exception: pass
        return False
    finally:
        _release_connection(conn)


def create_tag_notifications_bulk(user_ids, actor_id, update_id, message, image_url=None):
    if not user_ids:
        return (0, 0)

    # Pre-filter recipients by their notify_tags preference in one pass.
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            filtered = _filter_users_by_kind(cursor, user_ids, 'tag', default=True)
    finally:
        db.return_connection(conn)

    seen = set()
    created = 0
    skipped = 0
    for uid in filtered:
        if uid is None:
            continue
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            continue
        if uid_int == int(actor_id):
            continue
        if uid_int in seen:
            continue
        seen.add(uid_int)

        ok = create_tag_notification(
            user_id=uid_int, actor_id=actor_id, update_id=update_id,
            message=message, image_url=image_url
        )
        if ok: created += 1
        else: skipped += 1
    return (created, skipped)


def create_mention_notifications_bulk(user_ids, actor_id, update_id,
                                      message, image_url,
                                      reply_id=None, source='story'):
    """
    Insert one mention_notification per unique user_id.
    Skips actor themselves and duplicates for the same (user, actor, update, reply).
    Returns (created_count, skipped_count).
    """
    if not user_ids:
        return (0, 0)

    unique_ids = list({int(uid) for uid in user_ids if uid and int(uid) != int(actor_id)})
    if not unique_ids:
        return (0, 0)

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            # Pre-filter recipients by their notify_mentions preference.
            unique_ids = _filter_users_by_kind(cursor, unique_ids, 'mention', default=True)

            created = 0
            skipped = 0
            for uid in unique_ids:
                try:
                    cursor.execute("""
                        SELECT id FROM mention_notifications
                        WHERE user_id = %s AND actor_id = %s AND story_id <=> %s
                          AND reply_id <=> %s AND source = %s
                        LIMIT 1
                    """, (uid, actor_id, update_id, reply_id, source))
                    if cursor.fetchone():
                        skipped += 1
                        continue

                    cursor.execute("""
                        INSERT INTO mention_notifications
                            (user_id, actor_id, story_id, reply_id, source,
                             message, image_url, is_read)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, 0)
                    """, (uid, actor_id, update_id, reply_id, source,
                          message or 'Someone mentioned you', image_url))
                    created += 1
                except Exception as e:
                    print(f"mention_notification insert failed for user {uid}: {e}")
                    skipped += 1
            conn.commit()
    finally:
        db.return_connection(conn)

    return (created, skipped) 
    
# =========================================================
# NEW UPDATE (broadcast to recent-liker followers)
# =========================================================

def create_new_update_notifications_bulk(recipient_ids, actor_id, update_id,
                                        message, image_url=None):
    """
    Insert a new_story notification for each recipient. Dedupes,
    skips the actor, and respects the notify_new_story preference.
    Returns (created_count, skipped_count).
    """
    if not recipient_ids:
        return (0, 0)

    image_url = _normalize_image_url(image_url)

    seen = set()
    clean = []
    for uid in recipient_ids:
        try:
            uid_int = int(uid)
        except (TypeError, ValueError):
            continue
        if uid_int == int(actor_id) or uid_int in seen:
            continue
        seen.add(uid_int)
        clean.append(uid_int)

    if not clean:
        return (0, 0)

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            clean = _filter_users_by_kind(cursor, clean, 'new_story', default=True)
            if not clean:
                return (0, len(recipient_ids))

            rows = [(uid, actor_id, update_id, message, image_url) for uid in clean]
            try:
                cursor.executemany("""
                    INSERT INTO new_update_notifications
                        (user_id, actor_id, story_id, message, image_url)
                    VALUES (%s, %s, %s, %s, %s)
                """, rows)
            except Exception as bulk_err:
                _log(f"⚠️ new_story executemany failed, falling back: {bulk_err}")
                for row in rows:
                    try:
                        cursor.execute("""
                            INSERT INTO new_update_notifications
                                (user_id, actor_id, story_id, message, image_url)
                            VALUES (%s, %s, %s, %s, %s)
                        """, row)
                    except Exception as row_err:
                        _log(f"⚠️ new_story insert failed for user {row[0]}: {row_err}")
            conn.commit()
            return (len(clean), 0)
    except Exception as e:
        _log(f"❌ create_new_story_notifications_bulk failed: {e}")
        traceback.print_exc(file=sys.stderr)
        if conn:
            try: conn.rollback()
            except Exception: pass
        return (0, len(recipient_ids))
    finally:
        _release_connection(conn) 