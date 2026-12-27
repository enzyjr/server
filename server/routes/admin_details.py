"""Admin: detail pages for a user, update, ad, advertiser and sound."""

from flask import jsonify
from datetime import datetime
from models.db import db
from routes.admin_common import BROKEN_FALLBACK, DEFAULT_AVATAR, _compute_update_status, _pick_ad_image_col, _require_admin, admin_bp, format_bytes, format_duration, get_full_image_url
from routes.admin_users import get_user_details


def _find_replies_table(cursor):
    for t in ['story_replies', 'story_comments', 'story_reply', 'story_comment', 'replies', 'comments']:
        try:
            cursor.execute(f"SELECT id FROM {t} LIMIT 1")
            cursor.fetchone()
            for col in ['story_id', 'storyId', 'parent_story_id']:
                try:
                    cursor.execute(f"SELECT {col} FROM {t} LIMIT 1")
                    cursor.fetchone()
                    return t, col
                except Exception:
                    continue
        except Exception:
            continue
    return None, None

@admin_bp.route("/details/user/<int:user_id>", methods=["GET"])
def details_user(user_id):
    return get_user_details(user_id)

@admin_bp.route("/details/update/<int:update_id>", methods=["GET"])
@admin_bp.route("/details/story/<int:update_id>", methods=["GET"])   # old URL, kept for existing apps
def details_update(update_id):
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT s.*, u.username, u.fullname, u.profile_picture, u.id AS owner_id
                    FROM updates s LEFT JOIN users u ON s.user_id = u.id
                    WHERE s.id = %s
                """, (update_id,))
                s = cursor.fetchone()
                if not s:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404
                cursor.execute("SELECT COUNT(*) AS c FROM likes WHERE story_id = %s", (update_id,))
                likes = cursor.fetchone()['c'] or 0
                cursor.execute("SELECT COUNT(*) AS c FROM update_report WHERE story_id = %s", (update_id,))
                reports = cursor.fetchone()['c'] or 0

                replies_count = 0
                replies_table, replies_col = _find_replies_table(cursor)
                if replies_table and replies_col:
                    try:
                        cursor.execute(f"SELECT COUNT(*) AS c FROM {replies_table} WHERE {replies_col} = %s", (update_id,))
                        replies_count = cursor.fetchone()['c'] or 0
                    except Exception as e:
                        print(f"[replies count fail] {e}")

                moment_emoji = None
                moment_name = s.get('moment')
                if moment_name:
                    for emoji_col in ['emoji', 'icon', 'symbol']:
                        try:
                            cursor.execute(
                                f"SELECT {emoji_col} AS emoji FROM moments WHERE LOWER(name) = LOWER(%s) LIMIT 1",
                                (moment_name,)
                            )
                            row = cursor.fetchone()
                            if row and row.get('emoji'):
                                moment_emoji = row['emoji']
                                break
                        except Exception:
                            continue

                now = datetime.now()
                status, is_expired, is_fixed, is_deleted = _compute_update_status(s, now)

                return jsonify({'success': True, 'story': {
                    'id': s['id'],
                    'image_url': get_full_image_url(s.get('image_url'), BROKEN_FALLBACK),
                    'moment': moment_name,
                    'moment_emoji': moment_emoji or '📸',
                    'description': s.get('description'),
                    'privacy': s.get('privacy'),
                    'link': s.get('link'),
                    'created_at': s['created_at'].isoformat() if s.get('created_at') else None,
                    'expires_at': s['expires_at'].isoformat() if s.get('expires_at') else None,
                    'is_expired': is_expired,
                    'status': status,
                    'is_admin_deleted': is_deleted,
                    'is_fixed': is_fixed,
                    'likes': likes,
                    'reports': reports,
                    'replies': replies_count,
                    'owner_id': s.get('owner_id'),
                    'owner_username': s.get('username') or 'unknown',
                    'owner_fullname': s.get('fullname') or '',
                    'owner_profile_picture': get_full_image_url(s.get('profile_picture'), DEFAULT_AVATAR)
                }}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/details/ad/<int:ad_id>", methods=["GET"])
def details_ad(ad_id):
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                ad_img_col = _pick_ad_image_col(cursor)
                img_select = f"ad.{ad_img_col} AS banner" if ad_img_col else "NULL AS banner"
                cursor.execute(f"""
                    SELECT ad.*, {img_select},
                        adv.business_name AS advertiser_name, adv.region AS advertiser_region,
                        adv.business_type AS advertiser_type, adv.is_verified AS advertiser_verified,
                        adv.wallet_balance AS advertiser_wallet, adv.email AS advertiser_email,
                        adv.id AS advertiser_id
                    FROM ads ad
                    LEFT JOIN advertisers adv ON ad.advertiser_id = adv.id
                    WHERE ad.id = %s
                """, (ad_id,))
                ad = cursor.fetchone()
                if not ad:
                    return jsonify({'success': False, 'message': 'Ad not found'}), 404

                clicks = 0
                try:
                    cursor.execute("SELECT COUNT(*) AS c FROM ad_clicks WHERE ad_id = %s", (ad_id,))
                    clicks = cursor.fetchone()['c'] or 0
                except Exception:
                    pass

                return jsonify({'success': True, 'ad': {
                    'id': ad.get('id'),
                    'title': ad.get('title') or ad.get('ad_title') or ad.get('business_name') or f"Ad #{ad_id}",
                    'description': ad.get('description') or ad.get('ad_description'),
                    'business_name': ad.get('advertiser_name') or ad.get('business_name'),
                    'advertiser_id': ad.get('advertiser_id'),
                    'advertiser_region': ad.get('advertiser_region'),
                    'advertiser_type': ad.get('advertiser_type'),
                    'advertiser_verified': bool(ad.get('advertiser_verified', 0)),
                    'advertiser_wallet': ad.get('advertiser_wallet'),
                    'image_url': get_full_image_url(ad.get('banner'), BROKEN_FALLBACK),
                    'status': ad.get('status') if ad.get('status') is not None else ad.get('is_active'),
                    'clicks': clicks,
                    'region': ad.get('region') or ad.get('advertiser_region'),
                    'created_at': ad['created_at'].isoformat() if ad.get('created_at') else None,
                    'is_admin_deleted': bool(ad.get('is_admin_deleted', 0)),
                    'admin_delete_reason': ad.get('admin_delete_reason'),
                    'is_suspended': bool(ad.get('is_suspended', 0)),
                    'suspend_reason': ad.get('suspend_reason'),
                    'suspended_at': ad['suspended_at'].isoformat() if ad.get('suspended_at') else None,
                    'suspend_expires_at': ad['suspend_expires_at'].isoformat() if ad.get('suspend_expires_at') else None,
                }}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/details/advertiser/<int:adv_id>", methods=["GET"])
def details_advertiser(adv_id):
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT * FROM advertisers WHERE id = %s", (adv_id,))
                a = cursor.fetchone()
                if not a:
                    return jsonify({'success': False, 'message': 'Advertiser not found'}), 404

                ad_img_col = _pick_ad_image_col(cursor)
                img_select = f"ad.{ad_img_col} AS banner" if ad_img_col else "NULL AS banner"
                try:
                    cursor.execute(f"""
                        SELECT ad.id, ad.business_name, {img_select},
                            ad.status, ad.created_at
                        FROM ads ad WHERE ad.advertiser_id = %s
                        ORDER BY ad.created_at DESC LIMIT 20
                    """, (adv_id,))
                    ads = cursor.fetchall()
                except Exception:
                    ads = []

                total_clicks = 0
                try:
                    cursor.execute("""
                        SELECT COUNT(*) AS c FROM ad_clicks ac
                        JOIN ads ad ON ac.ad_id = ad.id
                        WHERE ad.advertiser_id = %s
                    """, (adv_id,))
                    total_clicks = cursor.fetchone()['c'] or 0
                except Exception:
                    total_clicks = 0

                return jsonify({'success': True, 'advertiser': {
                    'id': a.get('id'),
                    'business_name': a.get('business_name'),
                    'business_type': a.get('business_type'),
                    'email': a.get('email'),
                    'region': a.get('region'),
                    'is_verified': bool(a.get('is_verified', 0)),
                    'is_banned': bool(a.get('is_banned', 0)),
                    'ban_reason': a.get('ban_reason'),
                    'banned_at': a['banned_at'].isoformat() if a.get('banned_at') else None,
                    'ban_expires_at': a['ban_expires_at'].isoformat() if a.get('ban_expires_at') else None,
                    'wallet_balance': float(a.get('wallet_balance') or 0),
                    'created_at': a['created_at'].isoformat() if a.get('created_at') else None,
                    'is_admin_deleted': bool(a.get('is_admin_deleted', 0)),
                    'admin_delete_reason': a.get('admin_delete_reason'),
                    'ads_count': len(ads),
                    'total_clicks': total_clicks,
                    'ads': [{
                        'id': ad['id'],
                        'business_name': ad.get('business_name'),
                        'image_url': get_full_image_url(ad.get('banner'), BROKEN_FALLBACK),
                        'status': ad.get('status'),
                        'created_at': ad['created_at'].isoformat() if ad.get('created_at') else None
                    } for ad in ads]
                }}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/details/sound/<int:sound_id>", methods=["GET"])
def details_sound(sound_id):
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT ss.*, u.username AS owner_username, u.fullname AS owner_fullname,
                           u.id AS owner_id, u.profile_picture AS owner_pic,
                           s.id AS story_id, s.image_url AS story_image, s.description AS story_description
                    FROM update_sounds ss
                    LEFT JOIN users u ON ss.user_id = u.id
                    LEFT JOIN updates s ON ss.story_id = s.id
                    WHERE ss.id = %s
                """, (sound_id,))
                ss = cursor.fetchone()

                if not ss:
                    try:
                        cursor.execute(
                            "SELECT id FROM sound_reports WHERE sound_id = %s LIMIT 1",
                            (sound_id,)
                        )
                        rpt = cursor.fetchone()
                    except Exception:
                        rpt = None
                    if not rpt:
                        return jsonify({'success': False, 'message': 'Sound not found'}), 404
                    return jsonify({
                        'success': True,
                        'sound': {
                            'id': sound_id,
                            'title': f"Sound #{sound_id} (unavailable)",
                            'audio_url': None,
                            'duration': '—',
                            'file_size': '—',
                            'created_at': None,
                            'is_admin_deleted': True,
                            'owner_id': None,
                            'owner_username': 'unknown',
                            'owner_fullname': '',
                            'owner_profile_picture': DEFAULT_AVATAR,
                            'story_id': None,
                            'story_image': BROKEN_FALLBACK,
                            'report_count': 0,
                            'uses': 0,
                            'unavailable': True
                        }
                    }), 200

                try:
                    cursor.execute("SELECT COUNT(*) AS c FROM sound_reports WHERE sound_id = %s", (sound_id,))
                    report_count = cursor.fetchone()['c'] or 0
                except Exception:
                    report_count = 0

                uses_count = 1
                try:
                    fname = ss.get('filename')
                    if fname:
                        cursor.execute(
                            "SELECT COUNT(*) AS c FROM update_sounds WHERE filename = %s",
                            (fname,)
                        )
                        uses_count = cursor.fetchone()['c'] or 1
                except Exception as e:
                    print(f"[uses count] {e}")
                    uses_count = 1

                title = ss.get('original_filename') or ss.get('filename') or f"Sound #{sound_id}"

                return jsonify({'success': True, 'sound': {
                    'id': ss['id'],
                    'title': title,
                    'original_filename': ss.get('original_filename'),
                    'filename': ss.get('filename'),
                    'audio_url': get_full_image_url(ss.get('audio_url')),
                    'mime_type': ss.get('mime_type') or 'audio/mpeg',
                    'file_size': format_bytes(ss.get('file_size')),
                    'duration': format_duration(ss.get('duration')),
                    'trim_start': ss.get('trim_start'),
                    'trim_end': ss.get('trim_end'),
                    'created_at': ss['created_at'].isoformat() if ss.get('created_at') else None,
                    'is_admin_deleted': bool(ss.get('is_admin_deleted', 0)),
                    'owner_id': ss.get('owner_id'),
                    'owner_username': ss.get('owner_username') or 'unknown',
                    'owner_fullname': ss.get('owner_fullname') or '',
                    'owner_profile_picture': get_full_image_url(ss.get('owner_pic'), DEFAULT_AVATAR),
                    'story_id': ss.get('story_id'),
                    'story_image': get_full_image_url(ss.get('story_image'), BROKEN_FALLBACK),
                    'story_description': ss.get('story_description'),
                    'report_count': report_count,
                    'uses': uses_count
                }}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500
