#!/usr/bin/env python3
"""Local-only catalog pointer preparation; review against real registry schema."""
import argparse, hashlib, json, re
from pathlib import Path, PurePosixPath

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--release-manifest',type=Path,required=True)
    p.add_argument('--catalog-manifest',type=Path,required=True)
    p.add_argument('--manifest-key',required=True)
    p.add_argument('--out',type=Path,required=True)
    a=p.parse_args()
    raw=a.release_manifest.read_bytes(); release=json.loads(raw)
    catalog=json.loads(a.catalog_manifest.read_bytes())
    rid=release.get('release_id'); schema=release.get('schema_version')
    if schema!='bremen.inference-release.v1' or not isinstance(rid,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,255}',rid):
        p.error('unsupported release identity/schema')
    k=a.manifest_key
    if k.startswith('/') or '\\' in k or any(x in ('','.','..') for x in k.split('/')) or not k.endswith('/releases/'+rid+'/manifest.json'):
        p.error('manifest-key must be explicit trusted catalog key for this release')
    if not all(isinstance(catalog.get(x),str) and catalog[x] for x in ('model_id','model_version','workflow_id')):
        p.error('catalog identity missing; use real catalog manifest')
    catalog['runtime_release']={'schema_version':schema,'release_id':rid,'manifest_key':k,'manifest_sha256':hashlib.sha256(raw).hexdigest()}
    with a.out.open('x',encoding='utf-8') as f: json.dump(catalog,f,indent=2); f.write('\n')
    print(json.dumps({k:catalog[k] for k in ('model_id','model_version','workflow_id','runtime_release')},indent=2))
if __name__=='__main__': main()
