"""Feature-extractor selection and research feature preparation (synthetic only).

A fake extractor stands in for the scientific feature library; it carries no
scientific mathematics (values are derived from frame bytes only).
"""

from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace

import h5py
import pytest

from bremen.platform.models import research
from bremen.platform.research import feature_extractors as fx
from bremen.platform.research.feature_preparation import (
    FEATURE_VECTOR_H5_SCHEMA,
    STATUS_NOT_EVALUABLE,
    STATUS_OK,
    prepare_research_features,
    write_worker_input,
)
from bremen.platform.sources.xrd_session_inventory import build_measurement_inventory
from tests.synthetic_xrd_session import standard_sessions, write_container

CONTRACT = "synthetic-feature-contract.v1"
ORDERING = "0" * 64
N = 3


class FakeExtractor:
    contract_id = CONTRACT
    extractor_id = "synthetic-extractor"
    version = "0.0.1"

    def __init__(self, *, requirements=None, lineage=None, behaviour=None):
        self._requirements = {"roles": ["TISSUE_SAMPLE"], "requires_poni": True, "n_features": N}
        self._requirements.update(requirements or {})
        self._lineage = {"preprocessing": "synthetic", "feature_ordering_sha256": ORDERING}
        self._lineage.update(lineage or {})
        self.behaviour = behaviour or (lambda m: None)
        self.calls = []

    def lineage(self):
        return dict(self._lineage)

    def requirements(self):
        return dict(self._requirements)

    def geometry_family_from_poni(self, text):
        return "family-a" if "Distance" in text else None

    def extract(self, m):
        self.calls.append(m)
        override = self.behaviour(m)
        if override is not None:
            return override
        b = m["frame_bytes"]
        return {"values": [float(len(b)), float(b[-1]), float(sum(b) % 101)],
                "valid": [True, True, True], "qc": {"ok": True},
                "provenance": {"x": 1}, "status": "OK", "reasons": []}


class EP:
    def __init__(self, name, obj=None, error=None):
        self.name, self._obj, self._error = name, obj, error

    def load(self):
        if self._error:
            raise self._error
        return self._obj


def records(*extractors):
    return fx.discover_extractors(lambda: [EP(f"ep{i}", e) for i, e in enumerate(extractors)])


def feature_vector(**extra):
    block = {"feature_set": CONTRACT, "n_features": N, "feature_ordering_sha256": ORDERING,
             "aggregation": "median"}
    block.update(extra)
    return block


@pytest.fixture()
def inventory(tmp_path):
    return build_measurement_inventory(write_container(tmp_path / "c.h5", standard_sessions()))


# --- registry ---------------------------------------------------------------


def test_entry_point_group_name():
    assert fx.ENTRY_POINT_GROUP == "xrd.feature_extractors"


def test_discovery_records_problems_without_raising():
    class NoExtract:
        contract_id, extractor_id, version = CONTRACT, "x", "1"

    recs = fx.discover_extractors(lambda: [
        EP("good", FakeExtractor()), EP("factory", FakeExtractor),
        EP("broken", error=ImportError("secret /path")), EP("bad", NoExtract()),
    ])
    assert [(r.entry_point, r.usable, r.problem) for r in recs] == [
        ("good", True, None), ("factory", True, None),
        ("broken", False, "load_failed"), ("bad", False, "missing_method:lineage"),
    ]


def test_select_by_contract_id_and_lineage_digest():
    ext = FakeExtractor()
    selected = fx.select_extractor(CONTRACT, records=records(ext))
    assert selected.extractor is ext
    assert selected.lineage_sha256 == fx.canonical_sha256(ext.lineage())
    assert selected.identity()["extractor_id"] == "synthetic-extractor"


def test_unavailable_ambiguous_and_pinned():
    with pytest.raises(fx.FeatureExtractorError) as exc:
        fx.select_extractor("other-contract", records=records(FakeExtractor()))
    assert exc.value.category == fx.FEATURE_EXTRACTOR_UNAVAILABLE
    a, b = FakeExtractor(), FakeExtractor()
    b.version = "0.0.2"
    with pytest.raises(fx.FeatureExtractorError) as exc:
        fx.select_extractor(CONTRACT, records=records(a, b))
    assert exc.value.category == fx.FEATURE_EXTRACTOR_AMBIGUOUS
    assert fx.select_extractor(CONTRACT, pin={"version": "0.0.2"}, records=records(a, b)).extractor is b
    with pytest.raises(fx.FeatureExtractorError) as exc:
        fx.select_extractor(CONTRACT, pin={"version": "9"}, records=records(a, b))
    assert exc.value.category == fx.FEATURE_EXTRACTOR_UNAVAILABLE


