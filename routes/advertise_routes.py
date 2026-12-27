"""Advertiser routes (account, ads, wallet, history).

The routes live in the modules imported below; importing them registers them on advertise_bp.
"""

from routes.advertise_common import advertise_bp  # noqa: F401

from routes import advertise_common, advertise_account, advertise_history, advertise_ads, advertise_wallet  # noqa: F401

__all__ = ["advertise_bp"]
