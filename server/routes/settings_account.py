"""Settings: delete account (email code), log out, cloud storage info."""

from flask import request, jsonify
import re
import bcrypt
import random
import hmac
import secrets
from models.db import db
import services.storage_service as storage
from routes.settings_common import ensure_settings_columns, fresh_connection, get_user_id_from_request, send_email, settings_bp


# Storage limits
FREE_STORAGE_BYTES = 5 * 1024 * 1024  # 5MB

def send_delete_account_code(to_email, code):
    """Send the code that confirms an account deletion"""
    subject = "Confirm account deletion"
    html_content = f"""
    <div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;max-width:480px;margin:32px auto;padding:32px 28px;background:#fff;border-radius:16px;border:1px solid #eee">
        <h2 style="margin:0 0 12px;color:#1a1a2e">Confirm account deletion</h2>
        <p style="color:#333;font-size:15px;line-height:1.5">Use this code to permanently delete your account:</p>
        <div style="text-align:center;margin:22px 0;padding:18px;border-radius:12px;background:#fff1f1;border:2px dashed #ef4444">
            <span style="font-size:34px;font-weight:800;letter-spacing:8px;color:#ef4444;font-family:'Courier New',monospace">{code}</span>
        </div>
        <p style="color:#666;font-size:14px;line-height:1.6">This code expires in <strong>10 minutes</strong>. If you did not ask to delete your account, ignore this email and change your password.</p>
    </div>
    """
    text_content = (
        "Confirm account deletion\n\n"
        f"Your code to permanently delete your account is: {code}\n\n"
        "This code expires in 10 minutes. If you did not ask for this, ignore this email and change your password."
    )
    return send_email(to_email, subject, html_content, text_content)

def get_or_create_user_cloud(user_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT id, user_id, total_storage, available_storage FROM user_cloud WHERE user_id = %s",
            (user_id,)
        )
        cloud = cursor.fetchone()
        if cloud:
            return cloud

        cursor.execute(
            """
            INSERT INTO user_cloud (user_id, total_storage, available_storage)
            VALUES (%s, %s, %s)
            """,
            (user_id, FREE_STORAGE_BYTES, FREE_STORAGE_BYTES)
        )
        conn.commit()

        cursor.execute(
            "SELECT id, user_id, total_storage, available_storage FROM user_cloud WHERE user_id = %s",
            (user_id,)
        )
        return cursor.fetchone()

def count_user_cloud_images(user_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) as count FROM cloud_pictures WHERE user_id = %s",
            (user_id,)
        )
        result = cursor.fetchone()
        return result['count'] if result else 0

def format_bytes(bytes_val):
    if bytes_val < 1024:
        return f"{bytes_val} B"
    elif bytes_val < 1024 * 1024:
        return f"{bytes_val / 1024:.1f} KB"
    elif bytes_val < 1024 * 1024 * 1024:
        return f"{bytes_val / (1024 * 1024):.1f} MB"
    else:
        return f"{bytes_val / (1024 * 1024 * 1024):.2f} GB"

UNKNOWN_USERNAME = "unknown_user"

UNKNOWN_EMAIL = "unknown.user@deleted.invalid"

DELETE_CODE_MINUTES = 10

DELETE_CODE_MAX_ATTEMPTS = 5

DELETE_CODE_RESEND_SECONDS = 30

# columns that mean "this row belongs to / was made by / points at a user"
USER_REF_COLUMNS = {
    'user_id', 'follower_id', 'following_id', 'blocker_id', 'blocked_id',
    'sender_id', 'receiver_id', 'recipient_id', 'actor_id', 'from_user_id', 'to_user_id',
    'owner_id', 'creator_id', 'author_id', 'tagged_user_id', 'friend_id', 'target_user_id',
    'viewer_id', 'reporter_id', 'reported_id', 'reported_user_id', 'user1_id', 'user2_id',
    'liker_id', 'requester_id', 'addressee_id',
}

# tables where rows must stay (re-pointed to the unknown user) when their name contains one of these
KEEP_NAME_PARTS = ('like', 'message', 'conversation', 'report', 'ban', 'moderation')

# tables never touched
SKIP_TABLES = {'users', 'deleted_account_feedback', 'delete_account_requests'}

PARENT_COLUMNS = ('parent_id', 'parent_reply_id', 'reply_to_id', 'parent_comment_id')

MEDIA_COLUMNS = ('file_path', 'image_path', 'media_path', 'video_path', 'thumbnail_path', 'image_url', 'image')

_unknown_user_id = None

def _q(name):
    return "`" + str(name).replace("`", "") + "`"

def _schema(cursor):
    """{table: {columns}} for the current database"""
    cursor.execute(
        "SELECT TABLE_NAME AS t, COLUMN_NAME AS c FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE()"
    )
    out = {}
    for r in cursor.fetchall():
        out.setdefault(r['t'], set()).add(r['c'])
    return out

