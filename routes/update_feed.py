"""Reading updates: feed, search, one update, a user's updates, moments."""

from flask import request, jsonify
import time
import random
import secrets
from models.db import db
import services.storage_service as storage
from services.ad_selector import select_ads_for_feed
from config import MAX_ADS_PER_FEED
# ── Ban expiry sweep ─────────────────────────────────────
try:
    from services.ban_service import sweep_expired_bans
except Exception:
    def sweep_expired_bans(force=False):
        return 0
from services.hashtag_service import fetch_update_hashtags
from services.interest_service import get_user_interest_lookup, score_update_for_user
from services import feed_service as feedsvc
from routes.update_common import _EXPIRE_CHECK_COOLDOWN_SECONDS, _account_state, _utc_iso, get_user_id_from_request, maybe_check_expired_updates, parse_tags_json, update_bp


_last_campaign_expire_check = 0

def maybe_expire_campaigns():
    global _last_campaign_expire_check
    now = time.time()
    if now - _last_campaign_expire_check < _EXPIRE_CHECK_COOLDOWN_SECONDS:
        return 0
    _last_campaign_expire_check = now
    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            # Archive finished campaigns exactly like the advertiser pages do (history row, counters reset).
            # This used to just set status = 3, which left clicks and spend on the ad and no history entry.
            from routes.advertise_common import _archive_expired_campaigns
            return _archive_expired_campaigns(cursor)
    except Exception as e:
        print(f"maybe_expire_campaigns error: {e}")
        return 0
    finally:
        db.return_connection(conn)

def are_mutual_followers(cursor, user_a, user_b):
    try:
        cursor.execute("""
            SELECT
                EXISTS(SELECT 1 FROM followers WHERE follower_id = %s AND following_id = %s) AS a,
                EXISTS(SELECT 1 FROM followers WHERE follower_id = %s AND following_id = %s) AS b
        """, (user_a, user_b, user_b, user_a))
        r = cursor.fetchone() or {}
        return bool(r.get('a')) and bool(r.get('b'))
    except Exception as e:
        print(f"⚠️ are_mutual_followers failed: {e}")
        return False

def can_view_user_updates(cursor, viewer_id, owner_id):
    if int(viewer_id) == int(owner_id):
        return True, None, True
    cursor.execute("""
        SELECT 1 FROM user_blocks
        WHERE blocker_id = %s AND blocked_id = %s LIMIT 1
    """, (owner_id, viewer_id))
    if cursor.fetchone():
        return False, 'blocked', False
    are_friends = are_mutual_followers(cursor, viewer_id, owner_id)
    cursor.execute("""
        SELECT COALESCE(is_private, 0) AS is_private
        FROM user_settings WHERE user_id = %s
    """, (owner_id,))
    row = cursor.fetchone()
    is_private = bool(row and row.get('is_private'))
    if is_private and not are_friends:
        return False, 'private_account', False
    return True, None, are_friends

def update_visible_to_viewer(update, viewer_id, owner_id, are_friends):
    if int(viewer_id) == int(owner_id):
        return True
    privacy = (update.get('privacy') or 'public').lower()
    if privacy == 'public':
        return True
    if privacy in ('private', 'friends'):
        return bool(are_friends)
    return True

def _get_private_non_mutual_ids(cursor, viewer_id):
    try:
        cursor.execute("""
            SELECT us.user_id FROM user_settings us
            WHERE COALESCE(us.is_private, 0) = 1
        """)
        private_ids = {row['user_id'] for row in cursor.fetchall()}
        cursor.execute("""
            SELECT f1.following_id AS uid
            FROM followers f1
            JOIN followers f2
              ON f2.follower_id = f1.following_id
             AND f2.following_id = f1.follower_id
            WHERE f1.follower_id = %s
        """, (viewer_id,))
        mutual_ids = {row['uid'] for row in cursor.fetchall()}
        private_ids.discard(viewer_id)
        return list(private_ids - mutual_ids)
    except Exception as e:
        print(f"_get_private_non_mutual_ids error: {e}")
        return []

def _row_to_audio_dict(row):
    if not row or not row.get('audio_url'):
        return None
    audio_url = row['audio_url']
    is_available = True
    try:
        if audio_url.startswith('/static/'):
            is_available = storage.exists(audio_url)
    except Exception:
        is_available = False
    return {
        'id': row['id'],
        'original_filename': row['original_filename'],
        'display_name': row['original_filename'],
        'filename': row['filename'],
        'audio_url': audio_url,
        'mime_type': row['mime_type'],
        'file_size': row['file_size'],
        'duration': float(row['duration']) if row.get('duration') is not None else None,
        'trim_start': float(row['trim_start']) if row.get('trim_start') is not None else None,
        'trim_end': float(row['trim_end']) if row.get('trim_end') is not None else None,
        'is_available': bool(is_available),
    }

