"""Generic, deterministic, read-only ONNX export (skl2onnx, float64).

Generalisation of ``onnx-qual/code/onnx_export.py``: the expected estimator
digest, feature count, dtype and graph name are arguments; the graph name is
fixed (skl2onnx's default is a random uuid4, the only non-deterministic
field).  The export runs twice and must be byte-identical.

Runs inside the pinned ONNX environment (``$XRD_ONNX_PYTHON``) as
``python -I onnx_export.py --artifact ... --expected-sha256 ... --n-features
... --dtype float64 --graph-name ... --out model.onnx``.  Standalone.

Exit codes: 0 exported; 4 NOT_COMPATIBLE (reason in the JSON); 3 identity
failure; 1 other failure.  Never modifies the estimator file.
"""

import argparse
import hashlib
import json
import platform
import sys
from pathlib import Path


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--artifact", required=True)
    ap.add_argument("--expected-sha256", required=True)
    ap.add_argument("--n-features", required=True, type=int)
    ap.add_argument("--dtype", default="float64", choices=["float64", "float32"])
    ap.add_argument("--graph-name", required=True)
    ap.add_argument("--out", required=True)
    args = ap.parse_args(argv)
    rec = {"schema": "xrd.release-pipeline.onnx-export.v1"}
    src, out = Path(args.artifact), Path(args.out)
    h0 = _sha(src)
    rec["estimator_sha256_before"] = h0
    if h0 != args.expected_sha256:
        rec["status"] = "IDENTITY_MISMATCH"
        print(json.dumps(rec))
        return 3

    import joblib
    import numpy
    import onnx
    import onnxruntime
    import skl2onnx
    import sklearn
    from skl2onnx import convert_sklearn
    from skl2onnx.common.data_types import DoubleTensorType, FloatTensorType

    rec["versions"] = {
        "python": platform.python_version(), "platform": platform.platform(),
        "numpy": numpy.__version__, "sklearn": sklearn.__version__,
        "joblib": joblib.__version__, "skl2onnx": skl2onnx.__version__,
        "onnx": onnx.__version__, "onnxruntime": onnxruntime.__version__,
    }
    model = joblib.load(src)
    rec["estimator_type"] = type(model).__name__
    rec["steps"] = [type(s).__name__ for _, s in model.steps] if hasattr(model, "steps") else None
    final = model.steps[-1][1] if hasattr(model, "steps") else model
    if not callable(getattr(final, "predict_proba", None)):
        rec.update(status="NOT_COMPATIBLE", reason="final estimator has no predict_proba")
        print(json.dumps(rec))
        return 4
    tensor = DoubleTensorType if args.dtype == "float64" else FloatTensorType

    def export(target):
        onx = convert_sklearn(
            model, initial_types=[("X", tensor([None, args.n_features]))],
            options={id(final): {"zipmap": False}}, target_opset=None,
        )
        onx.graph.name = args.graph_name
        target.write_bytes(onx.SerializeToString())

    try:
        export(out)
    except Exception as exc:  # noqa: BLE001 - unsupported family / operator
        rec.update(status="NOT_COMPATIBLE", reason=f"skl2onnx: {type(exc).__name__}")
        print(json.dumps(rec))
        return 4
    second = out.with_name(out.name + ".determinism-check")
    export(second)
    deterministic = second.read_bytes() == out.read_bytes()
    second.unlink()
    onnx.checker.check_model(str(out))
    h1 = _sha(src)
    mo = onnx.load(str(out))
    sess = onnxruntime.InferenceSession(str(out), providers=["CPUExecutionProvider"])

    def io(xs):
        return [{"name": x.name, "type": x.type,
                 "shape": [d if isinstance(d, int) else None for d in x.shape]} for x in xs]

    rec.update(
        status="EXPORTED",
        deterministic=deterministic,
        estimator_sha256_after=h1,
        estimator_unmodified=h0 == h1 == args.expected_sha256,
        model_onnx_sha256=_sha(out),
        model_onnx_bytes=out.stat().st_size,
        opsets={o.domain or "ai.onnx": o.version for o in mo.opset_import},
        ir_version=mo.ir_version,
        producer=f"{mo.producer_name} {mo.producer_version}",
        inputs=io(sess.get_inputs()),
        outputs=io(sess.get_outputs()),
        zipmap=False,
        graph_name=mo.graph.name,
        precision=args.dtype,
        checker="onnx.checker.check_model PASS",
    )
    print(json.dumps(rec, sort_keys=True))
    return 0 if deterministic and rec["estimator_unmodified"] else 1


if __name__ == "__main__":
    sys.exit(main())
