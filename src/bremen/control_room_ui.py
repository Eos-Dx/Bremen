"""Bremen Control Room — product-grade demo.

Owns GET /demo/control-room and its deep links.
Three-column layout with model info, container catalog, pipeline,
job history, and live events.

PR0082b — Bremen Product-Grade Demo Redesign.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Design tokens (from BREMEN_DESIGN_SPEC_v1.md)
# ---------------------------------------------------------------------------

_CSS = """
:root {
  --bg-page: #F7F8F8;
  --bg-surface: #FFFFFF;
  --text-primary: #16202A;
  --text-secondary: #5B6570;
  --accent: #1F6F6B;
  --border: #E3E7E6;
  --status-available: #2E7D5B;
  --status-pending: #B8894A;
  --status-unconfigured: #9AA3A8;
  --status-error: #C1483D;
  --tint-accent: #F1F5F4;
  --tint-pending: #FBF3E9;
  --tint-error: #FBEEEC;
  --radius-card: 10px;
  --radius-pill: 999px;
  --shadow-card: 0 1px 2px rgba(22,32,42,0.04), 0 1px 8px rgba(22,32,42,0.03);
  --fs-32: 32px;
  --fs-22: 22px;
  --fs-17: 17px;
  --fs-14: 14px;
  --fs-13: 13px;
  --fs-11: 11px;
  --sp-4: 4px;
  --sp-8: 8px;
  --sp-12: 12px;
  --sp-16: 16px;
  --sp-24: 24px;
  --sp-32: 32px;
  --sp-48: 48px;
  --sp-64: 64px;
}
*{margin:0;padding:0;box-sizing:border-box}
.cr-research-banner{background:var(--tint-pending);color:var(--status-pending);border-radius:6px;padding:var(--sp-8) var(--sp-12);font-size:var(--fs-13);margin-bottom:var(--sp-12)}
.cr-research-block{font-size:var(--fs-13);color:var(--status-error);line-height:1.5}
.cr-research-detail,.cr-research-note,.cr-research-sub{font-size:var(--fs-11);color:var(--text-secondary);margin-top:var(--sp-4)}
.cr-research-confirm{display:block;font-size:var(--fs-11);color:var(--text-secondary);margin-top:var(--sp-8);border:1px solid var(--accent);border-radius:var(--radius-card);padding:var(--sp-8);background:var(--bg-card,#fff)}
.cr-research-confirm-actions{display:flex;gap:var(--sp-8);margin-top:var(--sp-8)}
.cr-research-confirm-actions button{flex:1}
#cr-analyze-research-btn{margin-top:0}
.cr-research-score{font-size:var(--fs-17);font-weight:600}
.cr-research-notevaluable{font-weight:600}
.cr-research-table{width:100%;border-collapse:collapse;font-size:var(--fs-11);margin-top:var(--sp-8)}
.cr-research-table th,.cr-research-table td{border-bottom:1px solid var(--border);padding:4px;text-align:left;vertical-align:top;word-break:break-all}
body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;background:var(--bg-page);color:var(--text-primary);line-height:1.5;-webkit-font-smoothing:antialiased;overflow-x:hidden}
.cr-page{max-width:1440px;margin:0 auto;padding:var(--sp-32);min-height:100vh;display:flex;flex-direction:column}
.cr-header{display:flex;align-items:center;justify-content:space-between;padding:var(--sp-16) 0;border-bottom:1px solid var(--border);margin-bottom:var(--sp-24);flex-wrap:wrap;gap:var(--sp-12)}
.cr-brand{font-size:var(--fs-22);font-weight:600;color:var(--text-primary)}
.cr-question{font-size:var(--fs-14);color:var(--text-secondary);margin-top:var(--sp-4)}
.cr-header-right{display:flex;align-items:center;gap:var(--sp-12);flex-wrap:wrap}
.cr-model-link{font-size:var(--fs-13);color:var(--accent);text-decoration:none}
.cr-model-link:hover{text-decoration:underline}
.cr-badge{display:inline-flex;align-items:center;gap:var(--sp-4);padding:2px 10px;border-radius:var(--radius-pill);font-size:var(--fs-11);font-weight:600}
.cr-badge.available{background:var(--tint-accent);color:var(--status-available)}
.cr-badge.unavailable{background:var(--tint-pending);color:var(--status-pending)}
.cr-badge.not_configured{background:var(--tint-error);color:var(--status-error)}
.cr-badge.pending{background:var(--tint-pending);color:var(--status-pending)}
.cr-main{display:flex;gap:var(--sp-24);flex:1;min-height:0}
.cr-left{width:320px;flex-shrink:0;display:flex;flex-direction:column;gap:var(--sp-16)}
.cr-center{flex:1;min-width:480px;display:flex;flex-direction:column;gap:var(--sp-16)}
.cr-right{width:360px;flex-shrink:0;display:flex;flex-direction:column;gap:var(--sp-16)}
.cr-card{background:var(--bg-surface);border:1px solid var(--border);border-radius:var(--radius-card);box-shadow:var(--shadow-card);padding:var(--sp-16)}
.cr-card-title{font-size:var(--fs-14);font-weight:600;color:var(--text-primary);margin-bottom:var(--sp-12);text-transform:uppercase;letter-spacing:0.3px}
.cr-card-rail{border-left:3px solid var(--border)}
.cr-field-table{width:100%}
.cr-field-row{display:flex;padding:var(--sp-6) 0;font-size:var(--fs-13);border-bottom:1px solid var(--border)}
.cr-field-row:last-child{border-bottom:none}
.cr-field-label{width:160px;flex-shrink:0;color:var(--text-secondary);padding-right:var(--sp-16)}
.cr-field-value{flex:1;color:var(--text-primary);min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-family:monospace;font-size:var(--fs-11)}
.cr-field-value[title]:hover{overflow:visible;white-space:normal;word-break:break-all}
.cr-container-list{list-style:none;margin:0;padding:0;max-height:240px;overflow-y:auto}
.cr-container-item{padding:var(--sp-8) var(--sp-12);cursor:pointer;border-bottom:1px solid var(--border);transition:background 150ms;display:flex;flex-direction:column;gap:var(--sp-2);border-left:2px solid transparent}
.cr-container-item:hover{background:var(--tint-accent)}
.cr-container-item.selected{border-left-color:var(--accent);background:var(--tint-accent);border:2px solid var(--accent);border-left-width:2px;padding:calc(var(--sp-8) - 1px) calc(var(--sp-12) - 1px)}
.cr-container-name{font-size:var(--fs-13);color:var(--text-primary);font-weight:500}
.cr-container-meta{font-size:var(--fs-11);color:var(--text-secondary)}
.cr-container-item.analyzed{opacity:0.5;cursor:not-allowed;pointer-events:none}
.btn-delete-report{background:none;border:1px solid var(--border);color:var(--text-secondary);font-size:var(--fs-11);padding:2px 8px;border-radius:4px;cursor:pointer;margin-left:8px}
.btn-delete-report:hover{border-color:var(--status-error);color:var(--status-error)}
.cr-catalog-status{font-size:var(--fs-11);color:var(--text-secondary);margin-bottom:var(--sp-8)}
.cr-source-status{font-size:var(--fs-11);color:var(--text-secondary);margin-top:var(--sp-4);min-height:16px}
.cr-source-status.stale{color:var(--status-pending)}
.cr-upload-area{padding-top:var(--sp-12);border-top:1px solid var(--border);margin-top:var(--sp-8)}
.cr-upload-label{font-size:var(--fs-13);color:var(--text-secondary);margin-bottom:var(--sp-8)}
.btn-primary{background:var(--accent);color:#FFFFFF;border:none;border-radius:var(--radius-card);padding:12px 32px;font-size:var(--fs-17);font-weight:600;cursor:pointer;transition:background 150ms;width:100%}
.btn-primary:hover:not(:disabled){background:var(--accent)}
.btn-primary:disabled{background:var(--status-unconfigured);cursor:not-allowed}
.btn-primary:focus{outline:3px solid var(--accent);outline-offset:2px}
.btn-secondary{background:var(--bg-surface);color:var(--accent);border:1px solid var(--accent);border-radius:var(--radius-card);padding:8px 16px;font-size:var(--fs-13);font-weight:600;cursor:pointer;transition:background 150ms}
.btn-secondary:hover{background:var(--tint-accent)}
.btn-secondary:focus{outline:3px solid var(--accent);outline-offset:2px}
.btn-small{background:none;color:var(--text-secondary);border:1px solid var(--border);border-radius:var(--radius-pill);padding:4px 12px;font-size:var(--fs-11);cursor:pointer;transition:background 150ms}
.btn-small:hover{background:var(--tint-accent);color:var(--accent)}
.btn-small.active{background:var(--tint-accent);color:var(--accent);border-color:var(--accent)}
.cr-pipeline{display:flex;flex-direction:column;gap:0}
.cr-stage{display:grid;grid-template-columns:16px minmax(0,1fr) auto;align-items:start;column-gap:var(--sp-12);padding:6px var(--sp-16);border-left:3px solid var(--border);transition:border-color 300ms,background 300ms;font-size:var(--fs-13)}
.cr-stage.active{border-left-color:var(--accent);background:var(--tint-accent)}
.cr-stage.completed{border-left-color:var(--status-available)}
.cr-stage.failed{border-left-color:var(--status-error);background:var(--tint-error)}
.cr-stage-icon{width:16px;text-align:center;font-size:var(--fs-13);flex-shrink:0}
.cr-stage-icon.active{color:var(--accent)}
.cr-stage-icon.completed{color:var(--status-available)}
.cr-stage-icon.failed{color:var(--status-error)}
.cr-stage-icon.pending{color:var(--border)}
.cr-stage-text{min-width:0;display:flex;flex-direction:column;gap:1px}
.cr-stage-label{color:var(--text-primary);line-height:1.25}
.cr-stage-caption{display:block;font-size:var(--fs-11);color:var(--text-secondary);line-height:1.25}
.cr-stage-dur{align-self:center;font-size:var(--fs-11);color:var(--text-secondary);font-family:monospace}
.cr-decision-card{background:var(--bg-surface);border:1px solid var(--border);border-radius:var(--radius-card);box-shadow:var(--shadow-card);padding:var(--sp-16) var(--sp-20) var(--sp-16) var(--sp-24);border-left:3px solid var(--accent);margin-top:var(--sp-8)}
.cr-decision-card.defer{border-left-color:var(--status-available)}
.cr-decision-card.continue{border-left-color:var(--status-pending)}
.cr-decision-headline{font-size:var(--fs-22);font-weight:600;color:var(--text-primary);margin-bottom:var(--sp-4)}
.cr-decision-placeholder{min-height:140px;border-left-color:var(--border)}
.cr-decision-placeholder .cr-decision-headline{color:var(--text-secondary)}
.cr-decision-placeholder-copy{font-size:var(--fs-13);color:var(--text-secondary)}
.cr-decision-code{font-size:var(--fs-13);color:var(--text-secondary);font-family:monospace;margin-bottom:var(--sp-12)}
.cr-decision-score{display:flex;align-items:center;gap:var(--sp-12);margin-bottom:var(--sp-8)}
.cr-score-bar{flex:1;height:8px;background:var(--border);border-radius:4px;overflow:hidden;position:relative}
.cr-score-fill{height:100%;background:var(--accent);border-radius:4px;transition:width 500ms}
.cr-score-threshold{position:absolute;top:-2px;width:2px;height:12px;background:var(--status-error)}
.cr-score-label{font-size:var(--fs-13);color:var(--text-secondary);white-space:nowrap}
.cr-decision-meta{font-size:var(--fs-11);color:var(--text-secondary);margin-top:var(--sp-4)}
.cr-report-link{display:inline-block;padding:8px 20px;background:var(--accent);color:#FFFFFF;border:none;border-radius:var(--radius-card);font-size:var(--fs-14);font-weight:600;text-decoration:none;cursor:pointer;margin-top:var(--sp-12);transition:background 150ms}
.cr-report-link:hover{background:var(--accent)}
.cr-history-list{max-height:none;overflow-y:auto;flex:1;min-height:0}
.cr-history-item{padding:var(--sp-8) var(--sp-12);cursor:pointer;border-bottom:1px solid var(--border);transition:background 150ms;border-left:3px solid var(--border);font-size:var(--fs-13)}
.cr-history-item.defer{border-left-color:var(--status-available)}
.cr-history-item.continue{border-left-color:var(--status-pending)}
.cr-history-item:hover{background:var(--tint-accent)}
.cr-history-item.completed{border-left-color:var(--status-available)}
.cr-history-item.failed{border-left-color:var(--status-error)}
.cr-history-item.running{border-left-color:var(--accent)}
.cr-history-header{display:flex;align-items:center;gap:var(--sp-6);margin-bottom:var(--sp-2)}
.cr-history-id{color:var(--text-secondary);font-family:monospace;font-size:var(--fs-11)}
.cr-history-time{color:var(--text-secondary);font-size:var(--fs-11);margin-left:auto}
.cr-history-detail{color:var(--text-primary);font-weight:500;font-size:var(--fs-13)}
.cr-history-meta{color:var(--text-secondary);font-size:var(--fs-11)}
.cr-history-source{color:var(--text-primary);font-size:var(--fs-12);font-weight:500;margin-bottom:var(--sp-1)}
.cr-event-panel{display:flex;flex-direction:column;flex:1;min-height:0}
.cr-event-empty{height:120px;display:flex;align-items:center;justify-content:center;font-size:var(--fs-13);color:var(--text-secondary);text-align:center;padding:var(--sp-16)}
.cr-event-list{flex:1;overflow-y:auto;min-height:0}
.cr-event-row{display:flex;align-items:center;gap:var(--sp-8);padding:var(--sp-6) var(--sp-8);margin:1px 0;border-left:2px solid var(--border);font-size:var(--fs-11);font-family:monospace;transition:background 150ms}
.cr-event-row.completed{border-left-color:var(--status-available);background:var(--tint-accent)}
.cr-event-row.failed{border-left-color:var(--status-error);background:var(--tint-error)}
.cr-event-row.active{border-left-color:var(--accent);background:var(--tint-accent)}
.cr-event-seq{color:var(--text-secondary);width:24px;flex-shrink:0}
.cr-event-type{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--text-primary)}
.cr-event-status{font-weight:600;font-size:var(--fs-11)}
.cr-event-status.completed{color:var(--status-available)}
.cr-event-status.failed{color:var(--status-error)}
.cr-event-status.active{color:var(--accent)}
.cr-event-time{color:var(--text-secondary);flex-shrink:0}
.cr-event-dur{color:var(--text-secondary);font-size:var(--fs-11);flex-shrink:0}
.cr-event-actions{display:flex;gap:var(--sp-8);padding:var(--sp-8) 0;border-top:1px solid var(--border);flex-wrap:wrap}
.cr-empty{color:var(--text-secondary);font-size:var(--fs-13);text-align:center;padding:var(--sp-16)}
.cr-deleted-reports{margin-top:var(--sp-12);border-top:1px solid var(--border);padding-top:var(--sp-8);color:var(--text-secondary);font-size:var(--fs-11)}
.cr-deleted-reports summary{cursor:pointer;color:var(--text-secondary);font-weight:600}
.cr-deleted-report-item{padding:var(--sp-6) 0;border-bottom:1px solid var(--border);color:var(--text-secondary)}
.cr-status-bar{display:flex;align-items:center;justify-content:space-between;padding:var(--sp-8) 0;border-top:1px solid var(--border);margin-top:var(--sp-16);font-size:var(--fs-11);color:var(--text-secondary)}
.cr-status-dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:var(--sp-4)}
.cr-status-dot.live{background:var(--status-available)}
.cr-status-dot.connecting{background:var(--status-pending)}
.cr-status-dot.disconnected{background:var(--status-error)}
.cr-status-dot.idle{background:var(--border)}
.cr-footer{text-align:center;padding:var(--sp-16) 0;font-size:var(--fs-11);color:var(--text-secondary);border-top:1px solid var(--border);margin-top:var(--sp-24)}
.cr-footer a{color:var(--accent);text-decoration:none}
.hidden{display:none}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:0.5}}
.cr-status-dot.connecting{animation:pulse 1.5s infinite}
@media(prefers-reduced-motion:reduce){.cr-status-dot.connecting{animation:none}.cr-score-fill{transition:none}}
@media(max-width:1024px){.cr-main{flex-direction:column}.cr-left{width:100%}.cr-center{min-width:0}.cr-right{width:100%}.cr-page{padding:var(--sp-16)}}
@media(max-width:768px){.cr-page{padding:var(--sp-12)}.cr-header{flex-direction:column;align-items:flex-start}}
"""

_JS = r"""
<script>
(function(){
var baseUrl='__BASE_URL__';
var currentJobId=null;
var eventSource=null;
var autoScroll=true;
var lastSequence=0;
var eventCache=[];
var MAX_EVENTS=200;
var modelReady=false;
var modelStatus='unknown';
var jobState='idle';
var isSubmitting=false;
var selectedSource=null;
var selectedModelId=null;
var selectedModelWorkflowId='bremen';
var analyzedSourceKeys={};
var patientNamesBySource={};
var hasSeenFailure=false;

// Auth helpers (PR0102)
function _getSessionStorage(){try{if(typeof window!=='undefined'&&window.sessionStorage){return window.sessionStorage}if(typeof globalThis!=='undefined'&&globalThis.sessionStorage){return globalThis.sessionStorage}}catch(e){}return null}
function _getAccessToken(){var s=_getSessionStorage();return s?s.getItem('bremen_access_token'):null}
function _getRefreshToken(){var s=_getSessionStorage();return s?s.getItem('bremen_refresh_token'):null}
function _setTokens(data){var s=_getSessionStorage();if(!s)return;s.setItem('bremen_access_token',data.access_token);s.setItem('bremen_refresh_token',data.refresh_token);s.setItem('bremen_token_expires',String(Date.now()+data.expires_in*1000))}
function _clearTokens(){var s=_getSessionStorage();if(!s)return;s.removeItem('bremen_access_token');s.removeItem('bremen_refresh_token');s.removeItem('bremen_token_expires')}
function _redirectToLogin(){try{if(typeof window!=='undefined'&&window.location){window.location.href='/demo/login'}}catch(e){}}
function _authFetchTicket(jobId,purpose){
  return _authFetch(baseUrl+'/demo/api/jobs/'+jobId+'/auth/ticket',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({purpose:purpose})}).then(function(r){return r.json().then(function(data){if(!r.ok||!data.ticket){throw new Error('ticket_mint_failed')}return data.ticket})});
}
function _authFetch(url,opts){
  opts=opts||{};
  var headers=opts.headers||{};
  var token=_getAccessToken();
  if(token){headers['Authorization']='Bearer '+token}
  opts.headers=headers;
  return fetch(url,opts).then(function(r){
    if(r.status!==401)return r;
    // Try refresh
    var rt=_getRefreshToken();
    if(!rt){_clearTokens();_redirectToLogin();return r}
    return fetch(baseUrl+'/demo/api/auth/refresh',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({refresh_token:rt})})
      .then(function(rr){return rr.json().then(function(data){return {status:rr.status,data:data}})})
      .then(function(result){
        if(result.status===200&&result.data.access_token){
          _setTokens(result.data);
          headers['Authorization']='Bearer '+result.data.access_token;
          opts.headers=headers;
          return fetch(url,opts)
        }else{
          _clearTokens();_redirectToLogin();return r
        }
      })
      .catch(function(){_clearTokens();_redirectToLogin();return r})
  })
}
var STAGE_MAP={
  'runtime.request.accepted':'stage-input',
  'runtime.normalization.completed':'stage-xrd',
  'runtime.workflow.resolved':'stage-workflow',
  'runtime.artifact.verification.completed':'stage-artifact-verified',
  'runtime.artifact.load.completed':'stage-artifact-loaded',
  'runtime.artifact.adaptation.completed':'stage-artifact-adapted',
  'runtime.model.validation.completed':'stage-model-validated',
  'runtime.input.preparation.completed':'stage-source',
  'runtime.features.completed':'stage-features-produced',
  'runtime.features.validation.completed':'stage-features',
  'runtime.inference.completed':'stage-inference',
  'runtime.output.validation.completed':'stage-output-validated',
  'runtime.decision.completed':'stage-decision',
  'runtime.report.completed':'stage-report',
  'runtime.request.completed':'stage-complete'
};
var FAIL_MAP={
  'runtime.normalization.failed':'stage-xrd',
  'runtime.workflow.failed':'stage-workflow',
  'runtime.artifact.verification.failed':'stage-artifact-verified',
  'runtime.model.validation.failed':'stage-model-validated',
  'runtime.input.preparation.failed':'stage-source',
  'runtime.features.failed':'stage-features-produced',
  'runtime.inference.failed':'stage-inference',
  'runtime.output.validation.failed':'stage-output-validated'
};

