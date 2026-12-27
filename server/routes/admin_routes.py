"""Admin routes (auth, users, content, advertisers, overview, reports, details, appeals).

The routes live in the modules imported below; importing them registers them on admin_bp.
"""

from routes.admin_common import admin_bp  # noqa: F401

from routes import admin_common, admin_auth, admin_users, admin_content, admin_advertisers, admin_overview, admin_reports, admin_details, admin_appeals  # noqa: F401

__all__ = ["admin_bp"]
