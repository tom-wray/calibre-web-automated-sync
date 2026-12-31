# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2018-2026 Calibre-Web contributors
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Two slow things CWA does with files, done once instead of every time. Installed by `sync_speed`.

* With "embed metadata" on, CWA has Calibre write a fresh copy of the book for every download, even for the rest of
  one that broke off. Each copy also got another ETag, so the rest never fitted and the download began again.
  `Exports` keeps the copies for a while, until anything Calibre writes into them changes.
* For a fingerprint that isn't in the library, CWA hashes every likely file name of every book. `FileNames` keeps
  the start of each hash, and only asks CWA to look when one matches.
"""

import array
import bisect
import functools
import hashlib
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import closing

from flask import g, has_request_context, make_response, send_file

from . import logger

log = logger.create()


def book_version(library_file, book_id, files):
    """A digest of all that Calibre can write into a copy of the book: its rows, the names they point at, the
    library's preferences, and the [files] it's made from."""
    digest = hashlib.blake2b(digest_size=16)

    def add(value):
        digest.update(repr(value).encode("utf-8", "surrogatepass"))
    for path in files:
        try:
            st = os.stat(path)
            add((path, st.st_ino, st.st_size, st.st_mtime_ns))
        except FileNotFoundError:
            add((path, None))
    with closing(sqlite3.connect(library_file, timeout=5, isolation_level=None)) as con:
        con.execute("PRAGMA query_only=ON")
        con.execute("BEGIN")  # one moment in time for all of it
        add(con.execute("SELECT * FROM books WHERE id = ?", (book_id,)).fetchall())
        tables = [n for (n,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        for table in tables:
            if table in ("preferences", "custom_columns", "library_id"):
                add((table, con.execute(f'SELECT * FROM "{table}" ORDER BY id').fetchall()))
                continue
            if table in Exports.NOT_WRITTEN or table.startswith("annotations"):
                continue
            columns = [row[1] for row in con.execute(f'PRAGMA table_info("{table}")')]
            if "book" not in columns:
                continue
            rows = con.execute(f'SELECT * FROM "{table}" WHERE book = ? ORDER BY id', (book_id,)).fetchall()
            add((table, rows))
            # books_tags_link points at tags, books_custom_column_3_link at custom_column_3.
            named = re.fullmatch(r"books_(\w+)_link", table)
            if rows and named and named[1] in tables:
                at = next(i for i, c in enumerate(columns) if c not in ("id", "book"))
                for row in rows:
                    add(con.execute(f'SELECT * FROM "{named[1]}" WHERE id = ?', (row[at],)).fetchall())
    return digest.hexdigest()


class Exports:
    """Copies of books with their details written in, in CWA's temporary folder, which it also clears itself."""

    # Tables about a book that Calibre doesn't put into its file. CWA adds a checksum after each copy.
    NOT_WRITTEN = frozenset({"book_format_checksums", "last_read_positions", "metadata_dirtied", "books_plugin_data",
                             "conversion_options", "books_pages_link"})
    MAX_BYTES = 256 * 1024 * 1024
    MAX_FILE = 128 * 1024 * 1024
    MAX_AGE = 24 * 3600
    MIN_FREE = 1024 * 1024 * 1024

    def __init__(self, folder):
        self._folder = folder
        self._lock = threading.Lock()

    def find(self, version, fmt):
        """The kept copy, or None."""
        try:
            with os.scandir(self._folder()) as entries:
                found = [e.path for e in entries if e.name.startswith(version + "-") and e.name.endswith("." + fmt)
                         and time.time() - e.stat().st_mtime < self.MAX_AGE]
        except OSError:
            return None
        return min(found, default=None)

    def keep(self, version, fmt, path):
        """Keeps [path] under [version]. The caller may delete its own name for the file."""
        try:
            folder = self._folder()
            size = os.path.getsize(path)
            if size > self.MAX_FILE or shutil.disk_usage(os.path.dirname(path)).free < self.MIN_FREE:
                return
            os.makedirs(folder, exist_ok=True)
            with self._lock:
                if self.find(version, fmt):
                    return
                self._make_room(folder, size)
                # Another copy of the same book can differ by a byte, so each gets a name of its own.
                os.link(path, os.path.join(folder, f"{version}-{secrets.token_hex(8)}.{fmt}"))
        except OSError as e:
            log.debug("Sync files: not keeping a copy: %s", e)

    def _make_room(self, folder, size):
        with os.scandir(folder) as entries:
            kept = sorted((e.stat().st_mtime, e.stat().st_size, e.path) for e in entries)
        total = size + sum(k[1] for k in kept)
        for made, taken, path in kept:
            if total <= self.MAX_BYTES and time.time() - made < self.MAX_AGE:
                break
            os.remove(path)  # one that is being sent stays readable until it's done
            total -= taken

    def install(self, helper):
        """Hooks onto `cps.helper`, which makes the copy and sends it."""
        send, export = helper.do_download_file, helper.do_calibre_export
        helper._embed_on_download, helper.config  # AttributeError here, not on a request

        @functools.wraps(export)
        def exported(book_id, book_format, *args, **kwargs):
            folder, name = export(book_id, book_format, *args, **kwargs)
            version = g.get("sync_files_version") if has_request_context() else None
            if version and folder and name and self._version(helper, *g.sync_files_book) == version:
                self.keep(version, book_format, os.path.join(folder, f"{name}.{book_format}"))
            return folder, name

        @functools.wraps(send)
        def sent(book, book_format, client, data, headers):
            config = helper.config
            if (config.config_use_google_drive or book_format == "kepub" or not config.config_binariesdir
                    or not helper._embed_on_download(book_format)):
                return send(book, book_format, client, data, headers)
            version = self._version(helper, book, data, book_format)
            path = version and self.find(version, book_format)
            if path:
                self._note_checksum(book, book_format, path)
            else:
                g.sync_files_version, g.sync_files_book = version, (book, data, book_format)
                try:
                    response = send(book, book_format, client, data, headers)
                finally:
                    g.sync_files_version = None
                path = version and self.find(version, book_format)
                if not path:
                    return response
                response.close()
            try:
                # The name is this one copy's, so a client never joins parts of two.
                kept = make_response(send_file(path, etag=os.path.basename(path).rsplit(".", 1)[0], conditional=True))
            except FileNotFoundError:  # cleared away just now
                return send(book, book_format, client, data, headers)
            for name, value in headers:
                kept.headers[name] = value
            return kept

        helper.do_calibre_export, helper.do_download_file = exported, sent

    @staticmethod
    def _version(helper, book, data, book_format):
        from . import calibre_db
        try:
            folder = os.path.join(helper.config.get_book_path(), book.path)
            return book_version(type(calibre_db)._db_file_id[0], book.id,
                                [os.path.join(folder, f"{data.name}.{book_format}"), os.path.join(folder, "cover.jpg")])
        except Exception as e:
            log.debug("Sync files: making a new copy: %s", e)
            return None

    @staticmethod
    def _note_checksum(book, book_format, path):
        """As CWA does for each copy: how progress finds the book. Does nothing if it's there already."""
        try:
            from .progress_syncing import calculate_and_store_checksum
            calculate_and_store_checksum(book_id=book.id, book_format=book_format, file_path=path)
        except Exception as e:
            log.error("Failed to store the checksum of book %s: %s", book.id, e)


