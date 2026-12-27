"""Comments (stored as replies) on an update: list, post, like, delete."""

from flask import request, jsonify
import uuid
import base64
from models.db import db
import services.storage_service as storage
from routes.notification_helper import create_reply_notification
from services.interest_service import record_interaction
from routes.update_common import _utc_iso, extract_mentions, fire_mention_notifications, get_user_id_from_request, update_bp


MAX_REPLY_IMAGE_BYTES = 8 * 1024 * 1024

def _save_reply_image_from_base64(image_data, user_id):
    if not image_data:
        raise ValueError('Empty image')
    if ',' in image_data:
        image_data = image_data.split(',', 1)[1]
    try:
        raw = base64.b64decode(image_data)
    except Exception:
        raise ValueError('Invalid image data')
    if len(raw) > MAX_REPLY_IMAGE_BYTES:
        raise ValueError('Image too large (max 8MB)')
    filename = f"reply_{user_id}_{uuid.uuid4().hex[:10]}.jpg"
    return storage.save(raw, 'reply_pictures', filename)

_replies_schema_cache = None

def _get_replies_schema():
    global _replies_schema_cache
    if _replies_schema_cache is not None:
        return _replies_schema_cache
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SHOW COLUMNS FROM replies")
            rows = cursor.fetchall()
            cols = {row['Field'] for row in rows}
    finally:
        db.return_connection(conn)
    text_field = None
    for c in ('reply', 'message', 'text', 'content', 'body', 'comment'):
        if c in cols:
            text_field = c
            break
    created_col = None
    for c in ('created_at', 'created', 'timestamp', 'date'):
        if c in cols:
            created_col = c
            break
    _replies_schema_cache = {
        'columns': cols,
        'text_field': text_field or 'message',
        'created_col': created_col,
        'has_reply_id': 'reply_id' in cols,
        'has_reply_to': 'reply_to' in cols,
        'has_image': 'image_url' in cols,
        'has_sticker': 'sticker' in cols,
    }
    return _replies_schema_cache

