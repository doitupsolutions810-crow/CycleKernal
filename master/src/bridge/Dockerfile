# Build from the repository root:  docker build -f master/src/bridge/Dockerfile .
# Canonical bridge (src/bridge) + evolution layer (master/src/bridge, master/src/evolution).
FROM python:3.12-slim AS build
WORKDIR /build
COPY master/src/bridge/requirements.txt ./requirements.txt
RUN pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt

FROM python:3.12-slim AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app:/app/src \
    CK_CANONICAL_BRIDGE=/app/canonical/main.py
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/* \
    && groupadd --system app && useradd --system --gid app --home-dir /app app \
    && mkdir -p /var/lib/cyclekernel && chown app:app /var/lib/cyclekernel
COPY --from=build /wheels /wheels
COPY master/src/bridge/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir --no-index --find-links=/wheels -r requirements.txt && rm -rf /wheels
COPY src/bridge/main.py src/bridge/traits.py src/bridge/ns_fusion.py ./canonical/
COPY master/src/bridge/main.py master/src/bridge/genome_extension.py ./
COPY master/src/evolution /app/src/evolution
RUN chmod -R a=rX /app
USER app
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 CMD curl -fsS http://127.0.0.1:8090/health || exit 1
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8090"]
