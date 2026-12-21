"""Make CWA's import lookup use cps/metadata_match.py. Exits with an error if CWA's code has changed."""
import sys

path = sys.argv[1]
source = open(path, encoding="utf-8").read()
IMPORT = "from cps.metadata_match import pick_match\n"
EDITS = [
    ("from cps.search_metadata import cl as metadata_providers\n",
     "from cps.search_metadata import cl as metadata_providers\n" + IMPORT),
    ("                metadata = results[0]\n",
     "                metadata = pick_match(book.title, [a.name for a in book.authors], results)\n"
     "                if metadata is None:\n"
     "                    log.info(f\"No matching book from {provider.__name__} for: {search_query}\")\n"
     "                    continue\n"),
]
if IMPORT in source:
    sys.exit(0)
if "def _select_metadata_result(" in source:
    print("CWA now checks matches itself: leaving its code alone. metadata_match can be removed.")
    sys.exit(0)
for old, new in EDITS:
    if source.count(old) != 1:
        sys.exit(f"{path}: expected exactly one {old.strip()!r}. CWA has changed: update {sys.argv[0]}")
    source = source.replace(old, new)
if "results[0]" in source:
    sys.exit(f"{path}: something still uses the first result unchecked. Update {sys.argv[0]}")
compile(source, path, "exec")
open(path, "w", encoding="utf-8").write(source)
