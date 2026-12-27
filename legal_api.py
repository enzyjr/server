"""
Pinswipe — Public Legal API
Exposes the centralized legal documents as JSON for future
Android / iOS / web consumers.

Endpoints:
    GET /api/legal/<doc_id>

Security:
    doc_id is validated against a hard-coded allowlist.
    No path traversal is possible.
    No JWT required — these are public documents.
"""

import os
import json

from flask import Blueprint, jsonify, abort

legal_api = Blueprint("legal_api", __name__)

# ------------------------------------------------------------
# Allowlist — the ONLY ids accepted from clients
# ------------------------------------------------------------
LEGAL_DOCS = {
    "privacy":           "privacy.json",
    "terms":             "terms.json",
    "community":         "community-guidelines.json",
    "advertising":       "advertising-policy.json",
    "refunds":           "refund-policy.json",
    "copyright":         "copyright-policy.json",
    "safety":            "safety-reporting.json",
    "account-deletion":  "account-deletion.json",
}

# Directory where the JSON files live.
# Adjust this path if your project uses a different layout.
THIS_DIR = os.path.dirname(os.path.abspath(__file__))
LEGAL_DIR = os.path.join(THIS_DIR, "static", "legal")


@legal_api.route("/api/legal/<doc_id>", methods=["GET"])
def get_legal_document(doc_id):
    filename = LEGAL_DOCS.get(doc_id)
    if not filename:
        abort(404)

    path = os.path.join(LEGAL_DIR, filename)
    if not os.path.isfile(path):
        abort(404)

    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        abort(500)

    return jsonify(data)