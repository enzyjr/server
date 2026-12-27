"""Settings: notification and privacy options, online badge, blocked users."""

from flask import request, jsonify
from models.db import db
from routes.settings_common import ensure_settings_columns, fresh_connection, get_user_id_from_request, settings_bp


SETTINGS_SELECT = """
    SELECT id, user_id, email, is_private, two_factor, notifications,
           notify_likes, notify_followers, notify_updates, notify_replies,
           notify_tags, notify_mentions, notify_new_story,
           show_online_status, message_privacy,
           created_at, updated_at
    FROM user_settings
    WHERE user_id = %s
"""

SETTINGS_INSERT_DEFAULT = """
    INSERT INTO user_settings (user_id, email, is_private, two_factor, notifications,
                               notify_likes, notify_followers, notify_updates, notify_replies,
                               notify_tags, notify_mentions, notify_new_story,
                               show_online_status, message_privacy)
    SELECT id, email, 0, 0, 0, 1, 1, 1, 1, 1, 1, 1, 1, 'everyone'
    FROM users
    WHERE id = %s
"""

def serialize_settings(s):
    return {
        'id': s['id'],
        'user_id': s['user_id'],
        'email': s['email'],
        'is_private': bool(s['is_private']),
        'two_factor': bool(s['two_factor']),
        'notifications': bool(s['notifications']),
        'notify_likes': bool(s.get('notify_likes', 1)),
        'notify_followers': bool(s.get('notify_followers', 1)),
        'notify_updates': bool(s.get('notify_updates', 1)),
        'notify_replies': bool(s.get('notify_replies', 1)),
        'notify_tags': bool(s.get('notify_tags', 1)),
        'notify_mentions': bool(s.get('notify_mentions', 1)),
        'notify_new_story': bool(s.get('notify_new_story', 1)),
        'show_online_status': bool(s.get('show_online_status', 1)),
        'message_privacy': s.get('message_privacy', 'everyone'),
        'created_at': s['created_at'].isoformat() if s.get('created_at') else None,
        'updated_at': s['updated_at'].isoformat() if s.get('updated_at') else None
    }

@settings_bp.route("/settings", methods=["GET"])
def get_settings():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        ensure_settings_columns()

        conn = fresh_connection()
        with conn.cursor() as cursor:
            cursor.execute(SETTINGS_SELECT, (user_id,))
            settings = cursor.fetchone()

            if not settings:
                cursor.execute(SETTINGS_INSERT_DEFAULT, (user_id,))
                conn.commit()
                cursor.execute(SETTINGS_SELECT, (user_id,))
                settings = cursor.fetchone()

            response = jsonify({
                'success': True,
                'settings': serialize_settings(settings)
            })
            response.headers['Cache-Control'] = 'no-store'
            return response, 200

    except Exception as e:
        print("Error in get_settings:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings", methods=["PUT"])
def update_settings():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        allowed_fields = ['is_private', 'two_factor', 'notifications',
                          'notify_likes', 'notify_followers', 'notify_updates', 'notify_replies',
                          'notify_tags', 'notify_mentions', 'notify_new_story',
                          'show_online_status']
        update_fields = {}

        for field in allowed_fields:
            if field in data:
                update_fields[field] = 1 if data[field] else 0

        if not update_fields:
            return jsonify({'success': False, 'message': 'No valid fields to update'}), 400

        set_clause = ', '.join([f"{key} = %s" for key in update_fields.keys()])
        values = list(update_fields.values())
        values.append(user_id)

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM user_settings WHERE user_id = %s",
                (user_id,)
            )
            settings = cursor.fetchone()

            if not settings:
                cursor.execute(SETTINGS_INSERT_DEFAULT, (user_id,))
                conn.commit()

            cursor.execute(
                f"""
                UPDATE user_settings
                SET {set_clause}, updated_at = NOW()
                WHERE user_id = %s
                """,
                values
            )
            conn.commit()

            cursor.execute(SETTINGS_SELECT, (user_id,))
            updated_settings = cursor.fetchone()

            return jsonify({
                'success': True,
                'message': 'Settings updated successfully',
                'settings': serialize_settings(updated_settings)
            }), 200

    except Exception as e:
        print("Error in update_settings:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/online-badge", methods=["PUT"])
def toggle_online_badge():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        show_online = data.get('show_online_status', True)

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE user_settings SET show_online_status = %s, updated_at = NOW()
                WHERE user_id = %s
                """,
                (1 if show_online else 0, user_id)
            )
            conn.commit()

            return jsonify({
                'success': True,
                'message': 'Online status updated',
                'show_online_status': show_online
            }), 200
    except Exception as e:
        print("Error in toggle_online_badge:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/message-privacy", methods=["PUT"])
def update_message_privacy():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        privacy = data.get('message_privacy', 'everyone')

        if privacy not in ['everyone', 'friends']:
            return jsonify({'success': False, 'message': 'Invalid privacy setting'}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE user_settings SET message_privacy = %s, updated_at = NOW()
                WHERE user_id = %s
                """,
                (privacy, user_id)
            )
            conn.commit()

            return jsonify({
                'success': True,
                'message': 'Message privacy updated',
                'message_privacy': privacy
            }), 200
    except Exception as e:
        print("Error in update_message_privacy:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/blocked-users", methods=["GET"])
def get_blocked_users():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = fresh_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT
                    ub.id,
                    ub.blocked_id,
                    ub.created_at,
                    u.fullname,
                    u.username,
                    u.profile_picture
                FROM user_blocks ub
                JOIN users u ON ub.blocked_id = u.id
                WHERE ub.blocker_id = %s
                ORDER BY ub.created_at DESC
            """, (user_id,))

            blocked = cursor.fetchall()

            result = []
            for b in blocked:
                result.append({
                    'id': b['id'],
                    'blocked_id': b['blocked_id'],
                    'fullname': b['fullname'],
                    'username': b['username'],
                    'profile_picture': b.get('profile_picture'),
                    'blocked_at': b['created_at'].isoformat() if b['created_at'] else None
                })

            return jsonify({
                'success': True,
                'blocked_users': result,
                'total': len(result)
            }), 200
    except Exception as e:
        print("Error in get_blocked_users:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/unblock/<int:blocked_id>", methods=["POST"])
def unblock_user(blocked_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM user_blocks WHERE blocker_id = %s AND blocked_id = %s",
                (user_id, blocked_id)
            )
            conn.commit()

            return jsonify({
                'success': True,
                'message': 'User unblocked successfully'
            }), 200
    except Exception as e:
        print("Error in unblock_user:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500
