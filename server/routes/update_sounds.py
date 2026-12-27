"""The music library: list, usage count, report a sound."""

from flask import request, jsonify
from models.db import db
from routes.update_common import MUSIC_ENABLED, _utc_iso, get_user_id_from_request, update_bp


@update_bp.route("/update/sounds", methods=["GET"])
@update_bp.route("/story/sounds", methods=["GET"])   # old URL, kept for existing apps
def get_sounds():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        if not MUSIC_ENABLED:
            return jsonify({'success': True, 'sounds': [], 'music_enabled': False}), 200
        search = (request.args.get('search') or '').strip()
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                base = """
                    SELECT ss.id, ss.original_filename, ss.filename, ss.audio_url,
                           ss.mime_type, ss.file_size, ss.duration,
                           ss.trim_start, ss.trim_end, ss.created_at,
                           ss.user_id, u.username, u.fullname
                    FROM update_sounds ss
                    LEFT JOIN users u ON u.id = ss.user_id
                    WHERE (ss.is_admin_deleted = 0 OR ss.is_admin_deleted IS NULL)
                """
                params = []
                if search:
                    base += " AND ss.original_filename LIKE %s"
                    params.append(f"%{search}%")
                base += " ORDER BY ss.created_at DESC LIMIT 400"
                cursor.execute(base, params)
                rows = cursor.fetchall()
            seen = set()
            unique = []
            for r in rows:
                key = (r['original_filename'] or '').strip().lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                unique.append(r)
                if len(unique) >= 100:
                    break
            return jsonify({
                'success': True,
                'sounds': [{
                    'id': r['id'], 'original_filename': r['original_filename'],
                    'display_name': r['original_filename'], 'filename': r['filename'],
                    'audio_url': r['audio_url'], 'mime_type': r['mime_type'],
                    'file_size': r['file_size'],
                    'duration': float(r['duration']) if r.get('duration') is not None else None,
                    'trim_start': float(r['trim_start']) if r.get('trim_start') is not None else None,
                    'trim_end': float(r['trim_end']) if r.get('trim_end') is not None else None,
                    'created_at': _utc_iso(r.get('created_at')),
                    'uploader': {
                        'id': r.get('user_id'), 'username': r.get('username'),
                        'fullname': r.get('fullname'),
                    } if r.get('user_id') else None,
                } for r in unique]
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"get_sounds error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/sounds/<int:sound_id>/usage", methods=["GET"])
@update_bp.route("/story/sounds/<int:sound_id>/usage", methods=["GET"])   # old URL, kept for existing apps
def get_sound_usage(sound_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, original_filename, filename, audio_url, user_id, created_at
                    FROM update_sounds WHERE id = %s LIMIT 1
                """, (sound_id,))
                target = cursor.fetchone()
                if not target:
                    return jsonify({'success': False, 'message': 'Sound not found'}), 404
                cursor.execute("SELECT COUNT(*) AS uses FROM update_sounds WHERE audio_url = %s",
                               (target['audio_url'],))
                uses_row = cursor.fetchone()
                uses = int(uses_row['uses']) if uses_row else 0
                owner_username = None
                owner_fullname = None
                if target.get('user_id'):
                    cursor.execute("SELECT username, fullname FROM users WHERE id = %s",
                                   (target['user_id'],))
                    owner = cursor.fetchone()
                    if owner:
                        owner_username = owner['username']
                        owner_fullname = owner['fullname']
            return jsonify({
                'success': True,
                'sound_id': target['id'],
                'original_filename': target['original_filename'],
                'filename': target['filename'],
                'audio_url': target['audio_url'],
                'created_at': _utc_iso(target.get('created_at')),
                'uses': uses,
                'uploader': {
                    'id': target.get('user_id'), 'username': owner_username,
                    'fullname': owner_fullname,
                } if target.get('user_id') else None
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"get_sound_usage error: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/sound/report", methods=["POST"])
@update_bp.route("/story/sound/report", methods=["POST"])   # old URL, kept for existing apps
def report_sound():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        sound_id = data.get('sound_id')
        reason = data.get('reason')
        description = (data.get('description') or '').strip()
        if not sound_id or not reason:
            return jsonify({'success': False, 'message': 'sound_id and reason are required'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT id, user_id FROM update_sounds WHERE id = %s", (sound_id,))
                sound = cursor.fetchone()
                if not sound:
                    return jsonify({'success': False, 'message': 'Sound not found'}), 404
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS sound_reports (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        reporter_id INT NOT NULL, sound_id INT NOT NULL,
                        sound_owner_id INT NULL, reason VARCHAR(50) NOT NULL,
                        description TEXT,
                        status ENUM('pending','reviewed','resolved','rejected') DEFAULT 'pending',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                    )
                """)
                conn.commit()
                cursor.execute("""
                    INSERT INTO sound_reports
                        (reporter_id, sound_id, sound_owner_id, reason, description)
                    VALUES (%s, %s, %s, %s, %s)
                """, (user_id, sound_id, sound.get('user_id'), reason, description or None))
                conn.commit()
            return jsonify({'success': True, 'message': 'Report submitted. Thanks.'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"report_sound error: {e}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500
