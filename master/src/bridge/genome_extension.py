"""Evolution (genome / GA) layer for the canonical CognitiveBridge.

The canonical bridge in ``src/bridge/main.py`` owns intake, auth, the event store, the
relay and the HUD. This module adds the master-tree capabilities on top of it:

* ``sync_state`` is wrapped so each frame also reflects the active evolved genome
  (traits, prompt override, genome annotations). The canonical fused mood is kept.
* ``POST /v1/feedback`` additionally feeds the closed-loop genetic algorithm.
* ``GET /v1/genome`` reports the active genome and pool.
* ``POST /v1/genome/evolve`` forces a GA step. It mutates shared state, so it requires
  ``Authorization: Bearer $CK_GENOME_TOKEN`` and is closed (403) when that is unset.

There is deliberately no unauthenticated ``/v1/metrics``: metrics enter through the relay
or the token-protected events endpoint only.
"""

from __future__ import annotations

import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from fastapi import Request
from fastapi.responses import JSONResponse

logger = logging.getLogger("cognitive-bridge.genome")

MAX_FEEDBACK_BUFFER = 500
MAX_TOOLS_PER_FEEDBACK = 64
MAX_CONTEXT_KEYS = 32


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _int_env(name: str, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(high, int(os.getenv(name, default))))
    except (TypeError, ValueError):
        return default


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


