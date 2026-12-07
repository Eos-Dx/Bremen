import base64
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

# The verified Mac launcher prepends only this bounded context.
_context = globals().get("_OPS_CD_CONTEXT")
if not isinstance(_context, dict):
    raise SystemExit("Run through the verified OPS-CD-02 launcher")
ACTION = _context["action"]
PINS = _context["pins"]
PAYLOAD = _context["payload"]
MERGE = _context["merge"]
APPROVED = _context["approved"]
TUNNEL_TOKEN = _context.get("tunnel_token", "")

ROOT = Path('/opt/bremen-cd')
WEB = Path('/opt/bremen-cd-portal')
SYSTEMD = Path('/etc/systemd/system')
CONF = Path('/etc/bremen/cd')
os.environ['PATH'] = '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'
os.environ['CURL_CA_BUNDLE'] = '/etc/bremen/cd/origin-ca.pem'
os.umask(0o077)

def require(ok, message):
    if not ok:
        raise SystemExit('BLOCKED: ' + message)

def sha(data):
    return hashlib.sha256(data).hexdigest()

def secure_file(path, mode=None):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and (mode is None or stat.S_IMODE(info.st_mode) == mode), 'unexpected host file: ' + str(path))
    return path.read_bytes()

def cmd(*args, timeout=120):
    return subprocess.run(args, check=True, timeout=timeout)

def output(*args, timeout=15):
    return subprocess.run(args, check=True, capture_output=True, timeout=timeout).stdout

def state(unit):
    return output('systemctl','show',unit,'--property=ActiveState','--value').decode().strip()

require(os.geteuid() == 0, 'root required')
require(sha(secure_file(ROOT/'controller.py', 0o700)) == PINS['controller'], 'installed controller differs from reviewed baseline')
sys.path.insert(0, str(ROOT))
import controller as c

EVIDENCE = c.BASE/'ops-cd-02-acceptance.json'

def idle_host():
    cfg, st = c.load(c.CONFIG), c.load(c.STATE)
    require(not c.TXN.exists() and cfg.get('auto_enabled') is False, 'finish transaction; automatic CD must be off')
    require(state('bremen-deploy.timer') == 'inactive' and state('bremen-deploy.service') in ('inactive','failed'), 'scheduler must be inactive')
    require(c.is_managed(st['active']) and c.is_managed(st['previous']), 'two managed slots required')
    require(c.health(st['active']) and not c.status(st['active'])['draining'], 'production is not ready/open')
    c.proxy_health(cfg,st['active'])
    return cfg,st

def paths():
    return {
        ROOT/'retention.py': ('ops/deployment/retention.py', 0o700),
        ROOT/'rollback_acceptance.py': ('ops/deployment/rollback_acceptance.py', 0o700),
        SYSTEMD/'bremen-cd-retention.service': ('ops/deployment/bremen-cd-retention.service',0o644),
        SYSTEMD/'bremen-cd-retention.timer': ('ops/deployment/bremen-cd-retention.timer',0o644),
        SYSTEMD/'bremen-cd-tunnel.service': ('ops/deployment/portal/bremen-cd-tunnel.service',0o644),
        WEB/'web.py': ('ops/deployment/portal/web.py',0o644),
        SYSTEMD/'bremen-cd-portal.service.d/ops-cd-02.conf': ('ops/deployment/portal/ops-cd-02-portal.conf',0o644),
        SYSTEMD/'bremen-deploy.service.d/ops-cd-02.conf': ('ops/deployment/ops-cd-02-deploy.conf',0o644),
    }

def verify_installed():
    for target,(name,mode) in paths().items():
        require(sha(secure_file(target,mode)) == sha(base64.b64decode(PAYLOAD[name],validate=True)), 'installed file differs: ' + str(target))

@contextmanager
def locked():
    with open(c.BASE/'lock','a') as lock:
        try:
            fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit('BLOCKED: controller busy') from None
        yield lock

def verify_approval(cfg):
    require(c.approved(cfg)==APPROVED,'ECR approval changed; refresh reviewed main')

