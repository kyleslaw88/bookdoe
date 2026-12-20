"""The bookdoe player API (/api/player/v1) as one bridge user: one device token, a small TTL cache."""

from __future__ import annotations

import asyncio
import json
import logging
import time

import aiohttp
from aiohttp import web

log = logging.getLogger("bridge.bookdoe")
P = "/api/player/v1"


class NotFound(Exception):
    pass


class Unavailable(Exception):
    """bookdoe did not answer, or refused this account's token."""


class _Retryable(Unavailable):
    """A failure worth another attempt (connection dropped, 502/503/504)."""


class Bookdoe:
    # catalogue reads ride out a bookdoe restart (every deploy): a few attempts over about 30 s
    RETRY_DELAYS = (2.0, 5.0, 10.0, 13.0)

    def __init__(self, http: aiohttp.ClientSession, base: str, token: str, name: str, api_timeout: float = 15.0):
        self.http, self.base, self.name = http, base, name
        # short connect and read limits for catalogue and progress calls; the session's long one stays for streams
        self._api_timeout = aiohttp.ClientTimeout(total=api_timeout, sock_connect=min(5.0, api_timeout), sock_read=api_timeout)
        self._token = token
        self._cache: dict[str, tuple[float, object]] = {}

    @property
    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def forget(self, *prefixes: str) -> None:
        """Drop cached answers whose path starts with or contains one of the prefixes."""
        for k in [k for k in self._cache if any(p in k for p in prefixes)]:
            self._cache.pop(k, None)

    async def _get_once(self, path: str) -> object:
        try:
            async with self.http.get(self.base + path, headers=self._auth, timeout=self._api_timeout) as r:
                if r.status == 404:
                    raise NotFound(path)
                if r.status in (401, 403):
                    log.error("bookdoe refused the device login of bridge user %s (HTTP %s)", self.name, r.status)
                    raise Unavailable("bookdoe refused this account's device token")
                if r.status in (502, 503, 504):
                    raise _Retryable(f"bookdoe answered HTTP {r.status}")
                if r.status >= 400:
                    raise Unavailable(f"bookdoe answered HTTP {r.status}")
                return await r.json()
        except aiohttp.ClientConnectionError as exc:  # refused, reset or dropped: bookdoe is restarting
            raise _Retryable(f"bookdoe is not reachable: {type(exc).__name__}") from None
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise Unavailable(f"bookdoe is not reachable: {type(exc).__name__}") from None

    async def get(self, path: str, ttl: float = 0) -> object:
        hit = self._cache.get(path)
        if ttl and hit and time.time() - hit[0] < ttl:
            return hit[1]
        for delay in (*self.RETRY_DELAYS, None):
            try:
                data = await self._get_once(path)
                break
            except _Retryable as exc:
                if delay is None:
                    raise Unavailable(str(exc)) from None
                await asyncio.sleep(delay)
        self._cache[path] = (time.time(), data)
        return data

    async def send(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            async with self.http.request(method, self.base + path, json=body, headers=self._auth, timeout=self._api_timeout) as r:
                text = await r.text()
                status = r.status
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise Unavailable(f"bookdoe is not reachable: {type(exc).__name__}") from None
        if status == 404:
            raise NotFound(path)
        if status >= 400:
            log.warning("bookdoe write %s %s for %s failed: HTTP %s", method, path.split("?")[0], self.name, status)
            raise Unavailable(f"bookdoe answered HTTP {status}")
        self.forget(f"{P}/progress", "/podcasts/shows/", f"{P}/audio/", f"{P}/continue")
        try:
            return json.loads(text) if text else {}
        except ValueError:
            return {}

    async def proxy(self, request: web.Request, path: str, extra: dict[str, str] | None = None) -> web.StreamResponse:
        """Stream bookdoe bytes (media, covers) to the caller with the token added here, Range kept.
        `extra` headers are set on the answer (a download's Content-Disposition)."""
        if not path.startswith("/"):
            raise web.HTTPNotFound(text='{"error": "not found"}', content_type="application/json")
        headers = dict(self._auth)
        if rng := request.headers.get("Range"):
            headers["Range"] = rng
        try:
            r = await self.http.get(self.base + path, headers=headers)
        except (aiohttp.ClientError, TimeoutError):
            raise web.HTTPBadGateway(text='{"error": "bookdoe is not reachable"}', content_type="application/json") from None
        try:
            if r.status >= 400:
                raise web.HTTPNotFound(text='{"error": "not found"}', content_type="application/json") if r.status in (401, 403, 404) \
                    else web.HTTPBadGateway(text='{"error": "bookdoe error"}', content_type="application/json")
            resp = web.StreamResponse(status=r.status)
            for h in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "Cache-Control", "ETag"):
                if h in r.headers:
                    resp.headers[h] = r.headers[h]
            resp.headers.update(extra or {})
            try:
                await resp.prepare(request)
                if request.method != "HEAD":
                    async for chunk in r.content.iter_chunked(65536):
                        await resp.write(chunk)
                await resp.write_eof()
            except ConnectionError:  # the player or ffprobe hung up (seek, skip, stop, enough bytes read): normal, not an error
                log.debug("client closed the stream of %s early", self.name)
            return resp
        finally:
            r.release()
