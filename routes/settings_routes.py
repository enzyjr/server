"""Settings routes (profile, preferences, account).

The routes live in the modules imported below; importing them registers them on settings_bp.
"""

from routes.settings_common import settings_bp  # noqa: F401

from routes import settings_common, settings_profile, settings_preferences, settings_account  # noqa: F401

__all__ = ["settings_bp"]
