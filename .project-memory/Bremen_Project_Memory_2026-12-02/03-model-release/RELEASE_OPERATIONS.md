# Model release operations and self-service design

## Ownership and contract

ML engineers own the explicit trained model artifact, installable inference code, golden cases/fixtures, scientific thresholds and feature/preprocessing bindings. Platform owns Reference Builder, reproducible target Linux/amd64 wheelhouse, hash-locked environments, manifest/provenance, qualification and controlled publication. The agent should inspect existing `release_build/assemble.py` and schemas before creating new tooling. Remove hardcoded VARIANTS and _GOLDEN_CASES only when parity evidence exists. Do not replace the existing file-based Worker protocol, registry or ReleaseCache.

A producer source descriptor (`bremen-release.yaml`) and training-result metadata are proposed convenience contracts, not the already accepted `bremen.inference-release.v1` runtime manifest. Do not choose between historical draft names without repository audit. Actual release manifest bytes include `files`, `golden_tests`, per-file relative_path/s3_key/sha256/size_bytes, environments, model identity metadata and roles according to the real schema. `release.json`, artifact manifest and runtime release manifest have different purposes. Use the repository validator and parser before publication.

## Release workflow

1. Resolve exact artifact path/URI, code commit, dependency bindings, feature order, target Python ABI and fixtures. Reject missing provenance, guessed dependencies or scientific changes.
2. Build the plugin and release-owned dependencies for target Linux/amd64; use main and optional aux environments. Generate a complete offline wheelhouse and locks. No copying a Mac venv or importing plugin into Harness.
3. Generate runtime manifest using existing builder. Validate schema and every artifact. Use local helper `release_payload.py plan` for supplemental byte-level checking. Qualify via existing offline ReleaseCache/Worker tests in an isolated candidate; preserve digest and evidence.
4. Publish only declared payload at exact bucket-root keys; conditional create, compare conflicts, no overwrite. The experimental helper in this package can verify bytes and conditionally publish small-enough payload files after explicit approval; it is not a replacement for repository tooling or an authorization mechanism.
5. Publish exact trusted manifest bytes into an authorized canary namespace; verify hash; prepare one catalog manifest pointer. Discovery should find only the intended release and not affect production. Use isolated cache and runtime, and qualified fixture-driven E2E. Existing UI limitations must not be mistaken for runtime failure.
6. After independent review, authorized promotion snapshots prior catalog bytes/version/ETag, confirms approved manifest digest and release identity, updates the single pointer using concurrency control and verifies runtime refresh semantics. Preserve rollback and evidence; do not rebuild Bremen for a compatible model-only release. Revert pointer and revalidate if acceptance fails.

## Future PRs (historical proposed names, not allocated current IDs)

- PR0175: generic source contract and Reference Builder.
- PR0176: self-service publish CI, least-privilege roles/OIDC, immutable publication and validation evidence.
- PR0177: approved promotion and rollback CD.
- Later: periodic golden regression and model management UI. UI/CLI/CI must reuse the same backend; no direct arbitrary production Python uploads. Model release approvals are distinct from upload and technical execution success.

These are paused at the next safe merge boundary for OBS-01..05. Resume only after observability acceptance or explicitly approved resequencing. The original checkpoint records exact five historical IDs and scientific bindings; do not silently upgrade them.
