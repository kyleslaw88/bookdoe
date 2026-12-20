"""Settings from the environment. Every secret can come from a file (`NAME_FILE`), which is what
Docker/Unraid secrets give you; nothing secret is read from, or baked into, the image."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class UserConfig:
    name: str
    password: str = field(repr=False)
    api_key: str = field(repr=False)
    bookdoe_token: str = field(repr=False)
    separate_items: bool = False  # per-user item ids and a per-user title prefix (see README)
    title_prefix: str = ""
    show_uncertain_series: bool = False  # like bookdoe's "Show uncertain series" switch; hidden by default


@dataclass(frozen=True)
class Config:
    bookdoe_url: str
    users: tuple[UserConfig, ...]
    host: str = "127.0.0.1"
    port: int = 13378
    data_dir: Path = Path("/data")
    ffprobe: str = "ffprobe"
    probe_concurrency: int = 3
    probe_timeout: float = 300.0
    probe_wait: float = 20.0  # how long one request waits for probes before answering without them
    session_ttl: float = 48 * 3600.0
    probe_base: str = ""  # default http://127.0.0.1:<port>
    login_max_failures: int = 10  # per client address and 10 minutes
    api_timeout: float = 15.0  # seconds: catalogue and progress calls to bookdoe (streams keep a long one)


def _secret(env: dict[str, str], name: str) -> str:
    """`NAME`, or the contents of the file `NAME_FILE` points at (trailing newline stripped)."""
    path = env.get(f"{name}_FILE", "").strip()
    if path:
        try:
            return Path(path).read_text().strip()
        except OSError as exc:
            raise ConfigError(f"{name}_FILE {path}: {exc.strerror}") from None
    return env.get(name, "").strip()


def _flag(env: dict[str, str], name: str) -> bool:
    return env.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _key(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "_", name.upper())


def load(env: dict[str, str] | None = None) -> Config:
    env = dict(os.environ if env is None else env)
    url = env.get("BRIDGE_BOOKDOE_URL", "").strip().rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ConfigError("BRIDGE_BOOKDOE_URL must be the bookdoe base URL (http:// or https://)")
    names = [n.strip() for n in env.get("BRIDGE_USERS", "").split(",") if n.strip()]
    if not names:
        raise ConfigError("BRIDGE_USERS must list at least one bridge user, e.g. alice,bob,carol")
    if len({n.lower() for n in names}) != len(names):
        raise ConfigError("BRIDGE_USERS lists a name twice")
    users, seen = [], set()
    for name in names:
        k = f"BRIDGE_USER_{_key(name)}"
        user = UserConfig(name=name, password=_secret(env, f"{k}_PASSWORD"), api_key=_secret(env, f"{k}_API_KEY"),
                          bookdoe_token=_secret(env, f"{k}_BOOKDOE_TOKEN"),
                          separate_items=_flag(env, f"{k}_SEPARATE_ITEMS"),
                          title_prefix=env.get(f"{k}_TITLE_PREFIX", f"{name[:1].upper()}{name[1:]}: "),
                          show_uncertain_series=_flag(env, f"{k}_SHOW_UNCERTAIN_SERIES"))
        if not user.bookdoe_token:
            raise ConfigError(f"{k}_BOOKDOE_TOKEN (or {k}_BOOKDOE_TOKEN_FILE) is not set")
        if not user.password and not user.api_key:
            raise ConfigError(f"{k}_PASSWORD or {k}_API_KEY (or the _FILE form) must be set: it is what you type into Music Assistant")
        for cred in (user.password, user.api_key):
            if cred and cred in seen:
                raise ConfigError("two bridge users share a credential; every user needs their own")
            if cred:
                seen.add(cred)
        if user.api_key and len(user.api_key) < 16:
            raise ConfigError(f"{k}_API_KEY is shorter than 16 characters")
        users.append(user)
    return Config(
        bookdoe_url=url, users=tuple(users), host=env.get("BRIDGE_HOST", "127.0.0.1").strip(),
        port=int(env.get("BRIDGE_PORT", "13378")),
        data_dir=Path(env.get("BRIDGE_DATA_DIR", "/data")), ffprobe=env.get("BRIDGE_FFPROBE", "ffprobe"),
        probe_concurrency=int(env.get("BRIDGE_PROBE_CONCURRENCY", "3")),
        probe_timeout=float(env.get("BRIDGE_PROBE_TIMEOUT", "300")),
        probe_wait=float(env.get("BRIDGE_PROBE_WAIT", "20")),
        session_ttl=float(env.get("BRIDGE_SESSION_TTL_HOURS", "48")) * 3600,
        probe_base=env.get("BRIDGE_PROBE_BASE", "").strip().rstrip("/"),
        login_max_failures=int(env.get("BRIDGE_LOGIN_MAX_FAILURES", "10")),
        api_timeout=float(env.get("BRIDGE_API_TIMEOUT", "15")))