function init(){
  var params=new URLSearchParams(window.location.search);
  var urlModelId=params.get('model_id');
  var urlWorkflowId=params.get('workflow_id');
  if(urlModelId){selectedModelId=urlModelId}
  if(urlWorkflowId){selectedModelWorkflowId=urlWorkflowId}
  loadReadiness();
  loadContainerCatalog();
  loadModelCatalog();
  loadJobHistory();
  loadResearchModels();
  var fileInput=document.getElementById('cr-file-input');
  if(fileInput){
    fileInput.addEventListener('change',handleFileSelect);
  }
  var uploadArea=document.getElementById('cr-upload-area');
  if(uploadArea&&uploadArea.dataset.uploadEnabled==='false'){
    uploadArea.classList.add('hidden');
  }
}

function loadContainerCatalog(){
  if(research.active){researchLoadSources();return}
  var list=document.getElementById('cr-container-list');
  var status=document.getElementById('cr-catalog-status');
  _authFetch(baseUrl+'/demo/api/h5/containers')
    .then(function(r){return r.json()})
    .then(function(data){
      if(data.storage==='not_configured'){
        if(status){status.textContent='H5 storage not configured.';status.className='cr-badge not_configured'}
        if(list){list.innerHTML='<li class="cr-empty">H5 storage not configured.</li>'}
        updateReadiness();
        return;
      }
      if(data.storage==='list_failed'){
        if(status){status.textContent='Catalog unavailable.';status.className='cr-badge unavailable'}
        if(list){list.innerHTML='<li class="cr-empty">Catalog unavailable.<br><button class="btn-small" onclick="loadContainerCatalog()" style="margin-top:8px">Retry</button></li>'}
        updateReadiness();
        return;
      }
      var containers=data.containers||[];
      if(containers.length===0){
        if(status){status.textContent='No patients found.';status.className='cr-badge unavailable'}
        if(list){list.innerHTML='<li class="cr-empty">No patients found.</li>'}
        updateReadiness();
        return;
      }
      if(status){status.textContent=containers.length+' patient(s) available';status.className='cr-badge available'}
      var html='';
      var prevSelectedId=selectedSource&&selectedSource.type==='container'?selectedSource.id:null;
      var prevSelectedStillAvailable=false;
      containers.forEach(function(c){
        var name=c.patient_display_name||c.display_name||c.source_id||'unknown';
        var size=c.size_bytes||0;
        var sizeLabel=size>1048576?(size/1048576).toFixed(1)+' MB':(size>1024?(size/1024).toFixed(1)+' KB':size+' B');
        var modified=c.last_modified?c.last_modified.substring(0,10):'';
        var sid=c.source_id||'';
        var stableKey=c.stable_source_key||sid;
        var isPrev=prevSelectedId===sid;
        if(isPrev){prevSelectedStillAvailable=true}
        var isAnalyzed=analyzedSourceKeys[stableKey]&&analyzedSourceKeys[stableKey][selectedModelId||''];
        var patientName=c.patient_display_name||patientNamesBySource[sid]||'';
        var primaryTitle=patientName||name;
        var secondaryMeta=(patientName&&patientName!==name)?(name+' \u00B7 '+sizeLabel+' | '+modified):(sizeLabel+' | '+modified);
        var itemClass='cr-container-item'+(isPrev?' selected':'')+(isAnalyzed?' analyzed':'');
        html+='<li class="'+itemClass+'" data-source-id="'+sid+'" data-stable-key="'+stableKey+'" data-sname="'+name.replace(/\'/g,'')+'" data-ssize="'+size+'" tabindex="0" role="button" aria-current="'+(isPrev?'true':'false')+'"'+(isAnalyzed?' aria-disabled="true" title="Already analyzed with this model"':'')+'>'+
          '<span class="cr-container-name">'+primaryTitle+'</span>'+
          '<span class="cr-container-meta">'+secondaryMeta+(isAnalyzed?' | Already analyzed':'')+'</span>'+
          '</li>';
      });
      if(list){list.innerHTML=html}
      var items=document.querySelectorAll('.cr-container-item');
      items.forEach(function(item){
        item.addEventListener('click',function(){
          var sid=item.getAttribute('data-source-id');
          var sk=item.getAttribute('data-stable-key')||sid;
          var name=item.getAttribute('data-sname');
          var size=parseInt(item.getAttribute('data-ssize')||'0');
          selectContainer(item,sid,name,size,sk);
        });
        item.addEventListener('keydown',function(e){
          if(e.key==='Enter'||e.key===' '){
            e.preventDefault();
            var sid=item.getAttribute('data-source-id');
            var sk=item.getAttribute('data-stable-key')||sid;
            var name=item.getAttribute('data-sname');
            var size=parseInt(item.getAttribute('data-ssize')||'0');
            selectContainer(item,sid,name,size,sk);
          }
        });
      });
      if(prevSelectedId&&!prevSelectedStillAvailable){
        var ss=document.getElementById('cr-source-status');
        if(ss){ss.textContent='Previously selected patient is no longer available. Please select another.';ss.className='cr-source-status stale'}
        selectedSource.stale=true;
      }
      updateReadiness();
    }).catch(function(){
      if(status){status.textContent='Catalog unavailable.';status.className='cr-badge unavailable'}
      if(list){list.innerHTML='<li class="cr-empty">Failed to load catalog.<br><button class="btn-small" onclick="loadContainerCatalog()" style="margin-top:8px">Retry</button></li>'}
      updateReadiness();
    });
}

function selectContainer(el,sid,filename,size,stableKey){
  if(el.classList.contains('analyzed'))return;
  var items=document.querySelectorAll('.cr-container-item');
  items.forEach(function(i){i.classList.remove('selected');i.setAttribute('aria-current','false')});
  el.classList.add('selected');
  el.setAttribute('aria-current','true');
  selectedSource={type:'container',id:sid,filename:filename,size:size,stale:false,stableKey:stableKey||sid};
  document.getElementById('cr-file-input').value='';
  var ss=document.getElementById('cr-source-status');
  if(ss){ss.textContent='Patient: '+filename;ss.className='cr-source-status'}
  setState('source_selected');
  updateReadiness();
}

function handleFileSelect(){
  var file=document.getElementById('cr-file-input').files[0];
  if(!file)return;
  var name=file.name.toLowerCase();
  if(!name.endsWith('.h5')&&!name.endsWith('.hdf5')){
    var ss=document.getElementById('cr-source-status');
    if(ss){ss.textContent='Only .h5 and .hdf5 files are accepted.';ss.className='cr-source-status stale'}
    setState('idle');
    return;
  }
  setState('validating');
  var headers=new Headers();
  headers.append('X-H5-Filename',file.name);
  _authFetch(baseUrl+'/demo/api/h5/containers',{method:'POST',body:file,headers:headers})
    .then(function(r){return r.json()})
    .then(function(data){
      if(data.status==='uploaded'){
        var items=document.querySelectorAll('.cr-container-item');
        items.forEach(function(i){i.classList.remove('selected');i.setAttribute('aria-current','false')});
        selectedSource={type:'container',id:data.id,filename:data.filename,size:data.size_bytes,stale:false};
        var ss=document.getElementById('cr-source-status');
        if(ss){ss.textContent='Uploaded: '+data.filename;ss.className='cr-source-status'}
        setState('ready_to_submit');
        loadContainerCatalog();
      }else if(data.status==='storage_not_configured'){
        selectedSource=null;
        var ss=document.getElementById('cr-source-status');
        if(ss){ss.textContent='H5 storage not configured.';ss.className='cr-source-status stale'}
        setState('idle');
      }else if(data.status==='upload_disabled'){
        selectedSource=null;
        var ss=document.getElementById('cr-source-status');
        if(ss){ss.textContent='Uploads are currently disabled.';ss.className='cr-source-status stale'}
        setState('idle');
      }else{
        selectedSource=null;
        var ss=document.getElementById('cr-source-status');
        if(ss){ss.textContent='Upload failed'+(data.error?': '+data.error:'');ss.className='cr-source-status stale'}
        setState('idle');
      }
      updateReadiness();
    }).catch(function(){
      selectedSource=null;
      var ss=document.getElementById('cr-source-status');
      if(ss){ss.textContent='Upload failed';ss.className='cr-source-status stale'}
      setState('idle');
      updateReadiness();
    });
}

function loadModelCatalog(){
  var info=document.getElementById('cr-model-info');
  fetch(baseUrl+'/demo/api/models')
    .then(function(r){return r.json()})
    .then(function(data){
      if(data.status==='not_configured'){
        if(info){info.innerHTML='<div class="cr-field-row"><div class="cr-field-label">Status</div><div class="cr-field-value" style="white-space:normal">No model configured</div></div>'}
        modelReady=false;
        modelStatus='not_configured';
        selectedModelId=null;
        updateReadiness();
        return;
      }
      var models=data.models||[];
      var availableModels=models.filter(function(m){return m.availability==='available'});
      if(availableModels.length===0){
        if(info){info.innerHTML='<div class="cr-field-row"><div class="cr-field-label">Status</div><div class="cr-field-value" style="white-space:normal">No models available</div></div>'}
        modelReady=false;
        selectedModelId=null;
        updateReadiness();
        return;
      }
      modelReady=true;
      if(availableModels.length===1){
        var m=availableModels[0];
        selectedModelId=m.model_id;
        selectedModelWorkflowId=m.workflow_id||'bremen';
        var html='';
        html+='<div class="cr-field-row"><div class="cr-field-label">Model</div><div class="cr-field-value" title="'+(m.display_name||m.model_id)+'">'+(m.display_name||m.model_id)+'</div></div>';
        html+='<div class="cr-field-row"><div class="cr-field-label">Version</div><div class="cr-field-value" title="'+(m.model_version||'')+'">'+(m.model_version||'')+'</div></div>';
        html+='<div class="cr-field-row"><div class="cr-field-label">Feature schema</div><div class="cr-field-value" title="'+(m.feature_schema_version||'')+'">'+(m.feature_schema_version||'')+'</div></div>';
        html+='<div class="cr-field-row"><div class="cr-field-label">Decision policy</div><div class="cr-field-value" title="'+(m.decision_policy_id||'')+' v'+(m.decision_policy_version||'')+'">'+(m.decision_policy_id||'')+' v'+(m.decision_policy_version||'')+'</div></div>';
        html+='<div class="cr-field-row"><div class="cr-field-label">Status</div><div class="cr-field-value"><span class="cr-badge available">Available</span></div></div>';
        if(info){info.innerHTML=html}
      }else{
        var html='<div class="cr-field-row"><div class="cr-field-label">Model</div><div class="cr-field-value"><select id="cr-model-select" onchange="onModelSelect(this)" style="width:100%;padding:4px 8px;background:var(--bg-surface);color:var(--text-primary);border:1px solid var(--border);border-radius:4px;font-size:var(--fs-11)">';
        availableModels.forEach(function(m){
          var sel=m.model_id===selectedModelId?' selected':'';
          html+='<option value="'+m.model_id+'" data-workflow="'+(m.workflow_id||'bremen')+'"'+sel+'>'+(m.display_name||m.model_id)+'</option>';
        });
        html+='</select></div></div>';
        if(info){info.innerHTML=html}
        if(!selectedModelId&&availableModels.length>0){
          selectedModelId=availableModels[0].model_id;
          selectedModelWorkflowId=availableModels[0].workflow_id||'bremen';
        }
      }
      var tsEl=document.getElementById('cr-catalog-ts');
      if(tsEl&&data.catalog_timestamp){
        tsEl.textContent='Catalog: '+data.catalog_timestamp.substring(0,19).replace('T',' ');
        tsEl.classList.remove('hidden');
      }
      loadJobHistory();
      updateReadiness();
    }).catch(function(){
      if(info){info.innerHTML='<div class="cr-field-row"><div class="cr-field-label">Status</div><div class="cr-field-value" style="white-space:normal;color:var(--status-error)">Catalog unavailable</div></div>'}
      modelReady=false;
      updateReadiness();
    });
}

function onModelSelect(sel){
  if(research.active){researchDeactivate()}
  selectedModelId=sel.value;
  var opt=sel.options[sel.selectedIndex];
  selectedModelWorkflowId=opt.getAttribute('data-workflow')||'bremen';
  currentJobId=null;
  resetPipeline();
  resetEventPanel();
  renderDecisionPlaceholder();
  setState('idle');
  loadJobHistory();
  updateReadiness();
}

function updateReadiness(){
  if(research.active){researchUpdateReadiness();return}
  var btn=document.getElementById('cr-analyze-btn');
  if(!btn)return;
  var hasValidSource=selectedSource!==null&&selectedSource.id&&!selectedSource.stale;
  var hasValidModel=selectedModelId!==null&&modelReady;
  var notActive=!isSubmitting&&jobState!=='submitting'&&jobState!=='connecting'&&jobState!=='running'&&jobState!=='reconnecting';
  var isAnalyzed=selectedSource&&analyzedSourceKeys[selectedSource.stableKey||selectedSource.id]&&analyzedSourceKeys[selectedSource.stableKey||selectedSource.id][selectedModelId||''];
  var canSubmit=hasValidSource&&hasValidModel&&notActive&&!isAnalyzed;
  btn.disabled=!canSubmit;
  var ss=document.getElementById('cr-source-status');
  if(selectedSource&&selectedSource.stale&&ss){
    ss.textContent='This source is no longer available. Please select another.';
    ss.className='cr-source-status stale';
  }else if(isAnalyzed&&ss){
    ss.textContent='Already analyzed with this model. Delete the report to run again.';
    ss.className='cr-source-status stale';
  }
}

function startAnalysis(){
  if(research.active){researchStart();return}
  if(isSubmitting)return;
  if(!selectedSource||!selectedSource.id||!selectedModelId||!modelReady)return;
  if(selectedSource.stale){
    var ss=document.getElementById('cr-source-status');
    if(ss){ss.textContent='Cannot analyze: the selected source is no longer available.';ss.className='cr-source-status stale'}
    return;
  }
  if(analyzedSourceKeys[selectedSource.stableKey||selectedSource.id]&&analyzedSourceKeys[selectedSource.stableKey||selectedSource.id][selectedModelId])return;
  isSubmitting=true;
  setState('submitting');
  resetPipeline();
  resetEventPanel();
  setConnectionState('connecting');
  updateReadiness();
  var body={workflow_id:selectedModelWorkflowId||'bremen'};
  body.model_id=selectedModelId;
  if(selectedSource.type==='container'){
    body.source_id=selectedSource.id;
  }else if(selectedSource.type==='upload'){
    body.upload_id=selectedSource.id;
  }
  _authFetch(baseUrl+'/demo/api/jobs',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify(body)
  }).then(function(r){return r.json()}).then(function(data){
    var job=data.job||{};
    var jid=job.job_id||(data.error==='report_already_exists'?data.job_id:'')||'';
    if(!jid){
      isSubmitting=false;
      updateReadiness();
      if(data.error){
        var ss=document.getElementById('cr-source-status');
        if(ss){ss.textContent='Error: '+data.error;ss.className='cr-source-status stale'}
        setConnectionState('idle');
        setState('failed');
        return;
      }
      setConnectionState('idle');
      setState('ready_to_submit');
      return;
    }
    currentJobId=jid;
    setState('job_created');
    fetchInitialEvents(jid);
    connectSSE(jid);
    loadJobHistory();
  }).catch(function(){
    isSubmitting=false;
    updateReadiness();
    setConnectionState('idle');
    setState('ready_to_submit');
  });
}

