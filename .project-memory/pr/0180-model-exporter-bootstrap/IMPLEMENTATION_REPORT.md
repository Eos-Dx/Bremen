# PR0180 — implementation report (precommit review pending)

Date: 2026-12-20. Base af1deb55265fd30e4762c1b57450ba958975f426. R4 PLAN SHA-256 6efe31e8454834e33e816955ad5d8b0b2865a227fdb15b692681cc344fdb1056. Scope: operator-approved sequencing exception, development and synthetic staging pilot only. Existing frozen plan, independent reviews and operator authorization are not replaced by this delivery.

## Implementation

- Standalone exporter under tools/model_exporter, preserving legacy operator-local key route and explicit source layout. Clinical extensions and fixed-offset signatures are rejected across source and archive verification paths; bounded reads. No assertion of complete PHI detection.
- Pilot mode pins exact descriptor semantics, canonical metadata, exact synthetic file hashes, run release ID, 1 MiB limit and fixed destination. Receive checks size and ETag before conditional GET, verifies digest and archive again. Submit uses checksum and conditional PUT.
- Separate credential-free CI; main-only manual submit workflow; callable-only intake with validated caller, digest and mode. Exact action-SHA pins, environment variables and STS roles; negative branch probe cannot carry data; no arbitrary source execution in intake. Duplicate conditional PUT must return PreconditionFailed or intake is blocked.
- Role generator is pilot-only by default; no live change. ROADMAP narrow approved insertion without waiving other gates.
- No runtime changes, root dependency edits, CD workflow edits, Docker changes, registry updates, scientific changes or release promotion. Repository-level docs (docs/model_release_package.md and architecture) intentionally unchanged. Stage C must map pilot intake schema to IR-03 existing builder/worker contracts.

## Binding conditions D1–D9

| Condition | State / evidence |
|---|---|
| D1 | Exact Ruff 0.15.20, setuptools 84.2.1 pinned in CI. Kit lint clean under 0.15.20 and 0.17.2 with base root configuration; no added suppressions. Full local root baseline/after checks pending. |
| D2 | Main-only roundtrip in both workflows; negative non-main probe blocks on credential success. Exact unmodified merged-main SHA and denial evidence are operator gate B. |
| D3 | Full-SHA pins, restricted workflow permissions, env-mediated validated inputs, no pull_request_target; static tests passed. |
| D4 | Default pilot-only generator; no legacy policy mode. |
| D5 | AWS_SETUP strictly documents full effective access, bucket policy, encryption/KMS and ordinary/catalog denial checks. Actual checks later by operator. |
| D6 | Same immutable key/bytes second PUT expects PreconditionFailed; conditional duplicate mocked tests pass; live result not claimed. |
| D7 | Current-only TEST_REPORT, pilot-intake schema and IR-03 boundary in README/AWS_SETUP; repo architecture docs intentionally untouched. |
| D8 | Extension/signature tests including HDF5 offsets 0/512, HDF4, DICOM, uppercase and crafted archive; no mode bypass. |
| D9 | Sanitized operator bootstrap transcript evidence in validation.txt. Actual inline permission read-back not yet shown in supplied transcript; record separately before precommit if required. |

## Test status and outstanding gates

30/30 exporter tests, dual Ruff pass, deterministic source ZIP, standalone CLI install, actual Linux candidate golden success and missing import failure verified. Two fixture import-spacing changes required fresh hash constants and generated digest; no inference or model logic change. Current evidence is in tools/model_exporter/TEST_REPORT.md and evidence/validation.txt.

Apply only to the approved branch and exact base; perform full local baseline/after checks, inspect file inventory, independent precommit review, then human Git decisions. No commit/push/merge by this implementation. No live IAM changes, OIDC dispatch, clinical package or activation. Merge/CD gate and stage B access/probe/roundtrip gates remain blocked until separately authorized and evidenced. Stage C is not implemented.
