"""Campaign history notices for an advertiser."""

from flask import request, jsonify
from models.db import db
from routes.advertise_common import GLOBAL_REGION, _archive_expired_campaigns, _normalize_region, advertise_bp, get_advertiser_id_from_request


def _humanize_duration(started_at, ended_at):
    if not started_at or not ended_at:
        return None
    try:
        total_sec = max(0, int((ended_at - started_at).total_seconds()))
    except Exception:
        return None
    if total_sec < 60:   return f"{total_sec}s"
    if total_sec < 3600: return f"{total_sec // 60}m"
    if total_sec < 86400:
        h = total_sec // 3600; m = (total_sec % 3600) // 60
        return f"{h}h{m}m" if m else f"{h}h"
    d = total_sec // 86400; h = (total_sec % 86400) // 3600
    return f"{d}d{h}h" if h else f"{d}d"

@advertise_bp.route("/history", methods=["GET"])
def get_campaign_history():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401

        limit = request.args.get("limit", 30, type=int)
        offset = request.args.get("offset", 0, type=int)

        conn = db.get_connection()
        with conn.cursor() as cursor:
            _archive_expired_campaigns(cursor, advertiser_id)
            conn.commit()

            cursor.execute(
                """
                SELECT id, ad_id, business_name, type, region, image_url,
                       description, link, is_read,
                       cpc_cents, target_clicks, clicks, billable_clicks,
                       spent_cents, impressions, end_reason,
                       started_at, ended_at, duration_days
                FROM ad_campaign_history
                WHERE advertiser_id = %s
                ORDER BY ended_at DESC LIMIT %s OFFSET %s
                """,
                (advertiser_id, limit, offset),
            )
            rows = cursor.fetchall()

            cursor.execute(
                "SELECT COUNT(*) AS t FROM ad_campaign_history WHERE advertiser_id = %s",
                (advertiser_id,),
            )
            total = cursor.fetchone()["t"]

            reason_labels = {
                "target_reached": "Target reached",
                "manual_stop": "Stopped manually",
                "insufficient_funds": "Out of funds",
                "expired": "Expired",
            }

            history = []
            for r in rows:
                cpc = int(r["cpc_cents"] or 0)
                clicks = int(r["clicks"] or 0)
                billable = int(r["billable_clicks"] or 0)
                spent = int(r["spent_cents"] or 0)
                impr = int(r["impressions"] or 0)
                ctr = (billable / impr) if impr > 0 else 0.0
                started_at = r["started_at"]
                ended_at = r["ended_at"]
                target_n = int(r["target_clicks"] or 0)
                budget = cpc * target_n
                history.append({
                    "unread": not bool(r.get("is_read")),
                    "description": r.get("description"), "link": r.get("link"),
                    "region_label": "Global" if _normalize_region(r["region"]) == GLOBAL_REGION else r["region"],
                    "budget_cents": budget, "budget_display": f"${budget / 100:.2f}",
                    "unused_cents": max(0, budget - spent),
                    "unused_display": f"${max(0, budget - spent) / 100:.2f}",
                    "target_progress": round(min(1.0, billable / target_n), 4) if target_n else 0.0,
                    "avg_cpc_display": f"${(spent / billable / 100):.2f}" if billable else "$0.00",
                    "id": r["id"], "ad_id": r["ad_id"],
                    "business_name": r["business_name"], "type": r["type"],
                    "region": r["region"], "image_url": r["image_url"],
                    "cpc_cents": cpc, "cpc_display": f"${cpc / 100:.2f}",
                    "target_clicks": int(r["target_clicks"] or 0),
                    "clicks": clicks, "billable_clicks": billable,
                    "spent_cents": spent, "spent_display": f"${spent / 100:.2f}",
                    "impressions": impr, "ctr": round(ctr, 4),
                    "end_reason": r["end_reason"],
                    "end_reason_label": reason_labels.get(r["end_reason"], r["end_reason"]),
                    "started_at": started_at.isoformat() if started_at else None,
                    "ended_at": ended_at.isoformat() if ended_at else None,
                    "duration_days": int(r["duration_days"]) if r["duration_days"] is not None else None,
                    "duration_display": _humanize_duration(started_at, ended_at),
                })

            cursor.execute(
                "SELECT COUNT(*) AS u FROM ad_campaign_history WHERE advertiser_id = %s AND is_read = 0",
                (advertiser_id,),
            )
            unread_count = int(cursor.fetchone()["u"] or 0)

            return jsonify({
                "success": True,
                "history": history,
                "unread_count": unread_count,
                "pagination": {"total": total, "limit": limit, "offset": offset},
            }), 200
    except Exception as e:
        print("get_campaign_history error:", e)
        import traceback; traceback.print_exc()
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/history/unread", methods=["GET"])
def history_unread():
    """{ has_unread, unread_count, unread_ids } — per-item, cross-device."""
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                _archive_expired_campaigns(cursor, advertiser_id)
                conn.commit()
                cursor.execute(
                    "SELECT id FROM ad_campaign_history WHERE advertiser_id = %s AND is_read = 0 ORDER BY id DESC LIMIT 200",
                    (advertiser_id,),
                )
                ids = [int(r["id"]) for r in cursor.fetchall()]
        finally:
            db.return_connection(conn)
        return jsonify({
            "success": True,
            "has_unread": len(ids) > 0,
            "unread_count": len(ids),
            "unread_ids": ids,
        }), 200
    except Exception as e:
        print("history_unread error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/history/<int:history_id>/read", methods=["POST"])
def history_mark_one_read(history_id):
    """Marks exactly ONE history item as read (the one the user expanded)."""
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                cursor.execute(
                    "UPDATE ad_campaign_history SET is_read = 1 WHERE id = %s AND advertiser_id = %s",
                    (history_id, advertiser_id),
                )
                conn.commit()
                cursor.execute(
                    "SELECT COUNT(*) AS u FROM ad_campaign_history WHERE advertiser_id = %s AND is_read = 0",
                    (advertiser_id,),
                )
                remaining = int(cursor.fetchone()["u"] or 0)
        finally:
            db.return_connection(conn)
        return jsonify({"success": True, "id": history_id,
                        "has_unread": remaining > 0, "unread_count": remaining}), 200
    except Exception as e:
        print("history_mark_one_read error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/history/mark-read", methods=["POST"])
def history_mark_read():
    """Legacy bulk endpoint. Only marks ids explicitly listed: {ids:[..]}; never 'all'."""
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        ids = [int(i) for i in ((request.json or {}).get("ids") or []) if str(i).isdigit()][:200]
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                if ids:
                    ph = ",".join(["%s"] * len(ids))
                    cursor.execute(
                        f"UPDATE ad_campaign_history SET is_read = 1 WHERE advertiser_id = %s AND id IN ({ph})",
                        [advertiser_id] + ids,
                    )
                    conn.commit()
        finally:
            db.return_connection(conn)
        return jsonify({"success": True}), 200
    except Exception as e:
        print("history_mark_read error:", e)
        return jsonify({"success": False, "message": str(e)}), 500
