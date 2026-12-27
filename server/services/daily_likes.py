# services/daily_likes.py
# Likes received today are held in user_rankings.pending_likes and are only
# merged into total_likes once the day has rolled over (first hit after midnight).
import time
from models.db import db

_last_run = 0.0
_MIN_INTERVAL = 60  # seconds between throttled sweeps per process


def settle_daily_likes(force=False):
    """Merge every user's pending (previous-day) likes into total_likes,
    reset pending, and recalc rankings of the affected countries.
    Idempotent and safe to call from any route. Returns rows settled."""
    global _last_run
    now = time.time()
    if not force and now - _last_run < _MIN_INTERVAL:
        return 0
    _last_run = now

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT DISTINCT country FROM user_rankings
                WHERE pending_date IS NOT NULL AND pending_date < CURDATE()
            """)
            countries = [r['country'] for r in (cursor.fetchall() or []) if r.get('country')]
            if not countries:
                conn.rollback()
                return 0

            cursor.execute("""
                UPDATE user_rankings
                SET total_likes = total_likes + pending_likes,
                    pending_likes = 0,
                    pending_date = NULL,
                    ranking_dirty = 1
                WHERE pending_date IS NOT NULL AND pending_date < CURDATE()
            """)
            settled = cursor.rowcount
            for c in countries:
                cursor.execute("""
                    UPDATE user_rankings ur
                    JOIN (
                        SELECT user_id,
                               ROW_NUMBER() OVER (ORDER BY total_likes DESC, user_id ASC) AS new_position
                        FROM user_rankings WHERE country = %s
                    ) ranked ON ranked.user_id = ur.user_id
                    SET ur.position = ranked.new_position,
                        ur.ranking_dirty = 0,
                        ur.last_recalculated = NOW()
                    WHERE ur.country = %s
                """, (c, c))
            conn.commit()
            settled_countries = countries
        # positions changed -> let the rank service detect up/down moves and create the
        # congratulation / "you dropped" cards + notifications (runs in a background thread)
        try:
            from services.rank_service import schedule_sync
            for c in settled_countries:
                schedule_sync(c)
        except Exception as e:
            print(f"settle_daily_likes: rank sync skipped: {e}")
        return settled
    except Exception as e:
        try: conn.rollback()
        except Exception: pass
        print(f"settle_daily_likes failed: {e}")
        return 0
    finally:
        try: db.return_connection(conn)
        except Exception: pass