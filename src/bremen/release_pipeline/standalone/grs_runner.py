"""Model-agnostic conformance runner for ``xrd.golden-reference-standard.v1``.

Generalisation of the normative per-model qualification ``grs_runner.py``: the
validation layer, category semantics and pass rules are identical; the
feature count, threshold and estimator identity come from the output
contract, the block from ``--block-id`` and the tolerance from the caller
(the Training Output Contract tolerance, never loosened).

Runs inside a pinned scoring environment (joblib / MLflow / onnxruntime) as
``python -I grs_runner.py --grs ... --block-id ... --contract ...
--tolerance ... --scorer joblib|mlflow-sklearn|mlflow-pyfunc|onnxruntime
--model <file or models:/ uri>``.  Standalone: imports nothing from Bremen.
Prints one JSON report; exit 0 only when every case passes.
"""

import argparse
import hashlib
import json
import math
import sys
from pathlib import Path


def validate(x, row_list, n):
    """Normative output-contract validation layer (unchanged semantics)."""
    if not row_list:
        return "REJ_SHAPE"
    if len(x) == 0:
        return "REJ_EMPTY"
    if len(x) != n:
        return "REJ_SHAPE"
    try:
        v = [float(t) for t in x]
    except (TypeError, ValueError):
        return "REJ_NONFINITE" if any(t is None for t in x) else "REJ_DTYPE"
    if not all(math.isfinite(t) for t in v):
        return "REJ_NONFINITE"
    return None


def make_scorer(kind, model):
    import numpy as np

    if kind == "joblib":
        import joblib

        path = Path(model)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        m = joblib.load(path)
        return (lambda X: m.predict_proba(X)[:, 1]), digest
    if kind == "mlflow-pyfunc":
        import mlflow

        m = mlflow.pyfunc.load_model(model)
        return (lambda X: np.asarray(m.predict(X))[:, 1]), None
    if kind == "mlflow-sklearn":
        import mlflow

        m = mlflow.sklearn.load_model(model)
        return (lambda X: m.predict_proba(X)[:, 1]), None
    if kind == "onnxruntime":
        import onnxruntime as ort

        sess = ort.InferenceSession(str(model), providers=["CPUExecutionProvider"])
        iname = sess.get_inputs()[0].name
        outputs = [o.name for o in sess.get_outputs()]
        oname = "probabilities" if "probabilities" in outputs else outputs[-1]
        return (lambda X: sess.run([oname], {iname: X})[0][:, 1]), None
    raise SystemExit("unknown scorer")


def main(argv=None):
    import numpy as np

    ap = argparse.ArgumentParser()
    ap.add_argument("--grs", required=True)
    ap.add_argument("--block-id", required=True)
    ap.add_argument("--contract", required=True)
    ap.add_argument("--tolerance", required=True, type=float)
    ap.add_argument("--scorer", required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--dtype", default="float64", choices=["float64", "float32"])
    args = ap.parse_args(argv)

    grs = json.loads(Path(args.grs).read_text())
    con = json.loads(Path(args.contract).read_text())
    blocks = [b for b in grs["blocks"] if b["block_id"] == args.block_id]
    if len(blocks) != 1:
        raise SystemExit("block not found")
    n, thr = con["input"]["shape"][1], con["threshold"]["value"]
    tol = args.tolerance
    dtype = np.float32 if args.dtype == "float32" else np.float64
    score, digest = make_scorer(args.scorer, args.model)

    res = []
    for k in blocks[0]["cases"]:
        r = {"case_id": k["case_id"], "category": k["category"]}
        if k["category"] == "reject_identity":
            presented = "0" * 64
            r["got"] = "REJ_IDENTITY" if presented != con["model"]["estimator_sha256"] else None
            r["PASS"] = r["got"] == k["expected"]["rejection_code"]
        elif k["category"] == "reject":
            r["got"] = validate(k["input"], k.get("input_is_row_list", True), n)
            r["PASS"] = r["got"] == k["expected"]["rejection_code"]
        else:
            if validate(k["input"], True, n) is not None:
                r.update(PASS=False, error="accept case failed validation")
                res.append(r)
                continue
            s = float(score(np.asarray([k["input"]], dtype=dtype))[0])
            d = abs(s - k["expected"]["measurement_score"])
            r.update(score=s, abs_diff=d,
                     decision_ok=(s >= thr) == k["expected"]["decision_at_threshold"])
            r["PASS"] = d <= tol and r["decision_ok"]
        res.append(r)
    acc = [r for r in res if r["category"] == "accept" and "abs_diff" in r]
    out = {
        "scorer": args.scorer,
        "identity_layer": None if digest is None else digest == con["model"]["estimator_sha256"],
        "presented_artifact_sha256": digest,
        "tolerance": tol,
        "threshold": thr,
        "n_features": n,
        "cases": len(res),
        "passed": sum(bool(r["PASS"]) for r in res),
        "by_category": {
            c: {"total": sum(r["category"] == c for r in res),
                "passed": sum(r["category"] == c and bool(r["PASS"]) for r in res)}
            for c in ("accept", "reject", "reject_identity")
        },
        "accept_max_abs_diff": max((r["abs_diff"] for r in acc), default=None),
        "per_case": res,
    }
    out["PASS"] = out["passed"] == len(res) and len(res) > 0 and out["identity_layer"] in (None, True)
    print(json.dumps(out, sort_keys=True))
    return 0 if out["PASS"] else 1


if __name__ == "__main__":
    sys.exit(main())
