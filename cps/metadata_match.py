# -*- coding: utf-8 -*-
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check that an online result is the same book before its details are used on import.

CWA applies whatever a provider lists first. This picks the first result whose title and author both
match the book, or nothing. No CWA imports, so it can be tested on its own.
"""
import re
import unicodedata
from dataclasses import is_dataclass, replace
from difflib import SequenceMatcher

ARTICLES = {"the", "a", "an"}
HONORIFICS = {"sir", "dame", "dr", "prof", "professor", "lord", "lady", "mr", "mrs", "ms"}
SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "phd", "md", "obe", "cbe"}
# Words that mark a different product when the book's own title doesn't have them.
LABELS = {
    "analysis", "annotated", "box", "boxed", "bundle", "classic", "classics", "collection", "comic",
    "companion", "graphic", "illustrated", "manga", "notes", "omnibus", "sampler", "sparknotes",
    "study", "summary", "workbook",
}
GENERIC_SUBTITLE = re.compile(r":\s*(an?\s+)?(novel|novella|memoir|thriller|story)\s*$", re.I)
BRACKETS = re.compile(r"\([^)]*\)|\[[^\]]*\]")


def _words(text):
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"['’`]", "", text).replace("&", " and ")
    return re.findall(r"[^\W_]+", text)


def _title(text):
    """Title words without bracketed notes, generic subtitles or a leading article."""
    plain = GENERIC_SUBTITLE.sub("", BRACKETS.sub(" ", text or "").strip())
    words = _words(plain) or _words(text)
    return words[1:] if len(words) > 1 and words[0] in ARTICLES else words


def _numbers(text):
    return {int(w) for part in BRACKETS.findall(text or "") for w in _words(part) if w.isdecimal() and len(w) < 4}


def title_fit(book_title, found_title):
    """2: same title. 1: same title plus a subtitle. 0: a different book."""
    want, found = _title(book_title), _title(found_title)
    if not want or not found:
        return 0
    if (set(_words(found_title)) & LABELS) - set(_words(book_title)):
        return 0
    here, there = _numbers(book_title), _numbers(found_title)
    if here and there and not here & there:  # "(Vol. 1)" is not "(Vol. 2)"
        return 0
    if want == found:
        return 2
    main, colon, _ = BRACKETS.sub(" ", found_title).partition(":")
    return 1 if colon and _title(main) == want else 0


def _person(name):
    name = (name or "").replace("|", ",")
    if name.count(",") == 1:
        last, first = name.split(",")
        if not set(_words(first)) <= SUFFIXES:
            name = f"{first} {last}"
    return [w for w in _words(name) if w not in HONORIFICS and w not in SUFFIXES]


def same_person(a, b):
    a, b = _person(a), _person(b)
    if not a or not b:
        return False
    if sorted(a) == sorted(b):  # "Liu Cixin" and "Cixin Liu"
        return True
    if SequenceMatcher(None, a[-1], b[-1]).ratio() < 0.85:
        return False
    # Same surname: initials must agree, so Brian Herbert is not Frank Herbert.
    return len(a) == 1 or len(b) == 1 or a[0][0] == b[0][0]


def pick_match(title, authors, results):
    """The first result that is this book, ready to apply, or None."""
    best, best_fit = None, 0
    for r in results or []:
        fit = title_fit(title, getattr(r, "title", ""))
        if fit > best_fit and any(same_person(a, b) for a in authors for b in (r.authors or [])):
            best, best_fit = r, fit
            if fit == 2:
                break
    if best is None or not is_dataclass(best):
        return None
    # The author is already right, and providers list translators and illustrators as authors.
    changes = {"authors": []}
    if BRACKETS.search(best.title) and not BRACKETS.search(title):
        changes["title"] = ""  # keep "Throne of Jade", not "Throne of Jade (Temeraire, #2)"
    return replace(best, **changes)
