# Migration audit — App Runner to Lightsail

## Evidence and timeline

Source: `../audit/raw/migration-transcript-original.txt` (6,032 lines). Line numbers below refer to this exact preserved file. It begins mid-session, not at project inception. No final DNS change or full post-cutover production verification is present in this source. The separate December OBS-007 request reports that Lightsail is now production; obtain current operational evidence before declaring migration complete in an audit.

| Transcript lines | Step | Recorded evidence / limits |
|---|---|---|
| 1–44 | Transfer auth configuration and tunnel | Login API returned a token fragment; UI and catalog reported working. Do not repeat token disclosure. |
| 45–91 | Rename test container and restart Docker daemon | `bremen`, loopback 8080, `unless-stopped`, `/health` returned `model_ready=true` on Oct 26. This tests recovery, not image upgrade. |
| 92–388 | Verify PR0174 image, run side-by-side candidate | PR #237 reported merged; ECR tag/digest evidence distinguishes old `905c725...` from `0fa8d65...`. Candidate uses separate mounts, loopback 8081; health and five legacy catalog entries observed. Initial pull failed due to missing final `a` in digest, then root/user ECR credential mismatch; corrected digest pull and RepoDigests succeeded. sklearn 1.9.0/1.9.1 warnings were legacy compatibility evidence. |
| 391–1149 | B1 canary publication and cold install | Actual Linux bundle, 24 declared payload objects, 105,617,821 bytes, exact key-set diff, manifest byte hash, isolated canary catalog and `RELEASE_READY`. |
| 1151–1291 | B1 real job and warm restart | UI success reported, READY persisted and WARM_READY returned same digest; cache ~476 MB. UI score rounded; not a replacement for exact golden fixtures. |
| 1292–1768 | B2 canary | 79 objects / 320,832,139 bytes; exact key set, manifest SHA, cold READY, main/aux Python 3.13.17; ~1.6 GB. Host-side symlink test falsely showed missing main env; in-container check confirmed. Successful UI jobs described; failure codes of other screenshots not established. |
| 1770–2165 | B3 canary | 79 / 322,764,306 bytes; SHA/keys, READY, main/aux Python and ~1.6 GB. UI success reported; different input from golden case explains different score. |
| 2167–2786 | A1 canary and HTTP troubleshooting | Actual payload prefix uses release ID, not model ID. 79 / 318,758,813 bytes, READY, aux, HTTP job and report. Control Room omitted required patient/side fields; 400 `ARAMINA_INVALID_REQUEST` was pre-Worker validation. |
| 2790–3320 | A2 canary | Five entries available, READY, A2 specific completed job with report available. Some `SOURCE_ERROR` pre-runtime failures; opaque source IDs must be refreshed after restart. See exact manifest and historical hashes in checkpoint. |
| 3321–3574 | Proposed per-model promotion and CI/CD | B1 trusted production manifest preparation discussed; publication and promotion not equivalent. Separate release pipeline and three planned PRs; no completed production cutover inferred from proposal. |
| 3575–5158 | Self-service design | Reference Builder selected, ML source contract and dependency bindings, CLI/agent workflow. Alternative producer-owned bundles and OCI considered, not selected. Draft schemas/CLI commands are proposals. |
| 5159–5650 | Scientific feature library review | Separate feature contracts, preprocessing relationships and scientific semantics discussed. No silent dependency substitution. |
| 5650–6032 | Infrastructure and compatibility preparation | Two loopback containers, App Runner DNS, no Lightsail static IP/reverse proxy/TLS in historical snapshot; candidate cache ~6.9 GB; login 200 and catalog equality 5/5 across both servers. Full endpoint regression and DNS change still pending at source end. |

## Final historical topology versus reported current topology

Historical: public hostname → App Runner; Lightsail `bremen:8080` (old) and `bremen-candidate:8081` (canary), both loopback; SSH tunnels for inspection. Candidate cache and staging on independent persistent host mounts. No public Lightsail ingress shown in transcript.

Reported December production (OBS-007 lines 45–97): Lightsail Amazon Linux 2023 x86_64, eu-west-2 / eu-west-2a, medium_3_0, 2 vCPU / 4 GB nominal / 80 GB SSD, Docker 25.0.14, cgroup v2, container `bremen-candidate`, port 8081 loopback, public hostname unchanged; no explicit Docker CPU/RAM limits. Central EC2 monitoring via VPC peering, mTLS Node Exporter and textfile collector. Confirm actual current values with approved read-only operations.

## Lessons learned and controls

1. Never copy a truncated digest; resolve from ECR and verify pulled RepoDigests. ECR login and Docker pull must use the same Docker credential context.
2. `KeyCount` was null in an AWS CLI query; `length(Contents)` failed for empty prefix. Normalize `Contents // []` and paginate. Compare exact keys and per-object bytes/hash, not just total size. Historical upload used `aws s3 cp` after an emptiness check; that is not race-safe immutability. Future tooling must use conditional create and verify conflicts.
3. Distinguish release ID, model ID and catalog directory. Manifest bytes are hashed; never rewrite generated manifest. Only `files + golden_tests` payload, not arbitrary venv files.
4. READY and health are readiness indicators; verify real inference, report and expected failures. Warm reuse is not a new golden run.
5. Avoid raw tokens, full environment dumps, patient-linked IDs and raw exceptions in operational logs. Use known fixtures and authorized access; do not execute real patient cases merely to test observability.
6. Existing process-local jobs/reports may not survive replacement. Assess durable reports and migration policy, drain and preserve rollback. DNS cutover requires real TLS, auth, contract and recovery evidence.

## Audit evidence still required

Current image tag/digest and git commit; actual deployment definition and mount settings; DNS and TLS certificate; confirmed current prod catalog refs for five models; current resource/concurrency configuration; API contract regression evidence after cutover; App Runner retirement or retained rollback; backup/recovery evidence; final change approvals. The present archive is historical evidence, not a signed production change record.
