"""Update routes (feed, upload, actions, comments, ads).

The routes live in the modules imported below; importing them registers them on update_bp.
"""

from routes.update_common import update_bp  # noqa: F401

from routes import update_common, update_create, update_sounds, update_feed, update_actions, update_ads, update_comments  # noqa: F401

__all__ = ["update_bp"]
