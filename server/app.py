from flask import Flask, jsonify, send_from_directory, request, redirect
from flask_cors import CORS
from flask_mail import Mail
from flask_socketio import SocketIO
import os
import atexit
import eventlet

# Import config
import config

# Import routes
from legal_api import legal_api
from routes.auth_routes import auth_bp
from routes.profile_routes import profile_bp
from routes.notification_routes import notification_bp
from routes.app_config_routes import app_config_bp 
from routes.user_routes import user_bp
from routes.landing_routes import landing_bp, direct_download_bp   # <-- NEW
from routes.update_routes import update_bp
from routes.admin_routes import admin_bp
from routes.advertise_routes import advertise_bp
from routes.likes_routes import likes_bp
from routes.cloud_routes import cloud_bp
from routes.settings_routes import settings_bp
from routes.messages_routes import messages_bp, init_socketio
from routes.account_routes import account_bp 

# Import services
import services.email_service as email_service
from models.db import db

# Initialize Flask app
app = Flask(__name__, static_folder='static')
app.config.from_object(config)

# Behind Render's proxy the app must trust the forwarded https/host headers,
# otherwise links built from the request (e.g. /download/apk) come out as http://
if getattr(config, "TRUST_PROXY", False):
    from werkzeug.middleware.proxy_fix import ProxyFix
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

# Upload folders are created by the storage layer, and only when files are kept on local disk
import services.storage_service as storage
storage.init_local_dirs()

# Tables: rename the old "update" tables once and create what is missing (see models/auto_tables.py)
try:
    from models import auto_tables
    _boot_conn = db.get_connection()
    try:
        auto_tables.startup(_boot_conn)
    finally:
        db.return_connection(_boot_conn)
except Exception as _e:
    print(f"[tables] start-up check skipped: {_e}", flush=True)

# ==========================================
# RATE LIMIT on sign-in / code endpoints (see services/rate_limit.py)
# ==========================================
import services.rate_limit as rate_limit

@app.before_request
def _limit_sensitive_requests():
    if request.method != "POST":
        return None
    hit = rate_limit.check_request(request.method, request.path, request.remote_addr or "?")
    if hit:
        print(f"[rate-limit] {hit} refused {request.remote_addr} {request.path}", flush=True)
        resp = jsonify({"success": False, "message": "Too many attempts. Please wait a few minutes and try again."})
        resp.status_code = 429
        resp.headers["Retry-After"] = "600"
        return resp
    return None

# ==========================================
# CORS CONFIGURATION
# ==========================================

CORS(app,
     supports_credentials=True,
     origins=config.CORS_ORIGINS,
     allow_headers=["Content-Type", "Authorization", "Accept"],
     methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
     max_age=86400)   # the phone remembers the CORS check for a day instead of asking before every call

# ==========================================
# SOCKET.IO CONFIGURATION
# ==========================================

socketio = SocketIO(
    app,
    cors_allowed_origins="*",
    async_mode='eventlet',
    ping_timeout=60,
    ping_interval=25,
    logger=config.DEBUG,
    engineio_logger=config.DEBUG
)

# ==========================================
# MAIL CONFIGURATION
# ==========================================

mail = Mail(app)
email_service.init_mail(mail)

# ==========================================
# REGISTER BLUEPRINTS
# ==========================================
app.register_blueprint(legal_api)
app.register_blueprint(auth_bp)
app.register_blueprint(profile_bp)
app.register_blueprint(user_bp)
app.register_blueprint(app_config_bp) 
app.register_blueprint(update_bp)
app.register_blueprint(likes_bp)
app.register_blueprint(cloud_bp)
app.register_blueprint(notification_bp)
app.register_blueprint(admin_bp)
app.register_blueprint(advertise_bp)
app.register_blueprint(landing_bp)
app.register_blueprint(direct_download_bp)   # <-- NEW: /download/apk, /download/ipa, ...
app.register_blueprint(settings_bp)
app.register_blueprint(messages_bp)
app.register_blueprint(account_bp) 

# ==========================================
# INITIALIZE MESSAGES WITH SOCKET.IO
# ==========================================

init_socketio(socketio)

# ==========================================
# STATIC FILE SERVING
# ==========================================

@app.route('/static/uploads/<path:filename>')
def serve_upload(filename):
    """Serve uploaded files from static/uploads directory"""
    return send_from_directory('static/uploads', filename)


# ==========================================
# SERVE HOME.HTML AT /home.html (safety)
# ==========================================
# If you keep home.html in the project root next to app.py, this
# makes /home.html serve it directly. Otherwise, the existing
# static file serving of your site already covers it — this is a
# safety net so redirects to "home.html" never 404.
@app.route('/home.html', methods=['GET'])
def serve_home_page():
    """Serve the home page file for /home.html."""
    # Try the project root first, then static/
    for candidate in (
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'home.html'),
        os.path.join(app.static_folder, 'home.html'),
    ):
        if os.path.isfile(candidate):
            return send_from_directory(os.path.dirname(candidate),
                                       os.path.basename(candidate))
    # Fallback: hand off to the API health message
    return jsonify({
        "success": True,
        "message": "Home page not found on server",
        "hint": "Place home.html at project root or in static/."
    }), 200


# ==========================================
# HEALTH CHECK ROUTE
# ==========================================

@app.route("/", methods=["GET"])
def home():
    return {
        "message": "App API is running",
        "status": "healthy",
        "socketio": "enabled"
    }, 200


def _db_status():
    conn = None
    try:
        conn = db.get_connection()
        return "connected" if conn else "disconnected"
    except Exception:
        return "disconnected"
    finally:
        if conn is not None:
            db.return_connection(conn)


@app.route("/health", methods=["GET"])
def health_check():
    """Health check endpoint"""
    return {
        "status": "healthy",
        "database": _db_status(),
        "socketio": "running"
    }, 200


# ==========================================
# ERROR HANDLERS
# ==========================================

@app.errorhandler(404)
def not_found(error):
    # Anything under /download that slipped through → home.html
    if request.path.startswith('/download'):
        return redirect('home.html', code=302)
    return jsonify({"success": False, "message": "Endpoint not found"}), 404


@app.errorhandler(500)
def internal_error(error):
    return jsonify({"success": False, "message": "Internal server error"}), 500


# ==========================================
# CLEANUP ON SHUTDOWN
# ==========================================

@atexit.register
def cleanup():
    """Clean up connections on shutdown"""
    try:
        db.close()
        print("✅ Database connection closed")
    except Exception as e:
        print(f"Error closing database: {e}")


# ==========================================
# MAIN ENTRY POINT
# ==========================================

if __name__ == "__main__":
    print("=" * 50)
    print("🚀 Starting Flask Server with Socket.IO")
    print(f"📡 Server running on: http://0.0.0.0:{config.PORT}")
    print(f"🔌 Socket.IO enabled on: ws://0.0.0.0:{config.PORT}")
    print("=" * 50)

    socketio.run(
        app,
        host="0.0.0.0",
        port=config.PORT,
        debug=config.DEBUG,
        allow_unsafe_werkzeug=True
    ) 