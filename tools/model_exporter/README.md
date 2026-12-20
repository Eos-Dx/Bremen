# Bremen Model Exporter 0.1.0 — self-service source intake pilot

**Status:** working source ZIP exporter/intake CLI and stand-alone candidate builder, not yet a production deployment workflow. It makes no changes to existing Bremen releases or the model registry. No clinical data or real model weights are included.

## Start here (Mac/Linux, Python 3.11+)

From the Bremen repository, enter `tools/model_exporter`. Install in a separate developer virtualenv; no change to the Bremen runtime. Use a fresh output directory each time.

```bash
python3 -m bremen_exporter --help
python3 -m unittest discover -s tests -v
python3 -m bremen_exporter doctor examples/scientific-project
python3 -m bremen_exporter pack examples/scientific-project /tmp/bremen-demo-source.zip
python3 -m bremen_exporter verify /tmp/bremen-demo-source.zip
```

The archive output must not already exist and must be outside the input project. No package installation or AWS credentials are needed for packing/verification. Optional installation into an existing local venv: `python -m pip install --no-build-isolation .` (setuptools and wheel must already be present); then use `bremen-exporter` in place of `python3 -m bremen_exporter`.

## For an ML engineer (Slava): offline preparation only

The scientist owns all scientific modules, custom classes, model artifacts, configuration, dependency versions, feature/preprocessing metadata, and expected results. Preserve the project's import layout, especially class module paths recorded inside serialized artifacts. Do not run pickle/joblib from untrusted sources. The tool neither infers missing imports nor repairs them.

1. Start in `tools/model_exporter`. Make your existing inference project installable with its own `pyproject.toml`; do not copy the training venv. Include private Python modules either in the project or as compatible wheels.
2. Create an explicit descriptor (it does not overwrite existing files):

```bash
python3 -m bremen_exporter init /path/to/scientific-project \
  --model-id my-new-model --release-id my-new-model-v1 --version 1.0.0
```

3. Edit `bremen-source.json` to name the actual package directory, artifact, module:function entrypoint, model-owned smoke test, config directory, golden tests, explicit include paths and exact dependency files. Include all approved files required for inference; omit training datasets, credentials, venvs, caches and unrelated files. Review the included paths for confidential data; name-based secret heuristics are not a general secret scanner.
4. Record the exact inference dependency closure from the working environment (not a newly resolved version range). A pip freeze is a useful starting point, but may include irrelevant development packages, editable installs or VCS paths. Review it; convert private dependencies into wheels. The candidate builder accepts one-line package==version entries with optional SHA-256 hashes, no URLs, editable installs, or markers. Each environment gets a separate complete list. Use hashes from the actual target-compatible wheels when known.

```bash
python3 -m bremen_exporter doctor /path/to/scientific-project
python3 -m bremen_exporter pack /path/to/scientific-project "$HOME/Downloads/my-model-source.zip"
python3 -m bremen_exporter verify "$HOME/Downloads/my-model-source.zip"
```

The descriptor `bremen.scientific-source.v1` is a **pilot intake schema**, not the canonical Bremen release format. Stage C may require a schema revision mapped to the existing IR-03 builder/worker contracts. Every local and archive intake path rejects common H5/HDF/DICOM extensions and recognizable signatures, including renamed files. These are guardrails, not comprehensive PHI or secret detection; opaque/nested payloads cannot be certified patient-data-free.

The ZIP holds the original relative paths plus a file inventory with sizes and SHA-256 values. The exporter validates filenames, detects common secret paths, checks Python syntax and archive integrity, and streams large files. It intentionally does not run imports, deserialize weights or execute inference on the upload path. Max ZIP size and uncompressed payload roughly 4 GiB; stored ZIP, no splitting. ZIPs around 1 GB are supported by design; only small demonstration bundles have been tested.

## Legacy operator-local route (not the GitHub pilot)

This route is retained for backward compatibility; PR0180 does not authorize any real model upload or credential issuance. Only an operator with separately approved access may use it. Use an existing authorized AWS SSO/CLI session. **Never paste access keys into the model ZIP or GitHub secrets.** No Bremen username/password is used.

```bash
aws sts get-caller-identity
python3 -m bremen_exporter submit "$HOME/Downloads/my-model-source.zip"
# Optional: append --profile YOUR_EXISTING_SSO_PROFILE
```

Default region/bucket: eu-west-2 / matur-misc-uk.
Exact destination: `s3://matur-misc-uk/bremen/self-service/inbox/<archive-sha256>/scientific-package.zip`.
The submission does a local snapshot + full verification, then conditional PutObject with the archive SHA-256 checksum. It fails if the object already exists rather than replacing it. The returned SHA is the handoff for intake. It is not a release ID or a signature. Requires AWS CLI v2 supporting `s3api put-object --if-none-match`. The upload temporarily needs an extra copy of the ZIP on local disk. No multipart support in this MVP.

An authorized reader can fetch by the exact digest:

