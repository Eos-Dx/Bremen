"""Conservative, streaming, explicitly included source bundles."""

import ast
import hashlib
import json
import os
import re
import stat
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

DESCRIPTOR = "bremen-source.json"
INDEX = "_bremen_bundle.json"
SCHEMA = "bremen.scientific-source.v1"
MAX_BYTES = 4 * 1024**3
MAX_FILES = 10000
MAX_METADATA = 4 * 1024**2
ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
ENTRY = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*:[A-Za-z_]\w*\Z")
DENIED = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".aws",
    ".ssh",
    ".env",
    ".git-credentials",
    ".netrc",
    ".pypirc",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "node_modules",
}
SENSITIVE = {".pem", ".key", ".p12", ".pfx", ".kdbx"}
CLINICAL_EXTENSIONS = {".h5", ".hdf5", ".he5", ".hdf", ".hdf4", ".dcm", ".dicom"}
HDF5_MAGIC = b"\x89HDF\r\n\x1a\n"
HDF4_MAGIC = b"\x0e\x03\x13\x01"
PILOT_LIMIT = 1024**2
PILOT_RELEASE = re.compile(r"bremen-demo-synthetic-oidc-[1-9][0-9]*-[1-9][0-9]*\Z")
# Reviewed fixture contents. Any fixture change requires an updated explicit review.
PILOT_DESCRIPTOR_SHA = (
    "4d4adab015ad377deb2938aa461e89b75c3535b7e738efe7c32135b3d9e54198"
)
PILOT_MEMBERS = {
    "artifacts/model.json": "edffc16a5041bb3451c7800bd5919ae6e5d2ebf4cf73484b5b6a75f195c70ca6",
    "configs/inference.json": "767131e38994f0aee3ec76d3898acef7953a661ea30da784a5bfa657f1f11efd",
    "environments/main.requirements.txt": "58af9d2dac64113641b783eafa789fc688d06e5bb0892ad5f800c9faf83f3dfc",
    "golden_tests/case.json": "a1e82088407e5d1a74534a84ab407d5eeb84390e486d45b0117e3715ac980513",
    "pyproject.toml": "638535fb4c61282aae3cd07041ced7e186bc3c3b148d65cde943f76f56e557c0",
    "src/demo_science/__init__.py": "1ec28fa9917b9b4b577464046a0f54ce48da628e492c40794ffa3bd9fea2c766",
    "src/demo_science/features.py": "97156b7d479962f62f348edf1aa70af70935c4fe87cf27a28b65008def6ccc02",
    "src/demo_science/inference.py": "e916f570de081ec6eb7ad7ce652b43c171c5e03bfc74d5f6cd958e4978c53d9c",
    "vendor/demo_feature_helper-0.1.0-py3-none-any.whl": "84ae87fffbb0ca3c9178129f6f81798490fc87ba0c526d26ad2e1a026f2001b7",
}


def fail(msg):
    raise ValueError(msg)


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def jsonbytes(obj):
    return (json.dumps(obj, sort_keys=True, indent=2) + "\n").encode()


def namecheck(name):
    if (
        not isinstance(name, str)
        or not name
        or any(c in name for c in "\\:\x00")
        or any(ord(c) < 32 for c in name)
    ):
        fail("UNSAFE_PATH")
    p = PurePosixPath(name)
    if p.is_absolute() or str(p) != name or any(v in (".", "..") for v in p.parts):
        fail("UNSAFE_PATH: " + name)
    if any(v.lower() in DENIED or v.lower().startswith(".env.") for v in p.parts):
        fail("EXCLUDED_PATH: " + name)
    if p.suffix.lower() in CLINICAL_EXTENSIONS:
        fail("CLINICAL_FILE_EXTENSION")
    if p.suffix.lower() in SENSITIVE or p.name.lower() in {
        "credentials",
        "credentials.json",
        "secrets.json",
    }:
        fail("POTENTIAL_SECRET: " + name)
    return name


