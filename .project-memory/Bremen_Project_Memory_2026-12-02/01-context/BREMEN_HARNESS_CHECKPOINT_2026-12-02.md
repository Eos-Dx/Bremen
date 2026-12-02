# Bremen — Harness / Model Release continuity checkpoint

Date: 2026-12-02. Status: historical evidence + current design constraints, not a live infrastructure audit.
Source: `Вставленный текст(20261202-224455).txt` (full transcript, ~6,032 lines), plus the current conversation's request to automate deployment, model release and periodic regression. The transcript contains terminal output and earlier assistant claims; claims about repo source are not independently rechecked. No secrets, tokens, host IPs, patient source UUIDs or credentials copied here. Keep this document internal.

## 1. What is already implemented and qualified

- PR0174 (GitHub PR #237) was merged at historical commit `0fa8d65f73a690ab657be0ab9c9bf1cb9ff8b2fa`. The candidate image's ECR digest was `sha256:6dc909893b19c4f299e07f33ddbf5b59d97fd38679747bba1b290ec1c28e8c9a`. Old Lightsail image was from commit `905c725b11d14972fc7ed477196ee3aefd202c79`. These are historical pins, not current deployment targets.
- AWS region `eu-west-2`; ECR repo `in_vivo/bremen`. Transcript reports `.github/workflows/ecr-publish.yml` publishes application image and `quality.yml` runs application CI. Separate model release CI/CD already documented in `docs/inference-releases/operations.md` (verify current files before edits).
- Independent model releases: catalog entry -> `runtime_release` -> verified manifest and payload -> `ReleaseCache` -> offline main/aux environment(s) -> subprocess Worker -> result/report. No automatic legacy fallback for runtime_release entries, per prior source review.
- Target Linux/x86_64 (linux/amd64), CPython 3.13.17 in historical candidate. ABI, platform, worker protocol and dependency locks must match the current runtime. No prebuilt venv transfer from Mac or installation of scientific dependencies into Harness.
- All five releases passed canary discovery, cold install/READY and actual HTTP/UI jobs; Aramina was exercised via HTTP due to Control Room gaps. B1 warm reuse confirmed after restart. All five available, zero rejected/unavailable. Historical candidate cache ~6.9 GB, free disk ~61 GB.
- `model_ready=true` / discovery available is NOT proof of inference completion or fresh golden-test pass. `ReleaseCache.install` may reuse READY. Test cold and warm paths separately.

## 2. Release identities and immutable baseline (historical)

| Alias | model_id | release_id | Catalog version directory | Payload objects / bytes | manifest SHA-256 |
|---|---|---|---|---|---|
| B1 | bremen-mri-triage-logreg-v0-1 | bremen-mri-triage-logreg-v0-1 | v0.1 | 24 / 105617821 | 825de1d34fbd05a647ebbbea84512075ff298b35ee9c46ddbd1588a8b4bfc97e |
| B2 | bremen-paper-reference-v0-2-0 | bremen-paper-reference-v0-2-0 | 0.2.0-paper-reference | 79 / 320832139 | 1ead9f84d7921deca72fe822673d08eed5557089f22de9b2eb1e8f636eca6038 |
| B3 | bremen-v0-2-0-symmetry-candidate | bremen-v0-2-0-symmetry-candidate | v0.2.0 | 79 / 322764306 | 059575df328b6a7b95b7f6bf581dba11ff8871fa00df9b182f7a2789bbef138e |
| A1 | aramina_target_breast_risk_0_2_12-beta_9bb911189af6 | aramina-target-breast-risk-0-2-12-beta-9bb9111 | aramina_0_2_12-beta | 79 / 318758813 | 0f4b387694656cd10930d87a7e68b433cae838b06bff38f040e01aa10a296591 |
| A2 | aramina_target_breast_risk_0_2_13-beta_f5e4a04cad11 | aramina-target-breast-risk-0-2-13-beta-f5e4a04 | aramina_0_2_13-beta | 79 / 318761110 | 8ad42898ab2ed23cf3983b42f2f0b1a6606cd7b11f8003cc0c6576b346fe710f |

B1 main only; B2/B3/A1 aux v0.1.7-beta. A2 transcript references v0.1.9-beta, but a later check uses v0.1.7-beta; resolve by reading the actual A2 manifest and `environments`, never hardcode.

## 3. Existing Harness wire/storage contract — do not replace

Bucket `matur-misc-uk`. Catalog root `bremen/models/bremen-xrd-classifier/`. Canary catalog `bremen/models/bremen-xrd-classifier/canary/`. Historical local assembled releases under `~/ir07-linux-amd64-work/releases/{a1,a2,b1,b2,b3}/`.

Three different things, all must retain their semantics:

1. Payload at bucket-root `releases/<release_id>/...` — authoritative exact keys are each `s3_key` in `.files` and `.golden_tests`. Never infer from `model_id`, and do not insert the catalog prefix before the payload path.
2. Trusted release manifest at `<catalog-prefix>/releases/<release_id>/manifest.json`. For canary use the canary catalog prefix. Copy exact generated manifest bytes; SHA-256 is over the bytes. Historical payload upload explicitly excluded root `manifest.json` and `release.json`; only declared payload was sent. The release manifest was then uploaded to the trusted catalog namespace, not automatically to bucket-root payload. A proposed producer-owned manifest at payload root was an alternative design, not the tested route.
3. Catalog model manifest at `<catalog-prefix>/<catalog-version-dir>/manifest.json`. Preserve existing catalog identity and routing metadata. Add/replace ONLY the established pointer for the chosen release after validation and authorized promotion. Example shape (placeholders, not a complete manifest):

```json
{
  "runtime_release": {
    "schema_version": "bremen.inference-release.v1",
    "release_id": "<generated release ID>",
    "manifest_key": "<trusted catalog release manifest key>",
    "manifest_sha256": "<SHA256 of exact release manifest bytes>"
  }
}
```

Model ID/version/workflow are catalog identity. Actual release manifests had no top-level `model_id`/`model_version` (jq null); `artifacts/.../manifest.json` is NOT the same as `releases/.../manifest.json`. Do not inject guessed fields or reinterpret the manifest schema. The full JSON Schema and plugin entrypoint contract must come from the repository, not this summary.

Actual declared payload entry fields include `relative_path`, `s3_key`, `sha256`, `size_bytes`; source discusses `role`. Required sets: `.files + .golden_tests`. Expected structure (exact paths/roles from manifest):

```
manifest.json                         # exact bytes to trusted catalog namespace
plugin/*.whl
feature_library/*.whl
model/*                               # e.g. .joblib, not a mandated .pt
configs/runtime.json
configs/artifact_manifest.json
requirements/main.lock
requirements/aux-*.lock               # if declared
wheelhouse/main/*.whl
wheelhouse/aux/<version>/*.whl          # if declared
provenance/build.json
provenance/xrd-preprocessing-*.json    # if declared
golden_tests/cases.json
golden_tests/fixtures/*.h5
```

No generated venv, __pycache__, arbitrary recursive `aws s3 sync`, or accidental nested site-packages manifests. Manifest lists every runtime asset to download. Hash-locked requirements + offline wheelhouse + provenance enforce environment reconstruction. Do not reformat manifests or silently change the release ID or hashes.

Historical install call:

```python
import os
from bremen.platform.models.discovery import discover_models
from bremen.platform.models.release_cache import ReleaseCache
r = discover_models(os.environ['BREMEN_MODEL_CATALOG_URI'])
entry = next(e for e in r.entries if e.model_id == model_id)
x = ReleaseCache().install(entry)
# x.release_id, x.model_id, x.manifest_sha256
```

Cache `BREMEN_RELEASE_CACHE_ROOT/<manifest_sha256>/READY`, main interpreter `.../env/bin/python`, aux interpreter `.../release/aux/<version>/bin/python`. Check executable inside the container, not on host: symlink target may only resolve inside it. Cache reused after restart; inspect compatibility on image changes. Environment names `BREMEN_MODEL_CATALOG_URI`, `BREMEN_MODEL_STAGING_DIR`, `BREMEN_RELEASE_CACHE_ROOT`. Historical container paths `/var/lib/bremen/model-staging` and `/var/lib/bremen/release-cache`; separate host mounts for candidate and main.

## 4. Self-service: already selected Approach 1 (Reference Builder)

ML engineer or agent keeps training wherever it works. After training: trained artifact + installable inference source package (`pyproject.toml`, explicit dependencies) + descriptor + golden cases/fixtures + explicit scientific feature/preprocessing bindings. Builder creates wheel, dependency closure, hash locks, provenance, manifest, clean offline qualification on target Linux/amd64. `bremen-release.yaml`, `training-result.json`, `AGENTS.md`, JSON schemas, CLI `doctor / validate / build / inspect / test --json`, stable machine-readable error codes were proposed UX. Exact source schemas and CLI flags are NOT yet established by the supplied transcript (two draft schema names appear); confirm implementation before documenting as working commands.

Existing `release_build/assemble.py` historically had `VARIANTS` and `_GOLDEN_CASES` for the five models. Generic builder should remove hardcoded model cases, preserve scientific output and produce the same `bremen.inference-release.v1` release format. `bremen.worker.v1` is the established protocol per prior review. Proposed `bremen.plugin.v1` SDK/generic Worker runner for third-party plugins is a design, not confirmed implemented. Historical `SubprocessRuntime` starts fixed `bremen.ml_plugin.entrypoint` even though manifest can describe module/callable; inspect before assuming arbitrary plugin entrypoints work.

Proposed PR sequence (verify current roadmap and PR numbering; do not overwrite closed IDs):
- PR0175 Generic Model Release Source Contract.
- PR0176 Self-Service Model Release Publish CI (reusable workflow, OIDC, immutable conflict checks, evidence, canary trusted manifest).
- PR0177 Controlled Promotion and Rollback CD (model_id + release_id + manifest digest + target, approval, previous pointer snapshot, update exactly one entry, smoke, explicit rollback).

Separate application ECR publishing from model release CI/CD. GitHub approval/production role owns live catalog, ML contributor should not receive arbitrary production write credentials. UI for Slava should use the same backend/CLI contract rather than invent a ZIP or second manifest format. Agent must never guess missing scientific bindings. Reference builder is preferred; producer-owned conforming release and OCI image were alternatives, not selected.

## 5. Scientific dependencies are first-class

Historical bundles used `xrd-inference-features==0.1.0` / `xrd_inference_features-0.1.0-py3-none-any.whl`. Later archive review described `Eos-Dx/xrd_inference_feature_libraries` with separate distributions `bremen-xrd-features==0.1.0`, `aramina-xrd-features==0.1.0`, feature_catalog.json, API.md and SOURCE_PROVENANCE.md. Target feature contracts: `bremen.xrd-features.v1` (ordered 15 features); `aramina.target-breast-risk.final-features.v0.2` (8 features); symmetry contracts `aramina_sk_symmetry_v0_1`, `aramina_sk_symmetry_v0_2`. Verify actual library release and do not silently replace the historic combined wheel. Feature order, version, wheel digest and contract are scientific bindings, not generic dependencies.

`Eos-Dx/XRD-preprocessing`: explicit preprocessing release, source provenance, wheel SHA and aux dependency lock SHA. Optional per model; do not infer based on model family. Feature library owns feature computation, preprocessing repo owns preprocessing, ML repo owns scientific model/plugin/artifact/golden cases, Bremen owns build/runtime/validation/publication infrastructure. Do not change thresholds, feature definitions or estimator behavior as part of release automation.

## 6. Existing API and regression acceptance

Keep public base URL `https://bremen.matur.co.uk` and contracts unchanged. Historical integration endpoints (PR0161 / 17 Sep production smoke):
- POST `/demo/api/auth/token`, `/demo/api/auth/refresh`
- GET `/demo/api/models`, GET/POST `/demo/api/h5/containers`
- GET/POST `/demo/api/jobs`, GET `/demo/api/jobs/{job_id}`
- GET `/demo/api/jobs/{job_id}/reports/bremen`, `/reports/aramina` (same job prefix)
- GET `/demo/api/jobs/{job_id}/events`, `/events/stream`, `/reports`; POST `/demo/api/jobs/{job_id}/auth/ticket`
- GET `/demo/api/reports/{job_id}/external`, `/internal` (same report prefix); GET `/demo/report/{job_id}`

Bremen job input: workflow_id, model_id, source_id (or supported upload_id). Aramina also requires nonempty patient_id matching H5 identity and `target_side` left/right. Historical errors: `ARAMINA_INVALID_REQUEST` (HTTP validation), `SOURCE_ERROR` (source resolution), potential patient mismatch. Old Control Room omitted these request fields and rendered Bremen-only workflow result; verify if fixed. Direct HTTP tests proved Aramina success. Do not equate UI gap with model failure. Opaque source_id can change after restart; use stable_source_key to resolve fresh source_id from current catalog, not cached UUID or patient name alone. Historical jobs in memory; check current persistence before replacement/restart.

Historical expected outcomes (17 Sep, exact source fixture binding required; no real patient identifiers copied): B2 success probability 0.7726940329943809, threshold 0.3585907282566089; B2 known negative `raw_peak_gate_failed`; A2 success probability 0.869387073973647, threshold 0.24665932038818544; A2 known negative `ARAMINA_UNSUPPORTED_INPUT_PREPROCESSING_CONTRACT`. Use existing test fixture identities and numerical tolerances from repository, not rounded UI values. Standard Result v1 reported 19 fields including `referring_physician` after PR0161 (older tests counted 18). Verify schema, types, values, error envelope, result/report links and workflow status. No new segmentation/Dice/IoU tests by default: actual workflows are XRD risk inference. Clinical validity is not proven by parity alone.

## 7. Periodic validation — next design work

Reuse existing golden cases (`golden_tests/cases.json`, H5), Worker protocol and ReleaseCache qualification. Need an explicit rerun path (warm READY may short-circuit installation and golden checks). Audit actual callable/test runner first. Separate release qualification (cold offline install), scheduled regression on the pinned release, and end-to-end API smoke on active production. Scheduled runner must explicitly resolve model/release/manifest digest, fixture version/hash, runtime image and result schema. Test success and expected failure as separate outcomes; expected rejection is PASS when contract matches. Store run evidence durably (redacted aggregate and authorized drill-down), do not use patient identifiers or per-run UUIDs as metric labels. Restrict fixture/report access and avoid clinical workflow pollution. Schedule/resource budget, threshold tolerances and report schema need decisions after code audit. No duplicate independent golden test engine. Do not block real inference with uncontrolled test concurrency.

## 8. Deployment checkpoint and unknown current state

At transcript end: public DNS still points to App Runner; Lightsail bremen on loopback 8080 and bremen-candidate on 8081, candidate canary catalog 5/5. App Runner login HTTP 200 and token accepted for catalog requests to both, model identities/versions match. Static IP, reverse proxy/HTTPS, full endpoint regression, DNS cutover and App Runner retirement were still planned, NOT shown complete here. The current project's later short summary says production was reached and Grafana work followed; exact current target, image digest, DNS and scaling/concurrency are NOT proven by this transcript. Historical limit was process-wide semaphore: one scientific Worker at a time per app process, not one permanent Worker per model; later changes may differ. Recheck source/actual service before designing scheduler or deployment. `--restart unless-stopped` restores existing container, not a new image. ECR publication already existed historically; audit Docker Hub relation rather than assume new registry required. Prior ECR auth problem was user vs root credentials. Use digest from ECR, never manually truncate. Avoid full docker inspect exports with secrets and logging auth tokens.

## 9. Immediate action / guardrails

- DO NOT use earlier `bremen_model_upload.py` draft against the live bucket: it invents `bremen-candidate-draft-1`, `.artifacts`, UUID-based `candidates/...` and `path` instead of `.files + .golden_tests`, `relative_path`, declared `s3_key` and trusted catalog pointers. Its bucket-versioning requirement is an unverified extra assumption. It is not a Harness-compatible release publisher. Keep only generic integrity/safety concepts if reused.
- First inspect current repo: `ROADMAP.md`, `AGENTS.md`, project memory/ADR, `.github/workflows/ecr-publish.yml`, `quality.yml`, `docs/inference-releases/operations.md`, `release_build/assemble.py`, discovery/release cache, manifest parser/schema, worker protocol, golden runner, actual smoke tests and current deployment scripts. Use repo source as normative. Check whether PR0175+ already implemented; preserve existing tests/roadmap including historical G-DEP-1 requirements if present.
- Then write one generic publisher around existing manifest validation: dry-run default; local bytes/hash check for every declared entry; reject duplicate/path escape/symlink/invalid keys; use exact S3 keys; immutable conflict detection (same bytes idempotent, differing bytes fail), conditional creation where supported; verify remote object count, individual sizes AND hashes (not ETag or count/bytes alone); publish exact manifest to authorized trusted namespace only after verified payload. Do not modify live catalog during upload. Separate gated promotion and rollback with concurrency control and evidence. No real S3 mutation until audited and approved.
- For periodic tests, reuse existing harness and API fixtures; verify true reruns rather than report READY. Add frontend after reusable backend/CLI contracts. Keep Grafana technical telemetry separate from detailed validation evidence.

## Evidence navigation in supplied transcript

- Lines 92–151: PR0174 merge and ECR tags; 600–738 payload structure; 744–1027 exact S3 layout, counts and runtime_release; 1066–1289 cold/warm install.
- Lines 2180–2408: A1 wrong inferred prefix, corrected exact keys, null model identity; 2888–3015 A2 counts and pointer; 3300–3325 five E2E runs complete.
- Lines 3384–3568: independent CI/CD, self-service plan; 4150–4448 proposed source contract; 4450–4602 worker/plugin and trust boundary (conceptual parts); 4749–4838 selected AI-friendly approach and first-class preprocessing.
- Lines 5027–5233: feature repo archive review; 5699–5755 old deployment and concurrency; 5765–5819 historical API regression; 5920–6032 last migration evidence.
