# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Let a KOSync client say which library book its file is.

KOSync knows a file only by a checksum, and CWA rewrites its files (new cover, new details), so a copy
downloaded earlier can have a checksum CWA never recorded. Its progress is then saved without a book.
A client that knows the book can add `calibre_book_uuid` (and `calibre_book_format`) to
`PUT /kosync/syncs/progress`. If the checksum is unknown it's recorded for that book, next to the others
CWA keeps, so from then on every reader with that copy is matched. Called from update_progress once the
user is signed in; sync-image/patch_kosync.py adds the call.
"""
import re

from . import logger

log = logger.create()

CHECKSUM = re.compile(r"[0-9a-f]{32}")


def learn(user, document, data):
    """Record [document] for the book named in [data]. Never raises: the progress is saved regardless."""
    try:
        uuid = data.get("calibre_book_uuid")
        if not isinstance(uuid, str) or not uuid or not CHECKSUM.fullmatch(document):
            return
        from . import calibre_db, ub
        from .progress_syncing.checksums import store_checksum
        from .progress_syncing.models import KOSyncProgress
        from .progress_syncing.protocols.kosync import get_book_by_checksum

        # What CWA knows from the file itself always wins.
        if get_book_by_checksum(document)[0] is not None:
            return
        book = calibre_db.get_book_by_uuid(uuid)
        if book is None:
            return
        formats = [d.format.upper() for d in book.data]
        fmt = str(data.get("calibre_book_format") or "").upper()
        if fmt not in formats:
            if len(formats) != 1:
                return
            fmt = formats[0]
        if not store_checksum(book.id, fmt, document):
            return
        # A place saved before the match moves to the book, so the user's other copies find it too.
        # Its time is kept: the column otherwise changes to now on any update.
        ub.session.query(KOSyncProgress).filter(
            KOSyncProgress.user_id == user.id, KOSyncProgress.document == document,
        ).update({"document": str(book.id), "timestamp": KOSyncProgress.timestamp}, synchronize_session=False)
        ub.session.commit()
        log.info("KOSync: matched %s to book %s (%s)", document, book.id, fmt)
    except Exception as e:
        log.error("KOSync: couldn't match %s to a book: %s", document, e)
        try:
            from . import ub
            ub.session.rollback()
        except Exception:
            pass
