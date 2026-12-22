"""Dependency-free consumer validator for ``xrd.training-output-contract.v1``.

The validator interprets the vendored JSON Schema itself
(``schemas/xrd.training-output-contract.v1.schema.json``) with a small,
strict Draft 2020-12 subset — exactly the keywords that schema uses — so the
Bremen consumer cannot drift from the producer's schema.  An unsupported
keyword is a programming error, never silently ignored.

On top of the schema it enforces the contract's prose rules:

- the placeholder literals ``NOT_DECLARED`` / ``UNKNOWN`` / ``TODO`` / ``TBD``
  are rejected anywhere in the document;
- ``model.model_uri`` must equal ``models:/<registered_name>/<version>``;
- a ``declared_in_pinned_record`` hash names a record that is itself listed in
  ``generated.derived_from``;
- ``BINDING_OF_FROZEN_RECORDS`` requires a non-empty ``derived_from``.

Hash forms (``hash_forms``) follow the contract: ``file_bytes`` and
``canonical_json_sorted_v1`` (``json.dumps(obj, sort_keys=True)``).  The GRS
container's own compact canonical form (``sort_keys`` + ``(",", ":")``) is
exposed separately as ``grs_canonical_sha256``.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

__all__ = [
    "PLACEHOLDER_LITERALS",
    "SCHEMA_ID",
    "TocValidationError",
    "grs_canonical_sha256",
    "hash_forms",
    "load_schema",
    "schema_sha256",
    "validate_against_schema",
    "validate_toc",
]

SCHEMA_ID = "xrd.training-output-contract.v1"
SCHEMA_PATH = Path(__file__).with_name("schemas") / f"{SCHEMA_ID}.schema.json"
PLACEHOLDER_LITERALS = frozenset({"NOT_DECLARED", "UNKNOWN", "TODO", "TBD"})

_SUPPORTED_KEYWORDS = frozenset({
    "$schema", "$id", "$defs", "$ref", "title", "description",
    "type", "properties", "required", "additionalProperties",
    "const", "enum", "pattern", "minLength", "minimum", "exclusiveMinimum",
    "maximum", "minItems", "maxItems", "items", "minProperties",
    "oneOf", "allOf", "if", "then", "not",
})


class TocValidationError(ValueError):
    """The document does not satisfy the Training Output Contract."""

    def __init__(self, errors: list[str]) -> None:
        self.errors = errors
        super().__init__("; ".join(errors[:10]))


def load_schema(path: str | Path | None = None) -> dict[str, Any]:
    with open(path or SCHEMA_PATH, "r", encoding="utf-8") as stream:
        return json.load(stream)


def schema_sha256(path: str | Path | None = None) -> str:
    return hashlib.sha256(Path(path or SCHEMA_PATH).read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Minimal JSON Schema interpreter
# ---------------------------------------------------------------------------


def _type_ok(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, Mapping)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    raise ValueError(f"unsupported schema type {expected!r}")


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    return left == right


def _ecma_search(pattern: str, value: str) -> bool:
    """ECMA-262 semantics: ``$`` matches only at the very end of the string."""
    if pattern.endswith("$") and not pattern.endswith("\\$"):
        pattern = pattern[:-1] + r"\Z"
    return re.search(pattern, value) is not None


class _Validator:
    def __init__(self, root: Mapping[str, Any]) -> None:
        self.root = root

    def resolve(self, ref: str) -> Mapping[str, Any]:
        if not ref.startswith("#/"):
            raise ValueError(f"unsupported $ref {ref!r}")
        node: Any = self.root
        for part in ref[2:].split("/"):
            node = node[part]
        return node

    def errors(self, value: Any, schema: Mapping[str, Any], at: str) -> list[str]:
        unknown = {k for k in schema if not k.startswith("x-")} - _SUPPORTED_KEYWORDS
        if unknown:
            raise ValueError(f"unsupported schema keywords {sorted(unknown)} at {at}")
        out: list[str] = []
        if "$ref" in schema:
            out += self.errors(value, self.resolve(schema["$ref"]), at)
        if "type" in schema:
            types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
            if not any(_type_ok(value, t) for t in types):
                return out + [f"{at}: expected type {schema['type']}"]
        if "const" in schema and not _json_equal(value, schema["const"]):
            out.append(f"{at}: must equal {schema['const']!r}")
        if "enum" in schema and not any(_json_equal(value, e) for e in schema["enum"]):
            out.append(f"{at}: not one of {schema['enum']!r}")
        if isinstance(value, str):
            if "minLength" in schema and len(value) < schema["minLength"]:
                out.append(f"{at}: shorter than {schema['minLength']}")
            if "pattern" in schema and not _ecma_search(schema["pattern"], value):
                out.append(f"{at}: does not match {schema['pattern']}")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if "minimum" in schema and value < schema["minimum"]:
                out.append(f"{at}: below minimum {schema['minimum']}")
            if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
                out.append(f"{at}: not above {schema['exclusiveMinimum']}")
            if "maximum" in schema and value > schema["maximum"]:
                out.append(f"{at}: above maximum {schema['maximum']}")
        if isinstance(value, list):
            if "minItems" in schema and len(value) < schema["minItems"]:
                out.append(f"{at}: fewer than {schema['minItems']} items")
            if "maxItems" in schema and len(value) > schema["maxItems"]:
                out.append(f"{at}: more than {schema['maxItems']} items")
            if "items" in schema:
                for index, item in enumerate(value):
                    out += self.errors(item, schema["items"], f"{at}[{index}]")
        if isinstance(value, Mapping):
            for name in schema.get("required", []):
                if name not in value:
                    out.append(f"{at}: missing required {name!r}")
            if "minProperties" in schema and len(value) < schema["minProperties"]:
                out.append(f"{at}: fewer than {schema['minProperties']} properties")
            properties = schema.get("properties", {})
            for name, child in properties.items():
                if name in value:
                    out += self.errors(value[name], child, f"{at}.{name}")
            if schema.get("additionalProperties") is False:
                extra = sorted(set(value) - set(properties))
                if extra:
                    out.append(f"{at}: unexpected properties {extra}")
        if "not" in schema and not self.errors(value, schema["not"], at):
            out.append(f"{at}: matches a forbidden value")
        if "allOf" in schema:
            for sub in schema["allOf"]:
                out += self.errors(value, sub, at)
        if "oneOf" in schema:
            matches = sum(1 for sub in schema["oneOf"] if not self.errors(value, sub, at))
            if matches != 1:
                out.append(f"{at}: must match exactly one alternative (matched {matches})")
        if (
            "if" in schema and "then" in schema
            and not self.errors(value, schema["if"], at)
        ):
            out += self.errors(value, schema["then"], at)
        return out


def validate_against_schema(document: Any, schema: Mapping[str, Any]) -> list[str]:
    return _Validator(schema).errors(document, schema, "$")


# ---------------------------------------------------------------------------
# Contract rules beyond the schema
# ---------------------------------------------------------------------------


#: Only these two locations accept ``{"NOT_APPLICABLE": <justification>}``.
NOT_APPLICABLE_PATHS = ("$.features.feature_contract", "$.preprocessing.config")
#: Private-identifier / local-path patterns a public-safe TOC must never carry
#: (built by concatenation so this source file carries none of them).
PRIVACY_PATTERNS = tuple(re.compile(p) for p in (
    "m-[0-9a-f]{16}", "dco" + "1-", "No" + "va_?[0-9]+", "/" + "Users/", "/" + "home/",
    "Down" + "loads/", "[A-Za-z]:\\\\" + "Users",
))


def _walk(obj: Any, path: str = "$", key: str | None = None):
    yield path, key, obj
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            yield from _walk(v, f"{path}.{k}", k)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from _walk(v, f"{path}[{i}]")


def _placeholder_errors(value: Any, at: str) -> list[str]:
    out: list[str] = []
    for path, key, v in _walk(value, at):
        if isinstance(v, str) and v.strip().upper() in PLACEHOLDER_LITERALS:
            out.append(f"{path}: placeholder literal {v!r}")
        if key is not None and key.strip().upper() in PLACEHOLDER_LITERALS:
            out.append(f"{path}: placeholder key {key!r}")
    return out


def _hashrefs(value: Any, at: str) -> list[tuple[str, Mapping[str, Any]]]:
    return [
        (path, v) for path, _k, v in _walk(value, at)
        if isinstance(v, Mapping) and {"sha256", "form"} <= set(v)
        and set(v) <= {"sha256", "form", "name", "pinned_record"}
    ]


def _rule_errors(toc: Mapping[str, Any]) -> list[str]:
    out = _placeholder_errors(toc, "$")
    for path, key, v in _walk(toc):
        if isinstance(v, str):
            if v.strip() == "NOT_APPLICABLE":
                out.append(f"{path}: NOT_APPLICABLE only as an object at {NOT_APPLICABLE_PATHS}")
            for pattern in PRIVACY_PATTERNS:
                if pattern.search(v):
                    out.append(f"{path}: private-identifier or local-path pattern")
        if key == "NOT_APPLICABLE" and path.rsplit(".", 1)[0] not in NOT_APPLICABLE_PATHS:
            out.append(f"{path}: NOT_APPLICABLE is not allowed here")
    model = toc.get("model", {})
    expected_uri = f"models:/{model.get('registered_name')}/{model.get('version')}"
    if model.get("model_uri") != expected_uri:
        out.append("$.model.model_uri: must equal models:/<registered_name>/<version>")
    features = toc.get("features", {})
    signature = toc.get("signatures", {}).get("input", {})
    shape = signature.get("shape")
    if isinstance(shape, list) and len(shape) == 2:
        if shape[0] != -1:
            out.append("$.signatures.input.shape[0]: batch dimension must be -1")
        if shape[1] != features.get("n"):
            out.append("$.signatures.input.shape[1]: differs from features.n")
    if signature.get("dtype") != features.get("dtype"):
        out.append("$.signatures.input.dtype: differs from features.dtype")
    generated = toc.get("generated", {})
    derived = generated.get("derived_from") or []
    derived_names = {ref.get("name") for ref in derived if isinstance(ref, Mapping) and ref.get("name")}
    if generated.get("mode") == "BINDING_OF_FROZEN_RECORDS" and not derived:
        out.append("$.generated.derived_from: required for BINDING_OF_FROZEN_RECORDS")
    if any(isinstance(ref, Mapping) and not ref.get("name") for ref in derived):
        out.append("$.generated.derived_from: every record needs a name")
    for at, ref in _hashrefs(toc, "$"):
        if ref.get("form") == "declared_in_pinned_record" and ref.get(
            "pinned_record"
        ) not in derived_names:
            out.append(f"{at}: pinned_record is not listed in generated.derived_from")
    params = toc.get("parameters", {})
    hyper = params.get("hyperparameters")
    if isinstance(hyper, Mapping):
        for k, v in hyper.items():
            if isinstance(v, (Mapping, list)) or v is None:
                out.append(f"$.parameters.hyperparameters.{k}: must be a scalar")
        ref = params.get("hyperparameters_hash") or {}
        separators = {"canonical_json_sorted_v1": None,
                      "canonical_json_sorted_compact_v1": (",", ":")}
        if ref.get("form") in separators and ref.get("sha256") != hashlib.sha256(
            json.dumps(hyper, sort_keys=True, separators=separators[ref["form"]]).encode("utf-8")
        ).hexdigest():
            out.append("$.parameters.hyperparameters_hash: does not match hyperparameters")
    names = [t.get("name") for t in toc.get("thresholds", []) if isinstance(t, Mapping)]
    if len(names) != len(set(names)):
        out.append("$.thresholds: duplicate threshold name")
    return out


def validate_toc(document: Any, schema: Mapping[str, Any] | None = None) -> None:
    """Raise ``TocValidationError`` listing every violation, or return None."""
    errors = validate_against_schema(document, schema or load_schema())
    if isinstance(document, Mapping) and not errors:
        errors = _rule_errors(document)
    elif isinstance(document, Mapping):
        errors += _placeholder_errors(document, "$")
    if errors:
        raise TocValidationError(errors)


# ---------------------------------------------------------------------------
# Hash forms
# ---------------------------------------------------------------------------


def hash_forms(raw: bytes) -> dict[str, str]:
    """Every contract hash form of a file's bytes (JSON forms when parseable)."""
    forms = {"file_bytes": hashlib.sha256(raw).hexdigest()}
    try:
        obj = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        return forms
    forms["canonical_json_sorted_v1"] = hashlib.sha256(
        json.dumps(obj, sort_keys=True).encode("utf-8")
    ).hexdigest()
    forms["canonical_json_sorted_compact_v1"] = grs_canonical_sha256(obj)
    forms["grs_canonical_compact"] = forms["canonical_json_sorted_compact_v1"]
    return forms


def grs_canonical_sha256(obj: Any) -> str:
    """The GRS container's canonical form: sorted keys, compact separators."""
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