def _fk_refs(cursor):
    """[(table, column)] of foreign keys that point at users.id"""
    try:
        cursor.execute(
            "SELECT TABLE_NAME AS t, COLUMN_NAME AS c FROM information_schema.KEY_COLUMN_USAGE "
            "WHERE TABLE_SCHEMA = DATABASE() AND REFERENCED_TABLE_NAME = 'users'"
        )
        return [(r['t'], r['c']) for r in cursor.fetchall()]
    except Exception:
        return []

def _required_user_columns(cursor):
    """NOT NULL columns of users that have no default (they must be filled when inserting the placeholder)"""
    cursor.execute(
        "SELECT COLUMN_NAME AS c, DATA_TYPE AS d FROM information_schema.COLUMNS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users' AND IS_NULLABLE = 'NO' "
        "AND COLUMN_DEFAULT IS NULL AND EXTRA NOT LIKE '%auto_increment%'"
    )
    return [(r['c'], r['d']) for r in cursor.fetchall()]

def _filler(dtype):
    d = (dtype or '').lower()
    if d in ('date',):
        return '2000-01-01'
    if d in ('datetime', 'timestamp'):
        return '2000-01-01 00:00:00'
    if d in ('int', 'bigint', 'smallint', 'tinyint', 'mediumint', 'decimal', 'float', 'double', 'bit'):
        return 0
    return ''

def ensure_unknown_user(cursor):
    """The placeholder account that keeps likes / messages of deleted users. It can never log in."""
    global _unknown_user_id
    cursor.execute("SELECT id FROM users WHERE username = %s", (UNKNOWN_USERNAME,))
    row = cursor.fetchone()
    if row:
        _unknown_user_id = row['id']
        return _unknown_user_id

    values = {
        'fullname': 'Unknown user',
        'username': UNKNOWN_USERNAME,
        'email': UNKNOWN_EMAIL,
        'password': bcrypt.hashpw(secrets.token_hex(24).encode(), bcrypt.gensalt()).decode(),
    }
    for col, dtype in _required_user_columns(cursor):
        values.setdefault(col, _filler(dtype))

    cols = list(values.keys())
    cursor.execute(
        f"INSERT INTO users ({', '.join(_q(c) for c in cols)}) VALUES ({', '.join(['%s'] * len(cols))})",
        tuple(values[c] for c in cols)
    )
    _unknown_user_id = cursor.lastrowid
    if not _unknown_user_id:
        cursor.execute("SELECT id FROM users WHERE username = %s", (UNKNOWN_USERNAME,))
        _unknown_user_id = cursor.fetchone()['id']
    return _unknown_user_id

def _chunks(items, n=400):
    items = list(items)
    for i in range(0, len(items), n):
        yield items[i:i + n]

def _safe_remove(path):
    """Delete an uploaded file: from the upload folder, or from Cloudinary when the value is its link."""
    try:
        if not path:
            return
        storage.delete(str(path))
    except Exception as e:
        print(f"Could not remove file {path}: {e}")

