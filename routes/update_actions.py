"""Actions on an update: like, unlike, view, delete, viewers, not interested, report."""

from flask import request, jsonify
from models.db import db
from routes.notification_helper import create_like_notification
from services.interest_service import record_interaction
from services.daily_likes import settle_daily_likes
from routes.update_common import _account_state, _delete_update_files, _utc_iso, check_expired_updates, get_user_id_from_request, hard_delete_update, maybe_check_expired_updates, update_bp


ALLOWED_REPORT_REASONS = {'scam', 'fraud', 'porn', 'spam', 'harassment', 'other'}

def ensure_user_rankings(user_id, country):
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT user_id FROM user_rankings WHERE user_id = %s", (user_id,))
            if not cursor.fetchone():
                cursor.execute("""
                    INSERT INTO user_rankings (user_id, country, total_likes, position, ranking_dirty)
                    VALUES (%s, %s, 0, 999, 0)
                """, (user_id, country))
                conn.commit()
            return True
    except Exception as e:
        print(f"Error ensuring user_rankings: {e}")
        return False

def track_update_view(update_id, viewer_id):
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM update_views WHERE story_id = %s AND viewer_id = %s",
                (update_id, viewer_id)
            )
            if not cursor.fetchone():
                cursor.execute(
                    "INSERT INTO update_views (story_id, viewer_id) VALUES (%s, %s)",
                    (update_id, viewer_id)
                )
                conn.commit()
                return True
            return False
    except Exception as e:
        print(f"Error tracking story view: {e}")
        return False

@update_bp.route("/update/like/<int:update_id>", methods=["POST"])
@update_bp.route("/story/like/<int:update_id>", methods=["POST"])   # old URL, kept for existing apps
def like_update(update_id):
    try:
        settle_daily_likes(force=True)
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, user_id, image_url FROM updates
                WHERE id = %s
                  AND (fixed = 1 OR expires_at > NOW() OR expires_at IS NULL)
                  AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
            """, (update_id,))
            update = cursor.fetchone()
            if not update:
                return jsonify({'success': False, 'message': 'Story not found'}), 404
            banned, deleted = _account_state(cursor, update['user_id'])
            if banned or deleted:
                return jsonify({'success': False, 'message': 'Story not found'}), 404
            cursor.execute("SELECT id FROM likes WHERE story_id = %s AND user_id = %s",
                           (update_id, user_id))
            if cursor.fetchone():
                return jsonify({'success': False, 'message': 'Already liked'}), 400
            cursor.execute("INSERT INTO likes (story_id, user_id) VALUES (%s, %s)",
                           (update_id, user_id))
            conn.commit()
            cursor.execute("SELECT fullname FROM users WHERE id = %s", (user_id,))
            actor = cursor.fetchone()
            actor_name = actor['fullname'] if actor else 'Someone'
            if update['user_id'] != user_id:
                create_like_notification(
                    user_id=update['user_id'], actor_id=user_id, update_id=update_id,
                    message=f"{actor_name} liked your story", image_url=update.get('image_url')
                )
            cursor.execute("SELECT country FROM users WHERE id = %s", (update['user_id'],))
            user_result = cursor.fetchone()
            update_owner_country = user_result['country'] if user_result else None
            if update_owner_country:
                ensure_user_rankings(update['user_id'], update_owner_country)
                # Today's likes are held separately; they join total_likes after midnight
                cursor.execute("""
                    UPDATE user_rankings
                    SET pending_likes = pending_likes + 1, pending_date = CURDATE()
                    WHERE user_id = %s
                """, (update['user_id'],))
                conn.commit()
            cursor.execute("SELECT COUNT(*) as like_count FROM likes WHERE story_id = %s", (update_id,))
            like_count = cursor.fetchone()['like_count'] or 0

        try:
            record_interaction(user_id, update_id, 'like')
        except Exception as _e:
            print(f"like interest signal failed: {_e}")

        return jsonify({'success': True, 'message': 'Story liked',
                        'like_count': like_count, 'is_liked': True}), 200
    except Exception as e:
        print("Error in like_story:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/unlike/<int:update_id>", methods=["POST"])
@update_bp.route("/story/unlike/<int:update_id>", methods=["POST"])   # old URL, kept for existing apps
def unlike_update(update_id):
    try:
        settle_daily_likes(force=True)
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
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
            cursor.execute(
                "SELECT (DATE(created_at) = CURDATE()) AS is_today FROM likes WHERE story_id = %s AND user_id = %s",
                (update_id, user_id))
            _lk = cursor.fetchone()
            like_was_today = bool(_lk and _lk.get('is_today'))
            cursor.execute("DELETE FROM likes WHERE story_id = %s AND user_id = %s",
                           (update_id, user_id))
            conn.commit()
            cursor.execute("SELECT country FROM users WHERE id = %s", (update['user_id'],))
            user_result = cursor.fetchone()
            update_owner_country = user_result['country'] if user_result else None
            if update_owner_country:
                ensure_user_rankings(update['user_id'], update_owner_country)
                if _lk and like_was_today:
                    cursor.execute("""
                        UPDATE user_rankings SET pending_likes = GREATEST(pending_likes - 1, 0)
                        WHERE user_id = %s
                    """, (update['user_id'],))
                    conn.commit()
                elif _lk:
                    cursor.execute("""
                        UPDATE user_rankings SET total_likes = GREATEST(total_likes - 1, 0), ranking_dirty = 1
                        WHERE user_id = %s
                    """, (update['user_id'],))
                    conn.commit()
                    # positions are only recalculated at the daily merge
            cursor.execute("SELECT COUNT(*) as like_count FROM likes WHERE story_id = %s", (update_id,))
            like_count = cursor.fetchone()['like_count'] or 0

        try:
            record_interaction(user_id, update_id, 'hide')
        except Exception:
            pass

        return jsonify({'success': True, 'message': 'Story unliked',
                        'like_count': like_count, 'is_liked': False}), 200
    except Exception as e:
        print("Error in unlike_story:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/view/<int:update_id>", methods=["POST"])
@update_bp.route("/story/view/<int:update_id>", methods=["POST"])   # old URL, kept for existing apps
def view_update(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        maybe_check_expired_updates()
        conn = db.get_connection()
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
            if update['user_id'] != user_id:
                track_update_view(update_id, user_id)
                try:
                    record_interaction(user_id, update_id, 'view')
                except Exception:
                    pass
            cursor.execute("SELECT id FROM update_views WHERE story_id = %s AND viewer_id = %s",
                           (update_id, user_id))
            already_viewed = cursor.fetchone() is not None
        return jsonify({'success': True, 'message': 'Story viewed',
                        'already_viewed': already_viewed,
                        'is_owner': update['user_id'] == user_id}), 200
    except Exception as e:
        print("Error in view_story:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/delete/<int:update_id>", methods=["DELETE"])
@update_bp.route("/story/delete/<int:update_id>", methods=["DELETE"])   # old URL, kept for existing apps
def delete_update(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, image_url FROM updates
                WHERE id = %s AND user_id = %s
                  AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
            """, (update_id, user_id))
            update = cursor.fetchone()
            if not update:
                return jsonify({'success': False, 'message': 'Story not found'}), 404
            img, audio = hard_delete_update(cursor, update_id)
            conn.commit()
        _delete_update_files(img, audio)
        return jsonify({'success': True, 'message': 'Story deleted successfully'}), 200
    except Exception as e:
        print("Error in delete_story:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/viewers/<int:update_id>", methods=["GET"])
