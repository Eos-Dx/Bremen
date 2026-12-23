"""Bremen Research page (``/demo/research``) and unified model selector (``/demo/models``).

One page builder, two entry points:

- ``/demo/models`` — the unified model selector: MRI clinical models (the
  existing ``/demo/api/models`` catalog, opening the existing Control Room /
  Model Runner / report flow unchanged) and research models (the Research API
  v1, research users only) in separate, clearly labelled groups.
- ``/demo/research`` — the research group alone (never calls the MRI API).

Research workflow (M-REAL-DATA-RESEARCH-POLICY-01): the primary input is an
authorized real H5 source; when none is available or authorized the page
shows the actual blocker (for example ``study_authorization_required``) and
never substitutes synthetic data.  Release fixtures are offered only as
clearly labelled engineering checks, excluded from any ranking.  Research
scores are never presented as clinical probabilities.

Reuses the Start page design tokens and card styles (``start_page_ui._CSS``)
and the Control Room session-token convention (``bremen_access_token`` /
refresh via ``/demo/api/auth/refresh``).
"""

from __future__ import annotations

from bremen.start_page_ui import _CSS as _START_CSS

_RESEARCH_CSS = """
.research-banner{background:var(--tint-pending);border:1px solid var(--status-pending);border-radius:var(--radius-card);padding:var(--sp-12) var(--sp-16);font-size:var(--fs-13);color:var(--text-primary);margin-bottom:var(--sp-24)}
.research-banner strong{display:block;font-size:var(--fs-14);margin-bottom:var(--sp-4)}
.group{margin-bottom:var(--sp-24)}
.group-title{font-size:var(--fs-17);font-weight:600;margin-bottom:var(--sp-4)}
.group-note{font-size:var(--fs-13);color:var(--text-secondary);margin-bottom:var(--sp-12)}
.pill{display:inline-block;border-radius:var(--radius-pill);padding:2px 10px;font-size:var(--fs-11);font-weight:600;margin-right:var(--sp-4);background:var(--tint-accent);color:var(--accent)}
.pill-warn{background:var(--tint-pending);color:var(--status-pending)}
.pill-error{background:var(--tint-error);color:var(--status-error)}
.panel{background:var(--bg-surface);border:1px solid var(--border);border-radius:var(--radius-card);padding:var(--sp-16) var(--sp-24);margin-bottom:var(--sp-16)}
.panel h2{font-size:var(--fs-17);margin-bottom:var(--sp-8)}
.panel h3{font-size:var(--fs-14);margin:var(--sp-16) 0 var(--sp-8)}
.kv{display:grid;grid-template-columns:200px 1fr;gap:var(--sp-4) var(--sp-12);font-size:var(--fs-13)}
.kv dt{color:var(--text-secondary)}
.kv dd{word-break:break-all}
.run-row{display:flex;gap:var(--sp-12);align-items:center;flex-wrap:wrap;margin-top:var(--sp-12)}
select{font:inherit;font-size:var(--fs-14);padding:6px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg-surface)}
.blocker{border-left:4px solid var(--status-error);background:var(--tint-error);padding:var(--sp-8) var(--sp-12);font-size:var(--fs-13);margin-top:var(--sp-8)}
.blocker code{font-weight:600}
.engineering{margin-top:var(--sp-16);border-top:1px dashed var(--border);padding-top:var(--sp-12)}
.engineering summary{cursor:pointer;font-size:var(--fs-13);color:var(--text-secondary)}
table.results{width:100%;border-collapse:collapse;font-size:var(--fs-13);margin-top:var(--sp-8)}
table.results th,table.results td{border-bottom:1px solid var(--border);padding:4px 6px;text-align:left;vertical-align:top;word-break:break-all}
.match{color:var(--status-available);font-weight:600}
.mismatch{color:var(--status-error);font-weight:600}
"""

