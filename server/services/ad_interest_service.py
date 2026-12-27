"""
Per-user ad-interest learning.

Signals are small and additive.  Scores are clamped to a safe range so one
bad session doesn't permanently poison a category, and one great ad doesn't
make the whole app feel like a Game billboard.
"""
from models.db import db

SIGNAL_WEIGHTS = {
    "impression":       0,     # seeing isn't caring
    "video_started":   +1,
    "video_25":        +1,
    "video_50":        +1,
    "video_75":        +2,
    "video_completed": +3,
    "skip":            -1,
    "click":           +5,
    "hide":            -3,
    "report":          -5,
}

MIN_SCORE = -20
MAX_SCORE = 40


def _apply(cursor, user_id: int, ad_type: str, delta: int) -> None:
    if not ad_type or delta == 0:
        return
    cursor.execute(
        """
        INSERT INTO user_ad_interests (user_id, ad_type, score)
        VALUES (%s, %s, %s)
        ON DUPLICATE KEY UPDATE
            score = LEAST(GREATEST(score + VALUES(score), %s), %s),
            updated_at = NOW()
        """,
        (user_id, ad_type, delta, MIN_SCORE, MAX_SCORE),
    )


def record_signal(user_id: int, ad_id: int, signal: str, commit: bool = True) -> None:
    """
    Apply an interest signal keyed on an ad interaction.
    Looks up the ad's category and applies the delta.
    """
    delta = SIGNAL_WEIGHTS.get(signal)
    if delta is None or delta == 0:
        return

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute("SELECT type FROM ads WHERE id = %s", (ad_id,))
            row = cursor.fetchone()
            if not row or not row.get("type"):
                return
            _apply(cursor, user_id, row["type"], delta)
            if commit:
                conn.commit()
    except Exception as e:
        print(f"[interest] record_signal error: {e}")
    finally:
        db.return_connection(conn)


def get_user_interest_map(user_id: int) -> dict:
    """Return {ad_type: score} for the user, empty dict if none."""
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT ad_type, score FROM user_ad_interests WHERE user_id = %s",
                (user_id,),
            )
            return {r["ad_type"]: int(r["score"]) for r in cursor.fetchall()}
    except Exception as e:
        print(f"[interest] get_user_interest_map error: {e}")
        return {}
    finally:
        db.return_connection(conn)