def install():
    with locked():
        cfg,st=idle_host()
        verify_approval(cfg)
        require(state('bremen-cd-portal.service')=='active','portal not active')
        # Host web.py and new files may be in exact installed form (safe rerun).
        updates=[]
        for target,(name,mode) in paths().items():
            data=base64.b64decode(PAYLOAD[name],validate=True)
            if target.suffix=='.py':
                compile(data,str(target),'exec')
            exists=target.exists() or target.is_symlink()
            previous=secure_file(target,mode) if exists else None
            if previous==data:
                continue
            allowed_old = (PINS['web'] if target == WEB/'web.py' else
                           PINS['rollback_r2'] if target == ROOT/'rollback_acceptance.py' else None)
            require(previous is None and target != WEB/'web.py' or
                    previous is not None and allowed_old is not None and sha(previous) == allowed_old,
                    'unexpected installed file: '+str(target))
            require(not target.parent.is_symlink(),'unexpected symlink parent')
            updates.append((target,data,mode,previous))
        applied=[]
        try:
            for target,data,mode,previous in updates:
                target.parent.mkdir(parents=True,exist_ok=True,mode=0o755)
                if previous is not None:
                    backup = ROOT / ('web.py.bak-ops-cd-02' if target == WEB/'web.py'
                                     else 'rollback_acceptance.py.bak-ops-cd-02-r2')
                    require(not backup.exists() and not backup.is_symlink(),'unexpected web backup')
                    c.atomic(backup,previous,0o600)
                applied.append((target,mode,previous))
                c.atomic(target,data,mode)
                if shutil.which('restorecon'):
                    cmd('restorecon',str(target),timeout=10)
            cmd('systemctl','daemon-reload')
            cmd('systemctl','restart','bremen-cd-portal.service')
            # Only the loopback service is accessible; no public listener is added.
            for _ in range(20):
                test=subprocess.run(['curl','-q','--noproxy','*','-fsS','--max-time','2','http://127.0.0.1:8765/ops/cd/'],capture_output=True,check=False)
                if test.returncode==0:
                    break
                time.sleep(1)
            else:
                raise RuntimeError('portal did not start')
            code=output('curl','-q','--noproxy','*','-sS','--max-time','5','-H','Host: cd.matur.co.uk','-o','/dev/null','-w','%{http_code}','http://127.0.0.1:8765/ops/cd/api/status')
            require(code==b'401','portal auth check failed')
            verify_installed()
        except BaseException:
            for target,mode,previous in reversed(applied):
                if previous is None:
                    target.unlink(missing_ok=True)
                else:
                    c.atomic(target,previous,mode)
                    if shutil.which('restorecon'):
                        cmd('restorecon',str(target),timeout=10)
            cmd('systemctl','daemon-reload')
            cmd('systemctl','restart','bremen-cd-portal.service')
            raise
        c.proxy_health(cfg,st['active'])
        print('HOST PATCH PASS; production and deployment timer unchanged',flush=True)
    # The test and retention commands each acquire the actual controller lock.
    acceptance_image=st['active']['image_id']
    # Verified test exits nonzero on any failed assertion; inherit stdout/stderr
    # instead of hiding the reason behind CalledProcessError.
    cmd('/usr/bin/python3','-I','-u',str(ROOT/'rollback_acceptance.py'),timeout=480)
    plan=output('/usr/bin/python3','-I',str(ROOT/'retention.py'),timeout=240)
    print(plan.decode(),flush=True)
    require(b'RETENTION PLAN PASS' in plan,'retention plan did not complete')
    with locked():
        cfg,st=idle_host()
        verify_approval(cfg)
        require(st['active']['image_id']==acceptance_image,'active changed during acceptance')
        c.save(EVIDENCE,{'merge':MERGE,'active_image_id':st['active']['image_id'],'rollback_passed':True,'retention_plan_passed':True,'epoch':int(time.time())})
    print('HOST ACCEPTANCE AND RETENTION PLAN PASS; automation remains disabled',flush=True)

