"""Master-tree entrypoint: the canonical bridge plus the evolution (genome / GA) layer.

The canonical app lives in ``src/bridge/main.py`` (relay intake, authenticated
``/events`` and ``/v1/events``, ``/v1/current_mood``, ``/ws/hud``). This file loads it
unchanged and installs ``genome_extension`` on top, adding ``/v1/genome``,
``/v1/genome/evolve`` and a GA-aware ``/v1/feedback``.

Canonical location, first match wins:
  1. ``$CK_CANONICAL_BRIDGE`` (the image sets this to /app/canonical/main.py)
  2. ``<repo>/src/bridge/main.py`` (a checkout)

From a checkout, ``uvicorn main:app`` in this directory serves the combined app.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
_CANDIDATES = [Path(p) for p in (os.environ.get("CK_CANONICAL_BRIDGE"),) if p]
if len(_HERE.parents) > 2:  # a checkout; inside the image main.py sits at /app
    _CANDIDATES.append(_HERE.parents[2] / "src" / "bridge" / "main.py")
_CANONICAL = next((p for p in _CANDIDATES if p.is_file()), None)
if _CANONICAL is None:
    raise RuntimeError(
        "Canonical bridge not found (tried: " + ", ".join(str(p) for p in _CANDIDATES) + "). "
        "Build the image from the repository root so src/bridge is available."
    )

# canonical dir first so `traits` / `ns_fusion` resolve to the canonical copies; the master
# source root provides the optional `evolution` package.
for _path in (str(_HERE), str(_HERE.parent) if (_HERE.parent / "evolution").is_dir() else "", str(_CANONICAL.parent)):
    if _path and _path not in sys.path:
        sys.path.insert(0, _path)

_spec = importlib.util.spec_from_file_location("ck_bridge_canonical", _CANONICAL)
if _spec is None or _spec.loader is None:
    raise RuntimeError(f"Cannot load canonical bridge from {_CANONICAL}")
_module = importlib.util.module_from_spec(_spec)
sys.modules["ck_bridge_canonical"] = _module
_spec.loader.exec_module(_module)

import genome_extension  # noqa: E402  (needs the sys.path set up above)

genome = genome_extension.install(_module)
app = _module.app

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8090)
