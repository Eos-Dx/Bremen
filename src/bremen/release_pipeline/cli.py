"""``python -m bremen.release_pipeline <stage> ...`` — the only entry point.

Every stage: emits ``started`` then exactly one of ``succeeded`` / ``failed``
/ ``blocked`` / ``skipped`` (xrd.release-pipeline.event.v1), writes its stage
report and updates ``PIPELINE_RUN.json``.  Exit codes: 0 succeeded/skipped,
1 failed, 2 blocked.  Stages are idempotent: a stage whose report already
says ``succeeded`` and whose outputs still verify is skipped
(``ALREADY_SUCCEEDED``) unless ``--force``.

Commands::

  resolve          --run-id R --model-uri models:/<name>/<int> [--binding-root DIR]
  build | onnx | qualify | worker-validate | publish  --run-id R
  deploy           --run-id R [--namespace research-staging]   (pointer + receipt; no Docker)
  deploy-verify    --run-id R   (Worker image: discovery, install, golden inference, attribution)
  deploy-and-verify --run-id R --authorization RECORD   (deploy, then deploy-verify always;
                   PIPELINE_RUN.json deployment_status is VERIFIED only if verification passed)
  rollback         --run-id R --model-id NAME [--to previous|none|<receipt>]
                   [--restore <receipt>] [--smoke --image <image id>]
  run              --run-id R --model-uri ... [--binding-root DIR]   (all stages in order)
  prefetch-wheels  --run-id R   (operator action OUTSIDE the runner: public wheels ->
                                 private mirror, hashes recorded; the runner never fetches)
"""

from __future__ import annotations

import argparse
import sys
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from bremen.release_pipeline.context import (
    PipelineEnv,
    RunContext,
    deployment_status,
    utc_now,
)
from bremen.release_pipeline.errors import StageBlocked, StageError

__all__ = ["main", "run_stage"]

EXIT = {"succeeded": 0, "skipped": 0, "failed": 1, "blocked": 2}


def _bind_from_resolve(ctx: RunContext) -> None:
    summary = ctx.read_run_summary()
    ctx.model_uri = ctx.model_uri or summary.get("model_uri", "")
    ctx.labels = list(summary.get("labels", []))
    ctx.release_id = summary.get("release_id")
    ctx.manifest_sha256 = summary.get("manifest_sha256")
    ctx.request_id = summary.get("request_id")


def run_stage(ctx: RunContext, stage: str, fn: Callable[[], dict[str, Any]], *,
              force: bool = False) -> int:
    if not force and stage not in ("rollback",):
        previous = (ctx.read_run_summary().get("stages") or {}).get(stage)
        if previous and previous.get("status") == "succeeded":
            try:
                ctx.load_stage_report(stage)
                ctx.emit(stage, "started")
                ctx.emit(stage, "skipped", duration_s=0.0, reason_code="ALREADY_SUCCEEDED")
                return 0
            except StageError:
                pass
    started, t0 = utc_now(), time.monotonic()
    ctx.emit(stage, "started")
    report: dict[str, Any] = {"model_uri": ctx.model_uri, "started_utc": started}
    try:
        result = fn()
        status = result.pop("status", "succeeded")
        report.update(result)
        report["status"] = status
        report.setdefault("reason_code", None)
    except StageError as exc:
        report.update(exc.payload)
        report.update(status=exc.status, reason_code=exc.reason_code, detail=exc.detail)
    except Exception as exc:  # noqa: BLE001 - recorded, never swallowed silently
        report.update(status="failed", reason_code="INTERNAL_ERROR",
                      detail=f"{type(exc).__name__}: {str(exc)[:300]}")
        traceback.print_exc(file=sys.stderr)
    duration = time.monotonic() - t0
    report.update(
        model_uri=ctx.model_uri, labels=list(ctx.labels),
        release_id=report.get("release_id") or ctx.release_id,
        manifest_sha256=report.get("manifest_sha256") or ctx.manifest_sha256,
        finished_utc=utc_now(), duration_s=round(duration, 3),
        runner_id=ctx.env.get("XRD_RUNNER_ID"), workflow_run_id=ctx.env.get("XRD_WORKFLOW_RUN_ID"),
        inputs={s: ctx.report_sha256(s) for s in
                ("resolve", "build", "onnx", "qualify", "worker-validate", "publish", "deploy",
                 "deploy-verify")
                if s != stage and ctx.report_sha256(s)},
    )
    ctx.release_id = report["release_id"]
    ctx.manifest_sha256 = report["manifest_sha256"]
    digest = ctx.write_stage_report(stage, report)
    ctx.emit(stage, report["status"], duration_s=duration,
             reason_code=report.get("reason_code") if report["status"] != "succeeded" else None,
             counts=report.get("counts"))
    print(f"{stage}: {report['status']}"
          + (f" [{report.get('reason_code')}] {report.get('detail', '')}" if report.get("reason_code") else "")
          + f" (report sha256 {digest[:16]}, {duration:.1f}s)")
    return EXIT[report["status"]]


