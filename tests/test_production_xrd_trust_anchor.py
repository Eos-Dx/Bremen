"""Inline promotion trust anchor (host passes it through its allowlisted runtime env; no extra mounts)."""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from bremen.platform.models import production_xrd as px
from bremen.platform.models.research import ResearchCatalogError

pytestmark = pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen required")
ENG_NS, PROD_NS = "xrd-production-promotion-engineering", "xrd-production-promotion"
URI = "s3://example-bucket/bremen/models/xrd-production-engineering/"


@pytest.fixture()
def pub(tmp_path: Path) -> str:
    key = tmp_path / "k"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    kind, blob = key.with_suffix(".pub").read_text().split()[:2]
    return f"{kind} {blob}"


@pytest.fixture()
def env(monkeypatch, tmp_path):
    monkeypatch.setattr(px.tempfile, "gettempdir", lambda: str(tmp_path))
    for names in px.TIER_ENV.values():
        for name in names:
            monkeypatch.delenv(name, raising=False)
    for name in px.TIER_TRUST_ENV.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("BREMEN_XRD_ENGINEERING_CATALOG_URI", URI)
    yield monkeypatch
    with px._catalogs_lock:
        px._catalogs.clear()


def test_inline_anchor_for_the_tiers_own_namespace(env, pub):
    env.setenv("BREMEN_XRD_ENGINEERING_PROMOTION_TRUST", f'xrd-engineering@controller namespaces="{ENG_NS}" {pub}')
    catalog = px.get_tier_catalog("engineering")
    anchor = Path(catalog.allowed_signers)
    assert anchor.read_text() == f'xrd-engineering@controller namespaces="{ENG_NS}" {pub}\n'
    assert oct(anchor.stat().st_mode & 0o777) == "0o600"
    assert oct(anchor.parent.stat().st_mode & 0o777) == "0o700"
    assert px.get_tier_catalog("engineering") is catalog  # stable: same content, same catalog


@pytest.mark.parametrize("value", [
    'xrd-engineering@controller namespaces="{prod}" {pub}',          # the other tier's namespace
    'xrd-engineering@controller namespaces="{eng},{prod}" {pub}',    # more than its own namespace
    'xrd-engineering@controller {pub}',                              # no namespace restriction
    'cert-authority xrd namespaces="{eng}" {pub}',                    # options are not accepted
    'xrd-engineering@controller namespaces="{eng}" ssh-rsa AAAAB3Nza',  # only ed25519
    '',
])
def test_anything_else_is_refused(env, pub, value):
    env.setenv("BREMEN_XRD_ENGINEERING_PROMOTION_TRUST", value.format(prod=PROD_NS, eng=ENG_NS, pub=pub) or " ")
    with pytest.raises(ResearchCatalogError) as err:
        px.get_tier_catalog("engineering")
    assert err.value.args[0] in ("xrd_trust_anchor_invalid", "xrd_trust_anchor_missing")


def test_file_and_inline_anchor_together_are_ambiguous(env, pub, tmp_path):
    f = tmp_path / "anchor"
    f.write_text(f'x namespaces="{ENG_NS}" {pub}\n')
    env.setenv("BREMEN_XRD_ENGINEERING_ALLOWED_SIGNERS", str(f))
    env.setenv("BREMEN_XRD_ENGINEERING_PROMOTION_TRUST", f'x namespaces="{ENG_NS}" {pub}')
    with pytest.raises(ResearchCatalogError) as err:
        px.get_tier_catalog("engineering")
    assert err.value.args[0] == "xrd_trust_anchor_ambiguous"


def test_inline_anchor_verifies_a_real_signature(env, tmp_path):
    key = tmp_path / "signer"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    kind, blob = key.with_suffix(".pub").read_text().split()[:2]
    env.setenv("BREMEN_XRD_ENGINEERING_PROMOTION_TRUST", f'eng@ctl namespaces="{ENG_NS}" {kind} {blob}')
    anchor = px.get_tier_catalog("engineering").allowed_signers
    msg = tmp_path / "m"
    msg.write_bytes(b"record")
    subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", str(key), "-n", ENG_NS, str(msg)], check=True)
    ok = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", anchor, "-I", "eng@ctl", "-n", ENG_NS, "-s",
                         f"{msg}.sig"], input=b"record", capture_output=True, check=False)
    assert ok.returncode == 0
    bad = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", anchor, "-I", "eng@ctl", "-n", PROD_NS, "-s",
                          f"{msg}.sig"], input=b"record", capture_output=True, check=False)
    assert bad.returncode != 0
    assert os.path.isabs(anchor)
