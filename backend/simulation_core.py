"""
CycleKernel Simulation Core with ChatMemoryBridge Integration
Combines the simulation engine with memory-based chat interactions.
NS fitness is fused into live mood and gates colony promotion.

Trust model
-----------
* Public (no credential): /health, /metrics, /colony, redacted /state. Seed colonists only;
  no per-user civilization state, no audit trail.
* Operator (Authorization: Bearer $CK_SIM_OPERATOR_TOKEN): simulation control, the chat
  memory bridge, full /state and the replay journal. When the token is not configured
  these routes are disabled (503) rather than open.

Determinism
-----------
Every random draw derives from SIM_SEED plus the universe, cycle and civilization it
belongs to, so a recorded operation journal replays to an identical state digest.
"""

import copy
import hashlib
import hmac
import logging
import os
import secrets
import threading
import time
from datetime import datetime
from functools import wraps

import numpy as np
from flask import Flask, Response, jsonify, request
from flask_cors import CORS
from flask_socketio import SocketIO, emit
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

from descent_engine import DescentEngine, entropy_with_stress
from ns_fusion import colony_genome, fuse_mood, genome_id, ns_fitness, promote_decision

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

MODEL_VERSION = "3"  # 3: Great Scale descent stress feeds neural entropy


def _env_int(name, default, low, high):
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, value))


MAX_CYCLES = _env_int("SIM_MAX_CYCLES", 500, 1, 100_000)
MAX_WORK = _env_int("SIM_MAX_WORK", 200_000, 1_000, 50_000_000)  # cycles x civilizations per call
MAX_CIVILIZATIONS = _env_int("SIM_MAX_CIVILIZATIONS", 5_000, 3, 1_000_000)
MAX_USER_ID_LEN = 128
MAX_TEXT_LEN = 20_000
MAX_JOURNAL = _env_int("SIM_JOURNAL_MAX", 10_000, 100, 1_000_000)
MAX_AUDIT = 2_000
MAX_PROMOTE_LOG = 1_000
TICK_SECONDS = _env_int("SIM_TICK_SECONDS", 5, 1, 3600)
OPERATOR_TOKEN = os.environ.get("CK_SIM_OPERATOR_TOKEN", "")

simulation_cycles = Counter("simulation_cycles_total", "Total simulation cycles executed")
active_civilizations = Gauge("active_civilizations", "Number of active civilizations")
total_attention = Gauge("total_attention", "Total attention across all civilizations")
total_compute = Gauge("total_compute", "Total compute resources")
chat_interactions = Counter("chat_interactions_total", "Total chat interactions processed")
simulation_duration = Histogram("simulation_cycle_duration_seconds", "Time taken for simulation cycles")
promoted_colonists = Gauge("promoted_colonists", "Civilizations promoted by fused NS mood")
great_scale_descent_ticks = Counter("great_scale_descent_ticks_total", "Great Scale descent ticks executed")
great_scale_descent_residual = Gauge("great_scale_descent_stress_residual", "Current Great Scale stress residual", ["universe_id"])
great_scale_descent_x = Gauge("great_scale_descent_x", "Current Great Scale descent coordinate", ["universe_id"])
rejected_requests = Counter("simulation_rejected_requests_total", "Requests refused by auth or bounds", ["reason"])

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024

# Same-origin by default (the dashboard reaches this service through its own proxy).
# Cross-origin access is opt-in: SIM_CORS_ORIGINS="https://a.example,https://b.example".
_origins = [o.strip() for o in os.environ.get("SIM_CORS_ORIGINS", "").split(",") if o.strip()]
if _origins:
    CORS(app, origins=_origins)
socketio = SocketIO(app, cors_allowed_origins=_origins or None)


