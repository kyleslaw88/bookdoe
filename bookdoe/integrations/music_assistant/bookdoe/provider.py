"""Music Assistant side of the bookdoe provider (Music Assistant 2.10 contract): maps bookdoe works
and shows onto MA audiobooks, podcasts and episodes, streams them, resumes from bookdoe and reports
progress back through client.py.

Only importable inside a Music Assistant install; __init__.py imports it after its contract check."""
from __future__ import annotations

import secrets
from urllib.parse import quote
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import Any

from aiohttp import web
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import (
    ConfigEntryType, ContentType, ImageType, MediaType, ProviderFeature, StreamType,
)
from music_assistant_models.errors import LoginFailed, MediaNotFoundError
from music_assistant_models.media_items import (
    Audiobook, AudioFormat, MediaItemChapter, MediaItemImage, Podcast, PodcastEpisode, ProviderMapping,
    UniqueList,
)
from music_assistant_models.streamdetails import MultiPartPath, StreamDetails

from music_assistant.models.music_provider import MusicProvider

from .client import AiohttpTransport, BookdoeClient, BookdoeHTTPError, BookPlan
from .setup_flow import CONF_TOKEN, CONF_URL

CONF_SYNC_PROGRESS = "sync_progress"
SUPPORTED_FEATURES = {ProviderFeature.LIBRARY_AUDIOBOOKS, ProviderFeature.LIBRARY_PODCASTS}
SEP = "|"  # audiobook item_id is "<work>|<asset>"
# The part proxy only forwards bookdoe's own media routes, never an arbitrary path.
PROXY_PREFIXES = ("/api/v1/library/", "/api/player/v1/")
FORWARD_HEADERS = ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges")


def _content_type(fmt: str | None) -> ContentType:
    if not fmt:
        return ContentType.UNKNOWN
    if fmt.lower() == "m4b":
        return ContentType.M4B
    return ContentType.try_parse(fmt)


