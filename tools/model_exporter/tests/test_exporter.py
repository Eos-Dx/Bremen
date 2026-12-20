import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

import yaml
from bremen_exporter.builder import pins
from bremen_exporter.bundle import (
    DESCRIPTOR,
    HDF4_MAGIC,
    HDF5_MAGIC,
    INDEX,
    PILOT_LIMIT,
    digest,
    doctor,
    jsonbytes,
    pack,
    verify,
)
from bremen_exporter.cli import key_for, receive, submit, unpack

EXAMPLE = Path(__file__).resolve().parents[1] / "examples/scientific-project"


class ExporterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "project"
        shutil.copytree(EXAMPLE, self.source)
        self.bundle = self.root / "source.zip"

    def tearDown(self):
        self.tmp.cleanup()

    def create(self):
        return pack(self.source, self.bundle)

    def test_roundtrip_multi_file(self):
        self.assertEqual(doctor(self.source)["status"], "SOURCE_LAYOUT_OK")
        r = self.create()
        self.assertEqual(r["sha256"], digest(self.bundle))
        out = self.root / "out"
        out.mkdir()
        verify(self.bundle, out, r["sha256"])
        for p in self.source.rglob("*"):
            if p.is_file():
                self.assertEqual(
                    p.read_bytes(), (out / p.relative_to(self.source)).read_bytes()
                )

    def test_deterministic_bundle(self):
        first = self.create()
        second = pack(self.source, self.root / "second.zip")
        self.assertEqual(first["sha256"], second["sha256"])

    def test_wrong_expected_digest(self):
        self.create()
        with self.assertRaisesRegex(ValueError, "DIGEST_MISMATCH"):
            verify(self.bundle, expected_sha="0" * 64)

    def test_output_no_overwrite(self):
        self.create()
        with self.assertRaisesRegex(ValueError, "OUTPUT_EXISTS"):
            self.create()

    def test_missing_artifact(self):
        (self.source / "artifacts/model.json").unlink()
        with self.assertRaisesRegex(ValueError, "REQUIRED_FILE"):
            self.create()

    def test_secret_blocked(self):
        (self.source / "configs/.env").write_text("x")
        with self.assertRaisesRegex(ValueError, "EXCLUDED_PATH"):
            self.create()

    def test_symlink_blocked(self):
        (self.source / "configs/link").symlink_to(self.source / "artifacts/model.json")
        with self.assertRaisesRegex(ValueError, "SYMLINK"):
            self.create()

    def test_syntax_error(self):
        (self.source / "src/demo_science/inference.py").write_text("def broken(")
        with self.assertRaises(SyntaxError):
            self.create()

    def test_traversal_rejected(self):
        self.create()
        with zipfile.ZipFile(self.bundle, "a") as z:
            z.writestr("../escape", "bad")
        with self.assertRaisesRegex(ValueError, "UNSAFE_PATH"):
            verify(self.bundle)

    def test_undeclared_file_rejected(self):
        self.create()
        with zipfile.ZipFile(self.bundle, "a") as z:
            z.writestr("configs/extra", "bad")
        with self.assertRaisesRegex(ValueError, "UNDECLARED"):
            verify(self.bundle)

    def test_tampered_bytes(self):
        self.create()
        other = self.root / "tampered.zip"
        with zipfile.ZipFile(self.bundle) as zs, zipfile.ZipFile(other, "w") as zd:
            for i in zs.infolist():
                b = zs.read(i)
                if i.filename == "artifacts/model.json":
                    b = b"X" + b[1:]
                zd.writestr(i.filename, b)
        with self.assertRaisesRegex(ValueError, "HASH_MISMATCH"):
            verify(other)

    def test_bad_pins(self):
        p = self.root / "bad.txt"
        p.write_text("numpy>=1.0\n")
        with self.assertRaisesRegex(ValueError, "EXACT_ONE_LINE_PINS"):
            pins(p)
        p.write_text("numpy==2.5.4\n")
        self.assertEqual(pins(p)[0], {"numpy": "2.5.4"})

    def test_submit_uses_only_intake_and_conditional_put(self):
        r = self.create()
        a = argparse.Namespace(
            bundle=str(self.bundle),
            sha256=r["sha256"],
            bucket="matur-misc-uk",
            region="eu-west-2",
            profile=None,
        )

        def fake(args, ns):
            self.assertEqual(args[:2], ["s3api", "put-object"])
            self.assertEqual(args[args.index("--key") + 1], key_for(r["sha256"]))
            self.assertEqual(args[args.index("--if-none-match") + 1], "*")
            self.assertEqual(digest(Path(args[args.index("--body") + 1])), r["sha256"])
            return {}

        with patch("bremen_exporter.cli.aws", side_effect=fake):
            self.assertEqual(submit(a)["status"], "UPLOADED_TO_STAGING")

    def test_receive_digest_checked(self):
        r = self.create()
        a = argparse.Namespace(
            sha256=r["sha256"],
            output=str(self.root / "received.zip"),
            bucket="matur-misc-uk",
            region="eu-west-2",
            profile=None,
        )

        def fake(args, ns):
            self.assertEqual(args[args.index("--key") + 1], key_for(r["sha256"]))
            shutil.copyfile(self.bundle, args[-1])
            return {}

        with patch("bremen_exporter.cli.aws", side_effect=fake):
            self.assertEqual(receive(a)["status"], "STAGING_RECEIVED")

    def test_invalid_sha_cannot_choose_key(self):
        with self.assertRaisesRegex(ValueError, "BAD_SHA256"):
            key_for("../releases/foo")

    def pilot_source(self):
        descriptor = self.source / DESCRIPTOR
        data = json.loads(descriptor.read_text())
        data["release_id"] = "bremen-demo-synthetic-oidc-123-1"
        descriptor.write_bytes(jsonbytes(data))
        return self.create()

    def namespace(self, *, pilot=False, sha=None, **changes):
        fields = {
            "bundle": str(self.bundle),
            "sha256": sha,
            "output": str(self.root / "received.zip"),
            "bucket": "matur-misc-uk",
            "region": "eu-west-2",
            "profile": None,
            "pilot": pilot,
        }
        fields.update(changes)
        return argparse.Namespace(**fields)

    def test_clinical_extensions_everywhere(self):
        for suffix in (".H5", ".HDF5", ".HE5", ".HDF", ".HDF4", ".DCM", ".DICOM"):
            with self.subTest(suffix=suffix):
                f = self.source / ("configs/renamed" + suffix)
                f.write_bytes(b"synthetic bytes")
                for action in (lambda: doctor(self.source), self.create):
                    with self.assertRaisesRegex(ValueError, "CLINICAL_FILE_EXTENSION"):
                        action()
                f.unlink()

    def test_clinical_signatures_at_standard_offsets(self):
        cases = (
            HDF5_MAGIC,
            bytes(512) + HDF5_MAGIC,
            bytes(1024) + HDF5_MAGIC,
            HDF4_MAGIC,
            bytes(128) + b"DICM",
        )
        f = self.source / "configs/renamed.bin"
        for content in cases:
            with self.subTest(size=len(content), magic=content[-8:]):
                f.write_bytes(content)
                for action in (lambda: doctor(self.source), self.create):
                    with self.assertRaisesRegex(ValueError, "CLINICAL_FILE_SIGNATURE"):
                        action()
        f.unlink()

    def crafted_archive(self, path, content):
        self.create()
        output = self.root / "crafted.zip"
        with (
            zipfile.ZipFile(self.bundle) as original,
            zipfile.ZipFile(output, "w") as forged,
        ):
            index = json.loads(original.read(INDEX))
            index["files"].append(
                {
                    "path": path,
                    "size_bytes": len(content),
                    "sha256": hashlib.sha256(content).hexdigest(),
                }
            )
            for n in original.namelist():
                if n != INDEX:
                    forged.writestr(n, original.read(n))
            forged.writestr(path, content)
            forged.writestr(INDEX, jsonbytes(index))
        return output

    def test_crafted_archive_rejected_verify_unpack_receive_submit(self):
        forged = self.crafted_archive("configs/renamed.dat", bytes(512) + HDF5_MAGIC)
        sha = digest(forged)
        with self.assertRaisesRegex(ValueError, "CLINICAL_FILE_SIGNATURE"):
            verify(forged)
        dest = self.root / "unpacked"
        with self.assertRaisesRegex(ValueError, "CLINICAL_FILE_SIGNATURE"):
            unpack(self.namespace(bundle=str(forged), output=str(dest), sha=sha))
        self.assertFalse(dest.exists())
        with patch("bremen_exporter.cli.aws") as mock:
            with self.assertRaisesRegex(ValueError, "CLINICAL_FILE_SIGNATURE"):
                submit(self.namespace(bundle=str(forged), sha=sha))
            mock.assert_not_called()

        def fake(args, _):
            shutil.copyfile(forged, args[-1])
            return {}

        with (
            patch("bremen_exporter.cli.aws", side_effect=fake),
            self.assertRaisesRegex(ValueError, "CLINICAL_FILE_SIGNATURE"),
        ):
            receive(self.namespace(sha=sha))
        self.assertFalse((self.root / "received.zip").exists())

    def test_crafted_archive_uppercase_extension_rejected(self):
        forged = self.crafted_archive("configs/scan.H5", b"raw")
        with self.assertRaisesRegex(ValueError, "CLINICAL_FILE_EXTENSION"):
            verify(forged)

    def test_pilot_only_exact_fixture(self):
        r = self.pilot_source()
        self.assertEqual(verify(self.bundle, pilot=True)["sha256"], r["sha256"])
        (self.source / "artifacts/model.json").write_text('{"weights":[0,0],"bias":0}')
        altered = self.root / "altered.zip"
        pack(self.source, altered)
        with self.assertRaisesRegex(ValueError, "PILOT_FIXTURE_HASH_MISMATCH"):
            verify(altered, pilot=True)
        self.assertEqual(verify(altered)["status"], "VERIFIED_BYTES")

    def test_pilot_rejects_ordinary_fixture_and_destination_override(self):
        self.create()
        with patch("bremen_exporter.cli.aws") as mock:
            with self.assertRaisesRegex(ValueError, "PILOT_RELEASE_ID_REQUIRED"):
                submit(self.namespace(pilot=True))
            with self.assertRaisesRegex(ValueError, "PILOT_DESTINATION_FIXED"):
                submit(self.namespace(pilot=True, bucket="other-bucket"))
            with self.assertRaisesRegex(ValueError, "PILOT_DESTINATION_FIXED"):
                receive(self.namespace(pilot=True, sha="0" * 64, region="us-east-1"))
            mock.assert_not_called()

    def test_pilot_conditional_duplicate_and_prefix(self):
        r = self.pilot_source()
        a = self.namespace(pilot=True, sha=r["sha256"])
        calls = 0

        def fake(args, _):
            nonlocal calls
            calls += 1
            self.assertEqual(args[:2], ["s3api", "put-object"])
            self.assertEqual(
                args[args.index("--key") + 1], key_for(r["sha256"], pilot=True)
            )
            self.assertNotEqual(key_for(r["sha256"], pilot=True), key_for(r["sha256"]))
            self.assertEqual(args[args.index("--if-none-match") + 1], "*")
            self.assertEqual(digest(args[args.index("--body") + 1]), r["sha256"])
            if calls == 2:
                raise ValueError("AWS_CLI_FAILED: (PreconditionFailed)")
            return {}

        with patch("bremen_exporter.cli.aws", side_effect=fake):
            self.assertEqual(submit(a)["status"], "UPLOADED_TO_STAGING")
            with self.assertRaisesRegex(ValueError, "PreconditionFailed"):
                submit(a)
        self.assertEqual(calls, 2)

    def test_pilot_receive_preflight_and_digest(self):
        r = self.pilot_source()
        a = self.namespace(pilot=True, sha=r["sha256"])
        etag = '"' + "a" * 32 + '"'
        calls = []

        def fake(args, _):
            calls.append(args[1])
            self.assertEqual(
                args[args.index("--key") + 1], key_for(r["sha256"], pilot=True)
            )
            if args[1] == "head-object":
                return {"ContentLength": self.bundle.stat().st_size, "ETag": etag}
            self.assertEqual(args[args.index("--if-match") + 1], etag)
            shutil.copyfile(self.bundle, args[-1])
            return {}

        with patch("bremen_exporter.cli.aws", side_effect=fake):
            self.assertEqual(receive(a)["sha256"], r["sha256"])
        self.assertEqual(calls, ["head-object", "get-object"])
        self.assertEqual(verify(a.output, pilot=True)["status"], "VERIFIED_BYTES")

    def test_pilot_receive_size_rejected_before_get(self):
        with patch(
            "bremen_exporter.cli.aws", return_value={"ContentLength": PILOT_LIMIT + 1}
        ) as mock:
            with self.assertRaisesRegex(ValueError, "PILOT_ARCHIVE_SIZE_INVALID"):
                receive(self.namespace(pilot=True, sha="0" * 64))
            self.assertEqual(mock.call_count, 1)
            self.assertEqual(mock.call_args.args[0][:2], ["s3api", "head-object"])

    def test_pilot_archive_and_sha_constraints(self):
        self.bundle.write_bytes(bytes(PILOT_LIMIT + 1))
        with patch("bremen_exporter.cli.aws") as mock:
            with self.assertRaisesRegex(ValueError, "PILOT_ARCHIVE_TOO_LARGE"):
                submit(self.namespace(pilot=True))
            with self.assertRaisesRegex(ValueError, "BAD_SHA256"):
                receive(self.namespace(pilot=True, sha="../models/x"))
            mock.assert_not_called()

    def test_pilot_role_generator_defaults_to_isolated_prefix(self):
        generator = EXAMPLE.parents[1] / "aws/prepare_roles.py"
        out = self.root / "iam"
        result = subprocess.run(
            [
                sys.executable,
                str(generator),
                "--account",
                "851725451903",
                "--repo",
                "Eos-Dx/Bremen",
                "--output",
                str(out),
            ],
            check=True,
            text=True,
            capture_output=True,
        )
        self.assertIn("No AWS API calls were made", result.stdout)
        for purpose, action in (("submit", "s3:PutObject"), ("intake", "s3:GetObject")):
            trust = json.loads((out / f"{purpose}-trust.json").read_text())[
                "Statement"
            ][0]
            condition = trust["Condition"]["StringEquals"]
            self.assertEqual(
                condition,
                {
                    "token.actions.githubusercontent.com:aud": "sts.amazonaws.com",
                    "token.actions.githubusercontent.com:sub": f"repo:Eos-Dx/Bremen:environment:model-{purpose}",
                    "token.actions.githubusercontent.com:ref": "refs/heads/main",
                },
            )
            policy = json.loads((out / f"{purpose}-policy.json").read_text())[
                "Statement"
            ]
            self.assertEqual(len(policy), 1)
            self.assertEqual(policy[0]["Action"], action)
            self.assertEqual(
                policy[0]["Resource"],
                "arn:aws:s3:::matur-misc-uk/bremen/self-service/pilot-inbox/*/scientific-package.zip",
            )
            if purpose == "submit":
                self.assertEqual(
                    policy[0]["Condition"], {"StringEquals": {"s3:if-none-match": "*"}}
                )
            else:
                self.assertNotIn("Condition", policy[0])


class WorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        root = Path(__file__).resolve().parents[3] / ".github/workflows"
        cls.ci, cls.submit, cls.intake = [
            yaml.load((root / name).read_text(), Loader=yaml.BaseLoader)
            for name in (
                "bremen-model-exporter-ci.yml",
                "bremen-model-source-submit.yml",
                "bremen-model-source-intake.yml",
            )
        ]

    def test_pins_and_no_direct_run_expression_or_pr_target(self):
        allowed = {
            "actions/checkout": "11bd71901bbe5b1630ceea73d27597364c9af683",
            "actions/setup-python": "a26af69be951a213d495a4c3e4e4022e16d87065",
            "aws-actions/configure-aws-credentials": "789683517d297d8e6dae7a179e3ab5483a61a739",
        }
        for w in (self.ci, self.submit, self.intake):
            self.assertNotIn("pull_request_target", w["on"])
            self.assertIn(w["permissions"], ({}, {"contents": "read"}))
            for job in w["jobs"].values():
                if "uses" in job:
                    self.assertEqual(
                        job["uses"],
                        "./.github/workflows/bremen-model-source-intake.yml",
                    )
                for step in job.get("steps", []):
                    if "uses" in step:
                        action, pin = step["uses"].split("@")
                        self.assertRegex(pin, r"^[0-9a-f]{40}$")
                        self.assertEqual(pin, allowed[action])
                        if action == "actions/checkout":
                            self.assertEqual(
                                step["with"]["persist-credentials"], "false"
                            )
                        if action == "aws-actions/configure-aws-credentials":
                            self.assertEqual(
                                step["with"]["allowed-account-ids"], "851725451903"
                            )
                            self.assertEqual(job["permissions"]["id-token"], "write")
                            self.assertIn(
                                job["environment"], ("model-submit", "model-intake")
                            )
                    if "run" in step:
                        self.assertNotIn("${{", step["run"])

    def test_probe_separation_and_main_gates(self):
        self.assertEqual(set(self.submit["on"]), {"workflow_dispatch"})
        self.assertEqual(set(self.intake["on"]), {"workflow_call"})
        self.assertEqual(
            set(self.submit["on"]["workflow_dispatch"]["inputs"]), {"mode"}
        )
        self.assertNotIn("id-token", str(self.ci))
        self.assertNotIn("configure-aws-credentials", str(self.ci))
        for w, names in (
            (self.submit, ("probe-submit", "negative-probe")),
            (self.intake, ("probe",)),
        ):
            for name in names:
                steps = w["jobs"][name]["steps"]
                self.assertNotIn("actions/checkout", str(steps))
                self.assertNotRegex(
                    str(steps), r"s3api|bremen_exporter|scientific-package.zip"
                )
        neg = self.submit["jobs"]["negative-probe"]
        self.assertIn("github.ref != 'refs/heads/main'", neg["if"])
        self.assertIn("exit 1", neg["steps"][-1]["run"])
        for w, names in (
            (self.submit, ("roundtrip-submit", "roundtrip-intake")),
            (self.intake, ("roundtrip",)),
        ):
            for name in names:
                self.assertIn("github.ref == 'refs/heads/main'", w["jobs"][name]["if"])

    def test_intake_only_approved_caller_and_successful_upload(self):
        job = self.submit["jobs"]["roundtrip-intake"]
        self.assertEqual(job["needs"], "roundtrip-submit")
        self.assertIn("needs.roundtrip-submit.result == 'success'", job["if"])
        self.assertEqual(
            job["with"]["source_sha256"],
            "${{ needs.roundtrip-submit.outputs.source_sha256 }}",
        )
        validate = self.intake["jobs"]["validate-request"]["steps"][0]
        self.assertIn("bremen-model-source-submit.yml@refs/heads/main", validate["run"])
        self.assertIn("^[0-9a-f]{64}$", validate["run"])
        self.assertEqual(validate["env"]["CALLER_REF"], "${{ github.workflow_ref }}")
        for name in ("probe", "roundtrip"):
            job = self.intake["jobs"][name]
            self.assertEqual(job["needs"], "validate-request")
            self.assertIn("needs.validate-request.result == 'success'", job["if"])
        upload = self.submit["jobs"]["roundtrip-submit"]["steps"][-1]["run"]
        self.assertEqual(len(re.findall(r"subprocess.run\(cmd,", upload)), 2)
        self.assertIn("PreconditionFailed", upload)
        self.assertIn("--pilot", upload)
        download = self.intake["jobs"]["roundtrip"]["steps"][-1]["run"]
        for cmd in ("receive --pilot", "verify --pilot", "unpack --pilot"):
            self.assertIn(cmd, download)
        self.assertNotRegex(
            download, r"bremen_exporter build|pip install|upload-artifact"
        )

    def test_pinned_build_tools(self):
        install = self.ci["jobs"]["qualify-synthetic"]["steps"][2]["run"]
        self.assertIn("ruff==0.15.20", install)
        self.assertIn("setuptools==84.2.1", install)
        self.assertIn("ruff check tools/model_exporter", str(self.ci))


if __name__ == "__main__":
    unittest.main()
