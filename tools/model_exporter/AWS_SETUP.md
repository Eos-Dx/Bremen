# PR0180 — AWS / GitHub synthetic pilot gates

Repository `Eos-Dx/Bremen`, account `851725451903`, region `eu-west-2`, bucket `matur-misc-uk`. The approved scope is development and synthetic staging only. **No live IAM change, dispatch, merge, real model data or activation is authorized by this document.** The operator owns all live actions. The two existing roles and environments were created on 2026-12-20; verify their actual configuration rather than recreating them.

`bremen.scientific-source.v1` is a **pilot intake schema**. Stage C may require a schema revision mapped to existing IR-03 builder/worker contracts; a verified ZIP is not a deployable release.

## Generate policies offline (no AWS requests)

From `tools/model_exporter`:

```bash
python3 aws/prepare_roles.py \
  --account 851725451903 --repo Eos-Dx/Bremen \
  --output /tmp/bremen-pilot-iam
```

The generator defaults to pilot-only and has no ordinary-inbox policy mode. Inspect its JSON. Submit permits only `s3:PutObject` conditional on `s3:if-none-match = "*"`; intake permits only `s3:GetObject` (also used for HeadObject). Both resources are exactly `arn:aws:s3:::matur-misc-uk/bremen/self-service/pilot-inbox/*/scientific-package.zip`. No List/Delete, ordinary inbox, production catalog or KMS grant. Trust uses exact repo/environment subject, audience and main ref. Do not run the printed replacement commands until separately authorized. Do not alter the existing trust or OIDC provider as part of this PR.

## Gate B: operator-only pre-dispatch access verification

1. Authorize replacement of the two existing `BremenStagingOnly` inline policies **separately**. Inspect and validate generated policies with IAM Access Analyzer. Read back current trust and all inline/attached policies before and after replacement, including permission boundaries and organization SCPs as applicable. Confirm expected account, OIDC provider, exact role/environment and branch.
2. Review bucket policy, ownership, encryption and KMS key policy if SSE-KMS is used. Confirm no resource-based grant broadens either role (including assumed-role sessions), and no access to unrelated objects or keys. No broad KMS permissions; if a necessary key permission is missing, stop for separately reviewed key-specific access. Read-only inspection examples (authorized operator session):
   ```bash
   export AWS_PAGER=""
   aws sts get-caller-identity
   for role in BremenModelSourceSubmit BremenModelSourceIntake; do
     aws iam get-role --role-name "$role"
     aws iam list-role-policies --role-name "$role"
     aws iam get-role-policy --role-name "$role" --policy-name BremenStagingOnly
     aws iam list-attached-role-policies --role-name "$role"
   done
   aws s3api get-bucket-policy --bucket matur-misc-uk
   aws s3api get-bucket-encryption --bucket matur-misc-uk
   # If SSE-KMS: inspect the actual key and its policy using authorized read-only access.
   ```
3. Simulate each role against a synthetic pilot key, ordinary inbox key, and production catalog key. Example (set ROLE to each role in turn; use hypothetical key names, no object mutations):
   ```bash
   aws iam simulate-principal-policy \
     --policy-source-arn "arn:aws:iam::851725451903:role/$ROLE" \
     --action-names s3:GetObject s3:PutObject s3:DeleteObject \
     --resource-arns \
       arn:aws:s3:::matur-misc-uk/bremen/self-service/pilot-inbox/probe/scientific-package.zip \
       arn:aws:s3:::matur-misc-uk/bremen/self-service/inbox/probe/scientific-package.zip \
       arn:aws:s3:::matur-misc-uk/bremen/models/probe/catalog.json \
     --context-entries 'ContextKeyName=s3:if-none-match,ContextKeyValues=*,ContextKeyType=string'
   ```
   Submit: pilot conditional PUT only; intake: pilot GET only. Both ordinary inbox and catalog: deny/no access for read/write/delete. Repeat without the condition to verify submit PUT denial; verify no ListBucket or other resources. IAM simulator alone does not establish resource-policy, KMS or SCP effects; review those separately and if needed use explicitly authorized read-only denied calls. Never test a production write. Record sanitized effective-access conclusions and actual read-backs; unresolved findings block dispatch.
4. Verify GitHub environments `model-submit` and `model-intake` permit only main (custom branch policy), separate environment variables `BREMEN_SOURCE_SUBMIT_ROLE_ARN` and `BREMEN_SOURCE_INTAKE_ROLE_ARN` point to the exact expected roles. Review protected-main controls, required reviewers and admin bypass; bootstrap had no reviewer and bypass enabled. No permanent AWS keys. No real source placed in pilot prefix.

## Gate before merge

Even tool-only main commits can publish a new `cd-approved` runtime image. Before merge: operator approves controlled window, records live digest/health, current pointer, actual systemd timer enabled/active and recent activity, and rollback/monitoring plan. Independent precommit and CI required. No CD setting changes in PR0180.

## Gate B after separately authorized merge

1. Record merged reviewed main commit and workflow run URLs. Only after policy narrowing and effective-access verification, separately authorize dispatch of `bremen-model-source-submit.yml` mode `oidc-probe` on main. Both expected STS assumed-role identities must be recorded; no S3 operations. Failure blocks.
2. Negative probe: operator creates a branch directly from that **same reviewed merged main SHA**, without any workflow or code changes. Verify and record branch SHA equals the reviewed main SHA. Dispatch only `oidc-probe` from it. GitHub environment denial before STS is expected; a skipped job is not proof. Record actual layer and run URL. Unexpected credential success is blocking, with no subsequent data step. Do not bypass environment restrictions or claim GitHub denial proves AWS denial. If safe denial evidence cannot be obtained, stop. No non-main roundtrip.
3. If main probe fails, inspect trust, repository/ref/environment and safe STS/CloudTrail metadata without JWT/token logging. Only if direct ref incompatibility is established: separate review and operator authorization may remove the ref condition while retaining exact sub and aud and verifying main-only environments, admin bypass disabled where supported, protected-main/reviewer controls. Repeat all probes. No silent widening or repository OIDC template changes.
4. After all probes and explicit roundtrip authorization, dispatch `synthetic-roundtrip` on main. It makes exactly one accepted conditional PUT of reviewed synthetic bytes then repeats the identical key/bytes, requiring S3 `PreconditionFailed` (HTTP 412). Any other outcome blocks intake. Separate read-only role receives by SHA, verifies and unpacks. Capture SHA, run URL, role identities and duplicate rejection. Until observed, the no-overwrite implementation is tested only locally/mocked, not live.
5. No real scientist uploads with these OIDC roles; they are not local CLI roles. A later private controlled intake with distinct temporary upload identity/prefix (or reviewed presigned URL), approved data handling and size test is required. Keep ordinary inbox objects unchanged. The HDF/DICOM rejection is not comprehensive PHI detection; GitHub accepts only the pinned synthetic fixture.

## References
- https://docs.aws.amazon.com/IAM/latest/UserGuide/reference_policies_iam-condition-keys.html
- https://docs.aws.amazon.com/AmazonS3/latest/userguide/conditional-writes-enforce.html
- https://docs.github.com/en/actions/how-tos/secure-your-work/security-harden-deployments/oidc-in-aws
