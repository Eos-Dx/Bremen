"""Bremen Research page (``/demo/research``).

Research-only models from the research catalog, run on the synthetic fixtures
shipped inside their verified releases.  Reuses the Start page design tokens
and card styles (``start_page_ui._CSS``) and the Control Room session-token
convention (``bremen_access_token`` / refresh via ``/demo/api/auth/refresh``).
Never lists or runs MRI triage models.
"""

from __future__ import annotations

from bremen.start_page_ui import _CSS as _START_CSS

_RESEARCH_CSS = """
.research-banner{background:var(--tint-pending);border:1px solid var(--status-pending);border-radius:var(--radius-card);padding:var(--sp-12) var(--sp-16);font-size:var(--fs-13);color:var(--text-primary);margin-bottom:var(--sp-24)}
.research-banner strong{display:block;font-size:var(--fs-14);margin-bottom:var(--sp-4)}
.pill{display:inline-block;border-radius:var(--radius-pill);padding:2px 10px;font-size:var(--fs-11);font-weight:600;margin-right:var(--sp-4);background:var(--tint-accent);color:var(--accent)}
.pill-warn{background:var(--tint-pending);color:var(--status-pending)}
.pill-error{background:var(--tint-error);color:var(--status-error)}
.panel{background:var(--bg-surface);border:1px solid var(--border);border-radius:var(--radius-card);padding:var(--sp-16) var(--sp-24);margin-bottom:var(--sp-16)}
.panel h2{font-size:var(--fs-17);margin-bottom:var(--sp-8)}
.kv{display:grid;grid-template-columns:180px 1fr;gap:var(--sp-4) var(--sp-12);font-size:var(--fs-13)}
.kv dt{color:var(--text-secondary)}
.kv dd{word-break:break-all}
.run-row{display:flex;gap:var(--sp-12);align-items:center;flex-wrap:wrap;margin-top:var(--sp-12)}
select{font:inherit;font-size:var(--fs-14);padding:6px 10px;border:1px solid var(--border);border-radius:6px;background:var(--bg-surface)}
.match{color:var(--status-available);font-weight:600}
.mismatch{color:var(--status-error);font-weight:600}
"""

