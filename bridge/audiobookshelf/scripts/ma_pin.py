"""Print the aioaudiobookshelf pin of Music Assistant's newest beta (or newest release when there is no beta).

    python scripts/ma_pin.py            # -> "2.11.0b11 0.2.2"

Used by the scheduled workflow (the CI workflow). Standard library only."""

from __future__ import annotations

import json
import re
import sys
import urllib.request

RELEASES = "https://api.github.com/repos/music-assistant/server/releases?per_page=100"
MANIFEST = "https://raw.githubusercontent.com/music-assistant/server/{tag}/music_assistant/providers/audiobookshelf/manifest.json"


def version_key(tag: str) -> tuple:
    """2.11.0b11 > 2.11.0b9 > 2.10.13; a final release outranks its own betas."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(?:b(\d+))?", tag)
    if not m:
        return ()
    major, minor, patch, beta = m.groups()
    return (int(major), int(minor), int(patch), 1 if beta is None else 0, int(beta or 0))


def newest_tag(tags: list[str]) -> str:
    """The newest beta when it is newer than every final release, else the newest final release."""
    valid = [t for t in tags if version_key(t)]
    if not valid:
        raise ValueError("no usable release tags")
    return max(valid, key=version_key)


def pin_from_manifest(manifest: dict) -> str:
    for req in manifest.get("requirements", []):
        m = re.fullmatch(r"aioaudiobookshelf==([\w.]+)", req.strip())
        if m:
            return m.group(1)
    raise ValueError("the manifest does not pin aioaudiobookshelf")


def _get(url: str) -> bytes:
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "bookdoe-abs-bridge-ci"}), timeout=60) as r:
        return r.read()


def main() -> int:
    tags = [r["tag_name"] for r in json.loads(_get(RELEASES))]
    tag = newest_tag(tags)
    print(tag, pin_from_manifest(json.loads(_get(MANIFEST.format(tag=tag)))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
