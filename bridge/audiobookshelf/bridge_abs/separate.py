"""Per-user item ids and titles, so Music Assistant keeps each person's copy of a book as its own entry
(it merges items with the same id, or the same title, across provider instances). Off by default.

Outbound, every item id this user is shown gets `<name>~` in front and every title gets the user's prefix.
Inbound, an id without this user's marker is refused (404): another person's id, or a bare bookdoe id,
can never reach bookdoe through this login."""

from __future__ import annotations

import re

from .bookdoe import NotFound

_MEDIA_URL = re.compile(r"^(/bridge/media/)")


class Separation:
    def __init__(self, name: str, title_prefix: str):
        self.marker = f"{name.lower()}~"
        self.title_prefix = title_prefix

    def inbound(self, item_id: str) -> str:
        if not item_id.startswith(self.marker) or len(item_id) == len(self.marker):
            raise NotFound("item")
        return item_id[len(self.marker):]

    def _id(self, v):
        return self.marker + v if isinstance(v, str) and v else v

    def _title(self, v):
        return self.title_prefix + v if isinstance(v, str) else v

    def outbound(self, obj):
        if isinstance(obj, list):
            return [self.outbound(x) for x in obj]
        if not isinstance(obj, dict):
            return obj
        out = {k: self.outbound(v) for k, v in obj.items()}
        if "libraryItemId" in out:
            out["libraryItemId"] = self._id(out["libraryItemId"])
        if isinstance(out.get("media"), dict) and "mediaType" in out:  # a library item
            for k in ("id", "ino"):
                out[k] = self._id(out.get(k))
            meta = out["media"].get("metadata")
            if isinstance(meta, dict):
                for k in ("title", "titleIgnorePrefix"):
                    if k in meta:
                        meta[k] = self._title(meta[k])
        elif "currentTime" in out and "libraryItemId" in out and "isFinished" in out:  # a progress record
            out["id"] = self._id(out.get("id"))
        elif "displayTitle" in out:  # a playback session
            out["displayTitle"] = self._title(out["displayTitle"])
            if isinstance(out.get("mediaMetadata"), dict) and "title" in out["mediaMetadata"]:
                out["mediaMetadata"]["title"] = self._title(out["mediaMetadata"]["title"])
        if isinstance(out.get("contentUrl"), str) and _MEDIA_URL.match(out["contentUrl"]):
            out["contentUrl"] = _MEDIA_URL.sub(lambda m: m.group(1) + self.marker, out["contentUrl"])
        return out
