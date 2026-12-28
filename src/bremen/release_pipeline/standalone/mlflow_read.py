"""Read-only MLflow resolution of one immutable model version.

Runs inside the pinned MLflow client environment (``$XRD_MLFLOW_PYTHON``) as
``python -I mlflow_read.py <tracking_uri> <name> <version> <dest_dir>``.
Standalone on purpose: it imports nothing from Bremen.

Reads (never writes): the model version, its tags, the logged-model artifacts
(downloaded into ``<dest_dir>/model``) and, when present, the registering
run's ``xrd_contract/`` artifacts (into ``<dest_dir>/xrd_contract``).
Prints one JSON document to stdout.  No logged-model id is printed.
"""

import hashlib
import json
import os
import sys


def _sha(path):
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


RUN_TAGS_READ = ("xrd.provenance_class",)


def _inventory(root):
    files = []
    for base, _dirs, names in os.walk(root):
        for name in sorted(names):
            full = os.path.join(base, name)
            files.append({
                "path": os.path.relpath(full, root).replace(os.sep, "/"),
                "sha256": _sha(full),
                "bytes": os.path.getsize(full),
            })
    return sorted(files, key=lambda item: item["path"])


def main(tracking_uri, name, version, dest):
    import mlflow
    from mlflow.exceptions import MlflowException
    from mlflow.tracking import MlflowClient

    mlflow.set_tracking_uri(tracking_uri)
    client = MlflowClient(tracking_uri=tracking_uri)
    out = {"schema": "xrd.release-pipeline.mlflow-read.v1", "mlflow_version": mlflow.__version__}
    try:
        mv = client.get_model_version(name, version)
    except MlflowException as exc:
        code = getattr(exc, "error_code", "")
        out["error"] = "MLFLOW_VERSION_NOT_FOUND" if "NOT_FOUND" in str(code) else "MLFLOW_UNREACHABLE"
        print(json.dumps(out))
        return 3
    except Exception:  # noqa: BLE001
        out["error"] = "MLFLOW_UNREACHABLE"
        print(json.dumps(out))
        return 3
    out["version"] = {
        "name": mv.name,
        "version": str(mv.version),
        "status": mv.status,
        "run_id": mv.run_id,
        "tags": dict(mv.tags or {}),
        "aliases": list(getattr(mv, "aliases", []) or []),
        "source_scheme": str(mv.source).split(":", 1)[0] + ":",
    }
    if mv.status != "READY":
        print(json.dumps(out))
        return 0
    # Run tags the resolve stage cross-checks against the TOC (read only).
    out["run_tags"] = {}
    if mv.run_id:
        try:
            tags = client.get_run(mv.run_id).data.tags or {}
        except Exception:  # noqa: BLE001
            out["error"] = "MLFLOW_UNREACHABLE"
            print(json.dumps(out))
            return 3
        out["run_tags"] = {k: tags[k] for k in RUN_TAGS_READ if k in tags}
    model_dir = os.path.join(dest, "model")
    os.makedirs(model_dir, exist_ok=True)
    mlflow.artifacts.download_artifacts(
        artifact_uri=f"models:/{name}/{version}", dst_path=model_dir,
    )
    out["model_files"] = _inventory(model_dir)
    mlmodel = os.path.join(model_dir, "MLmodel")
    out["mlmodel"] = None
    if os.path.isfile(mlmodel):
        import yaml

        with open(mlmodel, "r", encoding="utf-8") as stream:
            data = yaml.safe_load(stream) or {}
        signature = data.get("signature") or {}
        out["mlmodel"] = {
            "flavors": sorted((data.get("flavors") or {}).keys()),
            "signature_inputs": json.loads(signature["inputs"]) if signature.get("inputs") else None,
            "signature_outputs": json.loads(signature["outputs"]) if signature.get("outputs") else None,
            "sklearn_version": ((data.get("flavors") or {}).get("sklearn") or {}).get("sklearn_version"),
            "python_version": ((data.get("flavors") or {}).get("python_function") or {}).get("python_version"),
        }
    out["xrd_contract_files"] = []
    try:
        listed = client.list_artifacts(mv.run_id, "xrd_contract") if mv.run_id else []
    except Exception:  # noqa: BLE001
        listed = []
    if listed:
        contract_dir = os.path.join(dest, "run_artifacts")
        os.makedirs(contract_dir, exist_ok=True)
        mlflow.artifacts.download_artifacts(
            run_id=mv.run_id, artifact_path="xrd_contract", dst_path=contract_dir,
        )
        out["xrd_contract_files"] = _inventory(os.path.join(contract_dir, "xrd_contract"))
    print(json.dumps(out, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:5]))
