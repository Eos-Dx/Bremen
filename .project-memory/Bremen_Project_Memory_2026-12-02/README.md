# Bremen Platform — Project Memory

**Snapshot:** 2026-12-02 | **Repository:** Eos-Dx/Bremen | **Status:** internal historical evidence, design decisions and implementation handoff. Not a deployment authorization.

This package preserves the migration from App Runner to Lightsail, the independent inference release architecture, the current scientific observability request, and practical scripts. It is an agent-readable supplement to the repository, not a replacement for `ROADMAP.md`, ADRs, project instructions or actual runtime contracts.

## Start here

1. `01-context/AGENT_HANDOFF.md` — scope, precedence, guardrails and next action.
2. `01-context/BREMEN_HARNESS_CHECKPOINT_2026-12-02.md` — exact historical release identities, contracts, API baselines, self-service decisions.
3. `02-migration/MIGRATION_AUDIT.md` — chronological reconstruction and source-line references.
4. `02-migration/MIGRATION_COMMANDS.md` — English annotated historical command catalogue; do not replay blindly.
5. `03-model-release/RELEASE_OPERATIONS.md` — Reference Builder, publication, validation, controlled promotion/rollback.
6. `04-observability/BREMEN_OBS007_ROADMAP_AMENDMENT.md` — five-PR plan, implementation gates, proposed architecture.
7. `04-observability/OBS007_REQUIREMENTS_EN.md` — English requirements and acceptance crosswalk to the original request.
8. `05-operations/OPERATIONS_AND_VERIFICATION.md` — platform deployment, API smoke and recurring validation design.
9. `06-scripts/README.md` — script inventory, exact provenance and safety classifications.
10. `07-diagrams/` — standalone architecture diagrams (SVG, with text equivalent in docs).
11. `audit/EVIDENCE_INDEX.md` — raw source provenance, hashes, historical vs reported evidence.

## Rules of evidence

- Historical: dated terminal output in the original migration transcript. Assistant statements and screenshots described in prose are not independent evidence.
- Reported current: the OBS-007 request reports the December Lightsail production configuration and central monitoring. This package does not independently connect to AWS or Grafana.
- Repository observation: the earlier read-only GitHub review saw an October rebaseline and specific code functions; verify HEAD before implementation.
- Proposed: all OBS PRs, new helper tools and unimplemented future features. Never confuse a plan with a completed gate.

The two original source files are byte-preserved in `audit/raw/` (original Russian/English mixed language). Working documentation is in English. The raw records may include infrastructure addresses, AWS account identifiers, pseudonymous patient/source IDs, login examples and token fragments. Treat them as restricted audit evidence; **do not commit, publish, paste into telemetry or transmit externally**. The package's `.gitignore` excludes this directory for new untracked files, but does not remove files already tracked by Git. Use organizational access controls and review before sharing. No model weights, H5 fixtures, credentials files or repository source checkout are included.

## Next development block

OBS-01 through OBS-05, inserted at the next safe merge boundary before remaining self-service release work. Do not renumber previous PRs, remove G-DEP-1, or claim IR-08 completion without current evidence. The existing job lifecycle, S3 catalog and scientific releases remain authoritative.