function loadReadiness(){
  Promise.all([
    fetch(baseUrl+'/health').then(function(r){return r.json()}),
    fetch(baseUrl+'/model/version').then(function(r){return r.json()})
  ]).then(function(results){
    var health=results[0];
    var version=results[1];
    modelReady=health.model_ready===true;
    modelStatus=version.model_status||'unknown';
    renderReadiness(version,modelReady,modelStatus);
  }).catch(function(){
    document.getElementById('cr-readiness').innerHTML='<span class="cr-badge unavailable">Cannot reach server</span>';
    setState('unavailable');
  });
}

function renderReadiness(version,ready,status){
  var html='';
  if(ready){html+='<span class="cr-badge available">Model Ready</span>'}
  else if(status==='not_configured'){html+='<span class="cr-badge not_configured">Not Configured</span>'}
  else if(status==='error'){html+='<span class="cr-badge unavailable">Model Error</span>'}
  else{html+='<span class="cr-badge pending">Loading</span>'}
  html+='<span class="cr-badge pending">Certification: pending</span>';
  html+='<span class="cr-badge not_configured">Technical demo only</span>';
  document.getElementById('cr-readiness').innerHTML=html;
}

function setState(newState){
  var valid=['idle','source_selected','validating','ready_to_submit','submitting','job_created','connecting','running','reconnecting','completed','partial_success','failed','unavailable','expired'];
  if(valid.indexOf(newState)===-1)return;
  jobState=newState;
  var label=document.getElementById('cr-status-label');
  if(label){label.textContent=newState.replace(/_/g,' ')}
  var dot=document.getElementById('cr-status-dot');
  if(dot){
    if(newState==='running'){dot.className='cr-status-dot live'}
    else if(newState==='connecting'||newState==='reconnecting'){dot.className='cr-status-dot connecting'}
    else if(newState==='completed'||newState==='ready_to_submit'){dot.className='cr-status-dot live'}
    else if(newState==='failed'){dot.className='cr-status-dot disconnected'}
    else{dot.className='cr-status-dot idle'}
  }
  updateReadiness();
}

