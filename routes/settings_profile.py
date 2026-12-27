"""Settings: profile, gender, email change, password."""

from flask import request, jsonify
import re
import bcrypt
import random
from models.db import db
from routes.settings_common import fresh_connection, get_user_id_from_request, send_email, settings_bp


# Allowed values for users.gender
GENDER_OPTIONS = ["male", "female", "other"]

def send_email_verification_code(to_email, code):
    """Send email verification code to user"""
    subject = "Verify Your Email Change"

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head>
        <meta charset="UTF-8">
        <style>
            body {{
                font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
                background-color: #f5f5f5;
                margin: 0;
                padding: 0;
            }}
            .container {{
                max-width: 500px;
                margin: 40px auto;
                background: white;
                border-radius: 16px;
                padding: 40px 30px;
                box-shadow: 0 4px 20px rgba(0,0,0,0.08);
            }}
            .header {{
                text-align: center;
                margin-bottom: 30px;
            }}
            .header h1 {{
                color: #1a1a2e;
                font-size: 24px;
                font-weight: 700;
                margin: 0;
            }}
            .code-box {{
                background: #f0f0ff;
                border-radius: 12px;
                padding: 20px;
                text-align: center;
                margin: 20px 0;
                border: 2px dashed #6c4cff;
            }}
            .code {{
                font-size: 36px;
                font-weight: 800;
                color: #6c4cff;
                letter-spacing: 8px;
                font-family: 'Courier New', monospace;
            }}
            .footer {{
                text-align: center;
                color: #888;
                font-size: 13px;
                margin-top: 30px;
                border-top: 1px solid #eee;
                padding-top: 20px;
            }}
            .note {{
                color: #666;
                font-size: 14px;
                line-height: 1.6;
                margin: 16px 0;
            }}
        </style>
    </head>
    <body>
        <div class="container">
            <div class="header">
                <h1>📧 Verify Email Change</h1>
            </div>
            <p style="font-size: 16px; color: #333; margin-bottom: 8px;">
                You requested to change your email address. Use the verification code below:
            </p>
            <div class="code-box">
                <div class="code">{code}</div>
            </div>
            <p class="note">
                This code will expire in <strong>10 minutes</strong>.
                If you didn't request this, please ignore this email.
            </p>
            <div class="footer">
                <p>ButterMe - Secure Email Verification</p>
            </div>
        </div>
    </body>
    </html>
    """

    text_content = f"""
    Verify Your Email Change

    You requested to change your email address.
    Your verification code is: {code}

    This code will expire in 10 minutes.
    If you didn't request this, please ignore this email.

    ButterMe - Secure Email Verification
    """

    return send_email(to_email, subject, html_content, text_content)

@settings_bp.route("/profile", methods=["GET"])
def get_profile():
    try:
        user_id = get_user_id_from_request()

        if not user_id:
            return jsonify({
                'success': False,
                'message': 'Unauthorized'
            }), 401

        conn = fresh_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, fullname, username, email, profile_picture, country, bio,
                       gender, date_of_birth, created_at
                FROM users
                WHERE id = %s
                """,
                (user_id,)
            )
            user = cursor.fetchone()

            if not user:
                return jsonify({
                    'success': False,
                    'message': 'User not found'
                }), 404

            # is_private / two_factor / notifications live in user_settings,
            # not in users
            cursor.execute(
                "SELECT is_private, two_factor, notifications FROM user_settings WHERE user_id = %s",
                (user_id,)
            )
            prefs = cursor.fetchone() or {}

            # Count followers
            cursor.execute(
                "SELECT COUNT(*) as count FROM followers WHERE following_id = %s",
                (user_id,)
            )
            followers_result = cursor.fetchone()
            follower_count = followers_result['count'] if followers_result else 0

            # Count following
            cursor.execute(
                "SELECT COUNT(*) as count FROM followers WHERE follower_id = %s",
                (user_id,)
            )
            following_result = cursor.fetchone()
            following_count = following_result['count'] if following_result else 0

            # Get user's ranking position
            cursor.execute(
                "SELECT position FROM user_rankings WHERE user_id = %s",
                (user_id,)
            )
            rank_result = cursor.fetchone()
            position = rank_result['position'] if rank_result else None

            response = jsonify({
                'success': True,
                'id': user['id'],
                'fullname': user['fullname'],
                'username': user['username'],
                'email': user['email'],
                'profile_picture': user.get('profile_picture'),
                'country': user.get('country'),
                'bio': user.get('bio'),
                'is_private': bool(prefs.get('is_private', 0)),
                'two_factor': bool(prefs.get('two_factor', 0)),
                'notifications': bool(prefs.get('notifications', 0)),
                'follower_count': follower_count,
                'following_count': following_count,
                'position': position,
                'created_at': user['created_at'].isoformat() if user.get('created_at') else None
            })
            response.headers['Cache-Control'] = 'no-store'
            return response, 200

    except Exception as e:
        print("Error in get_profile:", str(e))
        return jsonify({
            'success': False,
            'message': str(e)
        }), 500

@settings_bp.route("/settings/account-info", methods=["GET"])
def get_account_info():
    """Always reads these values straight from the users table."""
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = fresh_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT email, date_of_birth, country, gender FROM users WHERE id = %s",
                (user_id,)
            )
            user = cursor.fetchone()

        if not user:
            return jsonify({'success': False, 'message': 'User not found'}), 404

        dob = user.get('date_of_birth')
        if dob is not None and hasattr(dob, 'isoformat'):
            dob = dob.isoformat()

        response = jsonify({
            'success': True,
            'email': user['email'],
            'date_of_birth': dob,
            'country': user.get('country') or '',
            'gender': user.get('gender'),
            'gender_options': GENDER_OPTIONS
        })
        response.headers['Cache-Control'] = 'no-store'
        return response, 200

    except Exception as e:
        print("Error in get_account_info:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/gender", methods=["PUT"])
