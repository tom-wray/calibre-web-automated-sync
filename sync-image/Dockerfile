# Official Calibre-Web Automated plus cps/sync_api.py: GET /ajax/books, the bulk metadata CWA
# Library Sync uses to read a whole library in a few requests, and GET /ajax/progress, every
# KOSync position at once, which Readahead uses to follow reading.
# Build from the repository root: docker build -f sync-image/Dockerfile .
ARG CWA_IMAGE=ghcr.io/crocodilestick/calibre-web-automated:latest
FROM ${CWA_IMAGE}

# Never copy over a file of CWA's own: v5 added a metadata_match.py, as this image once did.
RUN test ! -e /app/calibre-web-automated/cps/sync_api.py
COPY --chown=abc:abc cps/sync_api.py /app/calibre-web-automated/cps/sync_api.py

# Answers those and the OPDS lists faster and smaller. sync_api installs it; CWA_SYNC_SPEED=off turns it off.
RUN test ! -e /app/calibre-web-automated/cps/sync_speed.py && test ! -e /app/calibre-web-automated/cps/sync_files.py
COPY --chown=abc:abc cps/sync_speed.py cps/sync_files.py /app/calibre-web-automated/cps/

# Register the blueprint next to CWA's own. Fails the build, rather than shipping an image
# without the endpoint, if CWA ever changes the lines it hooks onto.
RUN main=/app/calibre-web-automated/cps/main.py && \
    if ! grep -q "from .sync_api import sync_api" "$main"; then \
      grep -q "^    from .opds import opds$" "$main" && \
      grep -q "^    app.register_blueprint(cwa_internal)$" "$main" && \
      sed -i -e "s/^    from .opds import opds$/&\n    from .sync_api import sync_api/" \
             -e "s/^    app.register_blueprint(cwa_internal)$/&\n    app.register_blueprint(sync_api)/" "$main" && \
      grep -q "^    app.register_blueprint(sync_api)$" "$main" ; \
    fi

# Highlights and saved words from the reader in CWA Library Sync: POST /ajax/reading-notes.
RUN test ! -e /app/calibre-web-automated/cps/reading_notes.py
COPY --chown=abc:abc cps/reading_notes.py /app/calibre-web-automated/cps/reading_notes.py
RUN main=/app/calibre-web-automated/cps/main.py && \
    sed -i -e "s/^    from .sync_api import sync_api$/&\n    from .reading_notes import reading_notes/" \
           -e "s/^    app.register_blueprint(sync_api)$/&\n    app.register_blueprint(reading_notes)/" "$main" && \
    grep -q "^    from .reading_notes import reading_notes$" "$main" && \
    grep -q "^    app.register_blueprint(reading_notes)$" "$main"

# Match reading progress to its book even when the reader's copy is older than the library's file.
# Fails the build if CWA changes the code it hooks onto.
RUN test ! -e /app/calibre-web-automated/cps/kosync_match.py
COPY --chown=abc:abc cps/kosync_match.py /app/calibre-web-automated/cps/kosync_match.py
COPY sync-image/patch_kosync.py /tmp/patch_kosync.py
RUN python3 /tmp/patch_kosync.py /app/calibre-web-automated/cps/progress_syncing/protocols/kosync.py && rm /tmp/patch_kosync.py
