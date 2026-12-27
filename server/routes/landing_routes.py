from flask import Blueprint, request, jsonify, send_from_directory, redirect, send_file, url_for
import os
import uuid
import time
from datetime import datetime
from werkzeug.utils import secure_filename
from models.db import db
import services.storage_service as storage
from services.jwt_service import verify_token

landing_bp = Blueprint("landing", __name__, url_prefix="/landing")

FEEDBACK_IMAGES_FOLDER = os.path.join(storage.UPLOAD_ROOT, 'feedback_images')   # only used to serve old local files
HOME_PAGE_URL = "home.html"

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp'}


def allowed_file(filename):
    """Check if file type is allowed"""
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


# =========================================================
#  HELPER — resolve latest version row for a given type
# =========================================================

def _fetch_latest_version(file_type):
    """
    Return the newest row from app_versions for the given
    file_type ('APK' or 'IPA') ordered by release_date, id.
    Returns None if no rows exist.
    """
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, name, version, file_url, file_type, file_size, whats_new
                FROM app_versions
                WHERE UPPER(file_type) = %s
                ORDER BY release_date DESC, id DESC
                LIMIT 1
            """, (file_type.upper(),))
            return cursor.fetchone()
    finally:
        db.return_connection(conn)


def _record_download(version_id, req):
    """
    Record a download row and bump counters. Silently ignores
    failures so the download itself is never blocked by stats.
    """
    try:
        ip_address = req.headers.get('X-Forwarded-For', req.remote_addr)
        if ip_address and ',' in ip_address:
            ip_address = ip_address.split(',')[0].strip()

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                # Ensure the table exists
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS app_downloads (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        version_id INT NOT NULL,
                        ip_address VARCHAR(45),
                        browser VARCHAR(50),
                        os VARCHAR(50),
                        platform VARCHAR(10),
                        downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (version_id) REFERENCES app_versions(id) ON DELETE CASCADE,
                        INDEX idx_version_id (version_id),
                        INDEX idx_downloaded_at (downloaded_at),
                        INDEX idx_platform (platform)
                    )
                """)
                conn.commit()

                cursor.execute("""
                    INSERT INTO app_downloads (version_id, ip_address, browser, os, platform)
                    VALUES (%s, %s, %s, %s, %s)
                """, (version_id, ip_address,
                      (req.user_agent.string or 'Unknown')[:50],
                      'Unknown', 'DIRECT'))

                cursor.execute("""
                    UPDATE app_versions
                    SET downloads = downloads + 1,
                        today_downloads = today_downloads + 1
                    WHERE id = %s
                """, (version_id,))

                conn.commit()
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"[direct-download] tracking failed: {e}")


def _build_download_response(version, req):
    """
    Given a version row, produce a Flask response that:
      - streams the binary
      - sets Content-Disposition: attachment
      - sets CORS headers
      - records the download (best-effort)
    """
    if not version:
        return None

    file_url = version['file_url'] or ''

    # file kept in Cloudinary: count the download, then send the person to it
    if file_url.startswith(('http://', 'https://')):
        _record_download(version['id'], req)
        return redirect(file_url, code=302)

    full_path = storage.local_path(file_url)
    if not full_path or not os.path.isfile(full_path):
        return None

    ext = (version['file_type'] or 'bin').lower()
    download_name = f"{version['name']}_{version['version']}.{ext}"

    # Record the hit (fire and forget)
    _record_download(version['id'], req)

    response = send_file(
        full_path,
        as_attachment=True,
        download_name=download_name,
        mimetype="application/octet-stream",
    )

    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    response.headers["Access-Control-Allow-Headers"] = "*"
    response.headers["Content-Disposition"] = f'attachment; filename="{download_name}"'
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


# =========================================================
#  PUBLIC DIRECT-DOWNLOAD ROUTES (no /landing prefix)
#  These are attached to the blueprint but with an empty
#  prefix override so the URLs are /download/apk etc.
#  We do that by registering an additional blueprint below.
# =========================================================

direct_download_bp = Blueprint("direct_download", __name__)


@direct_download_bp.route("/download/apk", methods=["GET"])
def download_latest_apk():
    """Direct link: /download/apk — auto-downloads the latest APK."""
    version = _fetch_latest_version("APK")
    resp = _build_download_response(version, request)
    if resp is None:
        # No APK available → send the user to home.html
        return redirect(HOME_PAGE_URL, code=302)
    return resp


