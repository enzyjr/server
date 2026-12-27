"""Small in-memory rate limiter for the sign-in and code endpoints.

Why: a 6-digit email code has only a million possibilities. Without a limit, a script can try them all
in the 10 minutes a code is valid (admin login, advertiser login, password reset ...), and can also flood
someone's inbox with codes. This counts requests per client address and refuses the extra ones (HTTP 429).

It lives in the server's memory, which is exactly right for the single Render worker the project runs
(Socket.IO needs one worker). A restart clears the counters; nothing is stored in the database.
"""
import re
import threading
import time

_lock = threading.Lock()
_hits = {}            # key -> list of timestamps
_last_prune = 0.0


def allow(key, limit, window):
    """True if this request is within `limit` requests per `window` seconds for `key`; counts it."""
    global _last_prune
    now = time.time()
    with _lock:
        if now - _last_prune > 300:                       # forget idle keys now and then
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 3600]:
                _hits.pop(k, None)
            _last_prune = now
        recent = [t for t in _hits.get(key, ()) if now - t < window]
        if len(recent) >= limit:
            _hits[key] = recent
            return False
        recent.append(now)
        _hits[key] = recent
        return True


# (method, path pattern, name, limit, window seconds, also_count_everyone_together)
# "global" caps the same endpoint across ALL addresses, for the admin login where one attacker could
# otherwise rotate addresses.
RULES = [
    # admin: the strictest, it is the key to everything
    ("POST", r"^/admin/send-code$",                      "admin-send",   3, 900, 6),
    ("POST", r"^/admin/verify$",                         "admin-verify", 5, 900, 15),
    # advertiser account
    ("POST", r"^/api/advertiser/(verify|verify-2fa|reset-password/confirm|email/verify-change)$", "adv-code", 8, 600, None),
    ("POST", r"^/api/advertiser/(resend-verification|resend-2fa|reset-password)$",                "adv-send", 5, 600, None),
    ("POST", r"^/api/advertiser/(login|register|password/change)$",                               "adv-auth", 15, 600, None),
    # app users
    ("POST", r"^/(verify-email|verify-2fa|reset-password/confirm|settings/email/verify|settings/email/confirm)$", "user-code", 8, 600, None),
    ("POST", r"^/(resend-verification|resend-2fa|reset-password|settings/account/delete-code)$",                  "user-send", 5, 600, None),
    ("POST", r"^/(login|signup)$",                                                                                "user-auth", 20, 600, None),
]
_COMPILED = [(m, re.compile(p), n, lim, win, g) for (m, p, n, lim, win, g) in RULES]


def check_request(method, path, ip):
    """None when allowed, otherwise the rule name that refused it."""
    for m, rx, name, limit, window, glob in _COMPILED:
        if method == m and rx.match(path):
            if not allow(f"{name}:{ip}", limit, window):
                return name
            if glob and not allow(f"{name}:ALL", glob, window):
                return name
            return None
    return None
