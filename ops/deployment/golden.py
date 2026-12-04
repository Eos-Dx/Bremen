"""Run release-bound golden fixtures only; never accept an external H5 path.

Refuse cold cache: deployment must not evict or install model releases.
Run inside the candidate, before it accepts requests. No patient data output.
"""
import json
import os

from bremen.platform.models.discovery import discover_models
from bremen.platform.models.release_cache import ReleaseCache


def main():
    result = discover_models(os.environ['BREMEN_MODEL_CATALOG_URI'])
    if result.catalog_status != 'available' or result.unavailable_count or result.rejected_count:
        raise RuntimeError('incomplete_release_catalog')
    cache = ReleaseCache()
    if not result.entries:
        raise RuntimeError('empty_release_catalog')
    fingerprints = {}
    for entry in result.entries:
        if entry.availability != 'available':
            raise RuntimeError('release_unavailable')
        reference = cache.resolve(entry)
        fingerprints[entry.model_id] = reference.digest
        with cache._install_lock(reference.digest):
            marker = cache.read_ready(reference.digest)
            if marker is None:
                raise RuntimeError('cold_release_requires_separate_qualification')
            installed = cache._installed(reference, marker)
            cache._smoke_golden(installed.manifest, installed.main_python, installed.release_dir,
                                installed.digest, installed.model_id)
    print('GOLDEN_OK ' + json.dumps(fingerprints, sort_keys=True))


if __name__ == '__main__':
    main()
