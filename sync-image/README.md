# calibre-web-automated-sync image

The official [Calibre-Web Automated](https://github.com/crocodilestick/Calibre-Web-Automated) image
plus two modules, `cps/sync_api.py` and `cps/reading_notes.py`, with three endpoints:

- `GET /ajax/books`: series, series index, author sort, last-modified, authors, ISBN and file
  formats for every book a user can see, a page at a time. Sync clients such as
  [CWA Library Sync](https://github.com/tom-wray/cwa-library-sync) use it to read a whole library
  in a few requests instead of one per book and series, and
  [Readahead](https://github.com/tom-wray/booktrack) to know which books you own.
- `GET /ajax/progress`: the user's KOSync reading positions (KOReader, and anything else that syncs
  through KOSync) with the Calibre book each belongs to. KOSync itself only answers for one
  document at a time, by checksum. [Readahead](https://github.com/tom-wray/booktrack) uses it to
  follow reading.

- `POST /ajax/reading-notes`: highlights, notes and saved words from the reader in CWA Library Sync, kept in step
  across devices. They're in their own file, `reading-notes.db` in the config folder.

KOSync works as before, with one addition. It recognises a book by a checksum of the file, and CWA
rewrites files when a book's cover or details change, so progress from a copy downloaded earlier can end up
belonging to no book. A client may add `calibre_book_uuid` and `calibre_book_format` to
`PUT /kosync/syncs/progress`. If CWA doesn't know the checksum, `cps/kosync_match.py` records it for that
book, and from then on every reader with the same copy is matched. A checksum CWA already knows is never
changed, and clients that don't send the fields notice no difference.

Before CWA v5, this image also checked that details found online belonged to the same book. CWA now does
that itself, so the image leaves its lookup alone.

```yaml
services:
  calibre-web-automated:
    image: ghcr.io/tom-wray/calibre-web-automated-sync:latest
```

Everything else in your compose file (volumes, ports, environment) stays as it is.

## How it's built

`sync-image/Dockerfile` starts from the official image, copies `cps/sync_api.py` in and registers it
in `cps/main.py`, then adds `cps/kosync_match.py` with a small patch. The *Sync image* workflow checks daily for a new official image; when there is
one it rebuilds, checks that both endpoints answer on a real server, and publishes amd64 and arm64.
If CWA ever changes the lines the module hooks onto, the build fails instead of publishing an image
without the endpoint, and the previous image stays in place.

## The endpoints

### Books

`GET /ajax/books?offset=0&limit=1000[&since=2026-01-01T00:00:00Z]`, with the same sign-in as OPDS.

```json
{"version": 1, "total": 2, "offset": 0, "next_offset": null, "server_time": "…",
 "rows": [{"uuid": "…", "id": 3, "title": "…", "authors": ["Jane Doe"], "isbn": "9780000000002",
           "formats": ["EPUB"], "series": "Saga", "series_id": 1, "series_index": "4.0",
           "author_sort": "Doe, Jane", "last_modified": "2026-12-08 00:51:54+00:00"}]}
```

`authors` are display names in Calibre's order, `isbn` is the ISBN identifier (or Calibre's ISBN
field) or null, and `formats` lists the files Calibre holds, upper case. They were added after the
first release, still as version 1 since nothing was removed: a client that needs them should check
the rows have them.

Paging follows `/ajax/listbooks`. `limit` defaults to the server's books-per-page setting (at most
5000). `series_index` and `last_modified` are the same text `/ajax/book/<uuid>` gives. The branch
`bulk-books-endpoint` holds just this module, ready to offer to CWA.

### Progress

`GET /ajax/progress[?since=2026-12-01T00:00:00Z&offset=0&limit=500]`, with the same sign-in.

```json
{"version": 1, "total": 1, "offset": 0, "next_offset": null, "server_time": "…",
 "rows": [{"document": "42", "progress": 0.4567, "device": "Boox Palma", "device_id": "…",
           "updated_at": "2026-12-11T21:04:10+00:00", "finished": false,
           "book": {"id": 42, "uuid": "…", "title": "Piranesi", "authors": ["Susanna Clarke"],
                    "isbn": "9781635575637", "formats": ["EPUB"]}}]}
```

Only the signed-in user's progress, oldest change first. `since` limits it to progress saved after
that time, so a client can ask for what changed since its last check; paging is as for books
(`limit` defaults to 500). `progress` is 0 to 1. `finished` is true when Calibre-Web has the book
as read (marked read, or synced at 99% or more). `book` is null for a document that isn't matched
to a book the user can see. This endpoint writes nothing.

### Reading notes

`POST /ajax/reading-notes`, with a name and password (guests are refused).

```json
{"since": 12, "items": [{"id": "…", "kind": "highlight", "book": "<calibre uuid>", "updated": 1798539217020,
                         "deleted": false, "data": {"text": "…"}}]}
```

The answer has everything of the user's that changed after number `since`, including what was just sent:

```json
{"version": 1, "store": "…", "seq": 14, "more": false, "items": [ … ]}
```

`kind` is `highlight` or `word`, and `data` is the client's own (at most 32 KB). For each `id` the newest `updated`
(milliseconds) wins; a deleted item stays as a marker with empty `data`. Ask again from `seq` while `more` is true.
At most 500 items go each way. `store` changes if the file is ever lost: send everything again from 0. The same goes
if `seq` is ever below the `since` that was asked for, as after restoring a backup.
