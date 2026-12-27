# services/feed_service.py
"""
Scalable feed + search for updates.

Why this exists
---------------
The old /feed loaded EVERY visible update into Python, ranked them, and ran two
extra queries per update. That is fine for a few thousand updates and falls over
at a hundred thousand. Everything here is BOUNDED: each request reads a small,
fixed number of candidate rows (a few hundred at most), whatever the size of
the database, and returns one small batch.

Design
------
* UNSEEN ONLY.  Updates the viewer has already viewed (story_views), already
  had on screen this session (client `shown` ids), hid ("not interested") or
  owns are excluded in SQL. Nothing "seen" is ever sent back.  When the unseen
  pool is empty the batch is empty -> the client shows its "no more updates"
  screen.
* EXPLORE FIRST.  A batch is mostly updates from creators the viewer does NOT
  follow (explore / recommended), with a smaller share from followed creators.
  The explore share starts at EXPLORE_BASE and grows with `depth` (how many
  updates were already loaded this session) up to EXPLORE_MAX.
* BOUNDED CANDIDATE POOLS (each one is a LIMITed indexed query):
      followed   newest updates of followed creators
      fresh      newest public updates of everyone else
      hot        most-liked among the newest HOT_WINDOW unseen public updates
      country    newest from the viewer's country
  The pools are merged, scored (interest + freshness + popularity), drawn by
  weighted random so every call differs, and spread so one author never
  fills a page.
* SEARCH.  `search_stories()` finds updates by hashtag, description, owner
  username / full name and moment, ranks them by relevance then likes.
  `suggest()` feeds the search sheet while typing.

No FULLTEXT index is used (TiDB does not have one); LIKE with a bounded
candidate window is used instead. Only portable SQL is used on purpose.
"""

import math
import random
import re

# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------
BATCH_DEFAULT = 20
BATCH_MAX = 50

EXPLORE_BASE = 0.65          # share of explore updates in the first batch
EXPLORE_STEP = 0.002         # + this per update already loaded this session
EXPLORE_MAX = 0.85           # never more than this

POOL_FOLLOWED = 60
POOL_FRESH = 100
POOL_HOT = 100
POOL_COUNTRY = 40
HOT_WINDOW = 1500            # "hot" = most liked among the newest N unseen
MAX_SHOWN_IDS = 600
# When fewer than LOW_UNSEEN unseen updates are left, already-seen updates
# are mixed back in (unseen still first); the fewer unseen, the more seen.
LOW_UNSEEN = 100
POOL_SEEN = 120
SEEN_SHARE_MAX = 0.9
AUTHOR_MIN_GAP = 6
AUTHOR_MAX_PER_BATCH = 2

SEARCH_CANDIDATES = 600
SEARCH_MAX_TOKENS = 5
SEARCH_MAX_LEN = 60
SUGGEST_TAGS = 6
SUGGEST_USERS = 6
SUGGEST_PHRASES = 4

LIKE_ESC = '!'               # works the same in MariaDB, TiDB and SQLite


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def like_escape(text):
    """Escape % _ and the escape char itself for LIKE ... ESCAPE '!'."""
    return (str(text).replace(LIKE_ESC, LIKE_ESC * 2)
            .replace('%', LIKE_ESC + '%')
            .replace('_', LIKE_ESC + '_'))


def parse_query(raw):
    """-> (clean_query, [tokens]).  Leading # / @ are dropped so '#2024' and
    '@amaka' search for '2024' / 'amaka'.  Numbers are ordinary tokens."""
    q = re.sub(r'\s+', ' ', str(raw or '')).strip()[:SEARCH_MAX_LEN].lower()
    tokens = []
    for t in q.split(' '):
        t = t.lstrip('#@').strip()
        if t and t not in tokens:
            tokens.append(t)
        if len(tokens) >= SEARCH_MAX_TOKENS:
            break
    return q.lstrip('#@').strip(), tokens


def parse_shown_ids(raw, cap=MAX_SHOWN_IDS):
    out = []
    if not raw:
        return out
    for part in str(raw).split(',')[:cap]:
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def _ts(row):
    c = row.get('created_at')
    try:
        return c.timestamp() if c else 0.0
    except Exception:
        try:                      # sqlite test rows hold ISO strings
            from datetime import datetime
            return datetime.fromisoformat(str(c)).timestamp()
        except Exception:
            return 0.0


