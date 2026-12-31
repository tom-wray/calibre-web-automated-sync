#!/bin/bash
# Checks cps/sync_speed.py and cps/sync_files.py on a running server with an empty library:
#   smoke-speed.sh http://localhost:8083 <container>
set -euo pipefail
server=$1 container=$2
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
get() { curl -sf -u admin:admin123 "$@"; }
code() { get -o /dev/null -w '%{http_code}' "$@"; }
etag() { grep -i '^etag:' "$1" | cut -d' ' -f2- | tr -d '\r'; }

# An unchanged list isn't sent again, and never to someone without the password.
for path in "/ajax/books?limit=5" /opds/books/letter/00; do
  get -D "$work/head" -o /dev/null "$server$path"
  [ "$(code -H "If-None-Match: $(etag "$work/head")" "$server$path")" = 304 ]
  [ "$(curl -s -o /dev/null -w '%{http_code}' -u admin:wrong "$server$path")" = 401 ]
  [ "$(curl -s -o /dev/null -w '%{http_code}' "$server$path")" = 401 ]
done

# A new book shows at once in lists that were kept.
python3 - "$work/book.epub" <<'PY'
import sys, zipfile
with zipfile.ZipFile(sys.argv[1], "w") as z:
    z.writestr("mimetype", "application/epub+zip")
    z.writestr("META-INF/container.xml", '<?xml version="1.0"?><container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="c.opf" media-type="application/oebps-package+xml"/></rootfiles></container>')
    z.writestr("c.opf", '<?xml version="1.0"?><package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="i"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Smoke Test</dc:title><dc:creator>Jane Doe</dc:creator><dc:language>en</dc:language><dc:identifier id="i">smoke</dc:identifier></metadata><manifest><item id="a" href="a.xhtml" media-type="application/xhtml+xml"/></manifest><spine><itemref idref="a"/></spine></package>')
    z.writestr("a.xhtml", '<?xml version="1.0"?><html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title></head><body>' + "<p>Some words.</p>" * 2000 + "</body></html>")
PY
before=$(get "$server/ajax/books?limit=5" | jq .total)
docker cp "$work/book.epub" "$container:/tmp/book.epub"
docker exec "$container" sh -c 'cp /tmp/book.epub /cwa-book-ingest/ && chown abc:abc /cwa-book-ingest/book.epub'
for _ in $(seq 1 60); do
  [ "$(get "$server/ajax/books?limit=5" | jq .total)" -gt "$before" ] && break
  sleep 1
done
get "$server/ajax/books?limit=5" | jq -e '.rows | any(.title == "Smoke Test" and .authors == ["Jane Doe"] and .formats == ["EPUB"])'
get "$server/opds/books/letter/00" | grep "Smoke Test" > /dev/null
cmp <(get "$server/opds/books/letter/00" | grep -v '^  <updated>') \
    <(get --compressed "$server/opds/books/letter/00" | grep -v '^  <updated>')

# A download that broke off goes on where it stopped, and the parts fit.
id=$(get "$server/ajax/books?limit=5" | jq '.rows[] | select(.title == "Smoke Test").id')
book="$server/opds/download/$id/epub/"
get -o /dev/null "$book"  # Calibre brings a new library's tables up to date the first time, which changes every book
get -D "$work/head" -o "$work/whole" "$book"
[ "$(get -H "If-Range: $(etag "$work/head")" -r 100- -o "$work/rest" -w '%{http_code}' "$book")" = 206 ]
cmp "$work/whole" <(head -c 100 "$work/whole"; cat "$work/rest")

# What CWA has moved is only slower, so it doesn't stop the update, but it should be seen.
if docker logs "$container" 2>&1 | grep "Sync speed: "; then
  echo "::warning::CWA has changed: part of cps/sync_speed.py switched itself off (see above)"
fi
