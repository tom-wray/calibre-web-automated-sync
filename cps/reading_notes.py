# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2018-2026 Calibre-Web contributors
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Keeps a reader's highlights, saved words and notes about people in step across their devices.

`POST /ajax/reading-notes` takes what changed on a device and answers with what changed elsewhere, in one request.
Each item is the client's own JSON under an id the client chose; the newest `updated` time wins, and a deleted item
stays as an empty marker so other devices delete it too. Every change gets the next number, so a client asks for what's
new by the last number it saw.

Everything is in `reading-notes.db`, next to app.db: CWA's own databases are neither changed nor locked by this.
"""

import json
import os
import sqlite3
import uuid
from contextlib import closing

from flask import Blueprint, jsonify, request

from . import csrf, logger

reading_notes = Blueprint("reading_notes", __name__)

log = logger.create()

API_VERSION = 1
FILE_NAME = "reading-notes.db"
MAX_ITEMS = 500
MAX_DATA = 32 * 1024
MAX_REQUEST = 8 * 1024 * 1024
KINDS = ("highlight", "word", "person")

SCHEMA = """
CREATE TABLE IF NOT EXISTS store (id TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS item (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    id TEXT NOT NULL,
    kind TEXT NOT NULL,
    book TEXT,
    updated INTEGER NOT NULL,
    deleted INTEGER NOT NULL,
    data TEXT NOT NULL,
    UNIQUE (user_id, id)
);
"""


class Invalid(ValueError):
    """The request can't be used; the message says why."""


def check(item):
    """[item] as it will be stored, or Invalid."""
    if not isinstance(item, dict):
        raise Invalid("each item must be an object")
    ident, kind, book, updated = item.get("id"), item.get("kind"), item.get("book"), item.get("updated")
    if not isinstance(ident, str) or not 1 <= len(ident) <= 64:
        raise Invalid("id must be 1 to 64 characters")
    if kind not in KINDS:
        raise Invalid("kind must be one of " + ", ".join(KINDS))
    if book is not None and (not isinstance(book, str) or len(book) > 64):
        raise Invalid("book must be a uuid or null")
    if isinstance(updated, bool) or not isinstance(updated, int) or not 0 < updated < 2 ** 53:
        raise Invalid("updated must be a time in milliseconds")
    deleted = item.get("deleted") is True
    data = {} if deleted else item.get("data")
    if not isinstance(data, dict):
        raise Invalid("data must be an object")
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8", "replace")) > MAX_DATA:
        raise Invalid("data is too long")
    return ident, kind, book, updated, int(deleted), text


def open_store(path):
    # Several web processes share the file, so each waits its turn.
    con = sqlite3.connect(path, timeout=15, isolation_level=None)
    try:
        con.executescript(SCHEMA)
        con.execute("BEGIN IMMEDIATE")
        if con.execute("SELECT id FROM store").fetchone() is None:
            con.execute("INSERT INTO store VALUES (?)", (str(uuid.uuid4()),))
        con.execute("COMMIT")
    except Exception:
        con.close()
        raise
    return con


def exchange(con, user_id, since, items, limit=MAX_ITEMS):
    """Stores [items] where they are newer, and returns what changed after [since], oldest change first."""
    checked = [check(i) for i in items]
    con.execute("BEGIN IMMEDIATE")
    try:
        for ident, kind, book, updated, deleted, data in checked:
            old = con.execute("SELECT updated FROM item WHERE user_id = ? AND id = ?", (user_id, ident)).fetchone()
            if old is not None and old[0] >= updated:
                continue
            # A new number each time, never one used before: that's how other devices see the change.
            con.execute("DELETE FROM item WHERE user_id = ? AND id = ?", (user_id, ident))
            con.execute(
                "INSERT INTO item (user_id, id, kind, book, updated, deleted, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, ident, kind, book, updated, deleted, data),
            )
        rows = con.execute(
            "SELECT seq, id, kind, book, updated, deleted, data FROM item WHERE user_id = ? AND seq > ? ORDER BY seq LIMIT ?",
            (user_id, since, limit + 1),
        ).fetchall()
        store = con.execute("SELECT id FROM store").fetchone()[0]
        newest = con.execute("SELECT COALESCE(MAX(seq), 0) FROM item WHERE user_id = ?", (user_id,)).fetchone()[0]
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    more = len(rows) > limit
    rows = rows[:limit]
    return {
        "version": API_VERSION,
        # Changes if this file is ever lost, so clients know to send everything again.
        "store": store,
        "seq": rows[-1][0] if more else newest,
        "more": more,
        "items": [
            {"id": r[1], "kind": r[2], "book": r[3], "updated": r[4], "deleted": bool(r[5]), "data": json.loads(r[6])}
            for r in rows
        ],
    }


def forget_missing(con, user_ids):
    """Deletes what belonged to accounts that are gone, so a new account can never be given it."""
    marks = ",".join("?" * len(user_ids))
    con.execute(f"DELETE FROM item WHERE user_id NOT IN ({marks})", list(user_ids))


def _path():
    from . import ub
    return os.path.join(os.path.dirname(ub.app_DB_path), FILE_NAME)


@csrf.exempt
@reading_notes.route("/ajax/reading-notes", methods=["POST"])
def sync_reading_notes():
    """See the module's description. Needs a name and password even where browsing as a guest is allowed."""
    from . import ub
    from .progress_syncing.protocols.kosync import authenticate_user

    user = authenticate_user()
    if user is None or user.is_anonymous:
        return jsonify({"message": "Sign in"}), 401, {"WWW-Authenticate": 'Basic realm="Login Required"'}
    if (request.content_length or 0) > MAX_REQUEST:
        return jsonify({"message": "Too much at once"}), 413
    try:
        body = request.get_json(force=True, silent=True)
        if not isinstance(body, dict):
            raise Invalid("send a JSON object")
        since, items = body.get("since", 0), body.get("items", [])
        if isinstance(since, bool) or not isinstance(since, int) or since < 0:
            raise Invalid("since must be a whole number")
        if not isinstance(items, list) or len(items) > MAX_ITEMS:
            raise Invalid(f"items must be a list of at most {MAX_ITEMS}")
        user_id = user.id
        known = [row[0] for row in ub.session.query(ub.User.id).all()]
        with closing(open_store(_path())) as con:
            if user_id in known:
                forget_missing(con, known)
            return jsonify(exchange(con, user_id, since, items))
    except Invalid as e:
        return jsonify({"message": str(e)}), 400
    except sqlite3.Error as e:
        log.error("Reading notes: %s", e)
        return jsonify({"message": "Couldn't save"}), 500
