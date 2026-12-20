"""Security-boundary, isolation, bounds and determinism tests for backend/simulation_core.py."""
import importlib
import os
import sys
import threading
from pathlib import Path

import pytest

BACKEND = str(Path(__file__).resolve().parents[1] / "backend")
TOKEN = "unit-test-operator-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def load(monkeypatch, token=TOKEN, **env):
    monkeypatch.syspath_prepend(BACKEND)
    monkeypatch.setenv("SIM_SEED", "1234")
    if token:
        monkeypatch.setenv("CK_SIM_OPERATOR_TOKEN", token)
    else:
        monkeypatch.delenv("CK_SIM_OPERATOR_TOKEN", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, str(value))
    sys.modules.pop("simulation_core", None)
    # prometheus collectors register globally; start from a clean registry per import
    from prometheus_client import REGISTRY

    for collector in list(REGISTRY._collector_to_names):
        try:
            REGISTRY.unregister(collector)
        except KeyError:
            pass
    return importlib.import_module("simulation_core")


@pytest.fixture
def sim(monkeypatch):
    return load(monkeypatch)


@pytest.fixture
def client(sim):
    return sim.app.test_client()


# ----------------------------------------------------------------------------- auth

@pytest.mark.parametrize("path,method", [
    ("/simulate/1", "post"), ("/replay", "get"), ("/chat/context/alice", "get"),
])
def test_operator_routes_reject_missing_wrong_and_malformed_auth(client, path, method):
    call = getattr(client, method)
    assert call(path).status_code == 401
    assert call(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert call(path, headers={"Authorization": TOKEN}).status_code == 401  # no scheme
    assert call(path, headers={"Authorization": "Bearer "}).status_code == 401
    assert call(path, headers={"Authorization": f"bearer {TOKEN}"}).status_code == 401


def test_chat_interact_requires_operator(client):
    assert client.post("/chat/interact", json={"user_id": "a", "message": "x"}).status_code == 401


def test_operator_routes_disabled_when_token_unset(monkeypatch):
    sim = load(monkeypatch, token="")
    c = sim.app.test_client()
    assert c.post("/simulate/1").status_code == 503
    assert c.post("/simulate/1", headers={"Authorization": "Bearer "}).status_code == 503
    assert c.post("/chat/interact", json={"user_id": "a"}).status_code == 503


def test_public_routes_stay_public(client):
    for path in ("/health", "/metrics", "/colony", "/state"):
        assert client.get(path).status_code == 200


# ----------------------------------------------------------------------------- isolation

def interact(client, user, message="hello"):
    r = client.post("/chat/interact", json={"user_id": user, "message": message}, headers=AUTH)
    assert r.status_code == 200, r.get_json()
    return r.get_json()


def test_user_ids_sharing_a_prefix_do_not_collide(client):
    a = interact(client, "alice-0001-x")["civ_id"]
    b = interact(client, "alice-0001-y")["civ_id"]
    assert a != b


def test_users_cannot_see_each_others_state(client):
    interact(client, "alice", "m" * 500)
    other = client.get("/chat/context/bob", headers=AUTH).get_json()
    assert other["status"] == "new_user"
    assert "user_state" not in other


def test_public_state_hides_private_civilizations_and_audit(client):
    interact(client, "alice")
    for body in (client.get("/state").get_json(), client.get("/colony").get_json()):
        text = str(body)
        assert "user_" not in text
        assert "alice" not in text
    assert client.get("/state").get_json()["audit_logs"] == []


def test_operator_state_includes_private_but_not_raw_user_ids(client):
    interact(client, "alice@example.com")
    body = client.get("/state", headers=AUTH).get_json()
    assert any(k.startswith("user_") for k in body["universes"]["U1"]["civilizations"])
    assert "alice@example.com" not in str(body)
    assert body["audit_logs"]


def test_context_universe_vibe_is_redacted(client):
    interact(client, "alice")
    ctx = client.get("/chat/context/alice", headers=AUTH).get_json()
    members = ctx["universe_vibe"]["colony"]["members"]
    assert all(not m["id"].startswith("user_") for m in members)


# ----------------------------------------------------------------------------- validation / bounds

@pytest.mark.parametrize("body", [None, [], "x", 3, {"user_id": ""}, {"user_id": 5},
                                  {"user_id": "a", "message": 5}, {"user_id": "a\nb"},
                                  {"user_id": "a", "response": ["x"]}])
def test_chat_interact_rejects_bad_bodies(client, body):
    r = client.post("/chat/interact", json=body, headers=AUTH)
    assert r.status_code == 400


def test_chat_interact_rejects_non_json_and_oversize(client):
    assert client.post("/chat/interact", data="not json", headers=AUTH).status_code == 400
    assert client.post("/chat/interact", json={"user_id": "a" * 129}, headers=AUTH).status_code == 413
    assert client.post("/chat/interact", json={"user_id": "a", "message": "x" * 20_001}, headers=AUTH).status_code == 413
    assert client.post("/chat/interact", data="x" * (70 * 1024), content_type="application/json",
                       headers=AUTH).status_code == 413


@pytest.mark.parametrize("cycles", [0, 501])
def test_simulate_bounds(client, cycles):
    assert client.post(f"/simulate/{cycles}", headers=AUTH).status_code == 400


def test_simulate_negative_and_nonint_do_not_route(client):
    assert client.post("/simulate/-1", headers=AUTH).status_code == 404
    assert client.post("/simulate/abc", headers=AUTH).status_code == 404


def test_simulate_work_budget(monkeypatch):
    sim = load(monkeypatch, SIM_MAX_WORK=1000, SIM_MAX_CYCLES=500)
    c = sim.app.test_client()
    assert c.post("/simulate/100", headers=AUTH).status_code == 200  # 100 * 3 civs
    assert c.post("/simulate/500", headers=AUTH).status_code == 413  # 500 * 3 > 1000


def test_civilization_capacity(monkeypatch):
    sim = load(monkeypatch, SIM_MAX_CIVILIZATIONS=5)
    c = sim.app.test_client()
    assert c.post("/chat/interact", json={"user_id": "u1"}, headers=AUTH).status_code == 200
    assert c.post("/chat/interact", json={"user_id": "u2"}, headers=AUTH).status_code == 200
    assert c.post("/chat/interact", json={"user_id": "u3"}, headers=AUTH).status_code == 429
    # existing users still work at capacity
    assert c.post("/chat/interact", json={"user_id": "u1"}, headers=AUTH).status_code == 200


def test_audit_and_journal_are_bounded(monkeypatch):
    sim = load(monkeypatch, SIM_JOURNAL_MAX=100)
    for _ in range(sim.MAX_AUDIT + 50):
        sim.bridge.apply_interaction("k", 1)
    assert len(sim.kernel.audit_logs) == sim.MAX_AUDIT
    assert len(sim.kernel.journal) == 100 and sim.kernel.journal_truncated


# ----------------------------------------------------------------------------- determinism

def test_same_seed_same_operations_same_digest(monkeypatch):
    sim = load(monkeypatch)
    ops = lambda k, b: (k.run_simulation(7), b.apply_interaction("p1", 400), k.run_simulation(30),
                        b.apply_interaction("p2", 5), k.run_simulation(3))
    k1, b1 = sim.new_runtime(99)
    k2, b2 = sim.new_runtime(99)
    ops(k1, b1), ops(k2, b2)
    assert k1.state_digest() == k2.state_digest()
    k3, b3 = sim.new_runtime(100)
    ops(k3, b3)
    assert k3.state_digest() != k1.state_digest()


def test_replay_journal_reproduces_digest(client, sim):
    interact(client, "alice", "hello" * 20)
    client.post("/simulate/25", headers=AUTH)
    interact(client, "bob")
    client.post("/simulate/10", headers=AUTH)
    report = client.get("/replay", headers=AUTH).get_json()
    assert report["journal"] and not report["journal_truncated"]
    assert sim.replay(report) == report["digest"]


def test_replay_detects_tampered_journal(client, sim):
    interact(client, "alice")
    client.post("/simulate/5", headers=AUTH)
    report = client.get("/replay", headers=AUTH).get_json()
    report["journal"][-1]["cycles"] = 6
    assert sim.replay(report) != report["digest"]


def test_digest_independent_of_wall_clock(monkeypatch):
    sim = load(monkeypatch)
    k1, _ = sim.new_runtime(5)
    k1.run_simulation(3)
    d1 = k1.state_digest()
    import time as _t

    _t.sleep(0.01)
    k2, _ = sim.new_runtime(5)
    k2.run_simulation(3)
    assert k2.state_digest() == d1


# ----------------------------------------------------------------------------- concurrency

def test_concurrent_interactions_and_simulation_keep_invariants(sim):
    errors = []

    def worker(n):
        try:
            for i in range(40):
                sim.bridge.apply_interaction(f"user-{n}", 10)
                if i % 10 == 0:
                    sim.kernel.run_simulation(2)
                sim.kernel.get_state(operator=True)
        except Exception as exc:  # pragma: no cover - failure path
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors
    u1 = sim.kernel.universes["U1"]
    assert sum(u1.factions.values()) == len(u1.civilizations)
    assert len(sim.kernel.journal) == 8 * 40 + 8 * 4
    assert sim.replay(sim.kernel.replay_report()) == sim.kernel.state_digest()


# ----------------------------------------------------------------------------- socket control

def test_socket_control_requires_token(sim):
    sio = sim.socketio.test_client(sim.app)
    sio.get_received()
    sio.emit("start_simulation")
    assert "token required" in sio.get_received()[-1]["args"][0]["message"].lower()
    assert sim.kernel.running is False
    sio.emit("start_simulation", {"token": "nope"})
    assert sim.kernel.running is False
    sio.emit("start_simulation", 42)
    assert sim.kernel.running is False
    sio.emit("start_simulation", {"token": TOKEN})
    assert sim.kernel.running is True
    sio.emit("stop_simulation", {"token": "nope"})
    assert sim.kernel.running is True
    sio.emit("stop_simulation", {"token": TOKEN})
    assert sim.kernel.running is False


def test_socket_broadcast_carries_no_user_state(sim):
    sio = sim.socketio.test_client(sim.app)
    sio.get_received()
    sim.bridge.process_interaction("secret-user", "hi")
    text = str(sio.get_received())
    assert "secret-user" not in text and "user_" not in text and "civ_state" not in text


# ----------------------------------------------------------------------------- hardening

def test_debug_mode_not_enabled():
    source = (Path(BACKEND) / "simulation_core.py").read_text()
    assert "debug=True" not in source
    assert 'cors_allowed_origins="*"' not in source


def test_no_cross_origin_by_default(client):
    r = client.get("/health", headers={"Origin": "https://evil.example"})
    assert "Access-Control-Allow-Origin" not in r.headers


# ----------------------------------------------------------------------------- Great Scale descent

def test_one_descent_tick_per_cycle_and_entropy_is_bounded(sim):
    kernel, _ = sim.new_runtime(7)
    u1 = kernel.universes["U1"]
    kernel.run_simulation(3)
    assert u1.descent_engine.t == 3 == u1.cycle_count
    civ = next(iter(u1.civilizations.values()))
    for key in ("stress_residual", "stress_residual_normalized", "neural_entropy_used"):
        assert key in civ
    assert 0.0 <= civ["neural_entropy_used"] <= 1.0


def test_descent_stress_raises_entropy_over_base(sim):
    kernel, _ = sim.new_runtime(7)
    kernel.run_simulation(1)
    civ = kernel.universes["U1"].civilizations["civ_0"]
    # first tick residual is 3.5 -> +0.35 * 0.5 on top of the 0.15 / 0.65 base
    assert civ["neural_entropy_used"] >= 0.15 + 0.35 * 0.5 - 1e-6


def test_descent_state_is_part_of_digest_and_replay(client, sim):
    interact(client, "alice")
    client.post("/simulate/12", headers=AUTH)
    report = client.get("/replay", headers=AUTH).get_json()
    assert sim.replay(report) == report["digest"]
    k1, _ = sim.new_runtime(3)
    k2, _ = sim.new_runtime(3)
    k1.run_simulation(2)
    k2.run_simulation(2)
    assert k1.state_digest() == k2.state_digest()
    k2.universes["U1"].descent_engine.x += 0.5  # corrupt only the descent coordinate
    assert k1.state_digest() != k2.state_digest()


def test_public_state_exposes_descent_snapshot(client):
    client.post("/simulate/1", headers=AUTH)
    body = client.get("/state").get_json()
    assert body["universes"]["U1"]["descent"]["schema"] == "great-scale.descent/v0.4.2"
    assert body["model_version"] == "3"


def test_scale_state_fails_closed_when_nothing_configured(monkeypatch):
    sim = load(monkeypatch, token="")
    monkeypatch.delenv("SCALE_API_TOKEN", raising=False)
    assert sim.app.test_client().get("/api/v1/scale/state").status_code == 503


def test_scale_state_auth_matrix(monkeypatch):
    sim = load(monkeypatch)
    monkeypatch.setenv("SCALE_API_TOKEN", "read-only-scale-token")
    c = sim.app.test_client()
    path = "/api/v1/scale/state"
    assert c.get(path).status_code == 401
    assert c.get(path, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get(path, headers={"Authorization": "read-only-scale-token"}).status_code == 401
    for header in ({"Authorization": "Bearer read-only-scale-token"}, AUTH):
        r = c.get(path, headers=header)
        assert r.status_code == 200
        body = r.get_json()
        assert body["schema"] == "great-scale.descent/v0.4.2"
        assert body["universe_id"] == "U1" and body["cycle_count"] == body["t"]


def test_scale_token_is_read_only(monkeypatch):
    sim = load(monkeypatch)
    monkeypatch.setenv("SCALE_API_TOKEN", "read-only-scale-token")
    c = sim.app.test_client()
    bad = {"Authorization": "Bearer read-only-scale-token"}
    assert c.post("/simulate/1", headers=bad).status_code == 401
    assert c.post("/chat/interact", json={"user_id": "a"}, headers=bad).status_code == 401
    assert c.get("/replay", headers=bad).status_code == 401
    state = c.get("/state", headers=bad).get_json()
    assert state["audit_logs"] == []  # not treated as operator
