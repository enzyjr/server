"""
Ad-selection engine.

Pipeline:
    eligible campaigns (country + status + end_at + target + not hidden
                        + not admin-deleted + not suspended)
        ↓
    frequency filter (window)
        ↓
    score = interest + value + freshness - frequency + noise
        ↓
    diversity-aware selection (mix categories, cap repeats)
        ↓
    record deliveries
"""
import random
from collections import defaultdict, Counter
from datetime import datetime

from config import (
    MAX_ADS_PER_FEED,
    MAX_SAME_AD_PER_FEED,
    AD_FREQ_WINDOW_MINUTES,
    AD_FREQ_MAX_IN_WINDOW,
)
from models.db import db
from services.ad_interest_service import get_user_interest_map


def _log(msg):
    print(msg, flush=True)


# =========================================================
# ELIGIBILITY
# =========================================================

def _eligible_campaigns(cursor, user_country, hidden_ad_ids):
    sql = """
        SELECT
            id, advertiser_id, business_name, description, type, link,
            video_url, image_url, region, price, target, clicks,
            billable_clicks, campaign_spent_cents,
            start_at, end_at, created_at
        FROM ads
        WHERE status = 1
          AND (end_at IS NULL OR end_at > NOW())
          AND (target = 0 OR clicks < target)
          AND (region = 'GLOBAL' OR region IS NULL OR region = ''{country_clause})
          AND (is_admin_deleted = 0 OR is_admin_deleted IS NULL)
          AND (is_suspended = 0 OR is_suspended IS NULL)
    """
    params = [user_country] if user_country else []
    # Global campaigns match every user; country campaigns only their country.
    sql = sql.replace("{country_clause}", " OR region = %s" if user_country else "")

    if hidden_ad_ids:
        placeholders = ",".join(["%s"] * len(hidden_ad_ids))
        sql += f" AND id NOT IN ({placeholders})"
        params.extend(hidden_ad_ids)

    cursor.execute(sql, params)
    return cursor.fetchall()


def _recent_deliveries(cursor, user_id, minutes):
    cursor.execute(
        """
        SELECT ad_id, COUNT(*) AS c
        FROM ad_deliveries
        WHERE user_id = %s
          AND delivered_at > DATE_SUB(NOW(), INTERVAL %s MINUTE)
        GROUP BY ad_id
        """,
        (user_id, minutes),
    )
    return {int(r["ad_id"]): int(r["c"]) for r in cursor.fetchall()}


# =========================================================
# SCORING
# =========================================================

def _cpc_cents(ad):
    try:
        return int(round(float(ad["price"] or 0) * 100))
    except Exception:
        return 0


def _score_campaign(ad, interest_map, recent_counts, max_cpc_cents=0):
    interest = interest_map.get(ad["type"], 0)
    interest_component = interest * 1.5

    price_cents = _cpc_cents(ad)
    # Value is RELATIVE to the best CPC in this auction (0..12, square-root curve so a big bid helps without erasing the others), so a higher
    # bidder always out-scores a lower one instead of everything saturating.
    value_component = 12.0 * ((price_cents / max_cpc_cents) ** 0.5) if max_cpc_cents > 0 else 0.0

    if ad.get("created_at"):
        age_days = (datetime.now() - ad["created_at"]).days
    else:
        age_days = 30
    freshness_component = max(0.0, 5.0 - age_days * 0.1)

    recent = recent_counts.get(int(ad["id"]), 0)
    frequency_penalty = recent * 4.0

    noise = random.uniform(0.0, 6.0)

    total = (
        interest_component
        + value_component
        + freshness_component
        + noise
        - frequency_penalty
    )

    parts = {
        "interest": interest,
        "interest_component": interest_component,
        "value_component": value_component,
        "freshness_component": freshness_component,
        "noise": noise,
        "frequency_penalty": frequency_penalty,
        "recent_deliveries": recent,
        "total": total,
    }
    return total, parts


# =========================================================
# DIVERSITY-AWARE SELECTION
# =========================================================

def _select_with_diversity(scored, max_ads):
    if not scored:
        return []

    by_id = {}
    for score, parts, ad in scored:
        by_id.setdefault(int(ad["id"]), (score, parts, ad))

    ordered = sorted(by_id.values(), key=lambda x: x[0], reverse=True)

    by_category = defaultdict(list)
    for score, parts, ad in ordered:
        by_category[ad["type"] or "Other"].append((score, parts, ad))

    total_unique = len(ordered)
    target_total = min(max_ads, total_unique * MAX_SAME_AD_PER_FEED)

    picks = []
    appearances = Counter()
    last_id = None

    category_order = sorted(
        by_category.keys(),
        key=lambda c: by_category[c][0][0],
        reverse=True,
    )

    for cat in category_order:
        if len(picks) >= target_total:
            break
        for score, parts, ad in by_category[cat]:
            aid = int(ad["id"])
            if appearances[aid] >= MAX_SAME_AD_PER_FEED:
                continue
            if aid == last_id:
                continue
            picks.append((score, parts, ad))
            appearances[aid] += 1
            last_id = aid
            break

    if len(picks) < target_total:
        pool = list(ordered)
        progress = True
        while len(picks) < target_total and progress:
            progress = False
            for score, parts, ad in pool:
                if len(picks) >= target_total:
                    break
                aid = int(ad["id"])
                if appearances[aid] >= MAX_SAME_AD_PER_FEED:
                    continue
                if aid == last_id:
                    continue
                picks.append((score, parts, ad))
                appearances[aid] += 1
                last_id = aid
                progress = True

    return picks


