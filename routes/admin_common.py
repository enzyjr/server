"""Shared by the admin routes: the blueprint, admin check, logging helpers, admin tables."""

from flask import Blueprint, request
import os
from models.db import db
from services.jwt_service import verify_token
from services.ban_service import sweep_expired_bans


admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


DEFAULT_AVATAR = "/static/images/default_avatar.png"

BROKEN_FALLBACK = "/static/images/broken_fall.png"

print("✅ admin_routes.py LOADED — phase-7 build v1")

def get_full_image_url(image_path, fallback=None):
    if not image_path:
        return fallback
    if image_path.startswith('http'):
        return image_path
    if image_path.startswith('/static/'):
        return request.host_url.rstrip('/') + image_path
    if image_path.startswith('/uploads/'):
        return request.host_url.rstrip('/') + '/static' + image_path
    if image_path.startswith('uploads/'):
        return request.host_url.rstrip('/') + '/static/' + image_path
    filename = image_path.split('/')[-1]
    return request.host_url.rstrip('/') + '/static/uploads/profile_pictures/' + filename

def format_bytes(b):
    try:
        b = float(b or 0)
    except Exception:
        return "0 B"
    for unit in ['B', 'KB', 'MB', 'GB', 'TB', 'PB']:
        if b < 1024:
            return f"{b:.2f} {unit}" if unit != 'B' else f"{int(b)} B"
        b /= 1024
    return f"{b:.2f} EB"

def format_duration(seconds):
    try:
        s = float(seconds or 0)
    except Exception:
        return "0:00"
    m = int(s // 60)
    sec = int(s % 60)
    return f"{m}:{sec:02d}"

def _require_admin():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data or not user_data.get('is_admin'):
        return None
    try:
        sweep_expired_bans()
    except Exception:
        pass
    return user_data

def _compute_update_status(s, now):
    is_deleted = bool(s.get('is_admin_deleted', 0))
    is_fixed = bool(s.get('fixed', 0))
    is_expired = bool(
        s.get('expires_at') and now > s['expires_at'] and not is_fixed
    )
    if is_deleted:
        status = 'deleted'
    elif is_fixed:
        status = 'pinned'
    elif is_expired:
        status = 'expired'
    else:
        status = 'active'
    return status, is_expired, is_fixed, is_deleted

def _log_ban_action(cursor, user_id, action, reason=None,
                    duration_hours=None, expires_at=None, issued_by=None):
    cursor.execute("""
        INSERT INTO user_bans
            (user_id, action, reason, duration_hours, expires_at, issued_by)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (user_id, action, reason, duration_hours, expires_at, issued_by))

def _notify_admin_action(cursor, user_id, ntype, target_id=None,
                         reason=None, message=None, image_url=None):
    try:
        cursor.execute("""
            INSERT INTO admin_action_notifications
                (user_id, recipient_kind, type, target_id, reason, message, image_url)
            VALUES (%s, 'user', %s, %s, %s, %s, %s)
        """, (user_id, ntype, target_id, reason, message, image_url))
    except Exception as e:
        print(f"⚠️ admin_action_notify failed: {e}")

def ensure_admin_tables():
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS admin_verification_codes (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    email VARCHAR(100) NOT NULL,
                    code VARCHAR(6) NOT NULL,
                    is_used BOOLEAN DEFAULT FALSE,
                    expires_at TIMESTAMP NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    INDEX idx_email_code (email, code),
                    INDEX idx_expires_at (expires_at),
                    INDEX idx_is_used (is_used)
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS admin_logins (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    email VARCHAR(100) NOT NULL,
                    login_time TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    ip_address VARCHAR(45),
                    user_agent TEXT,
                    INDEX idx_email (email),
                    INDEX idx_login_time (login_time)
                )
            """)
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned BOOLEAN DEFAULT FALSE")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS is_admin_deleted BOOLEAN DEFAULT FALSE")
            cursor.execute("ALTER TABLE updates ADD COLUMN IF NOT EXISTS is_admin_deleted BOOLEAN DEFAULT FALSE")
            cursor.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS admin_deleted_at TIMESTAMP NULL DEFAULT NULL")
            cursor.execute("ALTER TABLE updates ADD COLUMN IF NOT EXISTS admin_deleted_at TIMESTAMP NULL DEFAULT NULL")
            cursor.execute("ALTER TABLE advertisers ADD COLUMN IF NOT EXISTS is_admin_deleted BOOLEAN DEFAULT FALSE")
            cursor.execute("ALTER TABLE advertisers ADD COLUMN IF NOT EXISTS admin_deleted_at TIMESTAMP NULL DEFAULT NULL")
            cursor.execute("ALTER TABLE ads ADD COLUMN IF NOT EXISTS is_admin_deleted BOOLEAN DEFAULT FALSE")
            cursor.execute("ALTER TABLE ads ADD COLUMN IF NOT EXISTS admin_deleted_at TIMESTAMP NULL DEFAULT NULL")
            cursor.execute("ALTER TABLE update_sounds ADD COLUMN IF NOT EXISTS is_admin_deleted BOOLEAN DEFAULT FALSE")
            cursor.execute("ALTER TABLE update_sounds ADD COLUMN IF NOT EXISTS admin_deleted_at TIMESTAMP NULL DEFAULT NULL")
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS app_versions (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    name VARCHAR(100) NOT NULL,
                    version VARCHAR(20) NOT NULL,
                    file_url VARCHAR(255) NOT NULL,
                    file_type VARCHAR(10) NOT NULL,
                    file_size VARCHAR(20) NOT NULL,
                    whats_new TEXT,
                    downloads INT DEFAULT 0,
                    today_downloads INT DEFAULT 0,
                    release_date DATE NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS revenue (
                    id INT PRIMARY KEY AUTO_INCREMENT,
                    amount DECIMAL(10,2) NOT NULL,
                    description VARCHAR(255),
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("DROP TABLE IF EXISTS versions")
            conn.commit()
            print("✅ Admin tables ready")
    except Exception as e:
        print(f"Error creating admin tables: {e}")
    finally:
        db.return_connection(conn)

AD_IMAGE_CANDIDATES = ['image_url', 'banner', 'banner_url', 'ad_image', 'creative_url', 'media_url', 'thumbnail', 'image']

def _pick_ad_image_col(cursor):
    for col in AD_IMAGE_CANDIDATES:
        try:
            cursor.execute(f"SELECT {col} FROM ads LIMIT 1")
            cursor.fetchone()
            return col
        except Exception:
            continue
    return None

def init_admin_system():
    ensure_admin_tables()

try:
    init_admin_system()
except Exception as _e:    # database not reachable at start-up: the server still starts, /health reports it
    print(f"⚠️ init_admin_system skipped: {_e}")
