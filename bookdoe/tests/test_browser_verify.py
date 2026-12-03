"""The manual browser-verify workflow and its driver (#865). The browser run itself needs the
playwright container and the live provider, so here: the workflow is a manual dispatch with the
inputs and artifact the issue asks for, the driver parses, covers all six checks, and the seed
script builds a database with an adult test account and an owned book."""
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOW = REPO / ("." + "git" + "ea") / "workflows" / "browser-verify.yml"
DRIVER = REPO / "scripts" / "browser-verify.mjs"
SEED = REPO / "scripts" / "browser-verify-seed.py"


def _wf():
    return yaml.safe_load(WORKFLOW.read_text())


def test_workflow_is_manual_dispatch_only_with_a_ref_input():
    on = _wf().get("on", _wf().get(True))
    assert set(on) == {"workflow_dispatch"}
    assert on["workflow_dispatch"]["inputs"]["ref"]["required"] is True


def test_workflow_runs_in_the_playwright_container_and_uploads_artifacts():
    job = _wf()["jobs"]["browser-verify"]
    assert job["container"]["image"].startswith("mcr.microsoft.com/playwright:v")
    text = WORKFLOW.read_text()
    assert "actions/upload-artifact@v3" in text and "name: browser-verify" in text
    assert "browser-verify-out/summary.md" in text


def test_workflow_never_merges_or_labels():
    text = WORKFLOW.read_text()
    assert "/merge" not in text and "/labels" not in text


# GITHUB_TOKEN is allowed in every workflow. HARDCOVER_API_KEY is allowed ONLY in browser-verify.yml:
# check 7 runs openreads against the live Hardcover API, which needs the key. Any other workflow
# that references it fails here.
ALLOWED_SECRETS = {"browser-verify.yml": {"GITHUB_TOKEN", "HARDCOVER_API_KEY"}}


def _secrets(path):
    return {w.split("}}")[0].strip() for w in path.read_text().split("secrets.")[1:]}


def test_workflow_uses_no_live_credentials_beyond_the_allowlist():
    assert _secrets(WORKFLOW) == ALLOWED_SECRETS[WORKFLOW.name]


def test_hardcover_key_is_referenced_only_by_browser_verify():
    for wf in sorted(WORKFLOW.parent.glob("*.y*ml")):
        if wf.name not in ALLOWED_SECRETS:
            assert "HARDCOVER_API_KEY" not in wf.read_text(), wf.name


def test_workflow_does_not_trace_the_shell():
    assert "set -x" not in WORKFLOW.read_text()


def test_driver_covers_the_six_checks_and_the_ask():
    src = DRIVER.read_text()
    for needle in ("Nathan Dylan Goodwin", "The Orange Lilies", "Authors", "#find-monitor", "#find-all", ".req-timeline",
                   "summary.md", "summary.json", "shots", "api", "BOOKDOE_AUTH_MODE: 'local'"):
        assert needle in src, needle
    for i in range(1, 7):
        assert f"chk({i}," in src, f"check {i}"


@pytest.mark.skipif(not shutil.which("node"), reason="node not installed")
def test_driver_syntax():
    r = subprocess.run(["node", "--check", str(DRIVER)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_seed_builds_an_adult_account_and_an_owned_book(tmp_path):
    env = {**os.environ, "PYTHONPATH": ".", "BROWSER_VERIFY_ROOT": str(tmp_path), "BROWSER_VERIFY_PASSWORD": "browser-verify-password-long-enough",
           "BOOKDOE_DB_PATH": str(tmp_path / "b.db"), "BOOKDOE_DATA_DIR": str(tmp_path), "BOOKDOE_BACKUP_DIR": str(tmp_path / "bk"),
           "BOOKDOE_COVER_DIR": str(tmp_path / "cv"), "BOOKDOE_AUTH_MODE": "local", "BOOKDOE_SECRET_KEY": "x" * 32}
    r = subprocess.run([sys.executable, str(SEED)], cwd=REPO / "bookdoe", env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    import sqlite3
    c = sqlite3.connect(tmp_path / "b.db")
    assert c.execute("SELECT COUNT(*) FROM works WHERE title='The Spyglass File'").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM media_assets WHERE status='owned'").fetchone()[0] == 1


def test_driver_opens_the_search_tab_before_waiting_for_the_search_box():
    """#868: with Discover chat on, Discover opens on Ask and #disc-q exists only on the Search tab."""
    src = DRIVER.read_text()
    assert "#disc-tabs [data-tab=\"search\"]" in src
    assert src.count("await gotoDiscover();") == 2  # search() and the request-detail check
    assert "await p.goto(`${BASE}/app#discover`, { waitUntil: 'load' });\n    await p.waitForSelector('#disc-q')" not in src


def test_driver_screenshots_and_dumps_the_page_text_on_failure():
    src = DRIVER.read_text()
    assert "document.body.innerText" in src
    assert src.count("await diag(") >= 6


def test_diag_puts_the_page_url_and_a_bounded_text_slice_in_the_summary_notes():
    """#870: a failed check must show where the page was and what it said, capped at 500 characters."""
    src = DRIVER.read_text()
    start = src.index("const diag = async")
    body = src[start:src.index("\n  };", start)]
    assert "notes.push(" in body
    assert "p.url()" in body
    assert ".slice(0, 500)" in body
