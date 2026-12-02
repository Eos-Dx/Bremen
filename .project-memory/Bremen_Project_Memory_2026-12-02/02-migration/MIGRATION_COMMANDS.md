# Migration command catalogue — historical patterns

These are English annotated reconstructions of commands actually used or proposed in the transcript. They are **not an automatic migration script**. Use the raw source for exact historical command lines and outputs. Replace placeholders using live approved configuration, and run only the relevant command on the correct host. AWS writes, Docker replacements and DNS changes require authorization. Do not execute the whole document.

## 1. Discover image and inspect current container (read-only)

```bash
aws ecr describe-images --region "$AWS_REGION" --repository-name "$ECR_REPO" \
  --image-ids "imageTag=$GIT_SHA" \
  --query 'imageDetails[0].{digest:imageDigest,tags:imageTags,pushed:imagePushedAt}' --output json
docker image inspect "$IMAGE_REF" --format '{{json .RepoDigests}}'
docker ps --filter "name=$CONTAINER"
docker inspect "$CONTAINER" --format '{{range .Mounts}}{{println .Source "->" .Destination}}{{end}}'
docker inspect "$CONTAINER" --format '{{.HostConfig.RestartPolicy.Name}}'
curl -fsS "http://127.0.0.1:$PORT/health"
```

Historical region eu-west-2, repo `in_vivo/bremen`; do not reuse historical digests as current targets. Historical recovery test used `sudo systemctl restart docker` (disruptive to all containers) and verified `unless-stopped` plus health. Do not run on current production without change approval.

## 2. ECR authentication and candidate image pull (changes local state)

```bash
aws ecr get-login-password --region "$AWS_REGION" |
  docker login --username AWS --password-stdin "$ECR_REGISTRY"
docker pull "$IMAGE_REF"  # complete registry/repo@sha256:<64 hex>
docker image inspect "$IMAGE_REF" --format '{{json .RepoDigests}}'
```

Historical credentials file was mounted read-only. Do not print credentials. Same user must run login/pull. Prefer short-lived role credentials where available.

## 3. Historical isolated candidate setup (mutating; do not replay automatically)

```bash
# Proposed variables must be populated from reviewed existing deployment configuration.
# HOST_STAGE and HOST_CACHE must be distinct from active production directories.
sudo mkdir -p "$HOST_STAGE" "$HOST_CACHE"
sudo chown root:bremen-data "$HOST_STAGE" "$HOST_CACHE"
sudo chmod 2770 "$HOST_STAGE" "$HOST_CACHE"
DATA_GID="$(getent group bremen-data | cut -d: -f3)"
# The historical additional group was 992; verify its current meaning before using it.
docker run -d --name "$CANDIDATE" --group-add "$DATA_GID" \
  --env-file "$REVIEWED_ENV_FILE" \
  -e "BREMEN_MODEL_CATALOG_URI=$CANARY_CATALOG_URI" \
  -e "AWS_REGION=$AWS_REGION" -e "AWS_DEFAULT_REGION=$AWS_REGION" \
  -e AWS_SHARED_CREDENTIALS_FILE=/run/secrets/aws/credentials \
  -e BREMEN_MODEL_STAGING_DIR=/var/lib/bremen/model-staging \
  -e BREMEN_RELEASE_CACHE_ROOT=/var/lib/bremen/release-cache \
  -v "$HOST_CREDENTIALS:/run/secrets/aws/credentials:ro" \
  -v "$HOST_STAGE:/var/lib/bremen/model-staging" \
  -v "$HOST_CACHE:/var/lib/bremen/release-cache" \
  -p "127.0.0.1:$CANDIDATE_PORT:8080" "$IMAGE_REF"
```

The original commands also removed an old candidate with `docker rm -f`; intentionally omitted here to prevent accidental data loss. Inspect environment allowlist only; avoid printing full `docker inspect` or env-file. Do not reuse production credentials for untrusted releases.

## 4. Manifest-first release publication (historical, not race-safe)

```bash
jq '{release_id, count: ((.files + .golden_tests)|length), total_bytes: ([.files[].size_bytes,.golden_tests[].size_bytes]|add), environments}' manifest.json
shasum -a 256 manifest.json
jq -r '(.files + .golden_tests)[].s3_key | split("/")[:2] | join("/")' manifest.json | sort -u
# Historical upload loop, preserved as evidence only. DO NOT use as a new publisher.
# jq -r '(.files + .golden_tests)[] | [.relative_path,.s3_key] | @tsv' manifest.json |
# while IFS=$'\t' read -r rel key; do
#   aws s3 cp "$rel" "s3://$BUCKET/$key" --region "$AWS_REGION" --only-show-errors || exit 1
# done
```

Use the new local preflight helper and approved immutable publisher instead. Compare declared and observed keys, sizes, hashes. For empty S3 prefixes normalize missing `Contents` to `[]` and use pagination. Source lines 746–910, 2287–2408.

## 5. Trusted manifest and catalog copy (historical separate writes)

Upload exact release manifest bytes into `<catalog>/canary/releases/<release_id>/manifest.json`, read back and check SHA-256. Read existing model manifest, patch only `runtime_release`, preserve remaining fields. The local-only helper `prepare_catalog_pointer.py` reproduces the patch without changing AWS. Upload patched catalog manifest only to explicitly authorized isolated canary catalog. Production discovery must not see the candidate unintentionally. Verify actual discovery semantics in current code before trusting nested paths. Historical examples: lines 912–1147, 1477–1568, 2410–2492.

## 6. Runtime qualification (can change cache / execute golden tests)

```python
import os
from bremen.platform.models.discovery import discover_models
from bremen.platform.models.release_cache import ReleaseCache
r = discover_models(os.environ['BREMEN_MODEL_CATALOG_URI'])
entry = next(e for e in r.entries if e.model_id == model_id)
x = ReleaseCache().install(entry)
print(x.release_id, x.model_id, x.manifest_sha256)
```

Run in a verified isolated candidate container, never in production just to probe. Read READY and main/aux Python paths **inside** container. B1 demonstrated warm reuse after restart. Existing `ReleaseCache` can reuse READY without running golden tests. `06-scripts/reference/inspect_runtime.sh` is read-only; it does not call install.

## 7. API compatibility and cutover

Historical DevTools used `sessionStorage.getItem('bremen_access_token')` for authorized fetch calls. Do not print token; use reviewed API client and approved fixtures. GET models and H5 catalog; resolve fresh source_id, POST job, poll, GET report; test Aramina patient_id and side. Compare old/new with same immutable source identity, not display name or stale UUID. See checkpoint for endpoint inventory. DNS and HTTPS changes not evidenced in transcript; preserve rollback until approved acceptance.
