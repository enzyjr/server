"""Posting and editing an update: upload, edit, music, tagging helpers."""

from flask import request, jsonify
import os
import uuid
import json
import secrets
import string
from datetime import datetime, timedelta
from models.db import db
import services.storage_service as storage
from routes.notification_helper import create_tag_notifications_bulk, create_new_update_notifications_bulk
from services.hashtag_service import sync_update_hashtags, fetch_update_hashtags
# ── Pin eligibility (top-35 in country) ────────────────────
try:
    from routes.likes_routes import can_user_pin
except Exception:
    can_user_pin = None
try:
    from pydub import AudioSegment
    _PYDUB_AVAILABLE = True
    print("✅ pydub loaded — server-side trim enabled")
except Exception as _e:
    _PYDUB_AVAILABLE = False
    print(f"⚠️  pydub not available ({_e}). Trim disabled.")
from routes.update_common import MUSIC_ENABLED, _account_state, _delete_update_files, _utc_iso, extract_mentions, fire_mention_notifications, get_user_id_from_request, hard_delete_update, parse_tags_json, update_bp


ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

ALLOWED_AUDIO_EXTENSIONS = {'mp3', 'wav', 'm4a', 'aac', 'ogg'}

MAX_AUDIO_SIZE = 20 * 1024 * 1024

MAX_AUDIO_DURATION_SECONDS = 60

ALLOWED_AUDIO_MIME_PREFIXES = ('audio/',)

ALLOWED_AUDIO_MIME_EXTRAS = {
    'application/octet-stream', 'video/mp4', 'audio/mp4', 'audio/mpeg',
    'audio/x-m4a', 'audio/m4a', 'audio/wav', 'audio/x-wav', 'audio/ogg', 'audio/aac',
}

MAX_ACTIVE_UPDATES = 5

MUSIC_OFF_MESSAGE = "Music is not available yet"

def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def allowed_audio_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_AUDIO_EXTENSIONS

def is_acceptable_audio_mime(mime):
    if not mime:
        return True
    if mime in ALLOWED_AUDIO_MIME_EXTRAS:
        return True
    return any(mime.startswith(p) for p in ALLOWED_AUDIO_MIME_PREFIXES)

def _save_update_audio(file, user_id, username):
    original_filename = file.filename or ''
    if not original_filename:
        raise ValueError('Audio filename is empty')
    if not allowed_audio_file(original_filename):
        raise ValueError('Invalid audio type. Use MP3, WAV, M4A, AAC, or OGG')
    mime_type = (file.mimetype or '').lower()
    if not is_acceptable_audio_mime(mime_type):
        raise ValueError(f'Unsupported audio MIME type: {mime_type}')
    file.stream.seek(0, os.SEEK_END)
    file_size = file.stream.tell()
    file.stream.seek(0)
    if file_size <= 0:
        raise ValueError('Audio file is empty')
    if file_size > MAX_AUDIO_SIZE:
        raise ValueError(f'Audio too large (max {MAX_AUDIO_SIZE // (1024 * 1024)} MB)')
    extension = original_filename.rsplit('.', 1)[1].lower()
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f"storysound_{username}_{timestamp}_{uuid.uuid4().hex[:8]}.{extension}"
    # work file: the final place on local disk, a temp file when files live in Cloudinary
    filepath = storage.work_path('story_sounds', filename)
    file.save(filepath)
    return {
        'original_filename': original_filename,
        'filename': filename,
        'audio_url': None,           # filled in by _commit_story_audio() once trimming is done
        'mime_type': mime_type or 'application/octet-stream',
        'file_size': file_size,
        'filepath': filepath,
    }

def _commit_update_audio(audio_meta):
    """Store the finished audio file (uploads it when files live in Cloudinary) and set its url."""
    try:
        audio_meta['file_size'] = os.path.getsize(audio_meta['filepath'])
    except Exception:
        pass
    audio_meta['audio_url'] = storage.commit_work(audio_meta['filepath'], 'story_sounds', audio_meta['filename'])
    return audio_meta['audio_url']

def _trim_audio_in_place(filepath, extension, trim_start=None, trim_end=None):
    if not _PYDUB_AVAILABLE:
        return (False, None)
    try:
        fmt = extension.lower()
        export_format = {'mp3': 'mp3', 'wav': 'wav', 'm4a': 'mp4',
                         'aac': 'adts', 'ogg': 'ogg'}.get(fmt, fmt)
        seg = AudioSegment.from_file(filepath)
        total_ms = len(seg)
        if total_ms <= 0:
            return (False, None)
        start_ms = 0
        end_ms = total_ms
        if trim_start is not None:
            start_ms = max(0, int(float(trim_start) * 1000))
        if trim_end is not None:
            end_ms = min(total_ms, int(float(trim_end) * 1000))
        if end_ms <= start_ms:
            start_ms, end_ms = 0, total_ms
        cap_ms = MAX_AUDIO_DURATION_SECONDS * 1000
        if end_ms - start_ms > cap_ms:
            end_ms = start_ms + cap_ms
        clip = seg[start_ms:end_ms]
        final_duration = len(clip) / 1000.0
        clip.export(filepath, format=export_format)
        if not os.path.exists(filepath) or os.path.getsize(filepath) <= 0:
            return (False, None)
        return (True, round(final_duration, 2))
    except Exception as e:
        print(f"⚠️  Trim failed: {e}")
        return (False, None)