_JS = r"""
<script>
(function(){
var baseUrl='__BASE_URL__';
var state={models:[],model:null,detail:null};
function ss(){try{return window.sessionStorage}catch(e){return null}}
function token(){var s=ss();return s?s.getItem('bremen_access_token'):null}
function toLogin(){window.location.href='/demo/login'}
function authFetch(url,opts){
  opts=opts||{};var h=opts.headers||{};var t=token();if(!t){toLogin();return Promise.reject(new Error('login'))}
  h['Authorization']='Bearer '+t;opts.headers=h;
  return fetch(url,opts).then(function(r){
    if(r.status!==401)return r;
    var s=ss();var rt=s&&s.getItem('bremen_refresh_token');if(!rt){toLogin();return r}
    return fetch(baseUrl+'/demo/api/auth/refresh',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({refresh_token:rt})})
      .then(function(rr){return rr.json().then(function(d){return {ok:rr.ok,d:d}})})
      .then(function(x){if(!x.ok||!x.d.access_token){toLogin();return r}
        s.setItem('bremen_access_token',x.d.access_token);s.setItem('bremen_refresh_token',x.d.refresh_token);
        s.setItem('bremen_token_expires',String(Date.now()+x.d.expires_in*1000));
        h['Authorization']='Bearer '+x.d.access_token;return fetch(url,opts)});
  });
}
function el(tag,cls,text){var e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined&&text!==null)e.textContent=String(text);return e}
function kv(list,k,v){list.appendChild(el('dt','',k));list.appendChild(el('dd','',(v===undefined||v===null||v==='')?'—':v))}
function setMsg(id,text){var m=document.getElementById(id);m.textContent=text||''}
function loadModels(){
  authFetch(baseUrl+'/demo/api/research/models').then(function(r){return r.json().then(function(d){return {s:r.status,d:d}})}).then(function(x){
    var grid=document.getElementById('model-grid');grid.textContent='';
    if(x.s!==200){grid.appendChild(el('div','start-empty-title','Research catalog unavailable: '+(x.d.error||x.s)));return}
    state.models=x.d.models||[];
    document.getElementById('catalog-caption').textContent='Research catalog: '+x.d.available_count+' model(s) · last discovery '+(x.d.last_discovery_at||'—');
    if(!state.models.length){grid.appendChild(el('div','start-empty-title','No research models published yet.'));return}
    state.models.forEach(function(m){
      var card=el('div','model-card');card.setAttribute('role','radio');card.setAttribute('aria-checked','false');card.tabIndex=0;
      var radio=el('div','model-radio');radio.appendChild(el('div','model-radio-dot'));card.appendChild(radio);
      var body=el('div','model-info');body.appendChild(el('div','model-name',m.display_name));
      var meta=el('div','model-meta');
      [['RESEARCH ONLY','pill-warn'],['NOT CLINICALLY VALIDATED','pill-error'],['v'+m.model_version,''],['synthetic fixtures only','']].forEach(function(p){meta.appendChild(el('span','pill '+p[1],p[0]))});
      body.appendChild(meta);body.appendChild(el('div','model-detail',m.model_id+' · release '+m.release_id));card.appendChild(body);
      card.onclick=function(){select(m.model_id)};card.onkeydown=function(e){if(e.key==='Enter')select(m.model_id)};
      grid.appendChild(card);
    });
  }).catch(function(){});
}
function select(modelId){
  state.model=modelId;var panel=document.getElementById('detail');panel.hidden=false;
  document.getElementById('detail-title').textContent=modelId;setMsg('detail-msg','Verifying release manifest…');
  var list=document.getElementById('detail-kv');list.textContent='';
  authFetch(baseUrl+'/demo/api/research/models/'+encodeURIComponent(modelId)).then(function(r){return r.json().then(function(d){return {s:r.status,d:d}})}).then(function(x){
    if(x.s!==200){setMsg('detail-msg','Unavailable: '+(x.d.error||x.s));return}
    var d=x.d;state.detail=d;setMsg('detail-msg','Release manifest verified (digest, schema, identity).');
    kv(list,'Display name',d.display_name);kv(list,'Model version',d.model_version);kv(list,'Workflow',d.workflow_id);
    kv(list,'Research stage',d.research_stage);kv(list,'Release',d.release_id);kv(list,'Release digest',d.release_digest);
    kv(list,'Runtime',(d.compatibility||{}).os+' / '+(d.compatibility||{}).arch+' / Python '+(d.compatibility||{}).python_version);
    kv(list,'Clinical use',d.clinical_use);kv(list,'Execution scope',d.execution_scope);kv(list,'Real-data execution',d.real_data_execution);
    var sel=document.getElementById('fixture');sel.textContent='';
    (d.fixtures||[]).forEach(function(f){var o=el('option','',f.fixture_id);o.value=f.fixture_id;sel.appendChild(o)});
    document.getElementById('run-btn').disabled=!(d.fixtures||[]).length;
  });
}
function run(){
  var fixture=document.getElementById('fixture').value;if(!state.model||!fixture)return;
  document.getElementById('run-btn').disabled=true;setMsg('run-msg','Submitting…');document.getElementById('result-kv').textContent='';
  authFetch(baseUrl+'/demo/api/research/models/'+encodeURIComponent(state.model)+'/runs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({fixture_id:fixture})})
    .then(function(r){return r.json().then(function(d){return {s:r.status,d:d}})}).then(function(x){
      if(x.s!==202){setMsg('run-msg','Refused: '+(x.d.error||x.s));document.getElementById('run-btn').disabled=false;return}
      poll(x.d.run_id);
    });
}
var LABEL={queued:'Queued',preparing:'Preparing verified release (first run installs it; this can take a few minutes)…',running:'Running in the Model Runner…'};
function poll(runId){
  authFetch(baseUrl+'/demo/api/research/runs/'+runId).then(function(r){return r.json()}).then(function(d){
    if(d.status!=='completed'&&d.status!=='failed'){setMsg('run-msg',LABEL[d.status]||d.status);setTimeout(function(){poll(runId)},2000);return}
    document.getElementById('run-btn').disabled=false;render(d);
  });
}
function render(d){
  var list=document.getElementById('result-kv');list.textContent='';
  kv(list,'Run',d.run_id);kv(list,'Fixture',d.fixture_id+' (synthetic)');kv(list,'Run status',d.status);
  var rr=d.runtime_release||{};
  kv(list,'Release used by Worker',rr.manifest_digest||'none ('+(rr.attribution||'unknown')+')');
  if(d.error){kv(list,'Error',d.error);setMsg('run-msg','Run failed.');return}
  var res=d.result||{};var payload=res.payload||{};var out=payload.result||{};
  kv(list,'Workflow result',res.status);
  if(res.status==='completed'){kv(list,'Probability',out.probability);kv(list,'Prediction',out.prediction);kv(list,'Threshold applied',out.threshold_applied)}
  else{kv(list,'Rejection',(payload.safe_reason||res.error))}
  var ref=d.golden_reference;
  if(ref&&ref.expected){
    var e=ref.expected,ok;
    if(e.status==='ok'){ok=res.status==='completed'&&Math.abs((out.probability||0)-e.probability)<=1e-9&&out.prediction===e.prediction}
    else{ok=res.status==='failed'&&payload.safe_reason===e.safe_reason}
    var dd=el('span',ok?'match':'mismatch',ok?'Matches golden reference '+ref.case_id:'Differs from golden reference '+ref.case_id);
    list.appendChild(el('dt','','Golden check'));var c=el('dd','');c.appendChild(dd);list.appendChild(c);
  }
  setMsg('run-msg','Completed.');
}
window.researchRun=run;
if(!token()){toLogin();return}
loadModels();
})();
</script>
"""


