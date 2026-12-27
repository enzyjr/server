# notification_routes.py
from flask import Blueprint, request, jsonify
from datetime import datetime, timezone
from models.db import db
from services.jwt_service import verify_token

notification_bp = Blueprint("notification", __name__, url_prefix="/api/notifications")

print("✅ notification_routes.py LOADED — friends build v6 (added tab, rank medals, expired updates, update + comment wording)")


def get_user_id_from_request():
    auth_header = request.headers.get('Authorization')
    if not auth_header or not auth_header.startswith('Bearer '):
        return None
    token = auth_header.split(' ')[1]
    user_data = verify_token(token)
    if not user_data:
        return None
    return user_data.get('id')


# ==========================================
# SHARED HELPERS
# ==========================================

NOTIFICATION_TABLES = (
    'like_notifications',
    'follow_notifications',
    'new_update_notifications',
    'reply_notifications',
    'tag_notifications',
    'mention_notifications',
    'reply_like_notifications',
    'rank_notifications',
    'admin_action_notifications',   # remove this line to keep old READ admin
                                    # notices (e.g. appealable bans) forever
)


def _month_start_utc(arg):
    """
    Start of the current month as a naive UTC datetime.

    The client sends its LOCAL month start (as a UTC ISO string) so "this month"
    matches what the user sees. Anything more than 36h away from the server's
    own UTC month start is ignored, so a bad value can never wipe more than
    the user's own READ notifications around the month boundary.

    NOTE: assumes created_at columns are stored in UTC. If your DB stores
    server-local time, replace datetime.utcnow() with datetime.now().
    """
    now = datetime.utcnow()
    default = datetime(now.year, now.month, 1)
    if not arg:
        return default
    try:
        dt = datetime.fromisoformat(str(arg).replace('Z', '+00:00'))
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    except Exception:
        return default
    if abs((dt - default).total_seconds()) > 36 * 3600:
        return default
    return dt


def _cleanup_previous_months(cursor, user_id, month_start):
    """Delete READ notifications older than this month. Unread are never touched."""
    for table in NOTIFICATION_TABLES:
        try:
            cursor.execute(
                f"DELETE FROM {table} "
                f"WHERE user_id = %s AND is_read = 1 AND created_at < %s",
                (user_id, month_start)
            )
        except Exception as e:
            print(f"cleanup skip {table}: {e}")


def _count_previous_unread(cursor, user_id, month_start):
    """Raw count of UNREAD rows created before this month."""
    total = 0
    for table in NOTIFICATION_TABLES:
        try:
            cursor.execute(
                f"SELECT COUNT(*) AS count FROM {table} "
                f"WHERE user_id = %s AND is_read = 0 AND created_at < %s",
                (user_id, month_start)
            )
            row = cursor.fetchone()
            total += row['count'] if row else 0
        except Exception as e:
            print(f"previous-unread skip {table}: {e}")
    return total


# ==========================================
# GET NOTIFICATIONS
#   ?scope=current           (default) this month only; also deletes READ
#                            notifications from earlier months
#   ?scope=previous_unread   unread notifications from earlier months only
#   ?month_start=<ISO>       client's local month start (UTC ISO)
# ==========================================