_SHARED_JS = r"""
var baseUrl='__BASE_URL__';
var V1=baseUrl+'/demo/api/research/v1';
function ss(){try{return window.sessionStorage}catch(e){return null}}
function token(){var s=ss();return s?s.getItem('bremen_access_token'):null}
function toLogin(){window.location.href='/demo/login'}
function el(tag,cls,text){var e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined&&text!==null)e.textContent=String(text);return e}
function kv(list,k,v){list.appendChild(el('dt','',k));list.appendChild(el('dd','',(v===undefined||v===null||v==='')?'—':v))}
function setMsg(id,text){var m=document.getElementById(id);if(m)m.textContent=text||''}
function clear(id){var n=document.getElementById(id);if(n)n.textContent='';return n}
"""

_MRI_JS = r"""
function loadMriModels(){
  var grid=clear('mri-grid');
  fetch(baseUrl+'/demo/api/models').then(function(r){return r.json()}).then(function(data){
    var models=(data.models||[]);
    if(!models.length){grid.appendChild(el('div','start-empty-title','No MRI models configured.'));return}
    models.forEach(function(m){
      var avail=m.availability==='available';
      var card=el('div','model-card'+(avail?'':' disabled'));card.setAttribute('role','radio');card.setAttribute('aria-checked','false');
      if(avail)card.tabIndex=0;
      var radio=el('div','model-radio');radio.appendChild(el('div','model-radio-dot'));card.appendChild(radio);
      var body=el('div','model-info');body.appendChild(el('div','model-name',m.display_name||m.model_id));
      body.appendChild(el('div','model-meta','Version: '+(m.model_version||'unknown')));
      body.appendChild(el('div','model-status-rail '+(avail?'available':'unavailable'),avail?'Available':'Unavailable'));
      card.appendChild(body);
      if(avail){
        var pick=function(){
          document.querySelectorAll('#mri-grid .model-card').forEach(function(c){c.classList.remove('selected');c.setAttribute('aria-checked','false')});
          card.classList.add('selected');card.setAttribute('aria-checked','true');
          var btn=document.getElementById('mri-cta');btn.disabled=false;
          btn.onclick=function(){window.location.href=baseUrl+'/demo/control-room?workflow_id='+encodeURIComponent(m.workflow_id||'bremen')+'&model_id='+encodeURIComponent(m.model_id)};
        };
        card.onclick=pick;card.onkeydown=function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();pick()}};
      }
      grid.appendChild(card);
    });
  }).catch(function(){grid.appendChild(el('div','start-empty-title','MRI model catalog unavailable.'))});
}
"""

