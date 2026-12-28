# likes_routes.py
from flask import Blueprint, request, jsonify
from models.db import db
from services.jwt_service import verify_token
from services import rank_service
from services.daily_likes import settle_daily_likes

likes_bp = Blueprint("likes", __name__)

print("✅ likes_routes.py LOADED — ban-aware build v2")


def get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')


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
# LIKES STATS
# ==========================================

@likes_bp.route("/likes/stats", methods=["GET"])
def get_likes_stats():
    try:
        settle_daily_likes()
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            viewer_banned, viewer_deleted = _is_hidden_user(cursor, user_id)

            # Today = from the FIRST like received today until now (resets each day).
            # The elapsed time is computed by the DB so timezones never matter.
            cursor.execute(
                """
                SELECT COUNT(*) AS today_likes,
                       TIMESTAMPDIFF(SECOND, MIN(l.created_at), NOW()) AS elapsed
                FROM likes l
                JOIN updates s ON l.story_id = s.id
                WHERE s.user_id = %s
                AND DATE(l.created_at) = CURDATE()
                AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                """,
                (user_id,)
            )
            today_result = cursor.fetchone() or {}
            today_likes = int(today_result.get('today_likes') or 0)
            today_elapsed = today_result.get('elapsed')
            today_elapsed = max(0, int(today_elapsed)) if (today_likes and today_elapsed is not None) else None

            # Likes received this calendar month (for the "+x.x% on this month" line)
            cursor.execute(
                """
                SELECT COUNT(*) AS month_likes
                FROM likes l
                JOIN updates s ON l.story_id = s.id
                WHERE s.user_id = %s
                AND l.created_at >= DATE_FORMAT(NOW(), '%%Y-%%m-01')
                AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                """,
                (user_id,)
            )
            month_likes = int((cursor.fetchone() or {}).get('month_likes') or 0)

            def format_likes(num):
                if num >= 1000000:
                    return f"{num/1000000:.1f}M"
                elif num >= 1000:
                    return f"{num/1000:.1f}K"
                return str(num)

            if viewer_banned or viewer_deleted:
                return jsonify({
                    'success': True,
                    'user_id': user_id,
                    'total_likes': 0,
                    'total_likes_formatted': '0',
                    'today_likes': 0,
                    'today_likes_formatted': '+0',
                    'today_elapsed_seconds': None,
                    'month_likes': 0,
                    'month_percent': 0.0,
                    'position_limit': rank_service.TOP_LIMIT,
                    'position_trend': None,
                    'country': None,
                    'user_position': None,
                    'account_status': 'deleted' if viewer_deleted else 'banned'
                }), 200

            # Fresh position, then detect up/down moves (arrows + congratulation card)
            cursor.execute("SELECT country FROM user_rankings WHERE user_id = %s", (user_id,))
            _r = cursor.fetchone()
            if _r and _r.get('country'):
                try:
                    _force_recalc_country(cursor, _r['country'])
                    conn.commit()
                except Exception as e:
                    print(f"stats recalc failed: {e}")
                rank_service.sync_country_position_changes(_r['country'], background_cards=True)

            cursor.execute(
                "SELECT position, total_likes, country FROM user_rankings WHERE user_id = %s",
                (user_id,)
            )
            rank_data = cursor.fetchone()

            if rank_data:
                position = rank_data['position']
                total_likes = rank_data['total_likes']
                country = rank_data['country']
            else:
                cursor.execute("SELECT country FROM users WHERE id = %s", (user_id,))
                user = cursor.fetchone()
                country = user.get('country', '') if user else ''
                total_likes = 0
                position = None

            # total_likes only holds MERGED likes; today's likes wait in pending_likes until
            # midnight, but month_likes already counts them -> include them in the base so
            # the percentage is exact (no artificial 100% ceiling).
            try:
                cursor.execute(
                    "SELECT pending_likes FROM user_rankings WHERE user_id = %s AND pending_date = CURDATE()",
                    (user_id,))
                _pend = int((cursor.fetchone() or {}).get('pending_likes') or 0)
            except Exception:
                _pend = 0
            _all_likes = int(total_likes or 0) + _pend
            month_percent = round((month_likes / _all_likes) * 100.0, 2) if _all_likes else 0.0

            return jsonify({
                'success': True,
                'user_id': user_id,
                'total_likes': total_likes,
                'total_likes_formatted': format_likes(total_likes),
                'month_likes': month_likes,
                'month_percent': month_percent,
                'today_likes': today_likes,
                'today_likes_formatted': f"+{format_likes(today_likes)}",
                'today_elapsed_seconds': today_elapsed,
                'country': country,
                'user_position': position,
                'position_limit': rank_service.TOP_LIMIT,
                'position_trend': rank_service.get_trend(cursor, user_id),
                'position_card': rank_service.get_card_for_position(conn, cursor, user_id, position, country),
            }), 200
    except Exception as e:
        print(f"Error in get_likes_stats: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# CONGRATULATION CARD IMAGE (only when the user taps Download)
# ==========================================

@likes_bp.route("/likes/card/image", methods=["POST"])
def get_card_image():
    user_id = get_user_id_from_request()
    if not user_id:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    try:
        card_id = int(data.get('card_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'Card not found'}), 404
    country_name = str(data.get('country_name') or '').strip()[:100] or None
    stamp = str(data.get('stamp') or '').strip()[:60] or None     # "On 27 Dec 2026, 4:07 PM" as the app shows it
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            url = rank_service.make_card_image(conn, cursor, user_id, card_id, country_name, stamp)
        if not url:
            return jsonify({'success': False, 'message': 'Card not found'}), 404
        return jsonify({'success': True, 'url': url}), 200
    except Exception as e:
        print(f"Error in get_card_image: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': 'Could not make the card image'}), 500
    finally:
        db.return_connection(conn)


# ==========================================
# COUNTRY TOP
# ==========================================

@likes_bp.route("/likes/country/top", methods=["GET"])
def get_country_top_likes():
    try:
        settle_daily_likes()
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        country_code = request.args.get('country', 'US')
        limit = request.args.get('limit', 35, type=int)

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    ur.user_id,
                    ur.position,
                    ur.total_likes,
                    ur.country,
                    u.username,
                    u.fullname,
                    u.profile_picture
                FROM user_rankings ur
                JOIN users u ON u.id = ur.user_id
                WHERE ur.country = %s
                  AND ur.position IS NOT NULL
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                ORDER BY ur.position ASC
                LIMIT %s
                """,
                (country_code, limit)
            )
            rankings = cursor.fetchall()

            # likes each listed user received today (one grouped query)
            today_map = {}
            ids = [int(r['user_id']) for r in rankings]
            if ids:
                ph = ",".join(["%s"] * len(ids))
                cursor.execute(
                    f"""
                    SELECT s.user_id, COUNT(*) AS c
                    FROM likes l
                    JOIN updates s ON l.story_id = s.id
                    WHERE s.user_id IN ({ph})
                      AND l.created_at >= CURDATE()
                      AND l.created_at < CURDATE() + INTERVAL 1 DAY
                      AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                    GROUP BY s.user_id
                    """,
                    tuple(ids)
                )
                today_map = {int(r['user_id']): int(r['c']) for r in cursor.fetchall()}

            user_list = [{
                'id': rank['user_id'],
                'position': rank['position'],
                'like_count': rank['total_likes'],
                'today_likes': today_map.get(int(rank['user_id']), 0),
                'username': rank['username'],
                'fullname': rank['fullname'],
                'profile_picture': rank.get('profile_picture'),
                'country': rank['country']
            } for rank in rankings]

            cursor.execute(
                """
                SELECT COUNT(*) as total
                FROM user_rankings ur
                JOIN users u ON u.id = ur.user_id
                WHERE ur.country = %s
                  AND ur.position IS NOT NULL
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                """,
                (country_code,)
            )
            total_users = cursor.fetchone()['total'] or 0

            return jsonify({
                'success': True,
                'country': country_code,
                'users': user_list,
                'total_users': total_users,
                'limit': limit
            }), 200
    except Exception as e:
        print(f"Error in get_country_top_likes: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# RECENT LIKES
# ==========================================

@likes_bp.route("/likes/recent", methods=["GET"])
def get_recent_likes():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        limit = request.args.get('limit', 25, type=int)

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    u.id,
                    u.fullname,
                    u.username,
                    u.profile_picture,
                    MAX(l.created_at) AS created_at
                FROM likes l
                JOIN updates s ON l.story_id = s.id
                JOIN users u ON l.user_id = u.id
                WHERE s.user_id = %s
                  AND l.user_id != %s
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                  AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                GROUP BY u.id, u.fullname, u.username, u.profile_picture
                ORDER BY created_at DESC
                LIMIT %s
                """,
                (user_id, user_id, limit)
            )
            users = cursor.fetchall()

            formatted_users = [{
                'id': u['id'],
                'fullname': u['fullname'],
                'username': u['username'],
                'profile_picture': u.get('profile_picture'),
                'liked_at': u['created_at'].isoformat() if u.get('created_at') and hasattr(u['created_at'], 'isoformat') else None
            } for u in users]

            cursor.execute(
                """
                SELECT COUNT(DISTINCT l.user_id) AS total_likers
                FROM likes l
                JOIN updates s ON l.story_id = s.id
                JOIN users u ON l.user_id = u.id
                WHERE s.user_id = %s
                  AND l.user_id != %s
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                  AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                """,
                (user_id, user_id)
            )
            total_likers = int((cursor.fetchone() or {}).get('total_likers') or 0)

            return jsonify({
                'success': True,
                'users': formatted_users,
                'total_likers': total_likers
            }), 200
    except Exception as e:
        print(f"Error in get_recent_likes: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# ALL LIKERS (grouped by time on the client)
# ==========================================

@likes_bp.route("/likes/likers", methods=["GET"])
def get_all_likers():
    """Every unique user who liked this user's updates, newest first.
    like_count = how many of this user's updates that person liked.
    bucket is computed by the DB (today / yesterday / week / month / earlier)
    so the server clock decides, never the phone's timezone."""
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        limit = max(1, min(request.args.get('limit', 300, type=int), 500))
        # ?user_id=<id> lists another user's likers (profile page); default = my own
        target_id = request.args.get('user_id', type=int) or user_id
        viewing_other = int(target_id) != int(user_id)

        conn = db.get_connection()
        with conn.cursor() as cursor:
            if viewing_other:
                # hidden only when THEY blocked me; if only I blocked them the list stays visible
                cursor.execute(
                    "SELECT 1 FROM user_blocks WHERE blocker_id = %s AND blocked_id = %s LIMIT 1",
                    (target_id, user_id)
                )
                if cursor.fetchone():
                    return jsonify({'success': True, 'likers': [], 'total': 0}), 200
            cursor.execute(
                """
                SELECT t.*,
                       CASE
                           WHEN DATE(t.last_liked_at) = CURDATE() THEN 'today'
                           WHEN DATE(t.last_liked_at) = CURDATE() - INTERVAL 1 DAY THEN 'yesterday'
                           WHEN YEARWEEK(t.last_liked_at, 1) = YEARWEEK(CURDATE(), 1) THEN 'week'
                           WHEN DATE_FORMAT(t.last_liked_at, '%%Y-%%m') = DATE_FORMAT(CURDATE(), '%%Y-%%m') THEN 'month'
                           ELSE 'earlier'
                       END AS bucket
                FROM (
                    SELECT
                        u.id,
                        u.fullname,
                        u.username,
                        u.profile_picture,
                        COUNT(*) AS like_count,
                        MAX(l.created_at) AS last_liked_at
                    FROM likes l
                    JOIN updates s ON l.story_id = s.id
                    JOIN users u ON l.user_id = u.id
                    WHERE s.user_id = %s
                      AND l.user_id != %s
                      AND (u.is_banned = 0 OR u.is_banned IS NULL)
                      AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                      AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                      AND NOT EXISTS (
                          SELECT 1 FROM user_blocks b
                          WHERE (b.blocker_id = %s AND b.blocked_id = u.id)
                             OR (b.blocker_id = u.id AND b.blocked_id = %s)
                      )
                    GROUP BY u.id, u.fullname, u.username, u.profile_picture
                ) t
                ORDER BY t.last_liked_at DESC
                LIMIT %s
                """,
                (target_id, target_id, user_id, user_id, limit)
            )
            rows = cursor.fetchall() or []

            likers = [{
                'id': r['id'],
                'fullname': r['fullname'],
                'username': r['username'],
                'profile_picture': r.get('profile_picture'),
                'like_count': int(r['like_count'] or 0),
                'liked_at': r['last_liked_at'].isoformat() if r.get('last_liked_at') and hasattr(r['last_liked_at'], 'isoformat') else None,
                'bucket': r['bucket'],
            } for r in rows]

            return jsonify({'success': True, 'likers': likers, 'total': len(likers)}), 200
    except Exception as e:
        print(f"Error in get_all_likers: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# SEARCH
# ==========================================

@likes_bp.route("/likes/search", methods=["GET"])
def search_users():
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        query = request.args.get('q', '')
        limit = request.args.get('limit', 50, type=int)

        if not query:
            return jsonify({'success': True, 'users': [], 'total': 0, 'query': ''}), 200

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    u.id,
                    u.username,
                    u.fullname,
                    u.profile_picture,
                    u.country,
                    ur.position,
                    ur.total_likes
                FROM users u
                LEFT JOIN user_rankings ur ON u.id = ur.user_id
                WHERE (u.username LIKE %s OR u.fullname LIKE %s)
                  AND (u.is_banned = 0 OR u.is_banned IS NULL)
                  AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                ORDER BY
                    CASE
                        WHEN u.username LIKE %s THEN 0
                        WHEN u.fullname LIKE %s THEN 1
                        ELSE 2
                    END,
                    u.fullname ASC
                LIMIT %s
                """,
                (f"%{query}%", f"%{query}%", f"{query}%", f"{query}%", limit)
            )
            users = cursor.fetchall()

            result = [{
                'id': user['id'],
                'username': user['username'],
                'fullname': user['fullname'],
                'profile_picture': user.get('profile_picture'),
                'country': user.get('country'),
                'position': user.get('position'),
                'total_likes': user.get('total_likes', 0)
            } for user in users]

            return jsonify({
                'success': True,
                'users': result,
                'total': len(result),
                'query': query
            }), 200
    except Exception as e:
        print(f"Error in search_users: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# COUNTRIES
# ==========================================

# ==========================================
# COUNTRIES
# ==========================================

@likes_bp.route("/countries", methods=["GET"])
def get_countries():
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT DISTINCT country as code
                FROM users
                WHERE country IS NOT NULL AND country != ''
                  AND (is_banned = 0 OR is_banned IS NULL)
                  AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
                ORDER BY country ASC
                """
            )
            results = cursor.fetchall()

            country_names = {
                'AF': 'Afghanistan', 'AL': 'Albania', 'DZ': 'Algeria', 'AD': 'Andorra',
                'AO': 'Angola', 'AR': 'Argentina', 'AM': 'Armenia', 'AU': 'Australia',
                'AT': 'Austria', 'AZ': 'Azerbaijan', 'BS': 'Bahamas', 'BH': 'Bahrain',
                'BD': 'Bangladesh', 'BB': 'Barbados', 'BY': 'Belarus', 'BE': 'Belgium',
                'BZ': 'Belize', 'BJ': 'Benin', 'BT': 'Bhutan', 'BO': 'Bolivia',
                'BA': 'Bosnia and Herzegovina', 'BW': 'Botswana', 'BR': 'Brazil',
                'BN': 'Brunei', 'BG': 'Bulgaria', 'BF': 'Burkina Faso', 'BI': 'Burundi',
                'KH': 'Cambodia', 'CM': 'Cameroon', 'CA': 'Canada', 'CV': 'Cape Verde',
                'CF': 'Central African Republic', 'TD': 'Chad', 'CL': 'Chile',
                'CN': 'China', 'CO': 'Colombia', 'KM': 'Comoros', 'CG': 'Congo',
                'CR': 'Costa Rica', 'HR': 'Croatia', 'CU': 'Cuba', 'CY': 'Cyprus',
                'CZ': 'Czech Republic', 'DK': 'Denmark', 'DJ': 'Djibouti', 'DM': 'Dominica',
                'DO': 'Dominican Republic', 'EC': 'Ecuador', 'EG': 'Egypt',
                'SV': 'El Salvador', 'GQ': 'Equatorial Guinea', 'ER': 'Eritrea',
                'EE': 'Estonia', 'SZ': 'Eswatini', 'ET': 'Ethiopia', 'FJ': 'Fiji',
                'FI': 'Finland', 'FR': 'France', 'GA': 'Gabon', 'GM': 'Gambia',
                'GE': 'Georgia', 'DE': 'Germany', 'GH': 'Ghana', 'GR': 'Greece',
                'GT': 'Guatemala', 'GN': 'Guinea', 'GW': 'Guinea-Bissau', 'GY': 'Guyana',
                'HT': 'Haiti', 'HN': 'Honduras', 'HU': 'Hungary', 'IS': 'Iceland',
                'IN': 'India', 'ID': 'Indonesia', 'IR': 'Iran', 'IQ': 'Iraq',
                'IE': 'Ireland', 'IL': 'Israel', 'IT': 'Italy', 'JM': 'Jamaica',
                'JP': 'Japan', 'JO': 'Jordan', 'KZ': 'Kazakhstan', 'KE': 'Kenya',
                'KI': 'Kiribati', 'KP': 'North Korea', 'KR': 'South Korea',
                'KW': 'Kuwait', 'KG': 'Kyrgyzstan', 'LA': 'Laos', 'LV': 'Latvia',
                'LB': 'Lebanon', 'LS': 'Lesotho', 'LR': 'Liberia', 'LY': 'Libya',
                'LI': 'Liechtenstein', 'LT': 'Lithuania', 'LU': 'Luxembourg',
                'MG': 'Madagascar', 'MW': 'Malawi', 'MY': 'Malaysia', 'MV': 'Maldives',
                'ML': 'Mali', 'MT': 'Malta', 'MH': 'Marshall Islands', 'MR': 'Mauritania',
                'MU': 'Mauritius', 'MX': 'Mexico', 'FM': 'Micronesia', 'MD': 'Moldova',
                'MC': 'Monaco', 'MN': 'Mongolia', 'ME': 'Montenegro', 'MA': 'Morocco',
                'MZ': 'Mozambique', 'MM': 'Myanmar', 'NA': 'Namibia', 'NR': 'Nauru',
                'NP': 'Nepal', 'NL': 'Netherlands', 'NZ': 'New Zealand', 'NI': 'Nicaragua',
                'NE': 'Niger', 'NG': 'Nigeria', 'NO': 'Norway', 'OM': 'Oman',
                'PK': 'Pakistan', 'PW': 'Palau', 'PA': 'Panama', 'PG': 'Papua New Guinea',
                'PY': 'Paraguay', 'PE': 'Peru', 'PH': 'Philippines', 'PL': 'Poland',
                'PT': 'Portugal', 'QA': 'Qatar', 'RO': 'Romania', 'RU': 'Russia',
                'RW': 'Rwanda', 'KN': 'Saint Kitts and Nevis', 'LC': 'Saint Lucia',
                'VC': 'Saint Vincent and the Grenadines', 'WS': 'Samoa',
                'SM': 'San Marino', 'ST': 'Sao Tome and Principe', 'SA': 'Saudi Arabia',
                'SN': 'Senegal', 'RS': 'Serbia', 'SC': 'Seychelles', 'SL': 'Sierra Leone',
                'SG': 'Singapore', 'SK': 'Slovakia', 'SI': 'Slovenia',
                'SB': 'Solomon Islands', 'SO': 'Somalia', 'ZA': 'South Africa',
                'ES': 'Spain', 'LK': 'Sri Lanka', 'SD': 'Sudan', 'SR': 'Suriname',
                'SE': 'Sweden', 'CH': 'Switzerland', 'SY': 'Syria', 'TW': 'Taiwan',
                'TJ': 'Tajikistan', 'TZ': 'Tanzania', 'TH': 'Thailand',
                'TL': 'Timor-Leste', 'TG': 'Togo', 'TO': 'Tonga', 'TT': 'Trinidad and Tobago',
                'TN': 'Tunisia', 'TR': 'Turkey', 'TM': 'Turkmenistan', 'TV': 'Tuvalu',
                'UG': 'Uganda', 'UA': 'Ukraine', 'AE': 'United Arab Emirates',
                'GB': 'United Kingdom', 'US': 'United States', 'UY': 'Uruguay',
                'UZ': 'Uzbekistan', 'VU': 'Vanuatu', 'VA': 'Vatican City',
                'VE': 'Venezuela', 'VN': 'Vietnam', 'YE': 'Yemen', 'ZM': 'Zambia',
                'ZW': 'Zimbabwe'
            }

            countries = [{
                'code': row['code'],
                'name': country_names.get(row['code'], row['code'])
            } for row in results]

            return jsonify({'success': True, 'countries': countries}), 200
    except Exception as e:
        print(f"Error in get_countries: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500 
        
# ---------------------------------------------------------------
# Add this to likes_routes.py (it reuses db, jsonify, get_user_id_from_request,
# _is_hidden_user that already exist in that file).
#
# Only users ranked in the TOP 35 of their own country (user_rankings.position)
# may pin a update/post.
# ---------------------------------------------------------------

PIN_TOP_LIMIT = 35


# ── Helper: force-recalc a country's ranking (bypasses the 5s cooldown
#    in story_routes.recalculate_country_ranking) ────────────────────
def _force_recalc_country(cursor, country):
    if not country:
        return
    cursor.execute("""
        UPDATE user_rankings ur
        JOIN (
            SELECT user_id,
                   ROW_NUMBER() OVER (ORDER BY total_likes DESC, user_id ASC) AS new_position
            FROM user_rankings
            WHERE country = %s
        ) ranked ON ranked.user_id = ur.user_id
        SET ur.position = ranked.new_position,
            ur.ranking_dirty = 0,
            ur.last_recalculated = NOW()
        WHERE ur.country = %s
    """, (country, country))


def can_user_pin(cursor, user_id, conn=None):
    """True if the user is banned/deleted-free and in the top PIN_TOP_LIMIT
    of their country ranking.

    Self-heals:
      - Creates a `user_rankings` row if the user has none.
      - Forces a fresh recalc of the country ranking before reading position,
        so a stale `999` default never yields a false negative for a user who
        actually belongs in the top N.
    """
    banned, deleted = _is_hidden_user(cursor, user_id)
    if banned or deleted:
        return False

    cursor.execute("SELECT country FROM users WHERE id = %s", (user_id,))
    u = cursor.fetchone()
    country = (u.get('country') if u else None) or None

    # Ensure ranking row exists
    cursor.execute("SELECT user_id FROM user_rankings WHERE user_id = %s", (user_id,))
    if not cursor.fetchone():
        if country:
            try:
                cursor.execute(
                    "INSERT INTO user_rankings (user_id, country, total_likes, position, ranking_dirty) "
                    "VALUES (%s, %s, 0, 999, 0)",
                    (user_id, country)
                )
                if conn is not None:
                    conn.commit()
            except Exception:
                pass
        return False

    # Force a fresh recalc so `position` is not stale
    if country:
        try:
            _force_recalc_country(cursor, country)
            if conn is not None:
                conn.commit()
        except Exception as e:
            print(f"can_user_pin recalc failed: {e}")

    cursor.execute(
        "SELECT position FROM user_rankings WHERE user_id = %s",
        (user_id,)
    )
    row = cursor.fetchone()
    if not row or row.get('position') is None:
        return False
    return int(row['position']) <= PIN_TOP_LIMIT


@likes_bp.route("/likes/pin-eligibility", methods=["GET"])
def get_pin_eligibility():
    try:
        settle_daily_likes()
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                allowed = can_user_pin(cursor, user_id, conn)
            return jsonify({
                'success': True,
                'can_pin': allowed,
                'limit': PIN_TOP_LIMIT
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"Error in get_pin_eligibility: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ---------------------------------------------------------------
# In your update upload route (POST /api/update/upload), enforce it server-side:
#
#   from routes.likes_routes import can_user_pin   # adjust import path
#   ...
#   fixed = request.form.get('fixed') == '1'
#   if fixed:
#       with conn.cursor() as cursor:
#           if not can_user_pin(cursor, user_id):
#               return jsonify({'success': False,
#                               'message': 'Only top 35 users in your country can pin'}), 403
# ---------------------------------------------------------------