def purge_user(conn, user_id):
    """Delete the user and all their data in ONE transaction. Raises on failure (caller rolls back).
    Returns the list of file paths to delete after the commit."""
    cur = conn.cursor()
    schema = _schema(cur)
    fk_refs = _fk_refs(cur)
    unknown_id = ensure_unknown_user(cur)
    files = []

    def has(table, col):
        return table in schema and col in schema[table]

    def run(sql, params=()):
        try:
            cur.execute(sql, params)
            return True
        except Exception as e:
            print(f"purge note: {sql.split(' WHERE')[0][:90]} -> {e}")
            return False

    # ---- 1. the user's updates
    update_ids = []
    if has('updates', 'user_id'):
        cur.execute("SELECT * FROM updates WHERE user_id = %s", (user_id,))
        for r in cur.fetchall():
            update_ids.append(r['id'])
            for col in MEDIA_COLUMNS:
                if r.get(col):
                    files.append(r[col])

    # ---- 2. comments / replies: the user's own + everything under their updates + all answers to those
    reply_ids = set()
    if 'replies' in schema and 'id' in schema['replies']:
        parent_col = next((c for c in PARENT_COLUMNS if has('replies', c)), None)
        if has('replies', 'user_id'):
            cur.execute("SELECT id FROM replies WHERE user_id = %s", (user_id,))
            reply_ids.update(r['id'] for r in cur.fetchall())
        if has('replies', 'story_id'):
            for ch in _chunks(update_ids):
                cur.execute(f"SELECT id FROM replies WHERE story_id IN ({','.join(['%s'] * len(ch))})", tuple(ch))
                reply_ids.update(r['id'] for r in cur.fetchall())
        if parent_col:
            frontier = set(reply_ids)
            for _ in range(10):
                if not frontier:
                    break
                found = set()
                for ch in _chunks(frontier):
                    cur.execute(
                        f"SELECT id FROM replies WHERE {_q(parent_col)} IN ({','.join(['%s'] * len(ch))})", tuple(ch))
                    found.update(r['id'] for r in cur.fetchall())
                frontier = found - reply_ids
                reply_ids.update(frontier)

        # whatever hangs on those comments (comment likes, notifications ...)
        for table, cols in schema.items():
            if table in SKIP_TABLES or table == 'replies' or 'reply_id' not in cols:
                continue
            for ch in _chunks(reply_ids):
                run(f"DELETE FROM {_q(table)} WHERE `reply_id` IN ({','.join(['%s'] * len(ch))})", tuple(ch))
        if parent_col:
            for ch in _chunks(reply_ids):
                run(f"UPDATE replies SET {_q(parent_col)} = NULL WHERE id IN ({','.join(['%s'] * len(ch))})", tuple(ch))
        for ch in _chunks(reply_ids):
            run(f"DELETE FROM replies WHERE id IN ({','.join(['%s'] * len(ch))})", tuple(ch))

    # ---- 3. everything attached to the user's updates (likes on them, views, tags, notifications ...)
    for table, cols in schema.items():
        if table in SKIP_TABLES or table == 'updates' or 'story_id' not in cols:
            continue
        keep = any(part in table.lower() for part in KEEP_NAME_PARTS)
        for ch in _chunks(update_ids):
            marks = ','.join(['%s'] * len(ch))
            if keep and table.lower().find('like') == -1:
                run(f"UPDATE {_q(table)} SET `story_id` = NULL WHERE `story_id` IN ({marks})", tuple(ch))
            else:
                run(f"DELETE FROM {_q(table)} WHERE `story_id` IN ({marks})", tuple(ch))
    for ch in _chunks(update_ids):
        cur.execute(f"DELETE FROM updates WHERE id IN ({','.join(['%s'] * len(ch))})", tuple(ch))

    # ---- 4. cloud pictures (files too)
    if has('cloud_pictures', 'user_id'):
        cur.execute("SELECT * FROM cloud_pictures WHERE user_id = %s", (user_id,))
        for r in cur.fetchall():
            for col in MEDIA_COLUMNS:
                if r.get(col):
                    files.append(r[col])

    cur.execute("SELECT profile_picture, email FROM users WHERE id = %s", (user_id,))
    me = cur.fetchone() or {}
    if me.get('profile_picture'):
        files.append(me['profile_picture'])

    # ---- 5. every other table that points at the user
    targets = {}
    for table, cols in schema.items():
        if table in SKIP_TABLES:
            continue
        for c in cols:
            if c in USER_REF_COLUMNS:
                targets.setdefault(table, set()).add(c)
    for table, col in fk_refs:
        if table not in SKIP_TABLES:
            targets.setdefault(table, set()).add(col)

    for table, cols in sorted(targets.items()):
        keep = any(part in table.lower() for part in KEEP_NAME_PARTS)
        for col in sorted(cols):
            if keep:
                # the other side's history stays, this user becomes "Unknown user"
                run(f"UPDATE IGNORE {_q(table)} SET {_q(col)} = %s WHERE {_q(col)} = %s", (unknown_id, user_id))
            # rows that could not be re-pointed (duplicates) and every non-kept table: remove
            run(f"DELETE FROM {_q(table)} WHERE {_q(col)} = %s", (user_id,))

    # ---- 6. codes tied to the email
    email = me.get('email')
    if email:
        for table in ('verification_codes', 'reset_pass'):
            if has(table, 'email'):
                run(f"DELETE FROM {_q(table)} WHERE `email` = %s", (email,))
    run("DELETE FROM delete_account_requests WHERE user_id = %s", (user_id,))

    # ---- 7. the user (fails loudly if a foreign key is still in the way, which rolls everything back)
    cur.execute("DELETE FROM users WHERE id = %s", (user_id,))
    return files

