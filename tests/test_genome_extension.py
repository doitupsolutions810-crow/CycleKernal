"""Combined bridge: canonical contract intact, evolution layer present and guarded."""
import asyncio
import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
GENOME_TOKEN = "unit-genome-token"


@pytest.fixture
def combined(monkeypatch, tmp_path):
    monkeypatch.setenv("CK_GENOME_TOKEN", GENOME_TOKEN)
    monkeypatch.setenv("CK_EVENTS_PATH", str(tmp_path / "events.json"))
    monkeypatch.setenv("CK_SYNTHETIC", "0")
    monkeypatch.setenv("WS_RELAY_URL", "ws://127.0.0.1:9/ws/out")
    monkeypatch.setenv("GA_FEEDBACK_BATCH", "2")
    for name in ("ck_bridge_canonical", "genome_extension"):
        sys.modules.pop(name, None)
    spec = importlib.util.spec_from_file_location("master_bridge_combined", ROOT / "master" / "src" / "bridge" / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_canonical_and_genome_routes_present(combined):
    paths = {getattr(r, "path", None) for r in combined.app.routes}
    assert {"/events", "/v1/events", "/health", "/v1/current_mood", "/v1/feedback", "/ws/hud"} <= paths
    assert {"/v1/genome", "/v1/genome/evolve"} <= paths


def test_unauthenticated_metrics_injection_route_is_gone(combined):
    with TestClient(combined.app) as client:
        assert client.post("/v1/metrics", json={"L5": 0.99}).status_code in (404, 405)


def test_single_feedback_route(combined):
    posts = [r for r in combined.app.routes if getattr(r, "path", "") == "/v1/feedback" and "POST" in r.methods]
    assert len(posts) == 1


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Authorization": GENOME_TOKEN},
                                     {"Authorization": "Basic abc"}])
def test_evolve_requires_genome_token(combined, headers):
    with TestClient(combined.app) as client:
        assert client.post("/v1/genome/evolve", json={}, headers=headers).status_code == 403


def test_evolve_closed_when_token_unset(combined, monkeypatch):
    monkeypatch.delenv("CK_GENOME_TOKEN")
    with TestClient(combined.app) as client:
        assert client.post("/v1/genome/evolve", json={}, headers={"Authorization": "Bearer "}).status_code == 403
        assert client.post("/v1/genome/evolve", json={}).status_code == 403


def test_evolve_with_token_advances_ga_and_bounds_context(combined):
    auth = {"Authorization": f"Bearer {GENOME_TOKEN}"}
    with TestClient(combined.app) as client:
        first = client.post("/v1/genome/evolve", json={}, headers=auth).json()
        assert "ga" in first and first["ga"]["steps"] == 1
        hostile = {"context": {f"k{i}": i for i in range(500)}}
        again = client.post("/v1/genome/evolve", json=hostile, headers=auth)
        assert again.status_code == 200 and again.json()["ga"]["steps"] == 2
        assert client.get("/v1/genome").json()["ga"]["steps"] == 2


def test_feedback_batches_into_ga_step_and_ignores_unknown_fields(combined):
    with TestClient(combined.app) as client:
        a = client.post("/v1/feedback", json={"success": True, "mood": "neutral", "tools": ["x"], "evil": "y" * 10000})
        assert a.status_code == 200 and a.json()["buffered"] == 1 and a.json()["evolved"] is None
        b = client.post("/v1/feedback", json={"success": False, "tools": "not-a-list"})
        assert b.json()["evolved"]["steps"] == 1 and b.json()["buffered"] == 0
    assert all("evil" not in e for e in combined.genome.feedback_buffer)


def test_feedback_buffer_is_bounded(combined, monkeypatch):
    monkeypatch.setenv("GA_FEEDBACK_BATCH", "500")
    with TestClient(combined.app) as client:
        for _ in range(520):
            client.post("/v1/feedback", json={"success": True})
    assert len(combined.genome.feedback_buffer) <= 500


def test_events_intake_still_requires_its_own_token(combined):
    with TestClient(combined.app) as client:
        r = client.post("/v1/events", json={"id": "e1", "source": "avrone", "kind": "x"})
        assert r.status_code in (401, 403)
        assert client.get("/v1/events").status_code in (401, 403)


def test_sync_state_overlays_genome_without_losing_canonical_mood(combined):
    with TestClient(combined.app):
        asyncio.run(combined._module.sync_state({"Core": 0.5, "L2": 0.01, "L5": 0.95}))
        state = combined._module.current_state
        assert state.mood == "divergent"
        assert "Creative/Divergent" in state.traits
        assert state.metrics.get("_genome_id")