def test_default_discovery_uses_installed_entry_points(monkeypatch):
    seen = {}

    def fake_entry_points(group):
        seen["group"] = group
        return [EP("installed", FakeExtractor())]

    monkeypatch.setattr("importlib.metadata.entry_points", fake_entry_points)
    assert fx.select_extractor(CONTRACT).extractor_id == "synthetic-extractor"
    assert seen["group"] == "xrd.feature_extractors"


# --- preparation --------------------------------------------------------------


def test_prepare_rows_per_organ_for_worker_score_median(inventory):
    ext = FakeExtractor()
    prep = prepare_research_features(inventory, feature_vector(), extractor_records=records(ext))
    assert prep.status == STATUS_OK
    assert len(prep.units) == 2 and all(u.status == STATUS_OK for u in prep.units)
    assert {u.side for u in prep.units} == {"LEFT", "RIGHT"}
    for unit in prep.units:
        assert len(unit.rows) == 3 and len(unit.row_measurement_ids) == 3  # no feature pre-aggregation
    assert len(ext.calls) == 6
    call = ext.calls[0]
    assert set(call) == {"measurement_id", "frame_format", "frame_bytes", "poni_text", "geometry_family", "role"}
    assert call["frame_format"] == "bruker_gfrm" and call["role"] == "TISSUE_SAMPLE"
    assert call["geometry_family"] == "family-a"
    assert call["measurement_id"] == "sha256:" + hashlib.sha256(call["frame_bytes"]).hexdigest()
    prov = prep.provenance
    assert prov["input_source_sha256"] == inventory.source_sha256
    assert prov["extractor"]["lineage_sha256"] == fx.canonical_sha256(ext.lineage())
    assert len(prov["measurement_ids"]) == 6
    assert prov["selection_skipped"] == {"role_not_required": 3}
    text = json.dumps(prep.to_dict())
    assert "SYNTH-SUBJECT-A" not in text and "/sessions/" not in text


def test_extractor_unavailable_is_explicit(inventory):
    prep = prepare_research_features(inventory, feature_vector(feature_set="nope"),
                                     extractor_records=records(FakeExtractor()))
    assert prep.status == fx.FEATURE_EXTRACTOR_UNAVAILABLE and prep.units == ()
    prep = prepare_research_features(inventory, feature_vector(), extractor_records=())
    assert prep.status == fx.FEATURE_EXTRACTOR_UNAVAILABLE


def test_unsupported_inventory_propagates(tmp_path):
    inv = build_measurement_inventory(write_container(tmp_path / "c.h5", standard_sessions(), schema_version="0.2"))
    prep = prepare_research_features(inv, feature_vector(), extractor_records=records(FakeExtractor()))
    assert prep.status == "UNSUPPORTED_SCHEMA" and "schema_version_unsupported" in prep.reasons


def test_not_evaluable_measurement_makes_unit_not_evaluable_by_default(inventory):
    first = {}

    def behaviour(m):
        if not first:
            first["id"] = m["measurement_id"]
            return {"status": "NOT_EVALUABLE", "reasons": ["coverage_insufficient"],
                    "values": None, "valid": None, "qc": {}, "provenance": {}}
        return None

    prep = prepare_research_features(inventory, feature_vector(),
                                     extractor_records=records(FakeExtractor(behaviour=behaviour)))
    statuses = sorted(u.status for u in prep.units)
    assert statuses == [STATUS_NOT_EVALUABLE, STATUS_OK]
    bad = next(u for u in prep.units if u.status == STATUS_NOT_EVALUABLE)
    assert bad.reasons == ("measurement_not_evaluable:coverage_insufficient",)
    assert bad.rows == () and bad.row_measurement_ids == ()
    with pytest.raises(ValueError, match="unit_not_evaluable"):
        write_worker_input(bad, "/nonexistent/never-written.h5", feature_vector=feature_vector())


def test_exclude_policy_records_exclusions(inventory):
    seen = []

    def behaviour(m):
        seen.append(m["measurement_id"])
        if len(seen) == 1:
            return {"status": "OK", "values": [1.0, float("nan"), 2.0], "valid": [True, True, True]}
        return None

    ext = FakeExtractor(requirements={"invalid_measurement_policy": "exclude"}, behaviour=behaviour)
    prep = prepare_research_features(inventory, feature_vector(), extractor_records=records(ext))
    unit = next(u for u in prep.units if seen[0] in u.measurement_ids)
    assert unit.status == STATUS_OK and len(unit.rows) == 2
    assert unit.excluded == {seen[0]: "feature_dims_invalid"}  # non-finite is never valid


