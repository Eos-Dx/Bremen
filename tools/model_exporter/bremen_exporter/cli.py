"""Command line interface. No credentials stored or requested."""

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

from .builder import build_candidate
from .bundle import (
    DESCRIPTOR,
    PILOT_LIMIT,
    SCHEMA,
    doctor,
    fail,
    jsonbytes,
    pack,
    verify,
)

BUCKET = "matur-misc-uk"
REGION = "eu-west-2"
PREFIX = "bremen/self-service/inbox"
PILOT_PREFIX = "bremen/self-service/pilot-inbox"
SHA = re.compile(r"[0-9a-f]{64}\Z")


def key_for(sha, *, pilot=False):
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        fail("BAD_SHA256")
    return f"{PILOT_PREFIX if pilot else PREFIX}/{sha}/scientific-package.zip"


def aws(args, a):
    cmd = ["aws", *args, "--region", a.region, "--no-cli-pager", "--output", "json"]
    if a.profile:
        cmd.extend(["--profile", a.profile])
    try:
        r = subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "AWS_PAGER": ""},
        )
    except FileNotFoundError:
        fail("AWS_CLI_NOT_FOUND: install AWS CLI v2")
    if r.returncode:
        # AWS CLI error messages generally contain no secret, but avoid dumping env/command.
        fail("AWS_CLI_FAILED: " + r.stderr.strip()[:1000])
    return json.loads(r.stdout or "{}")


def pilot_options(a):
    pilot = getattr(a, "pilot", False)
    if pilot and (a.bucket != BUCKET or a.region != REGION or a.profile is not None):
        fail("PILOT_DESTINATION_FIXED")
    return pilot


def submit(a):
    pilot = pilot_options(a)
    bundle = Path(a.bundle).resolve(strict=True)
    if pilot and bundle.stat().st_size > PILOT_LIMIT:
        fail("PILOT_ARCHIVE_TOO_LARGE")
    # Snapshot to avoid hashing one file then uploading mutable bytes from another.
    with tempfile.TemporaryDirectory(prefix="bremen-submit-") as tmp:
        snap = Path(tmp) / "scientific-package.zip"
        if pilot:
            with bundle.open("rb") as source, snap.open("xb") as target:
                chunk = source.read(PILOT_LIMIT + 1)
                if len(chunk) > PILOT_LIMIT:
                    fail("PILOT_ARCHIVE_TOO_LARGE")
                target.write(chunk)
        else:
            shutil.copyfile(bundle, snap)
        result = verify(snap, expected_sha=a.sha256, pilot=pilot)
        sha = result["sha256"]
        key = key_for(sha, pilot=pilot)
        checksum = base64.b64encode(bytes.fromhex(sha)).decode()
        args = [
            "s3api",
            "put-object",
            "--bucket",
            a.bucket,
            "--key",
            key,
            "--body",
            str(snap),
            "--if-none-match",
            "*",
            "--checksum-sha256",
            checksum,
            "--content-type",
            "application/zip",
            "--metadata",
            "sha256=" + sha,
        ]
        reply = aws(args, a)
        if reply.get("ChecksumSHA256") not in (None, checksum):
            fail("AWS_CHECKSUM_MISMATCH")
        return {
            **result,
            "status": "UPLOADED_TO_STAGING",
            "s3_uri": f"s3://{a.bucket}/{key}",
            "version_id": reply.get("VersionId"),
            "production_activation": False,
        }


def receive(a):
    target = Path(a.output).absolute()
    if target.exists() or target.is_symlink():
        fail("OUTPUT_EXISTS")
    pilot = pilot_options(a)
    key = key_for(a.sha256, pilot=pilot)
    if pilot:
        head = aws(["s3api", "head-object", "--bucket", a.bucket, "--key", key], a)
        length = head.get("ContentLength")
        etag = head.get("ETag")
        if type(length) is not int or not 0 < length <= PILOT_LIMIT:
            fail("PILOT_ARCHIVE_SIZE_INVALID")
        if not isinstance(etag, str) or not re.fullmatch(
            r'"[a-fA-F0-9]{32}(?:-[0-9]+)?"', etag
        ):
            fail("PILOT_ETAG_INVALID")
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as f:
        temp = Path(f.name)
    try:
        args = ["s3api", "get-object", "--bucket", a.bucket, "--key", key]
        # Bind HEAD size to GET object identity; a concurrent replacement fails closed.
        if pilot:
            args.extend(["--if-match", etag])
        aws([*args, str(temp)], a)
        if pilot and temp.stat().st_size != length:
            fail("PILOT_ARCHIVE_SIZE_MISMATCH")
        result = verify(temp, expected_sha=a.sha256, pilot=pilot)
        os.link(temp, target)
        return {**result, "status": "STAGING_RECEIVED", "archive": str(target)}
    finally:
        temp.unlink(missing_ok=True)