def fetch_audio_map(cursor, update_ids):
    audio_map = {}
    if not update_ids:
        return audio_map
    unique_ids = []
    for sid in update_ids:
        try:
            sid_int = int(sid)
        except (TypeError, ValueError):
            continue
        if sid_int not in unique_ids:
            unique_ids.append(sid_int)
    if not unique_ids:
        return audio_map
    placeholders = ','.join(['%s'] * len(unique_ids))
    cursor.execute(f"""
        SELECT st.id AS story_id,
               ss.id, ss.original_filename, ss.filename, ss.audio_url,
               ss.mime_type, ss.file_size, ss.duration,
               ss.trim_start, ss.trim_end
        FROM updates st
        JOIN update_sounds ss ON ss.id = st.sound_id
        WHERE st.id IN ({placeholders})
    """, tuple(unique_ids))
    for row in cursor.fetchall():
        audio_map[int(row['story_id'])] = _row_to_audio_dict(row)
    missing = [sid for sid in unique_ids if sid not in audio_map]
    if missing:
        placeholders2 = ','.join(['%s'] * len(missing))
        cursor.execute(f"""
            SELECT ss.story_id AS story_id,
                   ss.id, ss.original_filename, ss.filename, ss.audio_url,
                   ss.mime_type, ss.file_size, ss.duration,
                   ss.trim_start, ss.trim_end
            FROM update_sounds ss
            WHERE ss.story_id IN ({placeholders2})
        """, tuple(missing))
        for row in cursor.fetchall():
            sid = int(row['story_id'])
            if sid in audio_map:
                continue
            audio_map[sid] = _row_to_audio_dict(row)
            try:
                cursor.execute(
                    "UPDATE updates SET sound_id = %s WHERE id = %s AND (sound_id IS NULL OR sound_id <> %s)",
                    (row['id'], sid, row['id'])
                )
            except Exception:
                pass
    return audio_map

def get_action_text(ad_type):
    types = {
        'E-commerce': 'Shop Now', 'Technology': 'Learn More',
        'Entertainment': 'Watch Now', 'Food': 'Order Now',
        'Fashion': 'Explore', 'Health': 'Get Started',
        'Education': 'Enroll Now', 'Finance': 'Apply Now',
        'Real Estate': 'View Properties', 'Travel': 'Book Now',
        'Automotive': 'Test Drive', 'Sports': 'Join Now',
        'Music': 'Listen Now', 'Game': 'Play Now',
        'Other': 'Learn More', 'General': 'Learn More'
    }
    return types.get(ad_type, 'Learn More')

AD_MIN_UPDATES = 4         # fewer updates than this -> no ads at all

AD_MIN_POOL = 4         # even on short pages at least this many distinct ads compete

AD_POOL_SIZE = 8         # min. number of distinct ads requested from the selector

AD_FIRST_MIN = 3        # first ad appears after 3..5 updates

AD_FIRST_MAX = 5

AD_GAP_MIN = 5          # after an ad, at least 5 updates must appear before it gets another

AD_GAP_MAX = 9          # chance; the next ad then lands randomly on the 6th..10th slot

                        # (NOT every 5 updates - the position is random each time)
AD_GAP_FLOOR = 5        # hard rule: even the best-paying ad is never closer than 5 updates

def _ad_cpc(ad):
    try:
        return max(0, int(ad.get('_cpc') or 0))
    except (TypeError, ValueError):
        return 0

def _ad_weights(ads, pool, first=False, counts=None, total=0):
    """Selection weight per candidate index.

    Higher CPC => somewhat more often, but only a little: the weight is linear in
    the CPC ratio on top of a generous base, so even a 10x higher bid is shown
    roughly 1.5-2x as often, never exclusively. A fairness term lowers the weight
    of an ad the more of the slots it already holds, so no single ad can take
    over the feed."""
    counts = counts or {}
    max_cpc = max((_ad_cpc(a) for a in ads), default=0) or 1
    out = []
    for i in pool:
        f = _ad_cpc(ads[i]) / max_cpc                    # 0..1
        w = (0.55 + 0.45 * f) * (1.0 / (1.0 + 0.10 * i))
        if first:
            w *= (0.6 + 0.8 * f)                         # best payer tends to open the run
        share = counts.get(i, 0) / total if total else 0.0
        w *= 1.0 / (1.0 + 2.5 * share * len(ads)) if len(ads) > 1 else 1.0
        out.append(max(w, 0.02))
    return out