def update_gender():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        gender = str(data.get('gender', '')).strip().lower()

        if gender not in GENDER_OPTIONS:
            return jsonify({'success': False, 'message': 'Invalid gender option'}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("UPDATE users SET gender = %s WHERE id = %s", (gender, user_id))
            conn.commit()

        return jsonify({'success': True, 'message': 'Gender updated', 'gender': gender}), 200

    except Exception as e:
        print("Error in update_gender:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/email/verify", methods=["POST"])
def verify_new_email():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        new_email = (data.get('new_email') or '').strip()

        if not new_email:
            return jsonify({'success': False, 'message': 'New email is required'}), 400

        if not re.match(r'^[^\s@]+@[^\s@]+\.[^\s@]+$', new_email):
            return jsonify({'success': False, 'message': 'Invalid email format'}), 400

        conn = fresh_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT email FROM users WHERE id = %s",
                (user_id,)
            )
            user = cursor.fetchone()
            current_email = user['email'] if user else None

            if current_email and current_email.lower() == new_email.lower():
                return jsonify({'success': False, 'message': 'New email is the same as current email'}), 400

            cursor.execute(
                "SELECT id FROM users WHERE email = %s AND id != %s",
                (new_email, user_id)
            )
            if cursor.fetchone():
                return jsonify({'success': False, 'message': 'Email already in use'}), 400

            code = ''.join(random.choices('0123456789', k=6))

            cursor.execute(
                "DELETE FROM verification_codes WHERE email = %s",
                (new_email,)
            )

            cursor.execute(
                """
                INSERT INTO verification_codes (email, code, expires_at)
                VALUES (%s, %s, DATE_ADD(NOW(), INTERVAL 10 MINUTE))
                """,
                (new_email, code)
            )

            cursor.execute(
                """
                INSERT INTO email_change_requests (user_id, new_email, code, created_at)
                VALUES (%s, %s, %s, NOW())
                ON DUPLICATE KEY UPDATE
                    new_email = VALUES(new_email),
                    code = VALUES(code),
                    created_at = NOW()
                """,
                (user_id, new_email, code)
            )

            conn.commit()

            email_sent = send_email_verification_code(new_email, code)

            if email_sent:
                return jsonify({
                    'success': True,
                    'message': 'Verification code sent to your new email'
                }), 200
            else:
                return jsonify({
                    'success': False,
                    'message': 'Failed to send verification email. Please try again.'
                }), 500

    except Exception as e:
        print("Error in verify_new_email:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/email/confirm", methods=["POST"])
def confirm_email_change():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        new_email = (data.get('new_email') or '').strip()
        code = data.get('code')

        if not new_email or not code:
            return jsonify({'success': False, 'message': 'New email and code are required'}), 400

        conn = fresh_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT * FROM email_change_requests
                WHERE user_id = %s AND new_email = %s AND code = %s
                AND created_at > DATE_SUB(NOW(), INTERVAL 10 MINUTE)
                """,
                (user_id, new_email, code)
            )
            request_record = cursor.fetchone()

            if not request_record:
                return jsonify({'success': False, 'message': 'Invalid or expired verification code'}), 400

            cursor.execute(
                "SELECT id FROM users WHERE email = %s AND id != %s",
                (new_email, user_id)
            )
            if cursor.fetchone():
                return jsonify({'success': False, 'message': 'Email already in use'}), 400

            cursor.execute(
                "UPDATE users SET email = %s WHERE id = %s",
                (new_email, user_id)
            )

            # Keep the mirrored copy in user_settings in sync
            try:
                cursor.execute(
                    "UPDATE user_settings SET email = %s WHERE user_id = %s",
                    (new_email, user_id)
                )
            except Exception as e:
                print(f"Note: could not sync user_settings.email - {e}")

            cursor.execute(
                "DELETE FROM email_change_requests WHERE user_id = %s",
                (user_id,)
            )

            conn.commit()

            return jsonify({
                'success': True,
                'message': 'Email updated successfully',
                'email': new_email
            }), 200

    except Exception as e:
        print("Error in confirm_email_change:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500

@settings_bp.route("/settings/password", methods=["PUT"])
def change_password():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        current_password = data.get('current_password')
        new_password = data.get('new_password')

        if not current_password or not new_password:
            return jsonify({
                'success': False,
                'message': 'Current password and new password are required'
            }), 400

        if len(new_password) < 6:
            return jsonify({
                'success': False,
                'message': 'New password must be at least 6 characters'
            }), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT password FROM users WHERE id = %s",
                (user_id,)
            )
            user = cursor.fetchone()

            if not user:
                return jsonify({'success': False, 'message': 'User not found'}), 404

            if not bcrypt.checkpw(current_password.encode(), user['password'].encode()):
                return jsonify({'success': False, 'message': 'Current password is incorrect'}), 400

            hashed_password = bcrypt.hashpw(
                new_password.encode(),
                bcrypt.gensalt()
            ).decode()

            cursor.execute(
                "UPDATE users SET password = %s WHERE id = %s",
                (hashed_password, user_id)
            )
            conn.commit()

            return jsonify({'success': True, 'message': 'Password updated successfully'}), 200

    except Exception as e:
        print("Error in change_password:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500