_RESEARCH_JS = r"""
var state={model:null,detail:null};
function authFetch(url,opts){
  opts=opts||{};var h=opts.headers||{};var t=token();
  if(!t)return Promise.resolve({status:401,json:function(){return Promise.resolve({error:'login_required'})}});
  h['Authorization']='Bearer '+t;opts.headers=h;
  return fetch(url,opts).then(function(r){
    if(r.status!==401)return r;
    var s=ss();var rt=s&&s.getItem('bremen_refresh_token');if(!rt)return r;
    return fetch(baseUrl+'/demo/api/auth/refresh',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({refresh_token:rt})})
      .then(function(rr){return rr.json().then(function(d){return {ok:rr.ok,d:d}})})
      .then(function(x){if(!x.ok||!x.d.access_token)return r;
        s.setItem('bremen_access_token',x.d.access_token);s.setItem('bremen_refresh_token',x.d.refresh_token);
        s.setItem('bremen_token_expires',String(Date.now()+x.d.expires_in*1000));
        h['Authorization']='Bearer '+x.d.access_token;return fetch(url,opts)});
  });
}
function getJson(url,opts){return authFetch(url,opts).then(function(r){return r.json().then(function(d){return {s:r.status,d:d}})})}
function blocker(parent,code,text){var b=el('div','blocker');b.appendChild(el('code','',code));b.appendChild(document.createTextNode(' — '+text));parent.appendChild(b);return b}
function newRequestId(){
  if(window.crypto&&window.crypto.randomUUID)return 'ui-'+window.crypto.randomUUID();
  return 'ui-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2,12);
}
function loadResearchModels(){
  var grid=clear('research-grid');
  if(!token()){
    if(RESEARCH_ONLY){toLogin();return}
    var b=blocker(grid,'login_required','Research models are visible to authorized research users only. ');
    var a=el('a','','Sign in');a.href='/demo/login';b.appendChild(a);return;
  }
  getJson(V1+'/models').then(function(x){
    if(x.s===401){blocker(grid,'login_required','Your session has expired; sign in again.');return}
    if(x.s===403){blocker(grid,x.d.error||'research_access_denied','This account is not an authorized research user.');return}
    if(x.s!==200){blocker(grid,x.d.error||String(x.s),'Research catalog unavailable.');return}
    var models=x.d.models||[];
    setMsg('research-caption','Research catalog: '+models.length+' model(s) · last discovery '+(x.d.last_discovery_at||'—'));
    if(!models.length){grid.appendChild(el('div','start-empty-title','No research models published yet.'));return}
    models.forEach(function(m){
      var card=el('div','model-card');card.setAttribute('role','radio');card.setAttribute('aria-checked','false');card.tabIndex=0;
      var radio=el('div','model-radio');radio.appendChild(el('div','model-radio-dot'));card.appendChild(radio);
      var body=el('div','model-info');body.appendChild(el('div','model-name',m.display_name));
      var meta=el('div','model-meta');
      [['RESEARCH ONLY','pill-warn'],['NOT CLINICALLY VALIDATED','pill-error'],['v'+m.model_version,''],
       ['input: '+((m.input_requirements||{}).status||'—'),'']].forEach(function(p){meta.appendChild(el('span','pill '+p[1],p[0]))});
      body.appendChild(meta);body.appendChild(el('div','model-detail',m.model_id+' · release '+m.release_id));card.appendChild(body);
      var pick=function(){
        document.querySelectorAll('#research-grid .model-card').forEach(function(c){c.classList.remove('selected');c.setAttribute('aria-checked','false')});
        card.classList.add('selected');card.setAttribute('aria-checked','true');selectResearch(m.model_id);
      };
      card.onclick=pick;card.onkeydown=function(e){if(e.key==='Enter')pick()};
      grid.appendChild(card);
    });
  }).catch(function(){});
}
function selectResearch(modelId){
  state.model=modelId;var panel=document.getElementById('research-detail');panel.hidden=false;
  document.getElementById('detail-title').textContent=modelId;setMsg('detail-msg','Verifying release manifest…');
  var list=clear('detail-kv');clear('result');clear('schema-kv');setMsg('run-msg','');
  getJson(V1+'/models/'+encodeURIComponent(modelId)).then(function(x){
    if(x.s!==200){setMsg('detail-msg','Unavailable: '+(x.d.error||x.s));return}
    var d=x.d;state.detail=d;setMsg('detail-msg','Release manifest verified (digest, schema, identity).');
    var req=d.input_requirements||{};var ext=req.required_extractor||{};var thr=d.frozen_threshold||{};var q=d.qualification||{};
    kv(list,'Model',d.display_name+' · v'+d.model_version);kv(list,'Release',d.release_id);kv(list,'Release digest',d.release_digest);
    kv(list,'Input',(req.primary_input||'—')+' ('+(req.supported_container_formats||[]).join(', ')+' '+(req.supported_schema_versions||[]).join(', ')+')');
    kv(list,'Feature contract',req.feature_contract_id);kv(list,'Required extractor',(ext.status||'—')+(ext.installed?' · '+ext.installed.extractor_id+' '+ext.installed.version:''));
    kv(list,'Frozen threshold',thr.value===null||thr.value===undefined?'unavailable':thr.value+' (read-only, from release)');
    kv(list,'Qualification',[q.status_label,q.scientific_status,q.clinical_validation].filter(Boolean).join(' · '));
    kv(list,'Clinical use',q.clinical_use);kv(list,'Real-data execution',req.real_data_execution+' · study authorization '+req.study_authorization);
    var sel=clear('fixture');
    ((d.engineering_checks||{}).fixtures||[]).forEach(function(f){var o=el('option','',f.fixture_id);o.value=f.fixture_id;sel.appendChild(o)});
    document.getElementById('check-btn').disabled=!sel.options.length;
    loadSources();
  });
}
function loadSources(){
  var sel=clear('source');var box=clear('source-msg');
  document.getElementById('run-btn').disabled=true;document.getElementById('schema-btn').disabled=true;
  document.getElementById('units-btn').disabled=true;clear('units');document.getElementById('units-row').hidden=true;
  getJson(V1+'/sources').then(function(x){
    if(x.s!==200){blocker(box,x.d.error||String(x.s),'Research sources unavailable.');return}
    var srcs=x.d.sources||[];
    if(!srcs.length){blocker(box,x.d.blocker||'no_sources','No authorized real H5 source is available. Synthetic data is not substituted.');return}
    srcs.forEach(function(s){var o=el('option','',s.label+' · '+s.size_bytes+' bytes');o.value=s.source_id;sel.appendChild(o)});
    document.getElementById('run-btn').disabled=false;document.getElementById('schema-btn').disabled=false;
    document.getElementById('units-btn').disabled=false;
  });
}
function detectSchema(){
  var sid=document.getElementById('source').value;if(!sid||!state.model)return;
  var list=clear('schema-kv');setMsg('schema-msg','Detecting schema…');
  getJson(V1+'/sources/'+encodeURIComponent(sid)+'/schema?model_id='+encodeURIComponent(state.model)).then(function(x){
    if(x.s!==200){setMsg('schema-msg','Unavailable: '+(x.d.error||x.s));return}
    setMsg('schema-msg','Aggregate compatibility report (no patient-level fields).');
    var c=x.d.compatibility||{};var rep=c.report||{};var counts=rep.counts||{};var mc=x.d.model_compatibility||{};
    kv(list,'Container schema',c.status+' · '+((c.identity||{}).format||'—')+' '+((c.identity||{}).schema_version||''));
    kv(list,'Adapter',(c.adapter||{}).name+' '+((c.adapter||{}).version||''));kv(list,'Source digest',x.d.source_sha256);
    kv(list,'Measurements',counts.measurements);kv(list,'By role',JSON.stringify(rep.measurements_by_role||{}));
    kv(list,'Reasons',(c.reasons||[]).join(', '));kv(list,'Model compatibility',(mc.status||'—')+' '+(mc.reasons||[]).join(', '));
  });
}
function submitJob(source,extra){
  if(!state.model)return;clear('result');setMsg('run-msg','Submitting…');
  var body={request_id:newRequestId(),model_id:state.model,source:source};
  Object.keys(extra||{}).forEach(function(k){body[k]=extra[k]});
  getJson(V1+'/jobs',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)}).then(function(x){
      if(x.s!==202&&x.s!==200){var box=clear('result');blocker(box,x.d.error||String(x.s),'Job refused.');setMsg('run-msg','');return}
      poll(x.d.job_id);
  });
}
function selectedUnits(){
  var sel=document.getElementById('units');
  return Array.prototype.filter.call(sel.options,function(o){return o.selected}).map(function(o){return o.value});
}
function runSource(){
  var sid=document.getElementById('source').value;if(!sid)return;
  var units=selectedUnits();
  if(units.length>MAX_UNITS){setMsg('run-msg','Select at most '+MAX_UNITS+' units.');return}
  var all=document.getElementById('confirm-all');
  if(!units.length&&!(all&&all.checked)){
    setMsg('run-msg','No units selected: tick "Score every unit in the container" to confirm a full-container run, or select units.');return}
  submitJob({kind:'research_source',source_id:sid},units.length?{units:units}:null);
}
function listUnits(){
  var sid=document.getElementById('source').value;if(sid)submitJob({kind:'research_source',source_id:sid},{operation:'preflight'});
}
function fillUnits(d){
  var sel=clear('units');
  (d.results||[]).forEach(function(r){
    var o=el('option','',r.analysis_unit_id+' · '+r.status);o.value=r.analysis_unit_id;
    if(r.status!=='PREFLIGHT_READY')o.disabled=true;sel.appendChild(o);
  });
  document.getElementById('units-row').hidden=!(d.results||[]).length;
}
var MAX_UNITS=10;
function runCheck(){var f=document.getElementById('fixture').value;if(f)submitJob({kind:'engineering_check',fixture_id:f})}
var LABEL={QUEUED:'Queued',RUNNING:'Running in the Model Runner (first run installs the verified release; this can take a few minutes)…'};
function poll(jobId){
  getJson(V1+'/jobs/'+encodeURIComponent(jobId)).then(function(x){
    var d=x.d;if(d.status==='QUEUED'||d.status==='RUNNING'){setMsg('run-msg',LABEL[d.status]);setTimeout(function(){poll(jobId)},2000);return}
    renderJob(d);
  });
}
function renderJob(d){
  if(d.operation==='preflight'&&d.status==='COMPLETED'){fillUnits(d)}
  var box=clear('result');setMsg('run-msg','');
  var head=el('dl','kv');box.appendChild(head);
  kv(head,'Job',d.job_id);kv(head,'Input',d.input_label+(d.input_label==='ENGINEERING_CHECK_ONLY'?' — synthetic fixture, excluded from ranking':''));
  kv(head,'Status',d.status+(d.outcome?' · '+d.outcome:''));kv(head,'Ranking eligible',d.ranking_eligible?'yes':'no');
  if(d.data_use_class)kv(head,'Data use',d.data_use_class);
  if(d.operation)kv(head,'Operation',d.operation);
  if((d.context||{}).unit_selection)kv(head,'Selected units',d.context.unit_selection.length);
  if(d.status==='REFUSED'){blocker(box,(d.refusal||{}).code||'refused',(d.refusal||{}).reason||'');return}
  if(d.status==='FAILED'){blocker(box,d.error||'failed','The job failed before producing results.');return}
  if(!(d.results||[]).length){blocker(box,d.outcome||'UNAVAILABLE','No result is available. '+(((d.context||{}).preparation||{}).reasons||[]).join(', '));return}
  var t=el('table','results');var hr=el('tr');
  ['Unit','Status','Research score (not a clinical probability)','Registered class','Frozen threshold','Release executed by Worker','Reasons'].forEach(function(h){hr.appendChild(el('th','',h))});
  t.appendChild(hr);
  d.results.forEach(function(r){
    var tr=el('tr');var rel=r.executed_release||{};
    [r.analysis_unit_id,r.status,r.research_score===null?'—':r.research_score,
     r.predicted_class===null?'—':(r.predicted_class+(r.registered_class_label?' ('+r.registered_class_label+')':'')),
     (r.frozen_threshold||{}).value,rel.manifest_digest||('none ('+rel.attribution+')'),(r.reasons||[]).join(', ')].forEach(function(v){tr.appendChild(el('td','',v===undefined||v===null?'—':v))});
    t.appendChild(tr);
  });
  box.appendChild(t);
  var ref=(d.provenance||{}).golden_reference;
  if(ref&&ref.expected&&d.results.length===1){
    var r=d.results[0],e=ref.expected,ok;
    if(e.status==='ok'){ok=r.status==='EVALUATED'&&Math.abs((r.research_score||0)-e.probability)<=1e-9&&r.predicted_class===e.prediction}
    else{ok=r.status==='UNAVAILABLE'&&(r.reasons||[]).indexOf(e.safe_reason)>=0}
    box.appendChild(el('p',ok?'match':'mismatch',(ok?'Matches':'Differs from')+' golden reference '+ref.case_id+' (engineering check)'));
  }
}
window.researchRunSource=runSource;window.researchListUnits=listUnits;window.researchRunCheck=runCheck;window.researchDetectSchema=detectSchema;
"""