def _pick_ad_for_slot(ads, recent, rng, first=False, counts=None):
    """Weighted pick: higher CPC slightly favoured, every qualifying ad still
    gets turns. The same ad may repeat, just never back to back (and not within
    the last two slots when there are plenty of other ads)."""
    n = len(ads)
    keep = 2 if n >= 6 else 1
    block = set(recent[-min(n - 1, keep):]) if n > 1 else set()
    pool = [i for i in range(n) if i not in block] or list(range(n))
    weights = _ad_weights(ads, pool, first, counts, len(recent))
    r = rng.random() * sum(weights)
    acc = 0.0
    for i, w in zip(pool, weights):
        acc += w
        if r <= acc:
            return i
    return pool[-1]

def _slot_gap(ad, ads, rng, first=False):
    """Updates before the next ad. Higher CPC => the slot comes sooner."""
    max_cpc = max((_ad_cpc(a) for a in ads), default=0) or 1
    f = _ad_cpc(ad) / max_cpc
    lo, hi = (AD_FIRST_MIN, AD_FIRST_MAX) if first else (AD_GAP_MIN, AD_GAP_MAX)
    gap = rng.randint(lo, hi)
    floor = 2 if first else AD_GAP_FLOOR
    return max(floor, int(round(gap * (1.0 - 0.4 * f))))

def interleave_updates_and_ads(updates, ads, ad_ratio=None, rng=None):
    """Insert ads at RANDOM but regular intervals through the whole list.
    Higher-CPC ads are picked more often and their slots come earlier (the
    first ad can land after just 2 updates). Ads are reused as often as
    needed: a single qualifying ad simply repeats at each slot. Every
    placement gets its own `ad_instance` id so the client can tell repeats
    apart (impressions, de-duplication)."""
    if not ads:
        return updates
    if not updates:
        return [{k: v for k, v in a.items() if not k.startswith('_')} for a in ads]
    rng = rng or random.Random()

    result, recent, counts = [], [], {}
    upcoming = _pick_ad_for_slot(ads, recent, rng, first=True, counts=counts)
    next_slot = _slot_gap(ads[upcoming], ads, rng, first=True)
    since_ad = 0
    for idx, update in enumerate(updates):
        result.append(update)
        since_ad += 1
        is_last = idx == len(updates) - 1
        if since_ad >= next_slot and not is_last:
            k = upcoming
            recent.append(k)
            counts[k] = counts.get(k, 0) + 1
            ad = {kk: vv for kk, vv in ads[k].items() if not kk.startswith('_')}
            ad['ad_instance'] = f"{ad.get('ad_id')}-{secrets.token_hex(4)}"
            result.append(ad)
            since_ad = 0
            upcoming = _pick_ad_for_slot(ads, recent, rng, counts=counts)
            next_slot = _slot_gap(ads[upcoming], ads, rng)
    return result