def _chunks(seq, n=400):
    seq = list(seq)
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def _in(n):
    return ','.join(['%s'] * n)


# ---------------------------------------------------------------------------
# SQL building blocks
# ---------------------------------------------------------------------------
_COLS = """s.id AS story_id, s.user_id, s.image_url, s.moment, s.description,
           s.privacy, s.fixed, s.created_at, s.link,
           u.username, u.fullname, u.profile_picture, u.country"""

_OWNER_OK = ("(u.is_banned = 0 OR u.is_banned IS NULL) "
             "AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL) "
             "AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)")


def _exclusions(user_id, exclude_user_ids):
    sql = ("NOT EXISTS (SELECT 1 FROM update_not_interested ni "
           "WHERE ni.story_id = s.id AND ni.user_id = %s)")
    params = [user_id]
    if exclude_user_ids:
        ids = list(exclude_user_ids)
        sql += f" AND s.user_id NOT IN ({_in(len(ids))})"
        params.extend(ids)
    return sql, params


def _unseen(user_id, shown_ids):
    sql = ("NOT EXISTS (SELECT 1 FROM update_views sv "
           "WHERE sv.story_id = s.id AND sv.viewer_id = %s)")
    params = [user_id]
    shown = list(shown_ids or [])[:MAX_SHOWN_IDS]
    if shown:
        sql += f" AND s.id NOT IN ({_in(len(shown))})"
        params.extend(shown)
    return sql, params


def _with_likes(inner_sql, outer_order='', outer_limit=None):
    sql = ("SELECT t.*, COALESCE((SELECT COUNT(*) FROM likes l "
           "WHERE l.story_id = t.story_id), 0) AS like_count "
           f"FROM ({inner_sql}) t {outer_order}")
    if outer_limit:
        sql += f" LIMIT {int(outer_limit)}"
    return sql


def _run(cursor, sql, params):
    cursor.execute(sql, tuple(params))
    return list(cursor.fetchall() or [])


# ---------------------------------------------------------------------------
# Candidate pools (all bounded)
# ---------------------------------------------------------------------------
def fetch_pools(cursor, user_id, user_country, exclude_user_ids, shown_ids):
    """-> (followed_rows, explore_rows).  Every query is LIMITed."""
    ex_sql, ex_par = _exclusions(user_id, exclude_user_ids)
    un_sql, un_par = _unseen(user_id, shown_ids)
    not_followed = ("NOT EXISTS (SELECT 1 FROM followers f "
                    "WHERE f.follower_id = %s AND f.following_id = s.user_id)")

    # ---- followed: newest (pinned first) from creators I follow
    inner = f"""
        SELECT {_COLS}
        FROM updates s
        JOIN users u ON u.id = s.user_id
        JOIN followers f ON f.following_id = s.user_id AND f.follower_id = %s
        WHERE s.user_id != %s
          AND (s.fixed = 1 OR s.expires_at > NOW() OR s.expires_at IS NULL)
          AND s.privacy = 'public'
          AND {_OWNER_OK}
          AND {ex_sql} AND {un_sql}
        ORDER BY s.fixed DESC, s.created_at DESC
        LIMIT {POOL_FOLLOWED}
    """
    params = [user_id, user_id] + ex_par + un_par
    followed = _run(cursor, _with_likes(inner), params)
    for r in followed:
        r['source'] = 'followed'

    explore_base = f"""
        FROM updates s
        JOIN users u ON u.id = s.user_id
        WHERE s.user_id != %s
          AND s.expires_at > NOW() AND s.privacy = 'public' AND s.fixed = 0
          AND {_OWNER_OK}
          AND {not_followed}
          AND {ex_sql} AND {un_sql}
    """
    base_par = [user_id, user_id] + ex_par + un_par

    # ---- explore / fresh: newest from everyone else
    inner = f"SELECT {_COLS} {explore_base} ORDER BY s.created_at DESC LIMIT {POOL_FRESH}"
    fresh = _run(cursor, _with_likes(inner), base_par)
    for r in fresh:
        r['source'] = 'suggested'

    # ---- explore / hot: most liked among the newest HOT_WINDOW unseen updates
    inner = f"SELECT {_COLS} {explore_base} ORDER BY s.created_at DESC LIMIT {HOT_WINDOW}"
    hot = _run(cursor, _with_likes(
        inner, outer_order='ORDER BY like_count DESC, t.created_at DESC',
        outer_limit=POOL_HOT), base_par)
    for r in hot:
        r['source'] = 'suggested'

    # ---- explore / country: newest from the viewer's own country
    country = []
    if user_country:
        inner = (f"SELECT {_COLS} {explore_base} AND u.country = %s "
                 f"ORDER BY s.created_at DESC LIMIT {POOL_COUNTRY}")
        country = _run(cursor, _with_likes(inner), base_par + [user_country])
        for r in country:
            r['source'] = 'country'

    explore, seen = [], set()
    for group in (country, hot, fresh):          # country wins the 'source' label
        for r in group:
            sid = int(r['story_id'])
            if sid not in seen:
                seen.add(sid)
                explore.append(r)
    return followed, explore


