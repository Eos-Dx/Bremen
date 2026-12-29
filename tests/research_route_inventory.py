"""Explicitly declared research routes, added after the PR0156/PR0162 freezes.

The historical route baselines stay unchanged; the freeze tests assert
``live == baseline | RESEARCH_ROUTES`` so any other route change still fails.
"""

RESEARCH_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("GET", "/demo/research"),
    ("GET", "/demo/api/research/models"),
    ("GET", "/demo/api/research/models/{model_id}"),
    ("POST", "/demo/api/research/models/{model_id}/runs"),
    ("GET", "/demo/api/research/runs/{run_id}"),
    # Unified model selector + Research API v1
    ("GET", "/demo/models"),
    ("GET", "/demo/api/research/v1/openapi.json"),
    ("GET", "/demo/api/research/v1/models"),
    ("GET", "/demo/api/research/v1/models/{model_id}"),
    ("GET", "/demo/api/research/v1/sources"),
    ("POST", "/demo/api/research/v1/sources"),
    ("GET", "/demo/api/research/v1/sources/{source_id}/schema"),
    ("POST", "/demo/api/research/v1/jobs"),
    ("GET", "/demo/api/research/v1/jobs/{job_id}"),
    # Real-data research inference (authorization status, batches, labeled evaluation)
    ("GET", "/demo/api/research/v1/authorization"),
    ("POST", "/demo/api/research/v1/batches"),
    ("GET", "/demo/api/research/v1/batches/{batch_id}"),
    ("POST", "/demo/api/research/v1/evaluations"),
    # Additive: research models on the existing hosted H5 catalog (separate prefix; v1 unchanged)
    ("GET", "/demo/api/research/hosted/v1/openapi.json"),
    ("GET", "/demo/api/research/hosted/v1/sources/{source_id}/compatibility"),
    ("POST", "/demo/api/research/hosted/v1/jobs"),
    ("GET", "/demo/api/research/hosted/v1/jobs/{job_id}"),
    # Additive: XRD production serving (promoted research releases) and its isolated engineering-fixture tier
    ("GET", "/demo/api/production/xrd/v1/openapi.json"),
    ("GET", "/demo/api/production/xrd/v1/models"),
    ("GET", "/demo/api/production/xrd/v1/models/{model_id}"),
    ("GET", "/demo/api/production/xrd/v1/models/{model_id}/versions/{version}"),
    ("GET", "/demo/api/production/xrd/v1/sources/{source_id}/schema"),
    ("POST", "/demo/api/production/xrd/v1/jobs"),
    ("GET", "/demo/api/production/xrd/v1/jobs/{job_id}"),
    ("GET", "/demo/api/production-engineering/xrd/v1/openapi.json"),
    ("GET", "/demo/api/production-engineering/xrd/v1/models"),
    ("GET", "/demo/api/production-engineering/xrd/v1/models/{model_id}"),
    ("GET", "/demo/api/production-engineering/xrd/v1/models/{model_id}/versions/{version}"),
    ("GET", "/demo/api/production-engineering/xrd/v1/sources/{source_id}/schema"),
    ("POST", "/demo/api/production-engineering/xrd/v1/jobs"),
    ("GET", "/demo/api/production-engineering/xrd/v1/jobs/{job_id}"),
})