def _pin_eligibility_ok(user_id):
    """True if the user is eligible to pin a update (top-35 in their country).
    Passes the connection into can_user_pin so its self-heal can commit."""
    if can_user_pin is None:
        return False
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            return bool(can_user_pin(cursor, user_id, conn))
    except Exception as e:
        print(f"pin eligibility check failed: {e}")
        return False
    finally:
        db.return_connection(conn)

def generate_unique_link(cursor, max_attempts=6):
    alphabet = string.ascii_letters + string.digits
    for _ in range(max_attempts):
        token = ''.join(secrets.choice(alphabet) for _ in range(10))
        cursor.execute("SELECT id FROM updates WHERE link = %s", (token,))
        if not cursor.fetchone():
            return token
    return secrets.token_urlsafe(12)[:16]

def track_moment_usage(user_id, moment_name):
    if not moment_name:
        return
    try:
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT id FROM moments WHERE name = %s", (moment_name,))
                row = cursor.fetchone()
                if not row:
                    cursor.execute(
                        "INSERT INTO moments (name, is_custom, is_active) VALUES (%s, 0, 1)",
                        (moment_name,)
                    )
                    conn.commit()
                    moment_id = cursor.lastrowid
                else:
                    moment_id = row['id']
                cursor.execute("""
                    INSERT INTO moment_usage (user_id, moment_id, use_count)
                    VALUES (%s, %s, 1)
                    ON DUPLICATE KEY UPDATE use_count = use_count + 1, last_used = NOW()
                """, (user_id, moment_id))
                conn.commit()
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"track_moment_usage error: {e}")

def _get_existing_sound(cursor, sound_id):
    cursor.execute("""
        SELECT id, original_filename, filename, audio_url,
               mime_type, file_size, duration, trim_start, trim_end
        FROM update_sounds WHERE id = %s LIMIT 1
    """, (sound_id,))
    return cursor.fetchone()

def _link_update_sound(cursor, conn, update_id, sound_id):
    cursor.execute("UPDATE updates SET sound_id = %s WHERE id = %s", (sound_id, update_id))
    conn.commit()

PIN_KEEP_HOURS = 24

def get_previous_pinned(cursor, user_id, exclude_update_id=None):
    """The user's currently pinned update (if any) with an `is_old` flag (>24h)."""
    sql = f"""
        SELECT id, image_url,
               (created_at <= DATE_SUB(NOW(), INTERVAL {PIN_KEEP_HOURS} HOUR)) AS is_old
        FROM updates
        WHERE user_id = %s AND fixed = 1
    """
    params = [user_id]
    if exclude_update_id is not None:
        sql += " AND id <> %s"
        params.append(exclude_update_id)
    cursor.execute(sql, tuple(params))
    return cursor.fetchall() or []

def release_previous_pinned(cursor, user_id, exclude_update_id=None):
    """Unpin the user's other pinned update. If it is older than 24h it is
    hard-deleted; otherwise it goes back to a normal update that expires
    24h after it was created. Does NOT commit. Returns files to clean up."""
    cleanup = []
    for old in get_previous_pinned(cursor, user_id, exclude_update_id):
        if old.get('is_old'):
            cleanup.append(hard_delete_update(cursor, old['id']))
        else:
            cursor.execute("""
                UPDATE updates
                SET fixed = 0,
                    expires_at = DATE_ADD(created_at, INTERVAL %s HOUR)
                WHERE id = %s
            """, (PIN_KEEP_HOURS, old['id']))
    return cleanup

