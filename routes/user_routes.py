# user_routes.py
from flask import Blueprint, request, jsonify
from models.db import db
import services.storage_service as storage
from services.daily_likes import settle_daily_likes
from services.jwt_service import verify_token
from services.recent_likers import get_recent_likers
from routes.notification_helper import create_follow_notification, create_reply_notification
from datetime import datetime
import sys
import string
import secrets

# ── Ban expiry sweep ─────────────────────────────────────
try:
    from services.ban_service import sweep_expired_bans
except Exception:
    def sweep_expired_bans(force=False):
        return 0


user_bp = Blueprint("user", __name__)

print("✅ user_routes.py LOADED — ban-aware build v4")


def get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')


def _log(msg):
    try:
        print(msg, file=sys.stderr, flush=True)
    except Exception:
        pass


def _is_hidden_user(cursor, user_id):
    """Return (is_banned, is_deleted). Missing users count as deleted."""
    try:
        cursor.execute(
            "SELECT is_banned, is_admin_deleted FROM users WHERE id = %s",
            (user_id,)
        )
        row = cursor.fetchone()
        if not row:
            return True, True
        return bool(row.get('is_banned')), bool(row.get('is_admin_deleted'))
    except Exception:
        return False, False


def _check_block_status(cursor, viewer_id, target_id):
    """Returns (i_blocked_them, they_blocked_me)"""
    cursor.execute(
        "SELECT blocker_id FROM user_blocks WHERE (blocker_id = %s AND blocked_id = %s) OR (blocker_id = %s AND blocked_id = %s)",
        (viewer_id, target_id, target_id, viewer_id)
    )
    rows = cursor.fetchall()
    i_blocked = any(r['blocker_id'] == viewer_id for r in rows)
    they_blocked = any(r['blocker_id'] == target_id for r in rows)
    return i_blocked, they_blocked


def _is_private_account(cursor, user_id):
    """Returns True if the user's account is private."""
    try:
        cursor.execute("SELECT is_private FROM user_settings WHERE user_id = %s", (user_id,))
        row = cursor.fetchone()
        if row:
            return bool(row.get('is_private'))
    except Exception:
        pass
    return False


def _are_mutual(cursor, viewer_id, target_id):
    """Returns True if both follow each other."""
    try:
        cursor.execute("""
            SELECT 
                EXISTS(SELECT 1 FROM followers WHERE follower_id = %s AND following_id = %s) AS a,
                EXISTS(SELECT 1 FROM followers WHERE follower_id = %s AND following_id = %s) AS b
        """, (viewer_id, target_id, target_id, viewer_id))
        r = cursor.fetchone()
        return bool(r and r.get('a') and r.get('b'))
    except Exception:
        return False


# ==========================================
# GET USER UPDATE COUNT
# Hide if they blocked me, OR if private + not mutual
# ==========================================

