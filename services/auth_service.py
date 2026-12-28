import bcrypt
import random
import os
import re
from datetime import datetime
from models.db import db
import services.storage_service as storage
from services.jwt_service import generate_token
import services.email_service as email_service

# ==========================================
# CONFIG
# ==========================================
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}

# ==========================================
# VALIDATION REGEX
# ==========================================
# Fullname: 4–20 chars, letters only (incl. accents), spaces, hyphens, apostrophes.
# Must start and end with a letter.
NAME_REGEX = re.compile(r"^[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ' -]{2,18}[A-Za-zÀ-ÿ]$")

# Username: 4–16 chars, lowercase letters, digits, underscore, dot.
USERNAME_REGEX = re.compile(r"^[a-z0-9_.]{4,16}$")

# Email
EMAIL_REGEX = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


# =========================
# SIGNUP
# =========================
def create_user(data):
    fullname = (data.get("fullname") or "").strip()
    username = (data.get("username") or "").strip().lower()
    email    = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    country  = data.get("country")
    gender   = data.get("gender")
    dob      = data.get("date_of_birth")

    # ---- Fullname validation ----
    if len(fullname) < 4 or len(fullname) > 20:
        return {"success": False, "message": "Full name must be 4–20 characters"}
    if not NAME_REGEX.match(fullname):
        return {"success": False, "message": "Full name must contain letters only (no numbers or symbols)"}

    # ---- Username validation ----
    if not USERNAME_REGEX.match(username):
        return {"success": False, "message": "Username must be 4–16 lowercase letters, numbers, _ or ."}

    # ---- Email validation ----
    if not EMAIL_REGEX.match(email):
        return {"success": False, "message": "Invalid email address"}

    # ---- Password validation ----
    if len(password) < 6 or len(password) > 128:
        return {"success": False, "message": "Password must be 6–128 characters"}
    if not re.search(r"[A-Za-z]", password) or not re.search(r"[0-9]", password):
        return {"success": False, "message": "Password must contain letters and numbers"}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        # Check duplicates
        cursor.execute(
            "SELECT id FROM users WHERE email=%s OR username=%s",
            (email, username)
        )
        if cursor.fetchone():
            return {"success": False, "message": "Email or username already exists"}

        hashed = bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()

        # Insert user
        cursor.execute(
            """
            INSERT INTO users(
                fullname, username, email, password, is_verified,
                country, gender, date_of_birth
            )
            VALUES(%s,%s,%s,%s,%s,%s,%s,%s)
            """,
            (fullname, username, email, hashed, False, country, gender, dob)
        )
        user_id = cursor.lastrowid

        # Verification code
        code = str(random.randint(100000, 999999))
        cursor.execute(
            """
            INSERT INTO verification_codes(email, code, expires_at)
            VALUES(%s,%s,DATE_ADD(NOW(), INTERVAL 10 MINUTE))
            """,
            (email, code)
        )
        conn.commit()

        email_sent = True
        try:
            email_service.send_verification_email(email, code)
        except Exception as e:
            email_sent = False
            print("Email error:", e)

        # the account exists either way; say so honestly when the code could not be sent
        # (the person lands on the verify screen and can tap Resend)
        return {
            "success": True,
            "message": ("Verification code sent to your email. Please verify your account." if email_sent
                        else "Account created, but the verification code could not be sent. Tap Resend on the next screen."),
            "email": email,
            "email_sent": email_sent
        }


# =========================
# CHECK USERNAME AVAILABILITY
# =========================
def check_username_availability(username):
    username = (username or "").strip().lower()
    if not USERNAME_REGEX.match(username):
        return {"success": True, "available": False, "message": "Invalid username"}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute("SELECT id FROM users WHERE username=%s", (username,))
        exists = cursor.fetchone() is not None
        return {"success": True, "available": not exists}


