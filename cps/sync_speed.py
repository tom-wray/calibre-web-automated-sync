# Calibre-Web Automated – fork of Calibre-Web
# Copyright (C) 2018-2026 Calibre-Web contributors
# Copyright (C) 2024-2026 Calibre-Web Automated contributors
# SPDX-License-Identifier: GPL-3.0-or-later
# See CONTRIBUTORS for full list of authors.

"""Makes what sync apps ask for quick and small, without changing what they get.

An app signs in with every request and mostly asks about things that haven't changed, so:

* a password that was just checked isn't hashed again (`PasswordMemory`). The hash is slow on purpose: about
  0.1 s and 32 MB each time, more on a Raspberry Pi;
* the lists an app reads on every sync (`CACHED`) are kept, compressed, until the library or the settings change
  (`LibraryState`). Programs that write to metadata.db directly are noticed too;
* lists carry an ETag, so a client that sends it back as If-None-Match gets an empty 304;
* JSON and feeds are gzipped for clients that accept it;
* books being downloaded again, and fingerprints no book has, are quick too (`sync_files`);
* OPDS lists don't pick the random books that only web pages show.

Everything hooks onto CWA while it runs. If CWA changes something this needs, that part switches itself off and the
request is answered by CWA as usual. CWA_SYNC_SPEED=off switches all of it off.
"""

import functools
import gzip
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import threading
import time
from collections import OrderedDict

from flask import Response, g, request

from . import logger, sync_files

log = logger.create()

# Flask endpoints whose answer depends only on the library, the user's own row and the settings.
CACHED = frozenset({"sync_api.bulk_books", "opds.feed_letter_books", "opds.feed_letter_series", "opds.feed_series",
                    "opds.feed_shelf"})
BLUEPRINTS = frozenset({"sync_api", "opds", "reading_notes"})
# What CWA goes by when it makes those answers.
SETTINGS = ("config_books_per_page", "config_read_column", "config_restricted_column", "config_calibre_web_title",
            "config_columns_to_ignore", "config_calibre_dir")
TEXT_TYPES = frozenset({"application/json", "application/atom+xml"})
MIN_GZIP = 1024
MAX_CACHE_BYTES = 8 * 1024 * 1024
# The only parts of an answer that differ each time: when it was made. A feed gives that first, and again for each of
# its links; the other times in it are the days its books were added, which do count.
SERVER_TIME = re.compile(rb'"server_time":\s*"[^"]*"')
FEED_TIME = re.compile(rb"<updated>[^<]*</updated>")


class PasswordMemory:
    """Remembers which passwords were right, for an hour, in this process only.

    Only a keyed digest is kept, under a random key that never leaves memory. The stored hash is part of it, so
    changing or removing a password counts at once. Wrong passwords always take CWA's own check."""

    def __init__(self, ttl=3600, size=64, clock=time.monotonic):
        self._key = secrets.token_bytes(32)
        self._ttl, self._size, self._clock = ttl, size, clock
        self._known = OrderedDict()
        self._lock = threading.Lock()

    def _digest(self, stored, password):
        text = f"{len(stored)}:{stored}:{password}".encode("utf-8", "surrogatepass")
        return hmac.new(self._key, text, hashlib.sha256).digest()

    def knows(self, stored, password):
        if not stored or not password:
            return False
        digest = self._digest(str(stored), password)
        with self._lock:
            until = self._known.get(digest)
            if until is None:
                return False
            if until <= self._clock():
                del self._known[digest]
                return False
            return True

    def remember(self, stored, password):
        digest = self._digest(str(stored), password)
        with self._lock:
            self._known[digest] = self._clock() + self._ttl
            self._known.move_to_end(digest)
            while len(self._known) > self._size:
                self._known.popitem(last=False)

    def wrap(self, matches):
        """[matches](user, password), asked only when the answer isn't known."""
        @functools.wraps(matches)
        def remembered(user, password):
            stored = user.password
            if self.knows(stored, password):
                return True
            right = matches(user, password)
            # `matches` may have replaced an old kind of hash: that one is remembered next time.
            if right and stored and password and user.password == stored:
                self.remember(stored, password)
            return right
        return remembered


