"""deploy/demo/edge.conf proxies only the Player paths; admin routes are 404 (#938)."""
import re
from pathlib import Path

CONF = (Path(__file__).resolve().parents[2] / "deploy" / "demo" / "edge.conf").read_text()


def _locations():
    """Return (modifier, pattern, body) for each top-level location block."""
    return [(m.group(1), m.group(2), m.group(3))
            for m in re.finditer(r"location\s+(~\*?|=)?\s*(\S+)\s*\{([^{}]*)\}", CONF)]


def _proxied(path):
    """Mimic nginx: exact match, then first matching regex, then longest prefix."""
    locs = _locations()
    for mod, pat, body in locs:
        if mod == "=" and pat == path:
            return "proxy_pass" in body
    for mod, pat, body in locs:
        if mod and mod.startswith("~") and re.search(pat, path):
            return "proxy_pass" in body
    prefix = [(p, b) for m, p, b in locs if not m and path.startswith(p)]
    return "proxy_pass" in max(prefix, key=lambda x: len(x[0]))[1]


def test_admin_api_not_proxied():
    for path in ("/api/v1/users", "/api/v1/indexers", "/api/v1/jobs", "/api/v1/root-folders",
                 "/api/v1/libraryx", "/manage", "/setup", "/api/playerx", "/other"):
        assert not _proxied(path), path


def test_player_paths_proxied():
    for path in ("/", "/app", "/app/x", "/assets/a.js", "/api/player/x", "/api/v1/library",
                 "/api/v1/library/1", "/api/v1/auth/login", "/opds/", "/opds"):
        assert _proxied(path), path
