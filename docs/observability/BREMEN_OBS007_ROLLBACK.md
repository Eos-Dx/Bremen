# BREMEN-OBS-007 — rollback design

Draft procedure; no rollback executed. OBS-01 does not change scientific model releases, catalog pointers, thresholds, Worker Protocol, READY semantics, queue or capacity policy.

1. Stop accepting new jobs / drain according to the existing operator procedure where possible; do not introduce a new queue or kill scientific workers to simplify telemetry.
2. Disable `BREMEN_ANALYTICS_ENABLED` in the authorized next deployment, keeping the persistent directory and database untouched. Verify existing API and golden regression. Report possible loss/unknown in-flight outcomes.
3. If needed, roll back application to the prior known-good ECR digest using existing human-approved deployment procedure; do not change model release pointers. Preserve old/new DB files and schema version. Do not delete WAL, SHM or owner locks or copy a live database as a backup.
4. Unknown/newer schema must fail analytics initialization safely, not be downgraded or overwritten. Re-enable only with compatible application and reviewed migration. Future backup uses sqlite backup API, integrity verification and protected S3 location, separate from model releases; restore to a separate directory and verify before replacement. OBS-05 must demonstrate restore.
5. Confirm service health, auth, model catalog, existing job/report contract and golden regression. Record exact image, timestamps and sanitized evidence; do not claim unknown jobs completed. No automatic DNS/IAM/Grafana or production changes. Human owner authorizes each deployment/rollback.
