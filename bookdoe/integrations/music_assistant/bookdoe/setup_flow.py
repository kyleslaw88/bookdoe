"""Setup flow (Music Assistant 2.10 contract): ask for the bookdoe URL and a device token, check them with GET /me.

A wrong token or an unreachable server sends the form back with an error; nothing is stored until the check passes."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import aiohttp
from music_assistant_models.config_entries import ConfigEntry
from music_assistant_models.enums import ConfigEntryType

from music_assistant.models.setup_flow import SetupFlowError

if TYPE_CHECKING:
    from music_assistant.models.setup_flow import SetupSession

CONF_URL = "url"
CONF_TOKEN = "token"

_ENTRIES = (
    ConfigEntry(key=CONF_URL, type=ConfigEntryType.STRING, label="bookdoe URL", required=True,
                description="Base address of the bookdoe server, e.g. https://books.example"),
    ConfigEntry(key=CONF_TOKEN, type=ConfigEntryType.SECURE_STRING, label="Device token", required=True,
                description="Pair a device in bookdoe (Settings > Devices) and paste its alxd_ token. "
                            "A kid's token only shows that kid's books."),
)


async def _check(session: SetupSession, url: str, token: str) -> str | None:
    """Return an error slug, or None when the server accepts the token."""
    if not url.startswith(("http://", "https://")):
        return "cannot_connect"
    try:
        async with session.mass.http_session.get(
            f"{url.rstrip('/')}/api/player/v1/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=aiohttp.ClientTimeout(total=10),
        ) as resp:
            if resp.status in (401, 403):
                return "invalid_auth"
            if resp.status != 200:
                return "cannot_connect"
            return None
    except (aiohttp.ClientError, TimeoutError):
        return "cannot_connect"


async def run_setup(session: SetupSession) -> None:
    """Collect URL + token, validate, then persist as setup_data and load the provider."""
    errors: dict[str, str] | None = None
    data = dict(session.context.setup_data)
    while True:
        entries = [replace(e, value=data.get(e.key, e.value)) for e in _ENTRIES]
        submitted = await session.form(entries, step_id="user", errors=errors, last_step=True)
        data.update(submitted)
        if err := await _check(session, str(data[CONF_URL]), str(data[CONF_TOKEN])):
            errors = {"base": err}
            continue
        try:
            await session.finish(data)
            return
        except SetupFlowError as e:
            errors = {"base": e.translation_key or str(e)}
