"""Guard the universal reader and player design (#83): the sections the issue asks for, and no stale paths."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[2]
DOC = "docs/UNIVERSAL_CLIENT_PLAN.md"


def _doc():
    return (ROOT / DOC).read_text(encoding="utf-8")


def _section(text, heading):
    """The body of one '## ' section, up to the next '## ' heading."""
    start = text.index(heading)
    nxt = text.find("\n## ", start + len(heading))
    return text[start:] if nxt < 0 else text[start:nxt]


def test_provider_interface_is_specified():
    s = _section(_doc(), "## 2. Provider interface")
    for name in ("ProviderCapabilities", "readingPosition", "reportReading", "ProgressRouter", "LocalProgressStore", "ItemKey", "MatchHints"):
        assert name in s, name


def test_capability_matrix_covers_every_server_the_issue_names():
    s = _section(_doc(), "## 3. Per-server capabilities and gaps")
    header = next(line for line in s.splitlines() if line.startswith("| Server |"))
    for col in ("Auth", "Audio progress", "Ebook progress", "Ebook file", "Audio stream", "Gaps"):
        assert col in header, col
    rows = {line.split("|")[1].strip() for line in s.splitlines() if line.startswith("| **")}
    for server in ("bookdoe", "Audiobookshelf", "Jellyfin", "Plex", "OPDS 1.2", "OPDS 2.0", "Komga", "Kavita", "Calibre"):
        assert any(server in r for r in rows), server


def test_v1_server_list_is_recommended():
    s = _section(_doc(), "## 4. Recommended v1 server list")
    v1 = {line.split("|")[1].strip() for line in s.splitlines() if re.match(r"\| [^|]+ \| yes \|", line)}
    assert v1 == {"bookdoe", "Audiobookshelf", "Jellyfin", "OPDS 1.2"}


def test_competitive_scan_and_monetization_have_recommendations():
    doc = _doc()
    scan = _section(doc, "## 8. Competitive scan")
    for app in ("Plappa", "Audiobookshelf app", "ShelfPlayer", "Prologue", "Lithium", "Moon+ Reader", "KOReader", "Readest"):
        assert f"| {app} |" in scan, app
    money = _section(doc, "## 9. Monetization")
    assert "**Recommendation: C**" in money
    for q in ("Monetization model", "One app or a separate brand", "Native stack", "v1 servers", "Competitive scan"):
        assert f"| {q} |" in money, q
    assert "No GPL or AGPL code is in" in money


def test_follow_ups_are_filed_and_numbered():
    s = _section(_doc(), "## 10. Proposed follow-up issues")
    rows = [line for line in s.splitlines() if re.match(r"\| F\d+ \|", line)]
    assert [r.split("|")[1].strip() for r in rows] == [f"F{i}" for i in range(1, 11)]
    for r in rows:
        assert re.fullmatch(r"#\d+", r.split("|")[3].strip()), r
    assert "`hold`" in s and "#83" in s and "#27" in s


def test_repo_paths_it_cites_exist():
    for path in sorted(set(re.findall(r"`((?:ios|android|bookdoe|docs)/[\w./-]+)`", _doc()))):
        assert (ROOT / path).exists(), path


def test_plan_stays_out_of_the_public_snapshot():
    assert DOC in (ROOT / "scripts/release/public-snapshot.sh").read_text()
