# services/interest_service.py
"""
Central interest-scoring service.

Every route that wants to feed the recommendation engine calls ONE
function:

    record_interaction(user_id, story_id, interaction_type, extra=None)
"""

import logging
import math
from datetime import datetime, timezone

from models.db import db
from services.interest_config import (
    INTERACTION_WEIGHTS, CREATOR_AFFINITY_RATIO,
    MIN_SCORE, MAX_SCORE,
)

logger = logging.getLogger(__name__)

_DEDUP_INTERACTIONS = {'view', 'like', 'save', 'share'}
_VIEW_WINDOW_HOURS = 24


def _clamp(v):
    return max(MIN_SCORE, min(MAX_SCORE, float(v)))


def _apply_interest(cursor, user_id, interest_type, interest_id, delta):
    if delta == 0:
        return None
    try:
        cursor.execute("""
            INSERT INTO user_interests
                (user_id, interest_type, interest_id, score,
                 interaction_count, last_interacted_at)
            VALUES (%s, %s, %s, %s, 1, NOW())
            ON DUPLICATE KEY UPDATE
                score = GREATEST(%s, LEAST(%s, score + %s)),
                interaction_count = interaction_count + 1,
                last_interacted_at = NOW()
        """, (
            user_id, interest_type, interest_id, _clamp(delta),
            MIN_SCORE, MAX_SCORE, delta,
        ))
        return True
    except Exception as e:
        logger.warning("apply_interest failed (%s/%s/%s): %s",
                       user_id, interest_type, interest_id, e)
        return None


def _record_interaction_row(cursor, user_id, update_id, creator_id, interaction_type):
    try:
        if interaction_type in _DEDUP_INTERACTIONS:
            if interaction_type == 'view':
                cursor.execute("""
                    SELECT id FROM update_interactions
                    WHERE user_id = %s AND story_id = %s
                      AND interaction_type = 'view'
                      AND created_at > DATE_SUB(NOW(), INTERVAL %s HOUR)
                    LIMIT 1
                """, (user_id, update_id, _VIEW_WINDOW_HOURS))
            else:
                cursor.execute("""
                    SELECT id FROM update_interactions
                    WHERE user_id = %s AND story_id = %s AND interaction_type = %s
                    LIMIT 1
                """, (user_id, update_id, interaction_type))
            if cursor.fetchone():
                return False

        cursor.execute("""
            INSERT INTO update_interactions
                (user_id, story_id, creator_id, interaction_type)
            VALUES (%s, %s, %s, %s)
        """, (user_id, update_id, creator_id, interaction_type))
        return True
    except Exception as e:
        logger.warning("record_interaction_row failed: %s", e)
        return False


def record_interaction(user_id, update_id, interaction_type, extra=None):
    """
    Main entry point. Fire-and-forget — never raises.
    """
    if not user_id or not update_id or not interaction_type:
        return False
    if interaction_type not in INTERACTION_WEIGHTS:
        logger.warning("Unknown interaction_type: %s", interaction_type)
        return False

    conn = None
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            creator_id = None
            hashtag_ids = None
            if extra:
                creator_id  = extra.get('creator_id')
                hashtags    = extra.get('hashtags')
                if hashtags is not None:
                    hashtag_ids = [h['id'] for h in hashtags if h and h.get('id')]

            if creator_id is None:
                cursor.execute(
                    "SELECT user_id FROM updates WHERE id = %s LIMIT 1",
                    (update_id,)
                )
                row = cursor.fetchone()
                if not row:
                    return False
                creator_id = int(row['user_id'])

            if hashtag_ids is None:
                cursor.execute(
                    "SELECT hashtag_id FROM update_hashtags WHERE story_id = %s",
                    (update_id,)
                )
                hashtag_ids = [int(r['hashtag_id']) for r in cursor.fetchall()]

            if int(creator_id) == int(user_id) and interaction_type in (
                    'like', 'comment', 'reply', 'share', 'save', 'follow', 'profile_visit'):
                if interaction_type == 'view':
                    _record_interaction_row(cursor, user_id, update_id, creator_id, interaction_type)
                    conn.commit()
                return False

            inserted = _record_interaction_row(
                cursor, user_id, update_id, creator_id, interaction_type
            )
            if not inserted and interaction_type != 'view':
                return True

            weight = INTERACTION_WEIGHTS[interaction_type]

            for hid in hashtag_ids:
                _apply_interest(cursor, user_id, 'hashtag', hid, weight)

            creator_delta = weight * CREATOR_AFFINITY_RATIO
            _apply_interest(cursor, user_id, 'creator', creator_id, creator_delta)

        conn.commit()
        return True
    except Exception as e:
        logger.warning("record_interaction error: %s", e)
        try:
            if conn: conn.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            db.return_connection(conn)
        except Exception:
            pass


