"""Advertiser account: sign up, log in, verify, 2FA, password, profile, email, appeals."""

from flask import request, jsonify
import time, re, random, string
from datetime import datetime, timedelta
from models.db import db
from services.jwt_service import generate_token
import services.email_service as email_service
import stripe
import bcrypt
import re as _re_profile
from routes.advertise_common import _advertiser_state, _archive_expired_campaigns, _credit_topup_transaction, _get_sound_row, _row_to_ad_audio, _sget, advertise_bp, get_advertiser_id_from_request, get_or_create_wallet, price_to_cents, stripe


@advertise_bp.route("/login", methods=["POST"])
def login_advertiser():
    try:
        data = request.json or {}
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        if not email or not password:
            return jsonify({"success": False, "message": "Email and password required"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, business_name, business_type, email, password,
                       region, is_verified, created_at
                FROM advertisers WHERE email = %s
                """,
                (email,),
            )
            adv = cursor.fetchone()

            # ---- Email does not exist ----
            if not adv:
                return jsonify({
                    "success": False,
                    "email_exists": False,
                    "message": "No advertiser account found with this email.",
                }), 404

            # ---- Password wrong ----
            if not bcrypt.checkpw(password.encode(), adv["password"].encode()):
                return jsonify({
                    "success": False,
                    "email_exists": True,
                    "message": "Incorrect password.",
                }), 401

            # ---- Not verified ----
            if not adv["is_verified"]:
                code = "".join(random.choices(string.digits, k=6))
                cursor.execute(
                    "UPDATE ad_verification_codes SET is_used = 1 WHERE email = %s AND is_used = 0",
                    (email,),
                )
                cursor.execute(
                    """
                    INSERT INTO ad_verification_codes (email, code, expires_at, is_used)
                    VALUES (%s, %s, NOW() + INTERVAL 1 HOUR, 0)
                    """,
                    (email, code),
                )
                conn.commit()
                try:
                    email_service.send_advertiser_verification_email(email, code)
                except Exception as e:
                    print(f"⚠️ advertiser login verification email failed: {e}")
                    return jsonify({
                        "success": False,
                        "email_exists": True,
                        "message": "Could not send verification code. Please try again.",
                    }), 500
                return jsonify({
                    "success": False,
                    "email_exists": True,
                    "message": "Please verify your email first",
                    "redirect": "verify",
                    "email": email,
                }), 403

            # ---- Verified → always send 2FA code ----
            code = "".join(random.choices(string.digits, k=6))
            cursor.execute(
                "UPDATE advertiser_2fa_codes SET used = 1 WHERE advertiser_id = %s AND used = 0",
                (adv["id"],),
            )
            cursor.execute(
                """
                INSERT INTO advertiser_2fa_codes (advertiser_id, email, code, expires_at)
                VALUES (%s, %s, %s, NOW() + INTERVAL 10 MINUTE)
                """,
                (adv["id"], email, code),
            )
            conn.commit()

            try:
                email_service.send_advertiser_two_factor_email(email, code)
            except Exception as e:
                print(f"⚠️ advertiser 2FA email failed: {e}")
                return jsonify({
                    "success": False,
                    "email_exists": True,
                    "message": "Could not send verification code. Please try again.",
                }), 500

            return jsonify({
                "success": True,
                "requires_2fa": True,
                "email": email,
                "message": "Two-factor code sent to your email",
            }), 200
    except Exception as e:
        print("login_advertiser error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/register", methods=["POST"])
def register_advertiser():
    try:
        data = request.json or {}
        business_name = (data.get("business_name") or "").strip()
        email = (data.get("email") or "").strip().lower()
        password = data.get("password") or ""
        business_type = (data.get("business_type") or "").strip()
        region = data.get("region", "US")

        if not business_name or not email or not password or not business_type:
            return jsonify({"success": False, "message": "All fields are required"}), 400
        if len(business_name) < 2 or len(business_name) > 80:
            return jsonify({"success": False, "message": "Business name must be 2–80 characters"}), 400
        if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
            return jsonify({"success": False, "message": "Invalid email address"}), 400
        if len(password) < 6 or len(password) > 128:
            return jsonify({"success": False, "message": "Password must be 6–128 characters"}), 400
        if not re.search(r"[A-Za-z]", password) or not re.search(r"[0-9]", password):
            return jsonify({"success": False, "message": "Password must contain letters and numbers"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM advertisers WHERE email = %s", (email,))
            if cursor.fetchone():
                return jsonify({"success": False, "message": "Advertiser already exists"}), 400

            hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()
            cursor.execute(
                """
                INSERT INTO advertisers
                    (business_name, business_type, email, password, region, is_verified)
                VALUES (%s, %s, %s, %s, %s, 0)
                """,
                (business_name, business_type, email, hashed, region),
            )
            adv_id = cursor.lastrowid

            code = "".join(random.choices(string.digits, k=6))
            cursor.execute(
                "UPDATE ad_verification_codes SET is_used = 1 WHERE email = %s AND is_used = 0",
                (email,),
            )
            cursor.execute(
                """
                INSERT INTO ad_verification_codes (email, code, expires_at, is_used)
                VALUES (%s, %s, NOW() + INTERVAL 1 HOUR, 0)
                """,
                (email, code),
            )
            conn.commit()

            try:
                email_service.send_advertiser_verification_email(email, code)
            except Exception as e:
                print(f"⚠️ advertiser verification email failed: {e}")
                # Account is created; user can request resend later

            return jsonify({
                "success": True,
                "message": "Registered. Please verify your email.",
                "requires_verification": True,
                "email": email,
                "advertiser_id": adv_id,
            }), 200
    except Exception as e:
        print("register_advertiser error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/verify", methods=["POST"])
def verify_advertiser():
    try:
        data = request.json or {}
        email = (data.get("email") or "").strip().lower()
        code = (data.get("code") or "").strip()
        if not email or not code:
            return jsonify({"success": False, "message": "Email and code required"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT * FROM ad_verification_codes
                WHERE email = %s AND code = %s AND is_used = 0 AND expires_at > NOW()
                ORDER BY created_at DESC LIMIT 1
                """,
                (email, code),
            )
            v = cursor.fetchone()
            if not v:
                return jsonify({"success": False, "message": "Invalid or expired code"}), 400

            cursor.execute("UPDATE ad_verification_codes SET is_used = 1 WHERE id = %s", (v["id"],))
            cursor.execute("UPDATE advertisers SET is_verified = 1 WHERE email = %s", (email,))
            conn.commit()

            cursor.execute(
                """
                SELECT id, business_name, business_type, email, region,
                       is_verified, created_at
                FROM advertisers WHERE email = %s
                """,
                (email,),
            )
            adv = cursor.fetchone()

            _banned, _deleted, payload = _advertiser_state(cursor, adv["id"])
            account_status = payload["status"] if payload is not None else "active"

            wallet = get_or_create_wallet(cursor, adv["id"])
            conn.commit()

            token = generate_token({
                "id": adv["id"], "email": email, "advertiser_id": adv["id"],
            }, role="advertiser")

            response = {
                "success": True,
                "message": "Verified",
                "token": token,
                "advertiser": {
                    "id": adv["id"],
                    "business_name": adv["business_name"],
                    "business_type": adv["business_type"],
                    "email": adv["email"],
                    "region": adv["region"],
                    "is_verified": adv["is_verified"],
                    "created_at": adv["created_at"].isoformat() if adv["created_at"] else None,
                },
                "wallet": {
                    "balance_cents": wallet["balance_cents"],
                    "balance_display": f"{wallet['balance_cents'] / 100:.2f}",
                },
                "account_status": account_status,
            }
            if payload is not None:
                response.update({k: v for k, v in payload.items() if k != "status"})
            return jsonify(response), 200
    except Exception as e:
        print("verify_advertiser error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/resend-verification", methods=["POST"])
def resend_verification():
    try:
        data = request.json or {}
        email = (data.get("email") or "").strip().lower()
        if not email:
            return jsonify({"success": False, "message": "Email required"}), 400

        code = "".join(random.choices(string.digits, k=6))
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, is_verified FROM advertisers WHERE email = %s", (email,))
            row = cursor.fetchone()
            if not row:
                return jsonify({
                    "success": True,
                    "message": "If that email exists, a new code was sent.",
                }), 200
            if row["is_verified"]:
                return jsonify({
                    "success": False,
                    "message": "Account already verified. Please log in.",
                }), 400

            cursor.execute(
                "UPDATE ad_verification_codes SET is_used = 1 WHERE email = %s AND is_used = 0",
                (email,),
            )
            cursor.execute(
                """
                INSERT INTO ad_verification_codes (email, code, expires_at, is_used)
                VALUES (%s, %s, NOW() + INTERVAL 1 HOUR, 0)
                """,
                (email, code),
            )
            conn.commit()

            try:
                email_service.send_advertiser_verification_email(email, code)
            except Exception as e:
                print(f"⚠️ advertiser verification resend failed: {e}")
                return jsonify({
                    "success": False,
                    "message": "Could not send code. Please try again.",
                }), 500

            return jsonify({"success": True, "message": "New code sent"}), 200
    except Exception as e:
        print("resend_verification error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/verify-2fa", methods=["POST"])
def verify_advertiser_two_factor():
    try:
        data = request.json or {}
        email = (data.get("email") or "").strip().lower()
        code = (data.get("code") or "").strip()
        if not email or not code:
            return jsonify({"success": False, "message": "Email and code required"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT c.id AS code_id, a.id, a.business_name, a.business_type,
                       a.email, a.region, a.is_verified, a.created_at
                FROM advertiser_2fa_codes c
                JOIN advertisers a ON a.id = c.advertiser_id
                WHERE c.email = %s AND c.code = %s
                  AND c.used = 0 AND c.expires_at > NOW()
                ORDER BY c.id DESC LIMIT 1
                """,
                (email, code),
            )
            row = cursor.fetchone()
            if not row:
                return jsonify({"success": False, "message": "Invalid or expired code"}), 400

            cursor.execute("UPDATE advertiser_2fa_codes SET used = 1 WHERE id = %s", (row["code_id"],))
            conn.commit()

            _banned, _deleted, payload = _advertiser_state(cursor, row["id"])
            account_status = payload["status"] if payload is not None else "active"

            wallet = get_or_create_wallet(cursor, row["id"])
            conn.commit()

            token = generate_token({
                "id": row["id"], "email": email, "advertiser_id": row["id"],
            }, role="advertiser")

            response = {
                "success": True,
                "message": "Verification successful",
                "token": token,
                "advertiser": {
                    "id": row["id"],
                    "business_name": row["business_name"],
                    "business_type": row["business_type"],
                    "email": row["email"],
                    "region": row["region"],
                    "is_verified": row["is_verified"],
                    "created_at": row["created_at"].isoformat() if row["created_at"] else None,
                },
                "wallet": {
                    "balance_cents": wallet["balance_cents"],
                    "balance_display": f"{wallet['balance_cents'] / 100:.2f}",
                },
                "account_status": account_status,
            }
            if payload is not None:
                response.update({k: v for k, v in payload.items() if k != "status"})
            return jsonify(response), 200
    except Exception as e:
        print("verify_advertiser_two_factor error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/resend-2fa", methods=["POST"])
def resend_advertiser_two_factor():
    try:
        data = request.json or {}
        email = (data.get("email") or "").strip().lower()
        if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
            return jsonify({"success": False, "message": "Invalid email"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM advertisers WHERE email = %s", (email,))
            adv = cursor.fetchone()
            if not adv:
                return jsonify({
                    "success": True,
                    "message": "If that email exists, a code was sent.",
                }), 200

            cursor.execute(
                "SELECT two_factor FROM advertiser_settings WHERE advertiser_id = %s",
                (adv["id"],),
            )
            settings = cursor.fetchone()
            if not settings or not settings.get("two_factor"):
                return jsonify({
                    "success": False,
                    "message": "Two-factor authentication is not enabled for this account.",
                }), 400

            code = "".join(random.choices(string.digits, k=6))
            cursor.execute(
                "UPDATE advertiser_2fa_codes SET used = 1 WHERE advertiser_id = %s AND used = 0",
                (adv["id"],),
            )
            cursor.execute(
                """
                INSERT INTO advertiser_2fa_codes (advertiser_id, email, code, expires_at)
                VALUES (%s, %s, %s, NOW() + INTERVAL 10 MINUTE)
                """,
                (adv["id"], email, code),
            )
            conn.commit()

            try:
                email_service.send_advertiser_two_factor_email(email, code)
            except Exception as e:
                print(f"⚠️ advertiser 2FA resend failed: {e}")
                return jsonify({
                    "success": False,
                    "message": "Could not send code. Please try again.",
                }), 500

            return jsonify({"success": True, "message": "Verification code sent"}), 200
    except Exception as e:
        print("resend_advertiser_two_factor error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/reset-password", methods=["POST"])
def advertiser_reset_password():
    try:
        data = request.json or {}
        email = (data.get("email") or "").strip().lower()
        if not re.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", email):
            return jsonify({"success": False, "message": "Invalid email"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM advertisers WHERE email = %s", (email,))
            adv = cursor.fetchone()
            if not adv:
                return jsonify({
                    "success": True,
                    "message": "If that email exists, a code was sent.",
                }), 200

            code = "".join(random.choices(string.digits, k=6))
            cursor.execute("DELETE FROM ad_reset_pass WHERE advertiser_id = %s", (adv["id"],))
            cursor.execute(
                """
                INSERT INTO ad_reset_pass (advertiser_id, email, code, expires_at)
                VALUES (%s, %s, %s, NOW() + INTERVAL 10 MINUTE)
                """,
                (adv["id"], email, code),
            )
            conn.commit()

            try:
                email_service.send_advertiser_reset_password_email(email, code)
            except Exception as e:
                print(f"⚠️ advertiser reset email failed: {e}")
                return jsonify({
                    "success": False,
                    "message": "Could not send reset code. Please try again.",
                }), 500

            return jsonify({
                "success": True,
                "message": "If that email exists, a code was sent.",
            }), 200
    except Exception as e:
        print("advertiser_reset_password error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/reset-password/confirm", methods=["POST"])
def advertiser_confirm_reset():
    try:
        data = request.json or {}
        email = (data.get("email") or "").strip().lower()
        code = (data.get("code") or "").strip()
        new_password = data.get("new_password") or ""

        if not email or not code or not new_password:
            return jsonify({"success": False, "message": "All fields are required"}), 400
        if len(new_password) < 6 or len(new_password) > 128:
            return jsonify({"success": False, "message": "Password must be 6–128 characters"}), 400
        if not re.search(r"[A-Za-z]", new_password) or not re.search(r"[0-9]", new_password):
            return jsonify({"success": False, "message": "Password must contain letters and numbers"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, advertiser_id FROM ad_reset_pass
                WHERE email = %s AND code = %s AND used = 0 AND expires_at > NOW()
                ORDER BY id DESC LIMIT 1
                """,
                (email, code),
            )
            rec = cursor.fetchone()
            if not rec:
                return jsonify({"success": False, "message": "Invalid or expired code"}), 400

            hashed = bcrypt.hashpw(new_password.encode(), bcrypt.gensalt()).decode()
            cursor.execute(
                "UPDATE advertisers SET password = %s WHERE id = %s",
                (hashed, rec["advertiser_id"]),
            )
            cursor.execute("UPDATE ad_reset_pass SET used = 1 WHERE id = %s", (rec["id"],))
            conn.commit()

            return jsonify({"success": True, "message": "Password reset successfully"}), 200
    except Exception as e:
        print("advertiser_confirm_reset error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/account-status", methods=["GET"])
def advertiser_account_status():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "status": "unauthed"}), 401
        try:
            from services.ban_service import sweep_expired_bans
            sweep_expired_bans()
        except Exception:
            pass
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                _banned, _deleted, payload = _advertiser_state(cursor, advertiser_id)
                if payload is not None:
                    return jsonify({"success": True, **payload}), 200
                return jsonify({"success": True, "status": "active"}), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ advertiser_account_status: {e}")
        return jsonify({"success": True, "status": "active"}), 200

