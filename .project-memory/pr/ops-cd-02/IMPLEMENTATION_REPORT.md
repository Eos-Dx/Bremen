# OPS-CD-02 implementation candidate

Added standalone retention policy, timer/service, synthetic rollback harness, explicit dedicated portal origin, Cloudflare connector service, policy regression tests, and operational runbook. Existing controller and Nginx configuration untouched. Retention tests and origin tests must run on exact repository checkout and green CI. Host acceptance and Cloudflare configuration are pending; no production action performed by the patch generator. Researcher model deployment is deferred. This is author implementation evidence, not independent review.

## Follow-up after #247

Host observation: precommit rollback passed; interrupted recovery timed out after reusing a restarted container with a previously discovered dynamic port. The exact timeout cause is not established. Both scenarios now build independent fresh topologies; the verified host installer streams the test output and only records evidence after successful exit and retention plan. No production controller change. The previous rollback harness bytes are explicitly pinned for upgrade. Host revalidation pending.
