"""
app_config_routes.py  --  GET /api/app-config?platform=android&version=0.1.0

Compares the version the app sends (it comes from js/app-version.js) with the newest
version the server knows, and tells the app where to send people to update.

Newest version = APP_LATEST_VERSION if set, otherwise the newest APK row of the existing
app_versions table (the same table the admin "upload a new version" page fills).

Environment variables (all optional):
  APP_UPDATE_ENABLED   "1" (default) = on, "0" = switch the whole feature off
  APP_LATEST_VERSION   overrides the version taken from app_versions, e.g. "1.4.0"
  APP_UPDATE_URL       where the Update button goes: your website download page, or later the
                       Google Play link. Default: <this server>/download/apk
  APP_STORE_URL        older name for APP_UPDATE_URL (still read if APP_UPDATE_URL is empty)
"""
import os
from flask import Blueprint, request, jsonify
from models.db import db

app_config_bp = Blueprint("app_config", __name__, url_prefix="/api")


def _parts(v):
    out = []
    for p in str(v or "").strip().lstrip("vV").split("."):
        digits = "".join(ch for ch in p if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return (out + [0, 0, 0])[:3]


def _level(latest, current):
    """'major' | 'minor' | 'patch' | '' when latest is not newer than current."""
    a, b = _parts(latest), _parts(current)
    if a[0] != b[0]:
        return "major" if a[0] > b[0] else ""
    if a[1] != b[1]:
        return "minor" if a[1] > b[1] else ""
    return "patch" if a[2] > b[2] else ""


def _latest_from_db():
    """Newest APK row of app_versions -> version string, or '' on any problem."""
    conn = None
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT version
                FROM app_versions
                WHERE UPPER(file_type) = 'APK'
                ORDER BY release_date DESC, id DESC
                LIMIT 1
            """)
            row = cursor.fetchone()
            if row:
                return (row.get("version") or "").strip()
    except Exception as e:
        print(f"app-config: could not read app_versions ({e})")
    finally:
        if conn is not None:
            try:
                db.return_connection(conn)
            except Exception:
                pass
    return ""


@app_config_bp.route("/app-config", methods=["GET"])
def app_config():
    enabled = os.environ.get("APP_UPDATE_ENABLED", "1").strip() != "0"
    base = {"success": True, "enabled": enabled, "update_available": False,
            "level": "", "latest_version": "", "update_url": ""}
    if not enabled:
        return jsonify(base), 200

    latest = (os.environ.get("APP_LATEST_VERSION") or "").strip() or _latest_from_db()
    url = ((os.environ.get("APP_UPDATE_URL") or os.environ.get("APP_STORE_URL") or "").strip()
           or request.url_root.rstrip("/") + "/download/apk")
    current = (request.args.get("version") or "").strip()

    level = _level(latest, current) if (latest and current) else ""   # unknown version: say nothing
    base.update({"latest_version": latest, "update_url": url,
                 "level": level, "update_available": bool(level)})
    return jsonify(base), 200