def deploy_and_verify(ctx: RunContext, stages: Mapping[str, Callable[[], dict[str, Any]]],
                      *, force: bool = False) -> int:
    """Deploy, then always verify the deployment.

    The exit code is 0 only when the deployment is VERIFIED; a deployment
    whose verification failed exits non-zero and is recorded as
    ``VERIFICATION_FAILED`` in ``PIPELINE_RUN.json``, never as verified.
    """
    code = run_stage(ctx, "deploy", stages["deploy"], force=force)
    if code != 0:
        return code
    # Verification always runs after a (re)deploy; never skipped as "already
    # succeeded", because a new receipt needs its own verification.
    code = run_stage(ctx, "deploy-verify", stages["deploy-verify"], force=True)
    status = deployment_status(ctx.read_run_summary().get("stages") or {})
    print(f"deployment_status: {status}")
    if status != "VERIFIED":
        return code or 1
    return 0


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m bremen.release_pipeline")
    sub = ap.add_subparsers(dest="command", required=True)

    def add(name: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name)
        p.add_argument("--run-id", required=True)
        p.add_argument("--force", action="store_true")
        return p

    for name in ("resolve", "run"):
        p = add(name)
        p.add_argument("--model-uri", required=True)
        p.add_argument("--binding-root", default=None)
        p.add_argument("--request-id", default=None, help="release request id (propagated)")
        p.add_argument("--expect-artifact-sha256", default=None)
        p.add_argument("--expect-toc-sha256", default=None)
        p.add_argument("--expect-pipeline-commit", default=None)
    for name in ("build", "qualify", "worker-validate", "publish", "prefetch-wheels"):
        add(name)
    p = add("onnx")
    p.add_argument("--reuse-record", default=None,
                   help="prior ONNX export record (reuse instead of re-export; verified by hash)")
    p.add_argument("--reuse-grs-run", default=None, help="prior L5 onnxruntime GRS run JSON")
    for name in ("deploy", "deploy-verify", "deploy-and-verify"):
        p = add(name)
        p.add_argument("--namespace", default="research-staging")
        if name in ("deploy", "deploy-and-verify"):
            p.add_argument("--authorization", default=None,
                           help="owner xrd.deployment-authorization.v1 record (required)")
    p = add("research-catalog-sync")
    p.add_argument("--namespace", default="research-staging")
    p = add("production-catalog-sync")
    p.add_argument("--records-file", required=True,
                   help="the release controller's active production promotion records (JSON list)")
    p.add_argument("--tier", choices=("production", "engineering"), default="production",
                   help="engineering: the isolated synthetic-fixture catalog (ENGINEERING_TEST_ONLY)")
    p = add("rollback")
    p.add_argument("--model-id", required=True)
    p.add_argument("--to", default="previous")
    p.add_argument("--restore", default=None)
    p.add_argument("--namespace", default="research-staging")
    p.add_argument("--smoke", action="store_true")
    p.add_argument("--image", default=None)
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    env = PipelineEnv.from_environ()
    try:
        env.require("XRD_PRIVATE_STORE", "XRD_EVIDENCE_ROOT", "XRD_RUNNER_ID")
        ctx = RunContext(run_id=args.run_id, env=env)
    except StageBlocked as exc:
        print(f"{args.command}: blocked [{exc.reason_code}] {exc.detail}", file=sys.stderr)
        return 2
    _bind_from_resolve(ctx)
    from bremen.release_pipeline import build, deploy, resolve, scoring, worker

    if args.command in ("resolve", "run"):
        if ctx.model_uri and ctx.model_uri != args.model_uri:
            print("resolve: blocked [RUN_MODEL_MISMATCH]", file=sys.stderr)
            return 2
        ctx.model_uri = args.model_uri
        if ctx.request_id and args.request_id and ctx.request_id != args.request_id:
            print("resolve: blocked [RUN_REQUEST_MISMATCH]", file=sys.stderr)
            return 2
        ctx.request_id = args.request_id or ctx.request_id
    stages: dict[str, Callable[[], dict[str, Any]]] = {
        "resolve": lambda: resolve.resolve_stage(
            ctx, model_uri=args.model_uri, binding_root=args.binding_root,
            expect_artifact_sha256=args.expect_artifact_sha256,
            expect_toc_sha256=args.expect_toc_sha256,
            expect_pipeline_commit=args.expect_pipeline_commit, request_id=args.request_id),
        "build": lambda: build.build_stage(ctx),
        "onnx": lambda: scoring.onnx_stage(ctx, reuse_record=getattr(args, "reuse_record", None),
                                           reuse_grs_run=getattr(args, "reuse_grs_run", None)),
        "qualify": lambda: scoring.qualify_stage(ctx),
        "worker-validate": lambda: worker.worker_validate_stage(ctx),
        "publish": lambda: deploy.publish_stage(ctx),
        "deploy": lambda: deploy.deploy_stage(ctx, namespace=getattr(args, "namespace", "research-staging"),
                                              authorization=getattr(args, "authorization", None)),
        "deploy-verify": lambda: deploy.deploy_verify_stage(
            ctx, namespace=getattr(args, "namespace", "research-staging")),
    }
    if args.command == "run":
        for stage in ("resolve", "build", "onnx", "qualify", "worker-validate", "publish"):
            code = run_stage(ctx, stage, stages[stage], force=args.force)
            if code != 0:
                return code
        return deploy_and_verify(ctx, stages, force=args.force)
    if args.command == "deploy-and-verify":
        return deploy_and_verify(ctx, stages, force=args.force)
    if args.command == "rollback":
        return run_stage(ctx, "rollback", lambda: deploy.rollback_stage(
            ctx, model_id=args.model_id, to=args.to, namespace=args.namespace,
            restore=args.restore, smoke=args.smoke, image=args.image), force=True)
    if args.command == "research-catalog-sync":
        return run_stage(ctx, "research-catalog-sync", lambda: deploy.research_catalog_sync_stage(
            ctx, namespace=args.namespace), force=True)
    if args.command == "production-catalog-sync":
        from bremen.release_pipeline.production_promotion import (
            production_catalog_sync_stage,
        )

        return run_stage(ctx, "production-catalog-sync", lambda: production_catalog_sync_stage(
            ctx, records_file=args.records_file, tier=args.tier), force=True)
    if args.command == "prefetch-wheels":
        from bremen.release_pipeline.context import read_json
        from bremen.release_pipeline.target import (
            load_target_profile,
            prefetch_wheels,
            repo_root,
        )

        report = ctx.load_stage_report("resolve")
        resolved = read_json(ctx.from_store_key(report["outputs"]["resolved"]))
        toc = read_json(ctx.from_store_key(resolved["records"]["toc"]))
        requirements, _ = build.release_requirements(toc)
        profile = load_target_profile(repo_root())
        out = prefetch_wheels(profile, requirements, env.store / "wheelhouse" / profile.mirror_tag)
        print(f"prefetch-wheels: added {len(out['added'])} wheels; mirror has {out['mirror_wheels']}")
        return 0
    return run_stage(ctx, args.command, stages[args.command], force=args.force)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
