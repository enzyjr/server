"""
storage_service.py  --  the ONE place that saves, deletes and locates uploaded files.

Two backends, chosen by settings (see config.py / .env):
  local       files live in  server/static/uploads/<folder>/<name>       (Termux)
              the value stored in the database is  /static/uploads/<folder>/<name>
  cloudinary  files live in Cloudinary                                    (Render)
              the value stored in the database is the full https link

Choice:  STORAGE_BACKEND=local|cloudinary,  or empty = cloudinary when CLOUDINARY_URL is set, else local.

Every upload / delete in the server goes through  save()  /  save_bytes()  /  delete().
"""
import io
import os
import re
import tempfile
import uuid
from urllib.parse import urlparse, unquote

from werkzeug.utils import secure_filename

import config

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UPLOAD_ROOT = os.path.join(SERVER_DIR, "static", "uploads")
URL_PREFIX = "/static/uploads"

# folders the app uses (created on start when files are kept locally)
KNOWN_FOLDERS = (
    "profile_pictures", "story_pictures", "story_sounds", "reply_pictures", "cloud_pictures",
    "ad_banners", "ad_videos", "versions", "feedback_images", "messages", "position_cards",
)

_IMAGE_EXT = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "heic", "heif", "avif"}
_VIDEO_EXT = {"mp3", "wav", "m4a", "aac", "ogg", "oga", "flac", "mp4", "webm", "mov", "m4v", "3gp"}   # Cloudinary files audio under "video"
_FOLDER_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_CLD_URL_RE = re.compile(r"res\.cloudinary\.com/[^/]+/(image|video|raw)/upload/(.+)$")
_VERSION_SEG_RE = re.compile(r"^v\d+$")
_LARGE_UPLOAD_BYTES = 20 * 1024 * 1024

_cloudinary = None          # the SDK module once configured


# ---------------------------------------------------------
# backend choice
# ---------------------------------------------------------
def backend():
    b = (config.STORAGE_BACKEND or "").lower()
    if b in ("local", "cloudinary"):
        return b
    return "cloudinary" if config.CLOUDINARY_URL else "local"


def is_local():
    return backend() == "local"


def init_local_dirs():
    """Create the upload folders. Does nothing when files are kept in Cloudinary."""
    if not is_local():
        print("storage: Cloudinary")
        return
    for f in KNOWN_FOLDERS:
        os.makedirs(os.path.join(UPLOAD_ROOT, f), exist_ok=True)
    if getattr(config, "IS_PRODUCTION", False):
        print("storage: WARNING files are on local disk; Render deletes them on every deploy. "
              "Set CLOUDINARY_URL to keep uploads.")
    else:
        print("storage: local disk (server/static/uploads)")


def _cloud():
    """Import and configure the Cloudinary SDK once."""
    global _cloudinary
    if _cloudinary is not None:
        return _cloudinary
    if not config.CLOUDINARY_URL:
        raise RuntimeError("CLOUDINARY_URL is not set (cloudinary://API_KEY:API_SECRET@CLOUD_NAME).")
    try:
        import cloudinary
        import cloudinary.uploader
    except ImportError:
        raise RuntimeError("The 'cloudinary' package is missing. Add it to requirements.txt and install it.")
    u = urlparse(config.CLOUDINARY_URL)
    if u.scheme != "cloudinary" or not u.hostname or not u.username or not u.password:
        raise RuntimeError("CLOUDINARY_URL must look like cloudinary://API_KEY:API_SECRET@CLOUD_NAME")
    cloudinary.config(cloud_name=u.hostname, api_key=unquote(u.username),
                      api_secret=unquote(u.password), secure=True)
    _cloudinary = cloudinary
    return cloudinary


# ---------------------------------------------------------
# helpers
# ---------------------------------------------------------
def _check_folder(folder):
    if not folder or not _FOLDER_RE.match(folder):
        raise ValueError(f"bad upload folder: {folder!r}")
    return folder


def _clean_name(filename):
    name = secure_filename(filename or "")
    if not name:
        raise ValueError("empty file name")
    return name


def _ext(name):
    return name.rsplit(".", 1)[1].lower() if "." in name else ""


def _resource_type(name):
    e = _ext(name)
    if e in _IMAGE_EXT:
        return "image"
    if e in _VIDEO_EXT:
        return "video"
    return "raw"


def _read_all(src):
    """bytes from bytes / werkzeug FileStorage / file-like"""
    if isinstance(src, (bytes, bytearray)):
        return bytes(src)
    stream = getattr(src, "stream", src)
    try:
        stream.seek(0)
    except Exception:
        pass
    data = stream.read()
    try:
        stream.seek(0)
    except Exception:
        pass
    return data


# ---------------------------------------------------------
# save
# ---------------------------------------------------------
def save(src, folder, filename):
    """
    Store one file and return the value to keep in the database.
      src       werkzeug FileStorage, file-like object or bytes
      folder    one of KNOWN_FOLDERS (letters, digits, _ and - only)
      filename  the name you want (the caller already makes it unique)
    """
    _check_folder(folder)
    name = _clean_name(filename)
    data = _read_all(src)

    if is_local():
        directory = os.path.join(UPLOAD_ROOT, folder)
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, name), "wb") as fh:
            fh.write(data)
        return f"{URL_PREFIX}/{folder}/{name}"

    cld = _cloud()
    rtype = _resource_type(name)
    stem = name if rtype == "raw" else name.rsplit(".", 1)[0]       # raw ids keep their extension
    public_id = f"{config.CLOUDINARY_FOLDER}/{folder}/{stem}"
    opts = dict(public_id=public_id, resource_type=rtype, overwrite=True,
                unique_filename=False, use_filename=False)
    buf = io.BytesIO(data)
    if len(data) > _LARGE_UPLOAD_BYTES:
        res = cld.uploader.upload_large(buf, chunk_size=6_000_000, **opts)
    else:
        res = cld.uploader.upload(buf, **opts)
    return res["secure_url"]