# =========================
# LOGIN (with 2FA support)
# =========================
def authenticate_user(data):
    identifier = (data.get("email") or data.get("username") or "").strip()
    password = data.get("password") or ""

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT * FROM users WHERE email=%s OR username=%s",
            (identifier, identifier)
        )
        user = cursor.fetchone()

        if not user:
            return {"success": False, "message": "Invalid credentials"}

        if not bcrypt.checkpw(password.encode(), user["password"].encode()):
            return {"success": False, "message": "Invalid credentials"}

        # =========================
        # NOT VERIFIED → resend code
        # =========================
        if not user["is_verified"]:
            code = str(random.randint(100000, 999999))
            cursor.execute(
                """
                INSERT INTO verification_codes(email, code, expires_at)
                VALUES(%s,%s,DATE_ADD(NOW(), INTERVAL 10 MINUTE))
                """,
                (user["email"], code)
            )
            conn.commit()

            try:
                email_service.send_verification_email(user["email"], code)
            except Exception as e:
                # FIX: don't tell the user a code was sent if the mailer failed.
                print("Verification email error:", e)
                return {
                    "success": False,
                    "message": "Could not send verification code. Please try again."
                }

            return {
                "success": False,
                "message": "Account not verified. New code sent to your email.",
                "email": user["email"],
                "redirect": "verify"
            }

        # =========================
        # CHECK 2FA SETTING
        # =========================
        cursor.execute(
            "SELECT two_factor FROM user_settings WHERE user_id=%s",
            (user["id"],)
        )
        settings = cursor.fetchone()
        two_factor_enabled = bool(settings and settings.get("two_factor"))

        if two_factor_enabled:
            # Generate and send 2FA code, no token yet
            code = str(random.randint(100000, 999999))
            cursor.execute(
                "DELETE FROM two_factor_codes WHERE user_id=%s AND used=0",
                (user["id"],)
            )
            cursor.execute(
                """
                INSERT INTO two_factor_codes(user_id, email, code, expires_at)
                VALUES(%s,%s,%s,DATE_ADD(NOW(), INTERVAL 10 MINUTE))
                """,
                (user["id"], user["email"], code)
            )
            conn.commit()

            try:
                email_service.send_two_factor_email(user["email"], code)
            except Exception as e:
                # FIX: surface mailer failure instead of pretending success.
                print("2FA email error:", e)
                return {
                    "success": False,
                    "message": "Could not send verification code. Please try again."
                }

            return {
                "success": True,
                "requires_2fa": True,
                "email": user["email"],
                "message": "Two-factor code sent to your email"
            }

        # =========================
        # VERIFIED → LOGIN SUCCESS
        # =========================
        token = generate_token(user)

        return {
            "success": True,
            "message": "Login successful",
            "token": token,
            "user": {
                "id": user["id"],
                "fullname": user["fullname"],
                "username": user["username"],
                "email": user["email"],
                "country": user.get("country"),
                "bio": user.get("bio", ""),
                "profile_picture": user.get("profile_picture"),
                "is_verified": user["is_verified"],
                "created_at": user["created_at"].isoformat() if user.get("created_at") and hasattr(user["created_at"], "isoformat") else None
            }
        }


