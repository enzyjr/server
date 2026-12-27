from flask import Blueprint, request, jsonify, session
from flask_socketio import SocketIO, emit, join_room, leave_room
from datetime import datetime, timedelta
from models.db import db
import services.storage_service as storage
from services.jwt_service import verify_token
import json
import base64
import uuid
import os

messages_bp = Blueprint("messages", __name__, url_prefix="/api/messages")

socketio = None
connected_users = {}

def init_socketio(socketio_instance):
    global socketio
    socketio = socketio_instance
    register_socket_events()
    print("✅ Socket.IO events registered for messages")

# ==========================================
# HELPERS
# ==========================================

def get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')

def get_full_image_url(image_path):
    if not image_path:
        return None
    if image_path.startswith('http'):
        return image_path
    if image_path.startswith('/static/'):
        return image_path
    if image_path.startswith('static/'):
        return f"/{image_path}"
    return f"/static/uploads/profile_pictures/{image_path.split('/')[-1]}"

def are_mutual_followers(cursor, user_a, user_b):
    try:
        cursor.execute("""
            SELECT 
                EXISTS(SELECT 1 FROM followers WHERE follower_id = %s AND following_id = %s) AS a,
                EXISTS(SELECT 1 FROM followers WHERE follower_id = %s AND following_id = %s) AS b
        """, (user_a, user_b, user_b, user_a))
        r = cursor.fetchone()
        return bool(r and r.get('a') and r.get('b'))
    except Exception as e:
        print(f"⚠️ are_mutual_followers failed ({e}); defaulting to allow.")
        return True

def check_can_message(cursor, sender_id, receiver_id):
    """Returns (ok: bool, reason: str). True iff sender is allowed to message receiver."""
    # Receiver gone (deleted account), banned or removed by an admin -> not available
    try:
        cursor.execute("SELECT is_banned, is_admin_deleted FROM users WHERE id = %s", (receiver_id,))
        _u = cursor.fetchone()
        if not _u or _u.get('is_banned') or _u.get('is_admin_deleted'):
            return False, 'User not available'
    except Exception as e:
        print(f"⚠️ availability check failed ({e}); continuing.")

    cursor.execute("""
        SELECT 1 FROM user_blocks
        WHERE (blocker_id = %s AND blocked_id = %s)
           OR (blocker_id = %s AND blocked_id = %s)
        LIMIT 1
    """, (sender_id, receiver_id, receiver_id, sender_id))
    if cursor.fetchone():
        return False, 'You can\'t message this user'

    cursor.execute("""
        SELECT message_privacy FROM user_settings WHERE user_id = %s
    """, (receiver_id,))
    row = cursor.fetchone()
    privacy = ((row or {}).get('message_privacy') or 'everyone').lower()

    if privacy == 'nobody':
        return False, 'This user does not accept messages'
    if privacy == 'friends':
        if not are_mutual_followers(cursor, sender_id, receiver_id):
            return False, 'You must be friends to message this user'

    return True, ''

def emit_presence(user_id, is_online):
    """
    Broadcast a user's presence to everyone, honouring their Online Badge
    setting: a user who hides their badge is always announced as offline.
    Uses socketio.emit, so it can also be called from other routes
    (e.g. when the user flips the Online Badge toggle in settings).
    """
    try:
        effective = bool(is_online)
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT COALESCE(show_online_status, 1) AS show_online "
                    "FROM user_settings WHERE user_id = %s",
                    (user_id,)
                )
                row = cursor.fetchone()
                if row is not None and not row.get('show_online'):
                    effective = False
        finally:
            db.return_connection(conn)

        if socketio is not None:
            socketio.emit('user_status', {'user_id': user_id, 'is_online': effective})
    except Exception as e:
        print(f"Error emitting presence: {e}")

# ==========================================
# GET CONVERSATIONS
# ==========================================

