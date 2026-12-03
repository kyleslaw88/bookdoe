"""The bookdoe Audiobookshelf bridge (bridge/audiobookshelf) against the REAL aioaudiobookshelf client,
at each version Music Assistant pins (tests/ma_pins.json: 2.10.13 and the newest beta).

The bridge has its own requirements and tests, so this builds one small uv environment per pin
(cached) with the bridge's test requirements plus that exact client, and runs the bridge's own
suite in it: login (good and bad), full sync, playback session, sync/close, progress, restart with
persisted tokens, and the rest of bridge/audiobookshelf/tests.

When the environment cannot be built (no network, no uv) the test skips, unless
BOOKDOE_REQUIRE_MA_REAL=1, which CI sets: there a missing environment is a failure."""
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[2] / "bridge" / "audiobookshelf"
PINS = json.loads((BRIDGE / "tests" / "ma_pins.json").read_text())
REQUIRED = os.environ.get("BOOKDOE_REQUIRE_MA_REAL") == "1"


def _unavailable(why: str):
    if REQUIRED:
        pytest.fail(f"bridge test environment unavailable: {why}")
    pytest.skip(f"bridge test environment unavailable: {why}")


def _uv() -> list[str]:
    exe = shutil.which("uv")
    if exe:
        return [exe]
    if subprocess.run([sys.executable, "-m", "uv", "--version"], capture_output=True).returncode == 0:
        return [sys.executable, "-m", "uv"]
    _unavailable("uv is not installed (it is in requirements-dev.txt)")


def _environment(pin: str) -> Path:
    root = Path(os.environ.get("BOOKDOE_ABS_BRIDGE_CACHE") or Path.home() / ".cache" / "bookdoe-abs-bridge") / pin
    py, ready = root / "bin" / "python", root / "ready"
    stamp = hashlib.sha256((BRIDGE / "requirements-test.txt").read_bytes() + (BRIDGE / "requirements.txt").read_bytes()
                           + pin.encode() + sys.version.encode()).hexdigest()
    if ready.exists() and ready.read_text() == stamp and py.exists():
        return py
    shutil.rmtree(root, ignore_errors=True)
    uv = _uv()
    for cmd, what in [([*uv, "venv", "--python", sys.executable, str(root)], "uv venv"),
                      ([*uv, "pip", "install", "--python", str(py), "-r", str(BRIDGE / "requirements-test.txt"),
                        f"aioaudiobookshelf=={pin}"], "uv pip install")]:
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if done.returncode != 0:
            _unavailable(f"{what} failed: {(done.stdout + done.stderr)[-1500:]}")
    ready.write_text(stamp)
    return py


@pytest.mark.timeout(900)
@pytest.mark.parametrize("ma,pin", sorted(PINS.items()))
def test_bridge_passes_its_suite_with_the_real_client_at_each_pinned_version(ma, pin):
    py = _environment(pin)
    done = subprocess.run([str(py), "-m", "pytest", "-q", "-p", "no:cacheprovider", "-o", "addopts=", "tests"],
                          capture_output=True, text=True, cwd=BRIDGE, timeout=600,
                          env={**os.environ, "PYTHONPATH": str(BRIDGE), "PYTHONDONTWRITEBYTECODE": "1"})
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    assert " passed" in done.stdout and " failed" not in done.stdout
    ver = subprocess.run([str(py), "-c", "import aioaudiobookshelf as a; print(a.__version__)"], capture_output=True, text=True)
    assert ver.stdout.strip() == pin


def test_the_bridge_tests_use_the_real_client_not_stand_ins():
    text = "\n".join(p.read_text() for p in (BRIDGE / "tests").glob("test_*.py"))
    assert "from aioaudiobookshelf import" in text and "get_user_client" in text
    assert "types.ModuleType" not in text and "sys.modules[" not in text


def test_the_pins_include_the_ma_2_10_13_client():
    assert PINS["2.10.13"] == "0.1.25"