function loadJobHistory(){
  if(research.active){researchHistory();return}
  var url = baseUrl+'/demo/api/jobs';
  var params = new URLSearchParams();
  if(selectedModelWorkflowId) params.append('workflow_id', selectedModelWorkflowId);
  if(selectedModelId) params.append('model_id', selectedModelId);
  var qs = params.toString();
  if(qs) url += '?' + qs;
  _authFetch(url)
    .then(function(r){return r.json()})
    .then(function(data){
      var jobs=data.jobs||[];
      var list=document.getElementById('cr-job-list');
      if(!list)return;
      // Build analyzed source index from completed jobs
      analyzedSourceKeys={};
      patientNamesBySource={};
      jobs.forEach(function(j){
        if(j.overall_status!=='completed')return;
        var sk=j.source_key||'';
        var mid=j.model_id||'';
        if(!sk||!mid)return;
        if(!analyzedSourceKeys[sk])analyzedSourceKeys[sk]={};
        if(j.report_available)analyzedSourceKeys[sk][mid]=j.job_id;
        if(j.patient_display_name&&!patientNamesBySource[sk])patientNamesBySource[sk]=j.patient_display_name;
      });
      // Re-render patients list with analyzed state
      loadContainerCatalog();
      if(jobs.length===0){
        list.innerHTML='<div class="cr-empty">No analysis jobs yet.</div>';
        return;
      }
      var activeJobs=[];
      var deletedJobs=[];
      jobs.forEach(function(j){
        if(j.report_deleted){deletedJobs.push(j)}
        else{activeJobs.push(j)}
      });
      var html='';
      var MAX_HISTORY=10;
      if(activeJobs.length===0){
        html+='<div class="cr-empty">No active patient reports.</div>';
      }else{
      activeJobs.slice(0,MAX_HISTORY).forEach(function(j){
        var status=j.overall_status||'unknown';
        var ts=j.created_at?j.created_at.substring(11,19):'';
        var decision=j.decision_display_name||j.triage_recommendation||'';
        var model=j.model_id||'';
        var reportAvail=j.report_available;
        var reportDeleted=j.report_deleted;
        var patientName=j.patient_display_name||'';
        var sourceName=j.source_display_name||'';
        var displayName=patientName||sourceName||'Patient';
        var fileName=(!patientName&&sourceName)?sourceName:'';
        var dc=j.decision_code||'';
        var railClass='';
        if(dc==='MRI_REVIEW_DEFER')railClass=' defer';
        else if(dc==='CONTINUE_MRI')railClass=' continue';
        var statusText='';
        var isFailed=status==='failed'||status==='normalization_failed';
        if(isFailed){statusText='Analysis failed'}
        else if(reportAvail){statusText='&#128196; '+(decision||'Report available')}
        else if(reportDeleted){statusText='Report deleted'}
        else{statusText=decision||(status==='completed'?'Completed':status)}
        var deleteBtn='';
        if(reportAvail&&!isFailed){
          deleteBtn=' <button class="btn-delete-report" onclick="event.stopPropagation();deleteReport(\''+j.job_id+'\',\''+selectedModelWorkflowId+'\')" title="Delete report">Delete report</button>';
        }
        var rowClick=isFailed?'':' onclick="openJob(\''+j.job_id+'\')"';
        html+='<div class="cr-history-item '+status+railClass+'"'+rowClick+'>'+
          '<div class="cr-history-header"><span class="cr-history-source">'+displayName+'</span>'+
          '<span class="cr-history-time">'+ts+'</span></div>'+
          (fileName?'<div class="cr-history-meta">'+fileName+'</div>':'')+
          '<div class="cr-history-detail">'+statusText+deleteBtn+'</div>'+
          '<div class="cr-history-meta">'+(model?'Model: '+model.substring(0,16):'')+' &middot; '+j.job_id.substring(0,8)+'</div>'+
          '</div>';
      });
      }
      if(deletedJobs.length>0){
        html+='<details class="cr-deleted-reports"><summary>Deleted reports ('+deletedJobs.length+')</summary>';
        deletedJobs.forEach(function(j){
          var ts=j.created_at?j.created_at.substring(11,19):'';
          var patientName=j.patient_display_name||'';
          var sourceName=j.source_display_name||'';
          var displayName=patientName||sourceName||'Patient';
          var model=j.model_id||'';
          html+='<div class="cr-deleted-report-item">'+
            '<span>'+displayName+'</span>'+
            (model?' <span style="font-size:var(--fs-11);margin-left:var(--sp-8)">'+model.substring(0,16)+'</span>':'')+
            ' <span style="font-size:var(--fs-11);margin-left:auto">'+ts+'</span>'+
            '</div>';
        });
        html+='</details>';
      }
      list.innerHTML=html;
    }).catch(function(){});
}

function deleteReport(jobId,workflowId){
  if(!confirm('Delete this generated report? The patient file will remain available. You can run this model again after deletion.'))return;
  _authFetch(baseUrl+'/demo/api/jobs',{
    method:'POST',
    headers:{'Content-Type':'application/json'},
    body:JSON.stringify({action:'delete_report',job_id:jobId,workflow_id:workflowId})
  }).then(function(r){return r.json()}).then(function(data){
    if(data.status==='deleted'){
      if(currentJobId===jobId){renderDecisionPlaceholder()}
      loadJobHistory();
    }
  }).catch(function(){});
}

function openJob(jobId){
  _authFetchTicket(jobId,'report').then(function(ticket){
    window.location.href=baseUrl+'/demo/report/'+jobId+'?auth_ticket='+encodeURIComponent(ticket);
  }).catch(function(){
    // Do not silently fall back to the bare report URL. Redirect to login with
    // next so the user can return to the report after authenticating.
    try{if(typeof window!=='undefined'&&window.location){window.location.href='/demo/login?next='+encodeURIComponent('/demo/report/'+jobId)}}catch(e){}
  });
}

function openWorkspace(jobId){
  _authFetchTicket(jobId,'workspace').then(function(ticket){
    window.location.href=baseUrl+'/demo/workspace/'+jobId+'?auth_ticket='+encodeURIComponent(ticket);
  }).catch(function(){_redirectToLogin()});
}

function fetchInitialEvents(jobId){
  _authFetch(baseUrl+'/demo/api/jobs/'+jobId+'/events')
    .then(function(r){return r.json()})
    .then(function(data){
      if(data.events){data.events.forEach(function(ev){processEvent(ev)})}
    }).catch(function(){});
}

function connectSSE(jobId){
  if(eventSource){eventSource.close()}
  _authFetchTicket(jobId,'stream').then(function(ticket){
    eventSource=new EventSource(baseUrl+'/demo/api/jobs/'+jobId+'/events/stream?auth_ticket='+encodeURIComponent(ticket));
    setConnectionState('connecting');
    eventSource.addEventListener('job_event',function(e){
      try{var ev=JSON.parse(e.data);setState('running');processEvent(ev)}catch(ex){}
    });
    eventSource.addEventListener('stream_complete',function(){
      setConnectionState('live');
      isSubmitting=false;
      updateReadiness();
      if(hasSeenFailure){
        setState('failed');
        collapseEventPanel('failed');
        // Show failed message in decision card
        var card=document.getElementById('cr-decision-card');
        if(card){card.innerHTML='<div style="font-size:var(--fs-14);color:var(--status-error);padding:var(--sp-8) 0">Analysis failed. No report was generated.</div>';card.className='cr-decision-card';card.classList.remove('hidden')}
      }else{
        markPipelineComplete();
        fetchDecision(jobId);
        setState('completed');
        collapseEventPanel('completed');
      }
      if(eventSource){eventSource.close();eventSource=null}
      loadJobHistory();
    });
    eventSource.onopen=function(){setConnectionState('live');setState('running')};
    eventSource.onerror=function(){
      if(eventSource&&eventSource.readyState===EventSource.CLOSED){
        setConnectionState('disconnected');setState('failed');collapseEventPanel('failed');
      }else{setConnectionState('reconnecting');setState('reconnecting')}
    };
  }).catch(function(){
    setConnectionState('disconnected');
    setState('failed');
  });
}

function processEvent(ev){
  if(!ev)return;
  if(ev.sequence<=lastSequence)return;
  lastSequence=ev.sequence;
  eventCache.push(ev);
  updatePipeline(ev);
  addEventRow(ev);
}

function updatePipeline(ev){
  var stage=ev.event_type||'';
  var status=ev.status||'';
  var id=STAGE_MAP[stage]||FAIL_MAP[stage]||'';
  if(!id)return;
  var el=document.getElementById(id);
  if(!el)return;
  var isFail=FAIL_MAP[stage]!==undefined;
  if(isFail||status==='failed'){
    hasSeenFailure=true;
    el.className='cr-stage failed';
    var icon=el.querySelector('.cr-stage-icon');
    if(icon){icon.textContent='\u2717';icon.className='cr-stage-icon failed'}
  }else if(status==='completed'){
    // Do not mark stage-complete as completed if any failure was seen
    if(id==='stage-complete'&&hasSeenFailure)return;
    el.className='cr-stage completed';
    var icon=el.querySelector('.cr-stage-icon');
    if(icon){icon.textContent='\u2713';icon.className='cr-stage-icon completed'}
  }else if(status==='started'||status==='resolved'){
    el.className='cr-stage active';
    var icon=el.querySelector('.cr-stage-icon');
    if(icon){icon.textContent='\u25CF';icon.className='cr-stage-icon active'}
  }
  var dur=el.querySelector('.cr-stage-dur');
  if(dur&&ev.duration_ms){dur.textContent=ev.duration_ms+' ms'}
}

function addEventRow(ev){
  var panel=document.getElementById('cr-event-list');
  if(!panel)return;
  var emptyEl=document.getElementById('cr-event-empty');
  if(emptyEl){emptyEl.style.display='none'}
  var status=ev.status||'';
  var cls='cr-event-row';
  if(status==='completed')cls+=' completed';
  else if(status==='failed')cls+=' failed';
  else if(status==='started'||status==='resolved')cls+=' active';
  var ts=ev.timestamp?ev.timestamp.substring(11,19):'';
  var typeLabel=ev.event_type||'';
  if(typeLabel.length>40)typeLabel=typeLabel.substring(0,37)+'...';
  var div=document.createElement('div');
  div.className=cls;
  div.innerHTML='<span class="cr-event-seq">'+ev.sequence+'</span>'+
    '<span class="cr-event-type" title="'+ev.event_type+'">'+typeLabel+'</span>'+
    '<span class="cr-event-status '+status+'">'+status+'</span>'+
    '<span class="cr-event-time">'+ts+'</span>'+
    (ev.duration_ms?'<span class="cr-event-dur">'+ev.duration_ms+'ms</span>':'');
  panel.appendChild(div);
  while(panel.children.length>MAX_EVENTS){panel.removeChild(panel.firstChild)}
  if(autoScroll){panel.scrollTop=panel.scrollHeight}
}

function resetPipeline(){
  hasSeenFailure=false;
  var stages=document.querySelectorAll('.cr-stage');
  stages.forEach(function(s){
    s.className='cr-stage';
    var icon=s.querySelector('.cr-stage-icon');
    if(icon){icon.textContent='\u25CF';icon.className='cr-stage-icon pending'}
    var dur=s.querySelector('.cr-stage-dur');
    if(dur){dur.textContent=''}
  });
}

function resetEventPanel(){
  var panel=document.getElementById('cr-event-list');
  if(panel){panel.innerHTML=''}
  eventCache=[];
  lastSequence=0;
}

function setConnectionState(state){
  var dot=document.getElementById('cr-status-dot');
  if(dot){
    dot.className='cr-status-dot '+state;
    if(state==='live')dot.className='cr-status-dot live';
    else if(state==='connecting'||state==='reconnecting')dot.className='cr-status-dot connecting';
    else if(state==='disconnected')dot.className='cr-status-dot disconnected';
    else dot.className='cr-status-dot idle';
  }
}

