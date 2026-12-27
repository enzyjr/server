# services/recent_likers.py
"""
Recent likers for a profile header ("65K Likes  (avatar)(avatar)(avatar)").

Cheap by design: it only looks at the owner's latest few updates and takes the
newest likes of each one (one small indexed read per update, sent as a single
UNION ALL), so a creator with millions of likes costs the same as one with ten.

Needs the index   likes (story_id, created_at)   -- see friends_indexes.sql
"""

UPDATE_WINDOW = 12      # newest updates looked at
PER_UPDATE    = 6       # newest likes read from each update
POOL         = 15      # distinct likers kept before filtering banned / blocked


def get_recent_likers(cursor, owner_id, viewer_id=None, limit=3):
    """Return up to `limit` of the newest distinct likers of owner's updates.

    Each item: {id, username, fullname, profile_picture}. Never raises: a
    profile must still load if this lookup fails.
    """
    try:
        cursor.execute(
            """
            SELECT id FROM updates
            WHERE user_id = %s
              AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (owner_id, UPDATE_WINDOW),
        )
        update_ids = [r['id'] for r in (cursor.fetchall() or [])]
        if not update_ids:
            return []

        branches = []
        params = []
        for i, sid in enumerate(update_ids):
            branches.append(
                "SELECT user_id, created_at FROM ("
                "SELECT user_id, created_at FROM likes "
                "WHERE story_id = %s AND user_id <> %s "
                "ORDER BY created_at DESC LIMIT " + str(int(PER_UPDATE)) +
                ") t" + str(i)
            )
            params.extend([sid, owner_id])

        cursor.execute(
            "SELECT user_id, MAX(created_at) AS last_at FROM ("
            + " UNION ALL ".join(branches) +
            ") x GROUP BY user_id ORDER BY last_at DESC LIMIT " + str(int(POOL)),
            tuple(params),
        )
        ordered = [r['user_id'] for r in (cursor.fetchall() or [])]
        if not ordered:
            return []

        marks = ','.join(['%s'] * len(ordered))
        sql = (
            "SELECT u.id, u.username, u.fullname, u.profile_picture "
            "FROM users u WHERE u.id IN (" + marks + ") "
            "AND (u.is_banned = 0 OR u.is_banned IS NULL) "
            "AND (u.is_admin_deleted = 0 OR u.is_admin_deleted IS NULL)"
        )
        args = list(ordered)
        if viewer_id:
            sql += (
                " AND NOT EXISTS (SELECT 1 FROM user_blocks b "
                "WHERE (b.blocker_id = %s AND b.blocked_id = u.id) "
                "OR (b.blocker_id = u.id AND b.blocked_id = %s))"
            )
            args += [viewer_id, viewer_id]
        cursor.execute(sql, tuple(args))
        by_id = {r['id']: r for r in (cursor.fetchall() or [])}

        out = []
        for uid in ordered:
            u = by_id.get(uid)
            if not u:
                continue
            out.append({
                'id': u['id'],
                'username': u.get('username'),
                'fullname': u.get('fullname'),
                'profile_picture': u.get('profile_picture'),
            })
            if len(out) >= limit:
                break
        return out
    except Exception as e:
        print(f"recent_likers skipped: {e}")
        return [] 