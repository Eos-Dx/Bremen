"""Test-wide defaults."""

import os

# Apps built by tests never start the background release reconciler: it would keep
# running after its test and act on other tests' fake catalogs and caches.  The
# reconciler is tested directly in test_release_reconciler.py.
os.environ.setdefault("BREMEN_RELEASE_RECONCILE_SECONDS", "0")