def count_active_updates(user_id):
    """Active updates of a user INCLUDING the pinned one."""
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT COUNT(*) as count FROM updates
                WHERE user_id = %s
                  AND (fixed = 1 OR expires_at IS NULL OR expires_at > NOW())
                  AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
            """, (user_id,))
            result = cursor.fetchone()
            return result['count'] if result else 0
    except Exception as e:
        print(f"Error counting active stories: {e}")
        return 0

def fire_tag_notifications(tagged_ids, actor_id, update_id, actor_name, update_image_url):
    if not tagged_ids:
        return (0, 0)
    try:
        message = f"{actor_name or 'Someone'} tagged you in a story"
        created, skipped = create_tag_notifications_bulk(
            user_ids=tagged_ids, actor_id=actor_id, update_id=update_id,
            message=message, image_url=update_image_url
        )
        return (created, skipped)
    except Exception as e:
        print(f"❌ fire_tag_notifications failed: {e}")
        return (0, 0)

def fire_new_update_notifications(uploader_id, uploader_name, update_id,
                                 update_image_url):
    """
    Notify followers who liked any of this creator's updates in the last
    24h.

    - Per-actor 6h cooldown: the same creator won't ping a follower more
      than once every 6 hours.
    - Cross-actor is allowed: if B, C, D, E each post within minutes,
      the follower gets one notification row per creator. The frontend
      aggregates consecutive same-type rows into one card:
      "B and 3 others just posted a new update".
    - Insert cap: 1000 recipients per upload.
    """
    try:
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT DISTINCT l.user_id
                    FROM likes l
                    JOIN updates s ON s.id = l.story_id
                    JOIN followers f
                      ON f.follower_id = l.user_id
                     AND f.following_id = s.user_id
                    WHERE s.user_id = %s
                      AND l.user_id != %s
                      AND l.created_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR)
                      AND l.user_id NOT IN (
                          SELECT user_id FROM new_update_notifications
                          WHERE actor_id = %s
                            AND created_at >= DATE_SUB(NOW(), INTERVAL 6 HOUR)
                      )
                    LIMIT 1000
                """, (uploader_id, uploader_id, uploader_id))
                rows = cursor.fetchall() or []
            recipient_ids = [r['user_id'] for r in rows]
        finally:
            db.return_connection(conn)

        if not recipient_ids:
            return (0, 0)

        message = f"{uploader_name or 'Someone'} just posted a new story"
        return create_new_update_notifications_bulk(
            recipient_ids=recipient_ids,
            actor_id=uploader_id,
            update_id=update_id,
            message=message,
            image_url=update_image_url,
        )
    except Exception as e:
        print(f"❌ fire_new_story_notifications failed: {e}")
        return (0, 0)

