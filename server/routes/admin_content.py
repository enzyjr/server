"""Admin: delete/restore updates and sounds, suspend/restore ads."""

from flask import request, jsonify
from datetime import datetime, timedelta
from models.db import db
from routes.admin_common import _notify_admin_action, _require_admin, admin_bp


def _log_ad_action(cursor, ad_id, advertiser_id, action, reason=None,
                   duration_hours=None, expires_at=None, issued_by=None):
    cursor.execute("""
        INSERT INTO ad_admin_actions
            (ad_id, advertiser_id, action, reason, duration_hours, expires_at, issued_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
    """, (ad_id, advertiser_id, action, reason, duration_hours, expires_at, issued_by))

@admin_bp.route("/updates/<int:update_id>", methods=["DELETE"])
@admin_bp.route("/stories/<int:update_id>", methods=["DELETE"])   # old URL, kept for existing apps
def delete_update(update_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or 'Violation of community guidelines'

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT id, user_id, image_url, description
                FROM updates WHERE id = %s
            """, (update_id,))
            update = cursor.fetchone()
            if not update:
                return jsonify({'success': False, 'message': 'Story not found'}), 404

            cursor.execute("""
                UPDATE updates
                SET is_admin_deleted = 1,
                    admin_deleted_at = NOW(),
                    admin_delete_reason = %s
                WHERE id = %s
            """, (reason, update_id))

            msg = f"Your story was removed by moderation. Reason: {reason}"
            _notify_admin_action(
                cursor, update['user_id'], 'story_deleted',
                target_id=update_id, reason=reason,
                message=msg, image_url=update.get('image_url')
            )

            conn.commit()
            return jsonify({'success': True, 'message': 'Story deleted'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/updates/<int:update_id>/restore", methods=["POST"])
@admin_bp.route("/stories/<int:update_id>/restore", methods=["POST"])   # old URL, kept for existing apps
def restore_update(update_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT user_id, image_url
                FROM updates WHERE id = %s
            """, (update_id,))
            row = cursor.fetchone()
            if not row:
                return jsonify({'success': False, 'message': 'Story not found'}), 404

            cursor.execute("""
                UPDATE updates
                SET is_admin_deleted = 0,
                    admin_deleted_at = NULL,
                    admin_delete_reason = NULL
                WHERE id = %s
            """, (update_id,))

            # Update restore → notify with the update image so the card
            # matches the "story_deleted" card visually.
            _notify_admin_action(
                cursor, row['user_id'], 'story_restored',
                target_id=update_id,
                message="Your story has been restored.",
                image_url=row.get('image_url')
            )
            conn.commit()
            return jsonify({'success': True, 'message': 'Story restored'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/sounds/<int:sound_id>", methods=["DELETE"])
def delete_sound(sound_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE update_sounds SET is_admin_deleted = TRUE, admin_deleted_at = NOW() WHERE id = %s", (sound_id,))
            conn.commit()
            return jsonify({'success': True, 'message': 'Sound deleted'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/sounds/<int:sound_id>/restore", methods=["POST"])
def restore_sound(sound_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE update_sounds SET is_admin_deleted = FALSE, admin_deleted_at = NULL WHERE id = %s", (sound_id,))
            conn.commit()
            return jsonify({'success': True, 'message': 'Sound restored'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/ads/<int:ad_id>", methods=["DELETE"])
def delete_ad(ad_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or 'Violation of ad policies'

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, advertiser_id, business_name, image_url FROM ads WHERE id = %s",
                (ad_id,)
            )
            ad = cursor.fetchone()
            if not ad:
                return jsonify({'success': False, 'message': 'Ad not found'}), 404

            cursor.execute("""
                UPDATE ads
                SET is_admin_deleted = 1,
                    admin_deleted_at = NOW(),
                    admin_delete_reason = %s
                WHERE id = %s
            """, (reason, ad_id))

            _log_ad_action(cursor, ad_id, ad['advertiser_id'], 'delete', reason,
                           issued_by=admin.get('id'))
            conn.commit()
            return jsonify({'success': True, 'message': 'Ad deleted'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/ads/<int:ad_id>/restore", methods=["POST"])
def restore_ad(ad_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT advertiser_id, business_name FROM ads WHERE id = %s", (ad_id,))
            ad = cursor.fetchone()
            if not ad:
                return jsonify({'success': False, 'message': 'Ad not found'}), 404

            cursor.execute("""
                UPDATE ads
                SET is_admin_deleted = 0,
                    admin_deleted_at = NULL,
                    admin_delete_reason = NULL
                WHERE id = %s
            """, (ad_id,))
            _log_ad_action(cursor, ad_id, ad['advertiser_id'], 'restore',
                           issued_by=admin.get('id'))
            conn.commit()
            return jsonify({'success': True, 'message': 'Ad restored'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/ads/<int:ad_id>/suspend", methods=["POST"])
def suspend_ad(ad_id):
    """
    Moderation suspend — hides the ad from serving until expiry or unsuspend.
    Does NOT change `status` (run toggle).
    """
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or 'Ad policy violation'
    duration_hours = data.get('duration_hours')
    duration_hours = int(duration_hours) if duration_hours else None

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, advertiser_id, business_name, image_url FROM ads WHERE id = %s",
                (ad_id,)
            )
            ad = cursor.fetchone()
            if not ad:
                return jsonify({'success': False, 'message': 'Ad not found'}), 404

            expires_at = None
            if duration_hours:
                expires_at = datetime.now() + timedelta(hours=duration_hours)

            cursor.execute("""
                UPDATE ads
                SET is_suspended = 1,
                    suspend_reason = %s,
                    suspended_at = NOW(),
                    suspend_expires_at = %s
                WHERE id = %s
            """, (reason, expires_at, ad_id))

            _log_ad_action(cursor, ad_id, ad['advertiser_id'], 'suspend', reason,
                           duration_hours, expires_at, admin.get('id'))

            conn.commit()
            return jsonify({
                'success': True,
                'message': 'Ad suspended',
                'expires_at': expires_at.isoformat() if expires_at else None
            }), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/ads/<int:ad_id>/unsuspend", methods=["POST"])
def unsuspend_ad(ad_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT advertiser_id FROM ads WHERE id = %s", (ad_id,))
            ad = cursor.fetchone()
            if not ad:
                return jsonify({'success': False, 'message': 'Ad not found'}), 404

            cursor.execute("""
                UPDATE ads
                SET is_suspended = 0,
                    suspend_reason = NULL,
                    suspend_expires_at = NULL
                WHERE id = %s
            """, (ad_id,))
            _log_ad_action(cursor, ad_id, ad['advertiser_id'], 'activate',
                           issued_by=admin.get('id'))
            conn.commit()
            return jsonify({'success': True, 'message': 'Ad unsuspended'}), 200
    finally:
        db.return_connection(conn)