class SimulationError(Exception):
    """A request the kernel refuses; carries the HTTP status to report."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _rng(seed, *parts):
    """Deterministic generator for (seed, parts...); independent of call interleaving."""
    digest = hashlib.sha256("|".join(str(p) for p in (seed,) + parts).encode()).digest()
    return np.random.default_rng(int.from_bytes(digest[:8], "big"))


def principal_key(user_id):
    """Collision-resistant pseudonym for a caller-supplied user id (96 bits, never truncated raw)."""
    return hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:24]


def civ_template(civ_id, seed):
    faction = str(_rng(seed, "faction", civ_id).choice(["Truth", "Deception", "Neutral"]))
    civ = {
        "id": civ_id,
        "faction": faction,
        "resources": {"attention": 50, "compute": 20, "memory_nodes": 1},
        "belief": {"truth": 0.5, "deception": 0.5},
        "state": "active",
        "promoted": False,
        "ns_fitness": 0.0,
        "mood_dot": 0.5,
        "mood": "neutral",
        "created_at": datetime.now().isoformat(),
    }
    civ["genome_id"] = genome_id(f"{civ_id}:{faction}")
    return civ


def _is_private(civ_id):
    return civ_id.startswith("user_")


class Universe:
    def __init__(self, universe_id, seed):
        self.id = universe_id
        self.seed = seed
        self.civilizations = {}
        self.factions = {"Truth": 0, "Deception": 0, "Neutral": 0}
        self.myths = {}
        self.cycle_count = 0
        self.promote_log = []
        # One deterministic Great Scale tick per cycle; its stress residual raises neural entropy.
        self.descent_engine = DescentEngine(start=1.0, k=0.5)

    def add_civilization(self, civ_id):
        if civ_id in self.civilizations:
            return self.civilizations[civ_id]
        if len(self.civilizations) >= MAX_CIVILIZATIONS:
            raise SimulationError("civilization capacity reached", 429)
        civ = civ_template(civ_id, self.seed)
        self.civilizations[civ_id] = civ
        self.factions[civ["faction"]] += 1
        logger.info("Added civilization %s to universe %s", civ_id, self.id)
        return civ

    def colony_snapshot(self, include_private=True):
        civs = list(self.civilizations.values())
        promoted = [c for c in civs if c.get("promoted")]
        active = [c for c in civs if c.get("state") in ("active", "promoted")]
        dormant = [c for c in civs if c.get("state") not in ("active", "promoted")]
        held = [c for c in civs if not c.get("promoted") and c.get("state") == "active"]
        genome = colony_genome([c["genome_id"] for c in promoted] or [c["genome_id"] for c in civs])
        mood_dot = sum(c.get("mood_dot", 0.5) for c in civs) / max(len(civs), 1)
        members = civs if include_private else [c for c in civs if not _is_private(c["id"])]
        return {
            "active": len(active),
            "promoted": len(promoted),
            "held": len(held),
            "dormant": len(dormant),
            "genome_id": genome,
            "mood_dot": round(mood_dot, 4),
            "members": [
                {
                    "id": c["id"],
                    "genome_id": c.get("genome_id"),
                    "state": c.get("state"),
                    "promoted": c.get("promoted", False),
                    "ns_fitness": c.get("ns_fitness", 0.0),
                    "mood_dot": c.get("mood_dot", 0.5),
                    "mood": c.get("mood", "neutral"),
                }
                for c in members
            ],
        }

    def simulate_cycle(self):
        self.cycle_count += 1
        descent = self.descent_engine.tick()
        residual = descent["residual"]
        great_scale_descent_ticks.inc()
        great_scale_descent_residual.labels(universe_id=self.id).set(residual)
        great_scale_descent_x.labels(universe_id=self.id).set(descent["x"])
        live = [c for c in self.civilizations.values() if c["state"] in ("active", "promoted")]
        drifts = _rng(self.seed, "cycle", self.id, self.cycle_count).uniform(-0.01, 0.01, size=len(live))
        for civ, drift in zip(live, drifts):
            civ["resources"]["attention"] = max(0, civ["resources"]["attention"] - 1)
            if civ["resources"]["compute"] >= 10:
                civ["resources"]["compute"] -= 10
                civ["resources"]["memory_nodes"] += 1
            civ["belief"]["truth"] = float(np.clip(civ["belief"]["truth"] + float(drift), 0, 1))
            civ["belief"]["deception"] = 1 - civ["belief"]["truth"]
            mood = "neutral"
            if civ["resources"]["attention"] < 12:
                mood = "survival"
            elif civ["belief"]["truth"] > 0.62:
                mood = "convergent"
            entropy = entropy_with_stress(0.15 + (0.5 if mood == "survival" else 0.0), residual)
            civ["stress_residual"] = round(residual, 8)
            civ["stress_residual_normalized"] = round(residual / 7.0, 8)
            civ["neural_entropy_used"] = round(entropy, 8)
            fit = ns_fitness(
                belief=civ["belief"],
                resources=civ["resources"],
                core=civ["belief"]["truth"],
                entropy=entropy,
                coupling=0.08 if mood == "convergent" else 0.02,
            )
            fused = fuse_mood(fit, mood)
            decision = promote_decision(fused, already_promoted=bool(civ.get("promoted")))
            civ["ns_fitness"] = round(fit, 4)
            civ["mood_dot"] = round(fused, 4)
            civ["mood"] = mood
            if decision["action"] == "promote":
                civ["promoted"] = True
                civ["state"] = "promoted"
                self._log_promotion(civ["id"], "promote", decision["fused"])
            elif decision["action"] == "demote":
                civ["promoted"] = False
                civ["state"] = "active"
                self._log_promotion(civ["id"], "demote", decision["fused"])
        logger.debug("Completed cycle %s for universe %s", self.cycle_count, self.id)

    def descent_snapshot(self, running=False):
        return self.descent_engine.snapshot(running=running)

    def _log_promotion(self, civ_id, action, fused):
        self.promote_log.append({"civ_id": civ_id, "action": action, "fused": fused, "cycle": self.cycle_count})
        if len(self.promote_log) > MAX_PROMOTE_LOG:
            del self.promote_log[: len(self.promote_log) - MAX_PROMOTE_LOG]


class CycleKernel:
    def __init__(self, seed):
        self.seed = int(seed)
        self.universes = {}
        self.audit_logs = []
        self.journal = []
        self.journal_truncated = False
        self.running = False
        self.lock = threading.RLock()

    def record(self, op, **fields):
        """Append to the replay journal. Callers hold the lock."""
        if len(self.journal) >= MAX_JOURNAL:
            self.journal_truncated = True
            return
        self.journal.append({"seq": len(self.journal), "op": op, **fields})

    def create_universe(self, universe_id):
        with self.lock:
            if universe_id not in self.universes:
                self.universes[universe_id] = Universe(universe_id, self.seed)
                logger.info("Created universe %s", universe_id)
            return self.universes[universe_id]

    def total_civilizations(self):
        return sum(len(u.civilizations) for u in self.universes.values())

    def run_simulation(self, cycles=1):
        if isinstance(cycles, bool) or not isinstance(cycles, int) or not 1 <= cycles <= MAX_CYCLES:
            raise SimulationError(f"cycles must be an integer between 1 and {MAX_CYCLES}", 400)
        with self.lock:
            work = cycles * max(self.total_civilizations(), 1)
            if work > MAX_WORK:
                raise SimulationError(f"request exceeds the work budget of {MAX_WORK} civilization-cycles", 413)
            start = time.time()
            for _ in range(cycles):
                for universe in self.universes.values():
                    universe.simulate_cycle()
                simulation_cycles.inc()
            self.record("simulate", cycles=cycles)
            duration = time.time() - start
            simulation_duration.observe(duration)
            civs = [c for u in self.universes.values() for c in u.civilizations.values()]
            active_civilizations.set(len(civs))
            total_attention.set(sum(c["resources"]["attention"] for c in civs))
            total_compute.set(sum(c["resources"]["compute"] for c in civs))
            promoted_colonists.set(sum(1 for c in civs if c.get("promoted")))
        logger.info("Ran %s simulation cycles in %.3fs", cycles, duration)

    def colony(self, include_private=False):
        with self.lock:
            snapshots = {uid: u.colony_snapshot(include_private) for uid, u in self.universes.items()}
        primary = snapshots.get("U1") or next(iter(snapshots.values()), {})
        return {"universes": snapshots, **{k: primary.get(k) for k in ("active", "promoted", "held", "dormant", "genome_id", "mood_dot")}}

    def get_state(self, operator=False):
        with self.lock:
            universes = {}
            for uid, u in self.universes.items():
                civs = u.civilizations if operator else {k: v for k, v in u.civilizations.items() if not _is_private(k)}
                universes[uid] = {
                    "id": u.id,
                    "civilizations": copy.deepcopy(civs),
                    "factions": dict(u.factions),
                    "cycle_count": u.cycle_count,
                    "colony": u.colony_snapshot(include_private=operator),
                    "descent": u.descent_snapshot(running=self.running),
                }
            return {
                "universes": universes,
                "total_civilizations": self.total_civilizations(),
                "colony": self.colony(include_private=operator),
                "audit_logs": list(self.audit_logs[-100:]) if operator else [],
                "model_version": MODEL_VERSION,
            }

    def state_digest(self):
        """Stable hash of every simulation-relevant field (timestamps excluded)."""
        with self.lock:
            def r(value):
                return round(float(value), 6)

            payload = {
                "model": MODEL_VERSION,
                "universes": {
                    uid: {
                        "cycle": u.cycle_count,
                        "descent": {"t": u.descent_engine.t, "x": r(u.descent_engine.x)},
                        "civs": {
                            cid: {
                                "faction": c["faction"],
                                "state": c["state"],
                                "promoted": c["promoted"],
                                "resources": c["resources"],
                                "belief": {k: r(v) for k, v in c["belief"].items()},
                                "ns_fitness": r(c["ns_fitness"]),
                                "mood_dot": r(c["mood_dot"]),
                                "mood": c["mood"],
                            }
                            for cid, c in u.civilizations.items()
                        },
                    }
                    for uid, u in sorted(self.universes.items())
                },
            }
        encoded = repr(sorted_json(payload)).encode()
        return hashlib.sha256(encoded).hexdigest()

    def replay_report(self):
        with self.lock:
            return {
                "model_version": MODEL_VERSION,
                "seed": self.seed,
                "journal": list(self.journal),
                "journal_truncated": self.journal_truncated,
                "digest": self.state_digest(),
            }


def sorted_json(value):
    if isinstance(value, dict):
        return {k: sorted_json(value[k]) for k in sorted(value)}
    if isinstance(value, list):
        return [sorted_json(v) for v in value]
    return value


class ChatMemoryBridge:
    def __init__(self, kernel):
        self.kernel = kernel

    @staticmethod
    def civ_id_for(key):
        return f"user_{key}"

    def apply_interaction(self, key, message_length):
        """Mutate one user's civilization. The only path that does so, shared by live use and replay."""
        kernel = self.kernel
        with kernel.lock:
            u1 = kernel.create_universe("U1")
            civ_id = self.civ_id_for(key)
            civ = u1.add_civilization(civ_id)
            civ["resources"]["attention"] = min(150, civ["resources"]["attention"] + 10)
            civ["resources"]["compute"] += 5
            civ["belief"]["truth"] = float(np.clip(civ["belief"]["truth"] + message_length / 1000, 0, 1))
            civ["belief"]["deception"] = 1 - civ["belief"]["truth"]
            kernel.record("interact", principal=key, message_length=message_length)
            kernel.audit_logs.append({
                "type": "chat_interaction",
                "principal": key,
                "timestamp": datetime.now().isoformat(),
                "impact": {"civ_id": civ_id, "attention_delta": 10, "compute_delta": 5, "genome_id": civ.get("genome_id")},
            })
            if len(kernel.audit_logs) > MAX_AUDIT:
                del kernel.audit_logs[: len(kernel.audit_logs) - MAX_AUDIT]
            genome = civ.get("genome_id")
        chat_interactions.inc()
        return civ_id, genome

    def process_interaction(self, user_id, message, response=""):
        key = principal_key(user_id)
        civ_id, genome = self.apply_interaction(key, min(len(message), MAX_TEXT_LEN))
        # Emit outside the lock and without per-user state: the broadcast reaches every client.
        socketio.emit("event", {"message": f"Memory updated for a colonist (genome {genome})"})
        logger.info("Processed interaction for principal %s", key)
        return civ_id

    def get_context_from_memory(self, user_id):
        key = principal_key(user_id)
        civ_id = self.civ_id_for(key)
        with self.kernel.lock:
            u1 = self.kernel.universes.get("U1")
            if not u1:
                return {"status": "no_universe", "message": "Universe not initialized."}
            civ = u1.civilizations.get(civ_id)
            if not civ:
                return {"status": "new_user", "message": "New user, no prior memory."}
            related_myths = [m for m in u1.myths.values() if m.get("faction") == civ["faction"]]
            return {
                "status": "success",
                "user_state": copy.deepcopy(civ),
                "crystallized_memories": related_myths,
                "universe_vibe": {
                    "total_civs": len(u1.civilizations),
                    "active_factions": dict(u1.factions),
                    "cycle_count": u1.cycle_count,
                    "colony": u1.colony_snapshot(include_private=False),
                },
            }


