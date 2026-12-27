# Official Calibre-Web Automated plus cps/sync_api.py: GET /ajax/books, the bulk metadata CWA
# Library Sync uses to read a whole library in a few requests, and GET /ajax/progress, every
# KOSync position at once, which Readahead uses to follow reading.
# Build from the repository root: docker build -f sync-image/Dockerfile .
ARG CWA_IMAGE=ghcr.io/crocodilestick/calibre-web-automated:latest
FROM ${CWA_IMAGE}

COPY --chown=abc:abc cps/sync_api.py /app/calibre-web-automated/cps/sync_api.py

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

# On import, only use online details that belong to the same book (title and author must match).
# Also fails the build if CWA changes the code it hooks onto.
COPY --chown=abc:abc cps/metadata_match.py /app/calibre-web-automated/cps/metadata_match.py
COPY sync-image/patch_metadata.py /tmp/patch_metadata.py
RUN python3 /tmp/patch_metadata.py /app/calibre-web-automated/cps/metadata_helper.py && rm /tmp/patch_metadata.py

# Match reading progress to its book even when the reader's copy is older than the library's file.
# Fails the build too if CWA changes the code it hooks onto.
COPY --chown=abc:abc cps/kosync_match.py /app/calibre-web-automated/cps/kosync_match.py
COPY sync-image/patch_kosync.py /tmp/patch_kosync.py
RUN python3 /tmp/patch_kosync.py /app/calibre-web-automated/cps/progress_syncing/protocols/kosync.py && rm /tmp/patch_kosync.py