@direct_download_bp.route("/download/ipa", methods=["GET"])
def download_latest_ipa():
    """Direct link: /download/ipa — auto-downloads the latest IPA."""
    version = _fetch_latest_version("IPA")
    resp = _build_download_response(version, request)
    if resp is None:
        return redirect(HOME_PAGE_URL, code=302)
    return resp


@direct_download_bp.route("/download/file/<int:version_id>", methods=["GET"])
def download_file_by_id(version_id):
    """
    Direct link: /download/file/<id> — auto-downloads a specific version.
    """
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, name, version, file_url, file_type, file_size, whats_new
                FROM app_versions
                WHERE id = %s
            """, (version_id,))
            version = cursor.fetchone()
    finally:
        db.return_connection(conn)

    resp = _build_download_response(version, request)
    if resp is None:
        return redirect(HOME_PAGE_URL, code=302)
    return resp


@direct_download_bp.route("/download/file/latest/<string:file_type>", methods=["GET"])
def download_latest_by_type(file_type):
    """
    Direct link: /download/file/latest/apk or /download/file/latest/ipa.
    Same behaviour as /download/apk and /download/ipa.
    """
    if file_type.lower() not in ("apk", "ipa"):
        return redirect(HOME_PAGE_URL, code=302)
    version = _fetch_latest_version(file_type.upper())
    resp = _build_download_response(version, request)
    if resp is None:
        return redirect(HOME_PAGE_URL, code=302)
    return resp


@direct_download_bp.route("/download/home", methods=["GET"])
def download_home_redirect():
    """Convenience redirect: /download/home → home.html."""
    return redirect(HOME_PAGE_URL, code=302)


@direct_download_bp.route("/download", methods=["GET"])
@direct_download_bp.route("/download/", methods=["GET"])
def download_root_redirect():
    """Any bare /download hit goes to home.html — never a blank page."""
    return redirect(HOME_PAGE_URL, code=302)


# =========================================================
#  EXISTING ENDPOINTS (kept as-is)
# =========================================================

@landing_bp.route("/versions", methods=["GET"])
def get_versions():
    """Get all app versions for download"""
    try:
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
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
                conn.commit()

                cursor.execute("""
                    SELECT id, name, version, file_url, file_type, file_size, whats_new,
                           downloads, today_downloads, release_date
                    FROM app_versions
                    ORDER BY release_date DESC, id DESC
                """)

                versions = cursor.fetchall()

                version_list = []
                for v in versions:
                    version_list.append({
                        'id': v['id'],
                        'name': v['name'],
                        'version': v['version'],
                        'file_url': v['file_url'],
                        'file_type': v['file_type'],
                        'file_size': v['file_size'],
                        'whats_new': v['whats_new'],
                        'downloads': v['downloads'] or 0,
                        'today_downloads': v['today_downloads'] or 0,
                        'release_date': v['release_date'].strftime('%d %B %Y') if v['release_date'] else None
                    })

                return jsonify({
                    'success': True,
                    'versions': version_list
                }), 200
        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error getting versions: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/download/<int:version_id>", methods=["POST"])
def download_version(version_id):
    """Track a specific version download (existing JSON API)."""
    try:
        data = request.json or {}
        browser = data.get('browser', 'Unknown')
        os_info = data.get('os', 'Unknown')
        platform = data.get('platform', 'Unknown')

        ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
        if ip_address and ',' in ip_address:
            ip_address = ip_address.split(',')[0].strip()

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, name, version, file_url, file_type, file_size, downloads
                    FROM app_versions
                    WHERE id = %s
                """, (version_id,))

                version = cursor.fetchone()

                if not version:
                    return jsonify({
                        'success': False,
                        'message': 'Version not found'
                    }), 404

                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS app_downloads (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        version_id INT NOT NULL,
                        ip_address VARCHAR(45),
                        browser VARCHAR(50),
                        os VARCHAR(50),
                        platform VARCHAR(10),
                        downloaded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (version_id) REFERENCES app_versions(id) ON DELETE CASCADE,
                        INDEX idx_version_id (version_id),
                        INDEX idx_downloaded_at (downloaded_at),
                        INDEX idx_platform (platform)
                    )
                """)
                conn.commit()

                cursor.execute("""
                    INSERT INTO app_downloads (version_id, ip_address, browser, os, platform)
                    VALUES (%s, %s, %s, %s, %s)
                """, (version_id, ip_address, browser, os_info, platform))

                cursor.execute("""
                    UPDATE app_versions
                    SET downloads = downloads + 1,
                        today_downloads = today_downloads + 1
                    WHERE id = %s
                """, (version_id,))

                conn.commit()

                file_path = version['file_url']

                return jsonify({
                    'success': True,
                    'message': 'Download tracked successfully',
                    'file_url': file_path,
                    'file_name': f"{version['name']}_{version['version']}.{version['file_type'].lower()}",
                    'downloads': (version['downloads'] or 0) + 1
                }), 200
        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error downloading version: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/downloads/stats", methods=["GET"])
def get_download_stats():
    """Get download statistics"""
    try:
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT SUM(downloads) as total FROM app_versions")
                result = cursor.fetchone()
                total = result['total'] if result else 0

                cursor.execute("SELECT SUM(today_downloads) as today FROM app_versions")
                today_result = cursor.fetchone()
                today = today_result['today'] if today_result else 0

                cursor.execute("""
                    SELECT
                        COUNT(*) as total,
                        platform
                    FROM app_downloads
                    GROUP BY platform
                """)
                platform_stats = cursor.fetchall()

                platform_data = []
                for stat in platform_stats:
                    platform_data.append({
                        'platform': stat['platform'],
                        'total': stat['total']
                    })

                return jsonify({
                    'success': True,
                    'total_downloads': total or 0,
                    'today_downloads': today or 0,
                    'by_platform': platform_data
                }), 200
        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error getting download stats: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/versions/<int:version_id>", methods=["GET"])
def get_version(version_id):
    """Get a specific version details"""
    try:
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, name, version, file_url, file_type, file_size,
                           whats_new, downloads, today_downloads, release_date
                    FROM app_versions
                    WHERE id = %s
                """, (version_id,))

                version = cursor.fetchone()

                if not version:
                    return jsonify({
                        'success': False,
                        'message': 'Version not found'
                    }), 404

                return jsonify({
                    'success': True,
                    'version': {
                        'id': version['id'],
                        'name': version['name'],
                        'version': version['version'],
                        'file_url': version['file_url'],
                        'file_type': version['file_type'],
                        'file_size': version['file_size'],
                        'whats_new': version['whats_new'],
                        'downloads': version['downloads'] or 0,
                        'today_downloads': version['today_downloads'] or 0,
                        'release_date': version['release_date'].strftime('%d %B %Y') if version['release_date'] else None
                    }
                }), 200
        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error getting version: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/downloads/today", methods=["GET"])
