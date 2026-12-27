# profile_routes.py
from flask import Blueprint, request, jsonify
import os
from datetime import datetime, date
from werkzeug.utils import secure_filename
from models.db import db
import services.storage_service as storage
from services.daily_likes import settle_daily_likes
from services.jwt_service import verify_token
from services.recent_likers import get_recent_likers

# ── Interest signal for follow / unfollow ─────────────────
try:
    from services.interest_service import record_creator_signal
except Exception:
    record_creator_signal = None

# ── Ban expiry sweep ──────────────────────────────────────
try:
    from services.ban_service import sweep_expired_bans
except Exception:
    def sweep_expired_bans(force=False):
        return 0


profile_bp = Blueprint("profile", __name__, url_prefix="/api")

# Animated images (GIF) are not allowed as profile pictures
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'webp'}


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


def get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')


def _load_account_state(cursor, user_id):
    cursor.execute("""
        SELECT is_banned, is_admin_deleted,
               ban_reason, banned_at, ban_expires_at,
               admin_delete_reason, admin_deleted_at
        FROM users WHERE id = %s
    """, (user_id,))
    row = cursor.fetchone()
    if not row:
        return False, False, None

    if row.get('is_admin_deleted'):
        return False, True, {
            'status': 'deleted',
            'reason': row.get('admin_delete_reason'),
            'deleted_at': row['admin_deleted_at'].isoformat() if row.get('admin_deleted_at') else None,
        }
    if row.get('is_banned'):
        return True, False, {
            'status': 'banned',
            'reason': row.get('ban_reason'),
            'banned_at': row['banned_at'].isoformat() if row.get('banned_at') else None,
            'ban_expires_at': row['ban_expires_at'].isoformat() if row.get('ban_expires_at') else None,
            'is_permanent': row.get('ban_expires_at') is None,
        }
    return False, False, None


def _is_hidden_user(cursor, user_id):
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


# ==========================================
# USER ACTIVITY TRACKING
# ==========================================

