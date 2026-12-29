"""The integration guide's Python example is executed as written (docs/api/xrd-production-api-integration.md).

Real token endpoint with a real argon2id credential; engineering tier with the synthetic fixture."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from tests.test_production_xrd_api import ENG, FIXTURE, World
from tests.test_research_api_v1 import MODEL_ID, _auth

GUIDE = Path(__file__).resolve().parents[1] / "docs" / "api" / "xrd-production-api-integration.md"
PASSWORD = "guide-test-password-not-a-secret"


@pytest.fixture()
def w(tmp_path, monkeypatch):
    from bremen.platform.models import production_xrd as px
    from bremen.platform.research import api_v1

    world = World(tmp_path, monkeypatch)
    yield world
    for tier in ("engineering", "production"):
        px.set_tier_catalog_for_tests(tier, None)
    api_v1.set_hooks_for_tests(None)


def _example():
    blocks = re.findall(r"```python\n(.*?)```", GUIDE.read_text(encoding="utf-8"), flags=re.DOTALL)
    assert len(blocks) == 1, "the guide has exactly one executable Python example"
    namespace: dict = {}
    exec(compile(blocks[0], str(GUIDE), "exec"), namespace)  # noqa: S102 - our own committed documentation
    return namespace["run_inference"]


def test_guide_example_runs_against_the_api(w):
    import dataclasses

    from argon2 import PasswordHasher

    from bremen.api.http import auth_config

    auth_config._auth_config = dataclasses.replace(_auth(), password_hash=PasswordHasher().hash(PASSWORD))
    v1 = w.release(1)
    w.promote([w.record(v1)])
    run_inference = _example()
    job, model = run_inference(w.client, "operator", PASSWORD, ENG, MODEL_ID, FIXTURE)
    assert model["active_version"] == "1" and model["clinical_use"] == "NOT_APPROVED"
    assert job["release_identity"]["executed_manifest_digests"] == [v1.digest]
    with pytest.raises(Exception):  # noqa: B017 - the example refuses wrong credentials
        run_inference(w.client, "operator", "wrong", ENG, MODEL_ID, FIXTURE)


def test_guide_documents_every_error_the_api_returns():
    text = GUIDE.read_text(encoding="utf-8")
    router = (Path(__file__).resolve().parents[1] / "src/bremen/api/http/routers/production_xrd.py").read_text()
    for code in sorted(set(re.findall(r'"(xrd_[a-z_]+)"', router)) - {"xrd_production_not_configured",
                                                                       "xrd_engineering_tier_uses_release_fixtures_only"}):
        if code.startswith(("xrd_production_access", "xrd_model", "xrd_job", "xrd_version", "xrd_trust",
                            "xrd_production_requires")):
            assert code in text, code