def get_today_downloads():
    """Get today's downloads count"""
    try:
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT COUNT(*) as today
                    FROM app_downloads
                    WHERE DATE(downloaded_at) = CURDATE()
                """)
                result = cursor.fetchone()
                today = result['today'] if result else 0

                return jsonify({
                    'success': True,
                    'today': today
                }), 200
        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error getting today downloads: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/downloads/unique", methods=["GET"])
def get_unique_downloaders():
    """Get unique downloaders count"""
    try:
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT COUNT(DISTINCT ip_address) as unique_count
                    FROM app_downloads
                """)
                result = cursor.fetchone()
                unique_count = result['unique_count'] if result else 0

                return jsonify({
                    'success': True,
                    'unique_downloaders': unique_count
                }), 200
        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error getting unique downloaders: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


# ==========================================
# ISSUE / FEEDBACK / REPORT ROUTES
# ==========================================

def get_user_from_token():
    """Extract user ID from Authorization header"""
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None, None

    token = auth_header.split(' ')[1]
    user_data = verify_token(token)

    if not user_data:
        return None, None

    return user_data.get('id'), user_data


@landing_bp.route("/feedback/submit", methods=["POST"])
def submit_feedback():
    """Submit feedback/issue/report - requires authentication"""
    try:
        user_id, user_data = get_user_from_token()

        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Authentication required. Please login.'
            }), 401

        category = request.form.get('category')
        description = request.form.get('description', '').strip()
        image = request.files.get('image')

        if not category:
            return jsonify({
                'success': False,
                'message': 'Category is required'
            }), 400

        valid_categories = ['issue', 'support', 'scam', 'feedback', 'suggestion', 'bug', 'other']
        if category not in valid_categories:
            return jsonify({
                'success': False,
                'message': f'Invalid category. Choose from: {", ".join(valid_categories)}'
            }), 400

        if not description:
            return jsonify({
                'success': False,
                'message': 'Description is required'
            }), 400

        image_url = None
        if image and allowed_file(image.filename):
            timestamp = int(time.time())
            ext = image.filename.rsplit('.', 1)[1].lower()
            filename = secure_filename(f"feedback_{user_id}_{timestamp}_{uuid.uuid4().hex[:8]}.{ext}")
            image_url = storage.save(image, 'feedback_images', filename)

        ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
        if ip_address and ',' in ip_address:
            ip_address = ip_address.split(',')[0].strip()

        user_agent = request.headers.get('User-Agent', 'Unknown')

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS issue_feedback_report (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        user_id INT NOT NULL,
                        category VARCHAR(50) NOT NULL,
                        description TEXT NOT NULL,
                        image_url VARCHAR(500),
                        ip_address VARCHAR(45),
                        user_agent TEXT,
                        status ENUM('pending', 'reviewing', 'resolved', 'rejected') DEFAULT 'pending',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                        INDEX idx_user_id (user_id),
                        INDEX idx_category (category),
                        INDEX idx_status (status),
                        INDEX idx_created_at (created_at)
                    )
                """)
                conn.commit()

                cursor.execute("""
                    INSERT INTO issue_feedback_report
                        (user_id, category, description, image_url, ip_address, user_agent, status)
                    VALUES (%s, %s, %s, %s, %s, %s, 'pending')
                """, (user_id, category, description, image_url, ip_address, user_agent))

                feedback_id = cursor.lastrowid
                conn.commit()

                return jsonify({
                    'success': True,
                    'message': 'Feedback submitted successfully',
                    'feedback_id': feedback_id,
                    'category': category,
                    'image_url': image_url
                }), 200

        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error submitting feedback: {e}")
        import traceback
        traceback.print_exc()
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/feedback/history", methods=["GET"])
def get_feedback_history():
    """Get user's feedback history - requires authentication"""
    try:
        user_id, user_data = get_user_from_token()

        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Authentication required'
            }), 401

        limit = request.args.get('limit', 20, type=int)
        offset = request.args.get('offset', 0, type=int)

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, category, description, image_url, status, created_at, updated_at
                    FROM issue_feedback_report
                    WHERE user_id = %s
                    ORDER BY created_at DESC
                    LIMIT %s OFFSET %s
                """, (user_id, limit, offset))

                feedbacks = cursor.fetchall()

                cursor.execute("""
                    SELECT COUNT(*) as total
                    FROM issue_feedback_report
                    WHERE user_id = %s
                """, (user_id,))
                total = cursor.fetchone()['total']

                feedback_list = []
                for f in feedbacks:
                    feedback_list.append({
                        'id': f['id'],
                        'category': f['category'],
                        'description': f['description'],
                        'image_url': f['image_url'],
                        'status': f['status'],
                        'created_at': f['created_at'].isoformat() if f['created_at'] else None,
                        'updated_at': f['updated_at'].isoformat() if f['updated_at'] else None
                    })

                return jsonify({
                    'success': True,
                    'feedback': feedback_list,
                    'total': total,
                    'limit': limit,
                    'offset': offset
                }), 200

        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error getting feedback history: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/feedback/categories", methods=["GET"])
def get_feedback_categories():
    """Get list of available feedback categories"""
    return jsonify({
        'success': True,
        'categories': [
            {'id': 'issue', 'label': 'Issue / Problem'},
            {'id': 'support', 'label': 'Support Request'},
            {'id': 'scam', 'label': 'Report Scam'},
            {'id': 'feedback', 'label': 'General Feedback'},
            {'id': 'suggestion', 'label': 'Suggestion / Idea'},
            {'id': 'bug', 'label': 'Bug Report'},
            {'id': 'other', 'label': 'Other'}
        ]
    }), 200


@landing_bp.route("/feedback/stats", methods=["GET"])
def get_feedback_stats():
    """Get feedback statistics - requires authentication"""
    try:
        user_id, user_data = get_user_from_token()

        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Authentication required'
            }), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT category, COUNT(*) as count
                    FROM issue_feedback_report
                    GROUP BY category
                """)
                category_stats = cursor.fetchall()

                cursor.execute("""
                    SELECT status, COUNT(*) as count
                    FROM issue_feedback_report
                    GROUP BY status
                """)
                status_stats = cursor.fetchall()

                cursor.execute("SELECT COUNT(*) as total FROM issue_feedback_report")
                total = cursor.fetchone()['total']

                return jsonify({
                    'success': True,
                    'total': total,
                    'by_category': [{'category': s['category'], 'count': s['count']} for s in category_stats],
                    'by_status': [{'status': s['status'], 'count': s['count']} for s in status_stats]
                }), 200

        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error getting feedback stats: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/feedback/<int:feedback_id>", methods=["GET"])
