# BREMEN-OBS-007 — deployment design and verification gates

Draft, not authorization to deploy. OBS-01 code is disabled by default. Current production described by operator: Lightsail eu-west-2, 2 vCPU, nominal 4 GB RAM, 80 GB SSD, bremen-candidate, loopback 8081, existing private monitoring. Exact running image, UID/GID, volume and service configuration must be verified by human; this is not a live audit. No AWS/IAM, Docker limits, DNS, central Alloy/Grafana or ECR changes in this PR.

## Proposed configuration

| Name | Default / policy |
|---|---|
| BREMEN_ANALYTICS_ENABLED | false; explicit opt-in |
| BREMEN_ANALYTICS_DB_PATH | /var/lib/bremen-observability/analytics.sqlite3 |
| BREMEN_ANALYTICS_ENVIRONMENT | unknown; explicit environment enum |
| BREMEN_ANALYTICS_ACTIVITY_KIND | unknown; never infer real patient activity from production host |
| BREMEN_ANALYTICS_QUEUE_CAPACITY | 1024 |
| BREMEN_ANALYTICS_BUSY_TIMEOUT_MS | 100 |
| BREMEN_ANALYTICS_ACK_TIMEOUT_MS | 250 |
| BREMEN_ANALYTICS_SHUTDOWN_TIMEOUT_MS | 1000 |
| BREMEN_ANALYTICS_MAX_DB_BYTES | 268435456 |
| BREMEN_ANALYTICS_WAL_SOFT_LIMIT_BYTES | 67108864 |

These are proposed initial bounded-analytics defaults, not measured production tuning or resource limits. Invalid configuration degrades safely with explicit safe warning. Later PRs add tracing/resource sampling/export/retention flags. No duplicate config mechanism if existing conventions suffice.

## Minimal eventual container argument diff

Host `/var/lib/bremen/observability/` -> container `/var/lib/bremen-observability/`. Create host directory with correct actual non-root UID/GID and restrictive permissions, without world write. Preserve existing staging/release cache mounts, ports, environment, credentials and healthcheck. Do not copy existing raw environment to evidence. Example argument fragment only (not a runnable replacement command):

```bash
--mount type=bind,src=/var/lib/bremen/observability,dst=/var/lib/bremen-observability \
--env BREMEN_ANALYTICS_ENABLED=true \
--env BREMEN_ANALYTICS_DB_PATH=/var/lib/bremen-observability/analytics.sqlite3 \
--env BREMEN_ANALYTICS_ENVIRONMENT=production \
--env BREMEN_ANALYTICS_ACTIVITY_KIND=unknown
```

DB, WAL/SHM and owners directory must remain on local persistent filesystem. Never mount network filesystem or S3. Before activation human verifies actual container command and image digest, mount writability as bremen, free space, local locking semantics, backup plan and feature flag behavior. Validate in non-production using synthetic fixtures; recreate container with same host directory; verify identity/counts preserved; test disabled path, lock/disk failure, restart ownership and existing API/golden behavior. Do not use real patient executions as test data. Container restart/replacement/host reboot remain pending until witnessed, not satisfied by temp directory reopen tests. Full deployment and backup restore acceptance in OBS-05. No separate agent-generated cloud resources.
