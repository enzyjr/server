"""Ads: create, edit, music, activate, status, clicks, public list."""

from flask import request, jsonify, send_from_directory
import os, uuid, time, re
from datetime import datetime, timedelta
from werkzeug.utils import secure_filename
from models.db import db
import services.storage_service as storage
from services.jwt_service import verify_token
from services.ad_interest_service import record_signal
from config import STRIPE_CURRENCY, MIN_TOPUP_CENTS, MAX_TOPUP_CENTS, CAMPAIGN_MAX_DAYS, CAMPAIGN_MIN_DAYS
import stripe
try:
    from pydub import AudioSegment
    _PYDUB_AVAILABLE = True
except Exception:
    _PYDUB_AVAILABLE = False
from routes.advertise_common import _advertiser_state, _archive_campaign, _archive_expired_campaigns, _db_now, _get_sound_row, _normalize_region, _return_base, _row_to_ad_audio, advertise_bp, get_advertiser_id_from_request, get_or_create_wallet, price_to_cents, stripe


def _log(msg):
    print(msg, flush=True)

UPLOAD_FOLDER = os.path.join(storage.UPLOAD_ROOT, "ad_banners")      # only used to serve old local files

ALLOWED_EXTENSIONS = {"png", "jpg", "jpeg", "gif", "webp"}

MAX_BANNER_BYTES = 5 * 1024 * 1024

ALLOWED_AUDIO_EXTENSIONS = {"mp3", "wav", "m4a", "aac", "ogg"}

MAX_AUDIO_SIZE = 20 * 1024 * 1024

MAX_AUDIO_DURATION_SECONDS = 60

ALLOWED_AUDIO_MIME_PREFIXES = ("audio/",)

ALLOWED_AUDIO_MIME_EXTRAS = {
    "application/octet-stream", "video/mp4", "audio/mp4", "audio/mpeg",
    "audio/x-m4a", "audio/m4a", "audio/wav", "audio/x-wav",
    "audio/ogg", "audio/aac",
}

def allowed_file(filename):
    if not filename or "." not in filename:
        return False
    return filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS

def save_ad_banner(file, advertiser_id):
    if not file or not file.filename:
        raise ValueError("No file provided")
    original = file.filename
    if not allowed_file(original):
        raise ValueError("Only PNG, JPG, JPEG, GIF, or WebP are allowed")
    try:
        file.stream.seek(0, os.SEEK_END)
        size = file.stream.tell()
        file.stream.seek(0)
    except Exception:
        size = 0
    if size <= 0:
        raise ValueError("Uploaded file is empty")
    if size > MAX_BANNER_BYTES:
        raise ValueError(f"Banner too large (max {MAX_BANNER_BYTES // (1024 * 1024)} MB)")
    ext = original.rsplit(".", 1)[1].lower()
    unique = uuid.uuid4().hex[:10]
    filename = secure_filename(f"ad_{advertiser_id}_{int(time.time())}_{unique}.{ext}")
    try:
        url = storage.save(file, "ad_banners", filename)
    except Exception as e:
        raise ValueError(f"Failed to save banner: {e}")
    return {
        "url": url,
        "filename": filename,
        "size": size,
        "content_type": file.mimetype or "application/octet-stream",
    }

def delete_banner_file(image_url):
    if not image_url:
        return
    try:
        storage.delete(image_url)
    except Exception as e:
        _log(f"⚠️  [ADS] failed to delete banner file: {e}")

def allowed_audio_file(filename):
    return (
        bool(filename) and "." in filename
        and filename.rsplit(".", 1)[1].lower() in ALLOWED_AUDIO_EXTENSIONS
    )

def is_acceptable_audio_mime(mime):
    if not mime:
        return True
    if mime in ALLOWED_AUDIO_MIME_EXTRAS:
        return True
    return any(mime.startswith(p) for p in ALLOWED_AUDIO_MIME_PREFIXES)

def _save_ad_sound(file, advertiser_id):
    original_filename = file.filename or ""
    if not original_filename:
        raise ValueError("Audio filename is empty")
    if not allowed_audio_file(original_filename):
        raise ValueError("Invalid audio type. Use MP3, WAV, M4A, AAC, or OGG")
    mime_type = (file.mimetype or "").lower()
    if not is_acceptable_audio_mime(mime_type):
        raise ValueError(f"Unsupported audio MIME type: {mime_type}")
    file.stream.seek(0, os.SEEK_END)
    file_size = file.stream.tell()
    file.stream.seek(0)
    if file_size <= 0:
        raise ValueError("Audio file is empty")
    if file_size > MAX_AUDIO_SIZE:
        raise ValueError(f"Audio too large (max {MAX_AUDIO_SIZE // (1024 * 1024)} MB)")
    extension = original_filename.rsplit(".", 1)[1].lower()
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"adsound_{advertiser_id}_{timestamp}_{uuid.uuid4().hex[:8]}.{extension}"
    # work file: the final place on local disk, a temp file when files live in Cloudinary
    filepath = storage.work_path("story_sounds", filename)
    file.save(filepath)
    return {
        "original_filename": original_filename,
        "filename": filename,
        "audio_url": None,           # filled in by _commit_ad_sound() once trimming is done",
        "mime_type": mime_type or "application/octet-stream",
        "file_size": file_size,
        "filepath": filepath,
    }

def _commit_ad_sound(meta):
    """Store the finished audio file (uploads it when files live in Cloudinary) and set its url."""
    try:
        meta["file_size"] = os.path.getsize(meta["filepath"])
    except Exception:
        pass
    meta["audio_url"] = storage.commit_work(meta["filepath"], "story_sounds", meta["filename"])
    return meta["audio_url"]