# =========================================================
# PUBLIC ENTRY
# =========================================================

def select_ads_for_feed(user_id, user_country, hidden_ad_ids, max_ads=None):
    max_ads = max_ads or MAX_ADS_PER_FEED

    _log("=" * 78)
    _log(f"🎯 [AD AUCTION] user={user_id} country={user_country} "
         f"max_ads={max_ads} hidden={len(hidden_ad_ids or [])}")
    _log("=" * 78)

    # No country on the user is fine: they still get Global campaigns.

    conn = db.get_connection()
    try:
        with conn.cursor() as cursor:
            candidates = _eligible_campaigns(cursor, user_country, hidden_ad_ids)
            _log(f"📥 [AD AUCTION] eligible candidates: {len(candidates)}")

            if not candidates:
                _log("⚠️  [AD AUCTION] no eligible campaigns → returning 0 ads")
                return []

            for c in candidates:
                _log(
                    f"     • ad#{c['id']:<4} type={c['type']:<14} "
                    f"region={c['region']} price=${float(c['price'] or 0):.2f} "
                    f"clicks={c['clicks']}/{c['target']} "
                    f"biz={c['business_name']}"
                )

            interest_map = get_user_interest_map(user_id)
            if interest_map:
                _log(f"🧠 [AD AUCTION] user interests: {interest_map}")
            else:
                _log("🧠 [AD AUCTION] user has no interest profile yet")

            recent_counts = _recent_deliveries(
                cursor, user_id, AD_FREQ_WINDOW_MINUTES
            )
            if recent_counts:
                _log(
                    f"⏱  [AD AUCTION] recent deliveries "
                    f"(last {AD_FREQ_WINDOW_MINUTES} min): {dict(recent_counts)}"
                )
            else:
                _log(f"⏱  [AD AUCTION] no recent deliveries in last "
                     f"{AD_FREQ_WINDOW_MINUTES} min")

            scored_all = []
            skipped_freq = []
            max_cpc = max((_cpc_cents(c) for c in candidates), default=0)
            for ad in candidates:
                score, parts = _score_campaign(ad, interest_map, recent_counts, max_cpc)
                ad["_cpc"] = _cpc_cents(ad)
                ad["_score"] = score
                scored_all.append((score, parts, ad))
                recent = recent_counts.get(int(ad["id"]), 0)
                if recent >= AD_FREQ_MAX_IN_WINDOW:
                    skipped_freq.append(ad["id"])

            scored_sorted = sorted(scored_all, key=lambda x: x[0], reverse=True)

            _log(f"🧮 [AD AUCTION] scoring — {len(scored_sorted)} campaigns:")
            for i, (score, parts, ad) in enumerate(scored_sorted, 1):
                _log(
                    f"     #{i:<2} ad#{ad['id']:<4} score={score:6.2f}  "
                    f"interest={parts['interest']:>3}  "
                    f"value={parts['value_component']:5.2f}  "
                    f"fresh={parts['freshness_component']:5.2f}  "
                    f"noise={parts['noise']:4.2f}  "
                    f"freqPen={parts['frequency_penalty']:5.2f}  "
                    f"recent={parts['recent_deliveries']}"
                )

            if skipped_freq:
                _log(
                    f"🚫 [AD AUCTION] hard-skipped (>= {AD_FREQ_MAX_IN_WINDOW} "
                    f"in {AD_FREQ_WINDOW_MINUTES}min): {sorted(set(skipped_freq))}"
                )

            scored = [
                (score, parts, ad)
                for (score, parts, ad) in scored_sorted
                if parts["recent_deliveries"] < AD_FREQ_MAX_IN_WINDOW
            ]

            if not scored:
                _log("⚠️  [AD AUCTION] all candidates blocked by frequency "
                     "→ returning 0 ads")
                return []

            picks = _select_with_diversity(scored, max_ads)

            _log(f"🏆 [AD AUCTION] winners ({len(picks)}):")
            for i, (score, parts, ad) in enumerate(picks, 1):
                _log(
                    f"     {i}. ad#{ad['id']:<4} type={ad['type']:<14} "
                    f"score={score:6.2f} biz={ad['business_name']}"
                )

            cat_counter = Counter(ad["type"] for _, _, ad in picks)
            _log(f"📊 [AD AUCTION] winners by category: {dict(cat_counter)}")
            _log(f"🎬 [AD AUCTION] will inject {len(picks)} ad(s) into the feed")

            # Best score (=> highest CPC, all else equal) first, so it is placed earliest.
            picks.sort(key=lambda x: x[0], reverse=True)
            return [ad for _, _, ad in picks]

    except Exception as e:
        print(f"[ad_selector] select_ads_for_feed error: {e}")
        import traceback
        traceback.print_exc()
        return []
    finally:
        db.return_connection(conn)


def record_delivery(cursor, ad_id: int, user_id: int) -> None:
    cursor.execute(
        "INSERT INTO ad_deliveries (ad_id, user_id) VALUES (%s, %s)",
        (ad_id, user_id),
    )