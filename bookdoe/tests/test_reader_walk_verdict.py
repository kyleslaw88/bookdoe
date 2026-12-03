"""The reader walk's pass/fail decision (scripts/reader-walk-verdict.mjs), evaluated with node."""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

MOD = Path(__file__).resolve().parents[2] / "scripts" / "reader-walk-verdict.mjs"
# In CI (CI env var set) a missing node is a failure, not a skip.
pytestmark = pytest.mark.skipif(
    shutil.which("node") is None and not os.environ.get("CI"), reason="node is not installed"
)


def _v(failures, last, stuck):
    js = (f"import {{verdict}} from {json.dumps(MOD.as_uri())};"
          f"console.log(JSON.stringify(verdict({{failures:{json.dumps(failures)},last:{json.dumps(last)},stuck:{stuck}}})))")
    out = subprocess.run(["node", "--input-type=module", "-e", js], capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_last_page_passes():
    assert _v([], "100%", 8)["code"] == 0


def test_handler_failure_fails_even_at_end():
    assert _v([{"cfi": "x", "msg": "relocated handler failed"}], "100%", 8)["code"] == 1


def test_mid_book_stall_fails_and_reports_position():
    v = _v([], "41%", 8)
    assert v["code"] == 1 and "41%" in v["reason"]


def test_no_percent_is_not_confirmed_end():
    assert _v([], "", 8)["code"] == 3


def test_not_stuck_is_not_a_pass():
    assert _v([], "100%", 3)["code"] == 1