def reject_clinical_signature(stream, length):
    """Bounded reads at standard magic offsets; not a PHI detector."""
    stream.seek(0)
    start = stream.read(8)
    if start == HDF5_MAGIC or start.startswith(HDF4_MAGIC):
        fail("CLINICAL_FILE_SIGNATURE")
    if length >= 132:
        stream.seek(128)
        if stream.read(4) == b"DICM":
            fail("CLINICAL_FILE_SIGNATURE")
    # HDF5 permits a user block of 512 * 2**n bytes. Seek forward only,
    # then rewind once; ZipExtFile may decompress bytes but memory stays bounded.
    offset = 512
    while offset + 8 <= length:
        stream.seek(offset)
        if stream.read(8) == HDF5_MAGIC:
            fail("CLINICAL_FILE_SIGNATURE")
        offset *= 2
    stream.seek(0)


def validate_pilot(d, refs, descriptor_bytes, index_bytes):
    descriptor = dict(d)
    release_id = descriptor.pop("release_id")
    if not PILOT_RELEASE.fullmatch(release_id):
        fail("PILOT_RELEASE_ID_REQUIRED")
    if hashlib.sha256(jsonbytes(descriptor)).hexdigest() != PILOT_DESCRIPTOR_SHA:
        fail("PILOT_DESCRIPTOR_MISMATCH")
    if descriptor_bytes != jsonbytes(d):
        fail("PILOT_DESCRIPTOR_NOT_CANONICAL")
    if set(refs) != {*PILOT_MEMBERS, DESCRIPTOR}:
        fail("PILOT_MEMBER_SET_MISMATCH")
    if any(refs[n]["sha256"] != h for n, h in PILOT_MEMBERS.items()):
        fail("PILOT_FIXTURE_HASH_MISMATCH")
    if any(set(r) != {"path", "size_bytes", "sha256"} for r in refs.values()):
        fail("PILOT_INDEX_FIELDS_MISMATCH")
    expected_index = jsonbytes(
        {"schema": "bremen.source-bundle.v1", "files": [refs[n] for n in sorted(refs)]}
    )
    if index_bytes != expected_index:
        fail("PILOT_INDEX_NOT_CANONICAL")


def desc_validate(d):
    if not isinstance(d, dict) or d.get("schema") != SCHEMA:
        fail("BAD_SOURCE_SCHEMA")
    for k in ("release_id", "model_id"):
        if not isinstance(d.get(k), str) or not ID.fullmatch(d[k]):
            fail("BAD_ID: " + k)
    if not isinstance(d.get("model_version"), str) or not d["model_version"].strip():
        fail("MISSING_MODEL_VERSION")
    for k in ("entrypoint", "smoke_entrypoint"):
        if not isinstance(d.get(k), str) or not ENTRY.fullmatch(d[k]):
            fail("BAD_ENTRYPOINT: " + k)
    for k in ("project_dir", "artifact", "configs_dir", "golden_dir"):
        if k == "project_dir" and d.get(k) == ".":
            continue
        namecheck(d.get(k))
    e = d.get("environments")
    if not isinstance(e, dict) or "main" not in e or len(e) > 10:
        fail("MISSING_MAIN_ENV")
    for k, v in e.items():
        if k != "main" and (
            not isinstance(k, str) or not ID.fullmatch(k) or k.startswith("aux-")
        ):
            fail("BAD_AUX_NAME: use e.g. v0.1.7-beta")
        namecheck(v)
    inc = d.get("include")
    if not isinstance(inc, list) or not inc or len(inc) > 1000:
        fail("MISSING_INCLUDE")
    for n in inc:
        namecheck(n)
        if n in (DESCRIPTOR, INDEX):
            fail("RESERVED_PATH")
    if d.get("target") != {"python": "3.13", "platform": "linux/amd64"}:
        fail("BAD_TARGET: Bremen pilot expects linux/amd64 CPython 3.13")
    return d


def check_real(root, path):
    if path.is_symlink() or path.resolve() != path or not path.is_relative_to(root):
        fail("SYMLINK_OR_ESCAPE: " + str(path.relative_to(root)))


def load_descriptor(root):
    p = root / DESCRIPTOR
    check_real(root, p)
    if not p.is_file() or p.stat().st_size > MAX_METADATA:
        fail("MISSING_OR_LARGE_DESCRIPTOR")
    with p.open("rb") as f:
        reject_clinical_signature(f, p.stat().st_size)
    return desc_validate(json.loads(p.read_bytes()))


