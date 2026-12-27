"""Admin sign-in: email code, session check, login history."""

from flask import request, jsonify
import random
import string
from models.db import db
from services.jwt_service import generate_token
import services.email_service as email_service
from routes.admin_common import _require_admin, admin_bp


ADMIN_FULLNAME = "Enzeey Junior"

ADMIN_USERNAME = "enzeeyjr"

ADMIN_EMAIL = "enzeeyjr@gmail.com"

ADMIN_ID = 1

@admin_bp.route("/send-code", methods=["POST"])
def send_verification_code():
    try:
        code = ''.join(random.choices(string.digits, k=6))
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("UPDATE admin_verification_codes SET is_used = 1 WHERE email = %s AND is_used = 0", (ADMIN_EMAIL,))
                cursor.execute("INSERT INTO admin_verification_codes (email, code, expires_at) VALUES (%s, %s, NOW() + INTERVAL 10 MINUTE)", (ADMIN_EMAIL, code))
                conn.commit()
        finally:
            db.return_connection(conn)
        try:
            email_service.send_admin_verification_email(ADMIN_EMAIL, code)
        except Exception as e:
            print(f"Failed to send email: {e}")
        return jsonify({'success': True, 'message': 'Verification code sent'}), 200
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/verify", methods=["POST"])
def verify_admin_code():
    try:
        data = request.json
        code = data.get('code')
        if not code or len(code) != 6:
            return jsonify({'success': False, 'message': 'Invalid code format'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT id FROM admin_verification_codes
                    WHERE email = %s AND code = %s AND is_used = 0 AND expires_at > NOW()
                    ORDER BY created_at DESC LIMIT 1
                """, (ADMIN_EMAIL, code))
                v = cursor.fetchone()
                if not v:
                    return jsonify({'success': False, 'message': 'Invalid or expired code'}), 400
                cursor.execute("UPDATE admin_verification_codes SET is_used = 1 WHERE id = %s", (v['id'],))
                cursor.execute("INSERT INTO admin_logins (email, ip_address, user_agent) VALUES (%s, %s, %s)", (
                    ADMIN_EMAIL, request.headers.get('X-Forwarded-For', request.remote_addr),
                    request.headers.get('User-Agent', 'Unknown')))
                conn.commit()
                user_data = {'id': ADMIN_ID, 'email': ADMIN_EMAIL, 'fullname': ADMIN_FULLNAME,
                             'username': ADMIN_USERNAME, 'is_admin': True, 'is_verified': True}
                token = generate_token(user_data)
                return jsonify({'success': True, 'token': token, 'admin': {
                    'id': ADMIN_ID, 'fullname': ADMIN_FULLNAME,
                    'username': ADMIN_USERNAME, 'email': ADMIN_EMAIL}}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/verify-session", methods=["GET"])
def verify_admin_session():
    try:
        u = _require_admin()
        if not u:
            return jsonify({'success': False, 'message': 'Invalid session'}), 401
        return jsonify({'success': True, 'admin': {
            'id': u.get('id', ADMIN_ID), 'fullname': u.get('fullname', ADMIN_FULLNAME),
            'username': u.get('username', ADMIN_USERNAME), 'email': u.get('email', ADMIN_EMAIL)}}), 200
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@admin_bp.route("/login-history", methods=["GET"])
def get_login_history():
    try:
        if not _require_admin():
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT id, email, login_time, ip_address, user_agent FROM admin_logins WHERE email = %s ORDER BY login_time DESC LIMIT 50", (ADMIN_EMAIL,))
                logins = cursor.fetchall()
                return jsonify({'success': True, 'logins': [{
                    'id': l['id'], 'email': l['email'],
                    'login_time': l['login_time'].isoformat() if l['login_time'] else None,
                    'ip_address': l['ip_address'], 'user_agent': l['user_agent']} for l in logins]}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500
