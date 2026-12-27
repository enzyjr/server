"""
config.py  --  every setting of the server, read from environment variables.

  * Termux / local:  put the values in a file called  .env  next to this file (see .env.example).
                     It is read once at start-up. Real environment variables always win over .env.
  * Render:          set the same names in the service's  Environment  tab. There is no .env there.

No password, key or token is written in this file.
"""
import os
import secrets

_HERE = os.path.dirname(os.path.abspath(__file__))


# ---------------------------------------------------------
# tiny .env reader (no extra package needed)
# ---------------------------------------------------------
def _load_dotenv(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw in fh:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                if line.lower().startswith("export "):
                    line = line[7:].strip()
                key, _, val = line.partition("=")
                key, val = key.strip(), val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                    val = val[1:-1]
                if key and key not in os.environ:
                    os.environ[key] = val
    except FileNotFoundError:
        pass
    except Exception as e:                       # a broken .env must never stop the server silently
        print(f"config: could not read {path}: {e}")


_load_dotenv(os.path.join(_HERE, ".env"))


def _env(name, default=""):
    v = os.environ.get(name)
    if v is not None:
        v = v.strip()      # a space pasted at the start or end of a value must not break host names, keys, urls
    return default if v is None or v == "" else v


def _env_int(name, default):
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_bool(name, default=False):
    return _env(name, "1" if default else "0").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------
# WHERE ARE WE RUNNING
# ---------------------------------------------------------
# Render sets RENDER=true on every service. APP_ENV=production forces production mode anywhere.
IS_PRODUCTION = bool(os.environ.get("RENDER")) or _env("APP_ENV").lower() == "production"
DEBUG = _env_bool("DEBUG", not IS_PRODUCTION)
PORT = _env_int("PORT", 5000)                     # Render provides PORT
TRUST_PROXY = _env_bool("TRUST_PROXY", IS_PRODUCTION)   # on Render: trust X-Forwarded-* headers

# ---------------------------------------------------------
# DATABASE   (MariaDB in Termux, TiDB Cloud on Render)
# ---------------------------------------------------------
DB_HOST = _env("DB_HOST", "127.0.0.1")
DB_PORT = _env_int("DB_PORT", 3306)               # TiDB Cloud uses 4000
DB_USER = _env("DB_USER")
DB_PASSWORD = _env("DB_PASSWORD")
DB_NAME = _env("DB_NAME", "app_db")
DB_SSL = _env_bool("DB_SSL", False)               # TiDB Cloud needs 1
DB_SSL_CA = _env("DB_SSL_CA")                     # optional path to a CA file; empty = system CA list

DB_POOL_SIZE = _env_int("DB_POOL_SIZE", 5)
DB_POOL_RECYCLE = 3600

# ---------------------------------------------------------
# SECRET KEYS
# ---------------------------------------------------------
def _dev_secret(name):
    """Local runs only: a random key kept in .local_secret_<name> so logins survive a restart."""
    path = os.path.join(_HERE, f".local_secret_{name}")
    try:
        with open(path, "r") as fh:
            v = fh.read().strip()
            if v:
                return v
    except FileNotFoundError:
        pass
    v = secrets.token_hex(32)
    try:
        with open(path, "w") as fh:
            fh.write(v)
    except Exception:
        pass
    return v


def _secret(name):
    v = _env(name)
    if v:
        return v
    if IS_PRODUCTION:
        raise RuntimeError(f"{name} is not set. Add it in the Render Environment tab.")
    print(f"config: {name} not set, using a random local key (set it in .env to keep one fixed key)")
    return _dev_secret(name)


SECRET_KEY = _secret("SECRET_KEY")
JWT_SECRET_KEY = _secret("JWT_SECRET_KEY")

JWT_ACCESS_TOKEN_EXPIRES = 86400 * 30
JWT_TOKEN_LOCATION = ['headers']
JWT_HEADER_NAME = 'Authorization'
JWT_HEADER_TYPE = 'Bearer'

# ---------------------------------------------------------
# MAIL
# ---------------------------------------------------------
MAIL_SERVER = _env("MAIL_SERVER", "smtp.gmail.com")
MAIL_PORT = _env_int("MAIL_PORT", 587)
MAIL_USE_TLS = _env_bool("MAIL_USE_TLS", True)
MAIL_USERNAME = _env("MAIL_USERNAME")
MAIL_PASSWORD = _env("MAIL_PASSWORD")
MAIL_DEFAULT_SENDER = _env("MAIL_DEFAULT_SENDER", MAIL_USERNAME)
BREVO_API_KEY = _env("BREVO_API_KEY")             # set on Render: sends email over HTTPS (SMTP ports are blocked there)

# ---------------------------------------------------------
# STRIPE
# ---------------------------------------------------------
STRIPE_SECRET_KEY = _env("STRIPE_SECRET_KEY")
STRIPE_WEBHOOK_SECRET = _env("STRIPE_WEBHOOK_SECRET")
STRIPE_CURRENCY = _env("STRIPE_CURRENCY", "usd")

# ---------------------------------------------------------
# URLS
# ---------------------------------------------------------
FRONTEND_URL = _env("FRONTEND_URL", "" if IS_PRODUCTION else "http://localhost:8080")   # the advertiser website; Stripe returns the buyer here
if IS_PRODUCTION and not FRONTEND_URL:
    print("WARNING: FRONTEND_URL is not set - Stripe top-ups cannot send the advertiser back to the website", flush=True)
# Public address of THIS server (used when the server has to write a full link, e.g. in emails).
# Empty = use the address the request came in on.
PUBLIC_BASE_URL = _env("PUBLIC_BASE_URL").rstrip("/")
# Comma separated list of allowed web origins. "*" = any (fine for Termux, tighten it on Render).
CORS_ORIGINS = [o.strip() for o in _env("CORS_ORIGINS", "*").split(",") if o.strip()]

# ---------------------------------------------------------
# FILE STORAGE   (see services/storage_service.py)
#   local       -> server/static/uploads/...   (Termux)
#   cloudinary  -> Cloudinary                   (Render)
#   empty       -> cloudinary when CLOUDINARY_URL is set, otherwise local
# ---------------------------------------------------------
# lazy (default): a table is created the first time it is needed; all: create everything at start; off
AUTO_CREATE_TABLES = (_env("AUTO_CREATE_TABLES") or "lazy").lower()

STORAGE_BACKEND = _env("STORAGE_BACKEND").lower()
CLOUDINARY_URL = _env("CLOUDINARY_URL")           # cloudinary://API_KEY:API_SECRET@CLOUD_NAME
CLOUDINARY_FOLDER = _env("CLOUDINARY_FOLDER", "app")

# ---------------------------------------------------------
# WALLET
# ---------------------------------------------------------
MIN_TOPUP_CENTS = 100
MAX_TOPUP_CENTS = _env_int("MAX_TOPUP_CENTS", 100000)   # one top-up cannot exceed this (default $1,000)

# ---------------------------------------------------------
# CAMPAIGN
# ---------------------------------------------------------
CAMPAIGN_MAX_DAYS = 30
CAMPAIGN_MIN_DAYS = 1

# ---------------------------------------------------------
# AD SERVING
# ---------------------------------------------------------
MAX_ADS_PER_FEED       = 6     # hard ceiling per feed response
MAX_SAME_AD_PER_FEED   = 2     # same campaign may appear at most twice per feed
AD_FREQ_WINDOW_MINUTES = 1
AD_FREQ_MAX_IN_WINDOW  = 5

# ---------------------------------------------------------
# VIDEO UPLOADS (unused now - kept so imports don't break)
# ---------------------------------------------------------
AD_VIDEO_MAX_BYTES    = 30 * 1024 * 1024
AD_VIDEO_ALLOWED_EXT  = {"mp4", "webm"}
AD_VIDEO_ALLOWED_MIME = {
    "video/mp4",
    "video/webm",
    "video/quicktime",
    "application/octet-stream",
}
