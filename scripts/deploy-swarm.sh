#!/bin/sh
# Deploy docker-stack.yml to Swarm with content-hashed configs and a verified image pin.
#
#   scripts/deploy-swarm.sh                 # pin from docker-stack.yml, secrets from .env
#   CYCLEKERNEL_IMAGE_TAG=<sha> scripts/deploy-swarm.sh
#
# Steps: load .env, hash config files, verify every pinned image exists for the node
# architecture, validate the stack, deploy, wait for convergence, prune old configs.
set -eu

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$ROOT"
STACK=${CYCLEKERNEL_STACK_NAME:-cyclekernel}
ENV_FILE=${CYCLEKERNEL_ENV_FILE:-.env}
WAIT_SECONDS=${CYCLEKERNEL_DEPLOY_WAIT:-300}

[ -r "$ENV_FILE" ] || { echo "Missing $ENV_FILE (copy .env.example and set secrets)" >&2; exit 2; }
set -a; . "./$ENV_FILE"; set +a

hash_file() { shasum -a 256 "$1" | cut -c1-12; }
PROMETHEUS_CONFIG_HASH=$(hash_file prometheus/prometheus.yml)
NGINX_CONFIG_HASH=$(hash_file frontend/nginx.conf)
export PROMETHEUS_CONFIG_HASH NGINX_CONFIG_HASH

docker stack config -c docker-stack.yml >/tmp/cyclekernel-stack.rendered.yml

# Every image the stack will pull must resolve before we touch the running stack.
missing=0
for image in $(grep -E '^[[:space:]]+image:' /tmp/cyclekernel-stack.rendered.yml | awk '{print $2}' | sort -u); do
  if docker manifest inspect "$image" >/dev/null 2>&1; then
    echo "ok       $image"
  else
    echo "MISSING  $image" >&2; missing=1
  fi
done
[ "$missing" -eq 0 ] || { echo "Refusing to deploy: unresolved images (docker login ghcr.io?)." >&2; exit 3; }

docker stack deploy --with-registry-auth --prune -c docker-stack.yml "$STACK"

echo "Waiting up to ${WAIT_SECONDS}s for convergence..."
deadline=$(( $(date +%s) + WAIT_SECONDS ))
while :; do
  pending=$(docker stack services "$STACK" --format '{{.Replicas}}' | awk -F'[/ ]' '$1!=$2' | wc -l | tr -d ' ')
  [ "$pending" -eq 0 ] && break
  [ "$(date +%s)" -lt "$deadline" ] || { echo "Timed out; $pending service(s) not converged." >&2; docker stack ps "$STACK" --no-trunc | grep -Ei 'reject|fail' | head; exit 4; }
  sleep 5
done

# Replica counts alone hide a paused or rolled-back rolling update; check each service's status.
bad=0
for svc in $(docker stack services "$STACK" --format '{{.Name}}'); do
  state=$(docker service inspect "$svc" --format '{{if .UpdateStatus}}{{.UpdateStatus.State}}{{end}}')
  case "$state" in
    paused|rollback_started|rollback_paused|rollback_completed)
      echo "UPDATE $state: $svc" >&2; bad=1 ;;
  esac
done
[ "$bad" -eq 0 ] || { echo "One or more services did not finish updating cleanly." >&2; exit 5; }

# Remove config generations no service references any more.
for cfg in $(docker config ls --format '{{.Name}}' | grep "^${STACK}_.*-config-" || true); do
  docker config rm "$cfg" >/dev/null 2>&1 && echo "pruned   $cfg" || true
done

docker stack services "$STACK" --format '{{.Name}} {{.Replicas}} {{.Image}}'
