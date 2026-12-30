"""XRD production model serving: the production (and engineering-fixture) catalog.

Research is the pre-production environment. A qualified research release is promoted by the release
controller under the owner's standing policy (signed ``xrd.production-promotion-record.v1``) and projected,
write-once, into a dedicated production catalog prefix by ``production-catalog-sync``
(:mod:`bremen.release_pipeline.production_promotion`). This module SERVES that catalog. It is the research
catalog (:class:`ResearchCatalog`: same discovery rules, same release cache, same Model Runner), plus:

- **admission**: an entry is served only if the pointer's signed promotion record verifies against Bremen's
  own trust anchor (namespace per tier) and is bound to exactly that entry's release digest, version and
  model id. Expiry and revocation are re-checked on every request, not only at discovery;
- **version stability**: one pointer per logical model id. When admission of a just-switched pointer fails
  only because the pointer moved during the read (binding mismatch), the previously admitted version keeps
  serving until the next discovery;
- **its own cache protection key** (``xrd-production`` / ``xrd-engineering``): it never overwrites the
  research or MRI-triage entries of the release cache's eviction protection.

Two tiers, isolated by catalog prefix, trust anchor, signing namespace, record environment and data origin:
``production`` (empirical only) and ``engineering`` (synthetic fixture only, ENGINEERING_TEST_ONLY). The
MRI-triage registry, its catalog and its routes are not touched. Serving is not clinical-use approval.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bremen.platform.models.registry import ModelRegistry, RegistryModelEntry
from bremen.platform.models.research import (
    ENV_PRODUCTION_CATALOG_URI,
    ENV_RESEARCH_CATALOG_URI,
    RESEARCH_WORKFLOW_IDS,
    ResearchCatalog,
    ResearchCatalogError,
    _prefix_of,
)

_log = logging.getLogger(__name__)

PRODUCTION, ENGINEERING = "production", "engineering"
TIER_ENV = {  # catalog URI, trust anchor (allowed_signers), revocation list (optional), API users
    PRODUCTION: ("BREMEN_XRD_PRODUCTION_CATALOG_URI", "BREMEN_XRD_PROMOTION_ALLOWED_SIGNERS",
                 "BREMEN_XRD_PROMOTION_REVOKED", "BREMEN_XRD_PRODUCTION_USERS"),
    ENGINEERING: ("BREMEN_XRD_ENGINEERING_CATALOG_URI", "BREMEN_XRD_ENGINEERING_ALLOWED_SIGNERS",
                  "BREMEN_XRD_ENGINEERING_REVOKED", "BREMEN_XRD_ENGINEERING_USERS"),
}
# Inline trust anchor (additive alternative to the anchor file): ``allowed_signers`` lines, public keys only.
# The container takes no extra mounts, so the host CD passes the anchor through its allowlisted root-owned
# runtime env file. Every line must name exactly the tier's own signing namespace.
TIER_TRUST_ENV = {PRODUCTION: "BREMEN_XRD_PROMOTION_TRUST", ENGINEERING: "BREMEN_XRD_ENGINEERING_PROMOTION_TRUST"}
_TRUST_LINE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9@._+-]{0,127} namespaces="([a-z0-9-]+)" ssh-ed25519 [A-Za-z0-9+/]{68}$')
MAX_RECORD_BYTES = 65536


def _now() -> datetime:
    return datetime.now(UTC)


@dataclass
class ProductionXrdCatalog(ResearchCatalog):
    tier: str = PRODUCTION
    allowed_signers: str = ""
    revoked_file: str | None = None
    now: Callable[[], datetime] = _now
    verify: Callable[..., bool] | None = None  # test seam; default ssh-keygen verification
    ready: Callable[[str], bool] | None = None  # test seam; default: the release cache's READY marker
    _served: dict[str, tuple[RegistryModelEntry, dict[str, Any]]] = field(default_factory=dict, init=False)
    _candidates: dict[str, tuple[RegistryModelEntry, dict[str, Any]]] = field(default_factory=dict, init=False)
    _admission_rejected: int = field(default=0, init=False)
    _serve_lock: threading.RLock = field(default_factory=threading.RLock, init=False)

    # -- S3 ------------------------------------------------------------------------------------------------
    def _client(self) -> Any:
        if self.s3_client is None:
            from boto3 import client as _s3_client_builder

            self.s3_client = _s3_client_builder("s3")
        return self.s3_client

    def _get(self, key: str, limit: int | None = None) -> bytes | None:
        bucket, _ = _prefix_of(self.catalog_uri)
        try:
            body = self._client().get_object(Bucket=bucket, Key=key)["Body"].read()
        except Exception:  # noqa: BLE001 - missing or unreadable: not admitted, never surfaced
            return None
        return None if limit is not None and len(body) > limit else body

    # -- revocation and validity ------------------------------------------------------------------------------
    def revoked(self) -> frozenset[str] | None:
        """Revoked record digests; ``None`` (= admit nothing) when the configured list is unreadable."""
        if not self.revoked_file:
            return frozenset()
        try:
            lines = Path(self.revoked_file).read_text(encoding="utf-8").split()
        except OSError:
            return None
        return frozenset(x.strip() for x in lines if x.strip())

    def _still_valid(self, promo: Mapping[str, Any]) -> bool:
        revoked = self.revoked()
        if revoked is None or promo["record_sha256"] in revoked:
            return False
        try:
            expires = datetime.fromisoformat(str(promo["expires_at"]))
        except ValueError:
            return False
        return self.now() < expires

    # -- admission --------------------------------------------------------------------------------------------
    def _admit(self, entry: RegistryModelEntry) -> tuple[dict[str, Any] | None, str]:
        from bremen.release_pipeline.errors import StageError
        from bremen.release_pipeline.production_promotion import (
            RECORDS_DIR,
            admit_pointer,
            ssh_verify,
        )

        if not self.allowed_signers or not Path(self.allowed_signers).is_file():
            return None, "trust_anchor_missing"
        revoked = self.revoked()
        if revoked is None:
            return None, "revocation_list_unreadable"
        _, prefix = _prefix_of(self.catalog_uri)
        raw = self._get(f"{prefix}xrd-{entry.model_id}/manifest.json", MAX_RECORD_BYTES)
        try:
            pointer = json.loads(raw) if raw is not None else None
        except ValueError:
            pointer = None
        if not isinstance(pointer, dict) or not isinstance(pointer.get("promotion"), dict):
            return None, "not_promoted"
        record_key = str(pointer["promotion"].get("record_key") or "")
        if not record_key.startswith(f"{prefix}{RECORDS_DIR}/") or ".." in record_key.split("/"):
            return None, "record_key_invalid"
        record, sig = self._get(record_key, MAX_RECORD_BYTES), self._get(record_key + ".sig", MAX_RECORD_BYTES)
        if record is None or sig is None:
            return None, "record_missing"
        try:
            rec = admit_pointer(pointer, record, sig, allowed_signers=Path(self.allowed_signers), now=self.now(),
                                revoked=revoked, verify=self.verify or ssh_verify, tier=self.tier)
        except StageError as exc:
            return None, exc.reason_code.lower()
        rr = entry.get_runtime_release() or {}
        if (rr.get("manifest_sha256") != rec["manifest_sha256"] or rr.get("release_id") != rec["release_id"]
                or str(entry.model_version) != str(rec["version"])):
            return None, "binding_mismatch"  # pointer moved between listing and read
        return {
            "tier": self.tier, "record_sha256": rec["_sha256"], "record_key": record_key,
            "model_version": str(rec["version"]), "release_id": rec["release_id"],
            "manifest_sha256": rec["manifest_sha256"], "intended_use": rec["intended_use"],
            "promoted_by": rec["promoted_by"], "promoted_at": rec["issued_at"], "expires_at": rec["expires_at"],
            "policy_id": rec["policy_id"], "data_origin": rec["data_origin"],
            "clinical_authorization": rec["clinical_authorization"] is not None,
            "previous": pointer["promotion"].get("previous"),
        }, "admitted"

    def _discover(self) -> ModelRegistry:
        """Admit what the S3 pointers name (independent verification), then decide what is SERVED.

        Activation on this host is two-phase. A newly admitted version that replaces a served one becomes a
        CANDIDATE: the served version keeps serving until the candidate's release is READY in this host's
        release cache (installed by the existing release reconciler: verified objects, dependency install,
        compatibility checks and every manifest golden test). Only then does serving switch, in memory, with
        no rebuild or redeploy. A first promotion (nothing to protect) and a rollback to a READY release switch
        at once. A disable, expiry or revocation stops serving immediately."""
        from bremen.platform.models.discovery import discover_models
        from bremen.platform.models.release_cache import record_catalog_releases

        result = discover_models(self.catalog_uri, _s3_client=self._client(),
                                 allowed_workflow_ids=RESEARCH_WORKFLOW_IDS, require_runtime_release=True)
        admitted: dict[str, tuple[RegistryModelEntry, dict[str, Any]]] = {}
        rejected = 0
        for entry in result.entries:
            if entry.workflow_id not in RESEARCH_WORKFLOW_IDS:
                continue
            promo, reason = self._admit(entry)
            if promo is not None:
                admitted[entry.model_id] = (entry, promo)
                continue
            previous = self._served.get(entry.model_id)
            if reason in CANDIDATE_REFUSALS and previous is not None and self._still_valid(previous[1]):
                # The pointer names a NEW record that is not admissible (moved mid-read, not yet valid because
                # the signer's clock is ahead, or invalid): keep serving the previous release, but only while its
                # own record is still unrevoked and unexpired. A removed pointer (disable) never reaches here.
                admitted[entry.model_id] = previous
                _log.warning("bremen.xrd_%s.candidate_refused_previous_retained\tmodel=%s\treason=%s", self.tier,
                             entry.model_id[:64], reason)
                continue
            rejected += 1
            _log.warning("bremen.xrd_%s.admission_refused\tmodel=%s\treason=%s", self.tier,
                         entry.model_id[:64], reason)
        with self._serve_lock:
            served, candidates = {}, {}
            for model_id, pair in admitted.items():
                current = self._served.get(model_id)
                if (current is not None and current[1]["manifest_sha256"] != pair[1]["manifest_sha256"]
                        and self._still_valid(current[1]) and not self._ready(pair[1]["manifest_sha256"])):
                    served[model_id], candidates[model_id] = current, pair
                else:
                    served[model_id] = pair
            self._served, self._candidates = served, candidates
            self._admission_rejected = rejected
            entries = tuple(e for e, _ in served.values()) + tuple(e for e, _ in candidates.values())
        record_catalog_releases(f"xrd-{self.tier}", entries)  # own key: never the research or MRI entry
        return ModelRegistry(entries=tuple(e for e, _ in served.values()),
                             unavailable_entries=tuple(result.unavailable_entries),
                             catalog_status=result.catalog_status, candidate_count=result.candidate_count,
                             available_count=len(served), rejected_count=result.rejected_count + rejected,
                             unavailable_count=result.unavailable_count,
                             last_discovery_at=result.last_discovery_at)

    def _ready(self, digest: str) -> bool:
        if self.ready is not None:
            return bool(self.ready(digest))
        try:
            return self.release_cache().read_ready(digest) is not None
        except Exception:  # noqa: BLE001 - unknown readiness is not ready
            return False

    def _activate_ready_candidates(self) -> None:
        with self._serve_lock:
            for model_id, pair in list(self._candidates.items()):
                if not self._still_valid(pair[1]):
                    del self._candidates[model_id]
                elif self._ready(pair[1]["manifest_sha256"]):
                    self._served[model_id] = pair
                    del self._candidates[model_id]
                    _log.info("bremen.xrd_%s.activated\tmodel=%s\tversion=%s", self.tier, model_id[:64],
                              pair[1]["model_version"])

    def _pair(self, model_id: str) -> tuple[RegistryModelEntry, dict[str, Any]] | None:
        self.registry()
        self._activate_ready_candidates()
        with self._serve_lock:
            pair = self._served.get(model_id)
        if pair is None or pair[0].availability != "available" or not self._still_valid(pair[1]):
            return None
        return pair

    # -- lookups used by the API and the reconciler ----------------------------------------------------------
    def promotion(self, model_id: str) -> dict[str, Any] | None:
        """The SERVED promotion of ``model_id`` if admitted and still valid now; ``candidate`` if one waits."""
        pair = self._pair(model_id)
        if pair is None:
            return None
        out = dict(pair[1])
        with self._serve_lock:
            cand = self._candidates.get(model_id)
        out["candidate"] = ({"model_version": cand[1]["model_version"], "manifest_sha256": cand[1]["manifest_sha256"],
                             "record_sha256": cand[1]["record_sha256"], "status": "PREPARING"} if cand else None)
        return out

    def entry(self, model_id: str) -> RegistryModelEntry:
        pair = self._pair(model_id)
        if pair is None:
            raise ResearchCatalogError("xrd_model_not_promoted", 404)
        return pair[0]

    def admitted_ids(self) -> list[str]:
        self.registry()
        self._activate_ready_candidates()
        with self._serve_lock:
            ids = sorted(self._served)
        return [m for m in ids if self._pair(m) is not None]

    def reconcile_entries(self) -> tuple[RegistryModelEntry, ...]:
        """For the existing release reconciler: served versions and waiting candidates (prepared ahead)."""
        self.registry()
        with self._serve_lock:
            return tuple(e for e, _ in self._served.values()) + tuple(e for e, _ in self._candidates.values())


# Refusals that concern the NEW record the pointer names. Only these keep the previous release serving
# (while its own record stays unrevoked and unexpired). Verifier, catalog or revocation-list failures fail closed.
CANDIDATE_REFUSALS = frozenset({"binding_mismatch", "promotion_record_not_yet_valid", "promotion_record_invalid",
                                "promotion_record_untrusted"})

class PinnedCatalog:
    """The production catalog as one job sees it: the entry admitted at submission, for the whole job.

    The research job runner re-reads ``catalog.entry`` when the job starts; without this pin a switch between
    submission and execution would run another version than the one admitted. Everything else delegates."""

    def __init__(self, base: ProductionXrdCatalog, entry: RegistryModelEntry) -> None:
        self._base, self._entry = base, entry

    def entry(self, model_id: str) -> RegistryModelEntry:
        if model_id != self._entry.model_id:
            raise ResearchCatalogError("xrd_model_not_promoted", 404)
        return self._entry

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)


# -- process-wide instances (one per tier) ----------------------------------------------------------------
_catalogs: dict[str, ProductionXrdCatalog] = {}
_overrides: dict[str, ProductionXrdCatalog] = {}
_catalogs_lock = threading.Lock()


def _overlaps(a: str, b: str) -> bool:
    try:
        (ab, ap), (bb, bp) = _prefix_of(a), _prefix_of(b)
    except ValueError:
        return False
    return ab == bb and (ap.startswith(bp) or bp.startswith(ap))


def tier_catalog_uri(tier: str, env: Mapping[str, str] | None = None) -> str | None:
    """The tier's catalog URI, or ``None`` when not configured. 503 when it overlaps another catalog."""
    env = os.environ if env is None else env
    uri = (env.get(TIER_ENV[tier][0]) or "").strip()
    if not uri:
        return None
    try:
        _prefix_of(uri)
    except ValueError:
        raise ResearchCatalogError("xrd_catalog_invalid", 503) from None
    other = ENGINEERING if tier == PRODUCTION else PRODUCTION
    for name in (ENV_PRODUCTION_CATALOG_URI, ENV_RESEARCH_CATALOG_URI, TIER_ENV[other][0]):
        value = (env.get(name) or "").strip()
        if value and _overlaps(uri, value):
            raise ResearchCatalogError("xrd_catalog_overlaps_another_catalog", 503)
    return uri


