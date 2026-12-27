"""Admin: the combined reports list and report actions."""

from flask import jsonify
from models.db import db
from routes.admin_common import BROKEN_FALLBACK, _pick_ad_image_col, _require_admin, admin_bp, format_bytes, format_duration, get_full_image_url


@admin_bp.route("/reports/all", methods=["GET"])
def get_all_reports_combined():
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                reports = []
                ad_img_col = _pick_ad_image_col(cursor)

                # UPDATE
                try:
                    cursor.execute("""
                        SELECT sr.id, 'story' AS type, sr.reason, sr.description, sr.status, sr.created_at,
                            u.username AS reporter_username, u.id AS reporter_id, u.profile_picture AS reporter_pic,
                            u.fullname AS reporter_fullname,
                            u2.username AS owner_username, u2.id AS owner_id, u2.profile_picture AS owner_pic,
                            u2.fullname AS owner_fullname,
                            s.image_url, s.id AS story_id
                        FROM update_report sr
                        LEFT JOIN users u ON sr.reporter_id = u.id
                        LEFT JOIN users u2 ON sr.story_owner_id = u2.id
                        LEFT JOIN updates s ON sr.story_id = s.id
                        ORDER BY sr.created_at DESC LIMIT 50
                    """)
                    for r in cursor.fetchall():
                        img = r.get('image_url') or r.get('owner_pic') or r.get('reporter_pic')
                        reports.append({
                            'id': r['id'], 'type': 'story', 'reason': r['reason'] or 'No reason provided',
                            'description': r['description'] or '', 'status': r['status'] or 'pending',
                            'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                            'reporter_username': r['reporter_username'] or 'unknown',
                            'reporter_id': r.get('reporter_id'),
                            'reporter_fullname': r.get('reporter_fullname') or '',
                            'owner_username': r['owner_username'] or 'unknown',
                            'owner_fullname': r.get('owner_fullname') or '',
                            'image_url': get_full_image_url(img, BROKEN_FALLBACK),
                            'story_id': r['story_id'], 'entity_id': r['story_id'], 'entity_type': 'story'
                        })
                except Exception as e:
                    print(f"[story_report] {e}")

                # USER
                try:
                    cursor.execute("""
                        SELECT ur.id, 'user' AS type, ur.reason, ur.description, ur.status, ur.created_at,
                            u1.username AS reporter_username, u1.id AS reporter_id, u1.profile_picture AS reporter_pic,
                            u1.fullname AS reporter_fullname,
                            u2.username AS reported_username, u2.id AS reported_id, u2.profile_picture AS reported_pic,
                            u2.fullname AS reported_fullname
                        FROM user_reports ur
                        LEFT JOIN users u1 ON ur.reporter_id = u1.id
                        LEFT JOIN users u2 ON ur.reported_id = u2.id
                        ORDER BY ur.created_at DESC LIMIT 50
                    """)
                    for r in cursor.fetchall():
                        img = r.get('reported_pic') or r.get('reporter_pic')
                        reports.append({
                            'id': r['id'], 'type': 'user', 'reason': r['reason'] or 'No reason provided',
                            'description': r['description'] or '', 'status': r['status'] or 'pending',
                            'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                            'reporter_username': r['reporter_username'] or 'unknown',
                            'reporter_id': r.get('reporter_id'),
                            'reporter_fullname': r.get('reporter_fullname') or '',
                            'reported_username': r['reported_username'] or 'unknown',
                            'reported_fullname': r.get('reported_fullname') or '',
                            'image_url': get_full_image_url(img, BROKEN_FALLBACK),
                            'entity_id': r.get('reported_id'), 'entity_type': 'user'
                        })
                except Exception as e:
                    print(f"[user_reports] {e}")

                # AD
                try:
                    if ad_img_col:
                        cursor.execute(f"""
                            SELECT ar.id, 'ad' AS type, ar.reason, ar.description, ar.status, ar.created_at,
                                u.username AS reporter_username, u.id AS reporter_id, u.profile_picture AS reporter_pic,
                                u.fullname AS reporter_fullname,
                                ad.business_name, ad.id AS ad_id, ad.{ad_img_col} AS ad_banner,
                                adv.region AS advertiser_region, adv.id AS advertiser_id
                            FROM ad_reports ar
                            LEFT JOIN users u ON ar.user_id = u.id
                            LEFT JOIN ads ad ON ar.ad_id = ad.id
                            LEFT JOIN advertisers adv ON ad.advertiser_id = adv.id
                            ORDER BY ar.created_at DESC LIMIT 50
                        """)
                    else:
                        cursor.execute("""
                            SELECT ar.id, 'ad' AS type, ar.reason, ar.description, ar.status, ar.created_at,
                                u.username AS reporter_username, u.id AS reporter_id, u.profile_picture AS reporter_pic,
                                u.fullname AS reporter_fullname,
                                ad.business_name, ad.id AS ad_id,
                                NULL AS ad_banner, adv.region AS advertiser_region, adv.id AS advertiser_id
                            FROM ad_reports ar
                            LEFT JOIN users u ON ar.user_id = u.id
                            LEFT JOIN ads ad ON ar.ad_id = ad.id
                            LEFT JOIN advertisers adv ON ad.advertiser_id = adv.id
                            ORDER BY ar.created_at DESC LIMIT 50
                        """)
                    for r in cursor.fetchall():
                        img = r.get('ad_banner') or r.get('reporter_pic')
                        reports.append({
                            'id': r['id'], 'type': 'ad', 'reason': r['reason'] or 'No reason provided',
                            'description': r['description'] or '', 'status': r['status'] or 'pending',
                            'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                            'reporter_username': r['reporter_username'] or 'unknown',
                            'reporter_id': r.get('reporter_id'),
                            'reporter_fullname': r.get('reporter_fullname') or '',
                            'business_name': r['business_name'] or 'unknown',
                            'advertiser_region': r.get('advertiser_region'),
                            'image_url': get_full_image_url(img, BROKEN_FALLBACK),
                            'ad_id': r['ad_id'], 'entity_id': r['ad_id'], 'entity_type': 'ad'
                        })
                except Exception as e:
                    print(f"[ad_reports] {e}")

                # SOUND
                try:
                    cursor.execute("""
                        SELECT sr.id, 'sound' AS type, sr.reason, sr.description, sr.status, sr.created_at,
                            u1.username AS reporter_username, u1.id AS reporter_id,
                            u1.fullname AS reporter_fullname, u1.profile_picture AS reporter_pic,
                            u2.username AS owner_username, u2.id AS owner_id,
                            u2.fullname AS owner_fullname, u2.profile_picture AS owner_pic,
                            sr.sound_id AS sound_id,
                            ss.id AS ss_row_id,
                            ss.audio_url, ss.original_filename, ss.filename,
                            ss.duration, ss.file_size, ss.mime_type
                        FROM sound_reports sr
                        LEFT JOIN users u1 ON sr.reporter_id = u1.id
                        LEFT JOIN users u2 ON sr.sound_owner_id = u2.id
                        LEFT JOIN update_sounds ss ON sr.sound_id = ss.id
                        ORDER BY sr.created_at DESC LIMIT 50
                    """)
                    for r in cursor.fetchall():
                        img = r.get('owner_pic') or r.get('reporter_pic')
                        reports.append({
                            'id': r['id'], 'type': 'sound',
                            'reason': r['reason'] or 'No reason provided',
                            'description': r['description'] or '',
                            'status': r['status'] or 'pending',
                            'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                            'reporter_username': r['reporter_username'] or 'unknown',
                            'reporter_id': r.get('reporter_id'),
                            'reporter_fullname': r.get('reporter_fullname') or '',
                            'owner_username': r['owner_username'] or 'unknown',
                            'owner_fullname': r.get('owner_fullname') or '',
                            'sound_title': r.get('original_filename') or 'Sound',
                            'sound_duration': format_duration(r.get('duration')),
                            'sound_size': format_bytes(r.get('file_size')),
                            'audio_url': get_full_image_url(r.get('audio_url')),
                            'mime_type': r.get('mime_type') or 'audio/mpeg',
                            'image_url': get_full_image_url(img, BROKEN_FALLBACK),
                            'sound_exists': r.get('ss_row_id') is not None,
                            'entity_id': r.get('sound_id'),
                            'entity_type': 'sound'
                        })
                except Exception as e:
                    print(f"[sound_reports] {e}")

                # FEEDBACK
                try:
                    category_col = None
                    for c in ['category', 'issue_type', 'report_type', 'type', 'subject', 'title']:
                        try:
                            cursor.execute(f"SELECT {c} FROM issue_feedback_report LIMIT 1")
                            cursor.fetchone()
                            category_col = c
                            break
                        except Exception:
                            continue
                    cat_select = f"ifr.{category_col} AS reason" if category_col else "NULL AS reason"
                    cursor.execute(f"""
                        SELECT ifr.id, 'feedback' AS type, {cat_select}, ifr.description,
                            ifr.status, ifr.created_at, u.username AS user_username,
                            u.id AS reporter_id, u.fullname AS reporter_fullname,
                            u.profile_picture AS user_pic, ifr.image_url
                        FROM issue_feedback_report ifr
                        LEFT JOIN users u ON ifr.user_id = u.id
                        ORDER BY ifr.created_at DESC LIMIT 50
                    """)
                    for r in cursor.fetchall():
                        img = r.get('image_url') or r.get('user_pic')
                        reports.append({
                            'id': r['id'], 'type': 'feedback', 'reason': r['reason'] or 'No reason provided',
                            'description': r['description'] or '', 'status': r['status'] or 'pending',
                            'created_at': r['created_at'].isoformat() if r['created_at'] else None,
                            'user_username': r['user_username'] or 'unknown',
                            'reporter_username': r['user_username'] or 'unknown',
                            'reporter_id': r.get('reporter_id'),
                            'reporter_fullname': r.get('reporter_fullname') or '',
                            'image_url': get_full_image_url(img, BROKEN_FALLBACK),
                            'entity_id': None, 'entity_type': 'feedback'
                        })
                except Exception as e:
                    print(f"[feedback] {e}")

                reports.sort(key=lambda x: x['created_at'] or '', reverse=True)
                return jsonify({'success': True, 'reports': reports[:30], 'total': len(reports)}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

def _report_action(report_id, status_value=None, delete=False):
    tables = ['update_report', 'user_reports', 'ad_reports', 'issue_feedback_report', 'sound_reports']
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            for table in tables:
                cursor.execute(f"SELECT id FROM {table} WHERE id = %s", (report_id,))
                if cursor.fetchone():
                    if delete:
                        cursor.execute(f"DELETE FROM {table} WHERE id = %s", (report_id,))
                    else:
                        cursor.execute(f"UPDATE {table} SET status = %s WHERE id = %s", (status_value, report_id))
                    conn.commit()
                    return True
            return False
    finally:
        db.return_connection(conn)

@admin_bp.route("/reports/<int:report_id>/resolve", methods=["POST"])
def resolve_report_action(report_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    if _report_action(report_id, 'resolved'):
        return jsonify({'success': True, 'message': 'Report resolved'}), 200
    return jsonify({'success': False, 'message': 'Report not found'}), 404

@admin_bp.route("/reports/<int:report_id>/review", methods=["POST"])
def review_report_action(report_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    if _report_action(report_id, 'reviewed'):
        return jsonify({'success': True, 'message': 'Report reviewed'}), 200
    return jsonify({'success': False, 'message': 'Report not found'}), 404

@admin_bp.route("/reports/<int:report_id>/dismiss", methods=["POST"])
def dismiss_report_action(report_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    if _report_action(report_id, 'dismissed'):
        return jsonify({'success': True, 'message': 'Report dismissed'}), 200
    return jsonify({'success': False, 'message': 'Report not found'}), 404

@admin_bp.route("/reports/<int:report_id>/delete", methods=["POST"])
def delete_report_action(report_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    if _report_action(report_id, delete=True):
        return jsonify({'success': True, 'message': 'Report deleted'}), 200
    return jsonify({'success': False, 'message': 'Report not found'}), 404
