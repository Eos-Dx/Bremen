"""Automatic resolution of release build inputs (feature library + input reader).

Model-agnostic.  The release's input feature contract comes from the exact
MLflow model version's Training Output Contract (``features.feature_set``,
resolved and hash-pinned by the resolve stage).  The build inputs a release
needs beyond the TOC (the release-bound extractor wheel, its pins and the
optional IR-08 ``input_reader`` declaration) are resolved from the private
**extractor registry**, keyed by that contract, instead of being copied by
hand into ``feature_libraries/<release_id>/`` for every release::

    $XRD_PRIVATE_STORE/extractor_registry/<contract_identity>/<entry_sha256>/
        ENTRY.json             xrd.extractor-registry-entry.v1: contract, entry_version,
                               sha256 of every file below; entry_sha256 = sha256(ENTRY.json)
        feature_library.json   bremen.release-feature-library-input.v1
        <wheel>.whl            the accepted extractor wheel (sha256 in the declaration)
        input_reader.json      optional, xrd.input-reader-input.v1 (binds a reference
                               in input_references/<sha>/, which never moves)

Entries are immutable and content-addressed: the directory name must equal the
SHA-256 of its ``ENTRY.json`` and every file must match the digest listed
there, so an in-place edit or a swapped wheel blocks the build.  A contract
resolves automatically only while it has exactly one entry: registering a
different extractor under an existing contract never silently replaces the
one earlier releases were built with (a changed extractor needs a new feature
contract version, or an explicit per-release input).  The resolved
``entry_sha256`` is recorded in the release's build provenance.

An extractor is registered once (by its owner, after acceptance); every model
version whose TOC declares that contract then resolves it automatically.  An
explicit per-release input directory, when present, still takes precedence
(backward compatible).  Staging copies the registry files into the per-release
input directory and verifies each SHA-256; the existing loaders then verify
the declarations, the wheel and the bound reference exactly as before.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

from bremen.release_pipeline.context import read_json, sha256_file
from bremen.release_pipeline.errors import StageBlocked

__all__ = ["ENTRY_SCHEMA", "REGISTRY_DIRNAME", "registry_dir", "resolve_release_inputs"]

REGISTRY_DIRNAME = "extractor_registry"
ENTRY_SCHEMA = "xrd.extractor-registry-entry.v1"
ENTRY_FILENAME = "ENTRY.json"
FEATURE_LIBRARY_FILENAME = "feature_library.json"
INPUT_READER_FILENAME = "input_reader.json"


def registry_dir(store: Path, feature_set: str) -> Path:
    from bremen.platform.research.release_env_extraction import contract_identity

    return store / REGISTRY_DIRNAME / contract_identity(feature_set)


def _blocked(reason: str) -> StageBlocked:
    return StageBlocked("RELEASE_INPUTS_INVALID", reason)


def resolve_release_inputs(store: Path, release_dir: Path, feature_set: str) -> dict[str, Any]:
    """Make ``release_dir`` hold this release's build inputs; return provenance.

    * ``release_dir`` already declares a feature library -> used as is
      (``source: release_input``).
    * otherwise, a registry entry for ``feature_set`` -> staged into
      ``release_dir`` with every file SHA-256 verified (``source: extractor_registry``).
    * otherwise -> nothing staged (``source: none``); the build decides whether
      the contract needs an extractor (``FEATURE_LIBRARY_REQUIRED``).
    """
    if (release_dir / FEATURE_LIBRARY_FILENAME).is_file():
        return {"source": "release_input", "files": _digests(release_dir)}
    contract_dir = registry_dir(store, feature_set)
    entries = sorted(p for p in contract_dir.iterdir() if p.is_dir()) if contract_dir.is_dir() else []
    if not entries:
        return {"source": "none", "registry_contract": contract_dir.name}
    if len(entries) > 1:
        raise StageBlocked("EXTRACTOR_REGISTRY_AMBIGUOUS",
                           f"{len(entries)} registry entries for one feature contract; an extractor is never "
                           "replaced silently (use a new contract version or an explicit release input)")
    entry = entries[0]
    manifest_path = entry / ENTRY_FILENAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise _blocked("registry entry has no ENTRY.json")
    entry_sha256 = sha256_file(manifest_path)
    if entry.name != entry_sha256:
        raise _blocked("registry entry directory name differs from sha256(ENTRY.json) (entry modified)")
    try:
        record = read_json(manifest_path)
    except Exception:  # noqa: BLE001 - categorised refusal
        raise _blocked("ENTRY.json unreadable") from None
    listed = record.get("files") if isinstance(record, dict) else None
    if (record.get("schema") != ENTRY_SCHEMA or record.get("feature_contract") != feature_set
            or not isinstance(listed, dict) or not isinstance(record.get("entry_version"), int)):
        raise _blocked("ENTRY.json schema, contract or entry_version")
    present = {p.name for p in entry.iterdir() if p.name != ENTRY_FILENAME}
    if present != set(listed):
        raise _blocked("registry entry files differ from ENTRY.json")
    declaration = entry / FEATURE_LIBRARY_FILENAME
    if FEATURE_LIBRARY_FILENAME not in listed:
        raise _blocked("registry entry declares no feature_library.json")
    try:
        spec = read_json(declaration)
    except Exception:  # noqa: BLE001 - categorised refusal
        raise _blocked("registry feature_library.json unreadable") from None
    wheel_name = spec.get("wheel_filename") if isinstance(spec, dict) else None
    if not isinstance(wheel_name, str) or "/" in wheel_name or ".." in wheel_name or not wheel_name.endswith(".whl"):
        raise _blocked("registry wheel_filename")
    if spec.get("contract") != feature_set:
        raise _blocked("registry entry declares a different feature contract")
    names = sorted(listed)
    if wheel_name not in listed:
        raise _blocked("registry entry does not list the declared wheel")
    release_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    staged = {}
    for name in names:
        source = entry / name
        if not source.is_file() or source.is_symlink():
            raise _blocked(f"registry file missing: {name}")
        digest = sha256_file(source)
        target = release_dir / name
        shutil.copyfile(source, target)
        if sha256_file(target) != digest:
            raise _blocked(f"{name} changed while staging")
        if digest != listed.get(name):
            raise _blocked(f"{name} differs from its ENTRY.json digest (entry modified)")
        staged[name] = digest
    if staged[wheel_name] != spec.get("wheel_sha256"):
        raise _blocked("registry wheel sha256 differs from its declaration")
    return {"source": "extractor_registry", "registry_contract": contract_dir.name,
            "entry_sha256": entry_sha256, "entry_version": record["entry_version"], "files": staged}


def _digests(directory: Path) -> dict[str, str]:
    return {p.name: sha256_file(p) for p in sorted(directory.iterdir()) if p.is_file()}