def fetch_seen_pool(cursor, user_id, exclude_user_ids, shown_ids, loaded_ids):
    """Already-seen updates (viewed before, or in the client's seen list) that
    were NOT loaded in this session. Used only when unseen updates run low."""
    ex_sql, ex_par = _exclusions(user_id, exclude_user_ids)
    shown = list(shown_ids or [])[:MAX_SHOWN_IDS]
    loaded = list(loaded_ids or [])[:MAX_SHOWN_IDS]
    seen_sql = ("(EXISTS (SELECT 1 FROM update_views sv "
                "WHERE sv.story_id = s.id AND sv.viewer_id = %s)")
    seen_par = [user_id]
    if shown:
        seen_sql += f" OR s.id IN ({_in(len(shown))})"
        seen_par.extend(shown)
    seen_sql += ")"
    ld_sql, ld_par = '', []
    if loaded:
        ld_sql = f" AND s.id NOT IN ({_in(len(loaded))})"
        ld_par = loaded
    inner = f"""
        SELECT {_COLS}
        FROM updates s
        JOIN users u ON u.id = s.user_id
        WHERE s.user_id != %s
          AND (s.fixed = 1 OR s.expires_at > NOW() OR s.expires_at IS NULL)
          AND s.privacy = 'public'
          AND {_OWNER_OK}
          AND {ex_sql}
          AND {seen_sql}{ld_sql}
        ORDER BY s.created_at DESC
        LIMIT {POOL_SEEN}
    """
    rows = _run(cursor, _with_likes(inner), [user_id] + ex_par + seen_par + ld_par)
    for r in rows:
        r['source'] = 'seen'
        r['seen_before'] = True
    return rows


# ---------------------------------------------------------------------------
# Ranking / composing one batch
# ---------------------------------------------------------------------------
def weighted_shuffle(items, weight_of, rng):
    """Efraimidis-Spirakis weighted random order: different every call, but
    heavier items come first far more often."""
    keyed = []
    for it in items:
        w = max(float(weight_of(it)), 1e-6)
        keyed.append((rng.random() ** (1.0 / w), it))
    keyed.sort(key=lambda t: -t[0])
    return [it for _, it in keyed]


def spread_by_author(items, min_gap=AUTHOR_MIN_GAP, max_per_author=AUTHOR_MAX_PER_BATCH):
    """Same author never within `min_gap` items of themselves; extras beyond
    `max_per_author` go to the tail."""
    if len(items) <= 1:
        return list(items)
    main, overflow, counts = [], [], {}
    for it in items:
        uid = it.get('user_id')
        counts[uid] = counts.get(uid, 0) + 1
        (main if counts[uid] <= max_per_author else overflow).append(it)
    remaining, out, last_pos = main + overflow, [], {}
    while remaining:
        pick = None
        for i, it in enumerate(remaining):
            pos = last_pos.get(it.get('user_id'))
            if pos is None or (len(out) - pos) > min_gap:
                pick = i
                break
        if pick is None:
            pick = min(range(len(remaining)),
                       key=lambda i: (last_pos.get(remaining[i].get('user_id'), -1), i))
        it = remaining.pop(pick)
        last_pos[it.get('user_id')] = len(out)
        out.append(it)
    return out


