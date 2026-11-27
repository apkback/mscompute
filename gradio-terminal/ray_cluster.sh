#!/bin/sh
# ray_cluster.sh — install Ray + start/stop a node. Run INSIDE a container.
#
#   sh ray_cluster.sh head   [extra ray-start args]      # start head on this node
#   sh ray_cluster.sh worker <head-host:port> [args]     # join a cluster
#   sh ray_cluster.sh down                               # stop ray
#
# NOTE: ModelScope studio containers block raw pod-to-pod TCP. A *single-node*
# cluster on one container works. Multi-node `worker` mode requires an
# inter-container network (e.g. a working mesh) which these sandboxed studios
# do not currently provide — see RAY.md.
set -eu

ROLE="${1:-}"; shift || true
NUM_CPUS="${NUM_CPUS:-2}"
RAY_VERSION="${RAY_VERSION:-2.49.0}"
RAY_PORT="${RAY_PORT:-6379}"

if ! python3 -c 'import ray' 2>/dev/null; then
  echo "[ray] installing ray[default]==$RAY_VERSION ..."
  pip install -q --disable-pip-version-check "ray[default]==$RAY_VERSION"
fi

case "$ROLE" in
  head)
    ray stop -f >/dev/null 2>&1 || true
    exec ray start --head --num-cpus="$NUM_CPUS" --port="$RAY_PORT" --dashboard-host=127.0.0.1 "$@"
    ;;
  worker)
    ADDRESS="${1:?worker needs head host:port}"; shift
    exec ray start --address="$ADDRESS" --num-cpus="$NUM_CPUS" "$@"
    ;;
  down)
    ray stop -f >/dev/null 2>&1 || true
    echo "[ray] stopped"
    ;;
  *)
    echo "usage: sh ray_cluster.sh {head|worker <head:port>|down} [args]" >&2
    exit 2
    ;;
esac
