"""Ads shown between updates: delivery, impressions, watch events, hide, report."""

from flask import request, jsonify
from models.db import db
from services.ad_selector import record_delivery
from services.ad_interest_service import record_signal
from routes.update_common import _utc_iso, get_user_id_from_request, update_bp


@update_bp.route("/ad/delivered", methods=["POST"])
def ad_delivered():
    """One row in ad_deliveries per ad placement actually shown on screen.
    This is what the selector's frequency window counts."""
    user_id = get_user_id_from_request()
    if not user_id:
        return jsonify({'success': False, 'message': 'Unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    try:
        ad_id = int(data.get('ad_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'message': 'ad_id required'}), 400

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            record_delivery(cursor, ad_id, user_id)
        conn.commit()
        return jsonify({'success': True}), 200
    except Exception as e:
        print(f"ad_delivered error: {e}")
        return jsonify({'success': False, 'message': 'Failed'}), 500
    finally:
        db.return_connection(conn)

@update_bp.route("/ad/impression", methods=["POST"])
def record_ad_impression():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        ad_id = data.get('ad_id')
        event_id = (data.get('event_id') or '')[:64] or None
        placement = (data.get('placement') or 'feed')[:32]
        feed_position = data.get('feed_position')
        if not ad_id:
            return jsonify({'success': False, 'message': 'ad_id required'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO ad_impressions
                        (ad_id, user_id, session_id, feed_position, placement)
                    VALUES (%s, %s, %s, %s, %s)
                """, (ad_id, user_id, event_id, feed_position, placement))
                conn.commit()
        finally:
            db.return_connection(conn)
        return jsonify({'success': True}), 200
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/ad/watch-event", methods=["POST"])
def record_ad_watch_event():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        ad_id = data.get('ad_id')
        event_type = data.get('event_type')
        watch_pct = data.get('watch_pct')
        valid = {'video_started', 'video_25', 'video_50', 'video_75',
                 'video_completed', 'skip'}
        if event_type not in valid:
            return jsonify({'success': False, 'message': 'Invalid event'}), 400
        if watch_pct is not None:
            try:
                watch_pct = int(watch_pct)
            except (TypeError, ValueError):
                watch_pct = None
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    INSERT INTO ad_watch_events (ad_id, user_id, event_type, watch_pct)
                    VALUES (%s, %s, %s, %s)
                """, (ad_id, user_id, event_type, watch_pct))
                conn.commit()
        finally:
            db.return_connection(conn)
        try:
            record_signal(user_id, ad_id, event_type)
        except Exception:
            pass
        return jsonify({'success': True}), 200
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/ad/hide", methods=["POST"])
def hide_ad():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        ad_id = data.get('ad_id')
        if not ad_id:
            return jsonify({'success': False, 'message': 'ad_id is required'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS hidden_ads (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        user_id INT NOT NULL, ad_id INT NOT NULL,
                        hidden_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        INDEX idx_user_ad (user_id, ad_id),
                        UNIQUE KEY unique_user_ad (user_id, ad_id)
                    )
                """)
                conn.commit()
                cursor.execute("SELECT id FROM hidden_ads WHERE user_id = %s AND ad_id = %s",
                               (user_id, ad_id))
                if cursor.fetchone():
                    return jsonify({'success': True, 'message': 'Ad already hidden',
                                    'already_hidden': True}), 200
                cursor.execute("INSERT INTO hidden_ads (user_id, ad_id) VALUES (%s, %s)",
                               (user_id, ad_id))
                conn.commit()
            try:
                record_signal(user_id, ad_id, "hide")
            except Exception as _e:
                print(f"interest hide signal failed: {_e}")
            return jsonify({'success': True, 'message': 'Ad hidden successfully'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/ad/hidden", methods=["GET"])
def get_hidden_ads():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT ad_id, hidden_at FROM hidden_ads WHERE user_id = %s",
                               (user_id,))
                hidden_ads = cursor.fetchall()
                return jsonify({
                    'success': True,
                    'hidden_ads': [{
                        'ad_id': ad['ad_id'],
                        'hidden_at': _utc_iso(ad['hidden_at'])
                    } for ad in hidden_ads]
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/ad/report", methods=["POST"])
def report_ad():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        ad_id = data.get('ad_id')
        reason = data.get('reason')
        description = (data.get('description') or '').strip()
        if not ad_id or not reason:
            return jsonify({'success': False, 'message': 'ad_id and reason are required'}), 400
        valid_reasons = ['spam', 'scam', 'fraud', 'porn', 'harassment', 'other']
        if reason not in valid_reasons:
            return jsonify({'success': False, 'message': 'Invalid reason'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS ad_reports (
                        id INT PRIMARY KEY AUTO_INCREMENT,
                        user_id INT NOT NULL, ad_id INT NOT NULL,
                        reason VARCHAR(50) NOT NULL, description TEXT,
                        ip_address VARCHAR(45), user_agent TEXT,
                        status ENUM('pending','reviewed','resolved','rejected') DEFAULT 'pending',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
                    )
                """)
                conn.commit()
                ip_address = request.headers.get('X-Forwarded-For', request.remote_addr)
                if ip_address and ',' in ip_address:
                    ip_address = ip_address.split(',')[0].strip()
                user_agent = request.headers.get('User-Agent', 'Unknown')
                cursor.execute("""
                    SELECT id FROM ad_reports
                    WHERE user_id = %s AND ad_id = %s AND status = 'pending'
                """, (user_id, ad_id))
                if cursor.fetchone():
                    return jsonify({'success': False, 'message': 'Already reported'}), 400
                cursor.execute("""
                    INSERT INTO ad_reports (user_id, ad_id, reason, description,
                                            ip_address, user_agent, status)
                    VALUES (%s, %s, %s, %s, %s, %s, 'pending')
                """, (user_id, ad_id, reason, description, ip_address, user_agent))
                conn.commit()
                return jsonify({'success': True, 'message': 'Ad reported successfully'}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500
