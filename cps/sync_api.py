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
from sqlalchemy import literal_column
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from . import logger, config, db, calibre_db, ub
from .usermanagement import requires_basic_auth_if_no_ano

sync_api = Blueprint('sync_api', __name__)


@sync_api.record_once
def _speed_up(state):
    from . import sync_speed
    sync_speed.install(state.app)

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


def _authors_in_order(author_sort, authors):
    """Display names in Calibre's order, the order of the book's author sort ("Clarke, Susanna &
    Doe, Jane"). `authors` are (id, name, sort). Calibre keeps commas in names as "|"."""
    order = [s.strip() for s in (author_sort or "").split("&")]
    rank = {s: i for i, s in reversed(list(enumerate(order)))}
    ranked = sorted(authors, key=lambda a: (rank.get((a[2] or "").strip(), len(order)), a[0]))
    return [name.replace("|", ",") for _id, name, _sort in ranked]


def _details_of(books) -> dict:
    """What both endpoints say about each of `books` (rows with id, uuid, title and author_sort).

    One small query per kind of detail for all the books at once. Loading whole books would also read
    their comments, tags, languages, ratings and publishers."""
    ids = [b.id for b in books]
    if not ids:
        return {}

    def grouped(*columns, of, join=None):
        """The rows for these books by book id, which is the first column."""
        query = calibre_db.session.query(*columns)
        if join is not None:
            query = query.join(*join)
        found = {}
        for book_id, *rest in query.filter(db.ids_in(of, ids)):
            found.setdefault(book_id, []).append(rest)
        return found

    link = db.books_authors_link.c
    authors = grouped(link.book, db.Authors.id, db.Authors.name, db.Authors.sort, of=link.book,
                      join=(db.Authors, db.Authors.id == link.author))
    formats = grouped(db.Data.book, db.Data.format, of=db.Data.book)
    isbns = {}
    for book_id, rows in grouped(db.Identifiers.book, db.Identifiers.type, db.Identifiers.val,
                                 of=db.Identifiers.book).items():
        found = [val for kind, val in rows if (kind or "").lower() == "isbn"]
        if found:  # an empty one counts too, as in CWA: the book has no ISBN
            isbns[book_id] = next((val for val in found if val), None)
    plain = [i for i in ids if i not in isbns]
    if plain and db.Books._has_isbn_column:
        # Calibre's old column, which CWA's own model leaves out
        column = literal_column("books.isbn")
        try:
            isbns.update((book_id, isbn) for book_id, isbn in
                         calibre_db.session.query(db.Books.id, column).filter(db.ids_in(db.Books.id, plain)).all())
        except OperationalError:
            # Calibre takes the column out when it brings an older library up to date, which can be while this runs
            calibre_db.session.rollback()
            db.Books._has_isbn_column = False
    return {b.id: {
        "id": b.id,
        "uuid": b.uuid,
        "title": b.title,
        "authors": _authors_in_order(b.author_sort, authors.get(b.id, [])),
        "isbn": isbns.get(b.id) or None,
        # File formats Calibre holds, e.g. ["EPUB", "M4B"]
        "formats": sorted({f.upper() for (f,) in formats.get(b.id, [])}),
    } for b in books}


def _series_of(ids) -> dict:
    link = db.books_series_link.c
    return {book_id: (series_id, name) for book_id, series_id, name in
            calibre_db.session.query(link.book, db.Series.id, db.Series.name)
            .join(db.Series, db.Series.id == link.series).filter(db.ids_in(link.book, ids))} if ids else {}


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
    books = db.Books
    query = calibre_db.session.query(books.id, books.uuid, books.title, books.author_sort, books.series_index,
                                     books.last_modified).filter(calibre_db.common_filters())
    if since:
        query = query.filter(db.Books.last_modified > since)
    total = query.count()
    # Ordered by id so pages only shift if books are added or deleted mid-paging; clients
    # should start again if total changes between pages
    entries = query.order_by(db.Books.id).offset(off).limit(limit).all()

    details = _details_of(entries)
    series = _series_of([entry.id for entry in entries])

    def row(entry):
        series_id, name = series.get(entry.id, (None, None))
        return {
            **details[entry.id],
            "series": name,
            "series_id": series_id,
            # As Calibre stores it (e.g. "2.5"), so clients never round it through a float
            "series_index": str(entry.series_index) if series_id is not None else None,
            "author_sort": entry.author_sort,
            # Same text as /ajax/book/<uuid>, so clients can compare the two
            "last_modified": str(entry.last_modified) if entry.last_modified else None,
        }

    next_offset = off + len(entries)
    return jsonify({
        "version": API_VERSION,
        "server_time": _iso(datetime.now(timezone.utc)),
        "total": total,
        "offset": off,
        "next_offset": next_offset if next_offset < total else None,
        "rows": [row(entry) for entry in entries],
    })