@update_bp.route("/story/viewers/<int:update_id>", methods=["GET"])   # old URL, kept for existing apps
def get_update_viewers(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM updates WHERE id = %s AND user_id = %s AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)",
                (update_id, user_id)
            )
            if not cursor.fetchone():
                return jsonify({'success': False, 'message': 'Story not found'}), 404
            cursor.execute("""
                SELECT u.id, u.fullname, u.username, u.profile_picture, sv.viewed_at
                FROM update_views sv
                JOIN users u ON sv.viewer_id = u.id
                WHERE sv.story_id = %s
                ORDER BY sv.viewed_at DESC
            """, (update_id,))
            viewers = cursor.fetchall()
            viewer_list = [{
                'id': v['id'], 'fullname': v['fullname'],
                'username': v['username'], 'profile_picture': v.get('profile_picture'),
                'viewed_at': _utc_iso(v['viewed_at'])
            } for v in viewers]
            return jsonify({'success': True, 'viewers': viewer_list, 'total': len(viewer_list)}), 200
    except Exception as e:
        print("Error in get_story_viewers:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/check-expired", methods=["POST"])
@update_bp.route("/story/check-expired", methods=["POST"])   # old URL, kept for existing apps
def check_expired_updates_endpoint():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        count = check_expired_updates()
        return jsonify({'success': True,
                        'message': f'Checked expired stories. {count} notifications created.',
                        'count': count}), 200
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/not-interested/<int:update_id>", methods=["POST"])
@update_bp.route("/story/not-interested/<int:update_id>", methods=["POST"])   # old URL, kept for existing apps
def mark_not_interested(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT user_id FROM updates WHERE id = %s", (update_id,))
                update = cursor.fetchone()
                if not update:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404
                cursor.execute("""
                    INSERT INTO update_not_interested (user_id, story_id, story_owner_id)
                    VALUES (%s, %s, %s)
                    ON DUPLICATE KEY UPDATE created_at = created_at
                """, (user_id, update_id, update['user_id']))
                conn.commit()
            try:
                record_interaction(user_id, update_id, 'not_interested')
            except Exception:
                pass
            return jsonify({'success': True, 'message': 'Got it, you will see less like this'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/report", methods=["POST"])
@update_bp.route("/story/report", methods=["POST"])   # old URL, kept for existing apps
def report_update():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        update_id = data.get('story_id')
        reason = data.get('reason')
        description = (data.get('description') or '').strip()
        if not update_id or not reason:
            return jsonify({'success': False, 'message': 'story_id and reason are required'}), 400
        if reason not in ALLOWED_REPORT_REASONS:
            return jsonify({'success': False, 'message': 'Invalid reason'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT user_id FROM updates WHERE id = %s", (update_id,))
                update = cursor.fetchone()
                if not update:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404
                cursor.execute("""
                    INSERT INTO update_report (reporter_id, story_id, story_owner_id, reason, description)
                    VALUES (%s, %s, %s, %s, %s)
                """, (user_id, update_id, update['user_id'], reason, description or None))
                conn.commit()
            return jsonify({'success': True, 'message': 'Report submitted.'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500