@advertise_bp.route("/profile", methods=["POST"])
def update_advertiser_profile():
    """
    Body: { field: "business_name" | "business_type", value: "<new value>" }
    Updates one field at a time. Enforces a 30-day cooldown per field.
    """
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        data = request.json or {}
        field = (data.get("field") or "").strip()
        value = (data.get("value") or "").strip()

        if field not in ("business_name", "business_type"):
            return jsonify({"success": False, "message": "Invalid field"}), 400

        if field == "business_name":
            if len(value) < 2 or len(value) > 80:
                return jsonify({"success": False, "message": "Business name must be 2–80 characters"}), 400
            cooldown_col = "name_change_last_at"
            db_col = "business_name"
        else:
            if len(value) < 2 or len(value) > 40:
                return jsonify({"success": False, "message": "Business type must be 2–40 characters"}), 400
            cooldown_col = "type_change_last_at"
            db_col = "business_type"

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT id, business_name, business_type, {cooldown_col} FROM advertisers WHERE id = %s",
                (advertiser_id,),
            )
            adv = cursor.fetchone()
            if not adv:
                return jsonify({"success": False, "message": "Advertiser not found"}), 404

            # 30-day cooldown check
            last_at = adv.get(cooldown_col)
            if last_at is not None:
                try:
                    if (datetime.now() - last_at).days < 30:
                        next_at = last_at + timedelta(days=30)
                        return jsonify({
                            "success": False,
                            "message": f"You can only change this once every 30 days. Available again on {next_at.strftime('%b %d, %Y')}.",
                            "cooldown_until": next_at.isoformat(),
                        }), 429
                except Exception:
                    pass

            cursor.execute(
                f"UPDATE advertisers SET {db_col} = %s, {cooldown_col} = NOW() WHERE id = %s",
                (value, advertiser_id),
            )
            # If business_name changed, also update the ad's business_name for consistency
            if field == "business_name":
                cursor.execute(
                    "UPDATE ads SET business_name = %s WHERE advertiser_id = %s",
                    (value, advertiser_id),
                )
            conn.commit()

            cursor.execute(
                "SELECT id, business_name, business_type, email, region, is_verified, created_at FROM advertisers WHERE id = %s",
                (advertiser_id,),
            )
            refreshed = cursor.fetchone()

            return jsonify({
                "success": True,
                "message": f"{'Business name' if field == 'business_name' else 'Business type'} updated.",
                "advertiser": {
                    "id": refreshed["id"],
                    "business_name": refreshed["business_name"],
                    "business_type": refreshed["business_type"],
                    "email": refreshed["email"],
                    "region": refreshed["region"],
                    "is_verified": refreshed["is_verified"],
                    "created_at": refreshed["created_at"].isoformat() if refreshed["created_at"] else None,
                },
            }), 200
    except Exception as e:
        print("update_advertiser_profile error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/email/request-change", methods=["POST"])
