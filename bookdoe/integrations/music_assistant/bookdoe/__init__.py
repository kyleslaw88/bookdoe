"""bookdoe provider for Music Assistant. Setup and caveats: docs/MUSIC_ASSISTANT.md.

Fails closed: setup() checks the Music Assistant version and the parts of its provider
contract this code uses, and when anything is off it logs one error and refuses to load.
Nothing heavy is imported at module level, so Music Assistant itself always starts."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from music_assistant_models.config_entries import ProviderConfig
    from music_assistant_models.provider import ProviderManifest

    from music_assistant.mass import MusicAssistant
    from music_assistant.models import ProviderInstanceType

LOGGER = logging.getLogger("music_assistant.providers.bookdoe")
# The Music Assistant releases this provider was tested against (docs/MUSIC_ASSISTANT.md).
TESTED_MIN = (2, 10, 13)
TESTED_BELOW = (2, 11, 0)


def _version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for piece in str(version).split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits or not piece.startswith(digits):
            break
        parts.append(int(digits))
    return tuple(parts)


def contract_problems(mass: object) -> list[str]:
    """Why this provider cannot load on this Music Assistant; an empty list means it can."""
    problems: list[str] = []
    version = str(getattr(mass, "version", "") or "")
    parsed = _version_tuple(version)
    if not parsed or not TESTED_MIN <= parsed < TESTED_BELOW:
        low = ".".join(map(str, TESTED_MIN))
        high = ".".join(map(str, TESTED_BELOW))
        problems.append(f"Music Assistant {version or 'unknown'} is outside the tested range {low} to below {high}")
    try:
        from music_assistant_models.enums import ContentType, ImageType, MediaType, ProviderFeature, StreamType
        from music_assistant_models.errors import LoginFailed, MediaNotFoundError  # noqa: F401
        from music_assistant_models.media_items import Audiobook, Podcast, PodcastEpisode  # noqa: F401
        from music_assistant_models.streamdetails import MultiPartPath, StreamDetails  # noqa: F401

        from music_assistant.models.music_provider import MusicProvider
        from music_assistant.models.setup_flow import SetupFlowError  # noqa: F401

        for enum, names in ((ProviderFeature, ("LIBRARY_AUDIOBOOKS", "LIBRARY_PODCASTS")),
                            (StreamType, ("HTTP",)), (MediaType, ("AUDIOBOOK", "PODCAST_EPISODE")),
                            (ImageType, ("THUMB",)), (ContentType, ("UNKNOWN",))):
            problems += [f"{enum.__name__}.{n} is missing" for n in names if not hasattr(enum, n)]
        problems += [f"MusicProvider.{n} is missing" for n in (
            "get_library_audiobooks", "get_library_podcasts", "get_audiobook", "get_podcast",
            "get_podcast_episodes", "get_podcast_episode", "get_stream_details", "get_resume_position",
            "on_played", "resolve_image", "get_setup_value", "get_config_entries") if not hasattr(MusicProvider, n)]
    except Exception as err:  # an import that moved or a missing name: the contract changed
        problems.append(f"the provider interface changed ({type(err).__name__}: {err})")
    streams = getattr(mass, "streams", None)
    if not callable(getattr(streams, "register_dynamic_route", None)) or not hasattr(streams, "base_url"):
        problems.append("mass.streams.register_dynamic_route / base_url is missing")
    if getattr(mass, "http_session", None) is None:
        problems.append("mass.http_session is missing")
    return problems


async def setup(mass: MusicAssistant, manifest: ProviderManifest, config: ProviderConfig) -> ProviderInstanceType:
    """Create the provider instance, or refuse (one logged error) when the contract is not the tested one."""
    problems = contract_problems(mass)
    if problems:
        from music_assistant_models.errors import SetupFailedError

        message = "bookdoe provider not loaded, Music Assistant is running without it: " + "; ".join(problems)
        LOGGER.error(message)
        raise SetupFailedError(message)
    from .provider import SUPPORTED_FEATURES, BookdoeProvider

    return BookdoeProvider(mass, manifest, config, SUPPORTED_FEATURES)