# =========================
# VERIFY EMAIL CODE
# =========================
def verify_code(data):
    email = data.get("email")
    code = data.get("code")

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT users.id, users.email
            FROM users
            JOIN verification_codes ON users.email = verification_codes.email
            WHERE users.email=%s
              AND verification_codes.code=%s
              AND verification_codes.expires_at > NOW()
              AND verification_codes.is_used = 0
            """,
            (email, code)
        )
        user = cursor.fetchone()

        if not user:
            return {"success": False, "message": "Invalid or expired code"}

        cursor.execute("UPDATE users SET is_verified=1 WHERE id=%s", (user["id"],))
        cursor.execute(
            "UPDATE verification_codes SET is_used=1 WHERE email=%s AND code=%s",
            (email, code)
        )
        conn.commit()

        # Get updated user for token
        cursor.execute(
            """
            SELECT id, fullname, username, email, country, bio,
                   profile_picture, is_verified, created_at
            FROM users WHERE id=%s
            """,
            (user["id"],)
        )
        updated_user = cursor.fetchone()
        token = generate_token(updated_user)

        return {
            "success": True,
            "message": "Account verified successfully",
            "token": token,
            "user": {
                "id": updated_user["id"],
                "fullname": updated_user["fullname"],
                "username": updated_user["username"],
                "email": updated_user["email"],
                "country": updated_user.get("country"),
                "bio": updated_user.get("bio", ""),
                "profile_picture": updated_user.get("profile_picture"),
                "is_verified": updated_user["is_verified"],
                "created_at": updated_user["created_at"].isoformat() if updated_user.get("created_at") and hasattr(updated_user["created_at"], "isoformat") else None
            }
        }


# =========================
# TWO-FACTOR AUTHENTICATION
# =========================
def verify_two_factor_code(email, code):
    """Verify 2FA code and return user + token if valid."""
    email = (email or "").strip().lower()
    code = (code or "").strip()

    if not email or not code:
        return {"success": False, "message": "Email and code required"}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT c.user_id, u.id, u.fullname, u.username, u.email, u.country,
                   u.bio, u.profile_picture, u.is_verified, u.created_at
            FROM two_factor_codes c
            JOIN users u ON u.id = c.user_id
            WHERE c.email=%s AND c.code=%s
              AND c.used=0 AND c.expires_at > NOW()
            ORDER BY c.id DESC LIMIT 1
            """,
            (email, code)
        )
        row = cursor.fetchone()

        if not row:
            return {"success": False, "message": "Invalid or expired code"}

        cursor.execute(
            "UPDATE two_factor_codes SET used=1 WHERE email=%s AND code=%s",
            (email, code)
        )
        conn.commit()

        token = generate_token(row)

        return {
            "success": True,
            "message": "Verification successful",
            "token": token,
            "user": {
                "id": row["id"],
                "fullname": row["fullname"],
                "username": row["username"],
                "email": row["email"],
                "country": row.get("country"),
                "bio": row.get("bio", ""),
                "profile_picture": row.get("profile_picture"),
                "is_verified": row["is_verified"],
                "created_at": row["created_at"].isoformat() if row.get("created_at") and hasattr(row["created_at"], "isoformat") else None
            }
        }


def send_two_factor_code(user_id, email):
    """Standalone helper (used when resending 2FA code)."""
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "DELETE FROM two_factor_codes WHERE user_id=%s AND used=0",
            (user_id,)
        )
        code = str(random.randint(100000, 999999))
        cursor.execute(
            """
            INSERT INTO two_factor_codes(user_id, email, code, expires_at)
            VALUES(%s, %s, %s, DATE_ADD(NOW(), INTERVAL 10 MINUTE))
            """,
            (user_id, email, code)
        )
        conn.commit()

    try:
        email_service.send_two_factor_email(email, code)
    except Exception as e:
        print("2FA email error:", e)
        return {"success": False, "message": "Could not send verification code. Please try again."}

    return {"success": True, "message": "Verification code sent"}


# =========================
# RESET PASSWORD - SEND CODE
# =========================
def send_reset_code(data):
    email = (data.get("email") or "").strip().lower()

    if not EMAIL_REGEX.match(email):
        return {"success": False, "message": "Invalid email address"}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute("SELECT id FROM users WHERE email=%s", (email,))
        user = cursor.fetchone()

        if not user:
            return {"success": False, "message": "No account found with this email"}

        code = str(random.randint(100000, 999999))
        cursor.execute("DELETE FROM reset_pass WHERE user_id=%s", (user["id"],))
        cursor.execute(
            """
            INSERT INTO reset_pass(user_id, email, code, expires_at)
            VALUES(%s,%s,%s,DATE_ADD(NOW(), INTERVAL 10 MINUTE))
            """,
            (user["id"], email, code)
        )
        conn.commit()

        try:
            email_service.send_reset_password_email(email, code)
        except Exception as e:
            print("Email error:", e)
            return {"success": False, "message": "Could not send reset code. Please try again."}

        return {"success": True, "message": "Reset code sent to your email"}


