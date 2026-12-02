# Platform deployment and verification playbook

## Platform image release — audit first

Historical ECR repo `in_vivo/bremen`, region eu-west-2. Historical source review identified `.github/workflows/ecr-publish.yml` and `quality.yml`; the user's Docker Hub statement needs reconciliation against current workflows. No new registry is assumed. Lightsail Docker does not automatically fetch a new image merely because a tag changes. `unless-stopped` recovers the configured container after Docker/host restart, not an image release. Existing CI must build/test/publish a commit-tagged image and resolve digest; a separately approved deploy operation pulls that digest, verifies candidate and compatibility, then switches the runtime with documented rollback. Do not deploy on every mutable `latest` change. Confirm actual production name/port/mounts/env, reverse proxy and TLS before changes. Preserve old digest and config, drain in-flight jobs, understand ephemeral job/report history, protect release cache. Do not delete volumes on rollback.

## Read-only verification

Use `06-scripts/reference/inspect_runtime.sh` on the intended Lightsail host for scoped Docker and health inspection. `git grep -nEi 'docker.io|dockerhub|ecr|apprunner|start-deployment|update-service|lightsail' -- .github` audits CI from the repository root. Check DNS using `dig +short bremen.matur.co.uk`, TLS using reviewed client, do not expose unprotected services. Compare actual deployment against OBS-007 reported state. Record timestamp/commit/image digest and evidence, not secrets. The central system already collects host metrics every 30 seconds via protected Node Exporter; do not install another collector by default.

## Regression and cutover gate

Authenticate without printing JWT. Compare catalog IDs/versions/workflows, H5 identity resolution, submit/status/report and expected error envelopes. Resolve fresh source ID from authorized fixture identity. Aramina requires patient binding and left/right side. Check event/stream/ticket and external/internal report contracts using actual repository examples. Validate Standard Result schema including referring_physician where applicable, known numerical cases with approved tolerances, response types and statuses. HTTP 200 is not enough to prove scientific result. Preserve prior baseline and test fixture digests. Never test real patients solely to validate instrumentation. The archived migration transcript retains exact historical commands and patient-linked evidence under restricted access.

## Continuous model validation — later roadmap

Use existing release golden runner, not a new scientific evaluation engine. Distinguish cold qualification, actual repeat golden run (warm READY may bypass tests), and live HTTP smoke. Schedule using existing approved infrastructure or a bounded external trigger, not a duplicate scheduler per API worker. Explicitly separate validation environment and clinical traffic; low concurrency under current 2-vCPU/4-GB budget. Record exact release digest, model/version, image/contract, fixture set and expected outcomes. Store results and safe aggregates via OBS ledger when ready, preserve patient privacy. Schedule, thresholds and clinical acceptance remain proposals requiring owner decisions.