def new_runtime(seed=None):
    """Build an isolated kernel + bridge. Tests and replay use this; the server uses one instance."""
    seed = secrets.randbits(63) if seed is None else int(seed)
    kernel = CycleKernel(seed)
    u1 = kernel.create_universe("U1")
    for i in range(3):
        u1.add_civilization(f"civ_{i}")
    return kernel, ChatMemoryBridge(kernel)


def replay(report):
    """Re-run a recorded journal on a fresh kernel and return its state digest."""
    kernel, bridge = new_runtime(report["seed"])
    for entry in report["journal"]:
        if entry["op"] == "simulate":
            kernel.run_simulation(entry["cycles"])
        elif entry["op"] == "interact":
            bridge.apply_interaction(entry["principal"], entry["message_length"])
        else:
            raise ValueError(f"unknown journal op {entry['op']!r}")
    return kernel.state_digest()


_seed_env = os.environ.get("SIM_SEED", "")
kernel, bridge = new_runtime(int(_seed_env) if _seed_env.lstrip("-").isdigit() else None)
logger.info("Simulation seed=%s model_version=%s (set SIM_SEED to reproduce)", kernel.seed, MODEL_VERSION)


# --------------------------------------------------------------------------- auth

def _bearer_token(header):
    if not header or not header.startswith("Bearer "):
        return ""
    return header[7:].strip()


