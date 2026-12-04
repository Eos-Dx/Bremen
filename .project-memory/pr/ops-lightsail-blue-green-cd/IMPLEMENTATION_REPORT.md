# OPS-CD-01 — Implementation report (R2 code / R3 governance)

Baseline `44303955666da815eb1ce4ed2bdc6840bb317267`; branch `ops/lightsail-blue-green-cd`. Prepared 2026-12-04. R3 changes ROADMAP, plan, report, evidence and trailing whitespace only. No controller behavior change, no deployment or independent approval asserted.

## Implementation summary
- CI ECR reusable workflow follows successful CI test/build/publish; exact-image import smoke before publish; preserves SHA and legacy tags, GHCR and training. Main-head checks and approval pointer are not a distributed atomic transaction.
- Managed admission gate is opt-in, single worker; tracks full ASGI request lifetime and executor futures. Candidate starts/goldens after drain; managed rollback verifies restored route before retirement; legacy path requires explicit supervised quiescence and rollback attestation. Candidate opens admission after durable commit, old drained slot retired first; after-commit rollback manual.
- READY-only goldens, measured candidate memory/CPU cap and kernel checks; external writer exclusion is operational, not a global lock. Persistent staging, release cache and ledger directory; ledger activation and ownership separate. No new IAM or scientific changes intended.
- Root-only config, webhook and state; Teams notifications and safe Prometheus text output. Existing monitoring integration needs host validation. Timer off by default; acceptance flags mandatory. Maintenance and ephemeral state loss explicitly documented.
- R1 self-review found B1–B4; R2 attempted code closure of B1–B3, but actual independent reviewer returned not assessable without criteria. R3 supplies criteria and historical evidence, does not declare technical closure. B4 process remediation pending independent plan review; prior implementation before approved plan is a recorded deviation, not erased by documentation.

## Evidence and remaining gates
| Check | Result / provenance |
|---|---|
| Deployment unit tests | 26 passed; operator output and reviewer report, R2 |
| ECR tests | 15 passed; earlier operator R1 regression after contract update |
| Full regression | 4588 passed, 19 skipped, 45 warnings, 36.23 s; operator final R2 log |
| Coverage | 83.49% vs 80%; R2 final operator log |
| Targeted Ruff | All checks passed; R2 final operator log |
| Existing modified Python Ruff delta | Reported unchanged vs HEAD by independent R2 reviewer |
| compileall / shell syntax | Reported pass by independent R2 reviewer |
| Staged whitespace | R2 reviewer FAIL; R3 removes executor trailing blank line; rerun required |
| Independent R2 review | BLOCK; original preserved under evidence, not superseded until new review |
| R3 application / validation | Pending operator execution |
| CI actual image smoke / ECR | Pending |
| Lightsail acceptance / timer enablement | Pending |

Final R2 regression measures deployment HTTP gate at 32% and executor at 77% in full pytest only; separate deployment unittest not included. Existing SQLite warnings need separate investigation, not silently fixed in this task. No production clinical validation is implied. Review actual staged paths and source: packager cannot access operator checkout. Installer only verifies expected baseline, known plan, executor and path scope; it is not a substitute for code review. Evidence logs are operator-provided, not rerun locally by R3 packager. No review artifacts authored by packager. No AWS/host actions, Git mutation or credentials collected. Historical R1/R2 evidence preserved. See PLAN.md for mandatory operational gates and scope.