# --- files that must be changed on disk before they are final (e.g. audio trimming) ---
def work_path(folder, filename):
    """
    A disk path to write a file to and edit in place.
      local:       the final place itself      (nothing extra happens at commit)
      cloudinary:  a temp file                (commit_work() uploads it and removes it)
    """
    _check_folder(folder)
    name = _clean_name(filename)
    if is_local():
        directory = os.path.join(UPLOAD_ROOT, folder)
        os.makedirs(directory, exist_ok=True)
        return os.path.join(directory, name)
    directory = os.path.join(tempfile.gettempdir(), "app_work")
    os.makedirs(directory, exist_ok=True)
    return os.path.join(directory, f"{uuid.uuid4().hex}_{name}")


def commit_work(path, folder, filename):
    """Finish a work_path() file and return the value to keep in the database."""
    _check_folder(folder)
    name = _clean_name(filename)
    if is_local():
        return f"{URL_PREFIX}/{folder}/{name}"
    try:
        with open(path, "rb") as fh:
            return save(fh.read(), folder, name)
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def discard(value):
    """Throw away something we stored or started: a database value (link/path) OR a work_path() disk path."""
    if not value or not isinstance(value, str):
        return False
    if os.path.isabs(value) and os.path.isfile(value) and not value.startswith(URL_PREFIX):
        try:
            os.remove(value)
            return True
        except OSError:
            return False
    return delete(value)


def save_bytes(folder, filename, data):
    """Same as save(); argument order used by rank_service."""
    return save(data, folder, filename)


# ---------------------------------------------------------
# locate / delete / read
# ---------------------------------------------------------
def _parse_cloudinary(value):
    """(resource_type, public_id) of a Cloudinary link, or None. Skips transformations and the v123 version."""
    m = _CLD_URL_RE.search(value or "")
    if not m:
        return None
    rtype = m.group(1)
    segs = unquote(m.group(2).split("?", 1)[0]).split("/")
    for i, seg in enumerate(segs):
        if _VERSION_SEG_RE.match(seg) and i < len(segs) - 1:
            segs = segs[i + 1:]                       # everything after the version is the id
            break
    rest = "/".join(segs)
    if rtype != "raw" and "." in segs[-1]:            # image / video ids are stored without the extension
        rest = rest.rsplit(".", 1)[0]
    return rtype, rest


def local_path(value):
    """Disk path of a stored value, or None (not local, not inside the upload folder)."""
    if not value or not isinstance(value, str):
        return None
    v = value.strip()
    if v.startswith(("http://", "https://")):
        if "res.cloudinary.com" in v:
            return None
        v = urlparse(v).path
    marker = "/uploads/"
    if marker in v:
        rel = v.split(marker, 1)[1]
    elif v.startswith("uploads/"):
        rel = v[len("uploads/"):]
    else:
        return None
    path = os.path.abspath(os.path.join(UPLOAD_ROOT, unquote(rel).lstrip("/")))
    if not path.startswith(UPLOAD_ROOT + os.sep):                 # never leave the upload folder
        return None
    return path


def exists(value):
    if not value or not isinstance(value, str):
        return False
    if _CLD_URL_RE.search(value):
        return True                                               # trust Cloudinary links
    p = local_path(value)
    return bool(p and os.path.isfile(p) and os.path.getsize(p) > 0)


def delete(value):
    """Remove a stored file. Missing files are not an error. Returns True when something was removed."""
    if not value or not isinstance(value, str):
        return False
    parsed = _parse_cloudinary(value)
    if parsed:
        rtype, public_id = parsed
        try:
            res = _cloud().uploader.destroy(public_id, resource_type=rtype, invalidate=True)
            return (res or {}).get("result") == "ok"
        except Exception as e:
            print(f"storage: could not delete {public_id}: {e}")
            return False
    p = local_path(value)
    if p and os.path.isfile(p):
        try:
            os.remove(p)
            return True
        except OSError as e:
            print(f"storage: could not delete {p}: {e}")
    return False


def read_bytes(value, timeout=10):
    """The bytes of a stored file (disk or link), or None."""
    p = local_path(value)
    if p:
        try:
            with open(p, "rb") as fh:
                return fh.read()
        except OSError:
            return None
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        try:
            import requests
            r = requests.get(value, timeout=timeout)
            return r.content if r.ok else None
        except Exception:
            return None
    return None


def absolute_url(value, base=None):
    """Full link for a stored value. Cloudinary links stay as they are."""
    if not value or not isinstance(value, str):
        return value
    if value.startswith(("http://", "https://", "data:", "blob:")):
        return value
    if not base:
        base = config.PUBLIC_BASE_URL
        if not base:
            try:
                from flask import request
                base = request.host_url.rstrip("/")
            except Exception:
                base = ""
    return f"{base}{value if value.startswith('/') else '/' + value}"