def score_rows(rows):
    """Sets row['_rank'] in [0,1] from interest (_score, optional), freshness
    and popularity, each min-max normalised inside the candidate pool."""
    if not rows:
        return
    def norm(vals):
        lo, hi = min(vals), max(vals)
        return [(v - lo) / (hi - lo) if hi > lo else 0.5 for v in vals]
    interest = norm([float(r.get('_score') or 0.0) for r in rows])
    fresh = norm([_ts(r) for r in rows])
    pop = norm([math.log1p(float(r.get('like_count') or 0)) for r in rows])
    for r, a, b, c in zip(rows, interest, fresh, pop):
        r['_rank'] = 0.45 * a + 0.30 * b + 0.25 * c


def compose_batch(followed, explore, limit, depth=0, rng=None, seen=None, seen_share=0.0):
    """One batch: mostly explore, some followed, random but quality-weighted."""
    rng = rng or random.Random()
    limit = max(1, min(int(limit or BATCH_DEFAULT), BATCH_MAX))
    pool = list(followed) + list(explore)
    score_rows(pool)
    floor = 0.12
    f = weighted_shuffle(followed, lambda x: floor + x.get('_rank', 0.0), rng)
    e = weighted_shuffle(explore, lambda x: floor + x.get('_rank', 0.0), rng)
    share = min(EXPLORE_MAX, EXPLORE_BASE + EXPLORE_STEP * max(0, int(depth or 0)))
    out, fi, ei = [], 0, 0
    # take extra so author-spreading has room to work, then cut to `limit`
    want = min(len(f) + len(e), limit * 2)
    while len(out) < want and (fi < len(f) or ei < len(e)):
        take_e = ei < len(e) and (fi >= len(f) or rng.random() < share)
        if take_e:
            out.append(e[ei]); ei += 1
        else:
            out.append(f[fi]); fi += 1
    if seen and seen_share > 0:
        score_rows(seen)
        sl = weighted_shuffle(seen, lambda x: floor + x.get('_rank', 0.0), rng)
        merged, ui, si = [], 0, 0
        want_m = min(len(out) + len(sl), limit * 2)
        while len(merged) < want_m and (ui < len(out) or si < len(sl)):
            take_seen = si < len(sl) and (ui >= len(out) or rng.random() < seen_share)
            if take_seen:
                merged.append(sl[si]); si += 1
            else:
                merged.append(out[ui]); ui += 1
        out = merged
    out = spread_by_author(out)[:limit]
    for r in out:
        r['discovery'] = r.get('source') != 'followed'
    return out


# ---------------------------------------------------------------------------
# Hashtag mode (bounded, popular first, shuffled per visit seed)
# ---------------------------------------------------------------------------
def fetch_hashtag_updates(cursor, user_id, tag, exclude_user_ids, cap=800):
    ex_sql, ex_par = _exclusions(user_id, exclude_user_ids)
    inner = f"""
        SELECT {_COLS}
        FROM updates s
        JOIN users u ON u.id = s.user_id
        JOIN update_hashtags sh ON sh.story_id = s.id
        JOIN hashtags h ON h.id = sh.hashtag_id
        WHERE LOWER(h.normalized_name) = %s
          AND (s.fixed = 1 OR s.expires_at > NOW() OR s.expires_at IS NULL)
          AND (s.privacy = 'public' OR s.user_id = %s)
          AND {_OWNER_OK}
          AND {ex_sql}
        ORDER BY s.created_at DESC
        LIMIT {int(cap)}
    """
    rows = _run(cursor, _with_likes(inner, 'ORDER BY like_count DESC, t.created_at DESC'),
                [str(tag).lower(), user_id] + ex_par)
    seen, out = set(), []
    for r in rows:
        if int(r['story_id']) not in seen:
            seen.add(int(r['story_id']))
            r['source'] = 'hashtag'
            out.append(r)
    return out


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------
_REPLY_TEXT_COL = {}          # cache: 'col' name, or None when the table has no usable text column