def test_feature_level_median_only_when_declared_and_valid_dims_only(inventory):
    count = []

    def behaviour(m):
        count.append(1)
        i = len(count)
        return {"status": "OK", "values": [float(i), 10.0 * i, 5.0],
                "valid": [True, i % 3 != 1, True]}

    prep = prepare_research_features(inventory, feature_vector(feature_aggregation="median"),
                                     extractor_records=records(FakeExtractor(behaviour=behaviour)))
    units = sorted(prep.units, key=lambda u: u.rows[0][0])
    assert [len(u.rows) for u in units] == [1, 1]
    assert units[0].rows[0] == (2.0, 25.0, 5.0)   # dim 1 median over valid {20, 30}
    assert units[1].rows[0] == (5.0, 55.0, 5.0)   # dim 1 median over valid {50, 60}


def test_dimension_without_any_valid_value_is_not_evaluable(inventory):
    def behaviour(m):
        return {"status": "OK", "values": [1.0, 2.0, 3.0], "valid": [True, False, True]}

    prep = prepare_research_features(inventory, feature_vector(feature_aggregation="median"),
                                     extractor_records=records(FakeExtractor(behaviour=behaviour)))
    assert prep.status == "NO_EVALUABLE_UNITS"
    assert all(u.reasons == ("feature_dims_not_evaluable",) for u in prep.units)


def test_no_declared_aggregation_with_several_measurements_is_not_evaluable(inventory):
    prep = prepare_research_features(inventory, feature_vector(aggregation="none"),
                                     extractor_records=records(FakeExtractor()))
    assert all(u.reasons == ("aggregation_not_declared",) for u in prep.units)
    single = prepare_research_features(inventory, feature_vector(aggregation="none", analysis_unit="measurement"),
                                       extractor_records=records(FakeExtractor()))
    assert len(single.units) == 6 and all(u.status == STATUS_OK for u in single.units)


def test_missing_poni_and_geometry_family_requirements(tmp_path):
    sessions = standard_sessions()
    sessions[1].sets[0].poni = None
    inv = build_measurement_inventory(write_container(tmp_path / "c.h5", sessions))
    ext = FakeExtractor(requirements={"invalid_measurement_policy": "exclude"})
    prep = prepare_research_features(inv, feature_vector(), extractor_records=records(ext))
    excluded = [r for u in prep.units for r in u.excluded.values()]
    assert excluded == ["poni_missing"] and len(ext.calls) == 5
    ext2 = FakeExtractor(requirements={"geometry_families": ["family-b"]})
    prep2 = prepare_research_features(inv, feature_vector(), extractor_records=records(ext2))
    assert prep2.status == "NO_EVALUABLE_UNITS" and ext2.calls == []


def test_extractor_exception_is_not_evaluable_without_leaking(inventory):
    def behaviour(m):
        raise RuntimeError("secret detail")

    prep = prepare_research_features(inventory, feature_vector(),
                                     extractor_records=records(FakeExtractor(behaviour=behaviour)))
    assert prep.status == "NO_EVALUABLE_UNITS"
    assert "secret detail" not in json.dumps(prep.to_dict())
    assert prep.units[0].measurements[0].reasons == ("extractor_error",)


def test_contract_mismatches(inventory):
    ext = FakeExtractor(lineage={"feature_ordering_sha256": "f" * 64})
    prep = prepare_research_features(inventory, feature_vector(), extractor_records=records(ext))
    assert prep.status == "FEATURE_CONTRACT_MISMATCH" and prep.reasons == ("feature_ordering_mismatch",)
    prep = prepare_research_features(inventory, feature_vector(n_features=4),
                                     extractor_records=records(FakeExtractor()))
    assert prep.reasons == ("n_features_mismatch",)
    ext = FakeExtractor(requirements={"n_features": None})
    prep = prepare_research_features(inventory, feature_vector(n_features=4), extractor_records=records(ext))
    assert all("measurement_not_evaluable:extractor_feature_count_mismatch" in u.reasons for u in prep.units)


def test_requirements_without_roles_are_refused(inventory):
    ext = FakeExtractor()
    ext._requirements.pop("roles")
    prep = prepare_research_features(inventory, feature_vector(), extractor_records=records(ext))
    assert prep.status == "FEATURE_EXTRACTOR_INVALID" and prep.reasons == ("requirements_roles_missing",)


def test_frame_shared_across_units_blocks_both(tmp_path):
    sessions = standard_sessions()
    sessions[2].sets[0].frame = sessions[1].sets[0].frame
    inv = build_measurement_inventory(write_container(tmp_path / "c.h5", sessions))
    ext = FakeExtractor()
    prep = prepare_research_features(inv, feature_vector(), extractor_records=records(ext))
    assert all(u.reasons == ("duplicate_frame_across_units",) for u in prep.units)
    assert ext.calls == []


