# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2018-2026 Calibre-Web contributors
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Read-only endpoints for sync clients.

- `/ajax/books`: bulk book metadata, a page at a time.
- `/ajax/progress`: the user's reading progress from KOSync (KOReader, and anything else that
  syncs through it), with the matching Calibre book, so an app can follow reading without asking
  per document.
"""

from datetime import datetime, timezone

from flask import Blueprint, jsonify, request
from flask_babel import gettext as _

from . import logger, config, db, calibre_db, ub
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


def _authors_of(entry):
    """Display names in Calibre's order, the order of the book's author sort ("Clarke, Susanna &
    Doe, Jane"), without a query per author. Calibre keeps commas in names as "|"."""
    order = [s.strip() for s in (entry.author_sort or "").split("&")]
    rank = {s: i for i, s in reversed(list(enumerate(order)))}
    ranked = sorted(entry.authors, key=lambda a: (rank.get((a.sort or "").strip(), len(order)), a.id))
    return [a.name.replace("|", ",") for a in ranked]


def _formats_of(entry):
    return sorted({d.format.upper() for d in entry.data})


def _book_row(entry) -> dict:
    series = entry.series[0] if entry.series else None
    return {
        "uuid": entry.uuid,
        "id": entry.id,
        "title": entry.title,
        "authors": _authors_of(entry),
        "isbn": _isbn_of(entry),
        # File formats Calibre holds, e.g. ["EPUB", "M4B"]
        "formats": _formats_of(entry),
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

    Each row has the series, author sort and last-modified time a sync client needs, plus the
    authors, ISBN and file formats an app needs to recognise the book (Readahead uses them to
    know which books someone owns).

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


def _book_id_of(document):
    """The Calibre book id a KOSync document points at: KOSync stores matched books by id."""
    return int(document) if document and document.isdigit() else None


def _isbn_of(entry):
    for ident in entry.identifiers or []:
        if (ident.type or "").lower() == "isbn" and ident.val:
            return ident.val
    return entry.isbn or None


def _progress_row(record, entry, finished):
    """One KOSync record. `book` is None for a document not matched to a visible book."""
    percentage = record.percentage or 0.0
    return {
        "document": record.document,
        # 0..1, as KOReader sends it (the table keeps 0..100)
        "progress": round(min(max(percentage / 100.0, 0.0), 1.0), 6),
        "device": record.device,
        "device_id": record.device_id,
        "updated_at": _iso(record.timestamp),
        # Marked read in Calibre-Web, or synced at 99% or more
        "finished": bool(finished),
        "book": {
            "id": entry.id,
            "uuid": entry.uuid,
            "title": entry.title,
            "authors": _authors_of(entry),
            "isbn": _isbn_of(entry),
            "formats": _formats_of(entry),
        } if entry is not None else None,
    }


@sync_api.route("/ajax/progress")
@requires_basic_auth_if_no_ano
def reading_progress():
    """The signed-in user's KOSync progress, newest change last.

    KOSync can only be asked about one document at a time, by its checksum. This lists them all:
    `since` (ISO 8601) limits it to progress saved after that time, and paging matches
    `/ajax/books` (`offset`, `limit`, `total`, `next_offset`). Read-only: nothing here changes
    progress or read status.
    """
    try:
        off = int(request.args.get("offset") or 0)
        limit = min(int(request.args.get("limit") or 500), MAX_LIMIT)
    except ValueError:
        return jsonify({"success": False, "message": _("offset and limit must be whole numbers")}), 400
    if off < 0 or limit < 1:
        return jsonify({"success": False, "message": _("offset must be 0 or more and limit at least 1")}), 400
    try:
        since = _parse_since(request.args.get("since"))
    except ValueError:
        return jsonify({"success": False, "message": _("since must be an ISO 8601 time")}), 400

    from .cw_login import current_user
    from .progress_syncing.models import KOSyncProgress
    from .progress_syncing.protocols.kosync import get_book_by_checksum

    query = ub.session.query(KOSyncProgress).filter(KOSyncProgress.user_id == current_user.id)
    if since:
        query = query.filter(KOSyncProgress.timestamp > since)
    total = query.count()
    records = query.order_by(KOSyncProgress.timestamp, KOSyncProgress.id).offset(off).limit(limit).all()

    # Documents saved before their book's checksum was known are matched now.
    book_ids = {}
    for r in records:
        book_id = _book_id_of(r.document)
        if book_id is None:
            book_id = get_book_by_checksum(r.document)[0]
        book_ids[r.id] = book_id
    wanted = {b for b in book_ids.values() if b is not None}
    # Same visibility as /ajax/books and the OPDS feeds
    entries = {
        e.id: e for e in calibre_db.session.query(db.Books)
        .filter(db.Books.id.in_(wanted)).filter(calibre_db.common_filters()).all()
    } if wanted else {}
    finished = {
        rb.book_id for rb in ub.session.query(ub.ReadBook).filter(
            ub.ReadBook.user_id == current_user.id,
            ub.ReadBook.book_id.in_(wanted),
            ub.ReadBook.read_status == ub.ReadBook.STATUS_FINISHED,
        ).all()
    } if wanted else set()

    next_offset = off + len(records)
    return jsonify({
        "version": API_VERSION,
        "server_time": _iso(datetime.now(timezone.utc)),
        "total": total,
        "offset": off,
        "next_offset": next_offset if next_offset < total else None,
        "rows": [
            _progress_row(r, entries.get(book_ids[r.id]), book_ids[r.id] in finished)
            for r in records
        ],
    })