def _reply_text_col(cursor):
    """Name of the text column of the comments table (replies), cached."""
    if 'v' in _REPLY_TEXT_COL:
        return _REPLY_TEXT_COL['v']
    cols = set()
    try:
        cursor.execute("SHOW COLUMNS FROM replies")
        cols = {str(r.get('Field')) for r in (cursor.fetchall() or [])}
    except Exception:
        try:
            cursor.execute("PRAGMA table_info(replies)")
            cols = {str(r.get('name')) for r in (cursor.fetchall() or [])}
        except Exception:
            cols = set()
    col = next((c for c in ('reply', 'message', 'text', 'content', 'body', 'comment') if c in cols), None)
    if cols:                        # only cache a real answer, never a failed lookup
        _REPLY_TEXT_COL['v'] = col
    return col


def _token_clause(token, reply_col=None, with_tagged=True):
    """(sql, params): one token matches ANY of hashtag / caption / owner username /
    owner full name / moment / tagged people / comments."""
    contains = '%' + like_escape(token) + '%'
    prefix = like_escape(token) + '%'
    parts = ["s.description LIKE %s ESCAPE '!'",
             "u.username LIKE %s ESCAPE '!'",
             "u.fullname LIKE %s ESCAPE '!'",
             "s.moment LIKE %s ESCAPE '!'",
             "EXISTS (SELECT 1 FROM update_hashtags sh JOIN hashtags h ON h.id = sh.hashtag_id "
             "WHERE sh.story_id = s.id AND h.normalized_name LIKE %s ESCAPE '!')"]
    par = [contains, contains, contains, contains, contains]
    if with_tagged:
        parts.append("EXISTS (SELECT 1 FROM update_tags st JOIN users tu ON tu.id = st.tagged_user_id "
                     "WHERE st.story_id = s.id AND (tu.username LIKE %s ESCAPE '!' OR tu.fullname LIKE %s ESCAPE '!'))")
        par += [contains, contains]
    if reply_col:
        parts.append("EXISTS (SELECT 1 FROM replies rp WHERE rp.story_id = s.id "
                     "AND (rp.is_deleted IS NULL OR rp.is_deleted = 0) "
                     f"AND rp.{reply_col} LIKE %s ESCAPE '!')")
        par.append(contains)
    return '(' + ' OR '.join(parts) + ')', par


def _hashtags_for(cursor, update_ids):
    out = {}
    for chunk in _chunks(update_ids):
        cursor.execute(
            "SELECT sh.story_id AS story_id, h.normalized_name AS tag "
            "FROM update_hashtags sh JOIN hashtags h ON h.id = sh.hashtag_id "
            f"WHERE sh.story_id IN ({_in(len(chunk))})", tuple(chunk))
        for r in cursor.fetchall() or []:
            out.setdefault(int(r['story_id']), []).append(str(r['tag']).lower())
    return out


def relevance(row, tokens, tags):
    """Higher = better match. Tags and the owner's name matter most."""
    desc = (row.get('description') or '').lower()
    uname = (row.get('username') or '').lower()
    fname = (row.get('fullname') or '').lower()
    moment = (row.get('moment') or '').lower()
    score = 0.0
    for t in tokens:
        if t in tags:
            score += 100
        elif any(x.startswith(t) for x in tags):
            score += 70
        if uname == t:
            score += 90
        elif uname.startswith(t):
            score += 60
        elif t in uname:
            score += 40
        if fname == t:
            score += 80
        elif t in fname:
            score += 35
        if re.search(r'(?<!\w)' + re.escape(t) + r'(?!\w)', desc):
            score += 30
        elif t in desc:
            score += 15
        if moment and t in moment:
            score += 10
    return score