def get_feedback_detail(feedback_id):
    """Get a specific feedback detail - requires authentication"""
    try:
        user_id, user_data = get_user_from_token()

        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Authentication required'
            }), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id, user_id, category, description, image_url, status, created_at, updated_at
                    FROM issue_feedback_report
                    WHERE id = %s AND user_id = %s
                """, (feedback_id, user_id))

                feedback = cursor.fetchone()

                if not feedback:
                    return jsonify({
                        'success': False,
                        'message': 'Feedback not found'
                    }), 404

                return jsonify({
                    'success': True,
                    'feedback': {
                        'id': feedback['id'],
                        'user_id': feedback['user_id'],
                        'category': feedback['category'],
                        'description': feedback['description'],
                        'image_url': feedback['image_url'],
                        'status': feedback['status'],
                        'created_at': feedback['created_at'].isoformat() if feedback['created_at'] else None,
                        'updated_at': feedback['updated_at'].isoformat() if feedback['updated_at'] else None
                    }
                }), 200

        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error getting feedback detail: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/feedback/<int:feedback_id>", methods=["PUT"])
def update_feedback_status(feedback_id):
    """Update feedback status - admin only (optional)"""
    try:
        user_id, user_data = get_user_from_token()

        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Authentication required'
            }), 401

        data = request.json or {}
        new_status = data.get('status')

        if not new_status:
            return jsonify({
                'success': False,
                'message': 'Status is required'
            }), 400

        valid_statuses = ['pending', 'reviewing', 'resolved', 'rejected']
        if new_status not in valid_statuses:
            return jsonify({
                'success': False,
                'message': f'Invalid status. Choose from: {", ".join(valid_statuses)}'
            }), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id FROM issue_feedback_report
                    WHERE id = %s AND user_id = %s
                """, (feedback_id, user_id))

                if not cursor.fetchone():
                    return jsonify({
                        'success': False,
                        'message': 'Feedback not found or you do not have permission'
                    }), 404

                cursor.execute("""
                    UPDATE issue_feedback_report
                    SET status = %s, updated_at = NOW()
                    WHERE id = %s
                """, (new_status, feedback_id))

                conn.commit()

                return jsonify({
                    'success': True,
                    'message': 'Feedback status updated successfully',
                    'status': new_status
                }), 200

        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error updating feedback status: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route("/feedback/<int:feedback_id>", methods=["DELETE"])