# =========================================================
# CREATOR-ONLY SIGNAL (used by follow / unfollow / profile visit)
# =========================================================

def record_creator_signal(user_id, creator_id, interaction_type):
    """
    Apply an interest change to a creator without needing a update id.
    Used for follow, unfollow, profile_visit.
    """
    if not user_id or not creator_id or not interaction_type:
        return False
    if interaction_type not in INTERACTION_WEIGHTS:
        return False
    if int(user_id) == int(creator_id):
        return False

    conn = None
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            weight = INTERACTION_WEIGHTS[interaction_type]
            _apply_interest(cursor, user_id, 'creator', creator_id, weight)
        conn.commit()
        return True
    except Exception as e:
        logger.warning("record_creator_signal error: %s", e)
        try:
            if conn: conn.rollback()
        except Exception:
            pass
        return False
    finally:
        try:
            db.return_connection(conn)
        except Exception:
            pass


# =========================================================
# RANKING HELPERS
# =========================================================

def get_user_interest_lookup(user_id):
    lookup = {}
    conn = None
    try:
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT interest_type, interest_id, score
                FROM user_interests
                WHERE user_id = %s
            """, (user_id,))
            for row in cursor.fetchall():
                lookup[(row['interest_type'], int(row['interest_id']))] = float(row['score'])
        return lookup
    except Exception as e:
        logger.warning("get_user_interest_lookup error: %s", e)
        return lookup
    finally:
        try:
            db.return_connection(conn)
        except Exception:
            pass


def _freshness_score(created_at, half_life_hours=12):
    if not created_at:
        return 0.5
    try:
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=timezone.utc)
        now = datetime.now(timezone.utc)
        age_h = (now - created_at).total_seconds() / 3600.0
        return math.pow(0.5, max(0.0, age_h) / half_life_hours)
    except Exception:
        return 0.5


def score_update_for_user(update, interest_lookup, viewer_id, following_ids):
    from services.interest_config import (
        RANKING_WEIGHTS, RANKING_MIN_INTEREST_SCORE, DIVERSITY,
    )
    W = RANKING_WEIGHTS
    score = 0.0

    hashtag_score = 0.0
    for h in (update.get('hashtags') or []):
        hid = int(h.get('id') or 0)
        if not hid:
            continue
        s = interest_lookup.get(('hashtag', hid), 0.0)
        if abs(s) >= RANKING_MIN_INTEREST_SCORE:
            hashtag_score += s
    if hashtag_score:
        score += W['hashtag_interest'] * math.copysign(
            math.log1p(abs(hashtag_score)), hashtag_score
        )

    creator_id = int(update.get('user_id') or 0)
    creator_score = interest_lookup.get(('creator', creator_id), 0.0)
    if abs(creator_score) >= RANKING_MIN_INTEREST_SCORE:
        score += W['creator_affinity'] * math.copysign(
            math.log1p(abs(creator_score)), creator_score
        )

    likes = int(update.get('like_count') or 0)
    score += W['engagement'] * math.log1p(likes)

    fresh = _freshness_score(
        update.get('created_at'),
        DIVERSITY['freshness_half_life_hours'],
    )
    score += W['freshness'] * fresh

    if creator_id in following_ids:
        score += W['following_boost']

    src = update.get('source') or 'other'
    score += W['source_boost'].get(src, 0.5) * 0.5

    return score