def _token_valid(candidate):
    if not OPERATOR_TOKEN or not candidate:
        return False
    # Compare fixed-length digests so neither length nor content leaks through timing.
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(), hashlib.sha256(OPERATOR_TOKEN.encode()).digest()
    )


def require_operator(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not OPERATOR_TOKEN:
            rejected_requests.labels("operator_disabled").inc()
            return jsonify({"error": "operator access is not configured"}), 503
        if not _token_valid(_bearer_token(request.headers.get("Authorization", ""))):
            rejected_requests.labels("unauthorized").inc()
            return jsonify({"error": "operator token required"}), 401, {"WWW-Authenticate": "Bearer"}
        return view(*args, **kwargs)

    return wrapper


@app.errorhandler(SimulationError)
def _simulation_error(exc):
    rejected_requests.labels(f"http_{exc.status}").inc()
    return jsonify({"error": str(exc)}), exc.status


@app.errorhandler(413)
def _too_large(_exc):
    rejected_requests.labels("body_too_large").inc()
    return jsonify({"error": "request body too large"}), 413


# --------------------------------------------------------------------------- routes

@app.route("/health", methods=["GET"])
def health():
    colony = kernel.colony()
    return jsonify({
        "status": "healthy",
        "timestamp": datetime.now().isoformat(),
        "genome_id": colony.get("genome_id"),
        "promoted": colony.get("promoted", 0),
    })


@app.route("/metrics", methods=["GET"])
def metrics():
    return Response(generate_latest(), content_type=CONTENT_TYPE_LATEST)


@app.route("/state", methods=["GET"])
def get_state():
    operator = _token_valid(_bearer_token(request.headers.get("Authorization", "")))
    return jsonify(kernel.get_state(operator=operator))


@app.route("/colony", methods=["GET"])
def colony():
    return jsonify(kernel.colony())


@app.route("/simulate/<int:cycles>", methods=["POST"])
@require_operator
def simulate(cycles):
    kernel.run_simulation(cycles)
    return jsonify({"status": "success", "cycles": cycles, "colony": kernel.colony()})


def _scale_access_valid(candidate):
    """Operator token, or the separate read-only SCALE_API_TOKEN."""
    if _token_valid(candidate):
        return True
    scale_token = os.environ.get("SCALE_API_TOKEN", "")
    if not scale_token or not candidate:
        return False
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(), hashlib.sha256(scale_token.encode()).digest()
    )


