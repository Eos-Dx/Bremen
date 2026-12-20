# PR0180 — current implementation tests

Date: 2026-12-20 UTC. Platform: Linux x86_64, kernel 6.18.64, glibc 2.41. CPython 3.13.5; pip 25.1.1; setuptools 84.2.1; wheel 0.48.0; packaging 26.4; PyYAML 6.0.3. This is the isolated implementation overlay, not the operator's full Bremen checkout or a GitHub runner.

| Command / verification | Actual result |
|---|---|
| `python -m unittest discover -s tests -v` (exporter directory; CPython 3.13.5) | 30 tests, OK (0.211 s) |
| Ruff 0.15.20, `ruff check --config <base-root-pyproject> tools/model_exporter` | All checks passed |
| Ruff 0.17.2, same root config, isolated install under Python 3.12 | All checks passed |
| Pack same synthetic tree twice; `cmp` | Byte-identical, 6,430 bytes, 10 source files; SHA-256 `0fda6822ae98825d9dc01a1d6edb52e265d96cb6e31c21c8fa8ab1d15e2553ef` |
| Actual Linux amd64 CPython 3.13 `build` on that ZIP | BUILD_CANDIDATE_SMOKE_PASSED; target_verified=true; production_activation=false; 6 candidate files; offline hash-checked dependency and plugin install, pip check clean, golden assertion 24 |
| Copy source and add nonexistent dependency import; pack then build | Pack succeeds (syntax valid); build fails with ModuleNotFoundError; output candidate absent |
| `pip install --no-build-isolation --no-deps <copied-tool-dir>` | Installed bremen-model-exporter 0.1.0 as wheel |
| Installed CLI --help, init, doctor, verify, unpack | Help OK; init needs an existing directory (first test failed on missing directory; retry after mkdir succeeded); SOURCE_LAYOUT_OK, VERIFIED_BYTES, EXTRACTED; restored files matched original |

The two Python fixtures received import-spacing-only changes to satisfy Ruff 0.17.2. The pilot exact-file hash constants were updated to these reviewed PR bytes. Thus the newly generated source SHA differs from the historical kit SHA; no scientific computation, vendored wheel or golden expected value changed. ZIP OS metadata may differ across platforms; within-platform determinism was tested.

No full Bremen checkout was available in the implementation environment. Root `ruff check .` and `pytest -q` baseline/after counts, local Mac dev-environment validation and precommit review are pending operator execution. The external validation helper reports these results to evidence/validation.txt. No GitHub workflow ran, no OIDC session, AWS API call, real model or clinical validation was performed.
