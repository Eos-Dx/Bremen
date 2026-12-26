"""Prepare the release cache for golden smoke: install missing production releases.

Run by the CD controller inside the drained candidate, before golden.py, through
the candidate's own ReleaseCache.install (immutable S3 objects verified against
each catalog manifest digest, dependency install, compatibility checks and every
manifest golden test).  Valid READY releases are reused untouched.  Every release
either catalog lists is protected from eviction; the install is refused before
download, and again before READY, if the cache cap would be exceeded.  Never
reads patient data and never writes a READY marker itself.
"""
import json
import os

from bremen.platform.models.discovery import discover_models
from bremen.platform.models.release_cache import ReleaseCache, record_catalog_releases
from bremen.platform.models.research import get_research_catalog


def main():
    production = discover_models(os.environ['BREMEN_MODEL_CATALOG_URI'])
    if production.catalog_status != 'available' or production.unavailable_count or production.rejected_count:
        raise RuntimeError('incomplete_release_catalog')
    if not production.entries:
        raise RuntimeError('empty_release_catalog')
    record_catalog_releases('production', production.entries)
    research_catalog = get_research_catalog()
    if research_catalog is not None:
        # The app's own research discovery (workflow allowlist, runtime-release requirement);
        # it records the listed research releases for eviction protection.
        research = research_catalog.registry(force=True)
        if research.catalog_status == 'discovery_failed':
            raise RuntimeError('research_catalog_unavailable')  # cannot know which releases to protect
        # Rejected or unavailable research packages are not served, so hold nothing to protect
        # and never block production deployment.
    cache = ReleaseCache()
    reused, installed = [], []
    for entry in production.entries:
        if entry.availability != 'available':
            raise RuntimeError('release_unavailable')
        digest = cache.resolve(entry).digest
        if cache.read_ready(digest) is not None:
            reused.append(entry.model_id)
            continue
        cache.install(entry)
        if cache.read_ready(digest) is None:
            raise RuntimeError('release_not_ready_after_install')
        installed.append(entry.model_id)
    print('PREPARED_OK ' + json.dumps({'reused': len(reused), 'installed': sorted(installed),
                                       'cache_mib': cache.cache_bytes() // 2**20,
                                       'cap_mib': cache.max_cache_bytes // 2**20}, sort_keys=True))


if __name__ == '__main__':
    main()