@update_bp.route("/update/upload", methods=["POST"])
@update_bp.route("/story/upload", methods=["POST"])   # old URL, kept for existing apps
def upload_update():
    saved_image_path = None
    saved_audio_path = None
    update_id = None
    conn = None
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        # Block banned/deleted users from uploading
        _conn_gate = db.get_connection()
        try:
            with _conn_gate.cursor() as cursor:
                banned, deleted = _account_state(cursor, user_id)
            if banned or deleted:
                return jsonify({
                    'success': False,
                    'account_status': 'deleted' if deleted else 'banned',
                    'message': 'Account is not allowed to upload'
                }), 403
        finally:
            db.return_connection(_conn_gate)

        if 'story_image' not in request.files:
            return jsonify({'success': False, 'message': 'No file uploaded'}), 400
        file = request.files['story_image']
        if file.filename == '':
            return jsonify({'success': False, 'message': 'No file selected'}), 400
        if not allowed_file(file.filename):
            return jsonify({'success': False, 'message': 'Invalid file type'}), 400
        audio_file = request.files.get('story_audio')
        if not MUSIC_ENABLED and ((audio_file and audio_file.filename) or request.form.get('reuse_sound_id')):
            return jsonify({'success': False, 'message': MUSIC_OFF_MESSAGE}), 403
        if audio_file and audio_file.filename:
            if not allowed_audio_file(audio_file.filename):
                return jsonify({'success': False, 'message': 'Invalid audio type'}), 400
            audio_file.stream.seek(0, os.SEEK_END)
            audio_size = audio_file.stream.tell()
            audio_file.stream.seek(0)
            if audio_size > MAX_AUDIO_SIZE:
                return jsonify({'success': False, 'message': 'Audio too large'}), 400
        else:
            audio_file = None
        reuse_sound_id_raw = request.form.get('reuse_sound_id')
        reuse_sound_id = None
        if reuse_sound_id_raw:
            try:
                reuse_sound_id = int(reuse_sound_id_raw)
            except (TypeError, ValueError):
                reuse_sound_id = None
        moment = request.form.get('moment')
        description = request.form.get('description', '')
        privacy = request.form.get('privacy', 'public')
        fixed = request.form.get('fixed', '0')
        if moment == '' or moment is None:
            moment = None
        fixed_int = 1 if fixed == '1' or fixed == 'true' else 0

        # Limit: max 5 updates per user, pinned one included. An old (>24h)
        # pinned update is deleted by this upload, so it frees one slot.
        active_count = count_active_updates(user_id)
        if fixed_int == 1:
            try:
                _c = db.get_connection()
                with _c.cursor() as _cur:
                    if any(r.get('is_old') for r in get_previous_pinned(_cur, user_id)):
                        active_count -= 1
            except Exception as _e:
                print(f"pin slot check failed: {_e}")
        if active_count >= MAX_ACTIVE_UPDATES:
            return jsonify({'success': False, 'message': f'Max {MAX_ACTIVE_UPDATES} active stories.'}), 400

        # Server-side enforcement: only top-35 users in their country can pin
        if fixed_int == 1 and not _pin_eligibility_ok(user_id):
            return jsonify({
                'success': False,
                'message': 'Only top 35 users in your country can pin stories'
            }), 403

        tags_raw = request.form.get('tags', '[]')
        try:
            tag_ids = json.loads(tags_raw) if tags_raw else []
            tag_ids = [int(t) for t in tag_ids if str(t).isdigit() and int(t) != user_id]
        except Exception:
            tag_ids = []
        tag_ids = list(dict.fromkeys(tag_ids))[:20]

        mention_usernames = extract_mentions(description)

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT username, fullname FROM users WHERE id = %s", (user_id,))
            user = cursor.fetchone()
            username = user['username'] if user else 'user'
            actor_fullname = (
                user['fullname'] if user and user.get('fullname') else (username or 'Someone')
            )

        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        extension = file.filename.rsplit('.', 1)[1].lower()
        filename = f"story_{username}_{timestamp}_{uuid.uuid4().hex[:8]}.{extension}"
        image_url = storage.save(file, 'story_pictures', filename)
        saved_image_path = image_url

        pin_cleanup = []
        if fixed_int == 1:
            try:
                with conn.cursor() as _cur:
                    pin_cleanup = release_previous_pinned(_cur, user_id)
                    conn.commit()
                for _img, _aud in pin_cleanup:
                    _delete_update_files(_img, _aud)
            except Exception as _e:
                print(f"release previous pinned failed: {_e}")
        if fixed_int == 1:
            expires_at_str = None
        else:
            expires_at = datetime.now() + timedelta(hours=24)
            expires_at_str = expires_at.strftime('%Y-%m-%d %H:%M:%S')

        hashtags_out = []
        with conn.cursor() as cursor:
            update_link = generate_unique_link(cursor)
            cursor.execute("""
                INSERT INTO updates
                    (user_id, image_url, moment, description, expires_at, privacy, fixed, link)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (user_id, image_url, moment, description, expires_at_str, privacy, fixed_int, update_link))
            conn.commit()
            update_id = cursor.lastrowid
            for tid in tag_ids:
                try:
                    cursor.execute("""
                        INSERT IGNORE INTO update_tags (story_id, tagged_user_id, tagger_id)
                        VALUES (%s, %s, %s)
                    """, (update_id, tid, user_id))
                except Exception as tag_err:
                    print(f"Tag insert error for {tid}: {tag_err}")

            try:
                sync_update_hashtags(cursor, update_id, description, conn=None)
            except Exception as _he:
                print(f"⚠️ hashtag sync failed: {_he}")

            conn.commit()

            try:
                rows = fetch_update_hashtags(cursor, [update_id])
                hashtags_out = rows.get(int(update_id), [])
            except Exception:
                pass

        audio_response = None
        if audio_file is not None:
            try:
                audio_meta = _save_update_audio(audio_file, user_id, username)
                saved_audio_path = audio_meta['filepath']
                duration_raw = request.form.get('audio_duration')
                duration_hint = None
                if duration_raw:
                    try:
                        duration_hint = round(float(duration_raw), 2)
                        if duration_hint < 0:
                            duration_hint = None
                    except (TypeError, ValueError):
                        duration_hint = None
                trim_start_raw = request.form.get('audio_trim_start')
                trim_end_raw = request.form.get('audio_trim_end')
                trim_start = None
                trim_end = None
                try:
                    if trim_start_raw is not None:
                        trim_start = max(0.0, float(trim_start_raw))
                    if trim_end_raw is not None:
                        trim_end = max(0.0, float(trim_end_raw))
                except (TypeError, ValueError):
                    trim_start = None
                    trim_end = None
                trimmed_ok, final_duration = _trim_audio_in_place(
                    audio_meta['filepath'],
                    audio_meta['filename'].rsplit('.', 1)[1].lower(),
                    trim_start=trim_start, trim_end=trim_end
                )
                saved_audio_path = _commit_update_audio(audio_meta)
                effective_duration = final_duration if trimmed_ok else duration_hint
                with conn.cursor() as cursor:
                    cursor.execute("""
                        INSERT INTO update_sounds
                            (story_id, user_id, original_filename, filename,
                             audio_url, mime_type, file_size, duration,
                             trim_start, trim_end)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """, (
                        update_id, user_id,
                        audio_meta['original_filename'], audio_meta['filename'],
                        audio_meta['audio_url'], audio_meta['mime_type'],
                        audio_meta['file_size'], effective_duration,
                        trim_start, trim_end,
                    ))
                    conn.commit()
                    sound_id = cursor.lastrowid
                    _link_update_sound(cursor, conn, update_id, sound_id)
                audio_response = {
                    'id': sound_id,
                    'original_filename': audio_meta['original_filename'],
                    'display_name': audio_meta['original_filename'],
                    'filename': audio_meta['filename'],
                    'audio_url': audio_meta['audio_url'],
                    'mime_type': audio_meta['mime_type'],
                    'file_size': audio_meta['file_size'],
                    'duration': effective_duration,
                    'trim_start': trim_start,
                    'trim_end': trim_end,
                }
            except ValueError as ve:
                try:
                    with conn.cursor() as cursor:
                        cursor.execute("DELETE FROM updates WHERE id = %s", (update_id,))
                        conn.commit()
                except Exception:
                    pass
                storage.discard(saved_image_path)
                return jsonify({'success': False, 'message': str(ve)}), 400
            except Exception as audio_err:
                print(f"❌ Unexpected audio error: {audio_err}")
                import traceback; traceback.print_exc()
                try:
                    with conn.cursor() as cursor:
                        cursor.execute("DELETE FROM updates WHERE id = %s", (update_id,))
                        conn.commit()
                except Exception:
                    pass
                storage.discard(saved_image_path)
                storage.discard(saved_audio_path)
                return jsonify({'success': False, 'message': 'Failed to save story audio'}), 500
        elif reuse_sound_id is not None:
            try:
                with conn.cursor() as cursor:
                    src = _get_existing_sound(cursor, reuse_sound_id)
                    if src:
                        cursor.execute("""
                            INSERT INTO update_sounds
                                (story_id, user_id, original_filename, filename,
                                 audio_url, mime_type, file_size, duration,
                                 trim_start, trim_end)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """, (
                            update_id, user_id,
                            src['original_filename'], src['filename'], src['audio_url'],
                            src['mime_type'], src['file_size'], src['duration'],
                            src.get('trim_start'), src.get('trim_end'),
                        ))
                        conn.commit()
                        sound_id = cursor.lastrowid
                        _link_update_sound(cursor, conn, update_id, sound_id)
                        audio_response = {
                            'id': sound_id,
                            'original_filename': src['original_filename'],
                            'display_name': src['original_filename'],
                            'filename': src['filename'],
                            'audio_url': src['audio_url'],
                            'mime_type': src['mime_type'],
                            'file_size': src['file_size'],
                            'duration': float(src['duration']) if src.get('duration') is not None else None,
                            'trim_start': float(src['trim_start']) if src.get('trim_start') is not None else None,
                            'trim_end': float(src['trim_end']) if src.get('trim_end') is not None else None,
                        }
            except Exception as reuse_err:
                print(f"❌ [UPLOAD] reuse error: {reuse_err}")

        fire_tag_notifications(
            tagged_ids=tag_ids, actor_id=user_id, update_id=update_id,
            actor_name=actor_fullname, update_image_url=image_url
        )

        mention_stats = (0, 0)
        if mention_usernames:
            mention_stats = fire_mention_notifications(
                usernames=mention_usernames,
                actor_id=user_id,
                update_id=update_id,
                actor_name=actor_fullname,
                update_image_url=image_url,
                reply_id=None,
                source='story',
                exclude_ids=list(tag_ids),
            )

        # Broadcast "new update" to followers who recently liked this creator
        try:
            fire_new_update_notifications(
                uploader_id=user_id,
                uploader_name=actor_fullname,
                update_id=update_id,
                update_image_url=image_url,
            )
        except Exception as _ns:
            print(f"⚠️ new_story notifications failed: {_ns}")

        track_moment_usage(user_id, moment)

        return jsonify({
            'success': True,
            'message': 'Story uploaded successfully',
            'story': {
                'id': update_id, 'image_url': image_url, 'moment': moment,
                'description': description, 'privacy': privacy,
                'fixed': bool(fixed_int), 'link': update_link,
                'share_url': f"/s/{update_link}",
                'tagged_count': len(tag_ids),
                'mentioned_count': mention_stats[0],
                'created_at': datetime.utcnow().isoformat(timespec='seconds') + 'Z',
                'audio': audio_response,
                'hashtags': hashtags_out,
            }
        }), 200
    except Exception as e:
        print("Error in upload_story:", str(e))
        import traceback; traceback.print_exc()
        try:
            if update_id and conn:
                with conn.cursor() as cursor:
                    cursor.execute("DELETE FROM updates WHERE id = %s", (update_id,))
                    conn.commit()
        except Exception:
            pass
        storage.discard(saved_image_path)
        storage.discard(saved_audio_path)
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/edit/<int:update_id>", methods=["PUT"])
@update_bp.route("/story/update/<int:update_id>", methods=["PUT"])   # old URL, kept for existing apps
def edit_update(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        moment = data.get('moment')
        description = data.get('description', '')
        privacy = data.get('privacy', 'public')
        fixed = data.get('fixed', 0)
        if moment == '' or moment is None:
            moment = None
        fixed_int = 1 if fixed == 1 or fixed == '1' or fixed is True else 0

        # Server-side enforcement: only top-35 users in their country can pin
        if fixed_int == 1 and not _pin_eligibility_ok(user_id):
            return jsonify({
                'success': False,
                'message': 'Only top 35 users in your country can pin stories'
            }), 403

        tag_ids = []
        tags_provided = False
        mention_usernames = extract_mentions(description)
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id FROM updates WHERE id = %s AND user_id = %s AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)",
                (update_id, user_id)
            )
            if not cursor.fetchone():
                return jsonify({'success': False, 'message': 'Story not found'}), 404
            pin_cleanup = []
            if fixed_int == 1:
                cursor.execute("SELECT fixed FROM updates WHERE id = %s", (update_id,))
                _cur_row = cursor.fetchone()
                if not (_cur_row and _cur_row.get('fixed')):
                    # becoming pinned: free the old pin; total stays within the limit
                    pin_cleanup = release_previous_pinned(cursor, user_id, exclude_update_id=update_id)
            if fixed_int == 1:
                cursor.execute("UPDATE updates SET expires_at = NULL WHERE id = %s", (update_id,))
            else:
                # unpinning: give it a normal 24h life counted from creation
                cursor.execute(
                    "UPDATE updates SET expires_at = DATE_ADD(created_at, INTERVAL %s HOUR) "
                    "WHERE id = %s AND fixed = 1", (PIN_KEEP_HOURS, update_id))
            cursor.execute("""
                UPDATE updates
                SET moment = %s, description = %s, privacy = %s, fixed = %s, updated_at = NOW()
                WHERE id = %s
            """, (moment, description, privacy, fixed_int, update_id))
            for _img, _aud in pin_cleanup:
                _delete_update_files(_img, _aud)

            try:
                sync_update_hashtags(cursor, update_id, description, conn=None)
            except Exception as _he:
                print(f"⚠️ hashtag sync on update failed: {_he}")

            conn.commit()
            tags_raw = data.get('tags')
            if tags_raw is not None:
                tags_provided = True
                try:
                    if isinstance(tags_raw, str):
                        parsed_tags = json.loads(tags_raw) if tags_raw else []
                    else:
                        parsed_tags = tags_raw
                    tag_ids = [int(t) for t in parsed_tags if str(t).isdigit() and int(t) != user_id]
                except Exception:
                    tag_ids = []
                tag_ids = list(dict.fromkeys(tag_ids))[:20]
                cursor.execute("DELETE FROM update_tags WHERE story_id = %s", (update_id,))
                for tid in tag_ids:
                    try:
                        cursor.execute("""
                            INSERT IGNORE INTO update_tags (story_id, tagged_user_id, tagger_id)
                            VALUES (%s, %s, %s)
                        """, (update_id, tid, user_id))
                    except Exception as tag_err:
                        print(f"Tag insert error for {tid}: {tag_err}")
                conn.commit()
            cursor.execute("""
                SELECT id, moment, description, privacy, fixed, updated_at, image_url
                FROM updates WHERE id = %s
            """, (update_id,))
            update = cursor.fetchone()
            cursor.execute("SELECT username, fullname FROM users WHERE id = %s", (user_id,))
            tagger = cursor.fetchone()
            actor_fullname = (
                (tagger.get('fullname') if tagger else None)
                or (tagger.get('username') if tagger else None)
                or 'Someone'
            )
            cursor.execute("""
                SELECT JSON_ARRAYAGG(
                    JSON_OBJECT(
                        'id', u2.id,
                        'username', u2.username,
                        'fullname', u2.fullname,
                        'profile_picture', u2.profile_picture
                    )
                ) AS tags_json
                FROM update_tags st
                JOIN users u2 ON u2.id = st.tagged_user_id
                WHERE st.story_id = %s
            """, (update_id,))
            tag_row = cursor.fetchone()
            updated_tags = parse_tags_json(tag_row.get('tags_json') if tag_row else None)

            updated_hashtags = []
            try:
                rows = fetch_update_hashtags(cursor, [update_id])
                updated_hashtags = rows.get(int(update_id), [])
            except Exception:
                pass

        if tags_provided:
            fire_tag_notifications(
                tagged_ids=tag_ids, actor_id=user_id, update_id=update_id,
                actor_name=actor_fullname, update_image_url=update.get('image_url') if update else None
            )

        if mention_usernames:
            fire_mention_notifications(
                usernames=mention_usernames, actor_id=user_id, update_id=update_id,
                actor_name=actor_fullname,
                update_image_url=update.get('image_url') if update else None,
                reply_id=None, source='story', exclude_ids=list(tag_ids),
            )

        track_moment_usage(user_id, moment)
        return jsonify({
            'success': True,
            'message': 'Story updated successfully',
            'updated_at': _utc_iso(update.get('updated_at')),
            'tags': updated_tags,
            'hashtags': updated_hashtags,
        }), 200
    except Exception as e:
        print("Error in update_story:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/<int:update_id>/music", methods=["GET"])
@update_bp.route("/story/<int:update_id>/music", methods=["GET"])   # old URL, kept for existing apps
def get_update_music(update_id):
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

                cursor.execute("""
                    SELECT ss.id, ss.original_filename, ss.filename, ss.audio_url,
                           ss.mime_type, ss.file_size, ss.duration,
                           ss.trim_start, ss.trim_end, ss.created_at,
                           ss.user_id, u.username, u.fullname
                    FROM updates st
                    LEFT JOIN update_sounds ss ON ss.id = st.sound_id
                    LEFT JOIN users u ON u.id = ss.user_id
                    WHERE st.id = %s LIMIT 1
                """, (update_id,))
                row = cursor.fetchone()
                if not row or not row.get('audio_url'):
                    cursor.execute("""
                        SELECT ss.id, ss.original_filename, ss.filename, ss.audio_url,
                               ss.mime_type, ss.file_size, ss.duration,
                               ss.trim_start, ss.trim_end, ss.created_at,
                               ss.user_id, u.username, u.fullname
                        FROM update_sounds ss
                        LEFT JOIN users u ON u.id = ss.user_id
                        WHERE ss.story_id = %s
                          AND (ss.is_admin_deleted = 0 OR ss.is_admin_deleted IS NULL)
                        LIMIT 1
                    """, (update_id,))
                    row = cursor.fetchone()
                    if row and row.get('id') and row.get('audio_url'):
                        try:
                            cursor.execute("UPDATE updates SET sound_id = %s WHERE id = %s",
                                           (row['id'], update_id))
                            conn.commit()
                        except Exception:
                            pass
            if not row or not row.get('audio_url'):
                return jsonify({'success': True, 'audio': None}), 200
            return jsonify({
                'success': True,
                'audio': {
                    'id': row['id'],
                    'original_filename': row['original_filename'],
                    'display_name': row['original_filename'],
                    'filename': row['filename'],
                    'audio_url': row['audio_url'],
                    'mime_type': row['mime_type'],
                    'file_size': row['file_size'],
                    'duration': float(row['duration']) if row.get('duration') is not None else None,
                    'trim_start': float(row['trim_start']) if row.get('trim_start') is not None else None,
                    'trim_end': float(row['trim_end']) if row.get('trim_end') is not None else None,
                    'created_at': _utc_iso(row.get('created_at')),
                    'uploader': {
                        'id': row.get('user_id'), 'username': row.get('username'),
                        'fullname': row.get('fullname'),
                    } if row.get('user_id') else None,
                }
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"get_story_music error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/<int:update_id>/music", methods=["PUT"])
@update_bp.route("/story/<int:update_id>/music", methods=["PUT"])   # old URL, kept for existing apps
def edit_update_music(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id, user_id FROM updates WHERE id = %s AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)",
                    (update_id,)
                )
                update = cursor.fetchone()
                if not update:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404
                if update['user_id'] != user_id:
                    return jsonify({'success': False, 'message': 'Not your story'}), 403
                data = request.get_json(silent=True) or {}
                if not MUSIC_ENABLED and not data.get('remove'):
                    return jsonify({'success': False, 'message': MUSIC_OFF_MESSAGE}), 403
                if data.get('remove'):
                    cursor.execute("UPDATE updates SET sound_id = NULL WHERE id = %s", (update_id,))
                    cursor.execute("DELETE FROM update_sounds WHERE story_id = %s", (update_id,))
                    conn.commit()
                    return jsonify({'success': True, 'audio': None}), 200
                reuse_id = data.get('reuse_sound_id')
                if reuse_id is None:
                    return jsonify({'success': False, 'message': 'reuse_sound_id or remove required'}), 400
                src = _get_existing_sound(cursor, reuse_id)
                if not src:
                    return jsonify({'success': False, 'message': 'Sound not found'}), 404
                cursor.execute("DELETE FROM update_sounds WHERE story_id = %s", (update_id,))
                cursor.execute("""
                    INSERT INTO update_sounds
                        (story_id, user_id, original_filename, filename,
                         audio_url, mime_type, file_size, duration,
                         trim_start, trim_end)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    update_id, user_id,
                    src['original_filename'], src['filename'], src['audio_url'],
                    src['mime_type'], src['file_size'], src['duration'],
                    src.get('trim_start'), src.get('trim_end'),
                ))
                conn.commit()
                new_id = cursor.lastrowid
                _link_update_sound(cursor, conn, update_id, new_id)
            return jsonify({
                'success': True,
                'audio': {
                    'id': new_id,
                    'original_filename': src['original_filename'],
                    'display_name': src['original_filename'],
                    'filename': src['filename'],
                    'audio_url': src['audio_url'],
                    'mime_type': src['mime_type'],
                    'file_size': src['file_size'],
                    'duration': float(src['duration']) if src.get('duration') is not None else None,
                    'trim_start': float(src['trim_start']) if src.get('trim_start') is not None else None,
                    'trim_end': float(src['trim_end']) if src.get('trim_end') is not None else None,
                }
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"update_story_music error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/<int:update_id>/music/upload", methods=["POST"])
@update_bp.route("/story/<int:update_id>/music/upload", methods=["POST"])   # old URL, kept for existing apps
def upload_update_music(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        if not MUSIC_ENABLED:
            return jsonify({'success': False, 'message': MUSIC_OFF_MESSAGE}), 403
        if 'story_audio' not in request.files or not request.files['story_audio'].filename:
            return jsonify({'success': False, 'message': 'No audio uploaded'}), 400
        audio_file = request.files['story_audio']
        if not allowed_audio_file(audio_file.filename):
            return jsonify({'success': False, 'message': 'Invalid audio type'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "SELECT id, user_id FROM updates WHERE id = %s AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)",
                    (update_id,)
                )
                update = cursor.fetchone()
                if not update:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404
                if update['user_id'] != user_id:
                    return jsonify({'success': False, 'message': 'Not your story'}), 403
                cursor.execute("SELECT username FROM users WHERE id = %s", (user_id,))
                u = cursor.fetchone()
                username = u['username'] if u else 'user'
            audio_meta = _save_update_audio(audio_file, user_id, username)
            _trim_audio_in_place(audio_meta['filepath'], audio_meta['filename'].rsplit('.', 1)[1].lower())
            _commit_update_audio(audio_meta)
            ext = audio_meta['original_filename'].rsplit('.', 1)[1].lower()
            display_name = f"Original Music - {username}.{ext}"
            with conn.cursor() as cursor:
                cursor.execute("DELETE FROM update_sounds WHERE story_id = %s", (update_id,))
                cursor.execute("""
                    INSERT INTO update_sounds
                        (story_id, user_id, original_filename, filename,
                         audio_url, mime_type, file_size, duration,
                         trim_start, trim_end)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """, (
                    update_id, user_id, display_name, audio_meta['filename'],
                    audio_meta['audio_url'], audio_meta['mime_type'],
                    audio_meta['file_size'], None, None, None,
                ))
                conn.commit()
                sound_id = cursor.lastrowid
                _link_update_sound(cursor, conn, update_id, sound_id)
            return jsonify({
                'success': True,
                'audio': {
                    'id': sound_id, 'original_filename': display_name,
                    'display_name': display_name, 'filename': audio_meta['filename'],
                    'audio_url': audio_meta['audio_url'], 'mime_type': audio_meta['mime_type'],
                    'file_size': audio_meta['file_size'],
                    'duration': None, 'trim_start': None, 'trim_end': None,
                }
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"upload_story_music error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/friends", methods=["GET"])
@update_bp.route("/story/friends", methods=["GET"])   # old URL, kept for existing apps
def get_friends_for_tag():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        search = (request.args.get('search') or '').strip()
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                query = """
                    SELECT u.id, u.username, u.fullname, u.profile_picture
                    FROM users u
                    JOIN followers f1 ON f1.following_id = u.id AND f1.follower_id = %s
                    LEFT JOIN followers f2 ON f2.follower_id = u.id AND f2.following_id = %s
                    WHERE (u.is_banned = 0 OR u.is_banned IS NULL)
                      AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)
                """
                params = [user_id, user_id]
                if search:
                    query += " AND (u.username LIKE %s OR u.fullname LIKE %s)"
                    params.extend([f"%{search}%", f"%{search}%"])
                query += " ORDER BY (f2.id IS NOT NULL) DESC, u.fullname ASC LIMIT 100"
                cursor.execute(query, params)
                friends = cursor.fetchall()
            return jsonify({
                'success': True,
                'friends': [{
                    'id': f['id'], 'username': f['username'],
                    'fullname': f['fullname'],
                    'profile_picture': f.get('profile_picture')
                } for f in friends]
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"get_friends_for_tag error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/users/by-username/<username>", methods=["GET"])
def get_user_by_username(username):
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        if not username or len(username) < 2:
            return jsonify({'success': False, 'message': 'Invalid username'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, username, fullname, profile_picture, is_verified
                    FROM users WHERE LOWER(username) = LOWER(%s) LIMIT 1
                """, (username,))
                row = cursor.fetchone()
                if not row:
                    return jsonify({'success': False, 'message': 'Not found'}), 404
            return jsonify({
                'success': True,
                'user': {
                    'id': row['id'], 'username': row['username'],
                    'fullname': row['fullname'],
                    'profile_picture': row.get('profile_picture'),
                    'is_verified': bool(row.get('is_verified', 0)),
                }
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"get_user_by_username error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500
