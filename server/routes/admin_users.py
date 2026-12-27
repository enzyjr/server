"""Admin: list, ban, suspend, delete and restore users."""

from flask import request, jsonify
from datetime import datetime, timedelta
from models.db import db
from routes.admin_common import BROKEN_FALLBACK, DEFAULT_AVATAR, _compute_update_status, _log_ban_action, _notify_admin_action, _require_admin, admin_bp, get_full_image_url


def _renumber_country_rankings(cursor, country):
    """Recompute positions for one country, skipping banned/deleted users."""
    if not country:
        return
    try:
        cursor.execute("""
            UPDATE user_rankings ur
            INNER JOIN (
                SELECT
                    ur2.user_id AS uid,
                    ROW_NUMBER() OVER (
                        PARTITION BY ur2.country
                        ORDER BY ur2.total_likes DESC, ur2.user_id ASC
                    ) AS new_pos
                FROM user_rankings ur2
                INNER JOIN users u2 ON u2.id = ur2.user_id
                WHERE ur2.country = %s
                  AND (u2.is_banned = 0 OR u2.is_banned IS NULL)
                  AND (u2.is_admin_deleted = 0 OR u2.is_admin_deleted IS NULL)
            ) AS r ON r.uid = ur.user_id
            SET ur.position = r.new_pos
            WHERE ur.country = %s
        """, (country, country))
    except Exception as e:
        print(f"⚠️ renumber_country_rankings({country}) failed: {e}")