_RESEARCH_GROUP = """
<section class="group" aria-labelledby="research-group-title">
  <div class="group-title" id="research-group-title">Research models</div>
  <div class="research-banner" role="note">
    <strong>Research only · Not clinically validated · Not part of MRI triage</strong>
    Research models run on authorized real H5 sources. Real-data research execution requires a
    study authorization covering the exact container; without it the job is refused and the
    actual blocker is shown. Synthetic data is never substituted. Research scores are not
    clinical probabilities.
  </div>
  <div class="model-grid" id="research-grid" aria-label="Research models">
    <div class="start-empty"><div class="start-empty-title">Loading research catalog…</div></div>
  </div>
  <div class="catalog-caption" id="research-caption"></div>

  <div class="panel" id="research-detail" hidden>
    <h2 id="detail-title"></h2>
    <p class="start-subtitle" id="detail-msg"></p>
    <dl class="kv" id="detail-kv"></dl>
    <h3>Real H5 source</h3>
    <div class="run-row">
      <label for="source">Authorized source</label>
      <select id="source"></select>
      <button class="btn-primary" id="schema-btn" onclick="researchDetectSchema()" disabled>Detect schema</button>
      <button class="btn-primary" id="units-btn" onclick="researchListUnits()" disabled>Preflight: list units</button>
      <button class="btn-primary" id="run-btn" onclick="researchRunSource()" disabled>Run research job</button>
    </div>
    <div id="units-row" hidden>
      <label for="units">Units to score (optional, up to 10; none selected = all units)</label>
      <select id="units" multiple size="6"></select>
    </div>
    <label class="confirm-all"><input type="checkbox" id="confirm-all"> Score every unit in the container (required when no units are selected)</label>
    <div id="source-msg"></div>
    <p class="start-subtitle" id="schema-msg"></p>
    <dl class="kv" id="schema-kv"></dl>
    <p class="start-subtitle" id="run-msg" aria-live="polite"></p>
    <div id="result"></div>
    <details class="engineering">
      <summary>Engineering checks (synthetic release fixtures · ENGINEERING CHECK ONLY · excluded from ranking)</summary>
      <div class="run-row">
        <label for="fixture">Synthetic fixture</label>
        <select id="fixture"></select>
        <button class="btn-primary" id="check-btn" onclick="researchRunCheck()" disabled>Run engineering check</button>
      </div>
    </details>
  </div>
</section>
"""