def _book_id_of(document):
    """The Calibre book id a KOSync document points at: KOSync stores matched books by id."""
    return int(document) if document and document.isdigit() else None


def _books_of(documents) -> dict:
    """The Calibre book id of each KOSync document that is a file's checksum.

    The same answers as CWA's `get_book_by_checksum`, which looks up one document and, for one it doesn't
    know, one query at a time. This asks about all of them together."""
    documents = set(documents)
    if not documents:
        return {}
    try:
        return _look_up(documents)
    except Exception as e:  # it leans on CWA's own parts
        log.warning("Matching files to books one at a time: %s", e)
        from .progress_syncing.protocols.kosync import get_book_by_checksum
        return {d: get_book_by_checksum(d)[0] for d in documents}


def _look_up(documents) -> dict:
    from .progress_syncing import document_links, filename_match
    from .progress_syncing.models import BookFormatChecksum as sums, KOSyncDocumentLink

    found = {}
    try:
        for document, book_id in (calibre_db.session.query(sums.checksum, sums.book)
                                  .join(db.Books, sums.book == db.Books.id)
                                  .filter(db.ids_in(sums.checksum, documents)).filter(calibre_db.not_held())
                                  .order_by(sums.created.desc(), sums.version.desc())):
            found.setdefault(document, book_id)
    except SQLAlchemyError as e:  # the table is only there once KOReader sync was turned on
        log.debug("Checksums can't be read: %s", e)
    document_links._ensure_table()
    # Files CWA linked to a book earlier, by what a reader sent with them
    linked = {d: b for d, b in ub.session.query(KOSyncDocumentLink.document, KOSyncDocumentLink.book_id)
              .filter(db.ids_in(KOSyncDocumentLink.document, documents - set(found)))}
    for document in documents - set(found) - set(linked):
        # KOReader's "Filename" ids. sync_files tells it at once that no book has the name.
        match = filename_match.link_from_filename(document)
        if match:
            linked[document] = match[0]
    if linked:
        there = {i for (i,) in calibre_db.session.query(db.Books.id)
                 .filter(db.ids_in(db.Books.id, set(linked.values())))}
        found.update({d: b for d, b in linked.items() if b in there})
    return found


def _progress_row(record, book, finished):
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
        "book": book,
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

    query = ub.session.query(KOSyncProgress).filter(KOSyncProgress.user_id == current_user.id)
    if since:
        query = query.filter(KOSyncProgress.timestamp > since)
    total = query.count()
    records = query.order_by(KOSyncProgress.timestamp, KOSyncProgress.id).offset(off).limit(limit).all()

    # Documents saved before their book's checksum was known are matched now.
    matched = _books_of(r.document for r in records if r.document and _book_id_of(r.document) is None)
    book_ids = {r.id: _book_id_of(r.document) or matched.get(r.document) for r in records}
    wanted = {b for b in book_ids.values() if b is not None}
    # Same visibility as /ajax/books and the OPDS feeds
    books = _details_of(
        calibre_db.session.query(db.Books.id, db.Books.uuid, db.Books.title, db.Books.author_sort)
        .filter(db.ids_in(db.Books.id, wanted)).filter(calibre_db.common_filters()).all()
    ) if wanted else {}
    finished = {
        rb.book_id for rb in ub.session.query(ub.ReadBook).filter(
            ub.ReadBook.user_id == current_user.id,
            db.ids_in(ub.ReadBook.book_id, wanted),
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
            _progress_row(r, books.get(book_ids[r.id]), book_ids[r.id] in finished)
            for r in records
        ],
    })