@app.route("/api/v1/scale/state", methods=["GET"])
def get_scale_state():
    """Read-only Great Scale snapshot. Fails closed (503) unless a token is configured."""
    if not OPERATOR_TOKEN and not os.environ.get("SCALE_API_TOKEN", ""):
        rejected_requests.labels("scale_disabled").inc()
        return jsonify({"status": "unavailable", "error": "no token is configured for this endpoint"}), 503
    if not _scale_access_valid(_bearer_token(request.headers.get("Authorization", ""))):
        rejected_requests.labels("unauthorized").inc()
        return jsonify({"status": "unauthorized"}), 401, {"WWW-Authenticate": "Bearer"}
    with kernel.lock:
        universe = kernel.universes.get("U1") or next(iter(kernel.universes.values()), None)
        if universe is None:
            return jsonify({"status": "unavailable", "error": "no universe exists"}), 503
        snapshot = universe.descent_snapshot(running=kernel.running)
        return jsonify({
            **snapshot,
            "universe_id": universe.id,
            "cycle_count": universe.cycle_count,
            "stress_residual_normalized": snapshot["residualNormalized"],
        })


@app.route("/replay", methods=["GET"])
@require_operator
def replay_journal():
    return jsonify(kernel.replay_report())


def _text_field(data, name, required):
    value = data.get(name, "" if not required else None)
    if not isinstance(value, str):
        raise SimulationError(f"{name} must be a string", 400)
    if required and not value:
        raise SimulationError(f"{name} must not be empty", 400)
    if len(value) > (MAX_USER_ID_LEN if name == "user_id" else MAX_TEXT_LEN):
        raise SimulationError(f"{name} is too long", 413)
    if name == "user_id" and any(ord(ch) < 32 for ch in value):
        raise SimulationError("user_id contains control characters", 400)
    return value