_MRI_GROUP = """
<section class="group" aria-labelledby="mri-group-title">
  <div class="group-title" id="mri-group-title">MRI clinical models</div>
  <div class="group-note">MRI triage decision support (technical demo, not clinically validated).
  Opens the existing Control Room, Model Runner and report.</div>
  <div class="model-grid" id="mri-grid" role="radiogroup" aria-label="MRI clinical models">
    <div class="start-empty"><div class="start-empty-title">Loading models…</div></div>
  </div>
  <div class="start-actions"><button class="btn-primary" id="mri-cta" disabled>Open Control Room</button></div>
</section>
"""


def _page(*, base_url: str, include_mri: bool) -> str:
    title = "Bremen — Models" if include_mri else "Bremen — Research"
    brand = "Bremen · Models" if include_mri else "Bremen · Research"
    question = ("MRI clinical models and research models" if include_mri
                else "Research-only models from the research catalog")
    groups = (_MRI_GROUP if include_mri else "") + _RESEARCH_GROUP
    js = _SHARED_JS + (_MRI_JS if include_mri else "") + _RESEARCH_JS
    boot = "loadMriModels();loadResearchModels();" if include_mri else "loadResearchModels();"
    footer_links = ('<a href="/demo">MRI triage start page</a> &middot; <a href="/demo/research">Research</a>'
                    if include_mri else '<a href="/demo">MRI triage</a> &middot; <a href="/demo/models">All models</a>')
    heading = "Select a model" if include_mri else "Research models"
    research_only = "false" if include_mri else "true"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>{_START_CSS}{_RESEARCH_CSS}</style>
</head>
<body>
<div class="start-page">
  <div class="start-header">
    <div>
      <div class="start-brand">{brand}</div>
      <div class="start-question">{question}</div>
    </div>
  </div>
  <div class="start-content">
    <h1 class="start-title">{heading}</h1>
    {groups}
  </div>
  <div class="start-footer">
    <p>Bremen — research outputs are research-only and never clinical probabilities. Not clinically validated.
    {footer_links}</p>
  </div>
</div>
<script>
(function(){{
var RESEARCH_ONLY={research_only};
{js.replace("__BASE_URL__", base_url)}
{boot}
}})();
</script>
</body>
</html>"""


def build_research_page(base_url: str = "http://localhost:8000") -> str:
    """Build the Research page HTML (research group only; never calls the MRI API)."""
    return _page(base_url=base_url, include_mri=False)


def build_model_selector_page(base_url: str = "http://localhost:8000") -> str:
    """Build the unified model selector (MRI clinical + research groups)."""
    return _page(base_url=base_url, include_mri=True)
