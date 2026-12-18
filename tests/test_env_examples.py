"""Example env files must not ship usable credentials."""
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SECRET_KEYS = ("CK_FUSION_TOKEN", "CK_EVENTS_TOKEN", "FUSION_TOKEN")


@pytest.mark.parametrize("name", [".env.example", "master/.env.example"])
def test_intake_tokens_are_empty_in_examples(name):
    values = {}
    for line in (ROOT / name).read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key] = value
    for key in SECRET_KEYS:
        assert values.get(key, "") == "", f"{name}: {key} must be empty so a copied file stays closed"


def test_fusion_override_publishes_loopback_only():
    text = (ROOT / "docker-compose.fusion.yml").read_text()
    assert '"127.0.0.1:${CK_BRIDGE_HOST_PORT:-8090}:8090"' in text
    assert "0.0.0.0" not in text
