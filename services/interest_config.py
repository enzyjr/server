# services/interest_config.py
"""
Central weights for the Swpin interest-scoring system.

Edit these values to tune personalization. Do NOT hardcode scores anywhere else.
"""

# ── Positive interaction weights ─────────────────────────────
INTERACTION_WEIGHTS = {
    'view':           1.0,
    'like':           5.0,
    'comment':        7.0,
    'reply':          8.0,
    'share':          10.0,
    'save':           10.0,
    'follow':         8.0,
    'profile_visit':  3.0,

    # Negative — subtract from score
    'not_interested': -10.0,
    'hide':           -15.0,
    'skip':           -1.5,
    'unfollow':       -6.0,
}

# ── Scoring decay ────────────────────────────────────────────
HASHTAG_DECAY   = 1.0
CREATOR_DECAY   = 1.0

# ── Score clipping ───────────────────────────────────────────
MIN_SCORE = -500.0
MAX_SCORE =  500.0

# ── Creator-affinity multiplier per hashtag signal ───────────
CREATOR_AFFINITY_RATIO = 0.6

# ── Minimum score threshold for the ranking boost ────────────
RANKING_MIN_INTEREST_SCORE = 2.0

# ── Ranking weights (Phase 7) ────────────────────────────────
RANKING_WEIGHTS = {
    'hashtag_interest':   0.35,
    'creator_affinity':   0.25,
    'engagement':         0.15,
    'freshness':          0.15,
    'country_relevance':  0.05,
    'following_boost':    0.05,
    'source_boost': {
        'followed':  1.00,
        'follower':  0.85,
        'country':   0.70,
        'suggested': 0.60,
    },
    'negative_penalty':  0.80,
}

# ── Diversity ────────────────────────────────────────────────
DIVERSITY = {
    'max_consecutive_same_creator': 2,
    'max_same_creator_in_first_n':   3,
    'freshness_half_life_hours':     12,
    'exploration_ratio':             0.10,
}

# ── Hashtag extraction limits ────────────────────────────────
MAX_HASHTAGS_PER_UPDATE = 20
HASHTAG_MIN_LEN = 2
HASHTAG_MAX_LEN = 50 