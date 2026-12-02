# Script inventory and safety classifications

| Path | Provenance | Status |
|---|---|---|
| `reference/inspect_runtime.sh` | Reconstructed from historical Docker inspect/health commands | Read-only local host probe; no secrets or full env dumps |
| `reference/prepare_catalog_pointer.py` | Reconstructed from historical jq patch | Local-only; creates a new output file; no AWS writes; exact manifest SHA |
| `experimental/release_payload.py` | New manifest-driven supplemental helper | Local plan by default; optional S3 verification or explicitly gated conditional publication of payload only; not integrated with actual schema validator |
| `retired/bremen_model_upload.py` | Original prior generated script, byte-preserved | DO NOT USE for Bremen release publication; custom draft schema incompatible with Harness |
| `../02-migration/MIGRATION_COMMANDS.md` | Parameterized historical command patterns | Manual reference; some commands mutate state and require authorization |
| `../audit/raw/migration-transcript-original.txt` | Original raw source | Exact historical shell/DevTools/Python snippets and outputs; not a runnable script; restricted access |

New helpers do not install dependencies automatically. Python 3.10+; `boto3` only for S3 subcommands. The package does not contain scripts that were merely named in the transcript but not supplied as complete files. Obtain the canonical repository versions before implementation. Prefer existing Reference Builder / schema / publish tooling if already available. No automatic promotion, Docker restart, DNS change, migration, deletion or patient processing is performed by these helpers. Test report is in `../audit/LOCAL_VALIDATION.md`.

Examples (local only):

```bash
python3 06-scripts/experimental/release_payload.py plan --manifest /path/to/release/manifest.json
python3 06-scripts/reference/prepare_catalog_pointer.py --release-manifest /path/to/release/manifest.json --catalog-manifest /path/to/model/manifest.json --manifest-key '<approved-canary-prefix>/releases/<release_id>/manifest.json' --out /tmp/candidate-catalog.json
```

Read-only S3 verification: `release_payload.py verify-s3 --manifest ... --bucket matur-misc-uk --region eu-west-2`. Requires approved AWS identity, downloads declared bytes to hash them without writing files. Optional `publish` requires `--apply` and `--expected-manifest-sha256`; each object is conditionally created (single PUT, maximum 5 GiB/object; large bundles use existing supported publisher), identical existing objects reused, conflicting bytes refused, and final key set/size/hash verified. Partial publication can occur if a network/error/concurrent writer intervenes; rerun verification or approved resume, never delete automatically. It does not publish manifest or catalog, validate scientific results, or establish IAM authorization. Schema validation using real Harness/Builder remains mandatory before any AWS write. No live AWS calls have been tested here.