def test_worker_input_matches_plugin_reader(inventory, tmp_path):
    from bremen.ml_plugin import feature_vector as plugin

    assert FEATURE_VECTOR_H5_SCHEMA == plugin.FEATURE_VECTOR_H5_SCHEMA
    prep = prepare_research_features(inventory, feature_vector(), extractor_records=records(FakeExtractor()))
    unit = prep.units[0]
    path = tmp_path / "input.h5"
    digest = write_worker_input(unit, str(path), feature_vector=feature_vector())
    assert digest == hashlib.sha256(path.read_bytes()).hexdigest()
    pins = SimpleNamespace(h5_schema=plugin.FEATURE_VECTOR_H5_SCHEMA, feature_set=CONTRACT,
                           feature_ordering_sha256=ORDERING)
    matrix = plugin.read_feature_input(str(path), pins=pins)
    assert matrix.shape == (3, N)


# --- research run path behind the study-authorization gate --------------------


class FakeCatalog:
    def __init__(self, release_dir):
        self.release_dir = release_dir
        self.installed = SimpleNamespace(release_dir=release_dir,
                                         manifest={"model": {"workflow_id": research.RESEARCH_WORKFLOW_ID}})

    def entry(self, model_id):
        return SimpleNamespace(model_id=model_id, model_version="1", _clinical_stage="research")

    def release_cache(self):
        return SimpleNamespace(install=lambda entry: self.installed)


class FakeRuntime:
    def __init__(self):
        self.inputs = []

    def validate_model_input(self, model_input):
        from bremen.contracts.model_runtime import ModelValidation

        with h5py.File(model_input.container_path, "r") as h5:
            self.inputs.append((h5.attrs["feature_set"], h5["features"].shape))
        return ModelValidation(compatible=True)

    def predict_model(self, model_input, on_features=None):
        from bremen.contracts.model_runtime import RuntimePrediction

        return RuntimePrediction(workflow_id=model_input.workflow_id, model_id="m", model_version="1",
                                 result={"probability": 0.5})


@pytest.fixture()
def release_dir(tmp_path):
    configs = tmp_path / "release" / "configs"
    configs.mkdir(parents=True)
    (configs / "runtime.json").write_text(json.dumps({"feature_vector": feature_vector()}))
    return str(tmp_path / "release")


def test_container_run_refused_without_study_authorization(tmp_path, release_dir):
    path = write_container(tmp_path / "c.h5", standard_sessions())
    catalog = FakeCatalog(release_dir)
    for auth in (None, {"study_id": "x"},
                 research.StudyAuthorization("study", frozenset({"0" * 64})),
                 research.StudyAuthorization("study", frozenset({hashlib.sha256(path.read_bytes()).hexdigest()}),
                                             execution_location="remote")):
        with pytest.raises(research.ResearchCatalogError) as exc:
            research.prepare_container_features(catalog, "m", str(path), authorization=auth,
                                                extractor_records=records(FakeExtractor()))
        assert exc.value.category == "study_authorization_required" and exc.value.status_code == 403


def test_authorized_container_run_end_to_end(tmp_path, release_dir):
    path = write_container(tmp_path / "c.h5", standard_sessions())
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    auth = research.StudyAuthorization("synthetic-study", frozenset({digest}))
    catalog = FakeCatalog(release_dir)
    prep, block, installed = research.prepare_container_features(
        catalog, "m", str(path), authorization=auth, extractor_records=records(FakeExtractor()))
    assert prep.status == STATUS_OK and block["feature_set"] == CONTRACT
    with pytest.raises(research.ResearchCatalogError):
        research.run_prepared_units(catalog, "m", prep, block, installed, authorization=None)
    runtime = FakeRuntime()
    out = research.run_prepared_units(catalog, "m", prep, block, installed, authorization=auth, runtime=runtime)
    assert [u["status"] for u in out["units"]] == ["completed", "completed"]
    assert runtime.inputs == [(CONTRACT, (3, N)), (CONTRACT, (3, N))]
    assert out["provenance"]["input_source_sha256"] == digest
    assert "SYNTH-SUBJECT-A" not in json.dumps(out, default=str)
    assert not os.path.exists(os.path.join(release_dir, "input.h5"))


def test_release_without_feature_contract_is_refused(tmp_path):
    path = write_container(tmp_path / "c.h5", standard_sessions())
    rel = tmp_path / "rel" / "configs"
    rel.mkdir(parents=True)
    (rel / "runtime.json").write_text(json.dumps({"feature_vector": {}}))
    auth = research.StudyAuthorization("s", frozenset({hashlib.sha256(path.read_bytes()).hexdigest()}))
    with pytest.raises(research.ResearchCatalogError) as exc:
        research.prepare_container_features(FakeCatalog(str(tmp_path / "rel")), "m", str(path), authorization=auth)
    assert exc.value.category == "release_feature_contract_missing"
