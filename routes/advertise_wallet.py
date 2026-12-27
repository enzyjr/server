"""Advertiser wallet: balance, top-up (Stripe), deductions."""

from flask import request, jsonify
from models.db import db
from config import STRIPE_WEBHOOK_SECRET, STRIPE_CURRENCY, MIN_TOPUP_CENTS, MAX_TOPUP_CENTS
import stripe
from routes.advertise_common import _credit_topup_transaction, _return_base, _sget, advertise_bp, get_advertiser_id_from_request, get_or_create_wallet, stripe


@advertise_bp.route("/wallet", methods=["GET"])
def get_wallet():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM advertisers WHERE id = %s", (advertiser_id,))
            if not cursor.fetchone():
                return jsonify({"success": False, "message": "Advertiser not found"}), 404
            wallet = get_or_create_wallet(cursor, advertiser_id)
            conn.commit()
            return jsonify({
                "success": True,
                "balance_cents": wallet["balance_cents"],
                "balance_display": f"{wallet['balance_cents'] / 100:.2f}",
            }), 200
    except Exception as e:
        print("get_wallet error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/wallet/topup", methods=["POST"])
def topup_wallet():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        data = request.json or {}
        amount_cents = data.get("amount_cents")
        if isinstance(amount_cents, bool) or not isinstance(amount_cents, int) or amount_cents < MIN_TOPUP_CENTS:
            return jsonify({
                "success": False,
                "message": f"Minimum top-up is ${MIN_TOPUP_CENTS / 100:.2f}",
            }), 400
        if amount_cents > MAX_TOPUP_CENTS:
            return jsonify({
                "success": False,
                "message": f"Maximum top-up is ${MAX_TOPUP_CENTS / 100:.2f}",
            }), 400
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT id FROM advertisers WHERE id = %s", (advertiser_id,))
            if not cursor.fetchone():
                return jsonify({"success": False, "message": "Advertiser not found"}), 404
            get_or_create_wallet(cursor, advertiser_id)
            conn.commit()
            try:
                session = stripe.checkout.Session.create(
                    payment_method_types=["card"],
                    line_items=[{
                        "price_data": {
                            "currency": STRIPE_CURRENCY,
                            "product_data": {
                                "name": "Ad Wallet Top-Up",
                                "description": "Add funds to your ad wallet",
                            },
                            "unit_amount": amount_cents,
                        },
                        "quantity": 1,
                    }],
                    mode="payment",
                    success_url=f"{_return_base()}/advertise.html?topup=success&session_id={{CHECKOUT_SESSION_ID}}",
                    cancel_url=f"{_return_base()}/advertise.html",
                    metadata={
                        "kind": "wallet_topup",
                        "advertiser_id": str(advertiser_id),
                        "amount_cents": str(amount_cents),
                    },
                )
                cursor.execute(
                    """
                    INSERT INTO wallet_transactions
                        (advertiser_id, ad_id, type, amount_cents,
                         balance_after_cents, stripe_session_id, status)
                    VALUES (%s, NULL, 'topup', %s, 0, %s, 0)
                    """,
                    (advertiser_id, amount_cents, session.id),
                )
                conn.commit()
                return jsonify({
                    "success": True,
                    "checkout_url": session.url,
                    "session_id": session.id,
                }), 200
            except Exception as e:
                print("stripe error:", e)
                return jsonify({"success": False, "message": str(e)}), 500
    except Exception as e:
        print("topup_wallet error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/wallet/topup/success", methods=["POST"])
def topup_success():
    """Credit a paid Checkout session.

    Deliberately does NOT require a valid token: the money is verified against
    Stripe itself (unguessable session id, payment_status == paid) and credited
    to the advertiser recorded in the session metadata. This means a missing or
    expired token after the redirect can never lose a payment, and the webhook
    and this endpoint are idempotent together.
    """
    try:
        data = request.json or {}
        session_id = data.get("session_id")
        if not session_id:
            return jsonify({"success": False, "message": "session_id required"}), 400
        try:
            session = stripe.checkout.Session.retrieve(session_id)
        except Exception as e:
            return jsonify({"success": False, "message": f"Stripe error: {e}"}), 502
        if _sget(session, "payment_status") != "paid":
            return jsonify({"success": False, "message": "Payment not completed"}), 402
        meta = _sget(session, "metadata", {}) or {}
        owner_id = _sget(meta, "advertiser_id")
        if not owner_id:
            return jsonify({"success": False, "message": "Session has no owner"}), 403
        caller = get_advertiser_id_from_request()
        if caller and str(caller) != str(owner_id):
            return jsonify({"success": False, "message": "Session mismatch"}), 403
        conn = db.get_connection()
        try:
            with conn.cursor() as cursor:
                credited, new_balance = _credit_topup_transaction(
                    cursor, session_id, int(owner_id),
                    paid_cents=_sget(session, "amount_total"), currency=_sget(session, "currency"))
                conn.commit()
        finally:
            db.return_connection(conn)
        return jsonify({
            "success": True,
            "already_credited": not credited,
            "balance_cents": new_balance,
            "authenticated": bool(caller),
        }), 200
    except Exception as e:
        import traceback; traceback.print_exc()
        print("topup_success error:", e)
        return jsonify({"success": False, "message": str(e)}), 500

