"""scripts/ui-reader-walk.mjs run end to end against a stub `playwright` (no browser needed).

The stub's page serves a fake reader: #rd-next advances #rd-pos through a scripted list of
positions and then stays on the last one, so the script's selectors, stuck detection and exit
code are exercised for real.
"""
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
# In CI (CI env var set) a missing node is a failure, not a skip.
pytestmark = pytest.mark.skipif(
    shutil.which("node") is None and not os.environ.get("CI"), reason="node is not installed"
)

STUB = """
const cfg = JSON.parse(process.env.STUB_WALK);
let i = 0;
const page = {
  on(ev, fn) { if (ev === 'console' && cfg.warn_at !== undefined) page._warn = fn; },
  goto: async () => {},
  waitForSelector: async (sel) => { if (sel !== '#rd-next') throw new Error('bad selector ' + sel); },
  waitForTimeout: async () => {},
  click: async (sel) => {
    if (sel !== '#rd-next') throw new Error('bad selector ' + sel);
    if (i < cfg.positions.length - 1) i++;
    if (page._warn && i === cfg.warn_at) page._warn({ text: () => 'relocated handler failed: boom' });
  },
  evaluate: async (fn) => {
    const el = { textContent: cfg.positions[i] };
    globalThis.document = { querySelector: (s) => (s === '#rd-pos' ? el : null) };
    return fn();
  },
};
const ctx = {
  addCookies: async () => {}, route: async () => {}, newPage: async () => page,
  request: { get: async () => ({ json: async () => ({ sha: 'stub' }) }) },
};
export const chromium = { launch: async () => ({ newContext: async () => ctx, close: async () => {} }) };
"""


def _walk(tmp_path, positions, warn_at=None, extra_env=None):
    shutil.copy(SCRIPTS / "ui-reader-walk.mjs", tmp_path / "ui-reader-walk.mjs")
    shutil.copy(SCRIPTS / "reader-walk-verdict.mjs", tmp_path / "reader-walk-verdict.mjs")
    pkg = tmp_path / "node_modules" / "playwright"
    pkg.mkdir(parents=True)
    (pkg / "package.json").write_text(json.dumps({"name": "playwright", "type": "module", "main": "index.js"}))
    (pkg / "index.js").write_text(STUB)
    (tmp_path / "package.json").write_text('{"type":"module"}')
    env = {**os.environ, "READER_WORK": "1", "READER_ASSET": "2", "UI_BASE": "http://stub",
           "STUB_WALK": json.dumps({"positions": positions, "warn_at": warn_at}), **(extra_env or {})}
    r = subprocess.run(["node", str(tmp_path / "ui-reader-walk.mjs")], capture_output=True, text=True,
                       timeout=60, env=env, cwd=tmp_path)
    out = json.loads(r.stdout) if r.stdout.strip() else None
    return r.returncode, out


def test_walk_to_last_page_exits_zero(tmp_path):
    code, out = _walk(tmp_path, ["0%", "10%", "50%", "99%", "100%"])
    assert code == 0 and out["verdict"] == "reached the last page" and out["server"] == {"sha": "stub"}


def test_mid_book_stall_exits_nonzero_and_reports_position(tmp_path):
    code, out = _walk(tmp_path, ["0%", "10%", "41%"])
    assert code == 1 and "41%" in out["verdict"] and out["stuckTurns"] >= 8


def test_handler_failure_exits_nonzero(tmp_path):
    code, out = _walk(tmp_path, ["0%", "10%", "100%"], warn_at=1)
    assert code == 1 and len(out["failures"]) == 1


def test_no_percent_is_unconfirmed_end(tmp_path):
    code, _ = _walk(tmp_path, ["", "", ""])
    assert code == 3


def test_missing_env_exits_two(tmp_path):
    code, _ = _walk(tmp_path, ["0%"], extra_env={"READER_WORK": ""})
    assert code == 2
