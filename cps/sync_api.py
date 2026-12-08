# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2018-2026 Calibre-Web contributors
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Bulk book metadata for sync clients, a page at a time (`/ajax/books`)."""

from datetime import datetime, timezone

from flask import Blueprint, jsonify, request
from flask_babel import gettext as _

from . import logger, config, db, calibre_db
from .usermanagement import requires_basic_auth_if_no_ano

sync_api = Blueprint('sync_api', __name__)

log = logger.create()

API_VERSION = 1
MAX_LIMIT = 5000


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _parse_since(raw):
    """Parse an ISO 8601 time into the naive UTC Calibre stores, or None if there is none."""
    if not raw:
        return None
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _book_row(entry) -> dict:
    series = entry.series[0] if entry.series else None
    return {
        "uuid": entry.uuid,
        "id": entry.id,
        "title": entry.title,
        "series": series.name if series else None,
        "series_id": series.id if series else None,
        # As Calibre stores it (e.g. "2.5"), so clients never round it through a float
        "series_index": str(entry.series_index) if series else None,
        "author_sort": entry.author_sort,
        # Same text as /ajax/book/<uuid>, so clients can compare the two
        "last_modified": str(entry.last_modified) if entry.last_modified else None,
    }


@sync_api.route("/ajax/books")
@requires_basic_auth_if_no_ano
def bulk_books():
    """List every book the user can see with the metadata OPDS leaves out.

    `/ajax/book/<uuid>` answers for one book and without the series name, so a sync client
    otherwise needs a request per book plus one per series. Paging matches `/ajax/listbooks`:
    `offset` and `limit` (default: books per page), with `total` and `rows` in the answer.
    `since` limits it to books modified after that time.
    """
    try:
        off = int(request.args.get("offset") or 0)
        limit = min(int(request.args.get("limit") or config.config_books_per_page), MAX_LIMIT)
    except ValueError:
        return jsonify({"success": False, "message": _("offset and limit must be whole numbers")}), 400
    if off < 0 or limit < 1:
        return jsonify({"success": False, "message": _("offset must be 0 or more and limit at least 1")}), 400
    try:
        since = _parse_since(request.args.get("since"))
    except ValueError:
        return jsonify({"success": False, "message": _("since must be an ISO 8601 time")}), 400

    # Same visibility as the OPDS feeds: restricted tags, languages and custom column, archived books
    query = calibre_db.session.query(db.Books).filter(calibre_db.common_filters())
    if since:
        query = query.filter(db.Books.last_modified > since)
    total = query.count()
    # Ordered by id so pages only shift if books are added or deleted mid-paging; clients
    # should start again if total changes between pages
    entries = query.order_by(db.Books.id).offset(off).limit(limit).all()

    next_offset = off + len(entries)
    return jsonify({
        "version": API_VERSION,
        "server_time": _iso(datetime.now(timezone.utc)),
        "total": total,
        "offset": off,
        "next_offset": next_offset if next_offset < total else None,
        "rows": [_book_row(entry) for entry in entries],
    })
