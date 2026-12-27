"""Admin: appeals list and decisions."""

from flask import request, jsonify
from models.db import db
from routes.admin_common import DEFAULT_AVATAR, _log_ban_action, _notify_admin_action, _require_admin, admin_bp, get_full_image_url


def _appeal_table(source):
    return 'advertiser_appeals' if source == 'advertiser' else 'account_appeals'

@admin_bp.route("/appeals", methods=["GET"])
def get_appeals():
    """
    Returns BOTH user appeals (account_appeals) and advertiser appeals
    (advertiser_appeals) in one unified list. Each row carries a `source`
    field ('user' or 'advertiser') so the UI knows which reinstate/delete
    endpoint to hit and which entity details to open.
    """
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        status_filter = request.args.get('status', 'all')
        limit = request.args.get('limit', 100, type=int)

        where_user = ""
        params_user = []
        where_adv = ""
        params_adv = []
        if status_filter and status_filter != 'all':
            where_user = "WHERE a.status = %s"
            params_user.append(status_filter)
            where_adv = "WHERE a.status = %s"
            params_adv.append(status_filter)

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                # ---------- USER APPEALS ----------
                cursor.execute(f"""
                    SELECT a.id, 'user' AS source, a.user_id AS owner_id,
                           a.related_type, a.related_id, a.message, a.status,
                           a.created_at, a.updated_at,
                           u.fullname AS owner_fullname,
                           u.username AS owner_username,
                           u.profile_picture AS owner_pic,
                           u.is_banned, u.is_admin_deleted,
                           u.ban_reason, u.admin_delete_reason
                    FROM account_appeals a
                    LEFT JOIN users u ON u.id = a.user_id
                    {where_user}
                    ORDER BY a.created_at DESC
                    LIMIT %s
                """, tuple(params_user) + (limit,))
                user_rows = cursor.fetchall() or []

                # ---------- ADVERTISER APPEALS ----------
                adv_rows = []
                try:
                    cursor.execute(f"""
                        SELECT a.id, 'advertiser' AS source,
                               a.advertiser_id AS owner_id,
                               a.related_type, NULL AS related_id,
                               a.message, a.status,
                               a.created_at, a.updated_at,
                               adv.business_name AS owner_fullname,
                               adv.business_name AS owner_username,
                               NULL AS owner_pic,
                               adv.is_banned, adv.is_admin_deleted,
                               adv.ban_reason, adv.admin_delete_reason
                        FROM advertiser_appeals a
                        LEFT JOIN advertisers adv ON adv.id = a.advertiser_id
                        {where_adv}
                        ORDER BY a.created_at DESC
                        LIMIT %s
                    """, tuple(params_adv) + (limit,))
                    adv_rows = cursor.fetchall() or []
                except Exception as e:
                    print(f"[advertiser_appeals fetch skipped] {e}")

                all_rows = list(user_rows) + list(adv_rows)

                # Newest first
                def _ts(r):
                    return r.get('created_at') or 0
                all_rows.sort(key=_ts, reverse=True)

                appeals = []
                for r in all_rows[:limit]:
                    src = r.get('source') or 'user'
                    appeals.append({
                        'id': r['id'],
                        'source': src,
                        # Keys the frontend already uses
                        'user_id': r.get('owner_id'),
                        'user_fullname': r.get('owner_fullname'),
                        'user_username': r.get('owner_username'),
                        'user_profile_picture': get_full_image_url(r.get('owner_pic'), DEFAULT_AVATAR) if src == 'user' else None,
                        # Aliases — safer for future
                        'owner_id': r.get('owner_id'),
                        'owner_fullname': r.get('owner_fullname'),
                        'owner_username': r.get('owner_username'),
                        # Common
                        'related_type': r['related_type'],
                        'related_id': r.get('related_id'),
                        'message': r['message'],
                        'status': r['status'],
                        'created_at': r['created_at'].isoformat() if r.get('created_at') else None,
                        'updated_at': r['updated_at'].isoformat() if r.get('updated_at') else None,
                        'user_is_banned': bool(r.get('is_banned', 0)),
                        'user_is_deleted': bool(r.get('is_admin_deleted', 0)),
                        'ban_reason': r.get('ban_reason'),
                        'delete_reason': r.get('admin_delete_reason'),
                    })

                pending_count = sum(1 for a in appeals if a['status'] == 'pending')

                return jsonify({
                    'success': True,
                    'appeals': appeals,
                    'total': len(appeals),
                    'pending': pending_count,
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

def _appeal_set_status(cursor, appeal_id, source, new_status):
    table = _appeal_table(source)
    cursor.execute(
        f"UPDATE {table} SET status = %s, updated_at = NOW() WHERE id = %s",
        (new_status, appeal_id)
    )
    return cursor.rowcount > 0

@admin_bp.route("/appeals/<int:appeal_id>/resolve", methods=["POST"])
def appeal_resolve(appeal_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    source = (data.get('source') or 'user').lower()
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            ok = _appeal_set_status(cursor, appeal_id, source, 'resolved')
            conn.commit()
            return jsonify({'success': ok, 'message': 'Resolved' if ok else 'Not found'}), (200 if ok else 404)
    finally:
        db.return_connection(conn)

@admin_bp.route("/appeals/<int:appeal_id>/review", methods=["POST"])
def appeal_review(appeal_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    source = (data.get('source') or 'user').lower()
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            ok = _appeal_set_status(cursor, appeal_id, source, 'reviewed')
            conn.commit()
            return jsonify({'success': ok, 'message': 'Reviewed' if ok else 'Not found'}), (200 if ok else 404)
    finally:
        db.return_connection(conn)

@admin_bp.route("/appeals/<int:appeal_id>/reject", methods=["POST"])
def appeal_reject(appeal_id):
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    source = (data.get('source') or 'user').lower()
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            ok = _appeal_set_status(cursor, appeal_id, source, 'rejected')
            conn.commit()
            return jsonify({'success': ok, 'message': 'Rejected' if ok else 'Not found'}), (200 if ok else 404)
    finally:
        db.return_connection(conn)

@admin_bp.route("/appeals/<int:appeal_id>/delete", methods=["POST"])
def appeal_delete(appeal_id):
    """
    Permanently delete an appeal row from either table.
    `source` in the JSON body decides which table.
    """
    if not _require_admin():
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.get_json(silent=True) or {}
    source = (data.get('source') or 'user').lower()
    table = _appeal_table(source)

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(f"DELETE FROM {table} WHERE id = %s", (appeal_id,))
            conn.commit()
            if cursor.rowcount > 0:
                return jsonify({'success': True, 'message': 'Appeal deleted'}), 200
            return jsonify({'success': False, 'message': 'Appeal not found'}), 404
    finally:
        db.return_connection(conn)

@admin_bp.route("/appeals/<int:appeal_id>/reinstate", methods=["POST"])
def appeal_reinstate(appeal_id):
    """
    Reinstate the target entity and mark the appeal resolved.
    Branches on `source` — user vs advertiser.
    """
    admin = _require_admin()
    if not admin:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401

    data = request.get_json(silent=True) or {}
    source = (data.get('source') or 'user').lower()
    reason = (data.get('reason') or '').strip() or 'Appeal approved'

    table = _appeal_table(source)

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            # ---------- fetch appeal ----------
            if source == 'advertiser':
                cursor.execute(
                    f"SELECT id, advertiser_id AS owner_id, related_type, "
                    f"NULL AS related_id, status FROM {table} WHERE id = %s",
                    (appeal_id,)
                )
            else:
                cursor.execute(
                    f"SELECT id, user_id AS owner_id, related_type, "
                    f"related_id, status FROM {table} WHERE id = %s",
                    (appeal_id,)
                )
            a = cursor.fetchone()
            if not a:
                return jsonify({'success': False, 'message': 'Appeal not found'}), 404

            owner_id = a['owner_id']
            rtype = a['related_type']

            # ---------- apply reinstate ----------
            if source == 'advertiser':
                if rtype in ('ban', 'delete'):
                    cursor.execute("""
                        UPDATE advertisers
                        SET is_banned = 0,
                            is_admin_deleted = 0,
                            ban_expires_at = NULL,
                            admin_deleted_at = NULL
                        WHERE id = %s
                    """, (owner_id,))
                    try:
                        cursor.execute("""
                            INSERT INTO advertiser_bans
                                (advertiser_id, action, reason, issued_by)
                            VALUES (%s, 'restore', %s, %s)
                        """, (owner_id, reason, admin.get('id')))
                    except Exception:
                        pass
            else:
                if rtype in ('ban', 'delete'):
                    cursor.execute("""
                        UPDATE users
                        SET is_banned = 0,
                            is_admin_deleted = 0,
                            ban_expires_at = NULL,
                            admin_deleted_at = NULL
                        WHERE id = %s
                    """, (owner_id,))
                    try:
                        _log_ban_action(cursor, owner_id, 'restore', reason, issued_by=admin.get('id'))
                    except Exception:
                        pass
                    try:
                        _notify_admin_action(
                            cursor, owner_id, 'account_restored',
                            reason=reason,
                            message="Your appeal was approved. Your account has been reinstated."
                        )
                    except Exception:
                        pass
                elif rtype == 'story_delete' and a.get('related_id'):
                    cursor.execute("""
                        UPDATE updates
                        SET is_admin_deleted = 0,
                            admin_deleted_at = NULL,
                            admin_delete_reason = NULL
                        WHERE id = %s
                    """, (a['related_id'],))
                    try:
                        _notify_admin_action(
                            cursor, owner_id, 'story_restored',
                            target_id=a['related_id'],
                            message="Your appeal was approved. Your story has been restored."
                        )
                    except Exception:
                        pass

            # ---------- mark resolved ----------
            cursor.execute(
                f"UPDATE {table} SET status = 'resolved', updated_at = NOW() WHERE id = %s",
                (appeal_id,)
            )
            conn.commit()
            return jsonify({'success': True, 'message': 'Reinstated and resolved'}), 200
    except Exception as e:
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500
    finally:
        db.return_connection(conn)
