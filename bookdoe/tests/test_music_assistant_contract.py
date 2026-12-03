"""The bookdoe Music Assistant provider against the REAL Music Assistant 2.10.13 package.

Music Assistant needs Python 3.14 and this suite runs on 3.12, so this test builds (once, then
cached) a Python 3.14 environment with uv, unpacks the pinned 2.10.13 source tarball, and runs
integrations/music_assistant/contract_tests there. Those tests import the real MusicProvider,
setup-flow session, manifest parser and media models; nothing of Music Assistant is stubbed
except the running server around the provider (conftest.py).

When the environment cannot be built (no network, no uv) the test skips, unless
BOOKDOE_REQUIRE_MA_REAL=1, which CI sets: there a missing environment is a failure."""
import hashlib
import os
import shutil
import subprocess
import sys
import tarfile
import urllib.request
from pathlib import Path

import pytest

MA_VERSION = "2.10.13"
MA_TARBALL = f"https://github.com/music-assistant/server/archive/refs/tags/{MA_VERSION}.tar.gz"
MA_SHA256 = "e98fface682f82cc24cafaddb54e134b213970738d4b575a66fb2fe36af90bb1"
CONTRACT = Path(__file__).resolve().parents[1] / "integrations" / "music_assistant" / "contract_tests"
REQUIRED = os.environ.get("BOOKDOE_REQUIRE_MA_REAL") == "1"


def _cache_root() -> Path:
    return Path(os.environ.get("BOOKDOE_MA_CACHE") or Path.home() / ".cache" / "bookdoe-ma") / MA_VERSION


def _unavailable(why: str):
    if REQUIRED:
        pytest.fail(f"real Music Assistant {MA_VERSION} environment unavailable: {why}")
    pytest.skip(f"real Music Assistant {MA_VERSION} environment unavailable: {why}")


def _uv() -> list[str]:
    exe = shutil.which("uv")
    if exe:
        return [exe]
    probe = subprocess.run([sys.executable, "-m", "uv", "--version"], capture_output=True, text=True)
    if probe.returncode == 0:
        return [sys.executable, "-m", "uv"]
    _unavailable("uv is not installed (it is in requirements-dev.txt)")


def _run(cmd: list[str], what: str, **kw):
    done = subprocess.run(cmd, capture_output=True, text=True, **kw)
    if done.returncode != 0:
        _unavailable(f"{what} failed: {(done.stdout + done.stderr)[-1500:]}")


def _environment() -> tuple[Path, Path]:
    """(python of the 3.14 environment, the unpacked 2.10.13 source), built on first use."""
    root = _cache_root()
    stamp = hashlib.sha256((CONTRACT / "requirements.txt").read_bytes() + MA_SHA256.encode()).hexdigest()
    py, src, ready = root / "venv" / "bin" / "python", root / f"server-{MA_VERSION}", root / "ready"
    if ready.exists() and ready.read_text() == stamp and py.exists() and src.is_dir():
        return py, src
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir(parents=True)
    tgz = root / "server.tar.gz"
    try:
        urllib.request.urlretrieve(MA_TARBALL, tgz)
    except OSError as err:
        _unavailable(f"cannot download {MA_TARBALL}: {err}")
    if hashlib.sha256(tgz.read_bytes()).hexdigest() != MA_SHA256:
        pytest.fail(f"{MA_TARBALL} does not match the pinned sha256: refusing to run unknown code")
    with tarfile.open(tgz) as tf:
        tf.extractall(root, filter="data")
    uv = _uv()
    _run([*uv, "venv", "--python", "3.14", str(root / "venv")], "uv venv (python 3.14)", timeout=900)
    _run([*uv, "pip", "install", "--python", str(py), "-r", str(CONTRACT / "requirements.txt")], "uv pip install", timeout=900)
    ready.write_text(stamp)
    return py, src


@pytest.mark.timeout(1800)
def test_provider_passes_the_contract_tests_on_the_real_music_assistant_package():
    py, src = _environment()
    env = {**os.environ, "PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1"}
    done = subprocess.run([str(py), "-m", "pytest", "-q", "-p", "no:cacheprovider", str(CONTRACT)],
                          capture_output=True, text=True, env=env, cwd=CONTRACT, timeout=600)
    assert done.returncode == 0, done.stdout[-4000:] + done.stderr[-2000:]
    assert " passed" in done.stdout and "failed" not in done.stdout


def test_contract_tests_use_the_real_package_not_stubs():
    """Guard against someone replacing the real imports by stand-ins."""
    text = "\n".join(p.read_text() for p in CONTRACT.glob("*.py"))
    assert "from music_assistant.models.music_provider import MusicProvider" in text
    assert "from music_assistant.models.setup_flow import SetupFlowContext, SetupSession" in text
    assert "ProviderManifest.parse" in text
    assert "types.ModuleType" not in text and "sys.modules[" not in text