@advertise_bp.route("/webhook", methods=["POST"])
def stripe_webhook():
    payload = request.data
    sig = request.headers.get("Stripe-Signature")
    if not STRIPE_WEBHOOK_SECRET:
        return jsonify({"error": "Webhook secret not configured"}), 500
    try:
        event = stripe.Webhook.construct_event(payload, sig, STRIPE_WEBHOOK_SECRET)
    except ValueError:
        return jsonify({"error": "Invalid payload"}), 400
    except Exception as e:
        # stripe.SignatureVerificationError (new) / stripe.error.SignatureVerificationError (old)
        if type(e).__name__ == "SignatureVerificationError":
            return jsonify({"error": "Invalid signature"}), 400
        raise
    if event["type"] in ("checkout.session.completed", "checkout.session.async_payment_succeeded"):
        session = event["data"]["object"]
        meta = _sget(session, "metadata", {}) or {}
        # only money that has really arrived: "completed" can also fire before an async payment is paid
        if _sget(meta, "kind") == "wallet_topup" and _sget(session, "payment_status") == "paid":
            conn = db.get_connection()
            try:
                with conn.cursor() as cursor:
                    _credit_topup_transaction(
                        cursor, _sget(session, "id"),
                        paid_cents=_sget(session, "amount_total"), currency=_sget(session, "currency"))
                    conn.commit()
            finally:
                db.return_connection(conn)
    return jsonify({"status": "success"}), 200

@advertise_bp.route("/wallet/deductions", methods=["GET"])
def get_deduction_history():
    try:
        advertiser_id = get_advertiser_id_from_request()
        if not advertiser_id:
            return jsonify({"success": False, "message": "Unauthorized"}), 401
        limit = request.args.get("limit", 50, type=int)
        offset = request.args.get("offset", 0, type=int)
        conn = db.get_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    d.id, d.ad_id, d.amount_cents,
                    d.balance_before_cents, d.balance_after_cents,
                    d.clicked_at, d.is_unique, d.month_year,
                    a.business_name AS ad_business_name,
                    a.description AS ad_description
                FROM ad_clicks_deduct_amount d
                JOIN ads a ON d.ad_id = a.id
                WHERE d.advertiser_id = %s
                ORDER BY d.clicked_at DESC LIMIT %s OFFSET %s
                """,
                (advertiser_id, limit, offset),
            )
            rows = cursor.fetchall()
            cursor.execute("SELECT COUNT(*) AS t FROM ad_clicks_deduct_amount WHERE advertiser_id = %s", (advertiser_id,))
            total = cursor.fetchone()["t"]
            cursor.execute(
                """
                SELECT
                    COUNT(*) AS total_clicks,
                    SUM(CASE WHEN is_unique = 1 THEN 1 ELSE 0 END) AS unique_clicks,
                    SUM(CASE WHEN is_unique = 0 THEN 1 ELSE 0 END) AS duplicate_clicks,
                    SUM(amount_cents) AS total_deducted_cents
                FROM ad_clicks_deduct_amount WHERE advertiser_id = %s
                """,
                (advertiser_id,),
            )
            s = cursor.fetchone()
            return jsonify({
                "success": True,
                "deductions": [{
                    "id": r["id"], "ad_id": r["ad_id"],
                    "ad_business_name": r["ad_business_name"],
                    "ad_description": r["ad_description"],
                    "amount_cents": r["amount_cents"],
                    "amount_display": f"${r['amount_cents'] / 100:.2f}",
                    "balance_before_cents": r["balance_before_cents"],
                    "balance_after_cents": r["balance_after_cents"],
                    "clicked_at": r["clicked_at"].isoformat() if r["clicked_at"] else None,
                    "is_unique": bool(r["is_unique"]),
                    "month_year": r["month_year"],
                } for r in rows],
                "pagination": {"total": total, "limit": limit, "offset": offset},
                "summary": {
                    "total_clicks": s["total_clicks"] or 0,
                    "unique_clicks": s["unique_clicks"] or 0,
                    "duplicate_clicks": s["duplicate_clicks"] or 0,
                    "total_deducted_cents": s["total_deducted_cents"] or 0,
                    "total_deducted_display": f"${(s['total_deducted_cents'] or 0) / 100:.2f}",
                },
            }), 200
    except Exception as e:
        print("get_deduction_history error:", e)
        return jsonify({"success": False, "message": str(e)}), 500