class Watched:
    """Notices changes to one SQLite file, whoever makes them, with a connection that only looks."""

    def __init__(self):
        self._con = None
        self._file = None
        self._opened = 0

    def version(self, path):
        """Differs from every earlier value once anything was committed to the file or it was replaced."""
        st = os.stat(path)
        file = (path, st.st_dev, st.st_ino)
        if file != self._file:
            self.close()
            self._con = sqlite3.connect(path, timeout=2, isolation_level=None, check_same_thread=False)
            self._con.execute("PRAGMA query_only=ON")
            self._file = file
            self._opened += 1
        return self._opened, st.st_ino, self._con.execute("PRAGMA data_version").fetchone()[0]

    def read(self, sql):
        return self._con.execute(sql)

    def close(self):
        if self._con is not None:
            self._con.close()
        self._con = self._file = None


NAMES = Watched()


class LibraryState:
    """What the `CACHED` answers were made from, as a value that changes when any of it does.

    SQLite tells at once whether a file changed at all. Only then are its rows read again, to see whether it was
    something the answers show: CWA writes to both files while books are only being read or downloaded."""

    # Tables that no cached answer shows. One that isn't named here counts, so a table that CWA or Calibre adds
    # later is never overlooked.
    APP_IGNORED = frozenset({
        "bookmark", "downloads", "flask_dance_oauth", "flask_settings", "kobo_annotation_sync", "kobo_bookmark",
        "kobo_had_book", "kobo_reading_state", "kobo_sent_book", "kobo_statistics", "kobo_synced_books",
        "kobo_unknown_annotation", "kobo_withheld_book", "kosync_app_password", "kosync_document_link",
        "kosync_progress", "magic_shelf_cache", "reader_annotation", "reader_review", "reading_session",
        "remote_auth_token", "sync_pairing", "thumbnail", "user_session",
    })
    LIBRARY_IGNORED = frozenset({
        "annotations", "annotations_dirtied", "book_format_checksums", "books_pages_link", "books_plugin_data",
        "conversion_options", "last_read_positions", "metadata_dirtied",
    })
    # Lists join this one, so only which rows there are matters, not how far each book is.
    COLUMNS = {"book_read_link": "user_id, book_id"}

    def __init__(self):
        self._files = {"library": Watched(), "app": Watched()}
        self._seen = {}  # file -> (its version, digest of its rows)
        self._lock = threading.Lock()

    def current(self, library_file, app_db):
        """The state now, or None when it can't be told and nothing may be kept.

        [library_file] is (path, device, inode) of the metadata.db CWA has open."""
        with self._lock:
            try:
                library = self._rows_of("library", library_file[0], self.LIBRARY_IGNORED)
                if self._seen["library"][0][1] != library_file[2]:
                    return None  # replaced on disk, and CWA still reads the old one
                app = self._rows_of("app", app_db, self.APP_IGNORED)
                return (library_file, library, app) if library and app else None
            except (OSError, sqlite3.Error) as e:
                log.debug("Sync speed: can't tell whether the library changed: %s", e)
                for file in self._files.values():
                    file.close()
                self._seen.clear()
                return None

    def _rows_of(self, which, path, ignored):
        file = self._files[which]
        version = file.version(path)
        if self._seen.get(which, (None,))[0] != version:
            self._seen[which] = version, self._digest(file, ignored)
        return self._seen[which][1]

    def _digest(self, file, ignored):
        file.read("BEGIN")  # one moment in time for all of it
        try:
            tables = [n for (n,) in file.read("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
            # A library's rules can go by reading status or by date ("added in the last 30 days").
            if "library" in tables and file.read(
                    "SELECT 1 FROM library WHERE rules IS NOT NULL AND rules NOT IN ('', 'null', '{}', '[]')").fetchone():
                return None
            digest = hashlib.blake2b(digest_size=16)
            for name in tables:
                # Calibre's text index of annotations needs Calibre's own SQLite.
                if name in ignored or name.startswith(("sqlite_", "annotations_fts")):
                    continue
                digest.update(repr(name).encode())
                for row in file.read(f'SELECT {self.COLUMNS.get(name, "*")} FROM "{name}"'):
                    digest.update(repr(row).encode("utf-8", "surrogatepass"))
            return digest.digest()
        finally:
            file.read("COMMIT")


class AnswerCache:
    """Compressed answers for one state of the library. Another state empties it."""

    def __init__(self, max_bytes=MAX_CACHE_BYTES):
        self._max = max_bytes
        self._state, self._size = None, 0
        self._answers = OrderedDict()
        self._lock = threading.Lock()

    def get(self, state, key):
        with self._lock:
            if state != self._state:
                self._answers.clear()
                self._state, self._size = state, 0
                return None
            found = self._answers.get(key)
            if found:
                self._answers.move_to_end(key)
            return found

    def put(self, state, key, packed, etag, content_type):
        with self._lock:
            if state != self._state or len(packed) > self._max:
                return
            old = self._answers.pop(key, None)
            self._size += len(packed) - (len(old[0]) if old else 0)
            self._answers[key] = (packed, etag, content_type)
            while self._size > self._max:
                self._size -= len(self._answers.popitem(last=False)[1][0])


def etag_of(body):
    """The same for two answers that differ only in when they were made."""
    made = FEED_TIME.search(body)
    body = body.replace(made.group(), b"") if made else SERVER_TIME.sub(b"", body)
    return hashlib.blake2b(body, digest_size=16).hexdigest()


def _takes_gzip():
    return request.accept_encodings["gzip"] > 0


def finish(response, etag=None, packed=None):
    """Adds the ETag, answers 304 where it matches, and compresses what's worth it."""
    if response.direct_passthrough or response.is_streamed or response.mimetype not in TEXT_TYPES:
        return response
    if "Content-Encoding" in response.headers:
        return response
    response.vary.add("Accept-Encoding")
    if request.method == "GET" and response.status_code == 200 and not response.headers.get("ETag"):
        response.set_etag(etag or etag_of(response.get_data()), weak=True)
        if "Cache-Control" not in response.headers:
            # Ask each time: only the server knows whether it's still right.
            response.headers["Cache-Control"] = "private, no-cache"
        response.make_conditional(request)
        if response.status_code == 304:
            return response
    if response.status_code == 200 and request.method != "HEAD" and _takes_gzip():
        body = response.get_data()
        if len(body) >= MIN_GZIP:
            response.set_data(packed or gzip.compress(body, 5, mtime=0))
            response.headers["Content-Encoding"] = "gzip"
    return response


class SyncSpeed:
    """The hooks, for one Flask app."""

    def __init__(self):
        self.passwords = PasswordMemory()
        self.state = LibraryState()
        self.answers = AnswerCache()

    def install(self, app):
        try:
            from . import passwords
            passwords.matches = self.passwords.wrap(passwords.matches)
        except (ImportError, AttributeError) as e:
            log.warning("Sync speed: CWA checks passwords another way now, each request is hashed: %s", e)
        try:
            _no_random_books_in_feeds()
        except (ImportError, AttributeError) as e:
            log.warning("Sync speed: CWA fills lists another way now: %s", e)
        try:
            from . import helper
            from .file_helper import get_temp_dir
            sync_files.Exports(lambda: os.path.join(get_temp_dir(), "sync-exports")).install(helper)
        except (ImportError, AttributeError) as e:
            log.warning("Sync speed: CWA sends books another way now, each download is made anew: %s", e)
        try:
            from .progress_syncing import filename_match
            sync_files.FileNames(self._names_version).install(filename_match)
        except (ImportError, AttributeError) as e:
            log.warning("Sync speed: CWA looks up file names another way now: %s", e)
        app.before_request(self.before)
        app.after_request(self.after)

    def before(self):
        """The kept answer, for someone whose password is known and when nothing changed since."""
        # A browser's session has its own ways to sign in and choose what's shown: CWA answers those.
        if (request.endpoint not in CACHED or request.method != "GET" or request.cookies
                or "since" in request.args or not self._basic()):
            return None
        try:
            state = self._state_now()
            if state is None:
                return None
            g.sync_speed_state = state
            user = self._known_user()
        except Exception as e:  # nothing here is worth failing a request over
            log.debug("Sync speed: answering without the cache: %s", e)
            return None
        if user is None:
            return None
        from .services import device_sign_in
        device_sign_in.stop_guessing("opds", user.name.lower())  # as CWA's own sign-in does: may answer 429
        found = self.answers.get(state, self._key(user))
        if found is None:
            return None
        packed, etag, content_type = found
        device_sign_in.succeeded("opds", user.name.lower())
        g.sync_speed_state = None
        g.sync_speed_done = True
        if request.if_none_match.contains_weak(etag):
            return finish(Response(b"", content_type=content_type), etag)
        if _takes_gzip():
            response = Response(packed, content_type=content_type)
            response.set_etag(etag, weak=True)
            response.headers["Cache-Control"] = "private, no-cache"
            response.headers["Content-Encoding"] = "gzip"
            response.vary.add("Accept-Encoding")
            return response
        return finish(Response(gzip.decompress(packed), content_type=content_type), etag)

    def after(self, response):
        if request.blueprint not in BLUEPRINTS or g.get("sync_speed_done"):
            return response
        try:
            state = g.get("sync_speed_state")
            etag = packed = None
            if state is not None and response.status_code == 200 and response.mimetype in TEXT_TYPES \
                    and not response.is_streamed and self._state_now() == state:
                user = g.get("flask_httpauth_user")
                if getattr(user, "id", None) is not None and (user.name or "").lower() != "guest":
                    body = response.get_data()
                    etag, packed = etag_of(body), gzip.compress(body, 5, mtime=0)
                    self.answers.get(state, None)  # moves the cache on to this state
                    self.answers.put(state, self._key(user), packed, etag, response.content_type)
            return finish(response, etag, packed)
        except Exception as e:
            log.warning("Sync speed: sending an answer as it is: %s", e)
            return response

    @staticmethod
    def _names_version():
        from . import calibre_db, config
        library_file = type(calibre_db)._db_file_id
        try:
            version = NAMES.version(library_file[0]) if library_file else None
        except (OSError, sqlite3.Error):
            NAMES.close()
            return None
        if version is None or version[1] != library_file[2]:
            return None
        return version, getattr(config, "config_unicode_filename", None)

    @staticmethod
    def _basic():
        sent = request.authorization
        return sent is not None and sent.type == "basic" and bool(sent.username) and bool(sent.password)

    @staticmethod
    def _key(user):
        # Everything else about the user is in the state. Proxies can move the server under another path. The
        # settings are in the state as saved, but another thread may not have taken new ones in yet.
        from . import config
        settings = tuple(str(getattr(config, name, None)) for name in SETTINGS)
        return user.id, request.url_root, request.full_path, request.headers.get("Accept-Language"), settings

    def _state_now(self):
        from . import calibre_db, ub
        library_file = type(calibre_db)._db_file_id
        if not library_file:
            return None
        state = self.state.current(library_file, ub.app_DB_path)
        # A reconnect can bring in new custom columns without a change to either file.
        return state and (state, type(calibre_db).engine)

    def _known_user(self):
        """The account, if this is its password and it was checked before. Never does the slow check."""
        from sqlalchemy.sql.expression import func
        from . import config, constants, ub
        if config.config_login_type == constants.LOGIN_LDAP:
            return None
        sent = request.authorization
        user = ub.session.query(ub.User).filter(func.lower(ub.User.name) == sent.username.lower()).first()
        if user is None or user.name.lower() == "guest" or not self.passwords.knows(user.password, sent.password):
            return None
        return user


def _no_random_books_in_feeds():
    from .db import CalibreDB
    fill = CalibreDB.fill_indexpage_with_archived_books

    @functools.wraps(fill)
    def without_random(self, *args, **kwargs):
        if request and request.blueprint == "opds":
            kwargs.setdefault("random", False)
        return fill(self, *args, **kwargs)
    CalibreDB.fill_indexpage_with_archived_books = without_random


def install(app):
    if os.environ.get("CWA_SYNC_SPEED", "on").strip().lower() in ("off", "0", "false", "no"):
        log.info("Sync speed: off (CWA_SYNC_SPEED)")
        return None
    speed = SyncSpeed()
    speed.install(app)
    return speed
