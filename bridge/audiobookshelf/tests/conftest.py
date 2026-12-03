"""Fixtures: a fake bookdoe on a real socket, the bridge on a real socket, and the real
aioaudiobookshelf client talking to it (installed at the version under test)."""

from __future__ import annotations

import socket
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web

from bridge_abs import config
from bridge_abs.app import make_app

from .fake_bookdoe import FakeBookdoe

PASSWORDS = {"alice": "alice-bridge-password", "bob": "bob-bridge-password"}
API_KEY_ALICE = "alice-api-key-0123456789abcdef"
FAKE_FFPROBE = """#!{python}
import sys, urllib.request
data = urllib.request.urlopen(sys.argv[-1]).read()
print(len(data) / 1000.0)
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class Running:
    runner: web.AppRunner
    url: str
    port: int
    bridge: object

    async def stop(self) -> None:
        await self.runner.cleanup()


async def serve(app: web.Application, port: int = 0) -> tuple[web.AppRunner, int]:
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]  # noqa: SLF001


@pytest.fixture
async def fake():
    f = FakeBookdoe()
    runner, port = await serve(f.app())
    f.url = f"http://127.0.0.1:{port}"
    yield f
    await runner.cleanup()


@pytest.fixture
def ffprobe(tmp_path) -> str:
    p = tmp_path / "fake-ffprobe"
    p.write_text(FAKE_FFPROBE.format(python=sys.executable))
    p.chmod(p.stat().st_mode | stat.S_IEXEC)
    return str(p)


@pytest.fixture
def settings(fake, tmp_path, ffprobe) -> dict[str, str]:
    port = free_port()
    return {
        "BRIDGE_BOOKDOE_URL": fake.url, "BRIDGE_USERS": "alice,bob", "BRIDGE_HOST": "127.0.0.1", "BRIDGE_PORT": str(port),
        "BRIDGE_DATA_DIR": str(tmp_path / "data"), "BRIDGE_FFPROBE": ffprobe, "BRIDGE_PROBE_WAIT": "30",
        "BRIDGE_USER_ALICE_PASSWORD": PASSWORDS["alice"], "BRIDGE_USER_ALICE_API_KEY": API_KEY_ALICE,
        "BRIDGE_USER_ALICE_BOOKDOE_TOKEN": "alxd_alice_token",
        "BRIDGE_USER_BOB_PASSWORD": PASSWORDS["bob"], "BRIDGE_USER_BOB_BOOKDOE_TOKEN": "alxd_bob_token",
    }


@pytest.fixture
async def start_bridge(settings):
    started: list[Running] = []

    async def start(**overrides) -> Running:
        cfg = config.load({**settings, **overrides})
        app = make_app(cfg)
        runner, port = await serve(app, cfg.port)
        r = Running(runner, f"http://127.0.0.1:{port}", port, app["bridge"])
        started.append(r)
        return r

    yield start
    for r in started:
        await r.stop()  # cleaning up a runner the test already stopped is a no-op


@pytest.fixture
async def bridge(start_bridge) -> Running:
    return await start_bridge()


@pytest.fixture
async def http():
    async with aiohttp.ClientSession() as s:
        yield s


@pytest.fixture
def datadir(settings) -> Path:
    return Path(settings["BRIDGE_DATA_DIR"])


@pytest.fixture(autouse=True)
def quick_retries(monkeypatch):
    from bridge_abs.bookdoe import Bookdoe
    monkeypatch.setattr(Bookdoe, "RETRY_DELAYS", (0.01, 0.01))
