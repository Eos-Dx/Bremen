"""Research models routed through the existing Control Room UI.

The Control Room reuses its model card, Patients List, Analyze button,
Execution Pipeline, decision card, history and Live Events for research
models, but routes them through the existing Research API v1. These tests
pin the routing, the BLOCKED-state rendering and the non-clinical wording.
"""

from __future__ import annotations

import re

from bremen.control_room_ui import build_control_room_page


def _page() -> str:
    return build_control_room_page(base_url="http://localhost:8000")


def _js() -> str:
    m = re.search(r"<script>(.*?)</script>", _page(), re.DOTALL)
    assert m
    return m.group(1)


def test_research_runs_use_existing_research_api_v1_endpoints():
    js = _js()
    assert "'/demo/api/research/v1'" in js
    for path in ("/models", "/sources", "/schema?model_id=", "/jobs"):
        assert path in js
    # Research submissions never go through the MRI job endpoint.
    research_start = js[js.index("function researchStart(){"):js.index("function researchPoll(")]
    assert "/demo/api/jobs" not in research_start
    assert "RV1+'/jobs'" in research_start


def test_existing_control_room_functions_branch_to_research_only_when_active():
    js = _js()
    for fn, call in (
        ("loadContainerCatalog", "researchLoadSources"),
        ("updateReadiness", "researchUpdateReadiness"),
        ("startAnalysis", "researchStart"),
        ("loadJobHistory", "researchHistory"),
    ):
        assert f"function {fn}(){{\n  if(research.active){{{call}();return}}" in js
    assert "var research={active:false" in js


def test_reused_components_and_research_controls_present():
    html = _page()
    for element_id in ("cr-model-info", "cr-container-list", "cr-analyze-btn",
                       "cr-decision-card", "cr-job-list", "cr-event-list",
                       "cr-research-models", "cr-research-info", "cr-analyze-research-btn",
                       "cr-research-confirm", "cr-research-confirm-run"):
        assert f'id="{element_id}"' in html
    # No separate research page is embedded.
    assert 'id="research-grid"' not in html


def test_blocked_state_codes_have_actionable_text():
    js = _js()
    for code in ("study_authorization_required",
                 "research_sources_refused_on_hosted_deployment",
                 "research_upload_refused_on_hosted_deployment",
                 "unit_selection_unknown", "HELD", "NOT_EVALUABLE",
                 "UNSUPPORTED_SCHEMA", "container_schema_unsupported"):
        assert f"{code}:'" in js
    assert "BLOCKED" in js
    assert "<code>'+rEsc(code)+'</code>" in js


def test_non_clinical_wording_and_no_invented_class_labels():
    js = _js()
    assert "Research only &middot; not clinically validated &middot; not for clinical use" in js
    assert "not a clinical probability, uncalibrated" in js
    assert "frozen threshold (research only)" in js
    assert "class label not declared by release" in js
    research_block = js[js.index("var RV1="):js.index("window.openResearchRun=")]
    assert "CANCER" not in research_block
    assert "manifest_digest" in research_block


def test_full_container_research_run_requires_explicit_confirmation():
    js = _js()
    start = js[js.index("function researchStart(){"):js.index("function researchPoll(")]
    # No hidden checkbox: the run starts only after the click-time confirmation.
    assert "research.confirmed!==true)return" in start and "research.confirmed=false" in start
    assert "cr-research-confirm-all" not in _page()
    request = js[js.index("function researchRequestRun(){"):js.index("function researchCancelRun(")]
    assert "c.hidden=false" in request and "researchStart" not in request
    confirm = js[js.index("function researchConfirmRun(){"):js.index("function researchStart(){")]
    assert "research.confirmed=true;researchStart()" in confirm


def test_separate_analyze_research_button_enabled_when_compatible():
    html = _page()
    assert 'id="cr-analyze-btn" onclick="startAnalysis()"' in html
    assert 'id="cr-analyze-research-btn" onclick="researchRequestRun()"' in html
    assert ">Analyze Research</button>" in html
    js = _js()
    ready = js[js.index("function researchUpdateReadiness(){"):js.index("function researchRequestRun(){")]
    assert "getElementById('cr-analyze-research-btn')" in ready
    assert "research.compat==='COMPATIBLE'&&!busy" in ready
    panel = js[js.index("function rShowResearchPanel(on){"):js.index("function researchDeactivate(){")]
    assert "getElementById('cr-analyze-btn');if(mb)mb.classList.toggle('hidden',!!on)" in panel


