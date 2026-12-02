#!/usr/bin/env python3
"""Upload a Bremen model candidate to an explicitly selected S3 staging prefix.
Draft manifest contract; does not register, execute, approve or activate models.
Dry run by default. Requires a current boto3 only for --upload.
"""
import argparse
import base64
import hashlib
import json
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

PART_SIZE = 64 * 1024 * 1024
TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")


def token(value):
    if not TOKEN.fullmatch(value) or value in ('.', '..'):
        raise argparse.ArgumentTypeError('Use a simple identifier, not a path')
    return value


def checksum(data):
    return base64.b64encode(hashlib.sha256(data).digest()).decode('ascii')


def inspect_file(root, name):
    rel = Path(name)
    if rel.is_absolute() or '..' in rel.parts or not rel.parts or '\\' in name:
        raise ValueError(f'Invalid relative file path: {name}')
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(f'Symlink not permitted: {name}')
    if not current.is_file():
        raise ValueError(f'Not a regular file: {name}')
    h, size = hashlib.sha256(), 0
    with current.open('rb') as stream:
        for chunk in iter(lambda: stream.read(PART_SIZE), b''):
            h.update(chunk)
            size += len(chunk)
    if size == 0 or size > PART_SIZE * 10000:
        raise ValueError(f'Empty file or exceeds draft uploader size limit: {name}')
    return current, {'path': rel.as_posix(), 'size_bytes': size, 'sha256': h.hexdigest()}


def upload_file(s3, bucket, key, local, entry, encryption):
    args = {'Bucket': bucket, 'Key': key, **encryption}
    if entry['size_bytes'] <= PART_SIZE:
        with local.open('rb') as stream:
            data = stream.read(PART_SIZE + 1)
        if len(data) != entry['size_bytes'] or hashlib.sha256(data).hexdigest() != entry['sha256']:
            raise ValueError(f'File changed since inspection: {local}')
        result = s3.put_object(**args, Body=data, ChecksumSHA256=checksum(data), IfNoneMatch='*')
    else:
        upload_id = s3.create_multipart_upload(**args, ChecksumAlgorithm='SHA256')['UploadId']
        parts, h, size = [], hashlib.sha256(), 0
        try:
            with local.open('rb') as stream:
                for number, data in enumerate(iter(lambda: stream.read(PART_SIZE), b''), 1):
                    if number > 10000 or size + len(data) > entry['size_bytes']:
                        raise ValueError(f'File grew during upload: {local}')
                    h.update(data)
                    size += len(data)
                    digest = checksum(data)
                    response = s3.upload_part(Bucket=bucket, Key=key, UploadId=upload_id,
                                              PartNumber=number, Body=data, ChecksumSHA256=digest)
                    parts.append({'PartNumber': number, 'ETag': response['ETag'], 'ChecksumSHA256': digest})
            if size != entry['size_bytes'] or h.hexdigest() != entry['sha256']:
                raise ValueError(f'File changed since inspection: {local}')
            result = s3.complete_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id,
                                                   MultipartUpload={'Parts': parts}, IfNoneMatch='*')
        except BaseException:
            try:
                s3.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
            except Exception as exc:
                print(f'Could not abort multipart upload: {exc}', file=sys.stderr)
            raise
    version = result.get('VersionId')
    if not version or version == 'null':
        raise RuntimeError('S3 did not return a version ID; candidate left uncommitted')
    return {**entry, 's3_key': key, 's3_version_id': version}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--bucket', required=True)
    p.add_argument('--staging-prefix', required=True, help='Existing approved candidate-only prefix; never use production')
    p.add_argument('--model-id', required=True, type=token)
    p.add_argument('--version', required=True, type=token)
    p.add_argument('--runtime', required=True, help='Required inference runtime/contract identifier')
    p.add_argument('--root', required=True, type=Path)
    p.add_argument('--file', required=True, action='append', help='Explicit artifact relative to root; repeat for each file')
    p.add_argument('--profile')
    p.add_argument('--region')
    p.add_argument('--kms-key', help='Optional KMS key; otherwise use bucket default encryption')
    p.add_argument('--upload', action='store_true', help='Perform writes (otherwise print plan only)')
    a = p.parse_args()
    if not re.fullmatch(r'[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]', a.bucket):
        p.error('Expected a standard S3 bucket name, not a URL')
    prefix = a.staging_prefix.strip('/')
    if not prefix or any(not TOKEN.fullmatch(x) for x in prefix.split('/')):
        p.error('Provide a nonempty safe candidate-only prefix')
    if any(x.lower() in {'prod', 'production', 'active', 'current', 'approved', 'releases', 'release'} for x in prefix.split('/')):
        p.error('Refusing a prefix resembling a published release location')
    root = a.root.resolve(strict=True)
    if not root.is_dir():
        p.error('--root must be a directory')
    files = [inspect_file(root, name) for name in a.file]
    if len({entry['path'] for _, entry in files}) != len(files):
        p.error('Duplicate artifact paths')
    candidate = str(uuid.uuid4())
    base = f'{prefix}/{a.model_id}/{a.version}/{candidate}'
    manifest = {'schema_version': 'bremen-candidate-draft-1', 'candidate_id': candidate,
                'model_id': a.model_id, 'model_version': a.version, 'required_runtime': a.runtime,
                'created_at_utc': datetime.now(timezone.utc).isoformat(),
                'status': 'submitted', 'artifacts': []}
    if not a.upload:
        manifest['artifacts'] = [{**entry, 's3_key': f'{base}/artifacts/{entry["path"]}'} for _, entry in files]
        print(json.dumps({'dry_run': True, 'manifest_uri': f's3://{a.bucket}/{base}/manifest.json', 'manifest_preview': manifest}, indent=2))
        return
    import boto3
    s3 = boto3.Session(profile_name=a.profile, region_name=a.region).client('s3')
    if s3.get_bucket_versioning(Bucket=a.bucket).get('Status') != 'Enabled':
        raise RuntimeError('Bucket versioning must be enabled before upload')
    encryption = {'ServerSideEncryption': 'aws:kms', 'SSEKMSKeyId': a.kms_key} if a.kms_key else {}
    for local, entry in files:
        key = f'{base}/artifacts/{entry["path"]}'
        manifest['artifacts'].append(upload_file(s3, a.bucket, key, local, entry, encryption))
    # A candidate becomes discoverable only after this final conditional write.
    body = json.dumps(manifest, indent=2, sort_keys=True).encode('utf-8')
    key = f'{base}/manifest.json'
    result = s3.put_object(Bucket=a.bucket, Key=key, Body=body, ContentType='application/json',
                           ChecksumSHA256=checksum(body), IfNoneMatch='*', **encryption)
    print(json.dumps({'uploaded': True, 'candidate_id': candidate, 'manifest_uri': f's3://{a.bucket}/{key}',
                      'manifest_version_id': result.get('VersionId'), 'status': 'submitted'}, indent=2))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'Upload failed: {exc}', file=sys.stderr)
        sys.exit(1)
