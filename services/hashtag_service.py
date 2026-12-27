# services/hashtag_service.py
"""
Hashtag extraction, normalization, and update↔hashtag sync.

Public API:
    extract_hashtags(text)                 -> list[str]
    normalize_hashtag(name)                -> str
    sync_story_hashtags(cursor, story_id, text) -> list[dict]
    fetch_story_hashtags(cursor, story_ids)     -> {story_id: [dict]}
"""

import re
from services.interest_config import (
    MAX_HASHTAGS_PER_UPDATE, HASHTAG_MIN_LEN, HASHTAG_MAX_LEN,
)

# Match #hashtag. The tag may start with a letter, a DIGIT or underscore, so
# number tags like #2024 work. "#39" from HTML entities (&#39;) is still not
# captured because the lookbehind below rejects a '#' that follows '&'.
_HASHTAG_REGEX = re.compile(
    r'(?:(?<=\s)|(?<=^)|(?<=[^\w&#;]))#(\w[\w\-]{'
    + str(max(1, HASHTAG_MIN_LEN - 1)) + r','
    + str(HASHTAG_MAX_LEN - 1) + r'})',
    re.UNICODE
)


def extract_hashtags(text):
    """Return a de-duplicated list of original-cased hashtag names."""
    if not text:
        return []
    raw = _HASHTAG_REGEX.findall(str(text))
    seen_lower = set()
    out = []
    for name in raw:
        name = name.strip()
        if not name:
            continue
        key = name.lower()
        if key in seen_lower:
            continue
        seen_lower.add(key)
        out.append(name)
        if len(out) >= MAX_HASHTAGS_PER_UPDATE:
            break
    return out


def normalize_hashtag(name):
    if not name:
        return ''
    return str(name).strip().lower()


def _upsert_hashtag(cursor, name):
    norm = normalize_hashtag(name)
    if not norm:
        return None
    cursor.execute(
        "SELECT id FROM hashtags WHERE normalized_name = %s LIMIT 1",
        (norm,)
    )
    row = cursor.fetchone()
    if row:
        return int(row['id'])
    try:
        cursor.execute(
            "INSERT INTO hashtags (name, normalized_name) VALUES (%s, %s)",
            (name, norm)
        )
        return int(cursor.lastrowid)
    except Exception:
        cursor.execute(
            "SELECT id FROM hashtags WHERE normalized_name = %s LIMIT 1",
            (norm,)
        )
        row = cursor.fetchone()
        return int(row['id']) if row else None


def sync_update_hashtags(cursor, update_id, text, conn=None):
    """
    Replace all update↔hashtag links with the ones parsed from `text`.
    """
    names = extract_hashtags(text)

    cursor.execute("DELETE FROM update_hashtags WHERE story_id = %s", (update_id,))

    if not names:
        if conn:
            conn.commit()
        return []

    linked = []
    for name in names:
        hid = _upsert_hashtag(cursor, name)
        if hid is None:
            continue
        try:
            cursor.execute(
                "INSERT IGNORE INTO update_hashtags (story_id, hashtag_id) VALUES (%s, %s)",
                (update_id, hid)
            )
        except Exception:
            continue
        linked.append({
            'id': hid,
            'name': name,
            'normalized_name': normalize_hashtag(name),
        })

    if conn:
        conn.commit()
    return linked


def fetch_update_hashtags(cursor, update_ids):
    if not update_ids:
        return {}
    unique_ids = []
    seen = set()
    for sid in update_ids:
        try:
            sid_int = int(sid)
        except (TypeError, ValueError):
            continue
        if sid_int not in seen:
            seen.add(sid_int)
            unique_ids.append(sid_int)
    if not unique_ids:
        return {}

    placeholders = ','.join(['%s'] * len(unique_ids))
    cursor.execute(f"""
        SELECT sh.story_id, h.id, h.name, h.normalized_name
        FROM update_hashtags sh
        JOIN hashtags h ON h.id = sh.hashtag_id
        WHERE sh.story_id IN ({placeholders})
    """, tuple(unique_ids))

    out = {}
    for row in cursor.fetchall():
        sid = int(row['story_id'])
        out.setdefault(sid, []).append({
            'id': row['id'],
            'name': row['name'],
            'normalized_name': row['normalized_name'],
        })
    return out 