class BookdoeProvider(MusicProvider):
    """Audiobooks and podcasts from a bookdoe server."""

    client: BookdoeClient
    _plans: dict[str, BookPlan]

    @property
    def is_streaming_provider(self) -> bool:
        """A self-hosted library: no streaming-service stream cap."""
        return False

    async def get_config_entries(self) -> tuple[ConfigEntry, ...]:
        """Runtime options; the URL and token come from the setup flow."""
        return (
            ConfigEntry(key=CONF_SYNC_PROGRESS, type=ConfigEntryType.BOOLEAN, label="Save progress in bookdoe",
                        description="Write the playback position back to bookdoe so it shows in the apps and the "
                                    "next listener resumes there.", default_value=True, required=False),
        )

    async def handle_async_init(self) -> None:
        base = str(self.get_setup_value(CONF_URL) or "").rstrip("/")
        token = str(self.get_setup_value(CONF_TOKEN) or "")
        self.client = BookdoeClient(base, token, transport=AiohttpTransport(self.mass.http_session))
        self._plans = {}
        self._proxy_key = secrets.token_urlsafe(16)
        try:
            await self.client.check()
        except Exception as err:  # bad token, revoked device or unreachable server
            raise LoginFailed(f"bookdoe refused the token or is unreachable: {err}") from err
        self._unregister = self.mass.streams.register_dynamic_route(f"/{self.instance_id}_part", self._part)

    async def unload(self, is_removed: bool = False) -> None:
        if (unregister := getattr(self, "_unregister", None)) is not None:
            unregister()

    # ---- mapping ----
    def _mapping(self, item_id: str) -> set[ProviderMapping]:
        return {ProviderMapping(item_id=item_id, provider_domain=self.domain, provider_instance=self.instance_id)}

    def _images(self, url: str | None) -> UniqueList[MediaItemImage] | None:
        if not url:
            return None
        return UniqueList([MediaItemImage(type=ImageType.THUMB, path=self.client.absolute(url),
                                          provider=self.instance_id, remotely_accessible=False)])

    async def resolve_image(self, path: str) -> str | bytes:
        """Covers sit behind the device token, so MA cannot fetch them itself."""
        if not path.startswith(self.client.base):
            return path
        chunks = [c async for c in self.client.stream(path)]
        return b"".join(chunks)

    def _audiobook(self, w: dict[str, Any], asset: dict[str, Any]) -> Audiobook:
        item_id = f"{w['id']}{SEP}{asset['id']}"
        book = Audiobook(item_id=item_id, provider=self.instance_id, name=w["title"],
                         provider_mappings=self._mapping(item_id),
                         authors=UniqueList(a["name"] for a in w.get("authors", [])),
                         narrators=UniqueList(n["name"] for n in w.get("narrators", [])),
                         duration=int(asset.get("duration_seconds") or 0))
        book.metadata.description = w.get("description")
        book.metadata.images = self._images(w.get("cover_url"))
        return book

    def _podcast(self, s: dict[str, Any]) -> Podcast:
        podcast = Podcast(item_id=s["id"], provider=self.instance_id, name=s["title"],
                          provider_mappings=self._mapping(s["id"]))
        podcast.metadata.images = self._images(s.get("cover_url"))
        return podcast

    def _episode(self, e: dict[str, Any], podcast: Podcast, position: int) -> PodcastEpisode:
        episode_id = e.get("id") or e["episode_id"]
        return PodcastEpisode(item_id=episode_id, provider=self.instance_id, name=e["title"], position=position,
                              podcast=podcast, duration=int(e.get("duration_seconds") or 0),
                              provider_mappings=self._mapping(episode_id))

    # ---- library ----
    async def get_library_audiobooks(self) -> AsyncGenerator[Audiobook]:
        async for w, asset in self.client.audiobooks():
            yield self._audiobook(w, asset)

    async def get_audiobook(self, prov_audiobook_id: str) -> Audiobook:
        work_id, asset_id = prov_audiobook_id.split(SEP)
        try:
            w, asset = await self.client.audiobook(work_id)
            plan = await self._plan(work_id, asset_id)
        except Exception as err:
            raise MediaNotFoundError(f"Audiobook {prov_audiobook_id} not found") from err
        book = self._audiobook(w, asset)
        book.metadata.chapters = [
            MediaItemChapter(position=i + 1, name=c.get("title") or f"Chapter {i + 1}", start=float(c.get("start") or 0))
            for i, c in enumerate(plan.chapters)] or None
        book.resume_position_ms = int(plan.resume * 1000)
        return book

    async def get_library_podcasts(self) -> AsyncGenerator[Podcast]:
        for show in await self.client.podcasts():
            yield self._podcast(show)

    async def get_podcast(self, prov_podcast_id: str) -> Podcast:
        for show in await self.client.podcasts():
            if show["id"] == prov_podcast_id:
                return self._podcast(show)
        raise MediaNotFoundError(f"Podcast {prov_podcast_id} not found")

    async def get_podcast_episodes(self, prov_podcast_id: str) -> AsyncGenerator[PodcastEpisode]:
        podcast = await self.get_podcast(prov_podcast_id)
        show = await self.client.show(prov_podcast_id)
        n = 0
        for season in show.get("seasons", []):
            for e in season.get("episodes", []):
                if not e.get("missing"):
                    n += 1
                    yield self._episode(e, podcast, n)

    async def get_podcast_episode(self, prov_episode_id: str) -> PodcastEpisode:
        try:
            e = await self.client.episode(prov_episode_id)
            return self._episode(e, await self.get_podcast(e["show_id"]), 0)
        except BookdoeHTTPError as err:
            raise MediaNotFoundError(f"Episode {prov_episode_id} not found") from err

    # ---- resume and progress ----
    async def _plan(self, work_id: str, asset_id: str, *, fresh: bool = False) -> BookPlan:
        key = f"{work_id}{SEP}{asset_id}"
        if fresh or key not in self._plans:
            self._plans[key] = await self.client.plan(work_id, asset_id)
        return self._plans[key]

    async def get_resume_position(self, item_id: str, media_type: MediaType) -> tuple[bool, int, datetime | None]:
        """Where bookdoe says this account stopped; asked right before playback."""
        if media_type == MediaType.PODCAST_EPISODE:
            e = await self.client.episode(item_id)
            return False, int(float(e.get("position_seconds") or 0) * 1000), None
        work_id, asset_id = item_id.split(SEP)
        plan = await self._plan(work_id, asset_id, fresh=True)
        if not plan.resume:
            raise NotImplementedError  # nothing stored in bookdoe: MA's own history decides
        when = datetime.fromtimestamp(plan.resume_at, UTC) if plan.resume_at else None
        return False, int(plan.resume * 1000), when

    async def on_played(self, media_type: MediaType, prov_item_id: str, fully_played: bool, position: int,
                        media_item: Any = None, is_playing: bool = False) -> None:
        """MA reports the position (seconds) while playing, on seek, on stop and at the end."""
        if not self.get_config_value(CONF_SYNC_PROGRESS, True):
            return
        try:
            if media_type == MediaType.PODCAST_EPISODE:
                await self.client.report_episode(prov_item_id, float(position), force=not is_playing)
            elif media_type == MediaType.AUDIOBOOK:
                work_id, asset_id = prov_item_id.split(SEP)
                plan = await self._plan(work_id, asset_id)
                await self.client.report_book(plan, float(position), force=not is_playing)
        except Exception as err:  # never break playback over a failed save
            self.logger.warning("bookdoe progress not saved: %s", err)

    # ---- playback ----
    @property
    def _auth_args(self) -> list[str]:
        return ["-headers", f"Authorization: Bearer {self.client.token}\r\n"]

    async def get_stream_details(self, item_id: str, media_type: MediaType = MediaType.AUDIOBOOK) -> StreamDetails:
        if media_type == MediaType.PODCAST_EPISODE:
            e = await self.client.episode(item_id)
            duration = int(e.get("duration_seconds") or 0)
            return StreamDetails(provider=self.instance_id, item_id=item_id, media_type=media_type,
                                 audio_format=AudioFormat(content_type=ContentType.UNKNOWN),
                                 stream_type=StreamType.HTTP, path=e["url"], duration=duration or None,
                                 can_seek=bool(duration), allow_seek=bool(duration),
                                 extra_input_args=self._auth_args)
        work_id, asset_id = item_id.split(SEP)
        plan = await self._plan(work_id, asset_id, fresh=True)
        if not plan.tracks:
            raise MediaNotFoundError(f"Audiobook {item_id} has no playable files")
        duration = int(plan.duration)
        seekable = bool(duration) and all(t.duration for t in plan.tracks)
        audio_format = AudioFormat(content_type=_content_type(plan.format))
        if len(plan.tracks) == 1:  # one file (an M4B): ffmpeg reads and seeks it itself
            return StreamDetails(provider=self.instance_id, item_id=item_id, media_type=media_type,
                                 audio_format=audio_format, stream_type=StreamType.HTTP, path=plan.tracks[0].url,
                                 duration=duration or None, can_seek=seekable, allow_seek=seekable,
                                 extra_input_args=self._auth_args)
        # Several files: MA joins and seeks the parts itself, reading each from our proxy route
        # (ffmpeg's concat input cannot send the token header).
        base = f"{self.mass.streams.base_url}/{self.instance_id}_part"
        parts = [MultiPartPath(path=f"{base}?k={self._proxy_key}&u={quote(t.url[len(self.client.base):], safe='/')}",
                               duration=t.duration or None) for t in plan.tracks]
        return StreamDetails(provider=self.instance_id, item_id=item_id, media_type=media_type,
                             audio_format=audio_format, stream_type=StreamType.HTTP, path=parts,
                             duration=duration or None, can_seek=seekable, allow_seek=seekable)

    async def _part(self, request: web.Request) -> web.StreamResponse:
        """Proxy one part of a multi-file book from bookdoe with the token (forwards Range)."""
        path = request.query.get("u", "")
        if (not secrets.compare_digest(request.query.get("k", ""), self._proxy_key)
                or not path.startswith(PROXY_PREFIXES) or ".." in path or "//" in path or "\\" in path):
            return web.Response(status=403)
        headers = dict(self.client.headers)
        if byte_range := request.headers.get("Range"):
            headers["Range"] = byte_range
        async with self.mass.http_session.get(self.client.base + path, headers=headers) as upstream:
            response = web.StreamResponse(status=upstream.status)
            for name in FORWARD_HEADERS:
                if name in upstream.headers:
                    response.headers[name] = upstream.headers[name]
            await response.prepare(request)
            async for chunk in upstream.content.iter_chunked(64 * 1024):
                await response.write(chunk)
            await response.write_eof()
            return response
