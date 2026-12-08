# -*- coding: utf-8 -*-
# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2024-2025 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Bulk book metadata for sync clients.

`/ajax/book/<uuid>` gives one book at a time and leaves the series name out, and OPDS leaves out
series index, author sort and last-modified, so a sync client has to make one request per book
plus one per series. `GET /ajax/books` returns all of that for every book the user can see, a page
at a time, so a whole library takes a few requests.

Paging follows the rest of Calibre-Web (`/ajax/listbooks`, the OPDS feeds): `offset` and `limit`,
with `limit` defaulting to the "books per page" setting, and `total` plus `rows` in the answer.

Query parameters:
  offset  first book to return (default 0)
  limit   books per page (default: the server's books per page; at most 5000)
  since   ISO 8601 time: only books whose last_modified is later (optional)

Books are ordered by id, so a page boundary only moves if books are added or deleted while a client
is paging. `total` comes with every page: a client that sees it change between pages should start
again. Visibility follows the same per-user rules as the OPDS feeds (restricted tags, languages,
custom column, archived books).
"""

from datetime import datetime, timezone

from flask import Blueprint, jsonify, request, abort

from . import calibre_db, config, db
from .usermanagement import requires_basic_auth_if_no_ano

sync_api = Blueprint('sync_api', __name__)

API_VERSION = 1
MAX_LIMIT = 5000


def _iso(value):
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _int_arg(name, default, lowest, highest=None):
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        abort(400, description=f"{name} must be a whole number")
    if value < lowest:
        abort(400, description=f"{name} must be at least {lowest}")
    return min(value, highest) if highest is not None else value


def _since_arg():
    raw = request.args.get("since")
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        abort(400, description="since must be an ISO 8601 time")
    # Calibre stores UTC; compare naive-to-naive so SQLite's text comparison works either way.
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _book(entry):
    series = entry.series[0] if entry.series else None
    return {
        "uuid": entry.uuid,
        "id": entry.id,
        "title": entry.title,
        "series": series.name if series else None,
        "series_id": series.id if series else None,
        # Exactly as Calibre stores it (e.g. "2.5"); null when the book isn't in a series.
        "series_index": str(entry.series_index) if series else None,
        "author_sort": entry.author_sort,
        "last_modified": _iso(entry.last_modified),
    }


@sync_api.route("/ajax/books")
@requires_basic_auth_if_no_ano
def bulk_books():
    offset = _int_arg("offset", 0, 0)
    limit = _int_arg("limit", config.config_books_per_page, 1, MAX_LIMIT)
    since = _since_arg()

    query = calibre_db.session.query(db.Books).filter(calibre_db.common_filters())
    if since is not None:
        query = query.filter(db.Books.last_modified > since)
    total = query.count()
    entries = query.order_by(db.Books.id).offset(offset).limit(limit).all()

    next_offset = offset + len(entries)
    return jsonify({
        "version": API_VERSION,
        "server_time": _iso(datetime.now(timezone.utc)),
        "total": total,
        "offset": offset,
        "next_offset": next_offset if next_offset < total else None,
        "rows": [_book(e) for e in entries],
    })
