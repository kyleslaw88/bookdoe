"""Guards openreads/docker-compose.deploy.yml (production openreads-v2, #887)."""
from pathlib import Path

import pytest
import yaml

COMPOSE = Path(__file__).resolve().parents[1] / "docker-compose.deploy.yml"

# The production deploy overlay is private and is removed from the public snapshot.
pytestmark = pytest.mark.skipif(not COMPOSE.exists(), reason="deploy overlay is not in the public snapshot")


def _load():
    return yaml.safe_load(COMPOSE.read_text())


def test_service_keeps_name_alias_and_restart():
    svc = _load()["services"]["openreads"]
    assert svc["container_name"] == "openreads-v2"
    assert "openreads-v2" in svc["networks"]["books"]["aliases"]
    assert svc["restart"] == "unless-stopped"


def test_data_volume_and_env_file():
    svc = _load()["services"]["openreads"]
    assert any(str(v).endswith(":/data") for v in svc["volumes"])
    assert ".env" in svc["env_file"]


def test_external_network_and_no_inline_secret():
    nets = _load()["networks"]["books"]
    assert nets["external"] is True
    assert "BOOKS_NETWORK" in nets["name"]
    assert "HARDCOVER_API_KEY" not in COMPOSE.read_text().replace("HARDCOVER_API_KEY etc.", "")
