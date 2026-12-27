# routes/account.py
"""
Account status + appeal endpoints.

- GET  /api/account/status   → lightweight ban/deleted check (used by guard)
- POST /api/account/appeal   → submit a review/feedback request
- GET  /api/account/appeal   → fetch latest appeal for the current user (optional)
"""
from flask import Blueprint, request, jsonify
from models.db import db
from services.jwt_service import verify_token
from services.ban_service import sweep_expired_bans
from datetime import datetime

account_bp = Blueprint("account", __name__, url_prefix="/api/account")


def _get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')


def _iso(dt):
    return dt.isoformat() if dt else None


# =========================================================
# STATUS
# =========================================================

@account_bp.route("/status", methods=["GET"])
def account_status():
    """
    Lightweight status probe. Runs the ban sweep so temporary bans
    lift the moment the app re-opens.
    """
    try:
        user_id = _get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'status': 'unauthed'}), 401

        # Cheap cooldown-guarded sweep — lifts any expired temp ban
        try:
            sweep_expired_bans()
        except Exception:
            pass

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, is_banned, is_admin_deleted,
                           ban_reason, banned_at, ban_expires_at,
                           admin_delete_reason, admin_deleted_at
                    FROM users WHERE id = %s
                """, (user_id,))
                u = cursor.fetchone()
                if not u:
                    return jsonify({'success': False, 'status': 'deleted',
                                    'message': 'Account not found'}), 404

                if u.get('is_admin_deleted'):
                    return jsonify({
                        'success': True,
                        'status': 'deleted',
                        'reason': u.get('admin_delete_reason'),
                        'deleted_at': _iso(u.get('admin_deleted_at')),
                    }), 200

                if u.get('is_banned'):
                    expires_at = u.get('ban_expires_at')
                    return jsonify({
                        'success': True,
                        'status': 'banned',
                        'reason': u.get('ban_reason'),
                        'banned_at': _iso(u.get('banned_at')),
                        'ban_expires_at': _iso(expires_at),
                        'is_permanent': expires_at is None,
                    }), 200

                return jsonify({'success': True, 'status': 'active'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ /api/account/status failed: {e}")
        # Fail-open so a backend hiccup doesn't lock everyone out
        return jsonify({'success': True, 'status': 'active'}), 200


# =========================================================
# APPEAL
# =========================================================

@account_bp.route("/appeal", methods=["POST"])
def submit_appeal():
    """Submit a review/feedback request against a ban, delete, or update removal."""
    try:
        user_id = _get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        related_type = (data.get('related_type') or '').strip()
        related_id = data.get('related_id')
        message = (data.get('message') or '').strip()

        if related_type not in ('ban', 'delete', 'story_delete'):
            return jsonify({'success': False, 'message': 'Invalid related_type'}), 400
        if len(message) < 10:
            return jsonify({'success': False, 'message': 'Message must be at least 10 characters'}), 400
        if len(message) > 4000:
            return jsonify({'success': False, 'message': 'Message too long (max 4000)'}), 400

        try:
            related_id = int(related_id) if related_id else None
        except (TypeError, ValueError):
            related_id = None

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                # Prevent spam: one pending appeal per (user, related_type)
                cursor.execute("""
                    SELECT id FROM account_appeals
                    WHERE user_id = %s AND related_type = %s AND status = 'pending'
                    LIMIT 1
                """, (user_id, related_type))
                existing = cursor.fetchone()
                if existing:
                    return jsonify({
                        'success': False,
                        'message': 'You already have a pending appeal. Please wait for review.',
                        'existing_appeal_id': existing['id']
                    }), 429

                cursor.execute("""
                    INSERT INTO account_appeals
                        (user_id, related_type, related_id, message)
                    VALUES (%s, %s, %s, %s)
                """, (user_id, related_type, related_id, message))
                conn.commit()
                appeal_id = cursor.lastrowid

                return jsonify({
                    'success': True,
                    'message': 'Your appeal has been submitted. We will review it shortly.',
                    'appeal_id': appeal_id
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ /api/account/appeal failed: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': 'Server error'}), 500


@account_bp.route("/appeal", methods=["GET"])
def get_my_appeals():
    """Fetch this user's appeal history (latest 20)."""
    try:
        user_id = _get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, related_type, related_id, message, status,
                           created_at, updated_at
                    FROM account_appeals
                    WHERE user_id = %s
                    ORDER BY created_at DESC LIMIT 20
                """, (user_id,))
                rows = cursor.fetchall()
                return jsonify({
                    'success': True,
                    'appeals': [{
                        'id': r['id'],
                        'related_type': r['related_type'],
                        'related_id': r['related_id'],
                        'message': r['message'],
                        'status': r['status'],
                        'created_at': _iso(r['created_at']),
                        'updated_at': _iso(r['updated_at']),
                    } for r in rows]
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ GET /api/account/appeal failed: {e}")
        return jsonify({'success': False, 'message': 'Server error'}), 500 