class GenomeLayer:
    def __init__(self, canonical: Any):
        self.canonical = canonical
        self.use_ns = os.getenv("BRIDGE_USE_NS", "1") != "0"
        self.evo: Optional[Dict[str, Any]] = None
        self.pool: Any = None
        self.ga: Any = None
        self.active: Any = None
        self.feedback_buffer: List[Dict[str, Any]] = []
        self.stats: Dict[str, Any] = {"steps": 0, "last_fitness": None, "mode": "hybrid"}

    # ------------------------------------------------------------------ evolution engine
    def _load(self) -> Optional[Dict[str, Any]]:
        try:
            from evolution.genetic import GeneticAlgorithm, map_metrics_with_genome
            from evolution.genome import GenePool, TraitGenome
            from evolution.neurosymbolic import NeuroSymbolicReasoner
            from evolution.ns_fitness import hybrid_fitness

            return {
                "TraitGenome": TraitGenome,
                "GenePool": GenePool,
                "GeneticAlgorithm": GeneticAlgorithm,
                "map_metrics_with_genome": map_metrics_with_genome,
                "hybrid_fitness": hybrid_fitness,
                "NeuroSymbolicReasoner": NeuroSymbolicReasoner,
            }
        except Exception as exc:  # optional package: bridge must still serve without it
            logger.warning("evolution package unavailable: %s", exc)
            return None

    def ensure(self) -> Optional[Dict[str, Any]]:
        if self.evo is None:
            self.evo = self._load()
        if self.evo and self.pool is None:
            self.pool = self.evo["GenePool"](size=12)
            self.ga = self.evo["GeneticAlgorithm"](self.pool, fitness_fn=self.evo["hybrid_fitness"])
            self.active = self.pool.best()
            logger.info("evolution pool online genome=%s", self.active.id)
        return self.evo

    def _record_step(self, summary: Any) -> Dict[str, Any]:
        self.active = self.pool.best()
        self.stats = {
            "steps": self.stats.get("steps", 0) + 1,
            "last_fitness": self.active.fitness,
            "last_summary": summary,
            "mode": "hybrid",
            "genome_id": self.active.id,
        }
        return self.stats

    # ------------------------------------------------------------------ state sync
    def wrap_sync_state(self):
        canonical = self.canonical
        original = canonical.sync_state

        async def sync_state(metrics: Dict, goal: str = ""):
            await original(metrics)  # canonical mapping, fusion and HUD push
            evo = self.ensure()
            if not (evo and self.use_ns and self.active):
                return
            try:
                genome = self.active
                weights = {
                    "divergent_weight": genome.get("divergent_weight", 1.0),
                    "convergent_weight": genome.get("convergent_weight", 1.0),
                    "survival_weight": genome.get("survival_weight", 1.0),
                }
                explore = genome.get("exploration_bias", 0.5)
                threshold = max(0.35, min(0.75, 0.55 - (explore - 0.5) * 0.15))
                decision = evo["NeuroSymbolicReasoner"](genome_weights=weights, trait_threshold=threshold).reason(
                    metrics, goal
                )
                state = canonical.current_state
                state.traits = list(dict.fromkeys([*state.traits, *(decision.traits or [])]))
                if decision.system_prompt_override and decision.system_prompt_override not in state.system_prompt_override:
                    state.system_prompt_override = (
                        f"{state.system_prompt_override}\n{decision.system_prompt_override}".strip()
                    )
                state.metrics = {
                    **state.metrics,
                    "_genome_id": genome.id,
                    "_genome_generation": genome.generation,
                    "_ns_tool": decision.tool,
                    "_ns_rules": decision.applied_rules,
                }
            except Exception as exc:
                logger.warning("genome overlay skipped: %s", exc)

        canonical.sync_state = sync_state

    # ------------------------------------------------------------------ feedback + GA
    def ingest_feedback(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        entry = {k: v for k, v in payload.items() if k in ("success", "mood", "tools", "kind")}
        tools = entry.get("tools")
        entry["tools"] = [str(t)[:64] for t in tools[:MAX_TOOLS_PER_FEEDBACK]] if isinstance(tools, list) else []
        entry["ts"] = _now()
        self.feedback_buffer.append(entry)
        if len(self.feedback_buffer) > MAX_FEEDBACK_BUFFER:
            del self.feedback_buffer[: len(self.feedback_buffer) - MAX_FEEDBACK_BUFFER]
        logger.info("Feedback received (%d buffered) keys=%s", len(self.feedback_buffer), sorted(payload)[:12])

        evolved = None
        batch_size = _int_env("GA_FEEDBACK_BATCH", 5, 1, MAX_FEEDBACK_BUFFER)
        if self.ensure() and self.ga and len(self.feedback_buffer) >= batch_size:
            batch, self.feedback_buffer = list(self.feedback_buffer), []
            n = max(1, len(batch))
            successes = sum(1 for f in batch if f.get("success") is True)
            context = {
                "success_rate": successes / n,
                "tool_efficiency": successes / n,
                "mood_alignment": float(sum(1 for f in batch if f.get("mood")) / n),
                "novelty": 0.4,
                "risk_events": sum(1 for f in batch if f.get("success") is False),
                "ns_weight": _float_env("GA_NS_WEIGHT", 0.55),
            }
            try:
                evolved = self._record_step(self.ga.step(context))
                logger.info("GA step complete fitness=%.4f genome=%s", self.active.fitness, self.active.id)
            except Exception as exc:
                logger.warning("GA step failed: %s", exc)
        return {
            "status": "ingested",
            "buffered": len(self.feedback_buffer),
            "evolved": evolved,
            "timestamp": _now(),
        }

    def force_evolve(self, payload: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        if not (self.ensure() and self.ga):
            return {"error": "evolution_unavailable"}
        context = (payload or {}).get("context")
        if not isinstance(context, dict) or len(context) > MAX_CONTEXT_KEYS:
            context = {"success_rate": 0.6, "ns_weight": 0.55, "mood_alignment": 0.6}
        context = {str(k)[:64]: v for k, v in context.items() if isinstance(v, (int, float, bool, str))}
        stats = self._record_step(self.ga.step(context))
        return {"ga": stats, "active": self.active.to_dict()}


def _token_ok(request: Request) -> bool:
    expected = os.getenv("CK_GENOME_TOKEN", "")
    header = request.headers.get("authorization", "")
    if not expected or not header.startswith("Bearer "):
        return False
    return hmac.compare_digest(header[7:].strip().encode(), expected.encode())


def install(canonical: Any) -> GenomeLayer:
    """Attach the genome layer to the canonical bridge module and return it."""
    app = canonical.app
    layer = GenomeLayer(canonical)
    layer.wrap_sync_state()

    # Replace the canonical (log-only) feedback route with the GA-aware one.
    app.router.routes[:] = [
        r for r in app.router.routes
        if not (getattr(r, "path", None) == "/v1/feedback" and "POST" in (getattr(r, "methods", None) or ()))
    ]

    @app.post("/v1/feedback")
    async def ingest_feedback(payload: Dict[str, Any]):
        return layer.ingest_feedback(payload)

    @app.get("/v1/genome")
    async def get_genome():
        if not (layer.ensure() and layer.active):
            return {"status": "evolution_unavailable"}
        return {"active": layer.active.to_dict(), "pool": layer.pool.summary(), "ga": layer.stats}

    @app.post("/v1/genome/evolve")
    async def force_evolve(request: Request, payload: Optional[Dict[str, Any]] = None):
        if not _token_ok(request):
            return JSONResponse({"error": "genome token required"}, status_code=403)
        return layer.force_evolve(payload)

    return layer
