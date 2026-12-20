"""Auth header for the bridge's token-protected POST /v1/genome/evolve."""

import os
from typing import Dict


def genome_headers() -> Dict[str, str]:
    token = os.getenv("CK_GENOME_TOKEN", "")
    return {"Authorization": f"Bearer {token}"} if token else {}
