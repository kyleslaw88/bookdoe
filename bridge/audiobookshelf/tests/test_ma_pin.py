import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ma_pin  # noqa: E402


def test_newest_tag_prefers_the_newest_beta_over_older_finals_and_ignores_dev_builds():
    tags = ["2.11.0.dev2026112603", "2.11.0b9", "2.11.0b11", "2.10.13", "2.10.2"]
    assert ma_pin.newest_tag(tags) == "2.11.0b11"
    assert ma_pin.newest_tag(["2.11.0b11", "2.11.0", "2.10.13"]) == "2.11.0"
    with pytest.raises(ValueError):
        ma_pin.newest_tag(["nightly"])


def test_the_pin_is_read_from_the_provider_manifest():
    assert ma_pin.pin_from_manifest({"requirements": ["aioaudiobookshelf==0.2.2"]}) == "0.2.2"
    with pytest.raises(ValueError):
        ma_pin.pin_from_manifest({"requirements": ["other==1"]})


def test_the_recorded_pins_file_is_valid():
    pins = json.loads((Path(__file__).parent / "ma_pins.json").read_text())
    assert pins["2.10.13"] == "0.1.25"