function fetchDecision(jobId){
  _authFetch(baseUrl+'/demo/api/jobs/'+jobId)
    .then(function(r){return r.json()})
    .then(function(job){
      // Failed jobs must not render decision/report
      var jobStatus=job.overall_status||'';
      if(jobStatus==='failed'||jobStatus==='normalization_failed'){
        var card=document.getElementById('cr-decision-card');
        if(card){card.innerHTML='<div style="font-size:var(--fs-14);color:var(--status-error);padding:var(--sp-8) 0">Analysis failed. No report was generated.</div>';card.className='cr-decision-card';card.classList.remove('hidden')}
        return;
      }
      var wf=job.workflow_runs?job.workflow_runs['bremen']:null;
      if(!wf||!wf.result_summary)return;
      var rs=wf.result_summary;
      var code=rs.decision_code||rs.triage_recommendation||'';
      var name=rs.decision_display_name||code;
      var policy=rs.decision_policy_id||'';
      var prob=rs.probability!==undefined?rs.probability:null;
      var thresh=rs.threshold_applied!==undefined?rs.threshold_applied:null;
      var card=document.getElementById('cr-decision-card');
      if(!card)return;
      var isDefer=(code==='MRI_REVIEW_DEFER');
      var iconChar=isDefer?'\u23F8':'\u2795';
      var headline=isDefer?'MRI can wait':'MRI recommended';
      var explanation=isDefer
        ?'Both breasts looked similar in this scan. This is not a diagnosis \u2014 a clinician makes the final decision.'
        :'Differences were detected in this scan. This is not a diagnosis \u2014 a clinician makes the final decision.';
      var html='<div class="cr-decision-headline"><span style="margin-right:8px">'+iconChar+'</span>'+headline+'</div>';
      html+='<div style="font-size:var(--fs-14);color:var(--text-secondary);margin-bottom:var(--sp-8)">Ask your clinician to confirm</div>';
      html+='<div style="font-size:var(--fs-13);color:var(--text-secondary);margin-bottom:var(--sp-12);line-height:1.5">'+explanation+'</div>';
      if(prob!==null&&thresh!==null){
        var pct=Math.min(100,Math.max(0,prob*100));
        var threshPct=Math.min(100,Math.max(0,thresh*100));
        html+='<div class="cr-decision-score"><div class="cr-score-bar"><div class="cr-score-fill" style="width:'+pct+'%"></div><div class="cr-score-threshold" style="left:'+threshPct+'%"></div></div></div>';
        var scoreLabel='Score '+(prob===0?'0.000':(prob<0.001?'<0.001':prob.toFixed(3)));
        var threshLabel='Threshold '+(thresh===0?'0.000':(thresh<0.001?'<0.001':thresh.toFixed(3)));
        html+='<div style="font-size:var(--fs-13);color:var(--text-secondary);margin-bottom:var(--sp-4)">'+scoreLabel+' \u00B7 '+threshLabel+'</div>';
      }else if(prob===null||prob===undefined||!isFinite(prob)){
        html+='<div style="font-size:var(--fs-13);color:var(--text-secondary);margin-bottom:var(--sp-4)">Score — &middot; '+(thresh!==null&&thresh!==undefined&&isFinite(thresh)?'Threshold '+(thresh===0?'0.000':(thresh<0.001?'<0.001':thresh.toFixed(3))):'Threshold —')+'</div>';
      }else{
        html+='<div style="font-size:var(--fs-13);color:var(--text-secondary);margin-bottom:var(--sp-4)">Score '+(prob===0?'0.000':(prob<0.001?'<0.001':prob.toFixed(3)))+' \u00B7 '+(thresh!==null&&thresh!==undefined&&isFinite(thresh)?'Threshold '+(thresh===0?'0.000':(thresh<0.001?'<0.001':thresh.toFixed(3))):'Threshold —')+'</div>';
      }
      html+='<div style="display:flex;gap:8px;align-items:center">';
      html+='<a class="cr-report-link" href="'+baseUrl+'/demo/report/'+jobId+'" target="_blank" rel="noopener" onclick="event.preventDefault();openJob(\''+jobId+'\')">Open report</a>';
      html+=' <a class="cr-report-link" href="'+baseUrl+'/demo/workspace/'+jobId+'" target="_blank" rel="noopener" onclick="event.preventDefault();openWorkspace(\''+jobId+'\')">Open workspace</a>';
      html+='</div>';
      html+='<hr style="border:none;border-top:1px solid var(--border);margin:var(--sp-12) 0">';
      html+='<div style="font-size:var(--fs-11);color:var(--text-secondary)">'+code+' \u00B7 '+policy+' <span class="cr-badge pending">Certification: pending</span> <span class="cr-badge not_configured" style="margin-left:4px">Technical demo only</span></div>';
      card.innerHTML=html;
      card.className='cr-decision-card';
      if(code==='MRI_REVIEW_DEFER')card.className+=' defer';
      else if(code==='CONTINUE_MRI')card.className+=' continue';
      card.classList.remove('hidden');
    }).catch(function(){});
}

function toggleAutoScroll(){
  autoScroll=!autoScroll;
  var btn=document.getElementById('cr-autoscroll-btn');
  if(btn){btn.textContent=autoScroll?'Pause':'Follow';btn.className='btn-small'+(autoScroll?' active':'')}
}

function filterEvents(filter){
  var allBtn=document.getElementById('cr-filter-all');
  var compBtn=document.getElementById('cr-filter-completed');
  var failBtn=document.getElementById('cr-filter-failed');
  if(allBtn){allBtn.className='btn-small'+(filter==='all'?' active':'');allBtn.setAttribute('aria-pressed',filter==='all'?'true':'false')}
  if(compBtn){compBtn.className='btn-small'+(filter==='completed'?' active':'');compBtn.setAttribute('aria-pressed',filter==='completed'?'true':'false')}
  if(failBtn){failBtn.className='btn-small'+(filter==='failed'?' active':'');failBtn.setAttribute('aria-pressed',filter==='failed'?'true':'false')}
  var rows=document.querySelectorAll('.cr-event-row');
  rows.forEach(function(r){
    if(filter==='all'){r.classList.remove('hidden')}
    else if(filter==='completed'&&r.classList.contains('completed')){r.classList.remove('hidden')}
    else if(filter==='failed'&&r.classList.contains('failed')){r.classList.remove('hidden')}
    else{r.classList.add('hidden')}
  });
}

function collapseEventPanel(outcome){
  var panel=document.getElementById('cr-event-list');
  var actions=document.querySelector('.cr-event-actions');
  if(!panel)return;
  var now=new Date();
  var ts=now.toISOString().substring(11,19);
  // Derive completed/total counts from the actual rendered pipeline stages,
  // not from a stale hard-coded catalog length or the event cache. This keeps
  // the count accurate when execution_traces has all stages completed.
  var completedCount=document.querySelectorAll('.cr-stage.completed').length;
  var pipelineTotal=document.querySelectorAll('.cr-stage').length;
  if(pipelineTotal===0){pipelineTotal=Object.keys(STAGE_MAP).length}
  // Preserve the chronological event list; prepend the summary as a header row
  // instead of replacing the list with only the summary.
  var summary=document.createElement('div');
  summary.className='cr-event-summary';
  if(outcome==='completed'){
    summary.style.cssText='padding:var(--sp-8) var(--sp-12);font-size:var(--fs-13);color:var(--status-available);border-bottom:1px solid var(--border)';
    summary.textContent='Analysis complete \u00B7 '+completedCount+' of '+pipelineTotal+' pipeline stages completed \u00B7 '+ts;
  }else{
    summary.style.cssText='padding:var(--sp-8) var(--sp-12);font-size:var(--fs-13);color:var(--status-error);border-bottom:1px solid var(--border)';
    summary.textContent='Analysis stopped \u00B7 '+ts;
  }
  panel.insertBefore(summary,panel.firstChild);
  if(actions){actions.style.display='none'}
}

function renderDecisionPlaceholder(){
  var card=document.getElementById('cr-decision-card');
  if(!card)return;
  card.innerHTML='<div class="cr-decision-headline">Recommendation pending</div>'+
    '<div class="cr-decision-placeholder-copy">Recommendation will appear here after analysis.</div>'+
    '<div class="cr-decision-placeholder-copy">Technical demo only. A clinician makes the final decision.</div>';
  card.className='cr-decision-card cr-decision-placeholder';
}

function markPipelineComplete(){
  if(hasSeenFailure)return;
  document.querySelectorAll('.cr-stage').forEach(function(s){
    s.className='cr-stage completed';
    var icon=s.querySelector('.cr-stage-icon');
    if(icon){icon.textContent='\u2713';icon.className='cr-stage-icon completed'}
  });
}

