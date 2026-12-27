from flask import request, jsonify
from services.auth_service import (
    create_user,
    authenticate_user,
    verify_code,
    send_reset_code,
    confirm_reset,
    get_profile_data,
    update_profile_data,
    upload_profile_picture_service,
    get_likes_stats_service,
    get_likes_recent_service,
    get_country_top_users_service,
    follow_user_service,
    unfollow_user_service,
    get_followers_service,
    check_following_service,
    resend_verification_code,
    get_countries_service,
    get_user_by_id_service,
    get_user_likes_stats_service,
    verify_two_factor_code,
    check_username_availability,
    send_two_factor_code,
)
from services.jwt_service import verify_token
from models.db import db


# =========================
# HELPERS
# =========================

def _auth_user_id():
    """
    Extract the authenticated user's ID from the Authorization header.
    Returns (user_id, error_response). If user_id is None, error_response
    is a ready-to-return Flask response tuple.
    """
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None, (jsonify({'success': False, 'message': 'Unauthorized'}), 401)

    token = auth_header.split(' ', 1)[1].strip()
    user_data = verify_token(token)
    if not user_data:
        return None, (jsonify({'success': False, 'message': 'Invalid token'}), 401)

    uid = user_data.get('id')
    if not uid:
        return None, (jsonify({'success': False, 'message': 'Invalid token'}), 401)

    return uid, None


# =========================
# AUTHENTICATION
# =========================

def signup():
    try:
        data = request.get_json(silent=True) or {}
        result = create_user(data)
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def login():
    try:
        data = request.get_json(silent=True) or {}
        result = authenticate_user(data)
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def verify_email():
    try:
        data = request.get_json(silent=True) or {}
        result = verify_code(data)
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def reset_password():
    try:
        data = request.get_json(silent=True) or {}
        result = send_reset_code(data)
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def confirm_reset_password():
    try:
        data = request.get_json(silent=True) or {}
        result = confirm_reset(data)
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


def verify_two_factor():
    try:
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()
        code = (data.get("code") or "").strip()

        if not email or not code:
            return jsonify({"success": False, "message": "Email and code required"}), 400

        result = verify_two_factor_code(email, code)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


def resend_two_factor():
    """
    Resend a 2FA code during login.
    Body: { "email": "<email>" }
    Does NOT reveal whether the email exists.
    """
    try:
        data = request.get_json(silent=True) or {}
        email = (data.get("email") or "").strip().lower()

        # Basic format check — same generic response on failure
        import re
        if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
            return jsonify({"success": False, "message": "Invalid email"}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT id FROM users WHERE email=%s", (email,))
                user = cursor.fetchone()

                if not user:
                    # Do not leak account existence
                    return jsonify({
                        "success": True,
                        "message": "If that email exists, a new code has been sent."
                    }), 200

                cursor.execute(
                    "SELECT two_factor FROM user_settings WHERE user_id=%s",
                    (user["id"],)
                )
                settings = cursor.fetchone()
                if not settings or not settings.get("two_factor"):
                    return jsonify({
                        "success": False,
                        "message": "Two-factor authentication is not enabled for this account."
                    }), 400
        finally:
            db.return_connection(conn)

        result = send_two_factor_code(user["id"], email)
        return jsonify(result), (200 if result.get("success") else 500)

    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


def check_username():
    try:
        username = (request.args.get("username") or "").strip()
        result = check_username_availability(username)
        return jsonify(result)
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500


# =========================
# ACCOUNT
# =========================

def get_account():
    uid, err = _auth_user_id()
    if err:
        return err
    return jsonify(get_profile_data(uid))


def update_account():
    uid, err = _auth_user_id()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    return jsonify(update_profile_data(uid, data))


def resend_verification():
    try:
        data = request.get_json(silent=True) or {}
        result = resend_verification_code(data)
        return jsonify(result)
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


# =========================
# PROFILE
# =========================

def get_profile():
    uid, err = _auth_user_id()
    if err:
        return err
    return jsonify(get_profile_data(uid))


def update_profile():
    uid, err = _auth_user_id()
    if err:
        return err
    data = request.get_json(silent=True) or {}
    return jsonify(update_profile_data(uid, data))


def upload_profile_picture():
    uid, err = _auth_user_id()
    if err:
        return err

    if 'profile_picture' not in request.files:
        return jsonify({'success': False, 'message': 'No file provided'}), 400

    file = request.files['profile_picture']
    result = upload_profile_picture_service(uid, file)
    return jsonify(result)


# =========================
# USER (Profile Preview)
# =========================



def get_user_likes_stats(user_id):
    _, err = _auth_user_id()
    if err:
        return err
    return jsonify(get_user_likes_stats_service(user_id))


# =========================
# LIKES
# =========================



# =========================
# FOLLOW
# =========================