def unpack(a):
    output = Path(a.output).absolute()
    if output.exists() or output.is_symlink():
        fail("OUTPUT_EXISTS")
    output.mkdir()
    try:
        return {
            **verify(a.bundle, output, a.sha256, pilot=getattr(a, "pilot", False)),
            "status": "EXTRACTED",
            "directory": str(output),
        }
    except BaseException:
        shutil.rmtree(output)
        raise


def init(a):
    root = Path(a.root).resolve(strict=True)
    path = root / DESCRIPTOR
    d = {
        "schema": SCHEMA,
        "model_id": a.model_id,
        "model_version": a.version,
        "release_id": a.release_id,
        "target": {"platform": "linux/amd64", "python": "3.13"},
        "project_dir": ".",
        "entrypoint": "my_model.inference:predict",
        "smoke_entrypoint": "my_model.inference:smoke",
        "artifact": "artifacts/model.joblib",
        "configs_dir": "configs",
        "golden_dir": "golden_tests",
        "environments": {"main": "environments/main.requirements.txt"},
        "include": [
            "pyproject.toml",
            "src",
            "artifacts",
            "configs",
            "golden_tests",
            "environments",
        ],
    }
    with path.open("xb") as f:
        f.write(jsonbytes(d))
    return {
        "status": "TEMPLATE_CREATED",
        "descriptor": str(path),
        "note": "Edit paths, entrypoints and pins before pack.",
    }


def aws_options(p):
    p.add_argument("--bucket", default=BUCKET)
    p.add_argument("--region", default=REGION)
    p.add_argument(
        "--profile", default=None, help="Optional existing AWS CLI/SSO profile"
    )


def main(argv=None):
    p = argparse.ArgumentParser(prog="bremen-exporter")
    subs = p.add_subparsers(dest="command", required=True)
    q = subs.add_parser("init")
    q.add_argument("root")
    q.add_argument("--model-id", required=True)
    q.add_argument("--release-id", required=True)
    q.add_argument("--version", required=True)
    q = subs.add_parser("doctor")
    q.add_argument("root")
    q = subs.add_parser("pack")
    q.add_argument("root")
    q.add_argument("output")
    for cmd in ("verify", "unpack", "submit"):
        q = subs.add_parser(cmd)
        q.add_argument("bundle")
        q.add_argument("--sha256")
        q.add_argument(
            "--pilot",
            action="store_true",
            help="Require reviewed synthetic OIDC fixture",
        )
        if cmd == "unpack":
            q.add_argument("output")
        if cmd == "submit":
            aws_options(q)
    q = subs.add_parser("receive")
    q.add_argument("sha256")
    q.add_argument("output")
    q.add_argument(
        "--pilot", action="store_true", help="Use the fixed synthetic-only inbox"
    )
    aws_options(q)
    q = subs.add_parser("build")
    q.add_argument("bundle")
    q.add_argument("output")
    q.add_argument("--sha256", required=True)
    a = p.parse_args(argv)
    try:
        if a.command == "init":
            r = init(a)
        elif a.command == "doctor":
            r = doctor(a.root)
        elif a.command == "pack":
            r = pack(a.root, a.output)
        elif a.command == "verify":
            r = verify(a.bundle, expected_sha=a.sha256, pilot=a.pilot)
        elif a.command == "unpack":
            r = unpack(a)
        elif a.command == "submit":
            r = submit(a)
        elif a.command == "receive":
            r = receive(a)
        else:
            r = build_candidate(a.bundle, a.output, a.sha256)
        print(json.dumps(r, indent=2, sort_keys=True))
        return 0
    except (
        ValueError,
        OSError,
        RuntimeError,
        KeyError,
        TypeError,
        SyntaxError,
        zipfile.BadZipFile,
        subprocess.CalledProcessError,
    ) as exc:
        print("ERROR: " + str(exc), file=sys.stderr)
        return 1
