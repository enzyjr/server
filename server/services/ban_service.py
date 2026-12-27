# services/ban_service.py
"""
Unified expiry sweep.

Lifts:
  - user temporary bans (notifies user via admin_action_notifications)
  - advertiser temporary bans (silent — landing web only)
  - ad temporary suspensions (silent — landing web only)

User notifications are kept because the mobile app has a notification feed.
Advertiser/ad events are audit-only; the landing web shows state via the
advertiser guard/status page.
"""
import time
from models.db import db

_SWEEP_COOLDOWN = 60
_last_sweep = 0.0


def _notify_user(cursor, user_id, ntype, reason, message):
    """User-side notification — kept because the mobile app has a feed."""
    try:
        cursor.execute("""
            INSERT INTO admin_action_notifications
                (user_id, type, reason, message, is_read)
            VALUES (%s, %s, %s, %s, 0)
        """, (user_id, ntype, reason, message))
    except Exception as e:
        print(f"⚠️ [ban-sweep] user notify {user_id} failed: {e}")


def sweep_expired_bans(force=False):
    global _last_sweep
    now = time.time()
    if not force and (now - _last_sweep) < _SWEEP_COOLDOWN:
        return 0
    _last_sweep = now

    conn = db.get_connection()
    total = 0
    try:
        with conn.cursor() as cursor:
            # ---------- 1. USERS ----------
            cursor.execute("""
                SELECT id FROM users
                WHERE is_banned = 1
                  AND ban_expires_at IS NOT NULL
                  AND ban_expires_at <= NOW()
            """)
            users = cursor.fetchall() or []
            for u in users:
                cursor.execute("""
                    UPDATE users SET is_banned = 0, ban_expires_at = NULL
                    WHERE id = %s
                """, (u['id'],))
                try:
                    cursor.execute("""
                        INSERT INTO user_bans
                            (user_id, action, reason, duration_hours, expires_at, issued_by)
                        VALUES (%s, 'unban', 'Auto: temporary ban expired', NULL, NULL, NULL)
                    """, (u['id'],))
                except Exception:
                    pass
                _notify_user(cursor, u['id'], 'account_restored', None,
                             'Your suspension has ended. Welcome back.')
                total += 1

            # ---------- 2. ADVERTISERS (silent) ----------
            cursor.execute("""
                SELECT id FROM advertisers
                WHERE is_banned = 1
                  AND ban_expires_at IS NOT NULL
                  AND ban_expires_at <= NOW()
            """)
            advs = cursor.fetchall() or []
            for a in advs:
                cursor.execute("""
                    UPDATE advertisers SET is_banned = 0, ban_expires_at = NULL
                    WHERE id = %s
                """, (a['id'],))
                try:
                    cursor.execute("""
                        INSERT INTO advertiser_bans
                            (advertiser_id, action, reason, duration_hours, expires_at, issued_by)
                        VALUES (%s, 'unban', 'Auto: temporary ban expired', NULL, NULL, NULL)
                    """, (a['id'],))
                except Exception:
                    pass
                total += 1

            # ---------- 3. AD SUSPENSIONS (silent) ----------
            cursor.execute("""
                SELECT id, advertiser_id FROM ads
                WHERE is_suspended = 1
                  AND suspend_expires_at IS NOT NULL
                  AND suspend_expires_at <= NOW()
            """)
            ads = cursor.fetchall() or []
            for ad in ads:
                cursor.execute("""
                    UPDATE ads
                    SET is_suspended = 0, suspend_expires_at = NULL
                    WHERE id = %s
                """, (ad['id'],))
                try:
                    cursor.execute("""
                        INSERT INTO ad_admin_actions
                            (ad_id, advertiser_id, action, reason,
                             duration_hours, expires_at, issued_by)
                        VALUES (%s, %s, 'activate',
                                'Auto: suspension expired', NULL, NULL, NULL)
                    """, (ad['id'], ad['advertiser_id']))
                except Exception:
                    pass
                total += 1

            conn.commit()
            if total:
                print(f"⏰ [ban-sweep] lifted {total} expired restriction(s)")
            return total
    except Exception as e:
        print(f"⚠️ [ban-sweep] failed: {e}")
        return 0
    finally:
        db.return_connection(conn) 