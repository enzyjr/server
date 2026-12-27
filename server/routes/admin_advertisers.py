"""Admin: ban, delete, restore and verify advertisers."""

from flask import request, jsonify
from datetime import datetime, timedelta
from models.db import db
from routes.admin_common import _require_admin, admin_bp


def _log_advertiser_action(cursor, advertiser_id, action, reason=None,
                           duration_hours=None, expires_at=None, issued_by=None):
    cursor.execute("""
        INSERT INTO advertiser_bans
            (advertiser_id, action, reason, duration_hours, expires_at, issued_by)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (advertiser_id, action, reason, duration_hours, expires_at, issued_by))

@admin_bp.route("/advertisers/<int:adv_id>/ban", methods=["POST"])
def ban_advertiser(adv_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or 'Violation of advertiser policies'
    duration_hours = data.get('duration_hours')
    duration_hours = int(duration_hours) if duration_hours else None

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT business_name FROM advertisers WHERE id = %s", (adv_id,))
            adv = cursor.fetchone()
            if not adv:
                return jsonify({'success': False, 'message': 'Advertiser not found'}), 404

            expires_at = None
            if duration_hours:
                expires_at = datetime.now() + timedelta(hours=duration_hours)

            cursor.execute("""
                UPDATE advertisers
                SET is_banned = 1,
                    ban_reason = %s,
                    banned_at = NOW(),
                    ban_expires_at = %s,
                    ban_issued_by = %s
                WHERE id = %s
            """, (reason, expires_at, admin.get('id'), adv_id))

            action = 'suspend' if duration_hours else 'ban'
            _log_advertiser_action(cursor, adv_id, action, reason,
                                   duration_hours, expires_at, admin.get('id'))

            conn.commit()
            label = 'suspended' if duration_hours else 'banned'
            return jsonify({
                'success': True,
                'message': f'Advertiser {label}',
                'expires_at': expires_at.isoformat() if expires_at else None
            }), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/advertisers/<int:adv_id>/unban", methods=["POST"])
def unban_advertiser(adv_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or None

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE advertisers
                SET is_banned = 0, ban_expires_at = NULL
                WHERE id = %s
            """, (adv_id,))
            _log_advertiser_action(cursor, adv_id, 'unban', reason,
                                   issued_by=admin.get('id'))
            conn.commit()
            return jsonify({'success': True, 'message': 'Advertiser unbanned'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/advertisers/<int:adv_id>", methods=["DELETE"])
def delete_advertiser(adv_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.json or {}
    reason = (data.get('reason') or '').strip() or 'Advertiser account removed'

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT business_name FROM advertisers WHERE id = %s", (adv_id,))
            adv = cursor.fetchone()
            if not adv:
                return jsonify({'success': False, 'message': 'Advertiser not found'}), 404

            cursor.execute("""
                UPDATE advertisers
                SET is_admin_deleted = 1,
                    admin_deleted_at = NOW(),
                    admin_delete_reason = %s
                WHERE id = %s
            """, (reason, adv_id))

            try:
                cursor.execute("""
                    UPDATE ads SET is_admin_deleted = 1,
                                   admin_deleted_at = NOW(),
                                   admin_delete_reason = %s
                    WHERE advertiser_id = %s AND is_admin_deleted = 0
                """, (reason, adv_id))
            except Exception:
                pass

            _log_advertiser_action(cursor, adv_id, 'delete', reason,
                                   issued_by=admin.get('id'))
            conn.commit()
            return jsonify({'success': True, 'message': 'Advertiser deleted'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/advertisers/<int:adv_id>/restore", methods=["POST"])
def restore_advertiser(adv_id):
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                UPDATE advertisers
                SET is_admin_deleted = 0,
                    admin_deleted_at = NULL,
                    admin_delete_reason = NULL
                WHERE id = %s
            """, (adv_id,))
            try:
                cursor.execute("""
                    UPDATE ads
                    SET is_admin_deleted = 0,
                        admin_deleted_at = NULL,
                        admin_delete_reason = NULL
                    WHERE advertiser_id = %s
                """, (adv_id,))
            except Exception:
                pass
            _log_advertiser_action(cursor, adv_id, 'restore',
                                   issued_by=admin.get('id'))
            conn.commit()
            return jsonify({'success': True, 'message': 'Advertiser restored'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/advertisers/<int:adv_id>/verify", methods=["POST"])
def verify_advertiser(adv_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE advertisers SET is_verified = 1 WHERE id = %s", (adv_id,))
            conn.commit()
            return jsonify({'success': True, 'message': 'Advertiser verified'}), 200
    finally:
        db.return_connection(conn)

@admin_bp.route("/advertisers/<int:adv_id>/unverify", methods=["POST"])
def unverify_advertiser(adv_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("UPDATE advertisers SET is_verified = 0 WHERE id = %s", (adv_id,))
            conn.commit()
            return jsonify({'success': True, 'message': 'Advertiser unverified'}), 200
    finally:
        db.return_connection(conn)