@update_bp.route("/update/<int:update_id>/sheet-replies", methods=["GET"])
@update_bp.route("/story/<int:update_id>/sheet-replies", methods=["GET"])   # old URL, kept for existing apps
def get_sheet_replies(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, user_id FROM updates
                    WHERE id = %s
                      AND (fixed = 1 OR expires_at > NOW() OR expires_at IS NULL)
                      AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
                """, (update_id,))
                update = cursor.fetchone()
                if not update:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404
                schema = _get_replies_schema()
                text_f = schema['text_field']
                created_f = schema['created_col'] or 'created_at'
                has_reply_id = schema['has_reply_id']
                has_reply_to = schema['has_reply_to']
                has_image = schema['has_image']
                has_sticker = schema['has_sticker']
                reply_id_select = "r.reply_id AS reply_id" if has_reply_id else "NULL AS reply_id"
                reply_to_select = "r.reply_to AS reply_to" if has_reply_to else "NULL AS reply_to"
                image_select = "r.image_url AS image_url" if has_image else "NULL AS image_url"
                sticker_select = "r.sticker AS sticker" if has_sticker else "NULL AS sticker"
                child_count_expr = (
                    "(SELECT COUNT(*) FROM replies r2 WHERE r2.reply_id = r.id AND (r2.is_deleted IS NULL OR r2.is_deleted = 0)) AS child_count"
                    if has_reply_id else "0 AS child_count"
                )
                like_count_expr = "(SELECT COUNT(*) FROM reply_likes rl WHERE rl.reply_id = r.id) AS like_count"
                is_liked_expr = """EXISTS(SELECT 1 FROM reply_likes rl WHERE rl.reply_id = r.id AND rl.user_id = %s) AS is_liked"""
                cursor.execute(f"""
                    SELECT r.id, r.user_id, r.{text_f} AS reply,
                        {reply_id_select}, {reply_to_select},
                        {image_select}, {sticker_select},
                        r.{created_f} AS created_at,
                        {child_count_expr}, {like_count_expr}, {is_liked_expr},
                        u.fullname, u.username, u.profile_picture
                    FROM replies r
                    JOIN users u ON u.id = r.user_id
                    WHERE r.story_id = %s AND (r.is_deleted IS NULL OR r.is_deleted = 0)
                """, (user_id, update_id))
                rows = cursor.fetchall()
                flat = []
                for row in rows:
                    flat.append({
                        'id': row['id'], 'user_id': row['user_id'],
                        'reply': row['reply'] or '',
                        'reply_id': row.get('reply_id'),
                        'reply_to': row.get('reply_to'),
                        'image_url': row.get('image_url'),
                        'sticker': row.get('sticker'),
                        'created_at': _utc_iso(row.get('created_at')),
                        'like_count': int(row.get('like_count') or 0),
                        'is_liked': bool(row.get('is_liked')),
                        'child_count': int(row.get('child_count') or 0),
                        'user': {
                            'id': row['user_id'],
                            'fullname': row.get('fullname') or '',
                            'username': row.get('username') or '',
                            'profile_picture': row.get('profile_picture') or None,
                        }
                    })
                def _sort_key(x):
                    return (-x.get('like_count', 0), x.get('created_at') or '', x['id'])
                flat.sort(key=_sort_key)
                return jsonify({
                    'success': True, 'total': len(flat),
                    'replies': flat,
                    'story_owner_id': update['user_id']
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print("Error in get_sheet_replies:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/<int:update_id>/sheet-replies", methods=["POST"])
@update_bp.route("/story/<int:update_id>/sheet-replies", methods=["POST"])   # old URL, kept for existing apps
def post_sheet_reply(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        text = (data.get('reply') or data.get('message') or data.get('text') or '').strip()
        reply_id_val = data.get('reply_id') or data.get('parent_id')
        reply_to_val = (data.get('reply_to') or '').strip() or None
        image_data = data.get('image') or None
        sticker = (data.get('sticker') or '').strip() or None

        if not text and not image_data and not sticker:
            return jsonify({'success': False, 'message': 'Reply cannot be empty'}), 400
        if len(text) > 500:
            return jsonify({'success': False, 'message': 'Reply too long'}), 400

        try:
            reply_id_val = int(reply_id_val) if reply_id_val else None
        except (ValueError, TypeError):
            reply_id_val = None

        saved_image_url = None
        if image_data:
            try:
                saved_image_url = _save_reply_image_from_base64(image_data, user_id)
            except ValueError as ve:
                return jsonify({'success': False, 'message': str(ve)}), 400

        mention_usernames = extract_mentions(text)

        update_row = None
        reply_row = None
        new_reply_id = None
        actor_fullname = 'Someone'
        direct_parent_user_id = None

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, user_id, image_url FROM updates
                    WHERE id = %s
                      AND (fixed = 1 OR expires_at > NOW() OR expires_at IS NULL)
                      AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
                """, (update_id,))
                update_row = cursor.fetchone()
                if not update_row:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404

                schema = _get_replies_schema()
                text_f = schema['text_field']
                created_f = schema['created_col'] or 'created_at'
                has_reply_id = schema['has_reply_id']
                has_reply_to = schema['has_reply_to']
                has_image = schema['has_image']
                has_sticker = schema['has_sticker']

                if reply_id_val and has_reply_id:
                    cursor.execute(
                        "SELECT id, user_id, reply_id FROM replies WHERE id = %s AND story_id = %s",
                        (reply_id_val, update_id)
                    )
                    parent = cursor.fetchone()
                    if not parent:
                        reply_id_val = None
                    else:
                        direct_parent_user_id = parent['user_id']
                        if not reply_to_val:
                            cursor.execute("SELECT username FROM users WHERE id = %s", (parent['user_id'],))
                            pu = cursor.fetchone()
                            if pu:
                                reply_to_val = pu['username']
                        root_id = parent['id']
                        current_parent = parent.get('reply_id')
                        max_walk = 20
                        while current_parent and max_walk > 0:
                            cursor.execute(
                                "SELECT id, reply_id FROM replies WHERE id = %s AND story_id = %s",
                                (current_parent, update_id)
                            )
                            anc = cursor.fetchone()
                            if not anc:
                                break
                            root_id = anc['id']
                            current_parent = anc.get('reply_id')
                            max_walk -= 1
                        reply_id_val = root_id

                insert_cols = ['story_id', 'user_id', text_f]
                insert_vals = [update_id, user_id, text]
                if has_reply_id:
                    insert_cols.append('reply_id'); insert_vals.append(reply_id_val)
                if has_reply_to:
                    insert_cols.append('reply_to'); insert_vals.append(reply_to_val)
                if has_image:
                    insert_cols.append('image_url'); insert_vals.append(saved_image_url)
                if has_sticker:
                    insert_cols.append('sticker'); insert_vals.append(sticker)

                placeholders = ', '.join(['%s'] * len(insert_vals))
                cols_sql = ', '.join(insert_cols)
                cursor.execute(
                    f"INSERT INTO replies ({cols_sql}) VALUES ({placeholders})",
                    tuple(insert_vals)
                )
                conn.commit()
                new_reply_id = cursor.lastrowid

                try:
                    record_interaction(user_id, update_id, 'reply')
                except Exception:
                    pass

                reply_id_select = "r.reply_id AS reply_id" if has_reply_id else "NULL AS reply_id"
                reply_to_select = "r.reply_to AS reply_to" if has_reply_to else "NULL AS reply_to"
                image_select = "r.image_url AS image_url" if has_image else "NULL AS image_url"
                sticker_select = "r.sticker AS sticker" if has_sticker else "NULL AS sticker"
                created_select = f"r.{created_f} AS created_at"

                cursor.execute(f"""
                    SELECT r.id, r.user_id, r.{text_f} AS reply,
                        {reply_id_select}, {reply_to_select},
                        {image_select}, {sticker_select}, {created_select},
                        u.fullname, u.username, u.profile_picture
                    FROM replies r
                    JOIN users u ON u.id = r.user_id
                    WHERE r.id = %s
                """, (new_reply_id,))
                reply_row = cursor.fetchone()

                if reply_row:
                    actor_fullname = (reply_row.get('fullname')
                                      or reply_row.get('username')
                                      or 'Someone')
        finally:
            db.return_connection(conn)

        update_notification_created = False
        update_owner_id = update_row['user_id'] if update_row else None
        if update_row and reply_row and int(update_owner_id) != int(user_id):
            try:
                update_notification_created = create_reply_notification(
                    user_id=update_owner_id,
                    actor_id=user_id,
                    update_id=update_id,
                    reply_id=new_reply_id,
                    message=f"{actor_fullname} replied to your story",
                    image_url=update_row.get('image_url'),
                    source='story'
                )
            except Exception as notif_err:
                print(f"❌ [REPLY-NOTIF] failed: {notif_err}")

        parent_notification_created = False
        if (direct_parent_user_id
                and int(direct_parent_user_id) != int(user_id)
                and (not update_owner_id or int(direct_parent_user_id) != int(update_owner_id))):
            try:
                parent_notification_created = create_reply_notification(
                    user_id=direct_parent_user_id,
                    actor_id=user_id,
                    update_id=update_id,
                    reply_id=new_reply_id,
                    message=f"{actor_fullname} replied to your reply",
                    image_url=update_row.get('image_url') if update_row else None,
                    source='reply'
                )
            except Exception as notif_err:
                print(f"❌ [REPLY-OF-REPLY-NOTIF] failed: {notif_err}")

        mention_stats = (0, 0)
        if mention_usernames:
            exclude_ids = []
            if update_owner_id:
                exclude_ids.append(int(update_owner_id))
            if direct_parent_user_id:
                exclude_ids.append(int(direct_parent_user_id))
            mention_stats = fire_mention_notifications(
                usernames=mention_usernames,
                actor_id=user_id,
                update_id=update_id,
                actor_name=actor_fullname,
                update_image_url=update_row.get('image_url') if update_row else None,
                reply_id=new_reply_id,
                source='reply',
                exclude_ids=exclude_ids,
            )

        return jsonify({
            'success': True,
            'message': 'Reply posted',
            'reply': {
                'id': reply_row['id'],
                'reply': reply_row['reply'] or '',
                'reply_id': reply_row.get('reply_id'),
                'reply_to': reply_row.get('reply_to'),
                'image_url': reply_row.get('image_url'),
                'sticker': reply_row.get('sticker'),
                'created_at': _utc_iso(reply_row.get('created_at')),
                'like_count': 0, 'is_liked': False, 'child_count': 0,
                'user': {
                    'id': reply_row['user_id'],
                    'fullname': reply_row.get('fullname') or '',
                    'username': reply_row.get('username') or '',
                    'profile_picture': reply_row.get('profile_picture') or None,
                }
            },
            'notification_created': update_notification_created,
            'parent_notification_created': parent_notification_created,
            'mentioned_count': mention_stats[0],
        }), 200
    except Exception as e:
        print("Error in post_sheet_reply:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/reply/<int:reply_id>/like", methods=["POST"])
