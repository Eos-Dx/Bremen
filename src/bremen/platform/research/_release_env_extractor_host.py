"""Release-environment feature-extractor host (stdlib only).

Run by Bremen as ``<release main env python> -I <this file> <distribution>
<version> <max_memory_bytes>`` inside a verified release's installed main
environment.  It never imports Bremen: it only loads the
``xrd.feature_extractors`` entry points of the one release-bound feature
library distribution (exact name and version) and answers JSON-line requests
on stdin, one JSON line per request on stdout:

- ``{"op": "describe"}`` -> ``{"ok": true, "distribution_found": bool,
  "extractors": [...]}`` (identity, lineage, requirements, declared lineage
  digest, geometry-helper arity, or a ``problem``);
- ``{"op": "extract", "entry_point": name, "m": {..., "frame_bytes_b64"}}``
  -> ``{"ok": true, "result": {...}}``;
- ``{"op": "geometry", "entry_point": name, "poni_text": str,
  "image_shape": [..] | null}`` -> ``{"ok": true, "value": str | null}``.

Failures answer ``{"ok": false, "error_class": <exception class name>}``;
exception text is never returned.
"""

import base64
import importlib.metadata
import inspect
import json
import re
import sys

GROUP = "xrd.feature_extractors"


def _canonical(name):
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def _limit_memory(max_bytes):
    if max_bytes <= 0:
        return
    try:
        import resource

        _soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = max_bytes if hard == resource.RLIM_INFINITY else min(max_bytes, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    except Exception:  # noqa: BLE001, S110 - best effort where the OS refuses
        pass


def _jsonable(value):
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, bool)) or value is None:
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        # JSON has no non-finite numbers; float("nan"/"inf") round-trips them.
        import math

        return value if math.isfinite(value) else repr(value)
    tolist = getattr(value, "tolist", None)
    if callable(tolist):
        return _jsonable(tolist())
    try:
        return _jsonable(float(value))
    except Exception:  # noqa: BLE001
        return str(value)


def _interface_ok(obj):
    for name in ("contract_id", "extractor_id", "version"):
        value = getattr(obj, name, None)
        if not isinstance(value, str) or not value:
            return "missing_attribute:" + name
    for name in ("lineage", "requirements", "extract"):
        if not callable(getattr(obj, name, None)):
            return "missing_method:" + name
    return None


def _arity(fn):
    try:
        params = inspect.signature(fn).parameters.values()
    except (TypeError, ValueError):
        return None
    kinds = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    return sum(1 for p in params if p.kind in kinds and p.default is inspect.Parameter.empty)


def _load(distribution, version):
    found = False
    loaded = {}
    described = []
    for dist in importlib.metadata.distributions():
        if _canonical(dist.metadata["Name"]) != distribution or dist.version != version:
            continue
        found = True
        for ep in dist.entry_points:
            if ep.group != GROUP:
                continue
            name = str(ep.name)
            try:
                obj = ep.load()
                if _interface_ok(obj) is not None and callable(obj):
                    obj = obj()
            except Exception:  # noqa: BLE001
                described.append({"entry_point": name, "problem": "load_failed"})
                continue
            problem = _interface_ok(obj)
            if problem is not None:
                described.append({"entry_point": name, "problem": problem})
                continue
            try:
                lineage = _jsonable(dict(obj.lineage()))
                requirements = _jsonable(dict(obj.requirements()))
            except Exception:  # noqa: BLE001
                described.append({"entry_point": name, "problem": "lineage_or_requirements_unreadable"})
                continue
            item = {
                "entry_point": name,
                "problem": None,
                "contract_id": obj.contract_id,
                "extractor_id": obj.extractor_id,
                "version": obj.version,
                "lineage": lineage,
                "requirements": requirements,
                "lineage_sha256": None,
                "declares_lineage_sha256": False,
                "geometry_arity": None,
            }
            own = getattr(obj, "lineage_sha256", None)
            if callable(own):
                item["declares_lineage_sha256"] = True
                try:
                    item["lineage_sha256"] = str(own())
                except Exception:  # noqa: BLE001
                    item["lineage_sha256"] = None
            geometry = getattr(obj, "geometry_family_from_poni", None)
            if callable(geometry):
                item["geometry_arity"] = _arity(geometry)
            loaded[name] = obj
            described.append(item)
    return found, loaded, described


def _answer(stream, payload):
    stream.write(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8") + b"\n")
    stream.flush()


def main(argv):
    distribution, version, max_memory = argv[1], argv[2], int(argv[3])
    _limit_memory(max_memory)
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer
    # Extractor prints must never corrupt the protocol stream.
    sys.stdout = sys.stderr
    state = None
    for line in stdin:
        try:
            request = json.loads(line)
            if state is None:
                state = _load(distribution, version)
            found, loaded, described = state
            op = request.get("op")
            if op == "describe":
                _answer(stdout, {"ok": True, "distribution_found": found, "extractors": described})
                continue
            extractor = loaded[request["entry_point"]]
            if op == "extract":
                m = dict(request["m"])
                m["frame_bytes"] = base64.b64decode(m.pop("frame_bytes_b64"))
                _answer(stdout, {"ok": True, "result": _jsonable(extractor.extract(m))})
            elif op == "geometry":
                shape = request.get("image_shape")
                fn = extractor.geometry_family_from_poni
                value = fn(request["poni_text"]) if shape is None else fn(request["poni_text"], tuple(shape))
                _answer(stdout, {"ok": True, "value": None if value is None else str(value)})
            else:
                _answer(stdout, {"ok": False, "error_class": "UnsupportedOperation"})
        except Exception as exc:  # noqa: BLE001 - class name only, never text
            _answer(stdout, {"ok": False, "error_class": type(exc).__name__})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