// ---------------------------------------------------------------------------
// Research models in the Control Room (research only, not clinical).
// Research runs reuse the model card, Patients List, Analyze button, Execution
// Pipeline, decision card, history and Live Events panels, but are routed
// through the existing Research API v1 and its Model Runner path. Every
// authorization and data-transfer gate stays server-side; the UI only renders
// refusals as BLOCKED workflow states with the code kept next to the text.
// ---------------------------------------------------------------------------
var RV1=baseUrl+'/demo/api/research/v1';
// Existing hosted H5 catalog (GET /demo/api/h5/containers) runs through the additive
// hosted research path under the existing hosted access and data-processing policy.
var RH=baseUrl+'/demo/api/research/hosted/v1';
function rJobBase(jobId){return String(jobId||'').indexOf('rh-')===0?RH:RV1}
var RESEARCH_HISTORY_KEY='bremen_research_runs';
var research={active:false,models:[],model:null,detail:null,source:null,compat:null,pipelineHtml:null,seq:0,jobId:null,confirmed:false,t0:null};
var RESEARCH_BLOCKED={
  study_authorization_required:'This container is not covered by an active study authorization for this model. Ask the data owner to issue one (see the Research API docs).',
  research_sources_refused_on_hosted_deployment:'Real H5 research execution is disabled on this hosted deployment by policy.',
  research_upload_refused_on_hosted_deployment:'Research uploads are refused on this hosted deployment by policy.',
  research_sources_not_configured:'No research source directory is configured on this deployment.',
  research_source_dir_unavailable:'The configured research source directory is unavailable.',
  research_source_not_found:'The selected source is no longer available. Refresh the Patients List.',
  unit_selection_unknown:'One or more selected analysis units do not exist in this container.',
  container_schema_unsupported:'The container schema is not supported by the selected model (UNSUPPORTED_SCHEMA).',
  container_changed_during_inspection:'The container changed while it was inspected. Retry.',
  model_execution_unavailable:'The Model Runner could not execute the verified release.',
  research_release_unavailable:'The release manifest could not be verified.',
  frozen_threshold_unavailable:'The release declares no usable frozen threshold.',
  research_access_denied:'This account is not an authorized research user.',
  login_required:'Sign in to use research models.',
  HELD:'Scoring is on hold for this model by the release owner; no score is produced.',
  NOT_COMPATIBLE:'The container does not satisfy the model feature contract.',
  NOT_EVALUABLE:'The container has no unit that can be evaluated under the model feature contract.',
  UNSUPPORTED_SCHEMA:'The container schema is not supported.',
  hosted_source_unavailable:'The selected hosted container is no longer available. Refresh the Patients List.',
  hosted_h5_storage_not_configured:'No hosted H5 storage is configured on this deployment.',
  hosted_source_too_large:'The selected hosted container exceeds the configured size limit.',
  hosted_source_read_failed:'The hosted container could not be read from storage. Retry.',
  no_hosted_containers:'The hosted Patients List is empty.',
  research_job_failed:'The research job failed before producing results.'
};
function rEsc(s){return String(s===undefined||s===null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]})}
function rBlockedText(code){return RESEARCH_BLOCKED[code]||'Refused by the Research API.'}
function rJson(url,opts){
  return _authFetch(url,opts).then(function(r){
    return r.json().then(function(d){return {s:r.status,d:d||{}}},function(){return {s:r.status,d:{}}});
  });
}
function rRequestId(){
  if(window.crypto&&window.crypto.randomUUID)return 'cr-'+window.crypto.randomUUID();
  return 'cr-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2,12);
}
var RESEARCH_STAGES=[
  ['rstage-release','Release manifest verified','Model id, version, release digest and frozen threshold read from the verified release.'],
  ['rstage-source','Authorized source selected','Sources listed by the Research API, or the existing hosted Patients List under the hosted access and data-processing policy.'],
  ['rstage-compat','Input compatibility','Container schema and the selected model feature contract are checked before execution.'],
  ['rstage-accepted','Research request accepted','The Research API accepted (or refused) the job; refusals are shown as BLOCKED.'],
  ['rstage-runner','Model Runner execution','The Worker installs and executes the verified release.'],
  ['rstage-results','Research results','Per-unit research scores with the release digest executed by the Worker.']
];
function rStage(id,status,caption){
  var el=document.getElementById(id);if(!el)return;
  var icon=el.querySelector('.cr-stage-icon');
  var cls={completed:'completed',failed:'failed',blocked:'failed',active:'active'}[status]||'';
  el.className='cr-stage'+(cls?' '+cls:'');
  if(icon){icon.textContent=status==='completed'?'\u2713':((status==='failed'||status==='blocked')?'\u2717':'\u25CF');icon.className='cr-stage-icon '+(cls||'pending')}
  if(caption!==undefined){var c=el.querySelector('.cr-stage-caption');if(c)c.textContent=caption}
  var dur=el.querySelector('.cr-stage-dur');if(dur)dur.textContent=status==='blocked'?'BLOCKED':'';
  research.seq+=1;
  addEventRow({sequence:research.seq,event_type:'research.'+id.replace('rstage-','')+'.'+(status==='blocked'?'blocked':status),status:status==='blocked'?'failed':(status==='active'?'started':status),timestamp:new Date().toISOString()});
}
var R_STAGE_CLASS='cr-stage';  // research stages reuse the MRI stage styling
function rRenderPipeline(){
  var p=document.querySelector('.cr-pipeline');if(!p)return;
  if(research.pipelineHtml===null)research.pipelineHtml=p.innerHTML;
  p.innerHTML=RESEARCH_STAGES.map(function(s){
    return '<div class="'+R_STAGE_CLASS+'" id="'+s[0]+'"><span class="cr-stage-icon pending">&#9679;</span><span class="cr-stage-text"><span class="cr-stage-label">'+s[1]+'</span><span class="cr-stage-caption">'+s[2]+'</span></span><span class="cr-stage-dur"></span></div>';
  }).join('');
}
function rRestorePipeline(){
  var p=document.querySelector('.cr-pipeline');
  if(p&&research.pipelineHtml!==null){p.innerHTML=research.pipelineHtml}
  research.pipelineHtml=null;
}
function rBanner(){return '<div class="cr-research-banner" role="note"><strong>Research only &middot; not clinically validated &middot; not for clinical use</strong></div>'}
function rCard(html,blocked){
  var card=document.getElementById('cr-decision-card');if(!card)return;
  card.innerHTML=rBanner()+html;card.className='cr-decision-card'+(blocked?' cr-research-blocked':'');card.classList.remove('hidden');
}
function rBlocked(stageId,code,detail){
  rStage(stageId,'blocked',code+' \u2014 '+rBlockedText(code));
  rCard('<div class="cr-decision-headline">BLOCKED</div><div class="cr-research-block"><code>'+rEsc(code)+'</code> \u2014 '+rEsc(rBlockedText(code))+(detail?'<div class="cr-research-detail">'+rEsc(detail)+'</div>':'')+'</div>',true);
  setState('failed');
  return false;
}
function rShowResearchPanel(on){
  var c=document.getElementById('cr-research-confirm');if(c)c.hidden=true;
  research.confirmed=false;
  var mb=document.getElementById('cr-analyze-btn');if(mb)mb.classList.toggle('hidden',!!on);
  var rb=document.getElementById('cr-analyze-research-btn');if(rb){rb.classList.toggle('hidden',!on);rb.disabled=true}
  var info=document.getElementById('cr-research-info');if(info&&!on)info.innerHTML='';
  var up=document.getElementById('cr-upload-area');
  if(up){if(on){up.dataset.researchHidden='true';up.classList.add('hidden')}else if(up.dataset.researchHidden==='true'){delete up.dataset.researchHidden;if(up.dataset.uploadEnabled!=='false')up.classList.remove('hidden')}}
}
function researchDeactivate(){
  var sel=document.getElementById('cr-research-select');if(sel)sel.value='';
  researchLoadFixtures(null);
  research.active=false;research.model=null;research.detail=null;research.source=null;research.compat=null;research.jobId=null;
  rShowResearchPanel(false);rRestorePipeline();resetEventPanel();renderDecisionPlaceholder();
  selectedSource=null;var ss=document.getElementById('cr-source-status');if(ss){ss.textContent='No source selected';ss.className='cr-source-status'}
  setState('idle');loadContainerCatalog();loadJobHistory();
}
function loadResearchModels(){
  var box=document.getElementById('cr-research-models');if(!box)return;
  if(!_getAccessToken()){box.innerHTML='<div class="cr-research-note">Research models: sign in as an authorized research user.</div>';return}
  rJson(RV1+'/models').then(function(x){
    if(x.s!==200){var c=x.d.error||String(x.s);box.innerHTML='<div class="cr-research-note"><code>'+rEsc(c)+'</code> \u2014 '+rEsc(rBlockedText(c))+'</div>';return}
    research.models=x.d.models||[];
    if(!research.models.length){box.innerHTML='<div class="cr-research-note">No research models published.</div>';return}
    var html='<div class="cr-field-row"><div class="cr-field-label">Research</div><div class="cr-field-value"><select id="cr-research-select" onchange="onResearchModelSelect(this)" aria-label="Research model (research only)"><option value="">\u2014 none (MRI workflow) \u2014</option>';
    research.models.forEach(function(m){html+='<option value="'+rEsc(m.model_id)+'">'+rEsc(m.display_name||m.model_id)+' \u00B7 v'+rEsc(m.model_version)+' (research only)</option>'});
    html+='</select></div></div>';
    box.innerHTML=html;
    var want=new URLSearchParams(window.location.search).get('research_model_id');
    if(want){var sel=document.getElementById('cr-research-select');if(sel){sel.value=want;if(sel.value===want)onResearchModelSelect(sel)}}
  }).catch(function(){box.innerHTML='<div class="cr-research-note">Research catalog unavailable.</div>'});
}
function onResearchModelSelect(sel){
  var mid=sel.value;
  currentJobId=null;research.jobId=null;resetEventPanel();research.seq=0;
  if(!mid){researchDeactivate();return}
  research.active=true;rShowResearchPanel(true);research.model=mid;research.detail=null;research.source=null;research.compat=null;selectedSource=null;
  rRenderPipeline();
  rCard('<div class="cr-decision-headline">Research result pending</div><div class="cr-decision-placeholder-copy">Select an authorized source, then Analyze.</div>');
  setState('idle');
  rStage('rstage-release','active');
  rJson(RV1+'/models/'+encodeURIComponent(mid)).then(function(x){
    if(x.s!==200)return rBlocked('rstage-release',x.d.error||String(x.s));
    var d=x.d;research.detail=d;var thr=d.frozen_threshold||{};
    rStage('rstage-release','completed','v'+(d.model_version||'\u2014')+' \u00B7 release '+(d.release_id||'\u2014')+' \u00B7 digest '+(d.release_digest||'\u2014'));
    var info=document.getElementById('cr-research-info');
    if(info){
      var rows=[['Model',(d.display_name||d.model_id)+' \u00B7 v'+(d.model_version||'')],['Model id',d.model_id],['Release',d.release_id],['Release digest',d.release_digest],
        ['Frozen threshold',(thr.value===null||thr.value===undefined)?'unavailable':thr.value],['Scoring',((d.scoring||{}).status)||'\u2014'],['Clinical use','none (research only)']];
      info.innerHTML=rows.map(function(r){return '<div class="cr-field-row"><div class="cr-field-label">'+rEsc(r[0])+'</div><div class="cr-field-value" title="'+rEsc(r[1])+'">'+rEsc(r[1])+'</div></div>'}).join('');
    }
    if(((d.scoring||{}).status)==='HELD')rBlocked('rstage-release','HELD',((d.scoring||{}).hold||{}).code);
    researchLoadFixtures(d);
  });
  loadContainerCatalog();loadJobHistory();
}
function researchLoadSources(){
  var list=document.getElementById('cr-container-list');var status=document.getElementById('cr-catalog-status');
  rJson(RV1+'/sources').then(function(x){
    if(x.s!==200||!(x.d.sources||[]).length){
      var code=(x.s!==200?(x.d.error||String(x.s)):(x.d.blocker||'no_authorized_sources'));
      if(x.s===200||code==='research_sources_refused_on_hosted_deployment'){researchLoadHostedSources(code);return}
      if(status){status.textContent='BLOCKED';status.className='cr-badge unavailable'}
      if(list){list.innerHTML='<li class="cr-empty"><code>'+rEsc(code)+'</code> \u2014 '+rEsc(RESEARCH_BLOCKED[code]||'No authorized real H5 source is available. Synthetic data is not substituted.')+'</li>'}
      rStage('rstage-source','blocked',code+' \u2014 '+(RESEARCH_BLOCKED[code]||'No authorized real H5 source is available.'));
      researchUpdateReadiness();return;
    }
    var srcs=x.d.sources;
    if(status){status.textContent=srcs.length+' authorized research source(s)';status.className='cr-badge available'}
    if(list){list.innerHTML=srcs.map(function(s){
      var sel=research.source&&research.source.id===s.source_id;
      return '<li class="cr-container-item'+(sel?' selected':'')+'" data-source-id="'+rEsc(s.source_id)+'" data-sname="'+rEsc(s.label||s.source_id)+'" tabindex="0" role="button" aria-current="'+(sel?'true':'false')+'"><span class="cr-container-name">'+rEsc(s.label||s.source_id)+'</span><span class="cr-container-meta">'+rEsc(s.size_bytes)+' bytes \u00B7 research source</span></li>';
    }).join('')}
    document.querySelectorAll('.cr-container-item').forEach(function(item){
      var pick=function(){researchSelectSource(item)};
      item.addEventListener('click',pick);
      item.addEventListener('keydown',function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();pick()}});
    });
    researchUpdateReadiness();
  }).catch(function(){if(list){list.innerHTML='<li class="cr-empty">Research sources unavailable.</li>'}});
}
function researchLoadHostedSources(v1code){
  var list=document.getElementById('cr-container-list');var status=document.getElementById('cr-catalog-status');
  rJson(baseUrl+'/demo/api/h5/containers').then(function(x){
    var cs=(x.s===200?(x.d.containers||[]):[]);
    if(!cs.length){
      var code=x.s!==200?(x.d.error||String(x.s)):(x.d.storage==='not_configured'?'hosted_h5_storage_not_configured':'no_hosted_containers');
      if(status){status.textContent='BLOCKED';status.className='cr-badge unavailable'}
      if(list){list.innerHTML='<li class="cr-empty"><code>'+rEsc(code)+'</code> \u2014 '+rEsc(rBlockedText(code))+(v1code?' <span class="cr-research-note">(Research API v1: <code>'+rEsc(v1code)+'</code>)</span>':'')+'</li>'}
      rStage('rstage-source','blocked',code+' \u2014 '+rBlockedText(code));
      researchUpdateReadiness();return;
    }
    if(status){status.textContent=cs.length+' patient(s) \u00B7 hosted Patients List';status.className='cr-badge available'}
    if(list){list.innerHTML=cs.map(function(c){
      var sel=research.source&&research.source.id===c.source_id;
      var name=c.patient_display_name||c.display_name||c.source_id;
      return '<li class="cr-container-item'+(sel?' selected':'')+'" data-source-id="'+rEsc(c.source_id)+'" data-source-kind="hosted" data-sname="'+rEsc(name)+'" tabindex="0" role="button" aria-current="'+(sel?'true':'false')+'"><span class="cr-container-name">'+rEsc(name)+'</span><span class="cr-container-meta">'+rEsc(c.size_bytes)+' bytes \u00B7 hosted H5 \u00B7 research only</span></li>';
    }).join('')}
    document.querySelectorAll('.cr-container-item').forEach(function(item){
      var pick=function(){researchSelectSource(item)};
      item.addEventListener('click',pick);
      item.addEventListener('keydown',function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();pick()}});
    });
    researchUpdateReadiness();
  }).catch(function(){if(list){list.innerHTML='<li class="cr-empty">Hosted Patients List unavailable.</li>'}});
}
// Engineering test inputs: the selected release's own synthetic golden fixtures, listed apart from
// the Patients List and run as the Research API's existing engineering_check job.
function researchLoadFixtures(d){
  var card=document.getElementById('cr-eng-card');var list=document.getElementById('cr-eng-list');if(!card||!list)return;
  var fx=d?((d.engineering_checks||{}).fixtures||[]):[];
  card.hidden=!fx.length;
  list.innerHTML=fx.map(function(f){
    var sel=research.source&&research.source.kind==='fixture'&&research.source.id===f.fixture_id;
    return '<li class="cr-container-item'+(sel?' selected':'')+'" data-source-id="'+rEsc(f.fixture_id)+'" data-source-kind="fixture" data-sname="Engineering test '+rEsc(f.fixture_id)+'" tabindex="0" role="button" aria-current="'+(sel?'true':'false')+'"><span class="cr-container-name">'+rEsc(f.fixture_id)+'</span><span class="cr-container-meta">synthetic release fixture \u00B7 ENGINEERING CHECK ONLY</span></li>';
  }).join('');
  list.querySelectorAll('.cr-container-item').forEach(function(item){
    var pick=function(){researchSelectSource(item)};
    item.addEventListener('click',pick);
    item.addEventListener('keydown',function(e){if(e.key==='Enter'||e.key===' '){e.preventDefault();pick()}});
  });
}
function researchSelectSource(item){
  document.querySelectorAll('.cr-container-item').forEach(function(i){i.classList.remove('selected');i.setAttribute('aria-current','false')});
  item.classList.add('selected');item.setAttribute('aria-current','true');
  var sid=item.getAttribute('data-source-id');
  var kind=item.getAttribute('data-source-kind');
  research.source={id:sid,name:item.getAttribute('data-sname'),kind:kind==='hosted'?'hosted':kind==='fixture'?'fixture':'research'};research.compat=null;
  var ss=document.getElementById('cr-source-status');if(ss){ss.textContent='Research source: '+research.source.name;ss.className='cr-source-status'}
  rStage('rstage-source','completed','Selected: '+research.source.name);
  researchCheckCompatibility();
}
function researchCheckCompatibility(){
  if(!research.source||!research.model)return;
  rStage('rstage-compat','active');research.compat=null;researchUpdateReadiness();
  var sid=research.source.id;
  if(research.source.kind==='fixture'){
    research.compat='COMPATIBLE';
    rStage('rstage-compat','completed','ENGINEERING CHECK ONLY \u00B7 synthetic fixture '+sid+' from the verified release (the Research API re-checks it)');
    setState('ready_to_submit');researchUpdateReadiness();return;
  }
  var curl=research.source.kind==='hosted'?RH+'/sources/'+encodeURIComponent(sid)+'/compatibility?model_id='+encodeURIComponent(research.model)
    :RV1+'/sources/'+encodeURIComponent(sid)+'/schema?model_id='+encodeURIComponent(research.model);
  rJson(curl).then(function(x){
    if(!research.source||research.source.id!==sid)return;
    if(x.s!==200){research.compat='BLOCKED';rBlocked('rstage-compat',x.d.error||String(x.s));researchUpdateReadiness();return}
    var c=x.d.compatibility||{};var mc=x.d.model_compatibility||{};
    var reasons=(c.reasons||[]).concat(mc.reasons||[]);
    if(mc.status!=='COMPATIBLE'){research.compat='BLOCKED';rBlocked('rstage-compat',reasons[0]||mc.status||c.status||'NOT_COMPATIBLE',reasons.join(', '))}
    else if(mc.execution&&mc.execution!=='AUTHORIZED'){research.compat='BLOCKED';rBlocked('rstage-compat',mc.execution)}
    else if(((mc.scoring||{}).status)==='HELD'){research.compat='BLOCKED';rBlocked('rstage-compat','HELD',((mc.scoring||{}).hold||{}).code)}
    else{research.compat='COMPATIBLE';rStage('rstage-compat','completed','COMPATIBLE \u00B7 feature contract '+(mc.feature_contract_id||'\u2014')+' \u00B7 schema '+(c.status||'\u2014'));setState('ready_to_submit')}
    researchUpdateReadiness();
  }).catch(function(){research.compat='BLOCKED';rStage('rstage-compat','failed','Compatibility check unavailable.');researchUpdateReadiness()});
}
function researchUpdateReadiness(){
  var btn=document.getElementById('cr-analyze-research-btn');if(!btn)return;
  var busy=jobState==='submitting'||jobState==='running';
  btn.disabled=!(research.detail&&research.source&&research.compat==='COMPATIBLE'&&!busy);
  if(btn.disabled){var c=document.getElementById('cr-research-confirm');if(c)c.hidden=true;research.confirmed=false}
}
// Analyze Research: nothing runs until the user confirms the full-container run at click time.
function researchRequestRun(){
  var btn=document.getElementById('cr-analyze-research-btn');if(!btn||btn.disabled)return;
  var c=document.getElementById('cr-research-confirm');if(!c)return;
  var t=document.getElementById('cr-research-confirm-text');
  if(t)t.textContent=(research.source&&research.source.kind==='fixture')
    ?'Run engineering test '+research.source.id+' (synthetic release fixture, not patient data) with '+(research.model||'the research model')+'?'
    :'Score every unit in '+((research.source&&research.source.name)||'the selected container')+' with '+(research.model||'the research model')+'?';
  c.hidden=false;
}
function researchCancelRun(){var c=document.getElementById('cr-research-confirm');if(c)c.hidden=true;research.confirmed=false}
function researchConfirmRun(){
  var c=document.getElementById('cr-research-confirm');if(c)c.hidden=true;
  research.confirmed=true;researchStart();
}
function researchStart(){
  if(!research.source||research.compat!=='COMPATIBLE'||research.confirmed!==true)return;
  research.confirmed=false;research.t0=Date.now();
  currentJobId=null;
  ['rstage-accepted','rstage-runner','rstage-results'].forEach(function(id){var el=document.getElementById(id);if(el){el.className='cr-stage';var i=el.querySelector('.cr-stage-icon');if(i){i.textContent='\u25CF';i.className='cr-stage-icon pending'}}});
  setState('submitting');rStage('rstage-accepted','active');researchUpdateReadiness();
  // Full-container research run (no unit selection): the explicit Analyze click on one
  // authorized source is the confirmation; the server enforces every gate.
  var hosted=research.source.kind==='hosted';
  var src=research.source.kind==='fixture'?{kind:'engineering_check',fixture_id:research.source.id}
    :{kind:hosted?'hosted_h5_source':'research_source',source_id:research.source.id};
  var body={request_id:rRequestId(),model_id:research.model,source:src};
  rJson(hosted?RH+'/jobs':RV1+'/jobs',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}).then(function(x){
    if(x.s!==202&&x.s!==200){rBlocked('rstage-accepted',x.d.error||String(x.s));researchUpdateReadiness();return}
    research.jobId=x.d.job_id;rStage('rstage-accepted','completed','Job '+String(x.d.job_id||'').substring(0,12));
    researchRemember({job_id:x.d.job_id,model_id:research.model,source:research.source.name,created_at:new Date().toISOString(),status:'QUEUED'});
    setState('running');rStage('rstage-runner','active');researchPoll(x.d.job_id);
  }).catch(function(){rStage('rstage-accepted','failed','Research API unreachable.');setState('failed');researchUpdateReadiness()});
}
function researchPoll(jobId){
  rJson(rJobBase(jobId)+'/jobs/'+encodeURIComponent(jobId)).then(function(x){
    if(research.jobId!==jobId)return;
    var d=x.d;
    if(x.s===200&&(d.status==='QUEUED'||d.status==='RUNNING')){rProgress(d);setTimeout(function(){researchPoll(jobId)},2000);return}
    researchRenderJob(d,x.s);
  }).catch(function(){rStage('rstage-runner','failed','Lost contact with the Research API.');setState('failed')});
}
function rElapsed(){return research.t0?((Date.now()-research.t0)/1000).toFixed(1)+' s':'\u2014'}
function rProgressText(d){
  var p=d.progress||{};var parts=[d.status==='QUEUED'?'queued':(p.phase||'running').replace(/_/g,' ')];
  if(typeof p.measurements_total==='number')parts.push((p.measurements_processed||0)+'/'+p.measurements_total+' measurements');
  if(typeof p.units_total==='number')parts.push((p.units_processed||0)+'/'+p.units_total+' unit(s)');
  return parts.join(' \u00B7 ');
}
function rProgress(d){rStage('rstage-runner','active',rProgressText(d)+' \u00B7 elapsed '+rElapsed())}
function rLatency(d){
  var a=Date.parse(d.started_at||''),b=Date.parse(d.finished_at||'');
  var server=(isFinite(a)&&isFinite(b))?((b-a)/1000).toFixed(1)+' s':'\u2014';
  return 'Latency '+server+' (Research API job start \u2192 finish)'+(research.t0?' \u00B7 '+rElapsed()+' since Analyze Research':'');
}
function rPct(v){return (typeof v==='number'&&isFinite(v))?(v*100).toFixed(1)+'%':'\u2014'}
function researchRenderJob(d,httpStatus){
  researchRemember({job_id:d.job_id,status:d.status,outcome:d.outcome});
  if(httpStatus&&httpStatus!==200){rBlocked('rstage-runner',d.error||String(httpStatus));return}
  if(d.status==='REFUSED'){rStage('rstage-runner','blocked');return rBlocked('rstage-accepted',(d.refusal||{}).code||'refused',(d.refusal||{}).reason)}
  if(d.status==='HELD'){return rBlocked('rstage-runner','HELD',(d.hold||{}).code)}
  if(d.status==='FAILED'){rStage('rstage-runner','failed',(d.error||'failed')+' \u2014 the job failed before producing results.');setState('failed');rCard('<div class="cr-decision-headline">Research run failed</div><div class="cr-research-block"><code>'+rEsc(d.error||'failed')+'</code></div>',true);researchUpdateReadiness();loadJobHistory();return}
  rStage('rstage-runner','completed','Executed by the Model Runner.');
  var results=d.results||[];
  if(!results.length){rBlocked('rstage-results',d.outcome||'NOT_EVALUABLE',(((d.context||{}).preparation||{}).reasons||[]).join(', '));loadJobHistory();return}
  var evaluated=results.filter(function(r){return r.status==='EVALUATED'});
  var footer='<div class="cr-research-detail">'+rEsc(rProgressText(d))+' \u00B7 '+rEsc(rLatency(d))+'</div>';
  if(!evaluated.length){
    var why=[];results.forEach(function(r){(r.reasons||[]).forEach(function(x){if(why.indexOf(x)<0)why.push(x)})});
    rStage('rstage-results','blocked',(d.outcome||'NOT_EVALUABLE')+' \u2014 '+(why[0]||rBlockedText('NOT_EVALUABLE')));
    rCard('<div class="cr-decision-headline">NOT_EVALUABLE</div><div class="cr-research-block"><span class="cr-research-notevaluable">This container cannot be processed by this research model.</span>'+
      '<div class="cr-research-detail">Scientific reason: <code>'+rEsc(why.join(', ')||'not reported')+'</code></div>'+
      '<div class="cr-research-detail">No score was produced; nothing is wrong with the run itself.</div></div>'+footer+
      '<div class="cr-research-detail">Model '+rEsc(d.model_id)+' \u00B7 v'+rEsc((d.model||{}).model_version)+' \u00B7 release '+rEsc((d.model||{}).release_id)+'</div>',true);
    setState('completed');researchUpdateReadiness();loadJobHistory();return;
  }
  rStage('rstage-results','completed',results.length+' unit(s) \u00B7 outcome '+(d.outcome||'\u2014')+' \u00B7 '+rLatency(d));
  var html='<div class="cr-decision-headline">Research result</div><div class="cr-research-sub">Research score \u2014 not a clinical probability, uncalibrated. Shown as an uncalibrated percentage of the positive-class model score.</div><table class="cr-research-table"><tr><th>Unit</th><th>Status</th><th>Research score</th><th>Frozen threshold</th><th>Margin</th><th>Research classification</th><th>Release executed by Worker</th><th>Reasons</th></tr>';
  results.forEach(function(r){
    var thr=(r.frozen_threshold||{}).value;var sc=r.research_score;var rel=r.executed_release||{};
    var hasBoth=typeof sc==='number'&&isFinite(sc)&&typeof thr==='number'&&isFinite(thr);
    var margin=hasBoth?(sc-thr):null;
    var cls=hasBoth?((sc>=thr?'above':'below')+' frozen threshold (research only)'):'\u2014';
    var label=r.registered_class_label?String(r.registered_class_label):'class label not declared by release';
    html+='<tr><td>'+rEsc(r.analysis_unit_id)+'</td><td>'+rEsc(r.status)+'</td><td><span class="cr-research-score">'+rEsc(rPct(sc))+'</span><br><span class="cr-research-detail">'+rEsc(sc===null||sc===undefined?'\u2014':sc)+'</span></td><td>'+rEsc(rPct(thr))+'<br><span class="cr-research-detail">'+rEsc(thr===null||thr===undefined?'\u2014':thr)+'</span></td><td>'+rEsc(margin===null?'\u2014':(margin>=0?'+':'')+margin.toFixed(4))+'</td><td>'+rEsc(cls)+'<br><span class="cr-research-detail">'+rEsc(label)+'</span></td><td>'+rEsc(rel.manifest_digest||('none ('+(rel.attribution||'unattributed')+')'))+'</td><td>'+rEsc((r.reasons||[]).join(', '))+'</td></tr>';
  });
  html+='</table>'+rEngineeringNote(d)+footer+'<div class="cr-research-detail">Model '+rEsc(d.model_id)+' \u00B7 v'+rEsc((d.model||{}).model_version)+' \u00B7 release '+rEsc((d.model||{}).release_id)+' \u00B7 data use '+rEsc(d.data_use_class)+'</div>';
  rCard(html,false);setState('completed');researchUpdateReadiness();loadJobHistory();
}
function rEngineeringNote(d){
  if(d.input_label!=='ENGINEERING_CHECK_ONLY')return '';
  var out='<div class="cr-research-block"><b>ENGINEERING TEST</b> \u2014 synthetic release fixture, not patient data, excluded from ranking. Not a scientific or clinical result.';
  var ref=(d.provenance||{}).golden_reference;var rs=d.results||[];
  if(ref&&ref.expected&&rs.length===1){
    var r=rs[0],e=ref.expected,ok;
    if(e.status==='ok'){ok=r.status==='EVALUATED'&&Math.abs((r.research_score||0)-e.probability)<=1e-9&&r.predicted_class===e.prediction}
    else{ok=r.status==='UNAVAILABLE'&&(r.reasons||[]).indexOf(e.safe_reason)>=0}
    out+='<div class="cr-research-detail">'+(ok?'Matches':'Differs from')+' golden reference '+rEsc(ref.case_id)+' (engineering check).</div>';
  }
  return out+'</div>';
}
function researchRuns(){try{var s=_getSessionStorage();return s?JSON.parse(s.getItem(RESEARCH_HISTORY_KEY)||'[]'):[]}catch(e){return []}}
function researchRemember(entry){
  var s=_getSessionStorage();if(!s||!entry.job_id)return;
  var runs=researchRuns();var found=false;
  runs.forEach(function(r){if(r.job_id===entry.job_id){found=true;Object.keys(entry).forEach(function(k){if(entry[k]!==undefined)r[k]=entry[k]})}});
  if(!found)runs.unshift(entry);
  try{s.setItem(RESEARCH_HISTORY_KEY,JSON.stringify(runs.slice(0,20)))}catch(e){}
}
function researchHistory(){
  var list=document.getElementById('cr-job-list');if(!list)return;
  var runs=researchRuns().filter(function(r){return r.model_id===research.model});
  if(!runs.length){list.innerHTML='<div class="cr-empty">No research runs in this session.</div>';return}
  list.innerHTML=runs.slice(0,10).map(function(r){
    var failed=r.status==='FAILED'||r.status==='REFUSED'||r.status==='HELD';
    return '<div class="cr-history-item '+(failed?'failed':'completed')+'" onclick="openResearchRun(\''+rEsc(r.job_id)+'\')"><div class="cr-history-header"><span class="cr-history-source">'+rEsc(r.source||'Research source')+'</span><span class="cr-history-time">'+rEsc((r.created_at||'').substring(11,19))+'</span></div><div class="cr-history-detail">'+rEsc((failed&&r.status!=='FAILED'?'BLOCKED \u00B7 ':'')+(r.status||'')+(r.outcome?' \u00B7 '+r.outcome:''))+' \u00B7 research only</div><div class="cr-history-meta">'+rEsc(String(r.job_id).substring(0,12))+'</div></div>';
  }).join('');
}
function openResearchRun(jobId){
  if(!research.active)return;
  research.jobId=jobId;research.t0=null;rRenderPipeline();resetEventPanel();research.seq=0;
  rStage('rstage-release',research.detail?'completed':'active');
  rJson(rJobBase(jobId)+'/jobs/'+encodeURIComponent(jobId)).then(function(x){if(research.jobId===jobId)researchRenderJob(x.d,x.s)});
}
window.onResearchModelSelect=onResearchModelSelect;
window.researchRequestRun=researchRequestRun;
window.researchConfirmRun=researchConfirmRun;
window.researchCancelRun=researchCancelRun;
window.openResearchRun=openResearchRun;