@user_bp.route("/users/<int:user_id>/updates/count", methods=["GET"])
@user_bp.route("/users/<int:user_id>/stories/count", methods=["GET"])   # old URL, kept for existing apps
def get_user_update_count(user_id):
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                i_blocked, they_blocked = _check_block_status(cursor, viewer_id, user_id)
                if they_blocked:
                    return jsonify({'success': True, 'count': 0}), 200

                # If private and not mutual → 0 updates
                is_private = _is_private_account(cursor, user_id)
                if is_private and int(viewer_id) != int(user_id) and not _are_mutual(cursor, viewer_id, user_id):
                    return jsonify({'success': True, 'count': 0}), 200

                banned, deleted = _is_hidden_user(cursor, user_id)
                if banned or deleted:
                    return jsonify({'success': True, 'count': 0}), 200

                # Private updates: only owner or mutual followers
                can_see_private = int(viewer_id) == int(user_id) or _are_mutual(cursor, viewer_id, user_id)
                cursor.execute(
                    """
                    SELECT COUNT(*) as count FROM updates
                    WHERE user_id = %s
                    AND (fixed = 1 OR expires_at > NOW() OR expires_at IS NULL)
                    AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
                    AND (privacy IS NULL OR privacy <> 'private' OR %s = 1)
                    """, (user_id, 1 if can_see_private else 0)
                )
                result = cursor.fetchone()
                count = result['count'] if result else 0
                return jsonify({'success': True, 'count': count}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_user_story_count: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# GET USER UPDATE THUMBNAILS
# Hide if they blocked me, OR if private + not mutual
# ==========================================

@user_bp.route("/users/<int:user_id>/updates/thumbnails", methods=["GET"])
@user_bp.route("/users/<int:user_id>/stories/thumbnails", methods=["GET"])   # old URL, kept for existing apps
def get_user_update_thumbnails(user_id):
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                i_blocked, they_blocked = _check_block_status(cursor, viewer_id, user_id)
                if they_blocked:
                    return jsonify({'success': True, 'stories': []}), 200

                # If private and not mutual → no updates
                is_private = _is_private_account(cursor, user_id)
                if is_private and int(viewer_id) != int(user_id) and not _are_mutual(cursor, viewer_id, user_id):
                    return jsonify({'success': True, 'stories': []}), 200

                banned, deleted = _is_hidden_user(cursor, user_id)
                if banned or deleted:
                    return jsonify({'success': True, 'stories': []}), 200

                # Private updates: only owner or mutual followers
                can_see_private = int(viewer_id) == int(user_id) or _are_mutual(cursor, viewer_id, user_id)
                cursor.execute(
                    """
                    SELECT s.id, s.image_url, s.fixed, s.created_at, s.privacy,
                           (SELECT COUNT(*) FROM likes l WHERE l.story_id = s.id) AS like_count
                    FROM updates s
                    WHERE s.user_id = %s
                    AND (s.fixed = 1 OR s.expires_at > NOW() OR s.expires_at IS NULL)
                    AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                    AND (s.privacy IS NULL OR s.privacy <> 'private' OR %s = 1)
                    ORDER BY s.fixed DESC, s.created_at DESC LIMIT 15
                    """, (user_id, 1 if can_see_private else 0)
                )
                updates = cursor.fetchall()

                update_list = []
                for update in updates:
                    image_url = update['image_url']
                    if image_url and not image_url.startswith('http'):
                        if image_url.startswith('/'):
                            image_url = storage.absolute_url(image_url)
                        else:
                            image_url = storage.absolute_url(f"/static/uploads/story_pictures/{image_url.split('/')[-1]}")
                    update_list.append({
                        'id': update['id'],
                        'image_url': image_url,
                        'fixed': bool(update['fixed']),
                        'privacy': update.get('privacy') or 'public',
                        'is_private': (update.get('privacy') == 'private'),
                        'like_count': int(update.get('like_count') or 0),
                        'created_at': update['created_at'].isoformat() if update['created_at'] else None
                    })
                return jsonify({'success': True, 'stories': update_list}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_user_story_thumbnails: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


def generate_unique_user_link(cursor, max_attempts=6):
    alphabet = string.ascii_letters + string.digits
    for _ in range(max_attempts):
        token = ''.join(secrets.choice(alphabet) for _ in range(10))
        cursor.execute("SELECT id FROM users WHERE link = %s", (token,))
        if not cursor.fetchone():
            return token
    return secrets.token_urlsafe(12)[:16]


# ==========================================
# RECOMMENDED USERS
# ==========================================

@user_bp.route("/users/recommends", methods=["GET"])
def get_recommended_users():
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        limit = request.args.get('limit', default=25, type=int)
        if limit < 1: limit = 25
        if limit > 100: limit = 100

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT country FROM users WHERE id = %s", (viewer_id,))
                row = cursor.fetchone()
                viewer_country = (row or {}).get('country')

                users = []

                if viewer_country:
                    cursor.execute(
                        """
                        SELECT u.id, u.fullname, u.username, u.profile_picture,
                               u.country, u.is_verified,
                               (SELECT COUNT(*) FROM followers f
                                WHERE f.following_id = u.id) AS follower_count
                        FROM users u
                        WHERE u.id != %s
                          AND u.country = %s
                          AND (u.is_banned = 0 OR u.is_banned IS NULL)
                          AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                          AND NOT EXISTS (
                              SELECT 1 FROM followers f2
                              WHERE f2.follower_id = %s AND f2.following_id = u.id
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM user_blocks b
                              WHERE (b.blocker_id = %s AND b.blocked_id = u.id)
                                 OR (b.blocker_id = u.id AND b.blocked_id = %s)
                          )
                        ORDER BY follower_count DESC, u.created_at DESC
                        LIMIT %s
                        """,
                        (viewer_id, viewer_country, viewer_id, viewer_id, viewer_id, limit)
                    )
                    users = cursor.fetchall() or []

                if len(users) < limit:
                    need = limit - len(users)
                    exclude_ids = [u['id'] for u in users] + [viewer_id]
                    placeholders = ','.join(['%s'] * len(exclude_ids))
                    cursor.execute(
                        f"""
                        SELECT u.id, u.fullname, u.username, u.profile_picture,
                               u.country, u.is_verified,
                               (SELECT COUNT(*) FROM followers f
                                WHERE f.following_id = u.id) AS follower_count
                        FROM users u
                        WHERE u.id NOT IN ({placeholders})
                          AND (u.is_banned = 0 OR u.is_banned IS NULL)
                          AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                          AND NOT EXISTS (
                              SELECT 1 FROM followers f2
                              WHERE f2.follower_id = %s AND f2.following_id = u.id
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM user_blocks b
                              WHERE (b.blocker_id = %s AND b.blocked_id = u.id)
                                 OR (b.blocker_id = u.id AND b.blocked_id = %s)
                          )
                        ORDER BY follower_count DESC, u.created_at DESC
                        LIMIT %s
                        """,
                        tuple(exclude_ids) + (viewer_id, viewer_id, viewer_id, need)
                    )
                    users.extend(cursor.fetchall() or [])

                result = [{
                    'id': u['id'],
                    'fullname': u['fullname'],
                    'username': u['username'],
                    'profile_picture': u.get('profile_picture'),
                    'country': u.get('country'),
                    'is_verified': u['is_verified'],
                    'followers_count': u['follower_count'],
                    'is_following': False
                } for u in users]

                return jsonify({'success': True, 'users': result}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_recommended_users: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# GET USER BY ID
# Returns is_private + is_mutual for frontend gate
# ==========================================

@user_bp.route("/users/<int:user_id>", methods=["GET"])
def get_user_by_id(user_id):
    _log(f"🚀 [GET_USER_BY_ID] called user_id={user_id}")
    try:
        settle_daily_likes()
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                i_blocked, they_blocked = _check_block_status(cursor, viewer_id, user_id)
                
                banned, deleted = _is_hidden_user(cursor, user_id)
                _log(f"🚀 [GET_USER_BY_ID] viewer={viewer_id} target={user_id} banned={banned} deleted={deleted} self={int(viewer_id) == int(user_id)}")

                if int(viewer_id) != int(user_id) and (banned or deleted):
                    return jsonify({
                        'success': False,
                        'message': 'User not available',
                        'account_status': 'deleted' if deleted else 'banned'
                    }), 403

                cursor.execute(
                    """
                    SELECT id, fullname, username, email, bio, country, profile_picture,
                           is_verified, created_at
                    FROM users WHERE id = %s
                    """, (user_id,)
                )
                user = cursor.fetchone()
                if not user:
                    return jsonify({'success': False, 'message': 'User not found'}), 404

                cursor.execute("SELECT COUNT(*) as c FROM followers WHERE following_id = %s", (user_id,))
                followers_count = cursor.fetchone()['c']
                cursor.execute("SELECT COUNT(*) as c FROM followers WHERE follower_id = %s", (user_id,))
                following_count = cursor.fetchone()['c']
                cursor.execute("SELECT position, total_likes FROM user_rankings WHERE user_id = %s", (user_id,))
                rank_data = cursor.fetchone()
                position = rank_data['position'] if rank_data else None
                total_likes = rank_data['total_likes'] if rank_data else 0

                # Privacy + mutual state
                is_private = _is_private_account(cursor, user_id)
                is_mutual = _are_mutual(cursor, viewer_id, user_id) if int(viewer_id) != int(user_id) else True

                recent_likers = [] if they_blocked else get_recent_likers(cursor, user_id, viewer_id=viewer_id)

                return jsonify({
                    'success': True,
                    'they_blocked_me': they_blocked,
                    'i_blocked_them': i_blocked,
                    'is_private': is_private,
                    'is_mutual': is_mutual,
                    'user': {
                        'id': user['id'],
                        'fullname': user['fullname'],
                        'username': user['username'],
                        'email': user['email'],
                        'bio': user.get('bio', ''),
                        'country': user.get('country', ''),
                        'profile_picture': user.get('profile_picture'),
                        'is_verified': user['is_verified'],
                        'created_at': user['created_at'].isoformat() if user.get('created_at') else None,
                        'position': position,
                        'total_likes': total_likes,
                        'followers_count': followers_count if not they_blocked else 0,
                        'following_count': following_count if not they_blocked else 0,
                        'recent_likers': recent_likers,
                        'is_private': is_private,
                        'is_mutual': is_mutual,
                    }
                }), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_user_by_id: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# SHARE LINK
# ==========================================

@user_bp.route("/users/<int:user_id>/share-link", methods=["GET"])
def get_user_share_link(user_id):
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        auto_create = request.args.get('create', 'true').lower() != 'false'

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                banned, deleted = _is_hidden_user(cursor, user_id)
                if banned or deleted:
                    return jsonify({
                        'success': False,
                        'message': 'User not available',
                        'account_status': 'deleted' if deleted else 'banned'
                    }), 403

                cursor.execute("SELECT id, link FROM users WHERE id = %s", (user_id,))
                row = cursor.fetchone()
                if not row:
                    return jsonify({'success': False, 'message': 'User not found'}), 404

                link = row.get('link')
                if not link and auto_create:
                    link = generate_unique_user_link(cursor)
                    cursor.execute("UPDATE users SET link = %s WHERE id = %s", (link, user_id))
                    conn.commit()
                return jsonify({
                    'success': True,
                    'link': link,
                    'share_url': f"/u/{link}" if link else None
                }), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_user_share_link: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


@user_bp.route("/users/by-link/<link>", methods=["GET"])
def get_user_by_link(link):
    try:
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT id FROM users WHERE link = %s", (link,))
                row = cursor.fetchone()
                if not row:
                    return jsonify({'success': False, 'message': 'Link not found'}), 404
                banned, deleted = _is_hidden_user(cursor, row['id'])
                if banned or deleted:
                    return jsonify({'success': False, 'message': 'Link not found'}), 404
                return jsonify({'success': True, 'user_id': row['id']}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_user_by_link: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# FOLLOWERS / FOLLOWING
# ONLY hidden if they blocked me (privacy does NOT hide this)
# ==========================================

@user_bp.route("/users/<int:user_id>/followers", methods=["GET"])
def get_followers(user_id):
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                # ONLY block hides this — privacy does NOT
                i_blocked, they_blocked = _check_block_status(cursor, viewer_id, user_id)
                if they_blocked:
                    return jsonify({'success': False, 'message': 'User not available'}), 403

                cursor.execute(
                    """
                    SELECT COUNT(*) as total
                    FROM followers f
                    JOIN users u ON u.id = f.follower_id
                    WHERE f.following_id = %s
                      AND (u.is_banned = 0 OR u.is_banned IS NULL)
                      AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                    """, (user_id,))
                total_followers = cursor.fetchone()['total'] or 0

                cursor.execute(
                    """
                    SELECT u.id, u.fullname, u.username, u.profile_picture, u.country, u.is_verified,
                           CASE WHEN EXISTS (SELECT 1 FROM followers f2 WHERE f2.follower_id = %s AND f2.following_id = u.id)
                                THEN 1 ELSE 0 END as is_following
                    FROM followers f JOIN users u ON f.follower_id = u.id
                    WHERE f.following_id = %s
                      AND (u.is_banned = 0 OR u.is_banned IS NULL)
                      AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                    ORDER BY f.created_at DESC
                    """, (viewer_id, user_id)
                )
                followers = cursor.fetchall()
                followers_list = [{
                    'id': f['id'],
                    'fullname': f['fullname'],
                    'username': f['username'],
                    'profile_picture': f.get('profile_picture'),
                    'country': f.get('country'),
                    'is_verified': f['is_verified'],
                    'is_following': f['is_following'] == 1
                } for f in followers]

                return jsonify({'success': True, 'users': followers_list, 'total': total_followers}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_followers: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


@user_bp.route("/users/<int:user_id>/following", methods=["GET"])
def get_following(user_id):
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                # ONLY block hides this — privacy does NOT
                i_blocked, they_blocked = _check_block_status(cursor, viewer_id, user_id)
                if they_blocked:
                    return jsonify({'success': False, 'message': 'User not available'}), 403

                cursor.execute(
                    """
                    SELECT COUNT(*) as total
                    FROM followers f
                    JOIN users u ON u.id = f.following_id
                    WHERE f.follower_id = %s
                      AND (u.is_banned = 0 OR u.is_banned IS NULL)
                      AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                    """, (user_id,))
                total_following = cursor.fetchone()['total'] or 0

                cursor.execute(
                    """
                    SELECT u.id, u.fullname, u.username, u.profile_picture, u.country, u.is_verified,
                           CASE WHEN EXISTS (SELECT 1 FROM followers f2 WHERE f2.follower_id = %s AND f2.following_id = u.id)
                                THEN 1 ELSE 0 END as is_following
                    FROM followers f JOIN users u ON f.following_id = u.id
                    WHERE f.follower_id = %s
                      AND (u.is_banned = 0 OR u.is_banned IS NULL)
                      AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                    ORDER BY f.created_at DESC
                    """, (viewer_id, user_id)
                )
                following = cursor.fetchall()
                following_list = [{
                    'id': u['id'],
                    'fullname': u['fullname'],
                    'username': u['username'],
                    'profile_picture': u.get('profile_picture'),
                    'country': u.get('country'),
                    'is_verified': u['is_verified'],
                    'is_following': u['is_following'] == 1
                } for u in following]

                return jsonify({'success': True, 'users': following_list, 'total': total_following}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_following: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# FOLLOW / UNFOLLOW
# ==========================================

@user_bp.route("/users/follow", methods=["POST"])
def follow_user():
    try:
        follower_id = get_user_id_from_request()
        if not follower_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        following_id = data.get('user_id')
        if not following_id:
            return jsonify({'success': False, 'message': 'User ID required'}), 400
        if follower_id == following_id:
            return jsonify({'success': False, 'message': 'You cannot add yourself'}), 400

        actor = None
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id, fullname, username, profile_picture FROM users WHERE id = %s",
                    (follower_id,)
                )
                actor = cursor.fetchone()
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)

        if not actor:
            return jsonify({'success': False, 'message': 'Your account could not be found'}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                i_blocked, they_blocked = _check_block_status(cursor, follower_id, following_id)
                if they_blocked:
                    return jsonify({'success': False, 'message': 'Action not allowed'}), 403

                banned, deleted = _is_hidden_user(cursor, following_id)
                if banned or deleted:
                    return jsonify({
                        'success': False,
                        'message': 'User not available',
                        'account_status': 'deleted' if deleted else 'banned'
                    }), 403

                cursor.execute(
                    "SELECT id FROM followers WHERE follower_id = %s AND following_id = %s",
                    (follower_id, following_id)
                )
                if cursor.fetchone():
                    return jsonify({'success': False, 'message': 'Already added'}), 400

                cursor.execute(
                    "INSERT INTO followers (follower_id, following_id) VALUES (%s, %s)",
                    (follower_id, following_id)
                )
                conn.commit()
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)

        notif_created = create_follow_notification(
            user_id=following_id,
            actor_id=follower_id,
            message=f"{actor['fullname']} added you",
            image_url=actor.get('profile_picture')
        )

        return jsonify({
            'success': True,
            'message': 'Added successfully',
            'is_following': True,
            'notification_created': notif_created
        }), 200

    except Exception as e:
        _log(f"Error in follow_user: {str(e)}")
        import traceback
        traceback.print_exc(file=sys.stderr)
        return jsonify({'success': False, 'message': str(e)}), 500


@user_bp.route("/users/unfollow", methods=["POST"])
def unfollow_user():
    try:
        follower_id = get_user_id_from_request()
        if not follower_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json
        following_id = data.get('user_id')
        if not following_id:
            return jsonify({'success': False, 'message': 'User ID required'}), 400
        if follower_id == following_id:
            return jsonify({'success': False, 'message': 'You cannot remove yourself'}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM followers WHERE follower_id = %s AND following_id = %s",
                    (follower_id, following_id)
                )
                conn.commit()
                return jsonify({'success': True, 'message': 'Removed successfully', 'is_following': False}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in unfollow_user: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


@user_bp.route("/users/following/<int:user_id>", methods=["GET"])
def check_following(user_id):
    try:
        follower_id = get_user_id_from_request()
        if not follower_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM followers WHERE follower_id = %s AND following_id = %s",
                    (follower_id, user_id)
                )
                is_following = cursor.fetchone() is not None
                return jsonify({'success': True, 'is_following': is_following}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in check_following: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# RANK
# ==========================================

@user_bp.route("/users/rank/<int:user_id>", methods=["GET"])
def get_user_rank_direct(user_id):
    try:
        settle_daily_likes()
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                banned, deleted = _is_hidden_user(cursor, user_id)
                if banned or deleted:
                    return jsonify({
                        'success': True,
                        'user_id': user_id,
                        'position': None,
                        'total_likes': 0,
                        'country': None,
                        'has_data': False,
                        'account_status': 'deleted' if deleted else 'banned'
                    }), 200

                try:
                    cursor.execute(
                        """SELECT COUNT(*) AS c FROM likes l JOIN updates s ON s.id = l.story_id
                           WHERE s.user_id = %s AND DATE(l.created_at) = CURDATE()""",
                        (user_id,)
                    )
                    today_likes = int((cursor.fetchone() or {}).get('c') or 0)
                except Exception:
                    today_likes = 0

                cursor.execute(
                    "SELECT position, total_likes, country FROM user_rankings WHERE user_id = %s",
                    (user_id,)
                )
                rank_data = cursor.fetchone()
                if rank_data:
                    return jsonify({
                        'success': True,
                        'user_id': user_id,
                        'position': rank_data['position'],
                        'total_likes': rank_data['total_likes'],
                        'country': rank_data['country'],
                        'today_likes': today_likes,
                        'has_data': True
                    }), 200
                return jsonify({
                    'success': True,
                    'user_id': user_id,
                    'position': None,
                    'total_likes': 0,
                    'country': None,
                    'today_likes': today_likes,
                    'has_data': False
                }), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_user_rank_direct: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# BLOCK / UNBLOCK
# ==========================================

@user_bp.route("/users/block", methods=["POST"])
def block_user():
    try:
        blocker_id = get_user_id_from_request()
        if not blocker_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        blocked_id = data.get('user_id')
        if not blocked_id:
            return jsonify({'success': False, 'message': 'User ID required'}), 400
        if blocker_id == blocked_id:
            return jsonify({'success': False, 'message': 'You cannot block yourself'}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS user_blocks (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        blocker_id INT NOT NULL,
                        blocked_id INT NOT NULL,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        INDEX idx_blocker (blocker_id),
                        INDEX idx_blocked (blocked_id),
                        FOREIGN KEY (blocker_id) REFERENCES users(id) ON DELETE CASCADE,
                        FOREIGN KEY (blocked_id) REFERENCES users(id) ON DELETE CASCADE,
                        UNIQUE KEY unique_block (blocker_id, blocked_id)
                    )
                """)
                conn.commit()

                cursor.execute(
                    "SELECT id FROM user_blocks WHERE blocker_id = %s AND blocked_id = %s",
                    (blocker_id, blocked_id)
                )
                if cursor.fetchone():
                    return jsonify({'success': False, 'message': 'User already blocked'}), 400

                cursor.execute(
                    "INSERT INTO user_blocks (blocker_id, blocked_id) VALUES (%s, %s)",
                    (blocker_id, blocked_id)
                )
                conn.commit()

                cursor.execute(
                    """
                    DELETE FROM followers
                    WHERE (follower_id = %s AND following_id = %s)
                    OR (follower_id = %s AND following_id = %s)
                    """,
                    (blocker_id, blocked_id, blocked_id, blocker_id)
                )
                conn.commit()
                return jsonify({'success': True, 'message': 'User blocked successfully', 'is_blocked': True}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in block_user: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


@user_bp.route("/users/unblock", methods=["POST"])
def unblock_user():
    try:
        blocker_id = get_user_id_from_request()
        if not blocker_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        blocked_id = data.get('user_id')
        if not blocked_id:
            return jsonify({'success': False, 'message': 'User ID required'}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "DELETE FROM user_blocks WHERE blocker_id = %s AND blocked_id = %s",
                    (blocker_id, blocked_id)
                )
                conn.commit()
                return jsonify({'success': True, 'message': 'User unblocked successfully', 'is_blocked': False}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in unblock_user: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


@user_bp.route("/users/block/check/<int:user_id>", methods=["GET"])
def check_block_status(user_id):
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                i_blocked, they_blocked = _check_block_status(cursor, viewer_id, user_id)
                return jsonify({'success': True, 'is_blocked': i_blocked, 'they_blocked_me': they_blocked}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in check_block_status: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# REPORT USER
# ==========================================

@user_bp.route("/users/report", methods=["POST"])
def report_user():
    try:
        reporter_id = get_user_id_from_request()
        if not reporter_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        reported_id = data.get('user_id')
        reason = data.get('reason')
        description = (data.get('description') or '').strip()

        if not reported_id:
            return jsonify({'success': False, 'message': 'User ID required'}), 400
        if not reason:
            return jsonify({'success': False, 'message': 'Reason is required'}), 400
        if reason not in ['spam', 'harassment', 'scam', 'fraud', 'porn', 'fake_account', 'other']:
            return jsonify({'success': False, 'message': 'Invalid reason'}), 400
        if reporter_id == reported_id:
            return jsonify({'success': False, 'message': 'You cannot report yourself'}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                banned, deleted = _is_hidden_user(cursor, reported_id)
                if banned or deleted:
                    return jsonify({
                        'success': False,
                        'message': 'User not available',
                        'account_status': 'deleted' if deleted else 'banned'
                    }), 403

                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS user_reports (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        reporter_id INT NOT NULL,
                        reported_id INT NOT NULL,
                        reason VARCHAR(50) NOT NULL,
                        description TEXT,
                        ip_address VARCHAR(45),
                        user_agent TEXT,
                        status ENUM('pending', 'reviewed', 'resolved', 'rejected') DEFAULT 'pending',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        INDEX idx_reporter (reporter_id),
                        INDEX idx_reported (reported_id),
                        INDEX idx_status (status),
                        FOREIGN KEY (reporter_id) REFERENCES users(id) ON DELETE CASCADE,
                        FOREIGN KEY (reported_id) REFERENCES users(id) ON DELETE CASCADE
                    )
                """)
                conn.commit()

                cursor.execute(
                    "SELECT id FROM user_reports WHERE reporter_id = %s AND reported_id = %s AND status = 'pending'",
                    (reporter_id, reported_id)
                )
                if cursor.fetchone():
                    return jsonify({'success': False, 'message': 'You have already reported this user'}), 400

                ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
                if ip_address and ',' in ip_address:
                    ip_address = ip_address.split(',')[0].strip()
                user_agent = request.headers.get('User-Agent', 'Unknown')

                cursor.execute(
                    """
                    INSERT INTO user_reports (reporter_id, reported_id, reason, description, ip_address, user_agent, status)
                    VALUES (%s, %s, %s, %s, %s, %s, 'pending')
                    """,
                    (reporter_id, reported_id, reason, description, ip_address, user_agent)
                )
                conn.commit()
                return jsonify({'success': True, 'message': 'User reported successfully'}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in report_user: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# REPLIES
# ==========================================

@user_bp.route("/update/<int:update_id>/replies", methods=["GET"])
@user_bp.route("/story/<int:update_id>/replies", methods=["GET"])   # old URL, kept for existing apps
def get_update_replies(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id FROM updates WHERE id = %s AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)",
                    (update_id,)
                )
                if not cursor.fetchone():
                    return jsonify({'success': False, 'message': 'Story not found'}), 404

                cursor.execute(
                    """
                    SELECT r.id, r.story_id, r.user_id, r.message, r.created_at, r.updated_at,
                           u.username, u.fullname, u.profile_picture, u.is_verified, u.country
                    FROM replies r JOIN users u ON r.user_id = u.id
                    WHERE r.story_id = %s ORDER BY r.created_at ASC
                    """, (update_id,)
                )
                replies = cursor.fetchall()
                cursor.execute("SELECT COUNT(*) as total FROM replies WHERE story_id = %s", (update_id,))
                total = cursor.fetchone()['total']

                replies_list = [{
                    'id': r['id'],
                    'story_id': r['story_id'],
                    'user_id': r['user_id'],
                    'username': r['username'],
                    'fullname': r['fullname'],
                    'profile_picture': r.get('profile_picture'),
                    'is_verified': r['is_verified'],
                    'country': r.get('country'),
                    'message': r['message'],
                    'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                    'updated_at': r['updated_at'].isoformat() if r.get('updated_at') else None
                } for r in replies]

                return jsonify({'success': True, 'replies': replies_list, 'total': total}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in get_story_replies: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


@user_bp.route("/update/<int:update_id>/reply", methods=["POST"])
@user_bp.route("/story/<int:update_id>/reply", methods=["POST"])   # old URL, kept for existing apps
def create_reply(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        message = (data.get('message') or '').strip()
        if not message:
            return jsonify({'success': False, 'message': 'Reply message is required'}), 400

        update_row = None
        reply = None
        reply_id = None
        total = 0

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id, user_id, image_url FROM updates WHERE id = %s AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)",
                    (update_id,)
                )
                update_row = cursor.fetchone()
                if not update_row:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404

                banned, deleted = _is_hidden_user(cursor, update_row['user_id'])
                if banned or deleted:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404

                cursor.execute(
                    "INSERT INTO replies (story_id, user_id, message, created_at) VALUES (%s, %s, %s, NOW())",
                    (update_id, user_id, message)
                )
                conn.commit()
                reply_id = cursor.lastrowid

                cursor.execute(
                    """
                    SELECT r.id, r.story_id, r.user_id, r.message, r.created_at,
                           u.username, u.fullname, u.profile_picture, u.is_verified, u.country
                    FROM replies r JOIN users u ON r.user_id = u.id
                    WHERE r.id = %s
                    """, (reply_id,)
                )
                reply = cursor.fetchone()

                cursor.execute("SELECT COUNT(*) as total FROM replies WHERE story_id = %s", (update_id,))
                total = cursor.fetchone()['total']
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)

        notif_created = False
        if update_row and update_row['user_id'] != user_id and reply:
            notif_created = create_reply_notification(
                user_id=update_row['user_id'],
                actor_id=user_id,
                update_id=update_id,
                reply_id=reply_id,
                message=f"{reply['fullname']} replied to your story",
                image_url=update_row.get('image_url')
            )

        return jsonify({
            'success': True,
            'message': 'Reply added successfully',
            'reply': {
                'id': reply['id'],
                'story_id': reply['story_id'],
                'user_id': reply['user_id'],
                'username': reply['username'],
                'fullname': reply['fullname'],
                'profile_picture': reply.get('profile_picture'),
                'is_verified': reply['is_verified'],
                'country': reply.get('country'),
                'message': reply['message'],
                'created_at': reply['created_at'].isoformat() if reply['created_at'] else None
            } if reply else None,
            'total': total,
            'notification_created': notif_created
        }), 200
    except Exception as e:
        _log(f"Error in create_reply: {str(e)}")
        import traceback
        traceback.print_exc(file=sys.stderr)
        return jsonify({'success': False, 'message': str(e)}), 500


@user_bp.route("/reply/<int:reply_id>", methods=["DELETE"])
def delete_reply(reply_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT id FROM replies WHERE id = %s AND user_id = %s", (reply_id, user_id))
                if not cursor.fetchone():
                    return jsonify({'success': False, 'message': 'Reply not found or no permission'}), 404

                cursor.execute("DELETE FROM replies WHERE id = %s", (reply_id,))
                conn.commit()
                return jsonify({'success': True, 'message': 'Reply deleted successfully'}), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"Error in delete_reply: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500