def tunnel():
    with locked():
        idle_host()
        verify_installed()
        require(Path('/usr/bin/cloudflared').is_file(),'install official cloudflared RPM first (see runbook)')
        # User explicitly confirmed entire-host Access and JWT enforcement in dashboard.
        secret=base64.b64decode(TUNNEL_TOKEN,validate=True)
        require(32 <= len(secret) <= 8192 and re.fullmatch(rb'[A-Za-z0-9_+/=-]+',secret),'invalid tunnel token format')
        target=CONF/'cloudflare-tunnel-token'
        require(not target.is_symlink(),'unexpected credential symlink')
        if target.exists():
            secure_file(target,0o600)
        c.atomic(target,secret+b'\n',0o600)
        if shutil.which('restorecon'):
            cmd('restorecon',str(target),timeout=10)
        cmd('systemctl','enable','--now','bremen-cd-tunnel.service')
        cmd('systemctl','restart','bremen-cd-tunnel.service')
        print('CONNECTOR STARTED; verify unauthorized denial and authorized browser access before activation',flush=True)

def endpoint_check():
    require(state('bremen-cd-tunnel.service')=='active','Cloudflare connector is not active')
    listen=output('ss','-H','-lnt','sport = :8765').decode().splitlines()
    require(bool(listen) and all('127.0.0.1:8765' in l and '0.0.0.0:8765' not in l and '[::]:8765' not in l for l in listen),'portal listener not private')
    # Never print effective Nginx config; no public proxy to portal may exist.
    nginx=output('nginx','-T').decode()
    require(not re.search(r'proxy_pass\s+[^;]*:8765\b',nginx),'unexpected public Nginx portal route')
    response=output('curl','-q','--noproxy','*','-sS','--max-time','15','-o','/dev/null','-w','%{http_code} %{redirect_url}','https://cd.matur.co.uk/ops/cd/').decode()
    code,_,location=response.partition(' ')
    dest=urlparse(location)
    access_redirect=dest.scheme=='https' and (bool(dest.hostname) and dest.hostname.endswith('.cloudflareaccess.com') or dest.hostname=='cd.matur.co.uk' and dest.path.startswith('/cdn-cgi/access/'))
    require(code in ('401','403') or (code in ('301','302','303','307','308') and access_redirect),'unauthenticated public endpoint did not deny or redirect to Access')

def activate():
    with locked():
        cfg,st=idle_host()
        verify_installed()
        verify_approval(cfg)
        require(EVIDENCE.is_file(),'run host acceptance first')
        proof=json.loads(secure_file(EVIDENCE,0o600))
        require(proof.get('merge')==MERGE and proof.get('active_image_id')==st['active']['image_id'] and proof.get('rollback_passed') is True and proof.get('retention_plan_passed') is True,'acceptance evidence does not match active host')
        endpoint_check()
        require(all(cfg.get(k) is True for k in ('resource_budget_confirmed','exclusive_cache_access_confirmed','accept_ephemeral_history_loss')),'existing acceptance policies not confirmed')
        c.resource_gate(cfg)
    result=output('/usr/bin/python3','-I',str(ROOT/'retention.py'),'--apply',timeout=600)
    print(result.decode(),flush=True)
    require(b'RETENTION PASS' in result,'retention did not complete')
    with locked():
        cfg,st=idle_host()
        verify_approval(cfg)
        require(proof['active_image_id']==st['active']['image_id'],'active changed during retention')
        endpoint_check()
        c.resource_gate(cfg)
        old=cfg.copy()
        cfg.update(managed_acceptance_confirmed=True,auto_enabled=True)
        c.save(c.CONFIG,cfg)
        try:
            cmd('systemctl','enable','--now','bremen-cd-retention.timer','bremen-deploy.timer')
            require(state('bremen-cd-retention.timer')=='active' and state('bremen-deploy.timer')=='active','timer activation failed')
        except BaseException:
            subprocess.run(['systemctl','disable','--now','bremen-cd-retention.timer','bremen-deploy.timer'],check=False,timeout=30)
            c.save(c.CONFIG,old)
            raise
        print('AUTOMATIC CD AND RETENTION ENABLED',flush=True)
    cmd('systemctl','list-timers','bremen-deploy.timer','bremen-cd-retention.timer','--no-pager')

if ACTION=='install':
    install()
elif ACTION=='tunnel':
    tunnel()
elif ACTION=='activate':
    activate()
else:
    raise SystemExit('Unknown action')