@profile_bp.route("/profile/activity", methods=["POST"])
def track_activity():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        today = date.today().isoformat()
        current_time = datetime.now().strftime('%H:%M:%S')

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS user_activities (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        user_id INT NOT NULL,
                        activity_date DATE NOT NULL,
                        first_active_time TIME,
                        last_active_time TIME,
                        active_count INT DEFAULT 1,
                        total_time_seconds INT DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        INDEX idx_user_date (user_id, activity_date),
                        INDEX idx_user_id (user_id),
                        INDEX idx_activity_date (activity_date),
                        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                        UNIQUE KEY unique_user_date (user_id, activity_date)
                    )
                """)
                conn.commit()

                cursor.execute("""
                    SELECT id, first_active_time, last_active_time, active_count
                    FROM user_activities
                    WHERE user_id = %s AND activity_date = %s
                """, (user_id, today))

                existing = cursor.fetchone()

                def format_time_field(time_val):
                    if time_val is None:
                        return None
                    if hasattr(time_val, 'strftime'):
                        return time_val.strftime('%H:%M:%S')
                    if isinstance(time_val, datetime):
                        return time_val.strftime('%H:%M:%S')
                    if hasattr(time_val, 'seconds'):
                        total_seconds = time_val.seconds
                        hours = total_seconds // 3600
                        minutes = (total_seconds % 3600) // 60
                        seconds = total_seconds % 60
                        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
                    return str(time_val)

                if existing:
                    cursor.execute("""
                        UPDATE user_activities
                        SET last_active_time = %s,
                            active_count = active_count + 1
                        WHERE id = %s
                    """, (current_time, existing['id']))
                    conn.commit()
                    return jsonify({
                        'success': True,
                        'message': 'Activity updated',
                        'is_first_activity_today': False,
                        'activity_count': existing['active_count'] + 1,
                        'activity_date': today,
                        'first_active_time': format_time_field(existing['first_active_time']),
                        'last_active_time': current_time
                    }), 200
                else:
                    cursor.execute("""
                        INSERT INTO user_activities (user_id, activity_date, first_active_time, last_active_time, active_count)
                        VALUES (%s, %s, %s, %s, 1)
                    """, (user_id, today, current_time, current_time))
                    conn.commit()
                    return jsonify({
                        'success': True,
                        'message': 'New activity record created',
                        'is_first_activity_today': True,
                        'activity_count': 1,
                        'activity_date': today,
                        'first_active_time': current_time,
                        'last_active_time': current_time
                    }), 200
        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error tracking activity: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


@profile_bp.route("/profile/activity/check", methods=["GET"])
def check_activity():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        today = date.today().isoformat()
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, first_active_time, last_active_time, active_count, created_at, updated_at
                    FROM user_activities
                    WHERE user_id = %s AND activity_date = %s
                """, (user_id, today))
                record = cursor.fetchone()
                if record:
                    return jsonify({
                        'success': True,
                        'is_active_today': True,
                        'first_active_time': record['first_active_time'].strftime('%H:%M:%S') if record['first_active_time'] else None,
                        'last_active_time': record['last_active_time'].strftime('%H:%M:%S') if record['last_active_time'] else None,
                        'active_count': record['active_count'],
                        'activity_date': today
                    }), 200
                else:
                    return jsonify({
                        'success': True,
                        'is_active_today': False,
                        'activity_date': today
                    }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error checking activity: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


@profile_bp.route("/profile/activity/stats", methods=["GET"])
def get_activity_stats():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT COUNT(*) as total_active_days
                    FROM user_activities
                    WHERE user_id = %s
                """, (user_id,))
                total_days = cursor.fetchone()['total_active_days'] or 0

                cursor.execute("""
                    SELECT activity_date, active_count, first_active_time, last_active_time
                    FROM user_activities
                    WHERE user_id = %s
                    ORDER BY activity_date DESC
                    LIMIT 7
                """, (user_id,))
                recent_activity = cursor.fetchall()
                recent_days = []
                for activity in recent_activity:
                    recent_days.append({
                        'date': activity['activity_date'].isoformat() if activity['activity_date'] else None,
                        'active_count': activity['active_count'],
                        'first_active_time': activity['first_active_time'].strftime('%H:%M:%S') if activity['first_active_time'] else None,
                        'last_active_time': activity['last_active_time'].strftime('%H:%M:%S') if activity['last_active_time'] else None
                    })

                today = date.today().isoformat()
                cursor.execute("""
                    SELECT COUNT(DISTINCT user_id) as total_active_users
                    FROM user_activities
                    WHERE activity_date = %s
                """, (today,))
                total_active_today = cursor.fetchone()['total_active_users'] or 0

                return jsonify({
                    'success': True,
                    'total_active_days': total_days,
                    'total_active_users_today': total_active_today,
                    'recent_activity': recent_days
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error getting activity stats: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# PROFILE ROUTES
# ==========================================

@profile_bp.route("/profile", methods=["GET"])
def get_profile():
    try:
        settle_daily_likes()
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        try:
            sweep_expired_bans()
        except Exception:
            pass

        conn = db.get_connection()
        with conn.cursor() as cursor:
            is_banned, is_deleted, payload = _load_account_state(cursor, user_id)
            if payload is not None:
                return jsonify({
                    'success': False,
                    'account_status': payload['status'],
                    **payload
                }), 403

            cursor.execute("""
                SELECT id, fullname, username, email, bio, country, profile_picture,
                       is_verified, created_at, username_updated_at, fullname_updated_at
                FROM users
                WHERE id = %s
            """, (user_id,))
            user = cursor.fetchone()
            if not user:
                return jsonify({'success': False, 'message': 'User not found'}), 404

            cursor.execute("""
                SELECT COUNT(*) as followers_count
                FROM followers
                WHERE following_id = %s
            """, (user_id,))
            followers_data = cursor.fetchone()
            followers_count = followers_data['followers_count'] if followers_data else 0

            cursor.execute("""
                SELECT COUNT(*) as following_count
                FROM followers
                WHERE follower_id = %s
            """, (user_id,))
            following_data = cursor.fetchone()
            following_count = following_data['following_count'] if following_data else 0

            cursor.execute("""
                SELECT position, total_likes, updated_at
                FROM user_rankings
                WHERE user_id = %s
            """, (user_id,))
            rank_data = cursor.fetchone()
            position = rank_data['position'] if rank_data else None
            total_likes = rank_data['total_likes'] if rank_data else 0
            rank_updated_at = rank_data.get('updated_at') if rank_data else None

            cursor.execute("""
                SELECT COUNT(*) AS today_likes
                FROM likes l
                JOIN updates s ON s.id = l.story_id
                WHERE s.user_id = %s
                  AND DATE(l.created_at) = CURDATE()
            """, (user_id,))
            today_row = cursor.fetchone()
            today_likes = today_row['today_likes'] if today_row else 0

            username_updated_at = user.get('username_updated_at')
            fullname_updated_at = user.get('fullname_updated_at')

            recent_likers = get_recent_likers(cursor, user_id, viewer_id=user_id)

            return jsonify({
                'success': True,
                'id': user['id'],
                'fullname': user['fullname'],
                'username': user['username'],
                'email': user['email'],
                'bio': user.get('bio', ''),
                'country': user.get('country', ''),
                'profile_picture': user.get('profile_picture'),
                'is_verified': user['is_verified'],
                'created_at': user['created_at'].isoformat() if user.get('created_at') and hasattr(user['created_at'], 'isoformat') else None,
                'username_updated_at': username_updated_at.isoformat() if username_updated_at and hasattr(username_updated_at, 'isoformat') else None,
                'fullname_updated_at': fullname_updated_at.isoformat() if fullname_updated_at and hasattr(fullname_updated_at, 'isoformat') else None,
                'position': position,
                'total_likes': total_likes,
                'today_likes': today_likes,
                'since_date': rank_updated_at.isoformat() if rank_updated_at and hasattr(rank_updated_at, 'isoformat') else None,
                'followers_count': followers_count,
                'following_count': following_count,
                'recent_likers': recent_likers,
                'account_status': 'active'
            }), 200
    except Exception as e:
        print("Error in get_profile:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


COOLDOWN_DAYS = 30
COOLDOWN_SECONDS = COOLDOWN_DAYS * 24 * 60 * 60


@profile_bp.route("/profile", methods=["PUT"])
def update_profile():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        fullname = data.get('fullname')
        username = data.get('username')
        bio = data.get('bio')

        if not fullname or not username:
            return jsonify({'success': False, 'message': 'Full name and username are required'}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            is_banned, is_deleted, payload = _load_account_state(cursor, user_id)
            if payload is not None:
                return jsonify({
                    'success': False,
                    'account_status': payload['status'],
                    **payload
                }), 403

            cursor.execute("""
                SELECT username, fullname, username_updated_at, fullname_updated_at
                FROM users WHERE id = %s
            """, (user_id,))
            current = cursor.fetchone()
            if not current:
                return jsonify({'success': False, 'message': 'User not found'}), 404

            current_username = current['username']
            current_fullname = current['fullname']
            username_changed = username != current_username
            fullname_changed = fullname != current_fullname

            now = datetime.now()

            if username_changed and current.get('username_updated_at'):
                elapsed = (now - current['username_updated_at']).total_seconds()
                if elapsed < COOLDOWN_SECONDS:
                    days_left = int((COOLDOWN_SECONDS - elapsed + 86399) // 86400)
                    return jsonify({
                        'success': False,
                        'message': f'Username can only be changed once every 30 days. Next change in {days_left} day(s).'
                    }), 429

            if fullname_changed and current.get('fullname_updated_at'):
                elapsed = (now - current['fullname_updated_at']).total_seconds()
                if elapsed < COOLDOWN_SECONDS:
                    days_left = int((COOLDOWN_SECONDS - elapsed + 86399) // 86400)
                    return jsonify({
                        'success': False,
                        'message': f'Full name can only be changed once every 30 days. Next change in {days_left} day(s).'
                    }), 429

            if username_changed:
                cursor.execute("""
                    SELECT id FROM users 
                    WHERE username = %s AND id != %s
                """, (username, user_id))
                if cursor.fetchone():
                    return jsonify({'success': False, 'message': 'Username already taken'}), 400

            set_parts = ['bio = %s']
            params = [bio]

            if username_changed:
                set_parts.append('username = %s')
                params.append(username)
                set_parts.append('username_updated_at = %s')
                params.append(now)

            if fullname_changed:
                set_parts.append('fullname = %s')
                params.append(fullname)
                set_parts.append('fullname_updated_at = %s')
                params.append(now)

            params.append(user_id)
            query = f"UPDATE users SET {', '.join(set_parts)} WHERE id = %s"
            cursor.execute(query, tuple(params))
            conn.commit()

            return jsonify({
                'success': True,
                'message': 'Profile updated successfully',
                'username_updated_at': now.isoformat() if username_changed else None,
                'fullname_updated_at': now.isoformat() if fullname_changed else None,
            }), 200

    except Exception as e:
        print("Error in update_profile:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


@profile_bp.route("/profile/rank", methods=["GET"])
def get_profile_rank():
    try:
        settle_daily_likes()
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT 
                    ur.user_id,
                    ur.country,
                    ur.total_likes,
                    ur.position,
                    u.username,
                    u.fullname
                FROM user_rankings ur
                JOIN users u ON u.id = ur.user_id
                WHERE ur.user_id = %s
            """, (user_id,))
            rank_data = cursor.fetchone()

            # extras for the shared nav bar: own picture + the latest congratulation card
            # (the nav shows a red dot on the likes icon while that card is still unseen)
            profile_picture = None
            try:
                cursor.execute("SELECT profile_picture FROM users WHERE id = %s", (user_id,))
                _u = cursor.fetchone()
                profile_picture = _u.get('profile_picture') if _u else None
            except Exception:
                profile_picture = None
            card_id = None
            try:
                pos = rank_data['position'] if rank_data else None
                if pos and int(pos) <= 35:
                    cursor.execute(
                        "SELECT id FROM position_card_images WHERE user_id = %s AND position = %s "
                        "ORDER BY id DESC LIMIT 1", (user_id, int(pos)))
                    _c = cursor.fetchone()
                    card_id = int(_c['id']) if _c else None
            except Exception:
                card_id = None

            if rank_data:
                return jsonify({
                    'success': True,
                    'user_id': user_id,
                    'position': rank_data['position'],
                    'total_likes': rank_data['total_likes'],
                    'country': rank_data['country'],
                    'username': rank_data['username'],
                    'fullname': rank_data['fullname'],
                    'profile_picture': profile_picture,
                    'card_id': card_id,
                    'has_data': True
                }), 200
            else:
                return jsonify({
                    'success': True,
                    'user_id': user_id,
                    'position': None,
                    'total_likes': 0,
                    'country': None,
                    'profile_picture': profile_picture,
                    'card_id': None,
                    'has_data': False
                }), 200
    except Exception as e:
        print(f"ERROR: {str(e)}")
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


