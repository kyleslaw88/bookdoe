"""Seed the throwaway instance for scripts/browser-verify.mjs (run with cwd=<target>/bookdoe).

Local auth with one adult test account and one owned book by the author the check searches for,
so the owned mark has something to show. Nothing here touches a real library or real accounts:
the database lives under BROWSER_VERIFY_ROOT, which the driver creates and deletes."""
import os
import pathlib
import sys

root = os.environ["BROWSER_VERIFY_ROOT"]
pathlib.Path(root).mkdir(parents=True, exist_ok=True)
sys.path.insert(0, ".")
from app import auth, db  # noqa: E402
from app.services import migration  # noqa: E402

import helpers_seed  # noqa: E402

db.init_db()
auth.create_local_user("ada", os.environ["BROWSER_VERIFY_PASSWORD"], is_admin=True)
auth.create_local_user("jane", os.environ["BROWSER_VERIFY_PASSWORD"], is_admin=False, access_scope="full")
wid = migration._find_or_create_stub({"title": "The Spyglass File", "author": "Nathan Dylan Goodwin", "identifiers": {}})
helpers_seed.own(wid)
print("seeded")