@admin_bp.route("/users", methods=["GET"])
def get_all_users():
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT u.id, u.fullname, u.username, u.email, u.country, u.profile_picture,
                        u.is_verified, u.is_banned, u.is_admin_deleted, u.created_at,
                        (SELECT COUNT(*) FROM updates WHERE user_id = u.id AND is_admin_deleted = 0) as stories_count,
                        (SELECT COUNT(*) FROM likes l JOIN updates s ON l.story_id = s.id WHERE s.user_id = u.id AND s.is_admin_deleted = 0) as total_likes,
                        (SELECT COUNT(*) FROM followers WHERE following_id = u.id) as followers_count
                    FROM users u WHERE u.is_admin_deleted = 0 AND u.is_banned = 0
                    ORDER BY u.created_at DESC
                """)
                users = cursor.fetchall()
                ul = [{
                    'id': u['id'], 'fullname': u['fullname'], 'username': u['username'],
                    'email': u['email'], 'country': u.get('country'),
                    'profile_picture': get_full_image_url(u.get('profile_picture'), DEFAULT_AVATAR),
                    'is_verified': bool(u['is_verified']), 'is_banned': bool(u.get('is_banned', False)),
                    'stories_count': u.get('stories_count', 0), 'total_likes': u.get('total_likes', 0),
                    'followers_count': u.get('followers_count', 0),
                    'created_at': u['created_at'].isoformat() if u['created_at'] else None
                } for u in users]
                return jsonify({'success': True, 'users': ul, 'total': len(ul)}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/users/banned", methods=["GET"])
def get_banned_users():
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT u.id, u.fullname, u.username, u.email, u.country, u.profile_picture,
                        u.is_verified, u.is_banned, u.created_at,
                        u.ban_reason, u.banned_at, u.ban_expires_at,
                        (SELECT COUNT(*) FROM updates WHERE user_id = u.id AND is_admin_deleted = 0) as stories_count
                    FROM users u WHERE u.is_banned = 1 AND u.is_admin_deleted = 0
                    ORDER BY u.banned_at DESC
                """)
                users = cursor.fetchall()
                ul = [{
                    'id': u['id'], 'fullname': u['fullname'], 'username': u['username'],
                    'email': u['email'], 'country': u.get('country'),
                    'profile_picture': get_full_image_url(u.get('profile_picture'), DEFAULT_AVATAR),
                    'is_verified': bool(u['is_verified']), 'is_banned': True,
                    'stories_count': u.get('stories_count', 0),
                    'ban_reason': u.get('ban_reason'),
                    'banned_at': u['banned_at'].isoformat() if u.get('banned_at') else None,
                    'ban_expires_at': u['ban_expires_at'].isoformat() if u.get('ban_expires_at') else None,
                    'created_at': u['created_at'].isoformat() if u['created_at'] else None
                } for u in users]
                return jsonify({'success': True, 'users': ul, 'total': len(ul)}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/users/deleted", methods=["GET"])
def get_deleted_users():
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT u.id, u.fullname, u.username, u.email, u.country, u.profile_picture,
                        u.is_verified, u.is_banned, u.admin_deleted_at, u.admin_delete_reason, u.created_at,
                        (SELECT COUNT(*) FROM updates WHERE user_id = u.id) as stories_count
                    FROM users u WHERE u.is_admin_deleted = 1
                    ORDER BY u.admin_deleted_at DESC
                """)
                users = cursor.fetchall()
                ul = [{
                    'id': u['id'], 'fullname': u['fullname'], 'username': u['username'],
                    'email': u['email'], 'country': u.get('country'),
                    'profile_picture': get_full_image_url(u.get('profile_picture'), DEFAULT_AVATAR),
                    'is_verified': bool(u['is_verified']), 'is_banned': bool(u.get('is_banned', False)),
                    'is_admin_deleted': True, 'stories_count': u.get('stories_count', 0),
                    'admin_delete_reason': u.get('admin_delete_reason'),
                    'admin_deleted_at': u['admin_deleted_at'].isoformat() if u['admin_deleted_at'] else None,
                    'created_at': u['created_at'].isoformat() if u['created_at'] else None
                } for u in users]
                return jsonify({'success': True, 'users': ul, 'total': len(ul)}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/users/<int:user_id>", methods=["GET"])
def get_user_details(user_id):
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, fullname, username, email, bio, country, profile_picture,
                        is_verified, is_banned, is_admin_deleted, admin_deleted_at, admin_delete_reason,
                        ban_reason, banned_at, ban_expires_at,
                        created_at
                    FROM users WHERE id = %s
                """, (user_id,))
                u = cursor.fetchone()
                if not u:
                    return jsonify({'success': False, 'message': 'User not found'}), 404

                cursor.execute("SELECT COUNT(*) AS c FROM updates WHERE user_id = %s AND is_admin_deleted = 0", (user_id,))
                total_updates = cursor.fetchone()['c'] or 0
                cursor.execute("""
                    SELECT COUNT(*) AS c FROM likes l
                    JOIN updates s ON l.story_id = s.id
                    WHERE s.user_id = %s AND s.is_admin_deleted = 0
                """, (user_id,))
                total_likes = cursor.fetchone()['c'] or 0

                cursor.execute(
                    "SELECT COUNT(*) AS c FROM user_reports WHERE reported_id = %s",
                    (user_id,)
                )
                total_reports = cursor.fetchone()['c'] or 0

                cursor.execute("""
                    SELECT s.id, s.image_url, s.moment, s.description, s.created_at, s.expires_at,
                        s.fixed, s.is_admin_deleted,
                        (SELECT COUNT(*) FROM likes WHERE story_id = s.id) AS like_count,
                        (SELECT COUNT(*) FROM update_report WHERE story_id = s.id) AS report_count
                    FROM updates s WHERE s.user_id = %s
                    ORDER BY s.created_at DESC LIMIT 20
                """, (user_id,))
                updates = cursor.fetchall()
                now = datetime.now()
                update_list = []
                for s in updates:
                    status, is_expired, is_fixed, is_deleted = _compute_update_status(s, now)
                    update_list.append({
                        'id': s['id'],
                        'image_url': get_full_image_url(s.get('image_url'), BROKEN_FALLBACK),
                        'moment': s.get('moment'), 'description': s.get('description'),
                        'like_count': s.get('like_count', 0), 'report_count': s.get('report_count', 0),
                        'is_expired': is_expired, 'status': status,
                        'is_fixed': is_fixed,
                        'is_admin_deleted': is_deleted,
                        'created_at': s['created_at'].isoformat() if s['created_at'] else None,
                        'expires_at': s['expires_at'].isoformat() if s['expires_at'] else None
                    })

                return jsonify({
                    'success': True,
                    'user': {
                        'id': u['id'], 'fullname': u['fullname'], 'username': u['username'],
                        'email': u['email'], 'bio': u.get('bio'), 'country': u.get('country'),
                        'profile_picture': get_full_image_url(u.get('profile_picture'), DEFAULT_AVATAR),
                        'is_verified': bool(u['is_verified']), 'is_banned': bool(u.get('is_banned', False)),
                        'is_admin_deleted': bool(u.get('is_admin_deleted', False)),
                        'admin_deleted_at': u['admin_deleted_at'].isoformat() if u['admin_deleted_at'] else None,
                        'admin_delete_reason': u.get('admin_delete_reason'),
                        'ban_reason': u.get('ban_reason'),
                        'banned_at': u['banned_at'].isoformat() if u.get('banned_at') else None,
                        'ban_expires_at': u['ban_expires_at'].isoformat() if u.get('ban_expires_at') else None,
                        'created_at': u['created_at'].isoformat() if u['created_at'] else None
                    },
                    'stories': update_list, 'total_stories': total_updates, 'total_likes': total_likes,
                    'total_reports': total_reports
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/users/<int:user_id>/ban", methods=["POST"])
def ban_user(user_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or 'Violation of community guidelines'
    duration_hours = data.get('duration_hours')
    duration_hours = int(duration_hours) if duration_hours else None

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, fullname, username, country FROM users WHERE id = %s",
                (user_id,)
            )
            user = cursor.fetchone()
            if not user:
                return jsonify({'success': False, 'message': 'User not found'}), 404
            user_country = user.get('country')

            expires_at = None
            if duration_hours:
                expires_at = datetime.now() + timedelta(hours=duration_hours)

            cursor.execute("""
                UPDATE users
                SET is_banned = 1,
                    ban_reason = %s,
                    banned_at = NOW(),
                    ban_expires_at = %s,
                    ban_issued_by = %s
                WHERE id = %s
            """, (reason, expires_at, admin.get('id'), user_id))

            if user_country:
                cursor.execute(
                    "UPDATE user_rankings SET position = NULL WHERE user_id = %s",
                    (user_id,)
                )
                _renumber_country_rankings(cursor, user_country)

            action = 'suspend' if duration_hours else 'ban'
            _log_ban_action(cursor, user_id, action, reason,
                            duration_hours, expires_at, admin.get('id'))

            # NOTE: deliberately NOT creating an in-app admin_action_notification
            # for bans — the user is blocked from logging in and can't see it.

            conn.commit()
            label = 'suspended' if duration_hours else 'banned'
            return jsonify({
                'success': True,
                'message': f'User {label}',
                'expires_at': expires_at.isoformat() if expires_at else None
            }), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/users/<int:user_id>/suspend", methods=["POST"])
def suspend_user(user_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    data = request.json or {}
    if not data.get('duration_hours'):
        return jsonify({'success': False, 'message': 'duration_hours required'}), 400
    return ban_user(user_id)

@admin_bp.route("/users/<int:user_id>/unban", methods=["POST"])
def unban_user(user_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or None

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT country FROM users WHERE id = %s", (user_id,))
            row = cursor.fetchone()
            user_country = row.get('country') if row else None

            cursor.execute("""
                UPDATE users
                SET is_banned = 0,
                    ban_expires_at = NULL
                WHERE id = %s
            """, (user_id,))

            if user_country:
                _renumber_country_rankings(cursor, user_country)

            _log_ban_action(cursor, user_id, 'unban', reason,
                            issued_by=admin.get('id'))
            _notify_admin_action(
                cursor, user_id, 'account_restored',
                reason=reason,
                message="Your account has been reinstated."
            )
            conn.commit()
            return jsonify({'success': True, 'message': 'User unbanned'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/users/<int:user_id>", methods=["DELETE"])
def delete_user(user_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or 'Account removed by moderation'

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT country FROM users WHERE id = %s", (user_id,))
            row = cursor.fetchone()
            user_country = row.get('country') if row else None

            cursor.execute("""
                UPDATE users
                SET is_admin_deleted = 1,
                    admin_deleted_at = NOW(),
                    admin_delete_reason = %s
                WHERE id = %s
            """, (reason, user_id))

            cursor.execute("""
                UPDATE updates
                SET is_admin_deleted = 1,
                    admin_deleted_at = NOW(),
                    admin_delete_reason = %s
                WHERE user_id = %s AND is_admin_deleted = 0
            """, (reason, user_id))

            if user_country:
                cursor.execute(
                    "UPDATE user_rankings SET position = NULL WHERE user_id = %s",
                    (user_id,)
                )
                _renumber_country_rankings(cursor, user_country)

            _log_ban_action(cursor, user_id, 'delete', reason,
                            issued_by=admin.get('id'))

            # NOTE: deliberately NOT creating an in-app admin_action_notification
            # for deletes — the user is blocked from logging in and can't see it.

            conn.commit()
            return jsonify({'success': True, 'message': 'User deleted'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/users/<int:user_id>/restore", methods=["POST"])
def restore_user(user_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT country FROM users WHERE id = %s", (user_id,))
            row = cursor.fetchone()
            user_country = row.get('country') if row else None

            cursor.execute("""
                UPDATE users
                SET is_admin_deleted = 0,
                    admin_deleted_at = NULL,
                    admin_delete_reason = NULL
                WHERE id = %s
            """, (user_id,))
            cursor.execute("""
                UPDATE updates
                SET is_admin_deleted = 0,
                    admin_deleted_at = NULL,
                    admin_delete_reason = NULL
                WHERE user_id = %s
            """, (user_id,))

            if user_country:
                _renumber_country_rankings(cursor, user_country)

            _log_ban_action(cursor, user_id, 'restore',
                            issued_by=admin.get('id'))

            # Account restore → notify (no image, dark gradient card)
            _notify_admin_action(
                cursor, user_id, 'account_restored',
                reason=None,
                message="Your account has been restored."
            )

            conn.commit()
            return jsonify({'success': True, 'message': 'User restored'}), 200
    finally:
        db.return_connection(conn)