def delete_feedback(feedback_id):
    """Delete a feedback - requires authentication"""
    try:
        user_id, user_data = get_user_from_token()

        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Authentication required'
            }), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT image_url FROM issue_feedback_report
                    WHERE id = %s AND user_id = %s
                """, (feedback_id, user_id))

                feedback = cursor.fetchone()

                if not feedback:
                    return jsonify({
                        'success': False,
                        'message': 'Feedback not found'
                    }), 404

                if feedback['image_url']:
                    try:
                        storage.delete(feedback['image_url'])
                    except Exception as e:
                        print(f"Error deleting image: {e}")

                cursor.execute("""
                    DELETE FROM issue_feedback_report
                    WHERE id = %s AND user_id = %s
                """, (feedback_id, user_id))

                conn.commit()

                return jsonify({
                    'success': True,
                    'message': 'Feedback deleted successfully'
                }), 200

        finally:
            db.return_connection(conn)

    except Exception as e:
        print(f"Error deleting feedback: {e}")
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500


@landing_bp.route('/static/uploads/feedback_images/<path:filename>')
def serve_feedback_image(filename):
    """Serve uploaded feedback images"""
    try:
        return send_from_directory(FEEDBACK_IMAGES_FOLDER, filename)
    except Exception:
        return jsonify({'success': False, 'message': 'File not found'}), 404