def collect(root, d):
    names = {DESCRIPTOR}
    for n in d["include"]:
        p = root / n
        check_real(root, p)
        if not p.exists():
            fail("MISSING_INCLUDE: " + n)
        if p.is_dir():
            for dp, dirs, files in os.walk(p, followlinks=False):
                for leaf in dirs + files:
                    item = Path(dp) / leaf
                    check_real(root, item)
                    key = namecheck(item.relative_to(root).as_posix())
                    if item.is_file():
                        names.add(key)
                    elif not item.is_dir():
                        fail("NOT_REGULAR: " + key)
        elif p.is_file():
            names.add(n)
        else:
            fail("NOT_REGULAR: " + n)
        if len(names) > MAX_FILES:
            fail("TOO_MANY_FILES")
    if INDEX in names:
        fail("RESERVED_INDEX")
    validate_members(d, names)
    total = 0
    for n in sorted(names):
        p = root / n
        size = p.stat().st_size
        total += size
        if total > MAX_BYTES:
            fail("BUNDLE_TOO_LARGE")
        with p.open("rb") as f:
            reject_clinical_signature(f, size)
        if p.suffix == ".py":
            # Parse only. Never import submitted code on the exporter.
            if size > 16 * 1024**2:
                fail("PYTHON_SOURCE_TOO_LARGE: " + n)
            ast.parse(p.read_bytes(), filename=n)
    return sorted(names)


def validate_members(d, names):
    project = "" if d["project_dir"] == "." else d["project_dir"] + "/"
    required = [
        project + "pyproject.toml",
        d["artifact"],
        *d["environments"].values(),
        DESCRIPTOR,
    ]
    for n in required:
        if n not in names:
            fail("REQUIRED_FILE_NOT_INCLUDED: " + n)
    for k in ("configs_dir", "golden_dir"):
        if not any(n.startswith(d[k] + "/") for n in names):
            fail("EMPTY_OR_MISSING_DIRECTORY: " + d[k])
    if not any(n.startswith(project) and n.endswith(".py") for n in names):
        fail("NO_PYTHON_SOURCE")


def doctor(root):
    root = Path(root).resolve(strict=True)
    d = load_descriptor(root)
    names = collect(root, d)
    return {
        "status": "SOURCE_LAYOUT_OK",
        "model_id": d["model_id"],
        "release_id": d["release_id"],
        "file_count": len(names),
        "payload_bytes": sum((root / n).stat().st_size for n in names),
        "note": "Syntax and layout only; imports and inference are not executed.",
    }


def pack(root, output):
    root = Path(root).resolve(strict=True)
    target = Path(output).absolute()
    if target.exists() or target.is_symlink() or target.resolve().is_relative_to(root):
        fail("OUTPUT_EXISTS_OR_INSIDE_SOURCE")
    d = load_descriptor(root)
    names = collect(root, d)
    refs = []
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as tmp:
        temp = Path(tmp.name)
    try:
        with zipfile.ZipFile(
            temp, "w", compression=zipfile.ZIP_STORED, allowZip64=True
        ) as z:
            for n in names:
                p = root / n
                check_real(root, p)
                h = hashlib.sha256()
                size = 0
                with p.open("rb") as f, z.open(n, "w", force_zip64=True) as out:
                    while chunk := f.read(1024**2):
                        size += len(chunk)
                        h.update(chunk)
                        out.write(chunk)
                        if size > MAX_BYTES:
                            fail("FILE_TOO_LARGE")
                refs.append({"path": n, "size_bytes": size, "sha256": h.hexdigest()})
            idx = {"schema": "bremen.source-bundle.v1", "files": refs}
            z.writestr(zipfile.ZipInfo(INDEX), jsonbytes(idx))
        result = verify(temp)
        # Atomic exclusive publication on same filesystem.
        os.link(temp, target)
        return {**result, "status": "PACKED", "archive": str(target)}
    finally:
        temp.unlink(missing_ok=True)