@update_bp.route("/story/reply/<int:reply_id>/like", methods=["POST"])   # old URL, kept for existing apps
def like_reply(reply_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT r.id, r.user_id, r.story_id, s.image_url AS story_image_url
                FROM replies r
                LEFT JOIN updates s ON s.id = r.story_id
                WHERE r.id = %s AND (r.is_deleted IS NULL OR r.is_deleted = 0)
            """, (reply_id,))
            reply = cursor.fetchone()
            if not reply:
                return jsonify({'success': False, 'message': 'Reply not found'}), 404

            cursor.execute(
                "SELECT id FROM reply_likes WHERE reply_id = %s AND user_id = %s",
                (reply_id, user_id)
            )
            if cursor.fetchone():
                return jsonify({'success': True, 'message': 'Already liked',
                                'is_liked': True}), 200

            cursor.execute(
                "INSERT INTO reply_likes (reply_id, user_id) VALUES (%s, %s)",
                (reply_id, user_id)
            )
            conn.commit()

            cursor.execute(
                "SELECT COUNT(*) AS c FROM reply_likes WHERE reply_id = %s",
                (reply_id,)
            )
            like_count = int(cursor.fetchone()['c'] or 0)

            cursor.execute("SELECT fullname, username FROM users WHERE id = %s", (user_id,))
            actor = cursor.fetchone()
            actor_name = (actor['fullname'] if actor and actor.get('fullname')
                          else (actor['username'] if actor else 'Someone'))

        if reply['user_id'] != user_id:
            try:
                from routes.notification_helper import create_reply_like_notification
                create_reply_like_notification(
                    user_id=reply['user_id'],
                    actor_id=user_id,
                    update_id=reply.get('story_id'),
                    reply_id=reply_id,
                    message=f"{actor_name} liked your reply",
                    image_url=reply.get('story_image_url'),
                )
            except Exception as notif_err:
                print(f"❌ [REPLY-LIKE-NOTIF] dispatch failed: {notif_err}")

        return jsonify({'success': True, 'message': 'Liked',
                        'like_count': like_count, 'is_liked': True}), 200
    except Exception as e:
        print("Error in like_reply:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/reply/<int:reply_id>/unlike", methods=["POST"])
@update_bp.route("/story/reply/<int:reply_id>/unlike", methods=["POST"])   # old URL, kept for existing apps
def unlike_reply(reply_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("DELETE FROM reply_likes WHERE reply_id = %s AND user_id = %s",
                           (reply_id, user_id))
            conn.commit()
            cursor.execute("SELECT COUNT(*) AS c FROM reply_likes WHERE reply_id = %s", (reply_id,))
            like_count = int(cursor.fetchone()['c'] or 0)
        return jsonify({'success': True, 'message': 'Unliked',
                        'like_count': like_count, 'is_liked': False}), 200
    except Exception as e:
        print("Error in unlike_reply:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/reply/<int:reply_id>", methods=["DELETE"])
@update_bp.route("/story/reply/<int:reply_id>", methods=["DELETE"])   # old URL, kept for existing apps
def delete_reply(reply_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, user_id, story_id
                    FROM replies
                    WHERE id = %s AND (is_deleted IS NULL OR is_deleted = 0)
                """, (reply_id,))
                reply = cursor.fetchone()
                if not reply:
                    return jsonify({'success': False, 'message': 'Reply not found'}), 404
                if int(reply['user_id']) != int(user_id):
                    return jsonify({'success': False, 'message': 'Not your reply'}), 403

                cursor.execute("UPDATE replies SET is_deleted = 1 WHERE id = %s", (reply_id,))
                conn.commit()
            return jsonify({'success': True, 'message': 'Reply deleted'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print("Error in delete_reply:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500