class FileNames:
    """Which "file name" fingerprints could belong to a book: 8 bytes for each name, sorted."""

    def __init__(self, version):
        self._version = version  # () -> a value that changes with the library, or None
        self._made_from, self._starts = None, None
        self._lock = threading.Lock()

    def might_have(self, names, digest):
        """False only when no book has a file name with this md5."""
        with self._lock:
            version = self._version()
            if version is None:
                return True
            if version != self._made_from:
                self._starts, self._made_from = self._read(names), version
            start = int(digest[:16], 16)
            at = bisect.bisect_left(self._starts, start)
            return at < len(self._starts) and self._starts[at] == start

    @staticmethod
    def _read(names):
        from . import calibre_db
        from .book_filter import whole_library
        from .db import Authors, Books, Data, books_authors_link as link
        from sqlalchemy import literal_column
        authors, starts = {}, set()
        with whole_library():
            for book_id, name in (calibre_db.session.query(link.c.book, Authors.name)
                                  .join(Authors, Authors.id == link.c.author)
                                  .order_by(link.c.book, literal_column("books_authors_link.id"))):
                authors.setdefault(book_id, []).append(name)
            # Books waiting for review are in it too: CWA leaves those out itself when it looks.
            for book_id, title, stored, fmt in (calibre_db.session.query(Books.id, Books.title, Data.name, Data.format)
                                                .join(Data, Data.book == Books.id)):
                for name in names.candidate_names(title or "", authors.get(book_id, []), stored or "", fmt or ""):
                    starts.add(int(names._md5(name)[:16], 16))
        return array.array("Q", sorted(starts))

    def install(self, names):
        """Hooks onto `progress_syncing.filename_match`."""
        find = names.find_by_digest

        @functools.wraps(find)
        def found(digest):
            return find(digest) if self.might_have(names, digest) else None
        names.candidate_names, names._md5  # AttributeError here, not on a request
        names.find_by_digest = found