def build_feed_ads(cursor, user_id, user_country, hidden_ad_ids, update_count=None):
    # Ads are re-used across slots, but never more distinct ads than the
    # updates on this page can use (one slot per AD_GAP_MIN updates).
    pool = max(int(MAX_ADS_PER_FEED or 0), AD_POOL_SIZE)
    if update_count is not None:
        pool = min(pool, max(AD_MIN_POOL, update_count // AD_GAP_MIN))
    ads = select_ads_for_feed(
        user_id, user_country, hidden_ad_ids, max_ads=pool
    )
    if not ads:
        return []
    ad_ids = [a["id"] for a in ads]
    audio_map = {}
    if ad_ids:
        placeholders = ",".join(["%s"] * len(ad_ids))
        cursor.execute(f"""
            SELECT ss.ad_id AS ad_id,
                   ss.id, ss.original_filename, ss.filename, ss.audio_url,
                   ss.mime_type, ss.file_size, ss.duration,
                   ss.trim_start, ss.trim_end
            FROM update_sounds ss
            WHERE ss.ad_id IN ({placeholders})
              AND ss.source_type = 'ad'
              AND (ss.is_admin_deleted = 0 OR ss.is_admin_deleted IS NULL)
            ORDER BY ss.id DESC
        """, tuple(ad_ids))
        for row in cursor.fetchall():
            ad_id = row.get("ad_id")
            if ad_id is None:
                continue
            if int(ad_id) not in audio_map:
                audio_map[int(ad_id)] = _row_to_audio_dict(row)
    out = []
    for ad in ads:
        # NOTE: deliveries are NOT recorded here any more. A feed fetch is not
        # a view — refreshes, load-more and 30s background refreshes would
        # inflate ad_deliveries and trip the frequency cap, so ads silently
        # disappeared. They are recorded per real placement shown
        # (POST /api/ad/delivered, called when the ad is on screen).
        out.append({
            "type": "ad",
            "ad_id": ad["id"],
            "campaign_id": ad["id"],
            "business_name": ad["business_name"],
            "description": ad["description"],
            "video_url": ad.get("video_url"),
            "image_url": ad.get("image_url"),
            "link": ad["link"],
            "ad_type": ad["type"],
            "action_text": get_action_text(ad["type"]),
            "created_at": _utc_iso(ad.get("created_at")),
            "like_count": 0,
            "is_liked": False,
            "position": None,
            "source": "ad",
            "audio": audio_map.get(int(ad["id"])),
            "_cpc": int(ad.get("_cpc") or 0),   # internal; stripped before sending
            "is_global": (ad.get("region") in (None, "", "GLOBAL")),
        })
    return out

@update_bp.route("/updates", methods=["GET"])
@update_bp.route("/stories", methods=["GET"])   # old URL, kept for existing apps
def get_updates():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        try:
            sweep_expired_bans()
        except Exception:
            pass
        maybe_check_expired_updates()
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                SELECT s.id, s.user_id, s.image_url, s.moment, s.description,
                       s.privacy, s.fixed, s.created_at, s.updated_at, s.link,
                       u.username, u.fullname, u.profile_picture, u.country,
                       COALESCE((SELECT COUNT(*) FROM likes WHERE story_id = s.id), 0) as like_count,
                       COALESCE((SELECT COUNT(*) FROM update_views WHERE story_id = s.id), 0) as viewer_count,
                       (SELECT JSON_ARRAYAGG(JSON_OBJECT(
                            'id', u2.id, 'username', u2.username,
                            'fullname', u2.fullname, 'profile_picture', u2.profile_picture))
                        FROM update_tags st
                        JOIN users u2 ON u2.id = st.tagged_user_id
                        WHERE st.story_id = s.id) AS tags_json
                FROM updates s
                JOIN users u ON s.user_id = u.id
                WHERE s.user_id = %s
                  AND (s.fixed = 1 OR s.expires_at > NOW() OR s.expires_at IS NULL)
                  AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                ORDER BY s.fixed DESC, s.created_at DESC
            """, (user_id,))
            updates_rows = cursor.fetchall()
            update_ids = [row['id'] for row in updates_rows]
            audio_map = fetch_audio_map(cursor, update_ids)
            hashtag_map = fetch_update_hashtags(cursor, update_ids)
            position = None
            cursor.execute("SELECT position FROM user_rankings WHERE user_id = %s", (user_id,))
            rank_data = cursor.fetchone()
            if rank_data:
                position = rank_data['position']
            cursor.execute("SELECT following_id FROM followers WHERE follower_id = %s", (user_id,))
            following_set = {int(r['following_id']) for r in cursor.fetchall()}
            update_list = []
            for update in updates_rows:
                audio_obj = audio_map.get(int(update['id']))
                cursor.execute(
                    "SELECT id FROM likes WHERE story_id = %s AND user_id = %s",
                    (update['id'], user_id)
                )
                is_liked = cursor.fetchone() is not None
                update_list.append({
                    'id': update['id'], 'user_id': update['user_id'],
                    'username': update['username'], 'fullname': update['fullname'],
                    'profile_picture': update.get('profile_picture') or None,
                    'image_url': update['image_url'], 'moment': update['moment'],
                    'description': update['description'], 'privacy': update['privacy'],
                    'fixed': bool(update['fixed']),
                    'link': update.get('link'),
                    'share_url': f"/s/{update['link']}" if update.get('link') else None,
                    'created_at': _utc_iso(update['created_at']),
                    'updated_at': _utc_iso(update.get('updated_at')),
                    'position': position,
                    'like_count': update['like_count'] or 0,
                    'is_liked': is_liked,
                    'viewer_count': update['viewer_count'] or 0,
                    'audio': audio_obj,
                    'hashtags': hashtag_map.get(int(update['id']), []),
                    'tags': parse_tags_json(update.get('tags_json')),
                    'creator_is_followed': int(update['user_id']) in following_set,
                })
            return jsonify({'success': True, 'stories': update_list}), 200
    except Exception as e:
        print("Error in get_stories:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/updates/user/<int:user_id>", methods=["GET"])
@update_bp.route("/stories/user/<int:user_id>", methods=["GET"])   # old URL, kept for existing apps
def get_user_updates(user_id):
    try:
        viewer_id = get_user_id_from_request()
        if not viewer_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            banned, deleted = _account_state(cursor, user_id)
            if banned or deleted:
                return jsonify({
                    'success': True, 'stories': [], 'blocked': True,
                    'reason': 'deleted' if deleted else 'banned'
                }), 200

            allowed, reason, are_friends = can_view_user_updates(cursor, viewer_id, user_id)
            if not allowed:
                return jsonify({'success': True, 'stories': [], 'blocked': True, 'reason': reason}), 200
            cursor.execute("SELECT id FROM users WHERE id = %s", (user_id,))
            if not cursor.fetchone():
                return jsonify({'success': True, 'stories': [], 'blocked': True, 'reason': 'not_found'}), 200
            cursor.execute("""
                SELECT s.id as story_id, s.user_id, s.image_url, s.moment, s.description,
                       s.privacy, s.fixed, s.created_at, s.link,
                       u.username, u.fullname, u.profile_picture, u.country,
                       COALESCE((SELECT COUNT(*) FROM likes WHERE story_id = s.id), 0) as like_count,
                       (SELECT JSON_ARRAYAGG(JSON_OBJECT(
                            'id', u2.id, 'username', u2.username,
                            'fullname', u2.fullname, 'profile_picture', u2.profile_picture))
                        FROM update_tags st
                        JOIN users u2 ON u2.id = st.tagged_user_id
                        WHERE st.story_id = s.id) AS tags_json
                FROM updates s
                JOIN users u ON s.user_id = u.id
                WHERE s.user_id = %s
                  AND (s.fixed = 1 OR s.expires_at > NOW() OR s.expires_at IS NULL)
                  AND (s.is_admin_deleted = 0 OR s.is_admin_deleted IS NULL)
                ORDER BY s.fixed DESC, s.created_at DESC
            """, (user_id,))
            raw_updates = cursor.fetchall()
            updates_rows = [s for s in raw_updates if update_visible_to_viewer(s, viewer_id, user_id, are_friends)]
            update_ids = [row['story_id'] for row in updates_rows]
            audio_map = fetch_audio_map(cursor, update_ids)
            hashtag_map = fetch_update_hashtags(cursor, update_ids)
            position = None
            cursor.execute("SELECT position FROM user_rankings WHERE user_id = %s", (user_id,))
            rank_data = cursor.fetchone()
            if rank_data:
                position = rank_data['position']
            cursor.execute(
                "SELECT 1 FROM followers WHERE follower_id = %s AND following_id = %s LIMIT 1",
                (viewer_id, user_id)
            )
            viewer_follows_owner = cursor.fetchone() is not None
            update_list = []
            for update in updates_rows:
                cursor.execute("SELECT id FROM likes WHERE story_id = %s AND user_id = %s",
                               (update['story_id'], viewer_id))
                is_liked = cursor.fetchone() is not None
                audio_obj = audio_map.get(int(update['story_id']))
                update_list.append({
                    'story_id': update['story_id'], 'user_id': update['user_id'],
                    'username': update['username'], 'fullname': update['fullname'],
                    'profile_picture': update.get('profile_picture') or None,
                    'image_url': update['image_url'],
                    'moment': update['moment'] or None,
                    'description': update['description'] or None,
                    'privacy': update['privacy'], 'fixed': bool(update['fixed']),
                    'link': update.get('link'),
                    'share_url': f"/s/{update['link']}" if update.get('link') else None,
                    'created_at': _utc_iso(update['created_at']),
                    'like_count': update['like_count'] or 0, 'is_liked': is_liked,
                    'position': position, 'country': update.get('country'),
                    'audio': audio_obj,
                    'hashtags': hashtag_map.get(int(update['story_id']), []),
                    'tags': parse_tags_json(update.get('tags_json')),
                    'creator_is_followed': bool(viewer_follows_owner) or int(update['user_id']) == int(viewer_id),
                })
            return jsonify({'success': True, 'stories': update_list}), 200
    except Exception as e:
        print("Error in get_user_stories:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/update/<int:update_id>", methods=["GET"])
@update_bp.route("/story/<int:update_id>", methods=["GET"])   # old URL, kept for existing apps
def get_single_update(update_id):
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("""
                    SELECT s.id, s.user_id, s.image_url, s.moment, s.description,
                           s.privacy, s.fixed, s.created_at, s.updated_at, s.link,
                           s.is_admin_deleted,
                           u.username, u.fullname, u.profile_picture, u.country,
                           u.is_banned, u.is_admin_deleted AS owner_deleted,
                           COALESCE((SELECT COUNT(*) FROM likes WHERE story_id = s.id), 0) as like_count,
                           (SELECT JSON_ARRAYAGG(JSON_OBJECT(
                                'id', u2.id, 'username', u2.username,
                                'fullname', u2.fullname, 'profile_picture', u2.profile_picture))
                            FROM update_tags st
                            JOIN users u2 ON u2.id = st.tagged_user_id
                            WHERE st.story_id = s.id) AS tags_json
                    FROM updates s
                    JOIN users u ON s.user_id = u.id
                    WHERE s.id = %s
                """, (update_id,))
                update = cursor.fetchone()
                if not update:
                    return jsonify({'success': False, 'message': 'Story not found'}), 404

                if update.get('is_admin_deleted'):
                    return jsonify({'success': False, 'message': 'Story not found'}), 404

                if update.get('is_banned') or update.get('owner_deleted'):
                    return jsonify({
                        'success': False,
                        'message': 'This content is not available',
                        'account_status': 'deleted' if update.get('owner_deleted') else 'banned'
                    }), 403

                audio_map = fetch_audio_map(cursor, [update_id])
                audio_obj = audio_map.get(int(update_id))
                hashtag_map = fetch_update_hashtags(cursor, [update_id])
                hashtags_out = hashtag_map.get(int(update_id), [])

                cursor.execute("SELECT position FROM user_rankings WHERE user_id = %s",
                               (update['user_id'],))
                rank_data = cursor.fetchone()
                position = rank_data['position'] if rank_data else None

                cursor.execute("SELECT id FROM likes WHERE story_id = %s AND user_id = %s",
                               (update_id, user_id))
                is_liked = cursor.fetchone() is not None

                return jsonify({
                    'success': True,
                    'story': {
                        'story_id': update['id'],
                        'id': update['id'],
                        'user_id': update['user_id'],
                        'username': update['username'],
                        'fullname': update['fullname'],
                        'profile_picture': update.get('profile_picture') or None,
                        'image_url': update['image_url'],
                        'moment': update['moment'],
                        'description': update['description'],
                        'privacy': update['privacy'],
                        'fixed': bool(update['fixed']),
                        'link': update.get('link'),
                        'share_url': f"/s/{update['link']}" if update.get('link') else None,
                        'created_at': _utc_iso(update['created_at']),
                        'updated_at': _utc_iso(update.get('updated_at')),
                        'like_count': update['like_count'] or 0,
                        'is_liked': is_liked,
                        'position': position,
                        'audio': audio_obj,
                        'hashtags': hashtags_out,
                        'tags': parse_tags_json(update.get('tags_json')),
                    }
                }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print("Error in get_single_story:", str(e))
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/feed", methods=["GET"])
def get_feed():
    """Scalable feed (see services/feed_service.py).

    * normal feed ........ one small batch of UNSEEN updates, mostly explore
                           (creators you don't follow), some followed. Seen
                           updates are never sent again. Empty list = no more.
    * ?q=<text> .......... search: updates matching tag / description / owner
                           username or full name, ranked by relevance then likes
    * ?hashtag=<tag> ..... updates with that tag (digits allowed), popular first
    Every request reads a bounded number of rows, however big the database is.
    """
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401

        try:
            sweep_expired_bans()
        except Exception:
            pass

        maybe_check_expired_updates()
        maybe_expire_campaigns()
        offset = max(0, request.args.get('offset', 0, type=int) or 0)
        limit = request.args.get('limit', feedsvc.BATCH_DEFAULT, type=int) or feedsvc.BATCH_DEFAULT
        limit = max(1, min(limit, feedsvc.BATCH_MAX))
        hashtag_tag = (request.args.get('hashtag') or '').strip().lstrip('#').lower()
        search_q = (request.args.get('q') or '').strip()
        # 'loaded' = updates already sent in THIS session (never repeat);
        # 'shown' = seen in the last 24h (skipped while unseen updates last).
        loaded_ids = feedsvc.parse_shown_ids(request.args.get('loaded'))
        _loaded_set = set(loaded_ids)
        shown_only = [i for i in feedsvc.parse_shown_ids(request.args.get('shown'))
                      if i not in _loaded_set]
        shown_ids = (loaded_ids + shown_only)[:feedsvc.MAX_SHOWN_IDS]
        feed_depth = max(0, min(request.args.get('depth', 0, type=int) or 0, 5000))

        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT country FROM users WHERE id = %s", (user_id,))
            user = cursor.fetchone()
            user_country = user['country'] if user else None
            cursor.execute("SELECT blocked_id FROM user_blocks WHERE blocker_id = %s", (user_id,))
            blocked_ids = [b['blocked_id'] for b in cursor.fetchall()]
            cursor.execute("SELECT blocker_id FROM user_blocks WHERE blocked_id = %s", (user_id,))
            blocked_by_ids = [b['blocker_id'] for b in cursor.fetchall()]
            exclude_user_ids = list(set(blocked_ids + blocked_by_ids))
            private_non_mutual_ids = _get_private_non_mutual_ids(cursor, user_id)
            exclude_user_ids = list(set(exclude_user_ids + private_non_mutual_ids))
            cursor.execute("SELECT ad_id FROM hidden_ads WHERE user_id = %s", (user_id,))
            hidden_ad_ids = [ad['ad_id'] for ad in cursor.fetchall()]
            cursor.execute("SELECT following_id FROM followers WHERE follower_id = %s", (user_id,))
            following_ids = [f['following_id'] for f in cursor.fetchall()]

            def _items_for(rows):
                return feedsvc.build_items(
                    cursor, rows, user_id, following_ids,
                    fetch_audio_map=fetch_audio_map,
                    fetch_update_hashtags=fetch_update_hashtags,
                    utc_iso=_utc_iso)

            def _with_ads(update_items):
                ad_items = []
                if len(update_items) >= AD_MIN_UPDATES:
                    ad_items = build_feed_ads(
                        cursor, user_id, user_country, hidden_ad_ids,
                        update_count=min(len(update_items), limit))
                return interleave_updates_and_ads(update_items, ad_items, ad_ratio=0.25), len(ad_items)

            # ------------------------------------------------ SEARCH
            if search_q:
                rows, total = feedsvc.search_updates(
                    cursor, user_id, search_q, exclude_user_ids, offset=offset, limit=limit)
                update_items = _items_for(rows)
                items, ad_count = _with_ads(update_items) if update_items else ([], 0)
                conn.commit()
                return jsonify({
                    'success': True, 'stories': items,
                    'offset': offset, 'limit': limit, 'total': total,
                    'has_more': (offset + len(rows)) < total,
                    'query': search_q,
                    'message': None if items else f'No results for "{search_q}"'
                }), 200

            # ------------------------------------------------ HASHTAG
            if hashtag_tag:
                pool = feedsvc.fetch_hashtag_updates(cursor, user_id, hashtag_tag, exclude_user_ids)
                # vary the order per visit (client sends one `seed` per page load so
                # paging inside that visit stays stable); popular still tends to lead
                _seed = (request.args.get('seed') or '').strip() or secrets.token_hex(6)
                _rng = random.Random(_seed)
                pool.sort(key=lambda st: _rng.random() ** (1.0 / (1.0 + float(st.get('like_count') or 0))),
                          reverse=True)
                total = len(pool)
                page = pool[offset:offset + limit]
                update_items = _items_for(page)
                items, ad_count = _with_ads(update_items) if update_items else ([], 0)
                conn.commit()
                if not items:
                    return jsonify({
                        'success': True, 'stories': [], 'offset': offset, 'limit': limit,
                        'total': 0, 'has_more': False, 'hashtag': hashtag_tag,
                        'message': f'No stories with #{hashtag_tag}'
                    }), 200
                return jsonify({
                    'success': True, 'stories': items,
                    'offset': offset, 'limit': limit, 'total': total,
                    'has_more': (offset + len(page)) < total,
                    'hashtag': hashtag_tag,
                    'sources': {'hashtag': len(update_items), 'ads': ad_count}
                }), 200

            # ------------------------------------------------ NORMAL FEED
            followed, explore = feedsvc.fetch_pools(
                cursor, user_id, user_country, exclude_user_ids, shown_ids)

            # unseen running low -> mix already-seen updates back in
            seen_rows, seen_share = [], 0.0
            unseen_n = len(followed) + len(explore)
            if unseen_n < feedsvc.LOW_UNSEEN and len(followed) < feedsvc.POOL_FOLLOWED:
                try:
                    seen_rows = feedsvc.fetch_seen_pool(
                        cursor, user_id, exclude_user_ids, shown_only, loaded_ids)
                    seen_share = min(feedsvc.SEEN_SHARE_MAX,
                                     (feedsvc.LOW_UNSEEN - unseen_n) / float(feedsvc.LOW_UNSEEN))
                except Exception as _sn:
                    print(f"⚠️ [FEED] seen fallback skipped (non-fatal): {_sn}")
                    seen_rows, seen_share = [], 0.0

            # interest scoring (bounded: only the few hundred candidates)
            try:
                cand = followed + explore + seen_rows
                hmap = fetch_update_hashtags(cursor, [int(r['story_id']) for r in cand])
                interest_lookup = get_user_interest_lookup(user_id)
                following_set = set(int(x) for x in following_ids)
                for r in cand:
                    r['hashtags'] = hmap.get(int(r['story_id']), [])
                    r['_score'] = float(score_update_for_user(
                        r, interest_lookup, user_id, following_set) or 0.0)
            except Exception as _se:
                print(f"⚠️ [FEED] interest scoring skipped (non-fatal): {_se}")

            batch = feedsvc.compose_batch(followed, explore, limit, depth=feed_depth,
                                          seen=seen_rows, seen_share=seen_share)
            update_items = _items_for(batch)
            items, ad_count = _with_ads(update_items) if update_items else ([], 0)
            conn.commit()

            if not items:
                return jsonify({
                    'success': True, 'stories': [], 'offset': offset, 'limit': limit,
                    'total': 0, 'has_more': False, 'message': 'No stories available'
                }), 200

            return jsonify({
                'success': True, 'stories': items,
                'offset': offset, 'limit': limit, 'total': len(items),
                'has_more': True,
                'sources': {'followed': len(followed), 'explore': len(explore), 'ads': ad_count}
            }), 200
    except Exception as e:
        print(f"❌ [FEED] Error in get_feed: {str(e)}")
        import traceback; traceback.print_exc()
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/search/suggest", methods=["GET"])
def search_suggest():
    """Suggestions for the feed search sheet: hashtags (digits allowed), people,
    and phrases from updates. Empty query -> trending tags + top creators."""
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        q = (request.args.get('q') or '').strip()[:feedsvc.SEARCH_MAX_LEN]
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT blocked_id FROM user_blocks WHERE blocker_id = %s", (user_id,))
            blocked = [b['blocked_id'] for b in cursor.fetchall()]
            cursor.execute("SELECT blocker_id FROM user_blocks WHERE blocked_id = %s", (user_id,))
            blocked += [b['blocker_id'] for b in cursor.fetchall()]
            data = feedsvc.suggest(cursor, user_id, q, list(set(blocked)))
        return jsonify({'success': True, 'query': q, **data}), 200
    except Exception as e:
        print(f"❌ [SEARCH] suggest error: {e}")
        return jsonify({'success': False, 'message': 'Search failed'}), 500

@update_bp.route("/moments", methods=["GET"])
def get_moments():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        search = (request.args.get('search') or '').strip()
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                base = """
                    SELECT m.id, m.name, m.emoji, m.is_custom,
                           COALESCE(mu.use_count, 0) AS user_use_count,
                           (SELECT COALESCE(SUM(use_count),0)
                              FROM moment_usage WHERE moment_id = m.id) AS global_use_count
                    FROM moments m
                    LEFT JOIN moment_usage mu ON mu.moment_id = m.id AND mu.user_id = %s
                    WHERE m.is_active = 1
                """
                params = [user_id]
                if search:
                    base += " AND m.name LIKE %s"
                    params.append(f"%{search}%")
                base += " ORDER BY user_use_count DESC, global_use_count DESC, m.name ASC LIMIT 40"
                cursor.execute(base, params)
                moments = cursor.fetchall()
            return jsonify({
                'success': True,
                'moments': [{
                    'id': m['id'], 'name': m['name'], 'emoji': m['emoji'],
                    'is_custom': bool(m['is_custom']),
                    'use_count': m['user_use_count'] or 0
                } for m in moments]
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"get_moments error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500

@update_bp.route("/moments/create", methods=["POST"])
def create_moment():
    try:
        user_id = get_user_id_from_request()
        if not user_id:
            return jsonify({'success': False, 'message': 'Unauthorized'}), 401
        data = request.json or {}
        name = (data.get('name') or '').strip()
        emoji = (data.get('emoji') or '').strip()[:8]
        if not name or len(name) > 50:
            return jsonify({'success': False, 'message': 'Invalid name'}), 400
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute("SELECT id, name, emoji FROM moments WHERE name = %s", (name,))
                existing = cursor.fetchone()
                if existing:
                    return jsonify({
                        'success': True,
                        'moment': {
                            'id': existing['id'], 'name': existing['name'],
                            'emoji': existing['emoji'], 'is_custom': True
                        }
                    }), 200
                cursor.execute("""
                    INSERT INTO moments (name, emoji, created_by, is_custom, is_active)
                    VALUES (%s, %s, %s, 1, 1)
                """, (name, emoji or None, user_id))
                conn.commit()
                moment_id = cursor.lastrowid
            return jsonify({
                'success': True,
                'moment': {'id': moment_id, 'name': name,
                           'emoji': emoji or None, 'is_custom': True}
            }), 200
        finally:
            db.return_connection(conn)
    except Exception as e:
        print(f"create_moment error: {e}")
        return jsonify({'success': False, 'message': str(e)}), 500