def search_updates(cursor, user_id, query, exclude_user_ids, offset=0, limit=BATCH_DEFAULT):
    """-> (rows_for_this_page, total_matches).
    An update matches when ANY single word of the query is found in the owner's
    username / full name, the caption, a hashtag, a tagged person or a comment.
    Ranked: updates matching more of the words first, then relevance, then
    likes, then newest. Bounded by SEARCH_CANDIDATES candidate rows."""
    clean, tokens = parse_query(query)
    if not tokens:
        return [], 0
    ex_sql, ex_par = _exclusions(user_id, exclude_user_ids)
    reply_col = _reply_text_col(cursor)
    rows = None
    # most complete first; if the database lacks a table/column, retry with less
    for use_reply, use_tagged in ((True, True), (False, True), (False, False)):
        if use_reply and not reply_col:
            continue
        where, params = [], []
        for t in tokens:
            c_sql, c_par = _token_clause(t, reply_col if use_reply else None, use_tagged)
            where.append(c_sql)
            params.extend(c_par)
        inner = f"""
            SELECT {_COLS}
            FROM updates s
            JOIN users u ON u.id = s.user_id
            WHERE (s.fixed = 1 OR s.expires_at > NOW() OR s.expires_at IS NULL)
              AND (s.privacy = 'public' OR s.user_id = %s)
              AND {_OWNER_OK}
              AND {ex_sql}
              AND ({' OR '.join(where)})
            ORDER BY s.created_at DESC
            LIMIT {SEARCH_CANDIDATES}
        """
        try:
            rows = _run(cursor, _with_likes(inner), [user_id] + ex_par + params)
            break
        except Exception as e:
            print(f"[SEARCH] retrying with a simpler match: {e}")
            rows = None
    if not rows:
        return [], 0
    ids = [int(r['story_id']) for r in rows]
    tag_map = _hashtags_for(cursor, ids)
    extra = _extra_text_for(cursor, ids, tokens, reply_col)
    for r in rows:
        sid = int(r['story_id'])
        tags = set(tag_map.get(sid, []))
        base = relevance(r, tokens, tags)
        hit = extra.get(sid, {})
        matched = _tokens_matched(r, tokens, tags, hit)
        r['_rel'] = base + 12 * len(hit.get('reply', ())) + 25 * len(hit.get('tagged', ())) + 120 * matched
        r['source'] = 'search'
    rows.sort(key=lambda r: (-r['_rel'], -int(r.get('like_count') or 0), -_ts(r)))
    total = len(rows)
    start = max(0, int(offset or 0))
    page = rows[start:start + max(1, min(int(limit or BATCH_DEFAULT), BATCH_MAX))]
    for r in page:
        r.pop('_rel', None)
    return page, total


def _extra_text_for(cursor, update_ids, tokens, reply_col):
    """-> {story_id: {'reply': {tokens}, 'tagged': {tokens}}} for matches found in
    comments / tagged people (used only for ranking; failures are ignored)."""
    out = {}
    if not update_ids or not tokens:
        return out
    for t in tokens:
        like = '%' + like_escape(t) + '%'
        for chunk in _chunks(update_ids):
            ph = _in(len(chunk))
            if reply_col:
                try:
                    cursor.execute(
                        f"SELECT DISTINCT rp.story_id AS story_id FROM replies rp "
                        f"WHERE rp.story_id IN ({ph}) AND (rp.is_deleted IS NULL OR rp.is_deleted = 0) "
                        f"AND rp.{reply_col} LIKE %s ESCAPE '!'", tuple(chunk) + (like,))
                    for r in cursor.fetchall() or []:
                        out.setdefault(int(r['story_id']), {}).setdefault('reply', set()).add(t)
                except Exception:
                    pass
            try:
                cursor.execute(
                    f"SELECT DISTINCT st.story_id AS story_id FROM update_tags st "
                    f"JOIN users tu ON tu.id = st.tagged_user_id "
                    f"WHERE st.story_id IN ({ph}) AND (tu.username LIKE %s ESCAPE '!' OR tu.fullname LIKE %s ESCAPE '!')",
                    tuple(chunk) + (like, like))
                for r in cursor.fetchall() or []:
                    out.setdefault(int(r['story_id']), {}).setdefault('tagged', set()).add(t)
            except Exception:
                pass
    return out