def test_result_shows_percentage_progress_latency_and_not_evaluable_reason():
    js = _js()
    assert "function rPct(v){return (typeof v==='number'&&isFinite(v))?(v*100).toFixed(1)+'%'" in js
    assert "uncalibrated percentage of the positive-class model score" in js
    assert "measurements_processed" in js and "measurements_total" in js
    assert "rProgress(d);setTimeout(function(){researchPoll(jobId)},2000)" in js
    assert "Date.parse(d.started_at" in js and "Date.parse(d.finished_at" in js
    render = js[js.index("function researchRenderJob(d,httpStatus){"):js.index("function researchRuns(")]
    assert ">NOT_EVALUABLE</div>" in render and "Scientific reason:" in render
    assert "r.status==='EVALUATED'" in render
    # Score/threshold values come from the job result only (no recomputation).
    assert "rPct(sc)" in render and "rPct(thr)" in render


def test_mri_flow_untouched_when_research_inactive():
    js = _js()
    # MRI submission path still posts workflow_id/model_id/source_id to the MRI jobs API.
    start = js[js.index("function startAnalysis(){"):js.index("function loadReadiness(")]
    assert "_authFetch(baseUrl+'/demo/api/jobs'" in start
    assert "body.source_id=selectedSource.id" in start
    assert "fetch(baseUrl+'/demo/api/models')" in js


def test_hosted_patients_list_and_additive_hosted_research_path():
    js = _js()
    assert "var RH=baseUrl+'/demo/api/research/hosted/v1';" in js
    hosted = js[js.index("function researchLoadHostedSources("):js.index("function researchSelectSource(")]
    # Reuses the existing hosted catalog; no duplicate catalog endpoint.
    assert "rJson(baseUrl+'/demo/api/h5/containers')" in hosted
    assert 'data-source-kind="hosted"' in hosted
    sources = js[js.index("function researchLoadSources(){"):js.index("function researchLoadHostedSources(")]
    assert "researchLoadHostedSources(code)" in sources
    compat = js[js.index("function researchCheckCompatibility(){"):js.index("function researchUpdateReadiness(")]
    assert "RH+'/sources/'" in compat and "/compatibility?model_id=" in compat
    start = js[js.index("function researchStart(){"):js.index("function researchPoll(")]
    assert "hosted?RH+'/jobs':RV1+'/jobs'" in start and "'hosted_h5_source'" in start
    assert "/demo/api/jobs" not in start
    assert "rJobBase(jobId)+'/jobs/'" in js
    for code in ("hosted_source_unavailable", "hosted_h5_storage_not_configured", "hosted_source_too_large",
                 "hosted_source_read_failed", "no_hosted_containers"):
        assert f"{code}:'" in js


def test_synthetic_engineering_inputs_are_separate_and_use_the_existing_engineering_check_job():
    page, js = _page(), _js()
    # A separate, clearly labelled card; never mixed into the Patients List.
    assert 'id="cr-eng-card"' in page and 'id="cr-eng-list"' in page
    assert "ENGINEERING CHECK ONLY" in page and "not patient data" in page
    loader = js[js.index("function researchLoadFixtures("):js.index("function researchSelectSource(")]
    assert "cr-eng-list" in loader and "cr-container-list" not in loader
    assert "engineering_checks" in loader  # the selected release's own fixtures only
    # Submitted through the same Analyze Research path and Research API v1 job endpoint.
    start = js[js.index("function researchStart(){"):js.index("function researchPoll(")]
    assert "kind:'engineering_check',fixture_id:research.source.id" in start
    assert "RV1+'/jobs'" in start and "/demo/api/jobs" not in start
    confirm = js[js.index("function researchRequestRun("):js.index("function researchCancelRun(")]
    assert "not patient data" in confirm
    # The result is identified as an engineering test, with the golden comparison.
    note = js[js.index("function rEngineeringNote("):js.index("function researchRuns(")]
    assert "ENGINEERING TEST" in note and "golden reference" in note