def inline_trust_anchor(tier: str, value: str) -> str:
    """Materialize an inline anchor as an owner-only, content-addressed file; refuse anything but the tier's
    own namespace (an engineering anchor can never admit production records, and the reverse)."""
    from bremen.release_pipeline.production_promotion import TIERS as PROMOTION_TIERS

    lines = [x.strip() for x in value.replace("\\n", "\n").replace(";", "\n").splitlines() if x.strip()]
    if not lines or len(lines) > 8:
        raise ResearchCatalogError("xrd_trust_anchor_invalid", 503)
    for line in lines:
        m = _TRUST_LINE.match(line)
        if m is None or m.group(1) != PROMOTION_TIERS[tier]["namespace"]:
            raise ResearchCatalogError("xrd_trust_anchor_invalid", 503)
    body = ("\n".join(lines) + "\n").encode()
    directory = Path(tempfile.gettempdir()) / f"bremen-xrd-trust-{os.getuid()}"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ResearchCatalogError("xrd_trust_anchor_invalid", 503)
    path = directory / f"{tier}-{hashlib.sha256(body).hexdigest()[:32]}"
    if not path.is_file() or path.read_bytes() != body:
        fd, tmp = tempfile.mkstemp(dir=directory)
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    return str(path)


def get_tier_catalog(tier: str) -> ProductionXrdCatalog | None:
    from bremen.platform.models.research import _check_seconds, _refresh_seconds

    with _catalogs_lock:
        if tier in _overrides:
            return _overrides[tier]
    uri = tier_catalog_uri(tier)
    if uri is None:
        return None
    _, anchor_env, revoked_env, _ = TIER_ENV[tier]
    anchor = (os.environ.get(anchor_env) or "").strip()
    inline = (os.environ.get(TIER_TRUST_ENV[tier]) or "").strip()
    if anchor and inline:
        raise ResearchCatalogError("xrd_trust_anchor_ambiguous", 503)
    if inline:
        anchor = inline_trust_anchor(tier, inline)
    if not anchor or not os.path.isabs(anchor) or not os.path.isfile(anchor):
        raise ResearchCatalogError("xrd_trust_anchor_missing", 503)
    revoked = (os.environ.get(revoked_env) or "").strip() or None
    with _catalogs_lock:
        current = _catalogs.get(tier)
        if (current is None or current.catalog_uri != uri or current.allowed_signers != anchor
                or current.revoked_file != revoked):
            current = _catalogs[tier] = ProductionXrdCatalog(
                catalog_uri=uri, refresh_seconds=_refresh_seconds(), check_seconds=_check_seconds(),
                tier=tier, allowed_signers=anchor, revoked_file=revoked)
        return current


def set_tier_catalog_for_tests(tier: str, catalog: ProductionXrdCatalog | None) -> None:
    with _catalogs_lock:
        _catalogs.pop(tier, None)
        if catalog is None:
            _overrides.pop(tier, None)
        else:
            _overrides[tier] = catalog