```bash
python3 -m bremen_exporter receive SHA_FROM_SUBMIT /tmp/received-source.zip
python3 -m bremen_exporter unpack /tmp/received-source.zip /tmp/source-restored --sha256 SHA_FROM_SUBMIT
```

No package code is executed by intake. An object may contain confidential data; use only approved storage, accounts, and access roles.

## GitHub Actions and AWS roles

See [AWS_SETUP.md](AWS_SETUP.md). The three repository workflows are:
- **bremen-model-exporter-ci.yml**: credential-free PR/push CI, lint, synthetic tests and Linux candidate build.
- **bremen-model-source-submit.yml**: sole manual entry, data-free OIDC probe or separately approved main-only synthetic roundtrip. It packs only the exact reviewed synthetic fixture, then uses `--pilot` and tests duplicate conditional PUT rejection.
- **bremen-model-source-intake.yml**: callable only by the main submit workflow; separate read-only identity, validates caller and digest, receives/verifies/unpacks the synthetic archive; never executes scientific code.

Pilot mode requires exact fixture content (except the run-specific release ID), a bounded 1 MiB ZIP/payload, and fixed bucket/region/prefix `bremen/self-service/pilot-inbox/`. It cannot use the ordinary inbox. No GitHub-hosted real package intake, arbitrary SHA dispatch, artifact upload or activation. The existing role permissions must be narrowed and live OIDC probes authorized before pilot dispatch. Real scientist upload, controlled private runner and canonical builder integration require separate approval.

## Candidate assembly on the target system

Use an approved build host/container that matches Bremen's CPython 3.13/Linux amd64 runtime, including OS/native library compatibility. Use a clean disposable environment with no production credentials, secrets or host mounts. Review source and dependencies first; build backends and smoke tests execute model-controlled code. The command does not claim to sandbox arbitrary code. Install the reviewed build backend specified in the input pyproject (e.g. setuptools/wheel or Hatchling) into the builder environment beforehand. The candidate builder uses pip wheel --no-build-isolation intentionally and does not auto-install arbitrary build backends.

```bash
python -m bremen_exporter build /path/to/approved-source.zip /path/to/new-candidate --sha256 SHA_FROM_SUBMIT
```

For the included synthetic demo, all dependencies are already available as a tiny universal wheel in vendor/. If a vendor/ directory is included, it must contain a complete compatible wheel closure for all environments; pip is run with no index for collection. Without vendor/, pip downloads exact pins from its public default index (private-index configuration is not supported in this MVP). No source builds for third-party dependencies. Dependency pins are checked against actual wheel metadata; selected wheel hashes form the output lock. The builder creates disposable venvs, installs offline with hashes, checks dependency closure (pip check), imports the declared entrypoint, and invokes the model-owned smoke function. An example smoke function is in src/demo_science/inference.py.

The proposed smoke signature is:
```python
def smoke(artifact_path, configs_dir, golden_dir, aux_interpreters):
    # Compare actual inference with independently frozen expected output.
    # aux_interpreters maps aux version names to executable Paths.
    return True  # only if the real asserted checks passed
```

For a real model, implement actual contract and numerical checks with approved tolerances. The demo is synthetic arithmetic, not a clinical validation. The descriptor's entrypoint is checked as callable; it is NOT yet the Bremen Worker entrypoint contract.

Output:

```text
candidate/
  plugin/*.whl
  model/<artifact>
  configs/
  golden_tests/
  requirements/main.lock
  requirements/aux-<name>.lock     # optional
  wheelhouse/main/*.whl
  wheelhouse/aux/<name>/*.whl      # optional
  candidate.json
```

The output is a **candidate**, not a normative bremen.inference-release.v1 manifest. The existing Bremen builder still needs to bind its protocol/plugin entrypoint, scientific feature library wheel, scientific metadata, release/provenance fields and S3 object roles to the actual schema, validate with Bremen's real validator, and qualify via ReleaseCache/Worker golden tests. Only then can a separate reviewed workflow publish and activate it in canary. No runtime catalog changes here.

See `examples/bremen-current-main.reference.lock` (if present) for the historical main stack extracted from the supplied S3 output. It is informational, not automatically imposed on new models. Example artifact names/IDs are synthetic and should NOT be used to rename a deployed artifact.

## Operational limitations

- The bundle format is an intake contract, not an alternative Bremen runtime protocol.
- SHA-256 proves byte integrity relative to a trusted digest, not authorization, source trust, medical accuracy or code safety.
- For full reproducibility, approve exact builder image digest, Python patch version, build backend versions, feature/preprocessing artifacts and wheel hashes. Candidate build only enforces Linux amd64 CPython 3.13 major/minor; production native library compatibility is a further gate.
- See TEST_REPORT.md for current PR evidence. The public CLI refuses to build on a non-target interpreter. Byte determinism is tested within a target platform; Windows ZIP OS metadata may differ. GitHub-hosted workflow execution remains unverified.
- No AWS roles, credentials, objects, GitHub repos, releases, or catalog entries were created by this kit's author.