@profile_bp.route("/profile/picture", methods=["POST"])
def upload_profile_picture():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        if 'profile_picture' not in request.files:
            return jsonify({'success': False, 'message': 'No file provided'}), 400
        file = request.files['profile_picture']
        if file.filename == '':
            return jsonify({'success': False, 'message': 'No file selected'}), 400
        if not allowed_file(file.filename):
            return jsonify({'success': False, 'message': 'File type not allowed. Use PNG, JPG, JPEG or WEBP (GIFs are not allowed)'}), 400

        # reject GIFs / animated images even when the extension was renamed
        head = file.stream.read(16)
        file.stream.seek(0)
        if head[:4] == b'GIF8':
            return jsonify({'success': False, 'message': 'GIF images are not allowed as profile pictures'}), 400
        if head[:4] == b'RIFF' and head[8:12] == b'WEBP':
            data_probe = file.stream.read()
            file.stream.seek(0)
            if b'ANIM' in data_probe[:4096]:
                return jsonify({'success': False, 'message': 'Animated images are not allowed as profile pictures'}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            is_banned, is_deleted, payload = _load_account_state(cursor, user_id)
            if payload is not None:
                return jsonify({
                    'success': False,
                    'account_status': payload['status'],
                    **payload
                }), 403

            cursor.execute("SELECT profile_picture FROM users WHERE id = %s", (user_id,))
            user = cursor.fetchone()
            if user and user.get('profile_picture'):
                try:
                    if storage.delete(user['profile_picture']):
                        print(f"Deleted old profile picture: {user['profile_picture']}")
                except Exception as e:
                    print(f"Error deleting old profile picture: {e}")

        ext = file.filename.rsplit('.', 1)[1].lower()
        filename = f"{user_id}_{datetime.now().strftime('%Y%m%d%H%M%S')}.{ext}"
        db_path = storage.save(file, 'profile_pictures', filename)
        print(f"Profile picture saved: {db_path}")
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET profile_picture = %s WHERE id = %s", (db_path, user_id))
            conn.commit()
        return jsonify({
            'success': True,
            'message': 'Profile picture uploaded successfully',
            'profile_picture': db_path
        }), 200
    except Exception as e:
        print("Error in upload_profile_picture:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@profile_bp.route("/profile/picture", methods=["DELETE"])
def delete_profile_picture():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            is_banned, is_deleted, payload = _load_account_state(cursor, user_id)
            if payload is not None:
                return jsonify({
                    'success': False,
                    'account_status': payload['status'],
                    **payload
                }), 403

            cursor.execute("SELECT profile_picture FROM users WHERE id = %s", (user_id,))
            user = cursor.fetchone()
            old_db_path = user.get('profile_picture') if user else None

            if not old_db_path:
                return jsonify({
                    'success': True,
                    'message': 'No profile picture to remove',
                    'profile_picture': None
                }), 200

            # clear it in the database first, then remove the file
            cursor.execute("UPDATE users SET profile_picture = NULL WHERE id = %s", (user_id,))
            conn.commit()

        # storage.delete only ever touches the upload folder (or the Cloudinary file of that link)
        try:
            if storage.delete(str(old_db_path)):
                print(f"Deleted profile picture: {old_db_path}")
        except Exception as e:
            print(f"Error deleting profile picture file: {e}")

        return jsonify({
            'success': True,
            'message': 'Profile picture removed',
            'profile_picture': None
        }), 200
    except Exception as e:
        print("Error in delete_profile_picture:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@profile_bp.route("/profile/followers", methods=["GET"])
def get_followers():
    """Own followers list. Banned/deleted filtered. Max 99 returned."""
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT COUNT(*) as total
                FROM followers f
                JOIN users u ON u.id = f.follower_id
                WHERE f.following_id = %s
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
            """, (user_id,))
            total_count = cursor.fetchone()
            total_followers = total_count['total'] if total_count else 0

            cursor.execute("""
                SELECT 
                    u.id,
                    u.fullname,
                    u.username,
                    u.profile_picture,
                    u.country,
                    u.is_verified,
                    CASE 
                        WHEN EXISTS (
                            SELECT 1 FROM followers f2 
                            WHERE f2.follower_id = %s AND f2.following_id = u.id
                        ) THEN 1 
                        ELSE 0 
                    END as is_following
                FROM followers f
                JOIN users u ON f.follower_id = u.id
                WHERE f.following_id = %s
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                ORDER BY f.created_at DESC
                LIMIT 99
            """, (user_id, user_id))
            followers = cursor.fetchall()

            followers_list = []
            for follower in followers:
                followers_list.append({
                    'id': follower['id'],
                    'fullname': follower['fullname'],
                    'username': follower['username'],
                    'profile_picture': follower.get('profile_picture'),
                    'country': follower.get('country'),
                    'is_verified': follower['is_verified'],
                    'is_following': follower['is_following'] == 1
                })
            return jsonify({
                'success': True,
                'users': followers_list,
                'total': total_followers,
                'has_more': total_followers > 99
            }), 200
    except Exception as e:
        print("Error in get_followers:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


@profile_bp.route("/profile/following", methods=["GET"])
def get_following():
    """Own following list. Banned/deleted follows filtered."""
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT COUNT(*) as total
                FROM followers f
                JOIN users u ON u.id = f.following_id
                WHERE f.follower_id = %s
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
            """, (user_id,))
            total_count = cursor.fetchone()
            total_following = total_count['total'] if total_count else 0

            cursor.execute("""
                SELECT 
                    u.id,
                    u.fullname,
                    u.username,
                    u.profile_picture,
                    u.country,
                    u.is_verified,
                    1 as is_following
                FROM followers f
                JOIN users u ON f.following_id = u.id
                WHERE f.follower_id = %s
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                ORDER BY f.created_at DESC
            """, (user_id,))
            following = cursor.fetchall()
            following_list = []
            for user in following:
                following_list.append({
                    'id': user['id'],
                    'fullname': user['fullname'],
                    'username': user['username'],
                    'profile_picture': user.get('profile_picture'),
                    'country': user.get('country'),
                    'is_verified': user['is_verified'],
                    'is_following': True
                })
            return jsonify({
                'success': True,
                'users': following_list,
                'total': total_following
            }), 200
    except Exception as e:
        print("Error in get_following:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


@profile_bp.route("/profile/follow/<int:target_id>", methods=["POST"])
def follow_user(target_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        if user_id == target_id:
            return jsonify({'success': False, 'message': 'You cannot add yourself'}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            banned, deleted = _is_hidden_user(cursor, target_id)
            if banned or deleted:
                return jsonify({
                    'success': False,
                    'message': 'User not available',
                    'account_status': 'deleted' if deleted else 'banned'
                }), 403

            cursor.execute("""
                SELECT id FROM followers
                WHERE follower_id = %s AND following_id = %s
            """, (user_id, target_id))
            if cursor.fetchone():
                return jsonify({'success': False, 'message': 'Already added'}), 400
            cursor.execute("""
                INSERT INTO followers (follower_id, following_id)
                VALUES (%s, %s)
            """, (user_id, target_id))
            conn.commit()

        try:
            if record_creator_signal:
                record_creator_signal(user_id, target_id, 'follow')
        except Exception as _e:
            print(f"follow interest signal failed: {_e}")

        return jsonify({
            'success': True,
            'message': 'Added successfully',
            'is_following': True
        }), 200
    except Exception as e:
        print("Error in follow_user:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500


@profile_bp.route("/profile/unfollow/<int:target_id>", methods=["POST"])
def unfollow_user(target_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                DELETE FROM followers
                WHERE follower_id = %s AND following_id = %s
            """, (user_id, target_id))
            conn.commit()

        try:
            if record_creator_signal:
                record_creator_signal(user_id, target_id, 'unfollow')
        except Exception as _e:
            print(f"unfollow interest signal failed: {_e}")

        return jsonify({
            'success': True,
            'message': 'Removed successfully',
            'is_following': False
        }), 200
    except Exception as e:
        print("Error in unfollow_user:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# UPDATE THUMBNAILS
# ==========================================

@profile_bp.route("/profile/updates/thumbnails", methods=["GET"])
@profile_bp.route("/profile/stories/thumbnails", methods=["GET"])   # old URL, kept for existing apps
def get_update_thumbnails():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT s.id, s.image_url, s.fixed, s.privacy, s.created_at,
                       (SELECT COUNT(*) FROM likes l WHERE l.story_id = s.id) AS like_count
                FROM updates s
                WHERE s.user_id = %s
                AND (s.fixed = 1 OR s.expires_at > NOW() OR s.expires_at IS NULL)
                AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                ORDER BY s.fixed DESC, s.created_at DESC
                LIMIT 15
            """, (user_id,))
            updates = cursor.fetchall()
            update_list = []
            for update in updates:
                update_list.append({
                    'id': update['id'],
                    'image_url': update['image_url'],
                    'fixed': bool(update['fixed']),
                    'privacy': update.get('privacy') or 'public',
                    'is_private': (update.get('privacy') == 'private'),
                    'like_count': int(update.get('like_count') or 0),
                    'created_at': update['created_at'].isoformat() if update['created_at'] else None
                })
            return jsonify({'success': True, 'stories': update_list}), 200
    except Exception as e:
        print("Error in get_story_thumbnails:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# FOLLOW_USER V2 — fires notification inline + refuses banned targets
# ==========================================

@profile_bp.route("/follow_user", methods=["POST"])
def follow_user_v2():
    import sys as _sys

    def _log(msg):
        try:
            print(msg, file=_sys.stderr, flush=True)
        except Exception:
            pass

    try:
        follower_id = get_user_id_from_request()
        if not follower_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        raw_target = data.get('user_id')
        if not raw_target:
            return jsonify({'success': False, 'message': 'User ID required'}), 400
        try:
            following_id = int(raw_target)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Invalid user ID'}), 400

        if int(follower_id) == following_id:
            return jsonify({'success': False, 'message': 'You cannot add yourself'}), 400

        _log(f"🔵 [FOLLOW-V2] start follower={follower_id} → following={following_id}")

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT id, fullname, username FROM users WHERE id = %s", (following_id,))
                target = cursor.fetchone()
                if not target:
                    return jsonify({'success': False, 'message': 'User not found'}), 404

                banned, deleted = _is_hidden_user(cursor, following_id)
                if banned or deleted:
                    _log(f"🔵 [FOLLOW-V2] ❌ target is {'deleted' if deleted else 'banned'}")
                    return jsonify({
                        'success': False,
                        'message': 'User not available',
                        'account_status': 'deleted' if deleted else 'banned'
                    }), 403

                cursor.execute(
                    "SELECT id FROM user_blocks WHERE blocker_id = %s AND blocked_id = %s",
                    (following_id, follower_id)
                )
                if cursor.fetchone():
                    return jsonify({'success': False, 'message': 'Action not allowed'}), 403

                cursor.execute(
                    "SELECT id, fullname, username, profile_picture FROM users WHERE id = %s",
                    (follower_id,)
                )
                actor = cursor.fetchone()
                if not actor:
                    return jsonify({'success': False, 'message': 'Your account could not be found'}), 400

                actor_name = actor.get('fullname') or actor.get('username') or 'Someone'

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

                notification_id = None
                try:
                    image_url = actor.get('profile_picture')
                    if image_url:
                        if '/uploads/' in image_url and not image_url.startswith('/static/'):
                            image_url = image_url.replace('/uploads/', '/static/uploads/')
                        if not image_url.startswith('/') and not image_url.startswith('http'):
                            image_url = '/' + image_url

                    cursor.execute(
                        """
                        INSERT INTO follow_notifications (user_id, actor_id, message, image_url)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (following_id, follower_id, f"{actor_name} added you", image_url)
                    )
                    notification_id = cursor.lastrowid
                    _log(f"🔵 [FOLLOW-V2] ✅ notification inserted id={notification_id}")
                except Exception as notif_err:
                    _log(f"🔵 [FOLLOW-V2] ❌ notification insert FAILED: {notif_err}")
                    import traceback
                    traceback.print_exc(file=_sys.stderr)

            try:
                if record_creator_signal:
                    record_creator_signal(follower_id, following_id, 'follow')
                    _log(f"🔵 [FOLLOW-V2] ✅ interest signal applied")
            except Exception as _ie:
                _log(f"🔵 [FOLLOW-V2] ❌ interest signal failed: {_ie}")

            return jsonify({
                'success': True,
                'message': 'Added successfully',
                'is_following': True,
                'notification_created': notification_id is not None,
                'notification_id': notification_id
            }), 200
        finally:
            try: conn.rollback()
            except Exception: pass
            db.return_connection(conn)
    except Exception as e:
        _log(f"🔵 [FOLLOW-V2] top-level error: {e}")
        import traceback
        traceback.print_exc(file=_sys.stderr)
        return jsonify({'success': False, 'message': str(e)}), 500


@profile_bp.route("/profile/mutual", methods=["GET"])
def get_mutual_friends():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        limit = request.args.get('limit', 200, type=int)
        if limit is None or limit <= 0:
            limit = 200
        if limit > 500:
            limit = 500

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                is_banned, is_deleted, payload = _load_account_state(cursor, user_id)
                if payload is not None:
                    return jsonify({
                        'success': False,
                        'account_status': payload['status'],
                        **payload
                    }), 403

                cursor.execute("""
                    SELECT
                        u.id,
                        u.fullname,
                        u.username,
                        u.profile_picture,
                        u.country,
                        u.is_verified
                    FROM followers f_out
                    JOIN followers f_in
                        ON f_in.follower_id = f_out.following_id
                       AND f_in.following_id = f_out.follower_id
                    JOIN users u
                        ON u.id = f_out.following_id
                    WHERE f_out.follower_id = %s
                      AND u.id <> %s
                      AND (u.is_banned = 0 OR u.is_banned IS NULL)
                      AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                      AND NOT EXISTS (
                          SELECT 1 FROM user_blocks ub
                          WHERE (ub.blocker_id = %s AND ub.blocked_id = u.id)
                             OR (ub.blocker_id = u.id AND ub.blocked_id = %s)
                      )
                    ORDER BY u.fullname ASC, u.id ASC
                    LIMIT %s
                """, (user_id, user_id, user_id, user_id, limit))
                rows = cursor.fetchall()

                mutual = [{
                    'id': r['id'],
                    'fullname': r['fullname'],
                    'username': r['username'],
                    'profile_picture': r.get('profile_picture'),
                    'country': r.get('country'),
                    'is_verified': bool(r.get('is_verified', 0)),
                } for r in rows]

                return jsonify({
                    'success': True,
                    'users': mutual,
                    'total': len(mutual)
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print("Error in get_mutual_friends:", str(e))
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500