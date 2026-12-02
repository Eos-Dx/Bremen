#!/usr/bin/env python3
"""Supplemental manifest-driven payload preflight/verification, NOT a Harness schema validator."""
import argparse, base64, hashlib, json, re, sys
from pathlib import Path

CHUNK=1024*1024

def sha_stream(stream):
    h=hashlib.sha256(); n=0
    while True:
        data=stream.read(CHUNK)
        if not data: break
        h.update(data); n+=len(data)
    return h.hexdigest(),n

def safe_parts(value):
    if not isinstance(value,str) or '\\' in value or any(ord(c)<32 for c in value): raise ValueError('invalid path')
    parts=value.split('/')
    if any(x in ('','.','..') for x in parts): raise ValueError('invalid path components')
    return parts

def load(manifest):
    if manifest.is_symlink() or not manifest.is_file(): raise ValueError('manifest must be a regular file')
    raw=manifest.read_bytes(); d=json.loads(raw); root=manifest.resolve().parent
    rid=d.get('release_id')
    if d.get('schema_version')!='bremen.inference-release.v1' or not isinstance(rid,str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,255}',rid): raise ValueError('unsupported release identity/schema')
    groups=[d.get('files'),d.get('golden_tests')]
    if not all(isinstance(g,list) for g in groups) or not groups[0]: raise ValueError('missing files/golden_tests arrays')
    prefix='releases/'+rid+'/'
    keys=set(); paths=set(); entries=[]
    for e in groups[0]+groups[1]:
        rel=e['relative_path']; key=e['s3_key']; size=e['size_bytes']; sha=e['sha256']
        parts=safe_parts(rel); safe_parts(key)
        if not key.startswith(prefix) or rel in paths or key in keys or rel in ('manifest.json','release.json'): raise ValueError('unsafe or duplicate payload entry')
        if type(size) is not int or size<0 or not isinstance(sha,str) or not re.fullmatch(r'[0-9a-f]{64}',sha): raise ValueError('invalid size/hash')
        path=root
        for part in parts:
            path=path/part
            if path.is_symlink(): raise ValueError('symlink forbidden')
        if not path.is_file(): raise ValueError('missing payload: '+rel)
        with path.open('rb') as f: actual=sha_stream(f)
        if actual!=(sha,size): raise ValueError('local mismatch: '+rel)
        keys.add(key); paths.add(rel); entries.append((key,path,sha,size))
    return rid,hashlib.sha256(raw).hexdigest(),prefix,entries

def list_remote(s3,bucket,prefix):
    return {o['Key']:o['Size'] for page in s3.get_paginator('list_objects_v2').paginate(Bucket=bucket,Prefix=prefix) for o in page.get('Contents',[])}

def verify_one(s3,bucket,e):
    key,_,sha,size=e
    body=s3.get_object(Bucket=bucket,Key=key)['Body']
    try: actual=sha_stream(body)
    finally: body.close()
    if actual!=(sha,size): raise ValueError('remote mismatch: '+key)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('mode',choices=['plan','verify-s3','publish']); p.add_argument('--manifest',type=Path,required=True)
    p.add_argument('--bucket'); p.add_argument('--region'); p.add_argument('--apply',action='store_true'); p.add_argument('--expected-manifest-sha256')
    a=p.parse_args()
    rid,digest,prefix,entries=load(a.manifest)
    print(json.dumps({'release_id':rid,'manifest_sha256':digest,'prefix':prefix,'objects':len(entries),'total_bytes':sum(e[3] for e in entries),'mode':a.mode},indent=2))
    if a.mode=='plan': return
    if not a.bucket or not a.region: p.error('explicit bucket and region required')
    if a.mode=='publish' and (not a.apply or a.expected_manifest_sha256!=digest): p.error('publication requires --apply and exact expected manifest SHA-256')
    if a.mode=='publish' and any(e[3]>5*1024**3 for e in entries): p.error('object exceeds single PUT limit; use approved publisher')
    import boto3
    s3=boto3.client('s3',region_name=a.region)
    wanted={e[0]:e[3] for e in entries}; found=list_remote(s3,a.bucket,prefix)
    if any(k not in wanted or wanted[k]!=v for k,v in found.items()): raise ValueError('unexpected or size-conflicting remote object; no writes')
    for e in entries:
        if e[0] in found: verify_one(s3,a.bucket,e)
    if a.mode=='publish':
        for e in entries:
            key,path,sha,size=e
            if key in found: continue
            # SHA256 sent to S3; conditional create prevents overwriting another writer.
            with path.open('rb') as f:
                s3.put_object(Bucket=a.bucket,Key=key,Body=f,ContentLength=size,IfNoneMatch='*',ChecksumSHA256=base64.b64encode(bytes.fromhex(sha)).decode('ascii'))
        found=list_remote(s3,a.bucket,prefix)
    if found!=wanted: raise ValueError('remote key/size set incomplete')
    for e in entries: verify_one(s3,a.bucket,e)
    print('VERIFIED: exact payload key set, sizes, SHA-256; no catalog or manifest published')

if __name__=='__main__':
    try: main()
    except Exception as e:
        print(f'ERROR: {type(e).__name__}: {e}',file=sys.stderr); sys.exit(1)