def request_email_change():
    """
    Body: { new_email: "<email>", current_password: "<password>" }
    Sends a 6-digit code to the NEW email. Stores it in ad_reset_pass
    with purpose='email_change' keyed on advertiser_id.
    """
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        data = request.json or {}
        new_email = (data.get("new_email") or "").strip().lower()
        current_password = data.get("current_password") or ""

        if not _re_profile.match(r"^[^\s@]+@[^\s@]+\.[^\s@]+$", new_email):
            return jsonify({"success": False, "message": "Invalid email address"}), 400
        if not current_password:
            return jsonify({"success": False, "message": "Current password is required"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT id, email, password FROM advertisers WHERE id = %s",
                (advertiser_id,),
            )
            adv = cursor.fetchone()
            if not adv:
                return jsonify({"success": False, "message": "Advertiser not found"}), 404

            if not bcrypt.checkpw(current_password.encode(), adv["password"].encode()):
                return jsonify({"success": False, "message": "Incorrect password"}), 401

            if new_email == (adv["email"] or "").lower():
                return jsonify({"success": False, "message": "That's already your current email"}), 400

            cursor.execute("SELECT id FROM advertisers WHERE email = %s AND id != %s", (new_email, advertiser_id))
            if cursor.fetchone():
                return jsonify({"success": False, "message": "That email is already in use"}), 409

            code = "".join(random.choices(string.digits, k=6))

            # Clean prior email-change codes for this advertiser
            cursor.execute(
                "DELETE FROM ad_email_change_codes WHERE advertiser_id = %s",
                (advertiser_id,),
            )
            cursor.execute(
                """
                INSERT INTO ad_email_change_codes
                    (advertiser_id, new_email, code, expires_at)
                VALUES (%s, %s, %s, NOW() + INTERVAL 10 MINUTE)
                """,
                (advertiser_id, new_email, code),
            )
            conn.commit()

            try:
                email_service.send_advertiser_verification_email(new_email, code)
            except Exception as e:
                print(f"⚠️ email change code send failed: {e}")
                return jsonify({"success": False, "message": "Could not send code. Please try again."}), 500

            return jsonify({
                "success": True,
                "message": "Verification code sent to your new email.",
                "new_email": new_email,
            }), 200
    except Exception as e:
        print("request_email_change error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/email/verify-change", methods=["POST"])
def verify_email_change():
    """
    Body: { new_email: "<email>", code: "<6 digits>" }
    Consumes the code and updates the advertiser email.
    """
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        data = request.json or {}
        new_email = (data.get("new_email") or "").strip().lower()
        code = (data.get("code") or "").strip()

        if not new_email or not code:
            return jsonify({"success": False, "message": "New email and code required"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, code, attempts FROM ad_email_change_codes
                WHERE advertiser_id = %s AND new_email = %s AND expires_at > NOW()
                ORDER BY id DESC LIMIT 1
                """,
                (advertiser_id, new_email),
            )
            rec = cursor.fetchone()
            if not rec:
                return jsonify({"success": False, "message": "Invalid or expired code"}), 400

            if (rec.get("attempts") or 0) >= 5:
                return jsonify({"success": False, "message": "Too many attempts. Request a new code."}), 429

            if rec["code"] != code:
                cursor.execute(
                    "UPDATE ad_email_change_codes SET attempts = attempts + 1 WHERE id = %s",
                    (rec["id"],),
                )
                conn.commit()
                return jsonify({"success": False, "message": "Invalid code"}), 400

            # Confirm the email is still available (race guard)
            cursor.execute(
                "SELECT id FROM advertisers WHERE email = %s AND id != %s",
                (new_email, advertiser_id),
            )
            if cursor.fetchone():
                return jsonify({"success": False, "message": "That email is now in use"}), 409

            cursor.execute(
                "UPDATE advertisers SET email = %s WHERE id = %s",
                (new_email, advertiser_id),
            )
            cursor.execute(
                "DELETE FROM ad_email_change_codes WHERE advertiser_id = %s",
                (advertiser_id,),
            )
            conn.commit()

            cursor.execute(
                "SELECT id, business_name, business_type, email, region, is_verified, created_at FROM advertisers WHERE id = %s",
                (advertiser_id,),
            )
            refreshed = cursor.fetchone()

            return jsonify({
                "success": True,
                "message": "Email updated successfully.",
                "advertiser": {
                    "id": refreshed["id"],
                    "business_name": refreshed["business_name"],
                    "business_type": refreshed["business_type"],
                    "email": refreshed["email"],
                    "region": refreshed["region"],
                    "is_verified": refreshed["is_verified"],
                    "created_at": refreshed["created_at"].isoformat() if refreshed["created_at"] else None,
                },
            }), 200
    except Exception as e:
        print("verify_email_change error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/password/change", methods=["POST"])
def change_advertiser_password():
    """
    Body: { current_password, new_password }
    Verifies current password, then updates to new.
    """
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        data = request.json or {}
        current_password = data.get("current_password") or ""
        new_password = data.get("new_password") or ""

        if not current_password:
            return jsonify({"success": False, "message": "Current password is required"}), 400
        if len(new_password) < 6 or len(new_password) > 128:
            return jsonify({"success": False, "message": "New password must be 6–128 characters"}), 400
        if not _re_profile.search(r"[A-Za-z]", new_password) or not _re_profile.search(r"[0-9]", new_password):
            return jsonify({"success": False, "message": "Password must contain letters and numbers"}), 400

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id, password FROM advertisers WHERE id = %s", (advertiser_id,))
            adv = cursor.fetchone()
            if not adv:
                return jsonify({"success": False, "message": "Advertiser not found"}), 404

            if not bcrypt.checkpw(current_password.encode(), adv["password"].encode()):
                return jsonify({"success": False, "message": "Current password is incorrect"}), 401

            hashed = bcrypt.hashpw(new_password.encode(), bcrypt.gensalt()).decode()
            cursor.execute(
                "UPDATE advertisers SET password = %s WHERE id = %s",
                (hashed, advertiser_id),
            )
            conn.commit()

            return jsonify({"success": True, "message": "Password updated."}), 200
    except Exception as e:
        print("change_advertiser_password error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/appeal", methods=["POST"])
def submit_advertiser_appeal():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        data = request.json or {}
        related_type = (data.get("related_type") or "").strip()
        message = (data.get("message") or "").strip()

        if related_type not in ("ban", "delete"):
            return jsonify({"success": False, "message": "Invalid related_type"}), 400
        if len(message) < 10:
            return jsonify({"success": False, "message": "Message must be at least 10 characters"}), 400
        if len(message) > 4000:
            return jsonify({"success": False, "message": "Message too long (max 4000)"}), 400

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id FROM advertiser_appeals
                    WHERE advertiser_id = %s AND related_type = %s AND status = 'pending'
                    LIMIT 1
                    """,
                    (advertiser_id, related_type),
                )
                existing = cursor.fetchone()
                if existing:
                    return jsonify({
                        "success": False,
                        "message": "You already have a pending review request.",
                        "existing_appeal_id": existing["id"],
                    }), 429

                cursor.execute(
                    """
                    INSERT INTO advertiser_appeals
                        (advertiser_id, related_type, message)
                    VALUES (%s, %s, %s)
                    """,
                    (advertiser_id, related_type, message),
                )
                conn.commit()
                appeal_id = cursor.lastrowid
                return jsonify({
                    "success": True,
                    "message": "Your review request has been submitted.",
                    "appeal_id": appeal_id,
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ submit_advertiser_appeal: {e}")
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": "Server error"}), 500

@advertise_bp.route("/appeal", methods=["GET"])
def get_my_advertiser_appeals():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, related_type, message, status, created_at, updated_at
                    FROM advertiser_appeals
                    WHERE advertiser_id = %s
                    ORDER BY created_at DESC LIMIT 20
                    """,
                    (advertiser_id,),
                )
                rows = cursor.fetchall()
                return jsonify({
                    "success": True,
                    "appeals": [{
                        "id": r["id"],
                        "related_type": r["related_type"],
                        "message": r["message"],
                        "status": r["status"],
                        "created_at": r["created_at"].isoformat() if r.get("created_at") else None,
                        "updated_at": r["updated_at"].isoformat() if r.get("updated_at") else None,
                    } for r in rows],
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"❌ get_my_advertiser_appeals: {e}")
        return jsonify({"success": False, "message": "Server error"}), 500

@advertise_bp.route("/info", methods=["GET"])
def get_advertiser_info():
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

            _archive_expired_campaigns(cursor, advertiser_id)
            conn.commit()

            cursor.execute(
                """
                SELECT id, business_name, business_type, email, region,
                       is_verified, created_at, last_seen_history_id
                FROM advertisers WHERE id = %s
                """,
                (advertiser_id,),
            )
            adv = cursor.fetchone()
            if not adv:
                return jsonify({"success": False, "message": "Advertiser not found"}), 404

            wallet = get_or_create_wallet(cursor, adv["id"])
            try:
                if _reconcile_pending_topups(cursor, adv["id"]):
                    wallet = get_or_create_wallet(cursor, adv["id"])
            except Exception as e:
                print("topup reconcile failed:", e)
            conn.commit()

            cursor.execute(
                """
                SELECT id, business_name, description, type, link,
                       image_url, region, price, target, clicks,
                       billable_clicks, campaign_spent_cents, sound_id,
                       status, start_at, end_at, created_at, updated_at,
                       is_admin_deleted, admin_delete_reason,
                       is_suspended, suspend_reason, suspend_expires_at
                FROM ads WHERE advertiser_id = %s
                ORDER BY created_at DESC LIMIT 1
                """,
                (adv["id"],),
            )
            ad = cursor.fetchone()

            campaign = None
            audio = None
            if ad:
                if ad["start_at"] is not None:
                    cursor.execute(
                        "SELECT COUNT(*) AS c FROM ad_impressions WHERE ad_id = %s AND created_at >= %s",
                        (ad["id"], ad["start_at"]),
                    )
                else:
                    cursor.execute("SELECT 0 AS c")
                impressions = int(cursor.fetchone()["c"] or 0)

                if ad.get("sound_id"):
                    srow = _get_sound_row(cursor, ad["sound_id"])
                    audio = _row_to_ad_audio(srow)

                price_cents = price_to_cents(ad["price"])
                target = ad["target"] or 0
                spent = int(ad["campaign_spent_cents"] or 0)
                max_spend = price_cents * target
                remaining = max(0, max_spend - spent)
                billable = int(ad["billable_clicks"] or 0)
                ctr = (billable / impressions) if impressions > 0 else 0.0

                campaign = {
                    "id": ad["id"],
                    "business_name": ad["business_name"],
                    "description": ad["description"],
                    "type": ad["type"],
                    "link": ad["link"],
                    "image_url": ad["image_url"],
                    "region": ad["region"],
                    "price": str(ad["price"]) if ad["price"] else "0.00",
                    "cpc_cents": price_cents,
                    "target": target,
                    "clicks": int(ad["clicks"] or 0),
                    "billable_clicks": billable,
                    "spent_cents": spent,
                    "spent_display": f"${spent / 100:.2f}",
                    "remaining_cents": remaining,
                    "remaining_display": f"${remaining / 100:.2f}",
                    "max_spend_cents": max_spend,
                    "max_spend_display": f"${max_spend / 100:.2f}",
                    "impressions": impressions,
                    "ctr": round(ctr, 4),
                    "sound_id": ad.get("sound_id"),
                    "audio": audio,
                    "status": ad["status"],
                    "start_at": ad["start_at"].isoformat() if ad["start_at"] else None,
                    "end_at": ad["end_at"].isoformat() if ad["end_at"] else None,
                    "created_at": ad["created_at"].isoformat() if ad["created_at"] else None,
                    "updated_at": ad["updated_at"].isoformat() if ad["updated_at"] else None,
                    "is_admin_deleted": bool(ad.get("is_admin_deleted", 0)),
                    "admin_delete_reason": ad.get("admin_delete_reason"),
                    "is_suspended": bool(ad.get("is_suspended", 0)),
                    "suspend_reason": ad.get("suspend_reason"),
                    "suspend_expires_at": ad["suspend_expires_at"].isoformat() if ad.get("suspend_expires_at") else None,
                }

            return jsonify({
                "success": True,
                "advertiser": {
                    "id": adv["id"],
                    "business_name": adv["business_name"],
                    "business_type": adv["business_type"],
                    "email": adv["email"],
                    "region": adv["region"],
                    "is_verified": adv["is_verified"],
                    "created_at": adv["created_at"].isoformat() if adv["created_at"] else None,
                    "last_seen_history_id": int(adv.get("last_seen_history_id") or 0),
                },
                "wallet": {
                    "balance_cents": wallet["balance_cents"],
                    "balance_display": f"{wallet['balance_cents'] / 100:.2f}",
                },
                "has_ad": ad is not None,
                "ad": campaign,
                "campaign": campaign,
                "audio": audio,
            }), 200
    except Exception as e:
        print("get_advertiser_info error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/check", methods=["GET"])
def check_advertiser():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, business_name, business_type, email, region,
                       is_verified, created_at, last_seen_history_id
                FROM advertisers WHERE id = %s
                """,
                (advertiser_id,),
            )
            adv = cursor.fetchone()
            if adv:
                wallet = get_or_create_wallet(cursor, adv["id"])
                conn.commit()
                return jsonify({
                    "success": True,
                    "has_advertiser": True,
                    "advertiser": {
                        "id": adv["id"],
                        "business_name": adv["business_name"],
                        "business_type": adv["business_type"],
                        "email": adv["email"],
                        "region": adv["region"],
                        "is_verified": adv["is_verified"],
                        "created_at": adv["created_at"].isoformat() if adv["created_at"] else None,
                        "last_seen_history_id": int(adv.get("last_seen_history_id") or 0),
                    },
                    "wallet": {
                        "balance_cents": wallet["balance_cents"],
                        "balance_display": f"{wallet['balance_cents'] / 100:.2f}",
                    },
                }), 200
            return jsonify({"success": True, "has_advertiser": False}), 200
    except Exception as e:
        print("check_advertiser error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

_topup_unpaid_checked = {}   # session_id -> last time we saw it unpaid (avoid hammering Stripe)

def _reconcile_pending_topups(cursor, advertiser_id):
    """Self-heal: credit any recent top-up whose Stripe session is actually paid
    but was never credited (failed redirect call, missing webhook, ...). Idempotent."""
    cursor.execute(
        """
        SELECT stripe_session_id FROM wallet_transactions
        WHERE advertiser_id = %s AND type = 'topup' AND status = 0
          AND stripe_session_id IS NOT NULL
        ORDER BY id DESC LIMIT 5
        """,
        (advertiser_id,),
    )
    now = time.time()
    credited_any = False
    for row in cursor.fetchall() or []:
        sid = row["stripe_session_id"]
        if now - _topup_unpaid_checked.get(sid, 0) < 60:
            continue
        try:
            sess = stripe.checkout.Session.retrieve(sid)
            if _sget(sess, "payment_status") == "paid":
                ok, _bal = _credit_topup_transaction(cursor, sid, int(advertiser_id))
                credited_any = credited_any or ok
            else:
                _topup_unpaid_checked[sid] = now
        except Exception as e:
            print("reconcile topup skipped:", e)
            _topup_unpaid_checked[sid] = now
    return credited_any