@settings_bp.route("/settings/account/delete-code", methods=["POST"])
def send_delete_code():
    """Step 1: email a confirmation code to the account's own address"""
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        ensure_settings_columns()
        conn = fresh_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT email FROM users WHERE id = %s", (user_id,))
            user = cursor.fetchone()
            if not user or not user.get('email'):
                return jsonify({'success': False, 'message': 'No email on this account'}), 400

            cursor.execute(
                "SELECT 1 AS recent FROM delete_account_requests WHERE user_id = %s "
                "AND created_at > DATE_SUB(NOW(), INTERVAL %s SECOND)",
                (user_id, DELETE_CODE_RESEND_SECONDS)
            )
            if cursor.fetchone():
                return jsonify({'success': False, 'message': 'Please wait a moment before asking for a new code'}), 429

            code = ''.join(random.choices('0123456789', k=6))
            cursor.execute("DELETE FROM delete_account_requests WHERE user_id = %s", (user_id,))
            cursor.execute(
                "INSERT INTO delete_account_requests (user_id, code, attempts, created_at) VALUES (%s, %s, 0, NOW())",
                (user_id, code)
            )
            conn.commit()

            if not send_delete_account_code(user['email'], code):
                return jsonify({'success': False, 'message': 'Failed to send the email. Please try again.'}), 500

            return jsonify({
                'success': True,
                'message': 'Code sent',
                'email': user['email']
            }), 200

    except Exception as e:
        print("Error in send_delete_code:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/account", methods=["DELETE"])
def delete_account():
    """Step 2: the code from the email deletes the account"""
    conn = None
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        category = data.get('category', '')
        description = data.get('description', '')
        code = str(data.get('code') or '').strip()

        if not re.fullmatch(r'\d{6}', code):
            return jsonify({'success': False, 'message': 'Enter the 6-digit code from your email'}), 400

        conn = fresh_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT code, attempts, "
                "(created_at > DATE_SUB(NOW(), INTERVAL %s MINUTE)) AS fresh "
                "FROM delete_account_requests WHERE user_id = %s",
                (DELETE_CODE_MINUTES, user_id)
            )
            req = cursor.fetchone()

            if not req or not req.get('fresh'):
                return jsonify({'success': False, 'message': 'The code has expired. Ask for a new one.'}), 400

            if int(req.get('attempts') or 0) >= DELETE_CODE_MAX_ATTEMPTS:
                cursor.execute("DELETE FROM delete_account_requests WHERE user_id = %s", (user_id,))
                conn.commit()
                return jsonify({'success': False, 'message': 'Too many wrong codes. Ask for a new one.'}), 429

            if not hmac.compare_digest(str(req['code']), code):
                cursor.execute(
                    "UPDATE delete_account_requests SET attempts = attempts + 1 WHERE user_id = %s", (user_id,))
                conn.commit()
                return jsonify({'success': False, 'message': 'Wrong code'}), 400

            # the code is right: feedback first (kept even after the account is gone), then the purge
            if category:
                try:
                    cursor.execute(
                        "INSERT INTO deleted_account_feedback (user_id, category, description, created_at) "
                        "VALUES (%s, %s, %s, NOW())", (user_id, category, description))
                except Exception as e:
                    print(f"Error storing feedback: {e}")

            cursor.execute("SELECT id FROM users WHERE id = %s", (user_id,))
            if not cursor.fetchone():
                return jsonify({'success': False, 'message': 'User not found'}), 404

        try:
            files = purge_user(conn, user_id)
            conn.commit()
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            print("Error purging account:", str(e))
            return jsonify({'success': False, 'message': 'Could not delete the account. Nothing was changed.'}), 500

        for f in files:
            _safe_remove(f)

        return jsonify({'success': True, 'message': 'Account deleted successfully'}), 200

    except Exception as e:
        print("Error in delete_account:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/logout", methods=["POST"])
def logout_user():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': True}), 200      # already signed out

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT COLUMN_NAME AS c FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'users'"
            )
            cols = {r['c'] for r in cursor.fetchall()}
            sets = []
            for c in ('is_online', 'online'):
                if c in cols:
                    sets.append(f"`{c}` = 0")
            for c in ('last_seen', 'last_active', 'last_seen_at', 'last_online'):
                if c in cols:
                    sets.append(f"`{c}` = NOW()")
            if sets:
                cursor.execute(f"UPDATE users SET {', '.join(sets)} WHERE id = %s", (user_id,))
                conn.commit()

        return jsonify({'success': True}), 200
    except Exception as e:
        print("Error in logout_user:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/cloud/info", methods=["GET"])
def get_cloud_info():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        cloud = get_or_create_user_cloud(user_id)
        image_count = count_user_cloud_images(user_id)

        recent = []
        try:
            conn = db.get_connection()
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id, file_path FROM cloud_pictures WHERE user_id = %s "
                    "ORDER BY created_at DESC, id DESC LIMIT 3",
                    (user_id,)
                )
                recent = [{'id': r['id'], 'file_path': r['file_path']} for r in cursor.fetchall()]
        except Exception as e:
            print("cloud recent note:", e)

        return jsonify({
            'success': True,
            'available_storage': cloud['available_storage'],
            'available_storage_display': format_bytes(cloud['available_storage']),
            'total_storage': cloud['total_storage'],
            'total_storage_display': format_bytes(cloud['total_storage']),
            'image_count': image_count,
            'recent': recent
        }), 200

    except Exception as e:
        print("Error in get_cloud_info:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500
