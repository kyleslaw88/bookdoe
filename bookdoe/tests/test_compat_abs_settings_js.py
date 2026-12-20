"""Management > Settings > Player apps: the Audiobookshelf compat toggle and its sign-ins (#211).

Evaluated with node against the <compat-abs> block in static/app.js: no browser, no network."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

APP_JS = Path(__file__).resolve().parents[1] / "app" / "static" / "app.js"
pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")

CFG = {"abs_enabled": False, "abs_env_override": None, "abs_env_name": "BOOKDOE_COMPAT_ABS", "abs_url": "https://books.example/compat/abs"}
ITEM = {"id": "c1", "client": "Safari on iOS", "owner": "ada", "login_method": "api_key", "created_at": 1, "last_used_at": None}


def _html(cfg, items, admin=True) -> str:
    src = APP_JS.read_text()
    block = re.search(r"// <compat-abs>.*?// </compat-abs>", src, re.S)
    assert block, "compat-abs block is missing from app.js"
    prelude = ("const PRODUCT = 'bookdoe'; const e = s => String(s ?? '').replace(/</g, '&lt;'); const escAttr = e;"
               " const fmtDate = t => 'D' + t;\n")
    out = subprocess.run(["node", "-e", f"{prelude}{block.group(0)}\nconsole.log(JSON.stringify(compatAbsHtml({json.dumps(cfg)}, {json.dumps(items)}, {json.dumps(admin)})))"],
                         capture_output=True, text=True, timeout=30, check=True)
    return json.loads(out.stdout)


def test_tab_is_listed_and_routed():
    src = APP_JS.read_text()
    assert "['players','Player apps']" in src and "if(tab==='players')return settingsPlayerApps(el);" in src
    assert "api('/api/v1/settings/compat',{method:'PUT',body:{abs_enabled:box.checked}})" in src


def test_toggle_reflects_the_setting_and_shows_the_server_address():
    off = _html(CFG, [])
    assert 'id="compat-abs-on"  >' in off and "https://books.example/compat/abs" in off and "No player app is signed in." in off
    on = _html({**CFG, "abs_enabled": True}, [])
    assert 'id="compat-abs-on" checked' in on and "disabled" not in on


def test_env_override_locks_the_toggle_and_names_the_variable():
    html = _html({**CFG, "abs_enabled": True, "abs_env_override": True}, [])
    assert 'checked disabled' in html and "BOOKDOE_COMPAT_ABS" in html


def test_signins_are_listed_with_a_revoke_button():
    html = _html({**CFG, "abs_enabled": True}, [ITEM])
    assert "Safari on iOS" in html and "ada · API key" in html and 'class="button ghost compact compat-revoke" data-id="c1"' in html