def verify(bundle, destination=None, expected_sha=None, *, pilot=False):
    bundle = Path(bundle)
    limit = PILOT_LIMIT if pilot else MAX_BYTES
    if not bundle.is_file() or bundle.stat().st_size > limit:
        fail("MISSING_OR_LARGE_ARCHIVE")
    sha = digest(bundle)
    if expected_sha is not None and sha != expected_sha:
        fail("ARCHIVE_DIGEST_MISMATCH")
    if destination is not None:
        destination = Path(destination).resolve(strict=True)
        if not destination.is_dir() or any(destination.iterdir()):
            fail("DESTINATION_MUST_BE_EMPTY")
    with zipfile.ZipFile(bundle) as z:
        infos = z.infolist()
        if len(infos) > MAX_FILES + 1:
            fail("TOO_MANY_ENTRIES")
        names = set()
        folded = set()
        for i in infos:
            n = namecheck(i.filename)
            if (
                n in names
                or n.casefold() in folded
                or i.is_dir()
                or stat.S_IFMT(i.external_attr >> 16) not in (0, stat.S_IFREG)
            ):
                fail("DUPLICATE_OR_NONREGULAR_ENTRY")
            if (
                i.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                or i.flag_bits & 1
            ):
                fail("UNSUPPORTED_ZIP_ENTRY")
            names.add(n)
            folded.add(n.casefold())
        if sum(i.file_size for i in infos) > limit:
            fail("UNCOMPRESSED_LIMIT")
        for n in (DESCRIPTOR, INDEX):
            if n not in names or z.getinfo(n).file_size > MAX_METADATA:
                fail("MISSING_OR_LARGE_METADATA")
        for n in (DESCRIPTOR, INDEX):
            with z.open(n) as f:
                reject_clinical_signature(f, z.getinfo(n).file_size)
        descriptor_bytes = z.read(DESCRIPTOR)
        index_bytes = z.read(INDEX)
        d = desc_validate(json.loads(descriptor_bytes))
        idx = json.loads(index_bytes)
        if (
            not isinstance(idx, dict)
            or idx.get("schema") != "bremen.source-bundle.v1"
            or not isinstance(idx.get("files"), list)
        ):
            fail("BAD_INDEX")
        refs = {}
        for r in idx["files"]:
            n = namecheck(r["path"])
            if (
                n == INDEX
                or n in refs
                or type(r["size_bytes"]) is not int
                or r["size_bytes"] < 0
                or not re.fullmatch(r"[0-9a-f]{64}", r["sha256"])
            ):
                fail("BAD_FILE_REFERENCE")
            refs[n] = r
        if names != set(refs) | {INDEX}:
            fail("UNDECLARED_OR_MISSING_FILES")
        validate_members(d, names)
        if pilot:
            validate_pilot(d, refs, descriptor_bytes, index_bytes)
        allowed = set(d["include"]) | {DESCRIPTOR}
        for n in refs:
            if not any(n == p or n.startswith(p + "/") for p in allowed):
                fail("UNAPPROVED_MEMBER: " + n)
        for n, r in refs.items():
            if z.getinfo(n).file_size != r["size_bytes"]:
                fail("SIZE_MISMATCH: " + n)
            with z.open(n) as f:
                reject_clinical_signature(f, r["size_bytes"])
            h = hashlib.sha256()
            size = 0
            target = None
            if destination is not None:
                p = destination / n
                p.parent.mkdir(parents=True, exist_ok=True)
                target = p.open("xb")
            try:
                with z.open(n) as f:
                    while chunk := f.read(1024**2):
                        size += len(chunk)
                        h.update(chunk)
                        if size > r["size_bytes"]:
                            fail("SIZE_MISMATCH: " + n)
                        if target:
                            target.write(chunk)
            finally:
                if target:
                    target.close()
            if size != r["size_bytes"] or h.hexdigest() != r["sha256"]:
                fail("HASH_MISMATCH: " + n)
    return {
        "status": "VERIFIED_BYTES",
        "release_id": d["release_id"],
        "model_id": d["model_id"],
        "sha256": sha,
        "archive_bytes": bundle.stat().st_size,
        "file_count": len(refs),
    }
