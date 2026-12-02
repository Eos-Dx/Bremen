#!/usr/bin/env bash
# Read-only; run on the approved Docker host. No full env/config dump.
set -euo pipefail
if [[ $# -ne 2 || ! "$2" =~ ^[0-9]+$ ]] || (( 10#$2 < 1 || 10#$2 > 65535 )); then
  echo 'Usage: inspect_runtime.sh CONTAINER LOOPBACK_PORT' >&2; exit 2
fi
container=$1; port=$2
printf 'UTC: '; date -u +'%Y-%m-%dT%H:%M:%SZ'
docker inspect --type container --format 'name={{.Name}} image={{.Image}} configured_image={{.Config.Image}} status={{.State.Status}} restart={{.HostConfig.RestartPolicy.Name}} cpu_nano={{.HostConfig.NanoCpus}} memory_limit={{.HostConfig.Memory}}' "$container"
docker inspect --type container --format '{{range .Mounts}}{{println .Source "->" .Destination}}{{end}}' "$container"
docker exec "$container" python -c 'import os; print("\n".join(k+"="+str(os.environ.get(k)) for k in ("BREMEN_MODEL_CATALOG_URI","BREMEN_MODEL_STAGING_DIR","BREMEN_RELEASE_CACHE_ROOT")))'
curl -fsS --max-time 15 "http://127.0.0.1:$port/health"; printf '\n'