def _tokens_matched(row, tokens, tags, hit):
    """How many of the query words this update matches at all."""
    hay = ' '.join([str(row.get('description') or ''), str(row.get('username') or ''),
                    str(row.get('fullname') or ''), str(row.get('moment') or '')]).lower()
    n = 0
    for t in tokens:
        if (t in hay or any(t in x for x in tags)
                or t in hit.get('reply', ()) or t in hit.get('tagged', ())):
            n += 1
    return n


# ---------------------------------------------------------------------------
# Suggestions while typing
# ---------------------------------------------------------------------------
def _snippet(description, q):
    d = re.sub(r'\s+', ' ', str(description or '')).strip()
    low = d.lower()
    i = low.find(q)
    if i < 0:
        return None
    start = i
    while start > 0 and not low[start - 1].isspace():
        start -= 1
    words = d[start:].split(' ')[:4]
    text = ' '.join(words).replace('#', '').strip(' .,!?:;"\'')
    return text[:48] if len(text) >= 2 else None


def suggest(cursor, user_id, query, exclude_user_ids):
    """-> {'tags': [...], 'users': [...], 'phrases': [...]}.
    Empty query -> trending tags and top creators."""
    clean, tokens = parse_query(query)
    ex_users = ''
    ex_par = []
    if exclude_user_ids:
        ids = list(exclude_user_ids)
        ex_users = f" AND u.id NOT IN ({_in(len(ids))})"
        ex_par = ids
    owner_ok = ("(u.is_banned = 0 OR u.is_banned IS NULL) "
                "AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)")

    if not clean:
        cursor.execute(f"""
            SELECT h.normalized_name AS tag, COUNT(*) AS uses
            FROM update_hashtags sh
            JOIN hashtags h ON h.id = sh.hashtag_id
            JOIN updates s ON s.id = sh.story_id
            WHERE s.expires_at > NOW() AND s.privacy = 'public'
            GROUP BY h.normalized_name
            ORDER BY uses DESC
            LIMIT {SUGGEST_TAGS + 2}
        """)
        tags = [{'tag': r['tag'], 'uses': int(r['uses'])} for r in cursor.fetchall() or []]
        users = []
        try:
            cursor.execute(f"""
                SELECT u.id, u.username, u.fullname, u.profile_picture, u.country
                FROM user_rankings r JOIN users u ON u.id = r.user_id
                WHERE {owner_ok}{ex_users}
                ORDER BY r.position ASC
                LIMIT {SUGGEST_USERS}
            """, tuple(ex_par))
            users = [dict(r) for r in cursor.fetchall() or []]
        except Exception:
            users = []
        return {'tags': tags, 'users': users, 'phrases': [], 'trending': True}

    # every single word of the query can match (a person, a tag or a caption)
    toks = tokens or [clean]
    esc = like_escape(clean)
    prefix = esc + '%'
    cons = ['%' + like_escape(t) + '%' for t in toks]
    pres = [like_escape(t) + '%' for t in toks]

    cursor.execute(f"""
        SELECT h.normalized_name AS tag, COUNT(sh.story_id) AS uses
        FROM hashtags h
        JOIN update_hashtags sh ON sh.hashtag_id = h.id
        WHERE {' OR '.join(["h.normalized_name LIKE %s ESCAPE '!'"] * len(toks))}
        GROUP BY h.normalized_name
        ORDER BY CASE WHEN h.normalized_name LIKE %s ESCAPE '!' THEN 0 ELSE 1 END,
                 uses DESC, h.normalized_name ASC
        LIMIT {SUGGEST_TAGS}
    """, tuple(cons) + (prefix,))
    tags = [{'tag': r['tag'], 'uses': int(r['uses'])} for r in cursor.fetchall() or []]

    cursor.execute(f"""
        SELECT u.id, u.username, u.fullname, u.profile_picture, u.country
        FROM users u
        WHERE {owner_ok}{ex_users}
          AND ({' OR '.join(["(u.username LIKE %s ESCAPE '!' OR u.fullname LIKE %s ESCAPE '!')"] * len(toks))})
        ORDER BY CASE WHEN u.username LIKE %s ESCAPE '!' THEN 0
                      WHEN u.fullname LIKE %s ESCAPE '!' THEN 1 ELSE 2 END, u.username ASC
        LIMIT {SUGGEST_USERS}
    """, tuple(ex_par) + tuple(x for c in cons for x in (c, c)) + (prefix, prefix))
    users = [dict(r) for r in cursor.fetchall() or []]

    cursor.execute(f"""
        SELECT s.description
        FROM updates s JOIN users u ON u.id = s.user_id
        WHERE s.expires_at > NOW() AND s.privacy = 'public' AND s.fixed = 0
          AND ({' OR '.join(["s.description LIKE %s ESCAPE '!'"] * len(toks))})
        ORDER BY s.created_at DESC
        LIMIT 40
    """, tuple(cons))
    phrases, seen = [], set()
    for r in cursor.fetchall() or []:
        p = None
        for t in toks:
            p = _snippet(r['description'], t)
            if p:
                break
        if p and p.lower() not in seen:
            seen.add(p.lower())
            phrases.append(p)
        if len(phrases) >= SUGGEST_PHRASES:
            break
    return {'tags': tags, 'users': users, 'phrases': phrases, 'trending': False}