def build_research_page(base_url: str = "http://localhost:8000") -> str:
    """Build the Research page HTML."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bremen — Research</title>
<style>{_START_CSS}{_RESEARCH_CSS}</style>
</head>
<body>
<div class="start-page">
  <div class="start-header">
    <div>
      <div class="start-brand">Bremen · Research</div>
      <div class="start-question">Research-only models from the research catalog</div>
    </div>
  </div>
  <div class="start-content">
    <div class="research-banner" role="note">
      <strong>Research only · Not clinically validated · Not part of MRI triage</strong>
      Execution is limited to the synthetic fixtures shipped inside each verified release.
      Real-data research execution requires the corresponding study authorization.
    </div>
    <h1 class="start-title">Research models</h1>
    <div class="model-grid" id="model-grid" aria-label="Research models">
      <div class="start-empty"><div class="start-empty-title">Loading research catalog…</div></div>
    </div>
    <div class="catalog-caption" id="catalog-caption"></div>

    <div class="panel" id="detail" hidden>
      <h2 id="detail-title"></h2>
      <p class="start-subtitle" id="detail-msg"></p>
      <dl class="kv" id="detail-kv"></dl>
      <div class="run-row">
        <label for="fixture">Synthetic fixture</label>
        <select id="fixture"></select>
        <button class="btn-primary" id="run-btn" onclick="researchRun()" disabled>Run on synthetic fixture</button>
      </div>
      <p class="start-subtitle" id="run-msg" aria-live="polite"></p>
      <dl class="kv" id="result-kv"></dl>
    </div>
  </div>
  <div class="start-footer">
    <p>Bremen Research — research releases only. Not clinically validated.
    <a href="/demo">MRI triage</a></p>
  </div>
</div>
{_JS.replace("__BASE_URL__", base_url)}
</body>
</html>"""