@messages_bp.route("/conversations", methods=["GET"])
def get_conversations():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                # Only count conversations that have at least one visible message
                # for THIS user (i.e. not soft-deleted for them).
                cursor.execute("""
                    SELECT 
                        c.id as conversation_id,
                        CASE 
                            WHEN c.user1_id = %s THEN c.user2_id
                            ELSE c.user1_id
                        END as friend_id,
                        u.fullname as friend_name,
                        u.username as friend_username,
                        u.profile_picture as friend_picture,
                        u.is_verified,
                        CASE
                            WHEN COALESCE(us_set.show_online_status, 1) = 1
                            THEN COALESCE(us.is_online, FALSE)
                            ELSE FALSE
                        END as is_online,
                        us.last_seen,
                        c.last_message,
                        c.last_message_time,
                        (SELECT COUNT(*) FROM messages m
                         WHERE m.conversation_id = c.id 
                         AND m.receiver_id = %s 
                         AND m.is_read = FALSE
                         AND m.deleted_for_receiver = 0) as unread_count,
                        (SELECT id FROM messages m
                         WHERE m.conversation_id = c.id
                         AND (
                            (m.sender_id = %s AND m.deleted_for_sender = 0)
                            OR (m.receiver_id = %s AND m.deleted_for_receiver = 0)
                         )
                         ORDER BY created_at DESC LIMIT 1) as last_message_id,
                        EXISTS(
                            SELECT 1 FROM user_blocks ub
                            WHERE (ub.blocker_id = %s AND ub.blocked_id = u.id)
                               OR (ub.blocker_id = u.id AND ub.blocked_id = %s)
                        ) as is_blocked
                    FROM conversations c
                    JOIN users u ON u.id = CASE 
                        WHEN c.user1_id = %s THEN c.user2_id
                        ELSE c.user1_id
                    END
                    LEFT JOIN user_status us ON u.id = us.user_id
                    LEFT JOIN user_settings us_set ON us_set.user_id = u.id
                    WHERE (c.user1_id = %s OR c.user2_id = %s)
                    ORDER BY c.last_message_time DESC
                """, (user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id, user_id))

                conversations = cursor.fetchall()
                result = []
                for conv in conversations:
                    is_blocked = bool(conv.get('is_blocked', 0))
                    is_online = bool(conv.get('is_online', 0)) and not is_blocked

                    # Skip conversations where the last visible message id is None
                    # (i.e. nothing visible for this user) — but keep if truly no messages exist yet.
                    if conv.get('last_message_id') is None:
                        # Check if there are ANY messages at all in the conversation
                        cursor.execute(
                            "SELECT COUNT(*) as cnt FROM messages WHERE conversation_id = %s",
                            (conv['conversation_id'],)
                        )
                        total = (cursor.fetchone() or {}).get('cnt', 0)
                        if total > 0:
                            # All messages hidden for this user — hide the conversation row entirely
                            continue

                    result.append({
                        'conversation_id': conv['conversation_id'],
                        'friend_id': conv['friend_id'],
                        'friend_name': conv['friend_name'],
                        'friend_username': conv['friend_username'],
                        'friend_picture': get_full_image_url(conv.get('friend_picture')),
                        'is_verified': bool(conv.get('is_verified', 0)),
                        'is_online': is_online,
                        'is_blocked': is_blocked,
                        'last_seen': conv['last_seen'].isoformat() if conv.get('last_seen') else None,
                        'last_message': conv.get('last_message', ''),
                        'last_message_time': conv['last_message_time'].isoformat() if conv.get('last_message_time') else None,
                        'unread_count': conv.get('unread_count', 0),
                        'last_message_id': conv.get('last_message_id')
                    })

                return jsonify({'success': True, 'conversations': result}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error getting conversations: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# BLOCKED USERS
# ==========================================

@messages_bp.route("/blocked-users", methods=["GET"])
def get_blocked_users():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT blocked_id AS uid FROM user_blocks WHERE blocker_id = %s
                    UNION
                    SELECT blocker_id AS uid FROM user_blocks WHERE blocked_id = %s
                """, (user_id, user_id))
                ids = [row['uid'] for row in cursor.fetchall()]
                return jsonify({'success': True, 'blocked_ids': ids}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error getting blocked users: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# CAN MESSAGE?
# ==========================================

@messages_bp.route("/can-message/<int:friend_id>", methods=["GET"])
def can_message(friend_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT
                        EXISTS(SELECT 1 FROM user_blocks WHERE blocker_id = %s AND blocked_id = %s) AS i_blocked_them,
                        EXISTS(SELECT 1 FROM user_blocks WHERE blocker_id = %s AND blocked_id = %s) AS they_blocked_me
                """, (user_id, friend_id, friend_id, user_id))
                row = cursor.fetchone() or {}
                i_blocked_them = bool(row.get('i_blocked_them'))
                they_blocked_me = bool(row.get('they_blocked_me'))

                ok, reason = check_can_message(cursor, user_id, friend_id)

                return jsonify({
                    'success': True,
                    'can': ok,
                    'reason': '' if ok else reason,
                    'i_blocked_them': i_blocked_them,
                    'they_blocked_me': they_blocked_me,
                    'mutual_block': i_blocked_them and they_blocked_me
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error checking can_message: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# GET MESSAGES WITH A SPECIFIC USER
#
# Visibility rules per message for the requesting user:
#   - If I'm the sender:  hidden iff deleted_for_sender = 1
#   - If I'm the receiver: hidden iff deleted_for_receiver = 1
#   - Hidden messages from the OTHER side that are READ become
#     placeholders:   "This message was deleted"
#   - Hidden messages from the OTHER side that are UNREAD
#     are hidden entirely (they never saw them, so no placeholder).
# ==========================================

@messages_bp.route("/conversation/<int:friend_id>", methods=["GET"])
def get_conversation_messages(friend_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id FROM conversations
                    WHERE (user1_id = %s AND user2_id = %s)
                    OR (user1_id = %s AND user2_id = %s)
                """, (user_id, friend_id, friend_id, user_id))
                conv = cursor.fetchone()

                if not conv:
                    return jsonify({'success': True, 'conversation_id': None,
                                    'friend': None, 'messages': []}), 200

                conversation_id = conv['id']

                cursor.execute("""
                    SELECT id, sender_id, receiver_id, message, image_url,
                           is_read, read_at, created_at,
                           deleted_for_sender, deleted_for_receiver
                    FROM messages
                    WHERE conversation_id = %s
                    ORDER BY created_at ASC
                    LIMIT 100
                """, (conversation_id,))
                raw_messages = cursor.fetchall()

                cursor.execute("""
                    SELECT 
                        u.id, u.fullname, u.username, u.profile_picture, u.is_verified,
                        CASE
                            WHEN COALESCE(us_set.show_online_status, 1) = 1
                            THEN COALESCE(us.is_online, FALSE)
                            ELSE FALSE
                        END as is_online,
                        us.last_seen
                    FROM users u
                    LEFT JOIN user_status us ON u.id = us.user_id
                    LEFT JOIN user_settings us_set ON us_set.user_id = u.id
                    WHERE u.id = %s
                """, (friend_id,))
                friend = cursor.fetchone()

                result = []
                for msg in raw_messages:
                    is_mine = int(msg['sender_id']) == int(user_id)
                    is_deleted_for_me = (
                        bool(msg['deleted_for_sender']) if is_mine else bool(msg['deleted_for_receiver'])
                    )
                    # Deleted for the OTHER side?
                    is_deleted_for_other = (
                        bool(msg['deleted_for_receiver']) if is_mine else bool(msg['deleted_for_sender'])
                    )

                    # Row visible to me at all?
                    if is_deleted_for_me:
                        # My own delete-for-me → completely hidden
                        if is_mine:
                            continue
                        # Their delete-for-me → I hide it entirely if I never read it,
                        # otherwise show placeholder
                        if not msg['is_read']:
                            continue
                        # Read → render placeholder
                        result.append({
                            'id': msg['id'],
                            'sender_id': msg['sender_id'],
                            'receiver_id': msg['receiver_id'],
                            'message': '',
                            'is_read': True,
                            'read_at': msg['read_at'].isoformat() if msg.get('read_at') else None,
                            'created_at': msg['created_at'].isoformat() if msg.get('created_at') else None,
                            'is_mine': False,
                            'deleted_placeholder': True
                        })
                        continue

                    # Row is visible to me. Did the other side delete it?
                    # If yes and I've seen it → placeholder for their message,
                    # or if it was MY message and THEY deleted their copy,
                    # nothing special for me — it's still my message.
                    if is_deleted_for_other and not is_mine:
                        # They deleted their own message but I hadn't read it? Hidden above.
                        # Already-read case handled above. Safety net:
                        result.append({
                            'id': msg['id'],
                            'sender_id': msg['sender_id'],
                            'receiver_id': msg['receiver_id'],
                            'message': '',
                            'is_read': True,
                            'read_at': msg['read_at'].isoformat() if msg.get('read_at') else None,
                            'created_at': msg['created_at'].isoformat() if msg.get('created_at') else None,
                            'is_mine': False,
                            'deleted_placeholder': True
                        })
                        continue

                    msg_data = {
                        'id': msg['id'],
                        'sender_id': msg['sender_id'],
                        'receiver_id': msg['receiver_id'],
                        'message': msg['message'] or '',
                        'is_read': bool(msg['is_read']),
                        'read_at': msg['read_at'].isoformat() if msg.get('read_at') else None,
                        'created_at': msg['created_at'].isoformat() if msg.get('created_at') else None,
                        'is_mine': is_mine,
                        'deleted_placeholder': False
                    }
                    if msg.get('image_url'):
                        msg_data['image'] = msg['image_url']
                    result.append(msg_data)

                return jsonify({
                    'success': True,
                    'conversation_id': conversation_id,
                    'friend': {
                        'id': friend['id'],
                        'fullname': friend['fullname'],
                        'username': friend['username'],
                        'profile_picture': get_full_image_url(friend.get('profile_picture')),
                        'is_verified': bool(friend.get('is_verified', 0)),
                        'is_online': bool(friend.get('is_online', 0)),
                        'last_seen': friend['last_seen'].isoformat() if friend.get('last_seen') else None
                    },
                    'messages': result
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error getting conversation: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# DELETE MESSAGE — "delete for me" always, "delete for everyone" only
# when the message has NOT been read yet AND it's mine.
# ==========================================

@messages_bp.route("/delete/<int:message_id>", methods=["POST"])
def delete_message_rest(message_id):
    """
    Body: { "scope": "me" | "everyone" }
      - "me"         → soft-delete for the caller only
      - "everyone"   → only allowed if caller is sender AND message.is_read = 0
    """
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        body = request.json or {}
        scope = (body.get('scope') or 'me').lower()
        if scope not in ('me', 'everyone'):
            return jsonify({'success': False, 'message': 'Invalid scope'}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, conversation_id, sender_id, receiver_id, is_read
                    FROM messages WHERE id = %s
                """, (message_id,))
                row = cursor.fetchone()
                if not row:
                    return jsonify({'success': False, 'message': 'Message not found'}), 404

                sender_id = int(row['sender_id'])
                receiver_id = int(row['receiver_id'])
                is_read = bool(row['is_read'])

                if int(user_id) not in (sender_id, receiver_id):
                    return jsonify({'success': False, 'message': 'Not your message'}), 403

                if scope == 'everyone':
                    if int(user_id) != sender_id:
                        return jsonify({'success': False, 'message': 'Only the sender can delete for everyone'}), 403
                    if is_read:
                        return jsonify({
                            'success': False,
                            'message': 'Message has already been read. Only "delete for me" is allowed.',
                            'fallback_scope': 'me'
                        }), 400
                    # Hard delete
                    cursor.execute("DELETE FROM messages WHERE id = %s", (message_id,))
                    conn.commit()
                    return jsonify({'success': True, 'scope': 'everyone'}), 200

                # scope == 'me' → soft delete for caller
                column = 'deleted_for_sender' if int(user_id) == sender_id else 'deleted_for_receiver'
                cursor.execute(f"UPDATE messages SET {column} = 1 WHERE id = %s", (message_id,))
                conn.commit()
                return jsonify({'success': True, 'scope': 'me'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error deleting message: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# SEND MESSAGE (REST fallback)
# ==========================================

@messages_bp.route("/send", methods=["POST"])
def send_message_rest():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json
        friend_id = data.get('friend_id')
        message = (data.get('message') or '').strip()

        if not friend_id:
            return jsonify({'success': False, 'message': 'Friend ID required'}), 400
        if not message:
            return jsonify({'success': False, 'message': 'Message cannot be empty'}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                ok, reason = check_can_message(cursor, user_id, friend_id)
                if not ok:
                    return jsonify({'success': False, 'message': reason}), 403

                cursor.execute("""
                    SELECT id FROM conversations
                    WHERE (user1_id = %s AND user2_id = %s)
                    OR (user1_id = %s AND user2_id = %s)
                """, (user_id, friend_id, friend_id, user_id))
                conv = cursor.fetchone()

                if not conv:
                    cursor.execute("""
                        INSERT INTO conversations (user1_id, user2_id, last_message, last_message_time)
                        VALUES (%s, %s, %s, NOW())
                    """, (user_id, friend_id, message))
                    conn.commit()
                    conversation_id = cursor.lastrowid
                else:
                    conversation_id = conv['id']
                    cursor.execute("""
                        UPDATE conversations
                        SET last_message = %s, last_message_time = NOW()
                        WHERE id = %s
                    """, (message, conversation_id))
                    conn.commit()

                cursor.execute("""
                    INSERT INTO messages (conversation_id, sender_id, receiver_id, message, created_at)
                    VALUES (%s, %s, %s, %s, NOW())
                """, (conversation_id, user_id, friend_id, message))
                conn.commit()

                return jsonify({'success': True, 'message': 'Message sent',
                                'conversation_id': conversation_id}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error sending message: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# GET UNREAD COUNT (respects delete-for-me)
# ==========================================

@messages_bp.route("/unread-count", methods=["GET"])
def get_unread_count():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT COUNT(*) as count FROM messages
                    WHERE receiver_id = %s AND is_read = FALSE AND deleted_for_receiver = 0
                """, (user_id,))
                result = cursor.fetchone()
                return jsonify({'success': True, 'count': result['count'] if result else 0}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error getting unread count: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# USER STATUSES
# ==========================================

@messages_bp.route("/users/statuses", methods=["POST"])
def get_users_statuses():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        user_ids = data.get('user_ids', [])
        if not user_ids:
            return jsonify({'success': True, 'statuses': {}}), 200
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                placeholders = ','.join(['%s'] * len(user_ids))
                cursor.execute(f"""
                    SELECT us.user_id,
                           CASE WHEN COALESCE(s.show_online_status, 1) = 1
                                THEN us.is_online ELSE FALSE END AS is_online
                    FROM user_status us
                    LEFT JOIN user_settings s ON s.user_id = us.user_id
                    WHERE us.user_id IN ({placeholders})
                """, user_ids)
                rows = cursor.fetchall()
                statuses = {row['user_id']: bool(row['is_online']) for row in rows}
                for uid in user_ids:
                    statuses.setdefault(uid, False)
                return jsonify({'success': True, 'statuses': statuses}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error getting users statuses: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@messages_bp.route("/users/<int:target_id>/status", methods=["GET"])
def get_user_status(target_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT us.is_online, us.last_seen,
                           COALESCE(s.show_online_status, 1) AS show_online
                    FROM user_status us
                    LEFT JOIN user_settings s ON s.user_id = us.user_id
                    WHERE us.user_id = %s
                """, (target_id,))
                r = cursor.fetchone()
                if r:
                    online = bool(r['is_online']) if r.get('show_online') else False
                    return jsonify({'success': True, 'is_online': online,
                                    'last_seen': r['last_seen'].isoformat() if r.get('last_seen') else None}), 200
                return jsonify({'success': True, 'is_online': False, 'last_seen': None}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error getting user status: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

# ==========================================
# SOCKET.IO EVENTS
# ==========================================

def register_socket_events():
    global socketio, connected_users
    if socketio is None:
        print("⚠️ Socket.IO not initialized yet")
        return

    @socketio.on('connect')
    def handle_connect():
        print(f"🔌 Client connected: {request.sid}")

    @socketio.on('disconnect')
    def handle_disconnect():
        user_id = session.get('user_id')
        print(f"🔌 Client disconnected: {request.sid}, user: {user_id}")
        if not user_id:
            return
        if user_id in connected_users:
            connected_users[user_id].discard(request.sid)
            if connected_users[user_id]:
                print(f"👤 User {user_id} still has {len(connected_users[user_id])} active sockets")
                return
            del connected_users[user_id]

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    UPDATE user_status SET is_online = FALSE, last_seen = NOW()
                    WHERE user_id = %s
                """, (user_id,))
                conn.commit()
        except Exception as e:
            print(f"Error updating offline status: {e}")
        finally:
            db.return_connection(conn)

        emit_presence(user_id, False)
        print(f"👤 User {user_id} is now offline")

    @socketio.on('authenticate')
    def handle_authenticate(data):
        token = (data or {}).get('token')
        if not token:
            emit('auth_error', {'message': 'No token provided'}); return
        user_data = verify_token(token)
        if not user_data:
            emit('auth_error', {'message': 'Invalid token'}); return
        user_id = user_data.get('id')
        if not user_id:
            emit('auth_error', {'message': 'Invalid user ID'}); return

        session['user_id'] = user_id
        connected_users.setdefault(user_id, set()).add(request.sid)
        join_room(f"user_{user_id}")

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO user_status (user_id, is_online, last_seen)
                    VALUES (%s, TRUE, NOW())
                    ON DUPLICATE KEY UPDATE is_online = TRUE, last_seen = NOW()
                """, (user_id,))
                conn.commit()
        except Exception as e:
            print(f"Error updating online status: {e}")
        finally:
            db.return_connection(conn)

        emit_presence(user_id, True)
        emit('auth_success', {'message': 'Authenticated successfully', 'user_id': user_id})
        print(f"✅ User {user_id} authenticated and online (socket: {request.sid})")

    @socketio.on('send_message')
    def handle_send_message(data):
        user_id = session.get('user_id')
        if not user_id:
            emit('error', {'message': 'Unauthorized'}); return
        friend_id = (data or {}).get('friend_id')
        message = ((data or {}).get('message') or '').strip()
        if not friend_id:
            emit('error', {'message': 'Friend ID required'}); return
        if not message:
            emit('error', {'message': 'Message cannot be empty'}); return

        now = datetime.utcnow()
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                ok, reason = check_can_message(cursor, user_id, friend_id)
                if not ok:
                    emit('error', {'message': reason})
                    return

                cursor.execute("""
                    SELECT id FROM conversations
                    WHERE (user1_id = %s AND user2_id = %s)
                    OR (user1_id = %s AND user2_id = %s)
                """, (user_id, friend_id, friend_id, user_id))
                conv = cursor.fetchone()

                if not conv:
                    cursor.execute("""
                        INSERT INTO conversations (user1_id, user2_id, last_message, last_message_time)
                        VALUES (%s, %s, %s, %s)
                    """, (user_id, friend_id, message, now))
                    conn.commit()
                    conversation_id = cursor.lastrowid
                else:
                    conversation_id = conv['id']
                    cursor.execute("""
                        UPDATE conversations SET last_message = %s, last_message_time = %s
                        WHERE id = %s
                    """, (message, now, conversation_id))
                    conn.commit()

                cursor.execute("""
                    INSERT INTO messages (conversation_id, sender_id, receiver_id, message, created_at)
                    VALUES (%s, %s, %s, %s, %s)
                """, (conversation_id, user_id, friend_id, message, now))
                conn.commit()
                message_id = cursor.lastrowid

                cursor.execute("SELECT id, fullname, username, profile_picture FROM users WHERE id = %s", (user_id,))
                sender = cursor.fetchone()

                message_data = {
                    'id': message_id, 'conversation_id': conversation_id,
                    'sender_id': user_id, 'receiver_id': friend_id,
                    'message': message, 'is_read': False,
                    'created_at': now.isoformat(),
                    'sender_name': sender['fullname'],
                    'sender_username': sender['username'],
                    'sender_picture': get_full_image_url(sender.get('profile_picture'))
                }

                emit('message_sent', {'success': True, 'message': message_data}, room=request.sid)
                emit('new_message', {'success': True, 'message': message_data}, room=f"user_{friend_id}")
                emit('conversation_update', {'friend_id': friend_id, 'last_message': message,
                                             'last_message_time': now.isoformat()}, room=f"user_{user_id}")
                emit('conversation_update', {'friend_id': user_id, 'last_message': message,
                                             'last_message_time': now.isoformat()}, room=f"user_{friend_id}")
        except Exception as e:
            print(f"Error sending message via socket: {e}")
            emit('error', {'message': str(e)})
        finally:
            db.return_connection(conn)

    @socketio.on('send_image')
    def handle_send_image(data):
        user_id = session.get('user_id')
        if not user_id:
            emit('error', {'message': 'Unauthorized'}); return
        friend_id = (data or {}).get('friend_id')
        image_data = (data or {}).get('image')
        message_text = ((data or {}).get('message') or '').strip()
        if not friend_id:
            emit('error', {'message': 'Friend ID required'}); return
        if not image_data:
            emit('error', {'message': 'Image data required'}); return

        try:
            if ',' in image_data:
                image_data = image_data.split(',')[1]
            image_bytes = base64.b64decode(image_data)

            filename = f"msg_{uuid.uuid4().hex[:8]}_{datetime.now().strftime('%Y%m%d%H%M%S')}.jpg"
            image_url = storage.save(image_bytes, 'messages', filename)

            now = datetime.utcnow()
            conn = db.get_connection()
            try:
                with conn.cursor() as cursor:
                    ok, reason = check_can_message(cursor, user_id, friend_id)
                    if not ok:
                        emit('error', {'message': reason})
                        return

                    cursor.execute("""
                        SELECT id FROM conversations
                        WHERE (user1_id = %s AND user2_id = %s)
                        OR (user1_id = %s AND user2_id = %s)
                    """, (user_id, friend_id, friend_id, user_id))
                    conv = cursor.fetchone()

                    if not conv:
                        cursor.execute("""
                            INSERT INTO conversations (user1_id, user2_id, last_message, last_message_time)
                            VALUES (%s, %s, %s, %s)
                        """, (user_id, friend_id, '📷 Photo', now))
                        conn.commit()
                        conversation_id = cursor.lastrowid
                    else:
                        conversation_id = conv['id']
                        cursor.execute("""
                            UPDATE conversations SET last_message = %s, last_message_time = %s
                            WHERE id = %s
                        """, ('📷 Photo', now, conversation_id))
                        conn.commit()

                    cursor.execute("""
                        INSERT INTO messages (conversation_id, sender_id, receiver_id, message, image_url, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s)
                    """, (conversation_id, user_id, friend_id, message_text, image_url, now))
                    conn.commit()
                    message_id = cursor.lastrowid

                    cursor.execute("SELECT id, fullname, username, profile_picture FROM users WHERE id = %s", (user_id,))
                    sender = cursor.fetchone()

                    message_data = {
                        'id': message_id, 'conversation_id': conversation_id,
                        'sender_id': user_id, 'receiver_id': friend_id,
                        'message': message_text, 'image': image_url,
                        'is_read': False, 'created_at': now.isoformat(),
                        'sender_name': sender['fullname'],
                        'sender_username': sender['username'],
                        'sender_picture': get_full_image_url(sender.get('profile_picture'))
                    }

                    emit('message_sent', {'success': True, 'message': message_data}, room=request.sid)
                    emit('new_message', {'success': True, 'message': message_data}, room=f"user_{friend_id}")
                    emit('conversation_update', {'friend_id': friend_id, 'last_message': '📷 Photo',
                                                 'last_message_time': now.isoformat()}, room=f"user_{user_id}")
                    emit('conversation_update', {'friend_id': user_id, 'last_message': '📷 Photo',
                                                 'last_message_time': now.isoformat()}, room=f"user_{friend_id}")
            finally:
                db.return_connection(conn)
        except Exception as e:
            print(f"Error sending image: {e}")
            import traceback; traceback.print_exc()
            emit('error', {'message': str(e)})

    @socketio.on('mark_read')
    def handle_mark_read(data):
        user_id = session.get('user_id')
        if not user_id:
            emit('error', {'message': 'Unauthorized'}); return
        friend_id = (data or {}).get('friend_id')
        if not friend_id:
            emit('error', {'message': 'Friend ID required'}); return

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id FROM conversations
                    WHERE (user1_id = %s AND user2_id = %s)
                    OR (user1_id = %s AND user2_id = %s)
                """, (user_id, friend_id, friend_id, user_id))
                conv = cursor.fetchone()
                if not conv:
                    return

                cursor.execute("""
                    SELECT id FROM messages
                    WHERE conversation_id = %s AND receiver_id = %s AND is_read = FALSE
                    AND deleted_for_receiver = 0
                """, (conv['id'], user_id))
                message_ids = [row['id'] for row in cursor.fetchall()]
                if not message_ids:
                    return

                cursor.execute("""
                    UPDATE messages SET is_read = TRUE, read_at = NOW()
                    WHERE conversation_id = %s AND receiver_id = %s AND is_read = FALSE
                    AND deleted_for_receiver = 0
                """, (conv['id'], user_id))
                conn.commit()

                emit('messages_read', {
                    'conversation_id': conv['id'],
                    'reader_id': user_id,
                    'friend_id': friend_id,
                    'message_ids': message_ids
                }, room=f"user_{friend_id}")
        except Exception as e:
            print(f"Error marking messages as read: {e}")
        finally:
            db.return_connection(conn)

    # ---------- DELETE MESSAGE (socket) ----------
    @socketio.on('delete_message')
    def handle_delete_message(data):
        """
        data: { message_id: int, scope: 'me' | 'everyone' }
        """
        user_id = session.get('user_id')
        if not user_id:
            emit('error', {'message': 'Unauthorized'}); return
        message_id = (data or {}).get('message_id')
        scope = ((data or {}).get('scope') or 'me').lower()
        if not message_id:
            emit('error', {'message': 'Message ID required'}); return
        if scope not in ('me', 'everyone'):
            emit('error', {'message': 'Invalid scope'}); return

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, conversation_id, sender_id, receiver_id, is_read
                    FROM messages WHERE id = %s
                """, (message_id,))
                row = cursor.fetchone()
                if not row:
                    emit('error', {'message': 'Message not found'}); return

                sender_id = int(row['sender_id'])
                receiver_id = int(row['receiver_id'])
                is_read = bool(row['is_read'])

                if int(user_id) not in (sender_id, receiver_id):
                    emit('error', {'message': 'Not your message'}); return

                conversation_id = row['conversation_id']
                other_user_id = receiver_id if int(user_id) == sender_id else sender_id

                if scope == 'everyone':
                    if int(user_id) != sender_id:
                        emit('error', {'message': 'Only the sender can delete for everyone'}); return
                    if is_read:
                        emit('error', {
                            'message': 'Message has already been read. Only "delete for me" is allowed.',
                            'fallback_scope': 'me',
                            'message_id': message_id
                        })
                        return
                    cursor.execute("DELETE FROM messages WHERE id = %s", (message_id,))
                    conn.commit()
                    # Both users receive a hard-delete event
                    payload = {'message_id': message_id, 'conversation_id': conversation_id, 'scope': 'everyone'}
                    emit('message_deleted', payload, room=f"user_{user_id}")
                    emit('message_deleted', payload, room=f"user_{other_user_id}")
                    return

                # scope == 'me' → soft delete for caller
                column = 'deleted_for_sender' if int(user_id) == sender_id else 'deleted_for_receiver'
                cursor.execute(f"UPDATE messages SET {column} = 1 WHERE id = %s", (message_id,))
                conn.commit()

                # For the caller: they should just remove the message from their view.
                payload_me = {
                    'message_id': message_id,
                    'conversation_id': conversation_id,
                    'scope': 'me'
                }
                emit('message_deleted', payload_me, room=f"user_{user_id}")

                # For the OTHER user:
                #   - If they hadn't read it yet → they shouldn't see anything; but if
                #     they already loaded it, they'll just keep it (server-side they'll
                #     still see it since their deleted_for_X = 0).
                #   - If they HAD read it → we want their client to turn it into a
                #     placeholder. So we emit a soft signal.
                if is_read:
                    emit('message_soft_deleted',
                         {'message_id': message_id, 'conversation_id': conversation_id},
                         room=f"user_{other_user_id}")
        except Exception as e:
            print(f"Error deleting message: {e}")
            emit('error', {'message': str(e)})
        finally:
            db.return_connection(conn)

    @socketio.on('typing')
    def handle_typing(data):
        user_id = session.get('user_id')
        if not user_id:
            return
        friend_id = (data or {}).get('friend_id')
        is_typing = (data or {}).get('is_typing', False)
        if friend_id:
            emit('user_typing', {'user_id': user_id, 'is_typing': is_typing},
                 room=f"user_{friend_id}")

    print("✅ All Socket.IO event handlers registered")


print("✅ messages_routes.py loaded") 