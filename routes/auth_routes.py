# auth_routes.py
from flask import Blueprint
from controllers.auth_controller import (
    signup,
    login,
    verify_email,
    reset_password,
    confirm_reset_password,
    get_account,
    update_account,
    resend_verification,
    get_profile,
    update_profile,
    upload_profile_picture,
    get_user_likes_stats,
    verify_two_factor,
    check_username,
    resend_two_factor,
)

auth_bp = Blueprint("auth", __name__)

# ==========================================
# AUTHENTICATION
# ==========================================
auth_bp.route("/signup", methods=["POST"])(signup)
auth_bp.route("/login", methods=["POST"])(login)
auth_bp.route("/verify-email", methods=["POST"])(verify_email)
auth_bp.route("/verify-2fa", methods=["POST"])(verify_two_factor)
auth_bp.route("/resend-2fa", methods=["POST"])(resend_two_factor)
auth_bp.route("/check-username", methods=["GET"])(check_username)
auth_bp.route("/reset-password", methods=["POST"])(reset_password)
auth_bp.route("/reset-password/confirm", methods=["POST"])(confirm_reset_password)

# ==========================================
# ACCOUNT
# ==========================================
auth_bp.route("/account", methods=["GET"])(get_account)
auth_bp.route("/account/update", methods=["PUT"])(update_account)
auth_bp.route("/resend-verification", methods=["POST"])(resend_verification)

# ==========================================
# PROFILE (no /api prefix — distinct from /api/profile in profile_bp)
# ==========================================
auth_bp.route("/profile", methods=["GET"])(get_profile)
auth_bp.route("/profile", methods=["PUT"])(update_profile)
auth_bp.route("/profile/picture", methods=["POST"])(upload_profile_picture)

# ==========================================
# UNIQUE ROUTES
# ==========================================
# /likes/user/<id> is defined nowhere else — safe to keep.
auth_bp.route("/likes/user/<int:user_id>", methods=["GET"])(get_user_likes_stats)

# ==========================================
# REMOVED — these were shadowing the ban-aware routes
# ==========================================
# Because auth_bp is registered FIRST in app.py, its handlers silently
# won for every URL below, which means the ban-aware versions in
# user_routes.py and likes_routes.py were NEVER hit. Removing them
# lets Flask fall through to the correct handlers.
#
#   /users/<int:user_id>            → user_bp.get_user_by_id
#   /users/follow                   → user_bp.follow_user
#   /users/unfollow                 → user_bp.unfollow_user
#   /users/<int:user_id>/followers  → user_bp.get_followers
#   /users/following/<int:user_id>  → user_bp.check_following
#   /likes/stats                    → likes_bp.get_likes_stats
#   /likes/recent                   → likes_bp.get_recent_likes
#   /likes/country/top              → likes_bp.get_country_top_likes
#   /countries                      → likes_bp.get_countries