@notification_bp.route("", methods=["GET"])
def get_notifications():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        offset = request.args.get('offset', 0, type=int)
        limit = request.args.get('limit', 20, type=int)

        scope = request.args.get('scope', 'current')
        if scope not in ('current', 'previous_unread'):
            scope = 'current'
        month_start = _month_start_utc(request.args.get('month_start'))

        conn = db.get_connection()
        with conn.cursor() as cursor:

            # Runs on every page load: read notifications from earlier months go away
            if scope == 'current':
                _cleanup_previous_months(cursor, user_id, month_start)
                conn.commit()

            all_notifications = []

            # ---------------- LIKE ----------------
            cursor.execute(
                """
                SELECT 'like' as type, ln.id, ln.user_id, ln.actor_id,
                    ln.story_id, NULL as reply_id, ln.message, ln.image_url,
                    ln.is_read, ln.created_at,
                    u.fullname as actor_fullname, u.username as actor_username,
                    u.profile_picture as actor_profile_picture,
                    s.user_id as story_owner_id,
                    NULL as mention_source,
                    NULL as reply_source,
                    CASE WHEN ln.story_id IS NOT NULL AND (s.id IS NULL OR (COALESCE(s.fixed, 0) = 0 AND s.expires_at IS NOT NULL AND s.expires_at <= NOW())) THEN 1 ELSE 0 END AS story_expired
                FROM like_notifications ln
                JOIN users u ON ln.actor_id = u.id
                LEFT JOIN updates s ON s.id = ln.story_id
                WHERE ln.user_id = %s
                ORDER BY ln.created_at DESC
                """, (user_id,)
            )
            all_notifications.extend(cursor.fetchall())

            # ---------------- FOLLOW ----------------
            cursor.execute(
                """
                SELECT 'follow' as type, fn.id, fn.user_id, fn.actor_id,
                    NULL as story_id, NULL as reply_id, fn.message, fn.image_url,
                    fn.is_read, fn.created_at,
                    u.fullname as actor_fullname, u.username as actor_username,
                    u.profile_picture as actor_profile_picture,
                    NULL as story_owner_id,
                    NULL as mention_source,
                    NULL as reply_source,
                    0 AS story_expired,
                    CASE WHEN EXISTS (
                        SELECT 1 FROM followers fb
                        WHERE fb.follower_id = fn.user_id
                          AND fb.following_id = fn.actor_id
                    ) THEN 1 ELSE 0 END AS actor_added_back
                FROM follow_notifications fn
                JOIN users u ON fn.actor_id = u.id
                WHERE fn.user_id = %s
                ORDER BY fn.created_at DESC
                """, (user_id,)
            )
            all_notifications.extend(cursor.fetchall())

            # ---------------- NEW UPDATE ----------------
            try:
                cursor.execute(
                    """
                    SELECT 'new_story' as type, nsn.id, nsn.user_id, nsn.actor_id,
                        nsn.story_id, NULL as reply_id, nsn.message, nsn.image_url,
                        nsn.is_read, nsn.created_at,
                        u.fullname as actor_fullname, u.username as actor_username,
                        u.profile_picture as actor_profile_picture,
                        s.user_id as story_owner_id,
                        NULL as mention_source,
                        NULL as reply_source,
                        CASE WHEN nsn.story_id IS NOT NULL AND (s.id IS NULL OR (COALESCE(s.fixed, 0) = 0 AND s.expires_at IS NOT NULL AND s.expires_at <= NOW())) THEN 1 ELSE 0 END AS story_expired
                    FROM new_update_notifications nsn
                    JOIN users u ON nsn.actor_id = u.id
                    LEFT JOIN updates s ON s.id = nsn.story_id
                    WHERE nsn.user_id = %s
                    ORDER BY nsn.created_at DESC
                    """, (user_id,)
                )
                all_notifications.extend(cursor.fetchall())
            except Exception as e:
                print(f"⚠️ new_story_notifications fetch skipped: {e}")

            # ---------------- REPLY ----------------
            cursor.execute(
                """
                SELECT 'reply' as type, rn.id, rn.user_id, rn.actor_id,
                    COALESCE(r.story_id, rn.story_id) as story_id,
                    rn.reply_id, rn.message, rn.image_url,
                    rn.is_read, rn.created_at,
                    u.fullname as actor_fullname, u.username as actor_username,
                    u.profile_picture as actor_profile_picture,
                    COALESCE(s.user_id, rn.user_id) as story_owner_id,
                    NULL as mention_source,
                    rn.source as reply_source,
                    CASE WHEN COALESCE(r.story_id, rn.story_id) IS NOT NULL AND (s.id IS NULL OR (COALESCE(s.fixed, 0) = 0 AND s.expires_at IS NOT NULL AND s.expires_at <= NOW())) THEN 1 ELSE 0 END AS story_expired
                FROM reply_notifications rn
                JOIN users u ON rn.actor_id = u.id
                LEFT JOIN replies r ON r.id = rn.reply_id
                LEFT JOIN updates s ON s.id = COALESCE(r.story_id, rn.story_id)
                WHERE rn.user_id = %s
                ORDER BY rn.created_at DESC
                """, (user_id,)
            )
            all_notifications.extend(cursor.fetchall())

            # ---------------- TAG ----------------
            cursor.execute(
                """
                SELECT 'tag' as type, tn.id, tn.user_id, tn.actor_id,
                    tn.story_id, NULL as reply_id, tn.message, tn.image_url,
                    tn.is_read, tn.created_at,
                    u.fullname as actor_fullname, u.username as actor_username,
                    u.profile_picture as actor_profile_picture,
                    COALESCE(s.user_id, tn.actor_id) as story_owner_id,
                    NULL as mention_source,
                    NULL as reply_source,
                    CASE WHEN tn.story_id IS NOT NULL AND (s.id IS NULL OR (COALESCE(s.fixed, 0) = 0 AND s.expires_at IS NOT NULL AND s.expires_at <= NOW())) THEN 1 ELSE 0 END AS story_expired
                FROM tag_notifications tn
                JOIN users u ON tn.actor_id = u.id
                LEFT JOIN updates s ON s.id = tn.story_id
                WHERE tn.user_id = %s
                ORDER BY tn.created_at DESC
                """, (user_id,)
            )
            all_notifications.extend(cursor.fetchall())

            # ---------------- MENTION ----------------
            cursor.execute(
                """
                SELECT 'mention' as type, mn.id, mn.user_id, mn.actor_id,
                    COALESCE(r.story_id, mn.story_id) as story_id,
                    mn.reply_id, mn.message, mn.image_url,
                    mn.is_read, mn.created_at,
                    u.fullname as actor_fullname, u.username as actor_username,
                    u.profile_picture as actor_profile_picture,
                    COALESCE(s.user_id, mn.actor_id) as story_owner_id,
                    mn.source as mention_source,
                    NULL as reply_source,
                    CASE WHEN COALESCE(r.story_id, mn.story_id) IS NOT NULL AND (s.id IS NULL OR (COALESCE(s.fixed, 0) = 0 AND s.expires_at IS NOT NULL AND s.expires_at <= NOW())) THEN 1 ELSE 0 END AS story_expired
                FROM mention_notifications mn
                JOIN users u ON mn.actor_id = u.id
                LEFT JOIN replies r ON r.id = mn.reply_id
                LEFT JOIN updates s ON s.id = COALESCE(r.story_id, mn.story_id)
                WHERE mn.user_id = %s
                ORDER BY mn.created_at DESC
                """, (user_id,)
            )
            all_notifications.extend(cursor.fetchall())

            # ---------------- REPLY LIKE ----------------
            cursor.execute(
                """
                SELECT 'reply_like' as type, rln.id, rln.user_id, rln.actor_id,
                    COALESCE(r.story_id, rln.story_id) as story_id,
                    rln.reply_id, rln.message, rln.image_url,
                    rln.is_read, rln.created_at,
                    u.fullname as actor_fullname, u.username as actor_username,
                    u.profile_picture as actor_profile_picture,
                    COALESCE(s.user_id, rln.actor_id) as story_owner_id,
                    NULL as mention_source,
                    NULL as reply_source,
                    CASE WHEN COALESCE(r.story_id, rln.story_id) IS NOT NULL AND (s.id IS NULL OR (COALESCE(s.fixed, 0) = 0 AND s.expires_at IS NOT NULL AND s.expires_at <= NOW())) THEN 1 ELSE 0 END AS story_expired
                FROM reply_like_notifications rln
                JOIN users u ON rln.actor_id = u.id
                LEFT JOIN replies r ON r.id = rln.reply_id
                LEFT JOIN updates s ON s.id = COALESCE(r.story_id, rln.story_id)
                WHERE rln.user_id = %s
                ORDER BY rln.created_at DESC
                """, (user_id,)
            )
            all_notifications.extend(cursor.fetchall())

            # ==========================================
            # ADMIN ACTIONS
            # ==========================================
            admin_cards = []
            try:
                cursor.execute("""
                    SELECT id, type AS admin_subtype, target_id, reason,
                           message, image_url, is_read, created_at
                    FROM admin_action_notifications
                    WHERE user_id = %s
                    ORDER BY created_at DESC
                    LIMIT 100
                """, (user_id,))
                for r in cursor.fetchall():
                    admin_cards.append({
                        'id': r['id'],
                        'type': 'admin',
                        'admin_subtype': r['admin_subtype'],
                        'target_id': r.get('target_id'),
                        'reason': r.get('reason'),
                        'message': r.get('message') or '',
                        'image_url': r.get('image_url'),
                        'is_read': bool(r.get('is_read', 0)),
                        'created_at': r['created_at'],
                    })
            except Exception as e:
                print(f"⚠️ admin_action_notifications fetch skipped: {e}")

            # ---------------- RANK (position upgrade cards) ----------------
            rank_cards = []
            try:
                cursor.execute("""
                    SELECT id, position, previous_position, message, image_url, is_read, created_at
                    FROM rank_notifications
                    WHERE user_id = %s
                    ORDER BY created_at DESC
                    LIMIT 100
                """, (user_id,))
                for r in cursor.fetchall():
                    rank_cards.append({
                        'id': r['id'], 'type': 'rank',
                        'position': r['position'],
                        'previous_position': r.get('previous_position'),
                        'message': r.get('message') or 'You moved up in the rankings',
                        'image_url': r.get('image_url'),
                        'is_read': bool(r.get('is_read', 0)),
                        'created_at': r['created_at'],
                    })
            except Exception as e:
                print(f"⚠️ rank_notifications fetch skipped: {e}")

            # ==========================================
            # SCOPE FILTER
            #   current          -> created this month
            #   previous_unread  -> created before this month AND still unread
            # ==========================================
            def _in_scope(n):
                ca = n.get('created_at')
                if not ca:
                    return False
                if scope == 'previous_unread':
                    return ca < month_start and not bool(n.get('is_read', 0))
                return ca >= month_start

            all_notifications = [n for n in all_notifications if _in_scope(n)]
            admin_cards = [n for n in admin_cards if _in_scope(n)]
            rank_cards = [n for n in rank_cards if _in_scope(n)]

            all_notifications.sort(key=lambda x: x['created_at'], reverse=True)

            # ==========================================
            # RUN-BASED AGGREGATION
            # ==========================================

            def _card_key(n):
                t = n['type']
                if t == 'like':
                    return ('like', str(n.get('story_id') or 0))
                if t == 'reply':
                    return ('reply', str(n.get('story_id') or 0),
                            n.get('reply_source') or 'story')
                if t == 'reply_like':
                    return ('reply_like', str(n.get('reply_id') or 0))
                if t == 'new_story':
                    # Bare key — grouping is driven by sort order, type
                    # changes (mediators), and read-status breaks below.
                    return ('new_story',)
                if t == 'follow':
                    # every add is its own card, so each has its own "Add back"
                    return ('follow', str(n['id']))
                if t in ('tag', 'mention'):
                    day = n['created_at'].date() if n.get('created_at') else None
                    return (t, str(day))
                return (t, str(n['id']))

            aggregated = []
            current = None

            for n in all_notifications:
                is_read = bool(n.get('is_read', 0))
                key = _card_key(n)

                # Read status is part of the merge condition:
                # a read notification breaks the run just like a
                # different type does.
                can_merge = (
                    current is not None
                    and current['type'] == n['type']
                    and current['key'] == key
                    and current['is_read'] == is_read
                )

                if not can_merge:
                    if current is not None:
                        aggregated.append(current)
                    current = {
                        'type': n['type'],
                        'key': key,
                        'story_id': n.get('story_id'),
                        'reply_id': n.get('reply_id'),
                        'story_owner_id': n.get('story_owner_id'),
                        'reply_source': n.get('reply_source'),
                        'mention_source': n.get('mention_source'),
                        'image_url': n.get('image_url'),
                        'story_expired': bool(n.get('story_expired')),
                        'is_read': is_read,
                        'created_at': n['created_at'],
                        'primary_id': n['id'],
                        '_actors': {},
                        '_actor_order': [],
                        '_rows': [],
                    }
                else:
                    current['is_read'] = current['is_read'] and is_read

                current['_rows'].append({
                    'id': n['id'],
                    'actor_id': n.get('actor_id'),
                    'actor_fullname': n.get('actor_fullname'),
                    'actor_username': n.get('actor_username'),
                    'actor_profile_picture': n.get('actor_profile_picture'),
                    'story_id': n.get('story_id'),
                    'reply_id': n.get('reply_id'),
                    'story_owner_id': n.get('story_owner_id'),
                    'mention_source': n.get('mention_source'),
                    'reply_source': n.get('reply_source'),
                    'story_expired': bool(n.get('story_expired')),
                    'created_at': n['created_at'],
                    'message': n.get('message'),
                })

                actor_id = n.get('actor_id')
                actor_key = actor_id if actor_id is not None else 'sys'
                if actor_key not in current['_actors']:
                    current['_actor_order'].append(actor_key)
                    current['_actors'][actor_key] = {
                        'id': actor_id,
                        'fullname': n.get('actor_fullname'),
                        'username': n.get('actor_username'),
                        'profile_picture': n.get('actor_profile_picture'),
                        'is_following': bool(n.get('actor_added_back')),
                        'created_at': n['created_at'],
                    }

                if n['created_at'] and current['created_at'] and \
                        n['created_at'] > current['created_at']:
                    current['created_at'] = n['created_at']
                    current['primary_id'] = n['id']
                    current['image_url'] = n.get('image_url')
                    current['story_expired'] = bool(n.get('story_expired'))
                    current['story_id'] = n.get('story_id')
                    current['reply_id'] = n.get('reply_id')
                    current['story_owner_id'] = n.get('story_owner_id')
                    current['reply_source'] = n.get('reply_source')
                    current['mention_source'] = n.get('mention_source')

            if current is not None:
                aggregated.append(current)

            # ==========================================
            # SHAPE OUTPUT
            # ==========================================
            NEW_UPDATE_OTHERS_CAP = 10  # "X and 10 others …"

            result_all = []
            for card in aggregated:
                actors = [card['_actors'][k] for k in card['_actor_order']]
                primary_actor = actors[0] if actors else None
                others_count = max(0, len(actors) - 1)

                t = card['type']
                name = (primary_actor or {}).get('fullname') or 'Someone'

                mention_in_reply = (card.get('mention_source') == 'reply')

                if others_count == 0:
                    if t == 'like':
                        message = f"{name} liked your update"
                    elif t == 'tag':
                        message = f"{name} tagged you in an update"
                    elif t == 'reply':
                        if card.get('reply_source') == 'reply':
                            message = f"{name} replied to your comment"
                        else:
                            message = f"{name} commented on your update"
                    elif t == 'reply_like':
                        message = f"{name} liked your comment"
                    elif t == 'mention':
                        if mention_in_reply:
                            message = f"{name} mentioned you in a comment"
                        else:
                            message = f"{name} mentioned you in an update"
                    elif t == 'follow':
                        message = f"{name} added you"
                    elif t == 'new_story':
                        message = f"{name} just posted a new update"
                    else:
                        message = f"{name}"
                else:
                    others_word = f"{others_count} other{'s' if others_count > 1 else ''}"
                    if t == 'like':
                        message = f"{name} and {others_word} liked your update"
                    elif t == 'tag':
                        message = f"{name} and {others_word} tagged you in an update"
                    elif t == 'reply':
                        if card.get('reply_source') == 'reply':
                            message = f"{name} and {others_word} replied to your comment"
                        else:
                            message = f"{name} and {others_word} commented on your update"
                    elif t == 'reply_like':
                        message = f"{name} and {others_word} liked your comment"
                    elif t == 'mention':
                        if mention_in_reply:
                            message = f"{name} and {others_word} mentioned you in a comment"
                        else:
                            message = f"{name} and {others_word} mentioned you in an update"
                    elif t == 'follow':
                        message = f"{name} and {others_word} added you"
                    elif t == 'new_story':
                        message = f"{name} and {others_word} just posted a new update"
                    else:
                        message = f"{name} and {others_word}"

                # Per-type display cap on aggregated actors / items
                if t == 'new_story':
                    actor_display_cap = NEW_UPDATE_OTHERS_CAP
                    item_display_cap = NEW_UPDATE_OTHERS_CAP + 1
                else:
                    actor_display_cap = 100
                    item_display_cap = 101

                aggregated_actors = []
                for a in actors[1:1 + actor_display_cap]:
                    aggregated_actors.append({
                        'id': a.get('id'),
                        'fullname': a.get('fullname'),
                        'username': a.get('username'),
                        'profile_picture': a.get('profile_picture')
                    })

                aggregated_items = []
                for row in card['_rows'][:item_display_cap]:
                    aggregated_items.append({
                        'id': row['id'],
                        'actor': {
                            'id': row['actor_id'],
                            'fullname': row['actor_fullname'],
                            'username': row['actor_username'],
                            'profile_picture': row['actor_profile_picture'],
                        } if row['actor_id'] is not None else None,
                        'story_id': row['story_id'],
                        'reply_id': row['reply_id'],
                        'story_owner_id': row['story_owner_id'],
                        'mention_source': row['mention_source'],
                        'reply_source': row['reply_source'],
                        'story_expired': bool(row.get('story_expired')),
                        'created_at': row['created_at'].isoformat()
                                       if row['created_at'] else None,
                    })

                expired = bool(card.get('story_expired')) and primary_actor is not None
                out_image = card.get('image_url')
                if expired and primary_actor.get('profile_picture'):
                    out_image = primary_actor.get('profile_picture')

                result_all.append({
                    'id': card['primary_id'],
                    'type': t,
                    'story_expired': expired,
                    'story_id': card.get('story_id'),
                    'reply_id': card.get('reply_id'),
                    'story_owner_id': card.get('story_owner_id'),
                    'reply_source': card.get('reply_source'),
                    'mention_source': card.get('mention_source'),
                    'message': message,
                    'image_url': out_image,
                    'is_read': bool(card.get('is_read', 0)),
                    'created_at': card['created_at'].isoformat()
                                   if card['created_at'] else None,
                    'aggregated_count': len(actors),
                    'aggregated_actors': aggregated_actors,
                    'aggregated_items': aggregated_items,
                    'group_key': None,
                    'group_key_extra': None,
                    'actor': {
                        'id': primary_actor.get('id'),
                        'fullname': primary_actor.get('fullname'),
                        'username': primary_actor.get('username'),
                        'profile_picture': primary_actor.get('profile_picture'),
                        'is_following': bool(primary_actor.get('is_following'))
                    } if primary_actor else None,
                })

            # ==========================================
            # ADMIN CARDS → append as standalone cards
            # ==========================================
            for ac in admin_cards:
                result_all.append({
                    'id': ac['id'],
                    'type': 'admin',
                    'admin_subtype': ac['admin_subtype'],
                    'target_id': ac['target_id'],
                    'reason': ac['reason'],
                    'story_id': None,
                    'reply_id': None,
                    'story_owner_id': None,
                    'reply_source': None,
                    'mention_source': None,
                    'message': ac['message'],
                    'image_url': ac['image_url'],
                    'is_read': ac['is_read'],
                    'created_at': ac['created_at'].isoformat() if ac['created_at'] else None,
                    'aggregated_count': 1,
                    'aggregated_actors': [],
                    'aggregated_items': [],
                    'group_key': None,
                    'group_key_extra': None,
                    'actor': None,
                })

            # ---- RANK CARDS → standalone cards; image_url is the card background
            for rc in rank_cards:
                result_all.append({
                    'id': rc['id'],
                    'type': 'rank',
                    'position': rc['position'],
                    'previous_position': rc['previous_position'],
                    'story_id': None, 'reply_id': None, 'story_owner_id': None,
                    'reply_source': None, 'mention_source': None,
                    'message': rc['message'],
                    'image_url': None,     # the page draws a medal circle from `position`
                    'is_read': rc['is_read'],
                    'created_at': rc['created_at'].isoformat() if rc['created_at'] else None,
                    'aggregated_count': 1, 'aggregated_actors': [], 'aggregated_items': [],
                    'group_key': None, 'group_key_extra': None, 'actor': None,
                })

            # Re-sort everything by created_at DESC (merged admin + regular)
            result_all.sort(
                key=lambda x: x.get('created_at') or '',
                reverse=True
            )

            # Unread rows from earlier months (drives the "Check (n) unread" button)
            previous_unread_count = _count_previous_unread(cursor, user_id, month_start)

            total = len(result_all)
            start = offset
            end = offset + limit
            paginated = result_all[start:end]

            return jsonify({
                'success': True,
                'notifications': paginated,
                'total': total,
                'offset': offset,
                'limit': limit,
                'has_more': end < total,
                'scope': scope,
                'previous_unread_count': previous_unread_count
            }), 200

    except Exception as e:
        print("Error in get_notifications:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# UNREAD COUNT
# ==========================================

@notification_bp.route("/unread-count", methods=["GET"])
def get_unread_count():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            count = 0
            # ?type=follow -> only "added you" notifications (Messages page red dot)
            only = (request.args.get('type') or '').strip().lower()
            tables = ('follow_notifications',) if only == 'follow' else NOTIFICATION_TABLES
            for table in tables:
                try:
                    cursor.execute(
                        f"SELECT COUNT(*) as count FROM {table} "
                        f"WHERE user_id = %s AND is_read = 0",
                        (user_id,)
                    )
                    row = cursor.fetchone()
                    count += row['count'] if row else 0
                except Exception as tbl_err:
                    print(f"unread-count skip {table}: {tbl_err}")

            return jsonify({'success': True, 'count': count}), 200
    except Exception as e:
        print("Error in get_unread_count:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# MARK READ
# ==========================================

@notification_bp.route("/mark-read", methods=["POST"])
def mark_read():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        notification_id = data.get('id')
        notif_type = data.get('type')
        update_id = data.get('story_id')
        reply_id = data.get('reply_id')
        group_key = data.get('group_key')
        before = data.get('before')

        if not notification_id or not notif_type:
            return jsonify({'success': False, 'message': 'ID and type required'}), 400

        use_before = bool(before)
        before_dt = None
        if use_before:
            try:
                before_dt = datetime.fromisoformat(str(before).replace('Z', '+00:00'))
            except Exception:
                use_before = False

        conn = db.get_connection()
        with conn.cursor() as cursor:
            if notif_type == 'admin':
                cursor.execute(
                    "UPDATE admin_action_notifications SET is_read = 1 "
                    "WHERE id = %s AND user_id = %s",
                    (notification_id, user_id)
                )

            elif notif_type == 'rank':
                cursor.execute(
                    "UPDATE rank_notifications SET is_read = 1 "
                    "WHERE id = %s AND user_id = %s",
                    (notification_id, user_id)
                )

            elif notif_type == 'like':
                if update_id:
                    if use_before:
                        cursor.execute(
                            "UPDATE like_notifications SET is_read = 1 "
                            "WHERE user_id = %s AND story_id = %s AND created_at <= %s",
                            (user_id, update_id, before_dt))
                    else:
                        cursor.execute(
                            "UPDATE like_notifications SET is_read = 1 "
                            "WHERE user_id = %s AND story_id = %s",
                            (user_id, update_id))
                else:
                    cursor.execute(
                        "UPDATE like_notifications SET is_read = 1 "
                        "WHERE id = %s AND user_id = %s",
                        (notification_id, user_id))

            elif notif_type == 'tag':
                if use_before:
                    day = before_dt.date()
                    cursor.execute(
                        "UPDATE tag_notifications SET is_read = 1 "
                        "WHERE user_id = %s AND DATE(created_at) = %s AND created_at <= %s",
                        (user_id, day, before_dt))
                else:
                    cursor.execute(
                        "UPDATE tag_notifications SET is_read = 1 "
                        "WHERE user_id = %s AND story_id = %s",
                        (user_id, update_id))

            elif notif_type == 'reply':
                if update_id:
                    if use_before:
                        cursor.execute(
                            "UPDATE reply_notifications SET is_read = 1 "
                            "WHERE user_id = %s AND story_id = %s AND created_at <= %s",
                            (user_id, update_id, before_dt))
                    else:
                        cursor.execute(
                            "UPDATE reply_notifications SET is_read = 1 "
                            "WHERE user_id = %s AND story_id = %s",
                            (user_id, update_id))
                else:
                    cursor.execute(
                        "UPDATE reply_notifications SET is_read = 1 "
                        "WHERE id = %s AND user_id = %s",
                        (notification_id, user_id))

            elif notif_type == 'reply_like':
                if reply_id:
                    if use_before:
                        cursor.execute(
                            "UPDATE reply_like_notifications SET is_read = 1 "
                            "WHERE user_id = %s AND reply_id = %s AND created_at <= %s",
                            (user_id, reply_id, before_dt))
                    else:
                        cursor.execute(
                            "UPDATE reply_like_notifications SET is_read = 1 "
                            "WHERE user_id = %s AND reply_id = %s",
                            (user_id, reply_id))
                else:
                    cursor.execute(
                        "UPDATE reply_like_notifications SET is_read = 1 "
                        "WHERE id = %s AND user_id = %s",
                        (notification_id, user_id))

            elif notif_type == 'mention':
                if use_before:
                    day = before_dt.date()
                    cursor.execute(
                        "UPDATE mention_notifications SET is_read = 1 "
                        "WHERE user_id = %s AND DATE(created_at) = %s AND created_at <= %s",
                        (user_id, day, before_dt))
                else:
                    if update_id and reply_id:
                        cursor.execute(
                            "UPDATE mention_notifications SET is_read = 1 "
                            "WHERE user_id = %s AND story_id = %s AND reply_id = %s",
                            (user_id, update_id, reply_id))
                    elif update_id:
                        cursor.execute(
                            "UPDATE mention_notifications SET is_read = 1 "
                            "WHERE user_id = %s AND story_id = %s AND reply_id IS NULL",
                            (user_id, update_id))
                    else:
                        cursor.execute(
                            "UPDATE mention_notifications SET is_read = 1 "
                            "WHERE id = %s AND user_id = %s",
                            (notification_id, user_id))

            elif notif_type == 'follow':
                # every add is its own card
                cursor.execute(
                    "UPDATE follow_notifications SET is_read = 1 "
                    "WHERE id = %s AND user_id = %s",
                    (notification_id, user_id))

            elif notif_type == 'new_story':
                cursor.execute(
                    "UPDATE new_update_notifications SET is_read = 1 "
                    "WHERE id = %s AND user_id = %s",
                    (notification_id, user_id))

            else:
                return jsonify({'success': False, 'message': 'Invalid type'}), 400

            conn.commit()
            return jsonify({'success': True, 'message': 'Marked as read'}), 200
    except Exception as e:
        print("Error in mark_read:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# MARK ALL READ
# ==========================================

@notification_bp.route("/mark-all-read", methods=["POST"])
def mark_all_read():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            for table in NOTIFICATION_TABLES:
                try:
                    cursor.execute(
                        f"UPDATE {table} SET is_read = 1 "
                        f"WHERE user_id = %s AND is_read = 0",
                        (user_id,))
                except Exception as tbl_err:
                    print(f"mark-all-read skip {table}: {tbl_err}")
            conn.commit()
            return jsonify({'success': True, 'message': 'All marked as read'}), 200
    except Exception as e:
        print("Error in mark_all_read:", str(e))
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# DELETE SINGLE
# ==========================================

@notification_bp.route("/delete", methods=["POST"])
def delete_notification():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        data = request.json or {}
        notification_id = data.get('id')
        notif_type = data.get('type')
        update_id = data.get('story_id')
        reply_id = data.get('reply_id')
        group_key = data.get('group_key')
        before = data.get('before')

        if not notification_id or not notif_type:
            return jsonify({'success': False, 'message': 'ID and type required'}), 400

        use_before = bool(before)
        before_dt = None
        if use_before:
            try:
                before_dt = datetime.fromisoformat(str(before).replace('Z', '+00:00'))
            except Exception:
                use_before = False

        conn = db.get_connection()
        with conn.cursor() as cursor:
            if notif_type == 'admin':
                cursor.execute(
                    "DELETE FROM admin_action_notifications "
                    "WHERE id = %s AND user_id = %s",
                    (notification_id, user_id)
                )
            elif notif_type == 'rank':
                cursor.execute(
                    "DELETE FROM rank_notifications "
                    "WHERE id = %s AND user_id = %s",
                    (notification_id, user_id)
                )
            elif notif_type == 'like':
                if update_id:
                    cursor.execute("DELETE FROM like_notifications "
                                   "WHERE user_id = %s AND story_id = %s",
                                   (user_id, update_id))
                else:
                    cursor.execute("DELETE FROM like_notifications "
                                   "WHERE id = %s AND user_id = %s",
                                   (notification_id, user_id))
            elif notif_type == 'tag':
                if use_before:
                    day = before_dt.date()
                    cursor.execute("DELETE FROM tag_notifications "
                                   "WHERE user_id = %s AND DATE(created_at) = %s AND created_at <= %s",
                                   (user_id, day, before_dt))
                elif update_id:
                    cursor.execute("DELETE FROM tag_notifications "
                                   "WHERE user_id = %s AND story_id = %s",
                                   (user_id, update_id))
                else:
                    cursor.execute("DELETE FROM tag_notifications "
                                   "WHERE id = %s AND user_id = %s",
                                   (notification_id, user_id))
            elif notif_type == 'reply':
                if update_id:
                    cursor.execute("DELETE FROM reply_notifications "
                                   "WHERE user_id = %s AND story_id = %s",
                                   (user_id, update_id))
                else:
                    cursor.execute("DELETE FROM reply_notifications "
                                   "WHERE id = %s AND user_id = %s",
                                   (notification_id, user_id))
            elif notif_type == 'reply_like':
                if reply_id:
                    cursor.execute("DELETE FROM reply_like_notifications "
                                   "WHERE user_id = %s AND reply_id = %s",
                                   (user_id, reply_id))
                else:
                    cursor.execute("DELETE FROM reply_like_notifications "
                                   "WHERE id = %s AND user_id = %s",
                                   (notification_id, user_id))
            elif notif_type == 'mention':
                if use_before:
                    day = before_dt.date()
                    cursor.execute("DELETE FROM mention_notifications "
                                   "WHERE user_id = %s AND DATE(created_at) = %s AND created_at <= %s",
                                   (user_id, day, before_dt))
                elif update_id and reply_id:
                    cursor.execute("DELETE FROM mention_notifications "
                                   "WHERE user_id = %s AND story_id = %s AND reply_id = %s",
                                   (user_id, update_id, reply_id))
                elif update_id:
                    cursor.execute("DELETE FROM mention_notifications "
                                   "WHERE user_id = %s AND story_id = %s AND reply_id IS NULL",
                                   (user_id, update_id))
                else:
                    cursor.execute("DELETE FROM mention_notifications "
                                   "WHERE id = %s AND user_id = %s",
                                   (notification_id, user_id))
            elif notif_type == 'follow':
                # every add is its own card
                cursor.execute("DELETE FROM follow_notifications "
                               "WHERE id = %s AND user_id = %s",
                               (notification_id, user_id))
            elif notif_type == 'new_story':
                cursor.execute("DELETE FROM new_update_notifications "
                               "WHERE id = %s AND user_id = %s",
                               (notification_id, user_id))
            else:
                return jsonify({'success': False, 'message': 'Invalid type'}), 400

            conn.commit()
            return jsonify({'success': True, 'message': 'Deleted'}), 200
    except Exception as e:
        print("Error in delete_notification:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500


# ==========================================
# CLEAR ALL
# ==========================================

@notification_bp.route("/clear-all", methods=["POST"])
def clear_all_notifications():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        conn = db.get_connection()
        with conn.cursor() as cursor:
            for table in NOTIFICATION_TABLES:
                try:
                    cursor.execute(f"DELETE FROM {table} WHERE user_id = %s", (user_id,))
                except Exception as tbl_err:
                    print(f"clear-all skip {table}: {tbl_err}")
            conn.commit()
            return jsonify({'success': True, 'message': 'All cleared'}), 200
    except Exception as e:
        print("Error in clear_all_notifications:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500 