window.loadContainerCatalog=loadContainerCatalog;
window.selectContainer=selectContainer;
window.handleFileSelect=handleFileSelect;
window.loadModelCatalog=loadModelCatalog;
window.onModelSelect=onModelSelect;
window.updateReadiness=updateReadiness;
window.startAnalysis=startAnalysis;
window.loadJobHistory=loadJobHistory;
window.openJob=openJob;
window.openWorkspace=openWorkspace;
window.toggleAutoScroll=toggleAutoScroll;
window.filterEvents=filterEvents;
window.deleteReport=deleteReport;

init();
})();
</script>
"""


def build_control_room_page(
    base_url: str = "http://localhost:8000",
    request_id: str = "",
) -> str:
    """Build the Bremen Control Room HTML page.

    Parameters
    ----------
    base_url : Base URL of the service.
    request_id : Request ID for correlation.

    Returns
    -------
    A complete HTML5 document as a string.
    """
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Bremen Control Room — MRI Triage Decision Support</title>
<style>{_CSS}</style>
</head>
<body>
<div class="cr-page">
  <div class="cr-header">
    <div>
      <div class="cr-brand">Bremen</div>
      <div class="cr-question">Should the patient continue to MRI?</div>
    </div>
    <div class="cr-header-right">
      <a href="/demo" class="cr-model-link" id="cr-model-link">Change model</a>
      <a href="/demo/model-guide" class="cr-model-link">Model guide</a>
      <a href="/demo/model-playground" class="cr-model-link">Model playground</a>
      <a href="/demo/api-docs" class="cr-model-link">API docs</a>
      <div class="cr-badges" id="cr-readiness">
        <span class="cr-badge pending">Checking...</span>
      </div>
    </div>
  </div>

  <div class="cr-main">
    <!-- Left column: 320px -->
    <div class="cr-left">
      <div class="cr-card">
        <div class="cr-card-title">Model</div>
        <div class="cr-field-table" id="cr-model-info">
          <div class="cr-field-row"><div class="cr-field-label">Status</div><div class="cr-field-value" style="white-space:normal">Loading...</div></div>
        </div>
        <div class="cr-field-table" id="cr-research-models"></div>
        <div class="cr-field-table" id="cr-research-info"></div>
        
      </div>

      <div class="cr-card">
        <div class="cr-card-title">Patients List</div>
        <div id="cr-catalog-status" class="cr-catalog-status">Loading...</div>
        <ul class="cr-container-list" id="cr-container-list" role="list" aria-label="Available containers">
          <li class="cr-empty">Loading containers...</li>
        </ul>
        <div style="margin-top:var(--sp-8)">
          <button class="btn-small" onclick="loadContainerCatalog()" style="width:100%">Refresh Patients</button>
        </div>
      </div>

      <div class="cr-card" id="cr-eng-card" hidden>
        <div class="cr-card-title">Engineering test inputs (synthetic)</div>
        <div class="cr-research-note">Synthetic release fixtures &middot; ENGINEERING CHECK ONLY &middot; not patient data &middot; excluded from ranking. Separate from the Patients List.</div>
        <ul class="cr-container-list" id="cr-eng-list" role="list" aria-label="Synthetic engineering test inputs"></ul>
      </div>

      <button class="btn-primary" id="cr-analyze-btn" onclick="startAnalysis()" disabled aria-label="Start analysis">Analyze</button>
      <button class="btn-primary hidden" id="cr-analyze-research-btn" onclick="researchRequestRun()" disabled aria-label="Analyze research (research only)">Analyze Research</button>
      <div class="cr-research-confirm" id="cr-research-confirm" role="dialog" aria-label="Confirm full-container research run" hidden>
        <div id="cr-research-confirm-text">Score every unit in the selected container with the research model?</div>
        <div class="cr-research-detail">Research only &middot; not clinically validated &middot; not for clinical use.</div>
        <div class="cr-research-confirm-actions"><button class="btn-small" id="cr-research-confirm-run" onclick="researchConfirmRun()">Confirm and run</button><button class="btn-small" id="cr-research-confirm-cancel" onclick="researchCancelRun()">Cancel</button></div>
      </div>

      <div class="cr-card">
        <div class="cr-card-title">Source</div>
        <div class="cr-upload-area" id="cr-upload-area">
          <div class="cr-upload-label">Upload a new H5 file for analysis</div>
          <input type="file" id="cr-file-input" accept=".h5,.hdf5" style="display:none">
          <button class="btn-secondary" onclick="document.getElementById('cr-file-input').click()" style="width:100%;margin-bottom:var(--sp-8)">Upload New H5 File</button>
          <p id="cr-source-status" class="cr-source-status">No source selected</p>
        </div>
      </div>
    </div>

    <!-- Center column: flexible -->
    <div class="cr-center">
      <div class="cr-decision-card cr-decision-placeholder" id="cr-decision-card">
        <div class="cr-decision-headline">Recommendation pending</div>
        <div class="cr-decision-placeholder-copy">Recommendation will appear here after analysis.</div>
        <div class="cr-decision-placeholder-copy">Technical demo only. A clinician makes the final decision.</div>
      </div>

      <div class="cr-card cr-card-rail">
        <div class="cr-card-title">Execution Pipeline</div>
        <div class="cr-pipeline" role="list" aria-label="Execution stages">
          <div class="cr-stage" id="stage-input">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Request accepted</span>
              <span class="cr-stage-caption">The analysis request was received and assigned to a Control Room job.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-xrd">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Canonical XRD created</span>
              <span class="cr-stage-caption">The H5 measurements were converted into the canonical XRD case format used by Bremen.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-workflow">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Bremen workflow resolved</span>
              <span class="cr-stage-caption">The system selected the Bremen workflow for the current model and source.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-artifact-verified">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Model artifact verified</span>
              <span class="cr-stage-caption">The selected model artifact was found and its safe metadata/integrity checks passed.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-artifact-loaded">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Model artifact loaded</span>
              <span class="cr-stage-caption">The verified model package was loaded into the runtime for analysis.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-artifact-adapted">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Model artifact adapted</span>
              <span class="cr-stage-caption">The model package was adapted to the runtime interface when required.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-model-validated">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Model validated</span>
              <span class="cr-stage-caption">The loaded model was checked against the expected schema, metadata, and readiness contract.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-source">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Input prepared</span>
              <span class="cr-stage-caption">The accepted measurements were arranged into the Bremen model input structure.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-features-produced">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Features produced</span>
              <span class="cr-stage-caption">The runtime calculated the model input features from the prepared measurements.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-features">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Feature contract validated</span>
              <span class="cr-stage-caption">Feature count, order, names, and finite values were checked before inference.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-inference">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Inference completed</span>
              <span class="cr-stage-caption">The model produced the probability score and raw prediction output.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-output-validated">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Output validated</span>
              <span class="cr-stage-caption">The model output was checked for expected fields and valid finite values.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-decision">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Decision policy applied</span>
              <span class="cr-stage-caption">The score was compared with the configured threshold to produce the public recommendation.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-report">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Report generated</span>
              <span class="cr-stage-caption">A safe demo report payload was created from the completed workflow result.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
          <div class="cr-stage" id="stage-complete">
            <span class="cr-stage-icon pending">&#9679;</span>
            <span class="cr-stage-text">
              <span class="cr-stage-label">Analysis complete</span>
              <span class="cr-stage-caption">The analysis reached terminal success and the Control Room is ready to show the result.</span>
            </span>
            <span class="cr-stage-dur"></span>
          </div>
        </div>
      </div>

    </div>

    <!-- Right column: 360px -->
    <div class="cr-right">
      <div class="cr-card" style="flex:1;display:flex;flex-direction:column;min-height:0">
        <div class="cr-card-title">Patient Reports</div>
        <div class="cr-history-list" id="cr-job-list">
          <div class="cr-empty">Loading patient reports...</div>
        </div>
      </div>

      <div class="cr-card" style="max-height:320px;display:flex;flex-direction:column;min-height:0">
        <div class="cr-card-title">Live Events <span id="cr-catalog-ts" class="hidden" style="font-weight:400;font-size:var(--fs-11);color:var(--text-secondary);text-transform:none;letter-spacing:0">Catalog: loading</span></div>
        <div class="cr-event-panel">
          <div class="cr-event-empty" id="cr-event-empty">Analysis events will appear here</div>
          <div class="cr-event-list" id="cr-event-list" role="log" aria-live="polite" aria-atomic="false"></div>
        </div>
        <div class="cr-event-actions">
          <button class="btn-small active" id="cr-filter-all" onclick="filterEvents('all')" aria-pressed="true">All</button>
          <button class="btn-small" id="cr-filter-completed" onclick="filterEvents('completed')" aria-pressed="false">Completed</button>
          <button class="btn-small" id="cr-filter-failed" onclick="filterEvents('failed')" aria-pressed="false">Failed</button>
          <button class="btn-small active" id="cr-autoscroll-btn" onclick="toggleAutoScroll()" style="margin-left:auto">Pause</button>
        </div>
      </div>
    </div>
  </div>

  <div class="cr-status-bar">
    <span><span class="cr-status-dot idle" id="cr-status-dot"></span><span id="cr-status-label">Idle</span></span>
    <span><a href="/demo/workspace" style="color:var(--accent);text-decoration:none">Workspace</a> &middot; Technical demo only</span>
  </div>

  <div class="cr-footer">
    Bremen — MRI triage decision support. Not clinically validated.
    Does not replace MRI, biopsy, radiologist, clinician, or clinical judgment.
  </div>
</div>
{_JS.replace("__BASE_URL__", base_url)}
</body>
</html>"""
