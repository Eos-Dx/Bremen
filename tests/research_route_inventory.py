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
})
