# OPS-CD-01 Control Room follow-up

Baseline: `af70e35db34a08cee7c74199a32ed1ef13285d03` (#245). Operator approved a small follow-up on 2026-12-06. This implementation plan is contemporaneous, not a claim of prior independent approval.

## Scope
Persist the confirmed administrative PATH hotfix; reconcile queued UI notices with fresh authoritative state and newer digest-matched events; add Python and Node regression tests to existing CI; document existing GitHub read-only observation and host update. No controller transaction logic, scientific code, ECR gate, permissions, timer, IAM, clinical auth or infrastructure changes.

## Acceptance
Ruff, existing deployment tests, Node tests, full CI, verified host-only update, token configured separately. Browser must not claim success for queued, busy, incomplete, stale or wrong-digest state. Observe real release; validate synthetic authenticated API, measured workload and controlled rollback separately before enabling timer.