# =========================
# RESET PASSWORD - CONFIRM
# =========================
def confirm_reset(data):
    email = (data.get("email") or "").strip().lower()
    code = (data.get("code") or "").strip()
    new_password = data.get("newPassword") or ""

    if not email or not code or not new_password:
        return {"success": False, "message": "All fields are required"}

    if len(new_password) < 6 or len(new_password) > 128:
        return {"success": False, "message": "Password must be 6–128 characters"}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT user_id FROM reset_pass
            WHERE email=%s AND code=%s AND used=0 AND expires_at > NOW()
            """,
            (email, code)
        )
        reset_record = cursor.fetchone()

        if not reset_record:
            return {"success": False, "message": "Invalid or expired code"}

        hashed = bcrypt.hashpw(new_password.encode(), bcrypt.gensalt()).decode()
        cursor.execute(
            "UPDATE users SET password=%s WHERE id=%s",
            (hashed, reset_record["user_id"])
        )
        cursor.execute(
            "UPDATE reset_pass SET used=1 WHERE email=%s AND code=%s",
            (email, code)
        )
        conn.commit()

        return {"success": True, "message": "Password reset successfully"}


# =========================
# RESEND VERIFICATION CODE
# =========================
def resend_verification_code(data):
    email = (data.get("email") or "").strip().lower()

    if not email:
        return {"success": False, "message": "Email is required"}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute("SELECT id, is_verified FROM users WHERE email=%s", (email,))
        user = cursor.fetchone()

        if not user:
            return {"success": False, "message": "No account found with this email"}

        if user["is_verified"]:
            return {"success": False, "message": "Account already verified. Please login."}

        code = str(random.randint(100000, 999999))
        cursor.execute("DELETE FROM verification_codes WHERE email=%s", (email,))
        cursor.execute(
            """
            INSERT INTO verification_codes(email, code, expires_at)
            VALUES(%s,%s,DATE_ADD(NOW(), INTERVAL 10 MINUTE))
            """,
            (email, code)
        )
        conn.commit()

        try:
            email_service.send_verification_email(email, code)
        except Exception as e:
            print("Email error:", e)
            return {"success": False, "message": "Could not send verification code. Please try again."}

        return {"success": True, "message": "New verification code sent to your email"}


# =========================
# GET PROFILE
# =========================
def get_profile_data(user_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, fullname, username, email, bio, country,
                   profile_picture, is_verified, created_at
            FROM users WHERE id=%s
            """,
            (user_id,)
        )
        user = cursor.fetchone()

        if not user:
            return {"success": False, "message": "User not found"}

        return {
            "success": True,
            "id": user["id"],
            "fullname": user["fullname"],
            "username": user["username"],
            "email": user["email"],
            "bio": user.get("bio", ""),
            "country": user.get("country", ""),
            "profile_picture": user.get("profile_picture"),
            "is_verified": user["is_verified"],
            "created_at": user["created_at"].isoformat() if user.get("created_at") and hasattr(user["created_at"], "isoformat") else None
        }


# =========================
# UPDATE PROFILE
# =========================
def update_profile_data(user_id, data):
    fullname = (data.get("fullname") or "").strip()
    username = (data.get("username") or "").strip().lower()
    bio = data.get("bio")

    if not fullname or not username:
        return {"success": False, "message": "Full name and username are required"}

    if len(fullname) < 4 or len(fullname) > 20 or not NAME_REGEX.match(fullname):
        return {"success": False, "message": "Full name must be 4–20 letters only"}

    if not USERNAME_REGEX.match(username):
        return {"success": False, "message": "Username must be 4–16 lowercase letters, numbers, _ or ."}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT id FROM users WHERE username=%s AND id != %s",
            (username, user_id)
        )
        if cursor.fetchone():
            return {"success": False, "message": "Username already taken"}

        cursor.execute(
            "UPDATE users SET fullname=%s, username=%s, bio=%s WHERE id=%s",
            (fullname, username, bio, user_id)
        )
        conn.commit()

        return {"success": True, "message": "Profile updated successfully"}


# =========================
# UPLOAD PROFILE PICTURE
# =========================
def upload_profile_picture_service(user_id, file):
    if not file or file.filename == "":
        return {"success": False, "message": "No file selected"}

    if not allowed_file(file.filename):
        return {"success": False, "message": "File type not allowed. Use PNG, JPG, JPEG, GIF, or WEBP"}

    ext = file.filename.rsplit(".", 1)[1].lower()
    filename = f"{user_id}_{datetime.now().strftime('%Y%m%d%H%M%S')}.{ext}"

    picture_path = storage.save(file, "profile_pictures", filename)

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "UPDATE users SET profile_picture=%s WHERE id=%s",
            (picture_path, user_id)
        )
        conn.commit()

    return {
        "success": True,
        "message": "Profile picture uploaded successfully",
        "profile_picture": picture_path
    }


