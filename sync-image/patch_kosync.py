"""Make CWA's KOSync call cps/kosync_match.py when progress is saved. Exits with an error if CWA's code has changed."""
import sys

path = sys.argv[1]
source = open(path, encoding="utf-8").read()
CALL = "        kosync_match.learn(user, document, data)\n"
EDITS = [
    ("from ..settings import is_koreader_sync_enabled\n",
     "from ..settings import is_koreader_sync_enabled\nfrom ... import kosync_match\n"),
    ("        # Enrich response with Calibre book information if available\n",
     CALL + "\n        # Enrich response with Calibre book information if available\n"),
]
if CALL in source:
    sys.exit(0)
for old, new in EDITS:
    if source.count(old) != 1:
        sys.exit(f"{path}: expected exactly one {old.strip()!r}. CWA has changed: update {sys.argv[0]}")
    source = source.replace(old, new)
# The call must sit in update_progress, after the user is signed in and the fields are checked.
put = source[source.index("def update_progress("):]
if not 0 <= put.find("user = authenticate_user()") < put.find("percentage_float") < put.find(CALL):
    sys.exit(f"{path}: update_progress isn't laid out as expected. Update {sys.argv[0]}")
compile(source, path, "exec")
open(path, "w", encoding="utf-8").write(source)