def _trim_audio_in_place(filepath, extension, trim_start=None, trim_end=None):
    if not _PYDUB_AVAILABLE:
        return (False, None)
    try:
        fmt = extension.lower()
        export_format = {"mp3": "mp3", "wav": "wav", "m4a": "mp4",
                         "aac": "adts", "ogg": "ogg"}.get(fmt, fmt)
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
        final_duration = round(len(clip) / 1000.0, 2)
        clip.export(filepath, format=export_format)
        if not os.path.exists(filepath) or os.path.getsize(filepath) <= 0:
            return (False, None)
        return (True, final_duration)
    except Exception:
        return (False, None)

def _get_ad_owner(cursor, ad_id, advertiser_id):
    cursor.execute(
        "SELECT id FROM ads WHERE id = %s AND advertiser_id = %s",
        (ad_id, advertiser_id),
    )
    return cursor.fetchone()

def _apply_ad_music_from_form(cursor, conn, ad_id, advertiser_id):
    remove     = request.form.get("remove_music")
    sound_id   = request.form.get("sound_id")
    music_file = request.files.get("music")
    rights     = (request.form.get("rights_confirmed") or "").lower()
    has_file = bool(music_file and music_file.filename)

    if remove == "1" and not sound_id and not has_file:
        cursor.execute("UPDATE ads SET sound_id = NULL WHERE id = %s", (ad_id,))
        cursor.execute("DELETE FROM update_sounds WHERE ad_id = %s AND source_type = 'ad'", (ad_id,))
        conn.commit()
        return (None, None)

    if sound_id and not has_file:
        try:
            sid = int(sound_id)
        except (TypeError, ValueError):
            return (None, "Invalid sound_id")
        src = _get_sound_row(cursor, sid)
        if not src:
            return (None, "Sound not found")
        cursor.execute("DELETE FROM update_sounds WHERE ad_id = %s AND source_type = 'ad'", (ad_id,))
        cursor.execute(
            """
            INSERT INTO update_sounds
                (story_id, ad_id, user_id, source_type,
                 original_filename, filename, audio_url,
                 mime_type, file_size, duration, trim_start, trim_end)
            VALUES (NULL, %s, %s, 'ad', %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (ad_id, advertiser_id,
             src["original_filename"], src["filename"], src["audio_url"],
             src["mime_type"], src["file_size"], src["duration"],
             src.get("trim_start"), src.get("trim_end")),
        )
        conn.commit()
        new_id = cursor.lastrowid
        cursor.execute("UPDATE ads SET sound_id = %s WHERE id = %s", (new_id, ad_id))
        conn.commit()
        return (_row_to_ad_audio(_get_sound_row(cursor, new_id)), None)

    if has_file:
        if rights not in ("1", "true", "yes"):
            return (None, "You must confirm you have rights to use this audio")
        if not allowed_audio_file(music_file.filename):
            return (None, "Invalid audio type. Use MP3, WAV, M4A, AAC, or OGG")
        try:
            meta = _save_ad_sound(music_file, advertiser_id)
        except ValueError as ve:
            return (None, str(ve))
        trim_start_raw = request.form.get("audio_trim_start")
        trim_end_raw   = request.form.get("audio_trim_end")
        try:
            trim_start = max(0.0, float(trim_start_raw)) if trim_start_raw not in (None, "") else None
            trim_end   = max(0.0, float(trim_end_raw))   if trim_end_raw   not in (None, "") else None
        except (TypeError, ValueError):
            trim_start, trim_end = None, None
        duration_raw = request.form.get("audio_duration")
        try:
            duration_hint = round(float(duration_raw), 2) if duration_raw else None
        except (TypeError, ValueError):
            duration_hint = None
        trimmed_ok, final_dur = _trim_audio_in_place(
            meta["filepath"],
            meta["filename"].rsplit(".", 1)[1].lower(),
            trim_start=trim_start, trim_end=trim_end,
        )
        effective_duration = final_dur if trimmed_ok else duration_hint
        _commit_ad_sound(meta)
        cursor.execute("DELETE FROM update_sounds WHERE ad_id = %s AND source_type = 'ad'", (ad_id,))
        cursor.execute(
            """
            INSERT INTO update_sounds
                (story_id, ad_id, user_id, source_type,
                 original_filename, filename, audio_url,
                 mime_type, file_size, duration, trim_start, trim_end)
            VALUES (NULL, %s, %s, 'ad', %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (ad_id, advertiser_id,
             meta["original_filename"], meta["filename"], meta["audio_url"],
             meta["mime_type"], meta["file_size"], effective_duration,
             trim_start, trim_end),
        )
        conn.commit()
        new_id = cursor.lastrowid
        cursor.execute("UPDATE ads SET sound_id = %s WHERE id = %s", (new_id, ad_id))
        conn.commit()
        return (_row_to_ad_audio(_get_sound_row(cursor, new_id)), None)

    return (None, None)

def get_user_id_from_request():
    auth = request.headers.get("Authorization")
    if not auth or not auth.startswith("Bearer "):
        return None
    data = verify_token(auth.split(" ")[1])
    if not data:
        return None
    return data.get("id")

def _normalize_link(raw):
    """Strict destination link. Returns a clean absolute http(s) URL or None.
    Bare domains get https://. javascript:, data:, file:, //host etc. are rejected."""
    if raw is None:
        return None
    v = str(raw).strip()
    if not v or len(v) > 2000 or any(c in v for c in (" ", "\n", "\r", "\t", "<", ">", '"', "'")):
        return None
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", v):
        if v.startswith("//"):
            return None
        v = "https://" + v
    from urllib.parse import urlsplit
    try:
        u = urlsplit(v)
    except ValueError:
        return None
    if u.scheme.lower() not in ("http", "https") or not u.hostname or u.username or u.password:
        return None
    host = u.hostname
    if "." not in host and host.lower() != "localhost":
        return None
    return v

MAX_TARGET_CLICKS = 10000

def target_raw_over(raw):
    try:
        return int(float(raw)) > MAX_TARGET_CLICKS
    except (TypeError, ValueError):
        return False

def _parse_target(raw, default=0):
    """Returns (target:int, error:str|None). Enforces 0..MAX_TARGET_CLICKS."""
    if raw in (None, ""):
        return default, None
    try:
        t = int(float(raw))
    except (TypeError, ValueError):
        return default, "Target clicks must be a number"
    if t < 0:
        return default, "Target clicks cannot be negative"
    if t > MAX_TARGET_CLICKS:
        return default, f"Target clicks cannot exceed {MAX_TARGET_CLICKS:,}"
    return t, None

@advertise_bp.route("/static/uploads/ad_banners/<path:filename>")
def serve_ad_banner(filename):
    try:
        return send_from_directory(UPLOAD_FOLDER, filename)
    except Exception:
        return jsonify({"success": False, "message": "File not found"}), 404

@advertise_bp.route("/ad/<int:ad_id>", methods=["GET"])
def get_ad(ad_id):
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            _archive_expired_campaigns(cursor, advertiser_id)
            conn.commit()

            cursor.execute(
                """
                SELECT id, business_name, description, type, link,
                       image_url, region, price, target, clicks,
                       billable_clicks, campaign_spent_cents, sound_id,
                       status, start_at, end_at, created_at, updated_at
                FROM ads WHERE id = %s AND advertiser_id = %s
                """,
                (ad_id, advertiser_id),
            )
            ad = cursor.fetchone()
            if not ad:
                return jsonify({"success": False, "message": "Ad not found"}), 404

            audio = None
            if ad.get("sound_id"):
                srow = _get_sound_row(cursor, ad["sound_id"])
                audio = _row_to_ad_audio(srow)

            return jsonify({
                "success": True,
                "ad": {
                    "id": ad["id"], "business_name": ad["business_name"],
                    "description": ad["description"], "type": ad["type"],
                    "link": ad["link"], "image_url": ad["image_url"],
                    "region": ad["region"],
                    "price": str(ad["price"]) if ad["price"] else "0.00",
                    "target": ad["target"] or 0, "clicks": ad["clicks"] or 0,
                    "billable_clicks": ad["billable_clicks"] or 0,
                    "campaign_spent_cents": ad["campaign_spent_cents"] or 0,
                    "sound_id": ad.get("sound_id"), "status": ad["status"],
                    "start_at": ad["start_at"].isoformat() if ad["start_at"] else None,
                    "end_at": ad["end_at"].isoformat() if ad["end_at"] else None,
                    "created_at": ad["created_at"].isoformat() if ad["created_at"] else None,
                    "updated_at": ad["updated_at"].isoformat() if ad["updated_at"] else None,
                    "audio": audio,
                },
            }), 200
    except Exception as e:
        print("get_ad error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad/<int:ad_id>/music", methods=["GET"])
def get_ad_music(ad_id):
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                if not _get_ad_owner(cursor, ad_id, advertiser_id):
                    return jsonify({"success": False, "message": "Ad not found"}), 404
                cursor.execute("SELECT sound_id FROM ads WHERE id = %s", (ad_id,))
                row = cursor.fetchone()
                sound_id = row["sound_id"] if row else None
                audio = None
                if sound_id:
                    audio = _row_to_ad_audio(_get_sound_row(cursor, sound_id))
                if not audio:
                    cursor.execute(
                        """
                        SELECT id, original_filename, filename, audio_url,
                               mime_type, file_size, duration, trim_start, trim_end
                        FROM update_sounds WHERE ad_id = %s AND source_type = 'ad'
                        ORDER BY id DESC LIMIT 1
                        """,
                        (ad_id,),
                    )
                    srow = cursor.fetchone()
                    if srow:
                        audio = _row_to_ad_audio(srow)
                        cursor.execute("UPDATE ads SET sound_id = %s WHERE id = %s", (srow["id"], ad_id))
                        conn.commit()
            return jsonify({"success": True, "audio": audio}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ get_ad_music error: {e}")
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad/<int:ad_id>/music", methods=["PUT"])
def update_ad_music(ad_id):
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                if not _get_ad_owner(cursor, ad_id, advertiser_id):
                    return jsonify({"success": False, "message": "Ad not found"}), 404
                data = request.get_json(silent=True) or {}
                if data.get("remove"):
                    cursor.execute("UPDATE ads SET sound_id = NULL WHERE id = %s", (ad_id,))
                    cursor.execute("DELETE FROM update_sounds WHERE ad_id = %s AND source_type = 'ad'", (ad_id,))
                    conn.commit()
                    return jsonify({"success": True, "audio": None}), 200
                reuse_id = data.get("reuse_sound_id") or data.get("sound_id")
                if reuse_id is None:
                    return jsonify({"success": False, "message": "reuse_sound_id or remove required"}), 400
                src = _get_sound_row(cursor, reuse_id)
                if not src:
                    return jsonify({"success": False, "message": "Sound not found"}), 404
                cursor.execute("DELETE FROM update_sounds WHERE ad_id = %s AND source_type = 'ad'", (ad_id,))
                cursor.execute(
                    """
                    INSERT INTO update_sounds
                        (story_id, ad_id, user_id, source_type,
                         original_filename, filename, audio_url,
                         mime_type, file_size, duration, trim_start, trim_end)
                    VALUES (NULL, %s, %s, 'ad', %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (ad_id, advertiser_id,
                     src["original_filename"], src["filename"], src["audio_url"],
                     src["mime_type"], src["file_size"], src["duration"],
                     src.get("trim_start"), src.get("trim_end")),
                )
                conn.commit()
                new_id = cursor.lastrowid
                cursor.execute("UPDATE ads SET sound_id = %s, updated_at = NOW() WHERE id = %s", (new_id, ad_id))
                conn.commit()
            return jsonify({"success": True, "audio": _row_to_ad_audio(_get_sound_row(cursor, new_id))}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ update_ad_music error: {e}")
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad/<int:ad_id>/music/upload", methods=["POST"])
def upload_ad_music(ad_id):
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        audio_file = (
            request.files.get("music")
            or request.files.get("ad_audio")
            or request.files.get("story_audio")
            or request.files.get("audio")
        )
        if not audio_file or not audio_file.filename:
            return jsonify({"success": False, "message": "No audio uploaded"}), 400
        if not allowed_audio_file(audio_file.filename):
            return jsonify({"success": False, "message": "Invalid audio type"}), 400
        rights = (request.form.get("rights_confirmed") or "").lower()
        if rights not in ("1", "true", "yes"):
            return jsonify({"success": False, "message": "You must confirm you have rights to use this audio"}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                if not _get_ad_owner(cursor, ad_id, advertiser_id):
                    return jsonify({"success": False, "message": "Ad not found"}), 404
            meta = _save_ad_sound(audio_file, advertiser_id)
            trim_start_raw = request.form.get("audio_trim_start")
            trim_end_raw   = request.form.get("audio_trim_end")
            try:
                trim_start = max(0.0, float(trim_start_raw)) if trim_start_raw not in (None, "") else None
                trim_end   = max(0.0, float(trim_end_raw))   if trim_end_raw   not in (None, "") else None
            except (TypeError, ValueError):
                trim_start, trim_end = None, None
            duration_raw = request.form.get("audio_duration")
            try:
                duration_hint = round(float(duration_raw), 2) if duration_raw else None
            except (TypeError, ValueError):
                duration_hint = None
            trimmed_ok, final_dur = _trim_audio_in_place(
                meta["filepath"],
                meta["filename"].rsplit(".", 1)[1].lower(),
                trim_start=trim_start, trim_end=trim_end,
            )
            effective_duration = final_dur if trimmed_ok else duration_hint
            _commit_ad_sound(meta)
            with conn.cursor() as cursor:
                cursor.execute("DELETE FROM update_sounds WHERE ad_id = %s AND source_type = 'ad'", (ad_id,))
                cursor.execute(
                    """
                    INSERT INTO update_sounds
                        (story_id, ad_id, user_id, source_type,
                         original_filename, filename, audio_url,
                         mime_type, file_size, duration, trim_start, trim_end)
                    VALUES (NULL, %s, %s, 'ad', %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (ad_id, advertiser_id,
                     meta["original_filename"], meta["filename"], meta["audio_url"],
                     meta["mime_type"], meta["file_size"], effective_duration,
                     trim_start, trim_end),
                )
                conn.commit()
                sound_id = cursor.lastrowid
                cursor.execute("UPDATE ads SET sound_id = %s, updated_at = NOW() WHERE id = %s", (sound_id, ad_id))
                conn.commit()
            return jsonify({
                "success": True,
                "audio": {
                    "id": sound_id,
                    "original_filename": meta["original_filename"],
                    "display_name": meta["original_filename"],
                    "filename": meta["filename"],
                    "audio_url": meta["audio_url"],
                    "mime_type": meta["mime_type"],
                    "file_size": meta["file_size"],
                    "duration": effective_duration,
                    "trim_start": trim_start,
                    "trim_end": trim_end,
                },
            }), 200
        finally:
            db.return_connection(conn)
    except ValueError as ve:
        return jsonify({"success": False, "message": str(ve)}), 400
    except Exception as e:
        print(f"❌ upload_ad_music error: {e}")
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad/music/library", methods=["GET"])
def get_ad_music_library():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        search = (request.args.get("search") or "").strip()
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                where = ["ss.is_admin_deleted = 0"]
                params = []
                if search:
                    where.append("ss.original_filename LIKE %s")
                    params.append(f"%{search}%")
                cursor.execute(
                    f"""
                    SELECT ss.id, ss.original_filename, ss.filename, ss.audio_url,
                           ss.mime_type, ss.file_size, ss.duration,
                           ss.trim_start, ss.trim_end, ss.created_at
                    FROM update_sounds ss
                    WHERE {' AND '.join(where)}
                    ORDER BY ss.created_at DESC LIMIT 400
                    """,
                    params,
                )
                rows = cursor.fetchall()
            seen = set()
            out = []
            for r in rows:
                key = (r["original_filename"] or "").strip().lower()
                if not key or key in seen:
                    continue
                seen.add(key)
                out.append({
                    "id": r["id"], "name": r["original_filename"],
                    "audio_url": r["audio_url"],
                    "duration": float(r["duration"]) if r.get("duration") is not None else None,
                    "file_size": r["file_size"],
                    "trim_start": float(r["trim_start"]) if r.get("trim_start") is not None else None,
                    "trim_end": float(r["trim_end"]) if r.get("trim_end") is not None else None,
                    "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                })
                if len(out) >= 100:
                    break
            return jsonify({"success": True, "sounds": out}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ get_ad_music_library error: {e}")
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad", methods=["POST"])
def create_ad():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            _banned, _deleted, payload = _advertiser_state(cursor, advertiser_id)
            if payload is not None:
                return jsonify({
                    "success": False,
                    "account_status": payload["status"],
                    **payload,
                }), 403

            cursor.execute("SELECT id, business_name FROM advertisers WHERE id = %s", (advertiser_id,))
            adv = cursor.fetchone()
            if not adv:
                return jsonify({"success": False, "message": "Advertiser not found"}), 404

            cursor.execute("SELECT id FROM ads WHERE advertiser_id = %s LIMIT 1", (adv["id"],))
            if cursor.fetchone():
                return jsonify({"success": False, "message": "You already have a campaign. Edit it instead."}), 409

            description = request.form.get("description")
            ad_type = request.form.get("type", "General")
            _raw_link = (request.form.get("link") or "").strip()
            link = _normalize_link(_raw_link) if _raw_link else None
            if _raw_link and not link:
                return jsonify({"success": False, "message": "Please enter a valid destination link (https://...)", "code": "bad_link"}), 400
            region = _normalize_region(request.form.get("region"))
            price = request.form.get("price", 0)
            target, target_err = _parse_target(request.form.get("target", 0))
            if target_err:
                return jsonify({"success": False, "message": target_err, "code": "target_too_high" if target_raw_over(request.form.get("target")) else "bad_target"}), 400

            if not description:
                return jsonify({"success": False, "message": "Description required"}), 400

            image = request.files.get("image")
            if not image or not image.filename:
                return jsonify({"success": False, "message": "Please upload a banner image"}), 400

            try:
                meta = save_ad_banner(image, adv["id"])
                image_url = meta["url"]
            except ValueError as ve:
                return jsonify({"success": False, "message": str(ve)}), 400

            cursor.execute(
                """
                INSERT INTO ads
                    (advertiser_id, business_name, description, type, link,
                     image_url, region, price, target, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 2)
                """,
                (adv["id"], adv["business_name"], description, ad_type, link,
                 image_url, region, price, target),
            )
            ad_id = cursor.lastrowid
            conn.commit()

            audio, music_err = _apply_ad_music_from_form(cursor, conn, ad_id, adv["id"])

            return jsonify({
                "success": True,
                "message": "Campaign created",
                "ad_id": ad_id,
                "image_url": image_url,
                "audio": audio,
            }), 200
    except Exception as e:
        print("create_ad error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad/<int:ad_id>", methods=["PUT"])
def update_ad(ad_id):
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, business_name FROM advertisers WHERE id = %s", (advertiser_id,))
            adv = cursor.fetchone()
            if not adv:
                return jsonify({"success": False, "message": "Advertiser not found"}), 404

            cursor.execute(
                "SELECT id, image_url, price, target, status, region FROM ads WHERE id = %s AND advertiser_id = %s",
                (ad_id, adv["id"]),
            )
            existing = cursor.fetchone()
            if not existing:
                return jsonify({"success": False, "message": "Ad not found"}), 404

            description = request.form.get("description")
            ad_type = request.form.get("type", "General")
            _raw_link = (request.form.get("link") or "").strip()
            link = _normalize_link(_raw_link) if _raw_link else None
            if _raw_link and not link:
                return jsonify({"success": False, "message": "Please enter a valid destination link (https://...)", "code": "bad_link"}), 400
            region = _normalize_region(request.form.get("region"), default=_normalize_region(existing.get("region")))
            price_raw = request.form.get("price")
            target_raw = request.form.get("target")

            if not description:
                return jsonify({"success": False, "message": "Description required"}), 400

            _t, _terr = _parse_target(target_raw, default=int(existing["target"] or 0))
            if _terr:
                return jsonify({"success": False, "message": _terr,
                                "code": "target_too_high" if target_raw_over(target_raw) else "bad_target"}), 400

            if existing["status"] == 1:
                if region != _normalize_region(existing.get("region")):
                    return jsonify({
                        "success": False,
                        "message": "Stop the campaign before changing the target country",
                        "code": "campaign_running",
                        "current_region": _normalize_region(existing.get("region")),
                    }), 409
                current_price = price_to_cents(existing["price"])
                current_target = int(existing["target"] or 0)
                new_price = price_to_cents(price_raw) if price_raw not in (None, "") else current_price
                new_target = int(target_raw) if target_raw not in (None, "") else current_target
                if new_price != current_price or new_target != current_target:
                    return jsonify({
                        "success": False,
                        "message": "Stop the campaign before changing CPC or target",
                        "code": "campaign_running",
                        "current_price": f"{current_price / 100:.2f}",
                        "current_target": current_target,
                    }), 409
                price = existing["price"]
                target = existing["target"]
            else:
                price = price_raw if price_raw not in (None, "") else existing["price"]
                target = _t

            image_url = existing["image_url"]
            image = request.files.get("image")
            if image and image.filename:
                try:
                    meta = save_ad_banner(image, adv["id"])
                    image_url = meta["url"]
                except ValueError as ve:
                    return jsonify({"success": False, "message": str(ve)}), 400

            cursor.execute(
                """
                UPDATE ads
                SET business_name = %s, description = %s, type = %s,
                    link = %s, image_url = %s, region = %s,
                    price = %s, target = %s, updated_at = NOW()
                WHERE id = %s
                """,
                (adv["business_name"], description, ad_type, link,
                 image_url, region, price, target, ad_id),
            )
            conn.commit()

            audio, _ = _apply_ad_music_from_form(cursor, conn, ad_id, adv["id"])

            return jsonify({
                "success": True,
                "message": "Campaign updated",
                "image_url": image_url,
                "audio": audio,
            }), 200
    except Exception as e:
        print("update_ad error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad/<int:ad_id>", methods=["DELETE"])
def delete_ad(ad_id):
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, image_url FROM ads WHERE id = %s AND advertiser_id = %s", (ad_id, advertiser_id))
            ad = cursor.fetchone()
            if not ad:
                return jsonify({"success": False, "message": "Ad not found"}), 404
            delete_banner_file(ad.get("image_url"))
            cursor.execute("DELETE FROM update_sounds WHERE ad_id = %s AND source_type = 'ad'", (ad_id,))
            cursor.execute("DELETE FROM ads WHERE id = %s", (ad_id,))
            conn.commit()
        return jsonify({"success": True, "message": "Ad deleted"}), 200
    except Exception as e:
        print("delete_ad error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad/<int:ad_id>/activate", methods=["POST"])
def activate_ad(ad_id):
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            _banned, _deleted, payload = _advertiser_state(cursor, advertiser_id)
            if payload is not None:
                return jsonify({
                    "success": False,
                    "account_status": payload["status"],
                    **payload,
                }), 403

        data = request.json or {}
        try:
            days = int(data.get("days") or CAMPAIGN_MAX_DAYS)
        except (ValueError, TypeError):
            days = CAMPAIGN_MAX_DAYS
        days = max(CAMPAIGN_MIN_DAYS, min(days, CAMPAIGN_MAX_DAYS))

        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM advertisers WHERE id = %s", (advertiser_id,))
            if not cursor.fetchone():
                return jsonify({"success": False, "message": "Advertiser not found"}), 404
            # A campaign that ran out of time must be closed (history written, counters reset) BEFORE a new
            # one starts, otherwise its old clicks would count against the new target.
            _archive_expired_campaigns(cursor, advertiser_id)
            cursor.execute(
                "SELECT id, status, price, target, clicks, link FROM ads WHERE id = %s AND advertiser_id = %s",
                (ad_id, advertiser_id),
            )
            ad = cursor.fetchone()
            if not ad:
                return jsonify({"success": False, "message": "Ad not found"}), 404
            if not _normalize_link(ad.get("link")):
                return jsonify({
                    "success": False,
                    "code": "link_required",
                    "message": "Add a valid destination link (https://...) before activating your campaign",
                }), 400
            price_cents = price_to_cents(ad["price"])
            target = ad["target"] or 0
            already_clicked = int(ad["clicks"] or 0)
            remaining_clicks = max(0, target - already_clicked)
            required_cents = price_cents * remaining_clicks
            if target <= 0:
                return jsonify({"success": False, "message": "Set a target click count before promoting"}), 400
            if target > MAX_TARGET_CLICKS:
                return jsonify({"success": False, "message": f"Target clicks cannot exceed {MAX_TARGET_CLICKS:,}. Lower it to continue."}), 400
            if remaining_clicks <= 0:
                return jsonify({"success": False, "message": "Target already reached. Increase the target to run again."}), 400
            wallet = get_or_create_wallet(cursor, advertiser_id)
            conn.commit()
            if wallet["balance_cents"] < required_cents:
                shortfall = required_cents - wallet["balance_cents"]
                topup_amount = max(MIN_TOPUP_CENTS, shortfall)
                if topup_amount > MAX_TOPUP_CENTS:
                    return jsonify({
                        "success": False,
                        "insufficient_funds": True,
                        "message": f"This promotion needs ${shortfall / 100:,.2f} more in your wallet. "
                                   f"Top up in payments of up to ${MAX_TOPUP_CENTS / 100:,.2f}, then promote again, "
                                   "or lower the target or the price per click.",
                        "required_cents": required_cents,
                        "balance_cents": wallet["balance_cents"],
                        "shortfall_cents": shortfall,
                    }), 402
                try:
                    session = stripe.checkout.Session.create(
                        payment_method_types=["card"],
                        line_items=[{
                            "price_data": {
                                "currency": STRIPE_CURRENCY,
                                "product_data": {
                                    "name": "Ad Wallet Top-Up",
                                    "description": f"Promote campaign #{ad_id}",
                                },
                                "unit_amount": topup_amount,
                            },
                            "quantity": 1,
                        }],
                        mode="payment",
                        success_url=f"{_return_base()}/advertise.html?topup=success&session_id={{CHECKOUT_SESSION_ID}}",
                        cancel_url=f"{_return_base()}/advertise.html",
                        metadata={
                            "kind": "wallet_topup",
                            "advertiser_id": str(advertiser_id),
                            "amount_cents": str(topup_amount),
                            "promote_ad_id": str(ad_id),
                        },
                    )
                    cursor.execute(
                        """
                        INSERT INTO wallet_transactions
                            (advertiser_id, ad_id, type, amount_cents,
                             balance_after_cents, stripe_session_id, status)
                        VALUES (%s, %s, 'topup', %s, 0, %s, 0)
                        """,
                        (advertiser_id, ad_id, topup_amount, session.id),
                    )
                    conn.commit()
                    return jsonify({
                        "success": False,
                        "insufficient_funds": True,
                        "message": "Wallet too low for this promotion",
                        "required_cents": required_cents,
                        "balance_cents": wallet["balance_cents"],
                        "shortfall_cents": shortfall,
                        "checkout_url": session.url,
                        "session_id": session.id,
                    }), 402
                except Exception as e:
                    print("stripe activate error:", e)
                    return jsonify({
                        "success": False,
                        "insufficient_funds": True,
                        "message": "Wallet too low. Please top up manually.",
                        "required_cents": required_cents,
                        "balance_cents": wallet["balance_cents"],
                        "shortfall_cents": shortfall,
                    }), 402
            now = _db_now(cursor)
            end = now + timedelta(days=days)
            cursor.execute(
                """
                UPDATE ads
                SET status = 1, start_at = %s, end_at = %s,
                    created_at = %s, updated_at = NOW()
                WHERE id = %s
                """,
                (now, end, now, ad_id),
            )
            conn.commit()
            return jsonify({
                "success": True,
                "message": f"Campaign active for {days} day(s)",
                "start_at": now.isoformat(),
                "end_at": end.isoformat(),
                "required_cents": required_cents,
                "balance_cents": wallet["balance_cents"],
            }), 200
    except Exception as e:
        print("activate_ad error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ad/<int:ad_id>/status", methods=["POST"])
def update_ad_status(ad_id):
    try:
        advertiser_id = get_advertiser_id_from_request()
        data = request.json or {}
        new_status = data.get("status")
        if new_status not in (0, 1):
            return jsonify({"success": False, "message": "Invalid status"}), 400
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM advertisers WHERE id = %s", (advertiser_id,))
            if not cursor.fetchone():
                return jsonify({"success": False, "message": "Advertiser not found"}), 404
            cursor.execute(
                """
                SELECT id, advertiser_id, business_name, type, region,
                       description, link, image_url, price, target, clicks,
                       billable_clicks, campaign_spent_cents,
                       start_at, end_at, status
                FROM ads WHERE id = %s AND advertiser_id = %s
                """,
                (ad_id, advertiser_id),
            )
            ad = cursor.fetchone()
            if not ad:
                return jsonify({"success": False, "message": "Ad not found"}), 404
            if new_status == 1:
                return activate_ad(ad_id)
            if ad["status"] in (1, 3):
                conn.begin()
                cursor.execute(
                    """
                    SELECT id, advertiser_id, business_name, type, region, description, link, image_url,
                           price, target, clicks, billable_clicks, campaign_spent_cents, start_at, end_at, status
                    FROM ads WHERE id = %s AND advertiser_id = %s AND status IN (1, 3) FOR UPDATE
                    """,
                    (ad_id, advertiser_id),
                )
                running = cursor.fetchone()
                if running:
                    _archive_campaign(cursor, running, "manual_stop")
                conn.commit()
            return jsonify({
                "success": True,
                "message": "Campaign stopped and archived",
                "new_status": 2,
            }), 200
    except Exception as e:
        print("update_ad_status error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

def _bill_ad_click(conn, cursor, ad, ad_id, user_id, dest_link, ip, ua, browser_name, browser_version, month_year):
    """Bill one click. Runs inside the transaction (wallet and ad rows already locked) that
    track_ad_click opened; every path ends with commit (or rollback in the caller on an error)."""
    price_cents = price_to_cents(ad["price"])
    cursor.execute(
        """
        SELECT COUNT(*) AS c FROM ad_clicks_deduct_amount
        WHERE ad_id = %s AND user_id = %s AND month_year = %s
        """,
        (ad_id, user_id, month_year),
    )
    already_charged = (cursor.fetchone()["c"] or 0) > 0

    cursor.execute(
        """
        INSERT INTO ad_clicks
            (ad_id, user_id, ip_address, user_agent,
             browser_name, browser_version, click_count)
        VALUES (%s, %s, %s, %s, %s, %s, 1)
        """,
        (ad_id, user_id, ip, ua, browser_name, browser_version),
    )
    click_id = cursor.lastrowid

    if already_charged:
        conn.commit()
        return jsonify({
            "success": True,
            "message": "Duplicate click this month — not billed",
            "link": dest_link,
            "is_unique": False,
            "wallet_balance_cents": None,
        }), 200

    cursor.execute(
        """
        UPDATE ad_wallets
        SET balance_cents = balance_cents - %s
        WHERE advertiser_id = %s AND balance_cents >= %s
        """,
        (price_cents, ad["advertiser_id"], price_cents),
    )
    if cursor.rowcount == 0:
        _archive_campaign(cursor, ad, "insufficient_funds")
        conn.commit()
        return jsonify({
            "success": False,
            "message": "Insufficient funds — campaign stopped and archived",
            "ad_stopped": True,
        }), 402

    cursor.execute("SELECT balance_cents FROM ad_wallets WHERE advertiser_id = %s", (ad["advertiser_id"],))
    balance_after = cursor.fetchone()["balance_cents"]
    balance_before = balance_after + price_cents

    cursor.execute(
        """
        INSERT INTO wallet_transactions
            (advertiser_id, ad_id, type, amount_cents,
             balance_after_cents, status)
        VALUES (%s, %s, 'click_deduct', %s, %s, 1)
        """,
        (ad["advertiser_id"], ad_id, -price_cents, balance_after),
    )
    txn_id = cursor.lastrowid

    cursor.execute(
        """
        INSERT INTO ad_clicks_deduct_amount
            (ad_id, advertiser_id, user_id, click_id,
             wallet_transaction_id, amount_cents,
             balance_before_cents, balance_after_cents,
             month_year, is_unique)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 1)
        """,
        (ad_id, ad["advertiser_id"], user_id, click_id, txn_id,
         price_cents, balance_before, balance_after, month_year),
    )

    cursor.execute(
        """
        UPDATE ads
        SET clicks = clicks + 1,
            billable_clicks = billable_clicks + 1,
            campaign_spent_cents = campaign_spent_cents + %s,
            updated_at = NOW()
        WHERE id = %s
        """,
        (price_cents, ad_id),
    )

    cursor.execute("SELECT clicks, target FROM ads WHERE id = %s", (ad_id,))
    row = cursor.fetchone()
    ad_stopped = False
    if row["target"] and row["clicks"] >= row["target"]:
        cursor.execute(
            """
            SELECT id, advertiser_id, business_name, type, region,
                   description, link, image_url, price, target, clicks,
                   billable_clicks, campaign_spent_cents,
                   start_at, end_at, status
            FROM ads WHERE id = %s
            """,
            (ad_id,),
        )
        fresh = cursor.fetchone()
        _archive_campaign(cursor, fresh, "target_reached")
        ad_stopped = True

    conn.commit()

    try:
        record_signal(user_id, ad_id, "click", commit=False)
    except Exception:
        pass

    return jsonify({
        "success": True,
        "message": "Click tracked and billed",
        "link": dest_link,
        "is_unique": True,
        "wallet_balance_cents": balance_after,
        "clicks": row["clicks"],
        "ad_stopped": ad_stopped,
        "deducted_amount_cents": price_cents,
        "balance_before_cents": balance_before,
        "balance_after_cents": balance_after,
        "click_id": click_id,
        "transaction_id": txn_id,
    }), 200


@advertise_bp.route("/ad/click/<int:ad_id>", methods=["POST"])
def track_ad_click(ad_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({"success": False, "message": "Authentication required"}), 401
        ip = (request.headers.get("X-Forwarded-For", request.remote_addr) or "").split(",")[0].strip()[:64]
        ua = request.headers.get("User-Agent")
        browser_name, browser_version = "Unknown", "Unknown"
        if ua:
            if "OPR/" in ua:
                m = re.search(r"OPR/([0-9.]+)", ua); browser_name, browser_version = "Opera", (m.group(1) if m else "Unknown")
            elif "Edg/" in ua:
                m = re.search(r"Edg/([0-9.]+)", ua); browser_name, browser_version = "Edge", (m.group(1) if m else "Unknown")
            elif "Chrome/" in ua:
                m = re.search(r"Chrome/([0-9.]+)", ua); browser_name, browser_version = "Chrome", (m.group(1) if m else "Unknown")
            elif "Firefox/" in ua:
                m = re.search(r"Firefox/([0-9.]+)", ua); browser_name, browser_version = "Firefox", (m.group(1) if m else "Unknown")
            elif "Safari/" in ua:
                m = re.search(r"Version/([0-9.]+)", ua); browser_name, browser_version = "Safari", (m.group(1) if m else "Unknown")

        conn = db.get_connection()
        ad_cols = """id, advertiser_id, business_name, type, region,
                       description, link, image_url, price, target, clicks,
                       billable_clicks, campaign_spent_cents,
                       start_at, end_at, status"""
        with conn.cursor() as cursor:
            cursor.execute(f"SELECT {ad_cols} FROM ads WHERE id = %s", (ad_id,))
            ad = cursor.fetchone()
            if not ad:
                return jsonify({"success": False, "message": "Ad not found"}), 404
            if ad["status"] != 1:
                return jsonify({"success": False, "message": "Campaign not active"}), 400
            dest_link = _normalize_link(ad.get("link"))
            if not dest_link:
                return jsonify({"success": False, "message": "This ad has no valid destination", "code": "bad_link"}), 422

            # Everything below is ONE transaction (connections autocommit, so it is started explicitly):
            # lock the advertiser's wallet, then the ad, and look again. Two clicks at the same moment can then
            # no longer both pass the "still running / under target / not billed yet" checks.
            conn.begin()
            try:
                cursor.execute("SELECT balance_cents FROM ad_wallets WHERE advertiser_id = %s FOR UPDATE", (ad["advertiser_id"],))
                cursor.fetchone()
                cursor.execute(f"SELECT {ad_cols} FROM ads WHERE id = %s FOR UPDATE", (ad_id,))
                ad = cursor.fetchone()
                now_db = _db_now(cursor)
                month_year = now_db.strftime("%Y-%m")
                if not ad or ad["status"] != 1:
                    conn.rollback()
                    return jsonify({"success": False, "message": "Campaign not active"}), 400
                if ad["end_at"] and ad["end_at"] <= now_db:
                    _archive_campaign(cursor, ad, "expired")
                    conn.commit()
                    return jsonify({"success": False, "message": "Campaign expired"}), 410
                if ad["target"] and (ad["clicks"] or 0) >= ad["target"]:
                    _archive_campaign(cursor, ad, "target_reached")
                    conn.commit()
                    return jsonify({"success": False, "message": "Target reached"}), 410
                return _bill_ad_click(conn, cursor, ad, ad_id, user_id, dest_link, ip, ua,
                                      browser_name, browser_version, month_year)
            except Exception:
                conn.rollback()
                raise

    except Exception as e:
        print("track_ad_click error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/ads", methods=["GET"])
def get_public_ads():
    try:
        region = _normalize_region(request.args.get("region"), default="US")
        limit = request.args.get("limit", 20, type=int)
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, business_name, description, type, link,
                       image_url, price, clicks, region, created_at
                FROM ads
                WHERE status = 1
                  AND (region = %s OR region = 'GLOBAL' OR region IS NULL OR region = '')
                  AND (end_at IS NULL OR end_at > NOW())
                  AND (target = 0 OR clicks < target)
                  AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
                  AND (is_suspended = 0 OR is_suspended IS NULL)
                ORDER BY created_at DESC LIMIT %s
                """,
                (region, limit),
            )
            ads = cursor.fetchall()
            return jsonify({
                "success": True,
                "ads": [{
                    "id": a["id"], "business_name": a["business_name"],
                    "description": a["description"], "type": a["type"],
                    "link": a["link"], "image_url": a["image_url"],
                    "price": str(a["price"]) if a["price"] else "0.00",
                    "clicks": a["clicks"] or 0, "region": a["region"],
                    "created_at": a["created_at"].isoformat() if a["created_at"] else None,
                } for a in ads],
            }), 200
    except Exception as e:
        print("get_public_ads error:", e)
        return jsonify({"success": False, "message": str(e)}), 500