# =========================
# GET USER BY ID
# =========================
def get_user_by_id_service(user_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, fullname, username, email, bio, country,
                   profile_picture, is_verified, created_at
            FROM users WHERE id=%s
            """,
            (user_id,)
        )
        user = cursor.fetchone()

        if not user:
            return {"success": False, "message": "User not found"}

        return {
            "success": True,
            "user": {
                "id": user["id"],
                "fullname": user["fullname"],
                "username": user["username"],
                "email": user["email"],
                "bio": user.get("bio", ""),
                "country": user.get("country", ""),
                "profile_picture": user.get("profile_picture"),
                "is_verified": user["is_verified"],
                "created_at": user["created_at"].isoformat() if user.get("created_at") and hasattr(user["created_at"], "isoformat") else None
            }
        }


# =========================
# LIKES STATS (for current user)
# =========================
def _format_likes(num):
    if num >= 1000000:
        return f"{num / 1000000:.1f}M"
    elif num >= 1000:
        return f"{num / 1000:.1f}K"
    return str(num)


def get_user_likes_stats_service(user_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*) as total_likes
            FROM likes l
            JOIN updates s ON l.story_id = s.id
            WHERE s.user_id = %s
            """,
            (user_id,)
        )
        result = cursor.fetchone()
        total_likes = result["total_likes"] if result else 0

        cursor.execute("SELECT country FROM users WHERE id=%s", (user_id,))
        user = cursor.fetchone()
        country = user.get("country", "") if user else ""

        cursor.execute(
            """
            SELECT u.id, COUNT(l.id) as total_likes, @rownum := @rownum + 1 as position
            FROM users u
            CROSS JOIN (SELECT @rownum := 0) r
            LEFT JOIN updates s ON u.id = s.user_id
            LEFT JOIN likes l ON s.id = l.story_id
            GROUP BY u.id
            ORDER BY total_likes DESC
            LIMIT 35
            """
        )
        rankings = cursor.fetchall()
        position = None
        for rank in rankings:
            if rank["id"] == user_id:
                position = rank["position"]
                break

        return {
            "success": True,
            "total_likes": total_likes,
            "total_likes_formatted": _format_likes(total_likes),
            "country": country,
            "position": position
        }


def get_likes_stats_service(user_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*) as total_likes
            FROM likes l
            JOIN updates s ON l.story_id = s.id
            WHERE s.user_id = %s
            """,
            (user_id,)
        )
        result = cursor.fetchone()
        total_likes = result["total_likes"] if result else 0

        cursor.execute(
            """
            SELECT COUNT(*) as today_likes
            FROM likes l
            JOIN updates s ON l.story_id = s.id
            WHERE s.user_id = %s AND DATE(l.created_at) = CURDATE()
            """,
            (user_id,)
        )
        today_result = cursor.fetchone()
        today_likes = today_result["today_likes"] if today_result else 0

        cursor.execute("SELECT country FROM users WHERE id=%s", (user_id,))
        user = cursor.fetchone()
        country = user.get("country", "") if user else ""

        cursor.execute(
            """
            SELECT u.id, COUNT(l.id) as total_likes, @rownum := @rownum + 1 as position
            FROM users u
            CROSS JOIN (SELECT @rownum := 0) r
            LEFT JOIN updates s ON u.id = s.user_id
            LEFT JOIN likes l ON s.id = l.story_id
            GROUP BY u.id
            ORDER BY total_likes DESC
            LIMIT 35
            """
        )
        rankings = cursor.fetchall()
        user_position = None
        for rank in rankings:
            if rank["id"] == user_id:
                user_position = rank["position"]
                break

        country_position = None
        if country:
            cursor.execute(
                """
                SELECT u.id, COUNT(l.id) as total_likes, @rownum := @rownum + 1 as position
                FROM users u
                CROSS JOIN (SELECT @rownum := 0) r
                LEFT JOIN updates s ON u.id = s.user_id
                LEFT JOIN likes l ON s.id = l.story_id
                WHERE u.country = %s
                GROUP BY u.id
                ORDER BY total_likes DESC
                LIMIT 35
                """,
                (country,)
            )
            country_rankings = cursor.fetchall()
            for rank in country_rankings:
                if rank["id"] == user_id:
                    country_position = rank["position"]
                    break

        return {
            "success": True,
            "user_id": user_id,
            "total_likes": total_likes,
            "total_likes_formatted": _format_likes(total_likes),
            "today_likes": today_likes,
            "today_likes_formatted": f"+{_format_likes(today_likes)}",
            "country": country,
            "user_position": user_position,
            "country_position": country_position if country else None
        }


# =========================
# GET LIKES RECENT
# =========================
def get_likes_recent_service(user_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT DISTINCT u.id, u.fullname, u.username, u.profile_picture, l.created_at
            FROM likes l
            JOIN updates s ON l.story_id = s.id
            JOIN users u ON l.user_id = u.id
            WHERE s.user_id = %s
            ORDER BY l.created_at DESC
            LIMIT 50
            """,
            (user_id,)
        )
        users = cursor.fetchall()

        return {
            "success": True,
            "users": [
                {
                    "id": u["id"],
                    "fullname": u["fullname"],
                    "username": u["username"],
                    "profile_picture": u.get("profile_picture"),
                    "liked_at": u["created_at"].isoformat() if u.get("created_at") and hasattr(u["created_at"], "isoformat") else None
                }
                for u in users
            ]
        }


