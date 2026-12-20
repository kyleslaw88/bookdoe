"""iOS pen test F-5 (#432): ProgressQueue and DownloadPlan persist with complete file protection on iOS,
matching ServerStore.swift, and no `.atomic`-only write is left outside the non-iOS fallback."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
KIT = REPO_ROOT / "ios" / "Packages" / "BookdoeKit" / "Sources" / "BookdoeKit"
PROTECTED = [
    KIT / "Sync" / "ProgressQueue.swift",
    KIT / "Downloads" / "DownloadPlan.swift",
    KIT / "Servers" / "ServerStore.swift",
]
OPTION = ".completeFileProtectionUntilFirstUserAuthentication"
WRITE = re.compile(r"\.write\(to:[^\n]*options:\s*\[([^\]]*)\]")


def _writes(text):
    """(options, inside the `#else` of an `#if os(iOS)` block) for every `data.write(to:options:)`."""
    out, branch = [], None
    for line in text.splitlines():
        s = line.strip()
        if s == "#if os(iOS)":
            branch = "ios"
        elif s == "#else" and branch == "ios":
            branch = "else"
        elif s == "#endif":
            branch = None
        m = WRITE.search(line)
        if m:
            out.append((m.group(1), branch == "else"))
    return out


@pytest.mark.parametrize("path", PROTECTED, ids=lambda p: p.name)
def test_persistence_uses_complete_file_protection(path):
    writes = _writes(path.read_text())
    assert any(OPTION in opts and ".atomic" in opts and not fallback for opts, fallback in writes), path.name


@pytest.mark.parametrize("path", PROTECTED, ids=lambda p: p.name)
def test_no_unprotected_atomic_write_on_ios(path):
    bare = [opts for opts, fallback in _writes(path.read_text()) if OPTION not in opts and not fallback]
    assert not bare, f"{path.name} has an .atomic write without file protection outside the non-iOS fallback: {bare}"


def test_checker_flags_atomic_only_write():
    unprotected = "try? data.write(to: fileURL, options: [.atomic])\n"
    assert _writes(unprotected) == [(".atomic", False)]
    guarded = f"#if os(iOS)\ntry? data.write(to: u, options: [.atomic, {OPTION}])\n#else\n{unprotected}#endif\n"
    assert _writes(guarded) == [(f".atomic, {OPTION}", False), (".atomic", True)]