@app.route("/chat/interact", methods=["POST"])
@require_operator
def chat_interact():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise SimulationError("JSON object body required", 400)
    user_id = _text_field(data, "user_id", required=True)
    message = _text_field(data, "message", required=False)
    response = _text_field(data, "response", required=False)
    civ_id = bridge.process_interaction(user_id, message, response)
    return jsonify({"status": "success", "civ_id": civ_id, "context": bridge.get_context_from_memory(user_id)})


@app.route("/chat/context/<user_id>", methods=["GET"])
@require_operator
def get_context(user_id):
    if not user_id or len(user_id) > MAX_USER_ID_LEN:
        raise SimulationError("invalid user_id", 400)
    return jsonify(bridge.get_context_from_memory(user_id))


# --------------------------------------------------------------------------- realtime

def background_simulation():
    while kernel.running:
        try:
            kernel.run_simulation(1)
        except SimulationError as exc:
            logger.warning("Background cycle skipped: %s", exc)
        except Exception:  # keep the loop alive; a single bad cycle must not stop the colony
            logger.exception("Background cycle failed")
        socketio.sleep(TICK_SECONDS)


def _payload_token(data):
    return data.get("token", "") if isinstance(data, dict) and isinstance(data.get("token"), str) else ""


@socketio.on("connect")
def handle_connect():
    logger.info("Client connected")
    emit("status", {"message": "Connected to CycleKernel"})


@socketio.on("start_simulation")
def handle_start_simulation(data=None):
    if not _token_valid(_payload_token(data)):
        rejected_requests.labels("unauthorized").inc()
        emit("status", {"message": "Operator token required to control the simulation"})
        return
    with kernel.lock:
        start = not kernel.running
        kernel.running = True
    if start:
        socketio.start_background_task(background_simulation)
        logger.info("Started background simulation")
    emit("status", {"message": "Simulation started"})


@socketio.on("stop_simulation")
def handle_stop_simulation(data=None):
    if not _token_valid(_payload_token(data)):
        rejected_requests.labels("unauthorized").inc()
        emit("status", {"message": "Operator token required to control the simulation"})
        return
    with kernel.lock:
        kernel.running = False
    logger.info("Stopped background simulation")
    emit("status", {"message": "Simulation stopped"})


if __name__ == "__main__":
    logger.info("Starting CycleKernel Simulation Server (operator control %s)", "enabled" if OPERATOR_TOKEN else "DISABLED")
    # Keep the Werkzeug debugger off: bound to 0.0.0.0 it is remote code execution.
    socketio.run(app, host="0.0.0.0", port=5000, debug=False)