# =========================
# GET COUNTRY TOP USERS
# =========================
def get_country_top_users_service(country_code, limit=35):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT u.id, u.fullname, u.username, u.profile_picture, u.country,
                   COUNT(l.id) as like_count
            FROM users u
            LEFT JOIN updates s ON u.id = s.user_id
            LEFT JOIN likes l ON s.id = l.story_id
            WHERE u.country = %s
            GROUP BY u.id
            ORDER BY like_count DESC
            LIMIT %s
            """,
            (country_code, limit)
        )
        users = cursor.fetchall()

        return {
            "success": True,
            "users": [
                {
                    "id": u["id"],
                    "fullname": u["fullname"],
                    "username": u["username"],
                    "profile_picture": u.get("profile_picture"),
                    "country": u.get("country"),
                    "like_count": u["like_count"] or 0
                }
                for u in users
            ],
            "country": country_code
        }


# =========================
# GET COUNTRIES
# =========================
def get_countries_service():
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT country as code, COUNT(*) as user_count
            FROM users
            WHERE country IS NOT NULL AND country != ''
            GROUP BY country
            ORDER BY user_count DESC
            """
        )
        results = cursor.fetchall()

        countries = [
            {
                "code": row["code"],
                "name": row["code"],
                "user_count": row["user_count"]
            }
            for row in results
        ]

        return {"success": True, "countries": countries}


# =========================
# FOLLOW
# =========================
def follow_user_service(follower_id, following_id):
    if follower_id == following_id:
        return {"success": False, "message": "You cannot follow yourself"}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT id FROM followers WHERE follower_id=%s AND following_id=%s",
            (follower_id, following_id)
        )
        if cursor.fetchone():
            return {"success": False, "message": "Already following this user"}

        cursor.execute(
            "INSERT INTO followers (follower_id, following_id) VALUES (%s, %s)",
            (follower_id, following_id)
        )
        conn.commit()

        return {"success": True, "message": "Followed successfully"}


def unfollow_user_service(follower_id, following_id):
    if follower_id == following_id:
        return {"success": False, "message": "You cannot unfollow yourself"}

    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT id FROM followers WHERE follower_id=%s AND following_id=%s",
            (follower_id, following_id)
        )
        if not cursor.fetchone():
            return {"success": False, "message": "You are not following this user"}

        cursor.execute(
            "DELETE FROM followers WHERE follower_id=%s AND following_id=%s",
            (follower_id, following_id)
        )
        conn.commit()

        return {"success": True, "message": "Unfollowed successfully"}


def get_followers_service(user_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT u.id, u.fullname, u.username, u.profile_picture
            FROM followers f
            JOIN users u ON f.follower_id = u.id
            WHERE f.following_id = %s
            ORDER BY f.created_at DESC
            """,
            (user_id,)
        )
        followers = cursor.fetchall()

        return {"success": True, "users": followers}


def check_following_service(follower_id, following_id):
    conn = db.get_connection()
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT id FROM followers WHERE follower_id=%s AND following_id=%s",
            (follower_id, following_id)
        )
        is_following = cursor.fetchone() is not None

        return {"success": True, "is_following": is_following} 