# ---------------------------------------------------------------------------
# Turning candidate rows into the JSON items the client renders
# ---------------------------------------------------------------------------
def build_items(cursor, rows, user_id, following_ids, *, fetch_audio_map,
                fetch_update_hashtags, utc_iso):
    """Batched (no per-update queries). `rows` are candidate rows."""
    if not rows:
        return []
    ids = [int(r['story_id']) for r in rows]
    owner_ids = list({int(r['user_id']) for r in rows})
    following = set(int(x) for x in (following_ids or []))

    audio_map = fetch_audio_map(cursor, ids)
    hashtag_map = fetch_update_hashtags(cursor, ids)

    tags_map = {}
    for chunk in _chunks(ids):
        cursor.execute(
            "SELECT st.story_id AS story_id, u2.id, u2.username, u2.fullname, u2.profile_picture "
            "FROM update_tags st JOIN users u2 ON u2.id = st.tagged_user_id "
            f"WHERE st.story_id IN ({_in(len(chunk))})", tuple(chunk))
        for r in cursor.fetchall() or []:
            tags_map.setdefault(int(r['story_id']), []).append({
                'id': r['id'], 'username': r['username'],
                'fullname': r['fullname'], 'profile_picture': r['profile_picture']})

    pos_map = {}
    for chunk in _chunks(owner_ids):
        try:
            cursor.execute(
                "SELECT user_id, position FROM user_rankings "
                f"WHERE user_id IN ({_in(len(chunk))})", tuple(chunk))
            for r in cursor.fetchall() or []:
                pos_map[int(r['user_id'])] = r['position']
        except Exception:
            pass

    liked = set()
    for chunk in _chunks(ids):
        cursor.execute(
            f"SELECT story_id FROM likes WHERE user_id = %s AND story_id IN ({_in(len(chunk))})",
            tuple([user_id] + chunk))
        liked.update(int(r['story_id']) for r in cursor.fetchall() or [])

    items = []
    for s in rows:
        sid, uid = int(s['story_id']), int(s['user_id'])
        items.append({
            'type': 'story', 'story_id': sid, 'user_id': uid,
            'username': s['username'], 'fullname': s['fullname'],
            'profile_picture': s.get('profile_picture') or None,
            'image_url': s['image_url'],
            'moment': s.get('moment') or None,
            'description': s.get('description') or None,
            'privacy': s['privacy'],
            'fixed': bool(s['fixed']) if s.get('fixed') is not None else False,
            'created_at': utc_iso(s.get('created_at')),
            'like_count': int(s.get('like_count') or 0),
            'country': s.get('country'),
            'source': s.get('source', 'other'),
            'position': pos_map.get(uid),
            'link': s.get('link'),
            'share_url': f"/s/{s['link']}" if s.get('link') else None,
            'audio': audio_map.get(sid),
            'hashtags': hashtag_map.get(sid, []),
            'tags': tags_map.get(sid, []),
            'is_liked': sid in liked,
            'creator_is_followed': uid in following,
            'discovery': bool(s.get('discovery')),
        })
    return items