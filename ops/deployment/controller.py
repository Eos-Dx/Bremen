#!/usr/bin/env python3
"""Fail-closed, single-host Blue/Green controller. Run as root on Lightsail."""
import argparse
import base64
import fcntl
import json
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

import notify
import portal_history

BASE = Path('/var/lib/bremen-cd')
CONFIG = Path('/etc/bremen/cd/config.json')
STATE = BASE / 'state.json'
TXN = BASE / 'transaction.json'
HERE = Path(__file__).resolve().parent
DIGEST = re.compile(r'sha256:[0-9a-f]{64}\Z')
ROUTE = re.compile(rb'(?m)^([ \t]*)proxy_pass\s+http://127\.0\.0\.1:(8080|8081);[ \t]*$')
CONTROL = '/run/bremen-cd-control'
ANALYTICS = '/var/lib/bremen-observability'
HTTP = build_opener(ProxyHandler({}))
MEMORY_BLOCK = 'insufficient memory for bounded candidate'
MEMINFO = Path('/proc/meminfo')
MEMINFO_KEYS = ('MemAvailable', 'SReclaimable', 'Cached')
DROP_CACHES = Path('/proc/sys/vm/drop_caches')
RECOVERY_KEEP = 32
# Host runtime configuration. Only the allowlisted keys below are ever read from
# it; every other line (including secrets) is skipped without being inspected.
RUNTIME_ENV = Path('/etc/bremen/bremen.env')
RESEARCH_KEYS = ('BREMEN_RESEARCH_CATALOG_URI', 'BREMEN_RESEARCH_USERS')
# Isolated XRD engineering-fixture serving tier (synthetic fixtures only). Production promotion keys are
# deliberately not allowlisted here: they are added only with the separately approved production activation.
ENGINEERING_KEYS = ('BREMEN_XRD_ENGINEERING_CATALOG_URI', 'BREMEN_XRD_ENGINEERING_USERS',
                    'BREMEN_XRD_ENGINEERING_PROMOTION_TRUST')
RUNTIME_KEYS = RESEARCH_KEYS + ENGINEERING_KEYS
ENGINEERING_NAMESPACE = 'xrd-production-promotion-engineering'
_TRUST_LINE = re.compile(r'[A-Za-z0-9][A-Za-z0-9@._+-]{0,127} namespaces="([a-z0-9-]+)" ssh-ed25519 [A-Za-z0-9+/]{68}\Z')
_S3_PREFIX = re.compile(r's3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/([A-Za-z0-9._/-]+/)\Z')
_USERS = re.compile(r'[A-Za-z0-9._@-]+(,[A-Za-z0-9._@-]+)*\Z')


class Blocked(RuntimeError):
    pass


def require(condition, message):
    if not condition:
        raise Blocked(message)


def atomic(path, data, mode=0o600, uid=0, gid=0):
    """Durable replacement; never follow an output symlink."""
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix='.' + path.name + '-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            os.fchmod(f.fileno(), mode)
            if os.geteuid() == 0:
                os.fchown(f.fileno(), uid, gid)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
        sync_dir(path.parent)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def sync_dir(path):
    fd = os.open(path, os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save(path, value):
    atomic(path, (json.dumps(value, indent=2, sort_keys=True) + '\n').encode())


def load(path):
    return json.loads(path.read_text())


def clear(path):
    path.unlink(missing_ok=True)
    sync_dir(path.parent)


def run(args, stage, *, data=None, timeout=120, allow=False):
    """Never echo argv or command stderr (which can contain credentials)."""
    try:
        p = subprocess.run(args, input=data, capture_output=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        raise Blocked(stage + ': unavailable or timed out') from None
    if p.returncode and not allow:
        raise Blocked(stage + ': exit ' + str(p.returncode))
    return p


def docker(*args, stage='docker', timeout=120, data=None, allow=False):
    return run(['docker', *args], stage, timeout=timeout, data=data, allow=allow)


def inspect(name, image=False):
    p = docker('image' if image else 'container', 'inspect', name, stage='inspect')
    return json.loads(p.stdout)[0]


def find_route(config, port):
    output = run(['nginx', '-T'], 'nginx effective config').stdout.decode()
    matches = []
    for name in re.findall(r'^# configuration file (.+):$', output, re.MULTILINE):
        path = Path(name).resolve(strict=True)
        if str(path).startswith('/etc/nginx/') and ROUTE.search(path.read_bytes()):
            matches.append(path)
    require(len(set(matches)) == 1, 'exactly one active Nginx loopback proxy file required')
    path = matches[0]
    if config != 'AUTO':
        require(Path(config).resolve(strict=True) == path, 'configured route not active')
    route_for(path.read_bytes(), port)
    return path


def route_for(data, port, replacement=None, maintenance=False):
    hits = list(ROUTE.finditer(data))
    require(len(hits) == 1 and int(hits[0][2]) == port, 'Nginx route does not match state')
    m = hits[0]
    if replacement is None and not maintenance:
        return data
    indent = m[1]
    line = indent + b'proxy_pass http://127.0.0.1:' + str(replacement or port).encode() + b';'
    if maintenance:
        line = indent + b'return 503; # bremen-cd-legacy-maintenance\n' + line
    return data[:m.start()] + line + data[m.end():]


def nginx_apply(tx, data):
    path = Path(tx['nginx'])
    current = path.read_bytes()
    allowed = [original(tx), route_for(original(tx), tx['old']['port'], tx['new']['port']),
               route_for(original(tx), tx['old']['port'], maintenance=True)]
    require(current in allowed, 'Nginx changed externally; refusing overwrite')
    s = path.stat()
    atomic(path, data, stat.S_IMODE(s.st_mode), s.st_uid, s.st_gid)
    # Preserve SELinux context from policy if present (AL2023).
    if shutil.which('restorecon'):
        run(['restorecon', str(path)], 'restorecon')
    run(['nginx', '-t'], 'nginx config test')
    run(['systemctl', 'reload', 'nginx'], 'nginx reload')


def original(tx):
    return base64.b64decode(tx['original'])


def control(name):
    require(re.fullmatch(r'[a-zA-Z0-9_.-]+', name), 'invalid container name')
    return BASE / 'controls' / name


def mark(name, drain):
    folder = control(name)
    require(folder.is_dir(), 'missing control directory')
    if drain:
        atomic(folder / 'drain', b'1\n', 0o644)
    else:
        clear(folder / 'drain')


def local_json(port, path, token=None, timeout=8):
    headers = {'X-Bremen-CD-Token': token} if token else {}
    req = Request(f'http://127.0.0.1:{port}{path}', headers=headers)
    with HTTP.open(req, timeout=timeout) as response:
        return json.load(response)


def status(slot):
    token = (control(slot['name']) / 'token').read_text().strip()
    v = local_json(slot['port'], '/__bremen_cd/status', token)
    require(v.get('protocol') == 2 and v.get('pid') == 1 and type(v.get('pending')) is int and
            type(v.get('inflight')) is int and v['pending'] >= 0 and v['inflight'] >= 0 and type(v.get('draining')) is bool,
            'invalid deployment control protocol')
    return v


def is_managed(slot):
    require(type(slot.get('managed')) is bool, 'slot management identity missing')
    return slot['managed']


def wait_until(check, seconds, label):
    deadline = time.monotonic() + seconds
    while True:
        try:
            if check():
                return
        except (OSError, ValueError, Blocked):
            pass
        if time.monotonic() >= deadline:
            raise Blocked(label + ' timeout')
        time.sleep(2)


def health(slot):
    h = local_json(slot['port'], '/health')
    return h.get('status') == 'ok' and h.get('model_ready') is True


def catalog(port):
    v = local_json(port, '/demo/api/models')
    require(v.get('status') == 'available' and not v.get('unavailable_count') and
            not v.get('rejected_count'), 'catalog unavailable or incomplete')
    models = {m['model_id'] for m in v['models'] if m.get('availability') == 'available'}
    require(models and len(models) == v.get('available_count'), 'invalid available catalog')
    return models


def ledger_required(cfg, v):
    return not cfg['enable_analytics'] or v['analytics_ready'] is True


def resource_gate(cfg):
    require(cfg.get('resource_budget_confirmed') is True, 'reviewed memory budget required')
    require(cfg.get('exclusive_cache_access_confirmed') is True, 'exclusive cache writer policy required')
    cap = cfg.get('candidate_memory_mib')
    reserve = cfg.get('host_reserve_mib')
    cpus = cfg.get('candidate_cpus')
    require(type(cap) is int and cap >= 512 and type(reserve) is int and reserve >= 768,
            'explicit candidate memory and host reserve required')
    require(type(cpus) in (int, float) and 0 < cpus <= 2, 'explicit candidate CPU budget required')
    mem = MEMINFO.read_text()
    avail = int(re.search(r'^MemAvailable:\s+(\d+)', mem, re.MULTILINE)[1]) // 1024
    require(avail >= max(cfg['min_available_mib'], cap + reserve), MEMORY_BLOCK)
    require(shutil.disk_usage('/').free >= cfg['min_disk_gib'] * 1024**3, 'insufficient free disk')


def recovery_config(cfg):
    """``memory_recovery`` is opt-in. Absent or ``enabled: false`` keeps the preflight exactly as before."""
    rc = cfg.get('memory_recovery')
    if rc is None:
        return None
    require(type(rc) is dict and set(rc) <= {'enabled', 'drop_caches'} and type(rc.get('enabled')) is bool,
            'invalid memory_recovery configuration')
    level = rc.get('drop_caches', 1)
    require(type(level) is int and level in (1, 2, 3), 'invalid memory_recovery configuration')
    return {'drop_caches': level} if rc['enabled'] else None


def meminfo_mib():
    text = MEMINFO.read_text()
    out = {}
    for key in MEMINFO_KEYS:
        match = re.search(rf'^{key}:\s+(\d+) kB$', text, re.MULTILINE)
        require(match is not None, 'meminfo incomplete')
        out[key] = int(match[1]) // 1024
    return out


def _mem_detail(prefix, values):
    return prefix + ' ' + ' '.join(f'{k}={values[k]}MiB' for k in MEMINFO_KEYS)


def preflight_resources(cfg, st, old, digest):
    """The existing resource gate. Only when its memory check refuses, and only if configured, the controller
    asks the kernel once per candidate digest to drop clean, reclaimable caches (sync, then drop_caches), then
    re-runs the same gate with the same thresholds. It never touches containers, images or the release cache
    on disk; a refusal after recovery stays DEPLOYMENT_BLOCKED."""
    try:
        resource_gate(cfg)
        return
    except Blocked as exc:
        if str(exc) != MEMORY_BLOCK:
            raise
        rc = recovery_config(cfg)
        attempts = st.get('memory_recovery') or {}
        if rc is None or digest in attempts or not is_managed(old):
            raise
    v = status(old)
    if v['pending'] or v['inflight']:
        log('MEMORY_RECOVERY_SKIPPED', digest, 'inference jobs queued or running')
        raise Blocked(MEMORY_BLOCK)
    before = meminfo_mib()
    attempts[digest] = {'epoch': int(time.time()), 'level': rc['drop_caches'], 'before_mib': before,
                        'result': 'STARTED'}
    for stale in list(attempts)[:-RECOVERY_KEEP]:
        attempts.pop(stale)
    st['memory_recovery'] = attempts
    save(STATE, st)  # recorded before acting: a crash or retry can never repeat it for this digest
    log('MEMORY_RECOVERY_START', digest, _mem_detail('before', before))
    started = time.monotonic()
    try:
        run(['sync'], 'filesystem sync', timeout=120)
        DROP_CACHES.write_text(f"{rc['drop_caches']}\n")
    except OSError:
        raise Blocked('memory recovery: unavailable') from None
    finally:
        elapsed_ms = round((time.monotonic() - started) * 1000)
    after = meminfo_mib()
    attempts[digest].update(after_mib=after, duration_ms=elapsed_ms)
    try:
        resource_gate(cfg)
    except Blocked as exc:
        attempts[digest]['result'] = 'INSUFFICIENT' if str(exc) == MEMORY_BLOCK else 'BLOCKED'
        save(STATE, st)
        log('MEMORY_RECOVERY_INSUFFICIENT', digest, _mem_detail(f'after {elapsed_ms}ms', after))
        raise
    attempts[digest]['result'] = 'RECOVERED'
    save(STATE, st)
    log('MEMORY_RECOVERY_OK', digest, _mem_detail(f'after {elapsed_ms}ms', after))


def idle(slot):
    v = status(slot)
    return v['draining'] and v['pending'] == 0 and v['inflight'] == 0


def verify_budget(name, cfg):
    h = inspect(name)['HostConfig']
    cap = cfg['candidate_memory_mib'] * 1024**2
    require(h['Memory'] == cap and h['MemorySwap'] == cap and
            h['NanoCpus'] == int(cfg['candidate_cpus'] * 10**9), 'candidate cgroup budget mismatch')
    # Lightsail AL2023 is cgroup v2. Verify actual kernel enforcement, not only Docker metadata.
    for key, expected in [('memory.max', cap), ('memory.swap.max', 0)]:
        actual = docker('exec', name, 'cat', '/sys/fs/cgroup/' + key, stage='kernel memory limit').stdout.strip()
        require(actual == str(expected).encode(), 'candidate kernel memory limit mismatch')
    quota = docker('exec', name, 'cat', '/sys/fs/cgroup/cpu.max', stage='kernel CPU limit').stdout.split()
    require(len(quota) == 2 and all(n.isdigit() for n in quota) and int(quota[1]) > 0
            and abs(int(quota[0]) / int(quota[1]) - cfg['candidate_cpus']) < 0.00001,
            'candidate kernel CPU limit mismatch')


def aws(cfg, *args):
    return run([
        'env', '-i',
        'PATH=/usr/local/bin:/usr/bin:/bin',
        'HOME=/root',
        'AWS_SHARED_CREDENTIALS_FILE=/etc/bremen/aws/credentials',
        'AWS_CONFIG_FILE=/dev/null',
        'AWS_EC2_METADATA_DISABLED=true',
        'aws', *args,
        '--region', cfg['region'],
        '--no-cli-pager',
    ], 'AWS CLI', timeout=90).stdout


def approved(cfg):
    registry_id = cfg['registry'].split('.', 1)[0]
    require(re.fullmatch(r'[0-9]{12}', registry_id), 'invalid ECR registry')
    result = aws(
        cfg, 'ecr', 'describe-images',
        '--registry-id', registry_id,
        '--repository-name', cfg['repository'],
        '--image-ids', 'imageTag=cd-approved',
        '--query', 'imageDetails[0].imageDigest',
        '--output', 'text',
    )
    digest = result.decode().strip()
    require(DIGEST.fullmatch(digest), 'no CI-approved digest')
    return digest


def pull(cfg, digest):
    password = aws(cfg, 'ecr', 'get-login-password')
    docker('login', '--username', 'AWS', '--password-stdin', cfg['registry'],
           stage='ECR login', data=password)
    ref = cfg['registry'] + '/' + cfg['repository'] + '@' + digest
    docker('pull', ref, stage='immutable image pull', timeout=900)
    return ref


def envmap(items):
    return dict(s.split('=', 1) for s in (items or []))


def nofile_args(limits):
    if not limits:
        return []
    require(len(limits) == 1, 'unsupported custom ulimits')
    limit = limits[0]
    soft = limit.get('Soft')
    hard = limit.get('Hard')
    require(
        limit.get('Name') == 'nofile'
        and type(soft) is int
        and type(hard) is int
        and 0 < soft <= hard,
        'unsupported custom ulimit',
    )
    return ['--ulimit', f'nofile={soft}:{hard}']


def research_config(path=None):
    """Allowlisted research settings from the host runtime env file.

    Returns ``{key: value}`` for allowlisted keys present in the file ('' means
    remove).  A missing file yields ``{}`` (previous behaviour).  Error messages
    name keys only, never values.
    """
    path = Path(RUNTIME_ENV if path is None else path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return {}
    require(stat.S_ISREG(st.st_mode), 'runtime env file must be a regular file')
    require(st.st_uid == os.geteuid() and not st.st_mode & 0o022, 'runtime env file owner/permissions require review')
    found = {}
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key = line.split('=', 1)[0].strip()
        if key not in RUNTIME_KEYS:
            continue  # never inspect other settings
        require(key not in found, f'{key} set more than once in runtime env file')
        found[key] = line.split('=', 1)[1].strip()
    return found


def apply_research_config(overrides, config):
    """File wins for allowlisted keys; '' removes; absent keys keep current values."""
    merged = dict(overrides)
    for key, value in config.items():
        require(key in RUNTIME_KEYS, 'non-allowlisted runtime override')
        if value == '':
            merged.pop(key, None)
        else:
            merged[key] = value
    uri = merged.get('BREMEN_RESEARCH_CATALOG_URI')
    if uri is not None:
        m = _S3_PREFIX.match(uri)
        require(m is not None, 'BREMEN_RESEARCH_CATALOG_URI invalid')
        prod = _S3_PREFIX.match(merged.get('BREMEN_MODEL_CATALOG_URI', '') or '')
        if prod and prod.group(1) == m.group(1):
            a, b = prod.group(2), m.group(2)
            require(not (a.startswith(b) or b.startswith(a)), 'BREMEN_RESEARCH_CATALOG_URI overlaps production catalog')
    users = merged.get('BREMEN_RESEARCH_USERS')
    if users is not None:
        require(_USERS.match(users.replace(' ', '')) is not None, 'BREMEN_RESEARCH_USERS invalid')
    _check_engineering(merged)
    return merged


def _check_engineering(merged):
    """Engineering tier: dedicated prefix, no overlap with any other catalog, trust limited to its namespace."""
    uri = merged.get('BREMEN_XRD_ENGINEERING_CATALOG_URI')
    if uri is None:
        return
    m = _S3_PREFIX.match(uri)
    require(m is not None, 'BREMEN_XRD_ENGINEERING_CATALOG_URI invalid')
    for other in ('BREMEN_MODEL_CATALOG_URI', 'BREMEN_RESEARCH_CATALOG_URI', 'BREMEN_XRD_PRODUCTION_CATALOG_URI'):
        o = _S3_PREFIX.match(merged.get(other, '') or '')
        if o and o.group(1) == m.group(1):
            a, b = o.group(2), m.group(2)
            require(not (a.startswith(b) or b.startswith(a)), f'BREMEN_XRD_ENGINEERING_CATALOG_URI overlaps {other}')
    users = merged.get('BREMEN_XRD_ENGINEERING_USERS')
    require(users is not None and _USERS.match(users.replace(' ', '')) is not None, 'BREMEN_XRD_ENGINEERING_USERS invalid')
    trust = merged.get('BREMEN_XRD_ENGINEERING_PROMOTION_TRUST') or ''
    lines = [x.strip() for x in trust.split(';') if x.strip()]
    require(0 < len(lines) <= 8, 'BREMEN_XRD_ENGINEERING_PROMOTION_TRUST required')
    for line in lines:
        t = _TRUST_LINE.match(line)
        require(t is not None and t.group(1) == ENGINEERING_NAMESPACE, 'BREMEN_XRD_ENGINEERING_PROMOTION_TRUST invalid')


def clone_args(old, old_image, new_image, cfg, slot, uid, gid):
    """Preserve audited runtime options; fail closed on nonstandard host features."""
    h, c = old['HostConfig'], old['Config']
    require(h.get('NetworkMode') in ('bridge', 'default'), 'unsupported Docker network mode')
    require(not h.get('Privileged') and not h.get('AutoRemove') and not h.get('VolumesFrom'), 'unsupported Docker privileges')
    require(not any(h.get(k) for k in ('Devices', 'DeviceRequests', 'CapAdd', 'CapDrop', 'SecurityOpt', 'ExtraHosts', 'Links', 'Tmpfs', 'Dns', 'DnsOptions', 'DnsSearch', 'Sysctls', 'StorageOpt', 'CpuRealtimeRuntime', 'CpuRealtimePeriod', 'CpusetCpus', 'CpusetMems', 'OomKillDisable', 'CgroupParent', 'PidMode', 'UsernsMode', 'IpcMode') if k != 'IpcMode'), 'unsupported custom Docker settings')
    require(h.get('IpcMode') in ('', 'private', None), 'unsupported IPC mode')
    require(h.get('CgroupnsMode') in ('', 'private', None), 'unsupported cgroup namespace')
    require(not h.get('ReadonlyRootfs') and not h.get('PublishAllPorts') and not h.get('Init'), 'unsupported runtime options')
    require(set(h.get('PortBindings', {})) == {'8080/tcp'}, 'unexpected exposed port mapping')
    bindings = h['PortBindings']['8080/tcp']
    require(len(bindings) == 1 and bindings[0]['HostIp'] == '127.0.0.1', 'non-loopback runtime exposure')
    require(c.get('Entrypoint') == old_image['Config'].get('Entrypoint') and c.get('Cmd') == old_image['Config'].get('Cmd'), 'custom command requires manual review')
    require(c.get('User') == old_image['Config'].get('User') == new_image['Config'].get('User') == 'bremen', 'unexpected container user')
    require(c.get('WorkingDir') == old_image['Config'].get('WorkingDir') == new_image['Config'].get('WorkingDir'), 'workdir requires manual review')
    require(c.get('Entrypoint') == new_image['Config'].get('Entrypoint') and c.get('Cmd') == new_image['Config'].get('Cmd'), 'new command requires manual review')
    require(c.get('Healthcheck') == old_image['Config'].get('Healthcheck'), 'custom healthcheck requires manual review')
    require(h.get('RestartPolicy', {}).get('Name') in ('unless-stopped', 'always', 'no', ''), 'unsupported restart policy')
    old_env = envmap(old_image['Config'].get('Env'))
    overrides = {k: v for k, v in envmap(c.get('Env')).items() if old_env.get(k) != v}
    require(not any('\n' in v or '\r' in v for v in overrides.values()), 'multiline environment requires manual review')
    require(overrides.get('BREMEN_MODEL_CATALOG_URI'), 'catalog URI not configured')
    require(overrides.get('WEB_CONCURRENCY', '1') == '1' and overrides.get('UVICORN_WORKERS', '1') == '1', 'deployment gate requires a single ASGI worker')
    overrides = apply_research_config(overrides, research_config())
    overrides.update({'WEB_CONCURRENCY': '1', 'UVICORN_WORKERS': '1', 'BREMEN_CD_REQUIRE_PID1': 'true', 'BREMEN_CD_CONTROL_DIR': CONTROL,
                      'BREMEN_ANALYTICS_ENABLED': str(cfg['enable_analytics']).lower(),
                      'BREMEN_ANALYTICS_DB_PATH': ANALYTICS + '/analytics.sqlite3',
                      'BREMEN_ANALYTICS_ENVIRONMENT': 'production',
                      'BREMEN_ANALYTICS_ACTIVITY_KIND': 'unknown',
                      'BREMEN_ANALYTICS_LOCAL_OWNERSHIP_CONFIRMED': str(cfg['local_ownership_confirmed']).lower()})
    args = ['run', '-d', '--name', slot['name'], '--restart', 'no', '--network', 'bridge',
            '-p', f"127.0.0.1:{slot['port']}:8080", '--label', 'bremen.cd.managed=true']
    for k, v in (c.get('Labels') or {}).items():
        if k != 'bremen.cd.managed' and (old_image['Config'].get('Labels') or {}).get(k) != v:
            args += ['--label', f'{k}={v}']
    args += nofile_args(h.get('Ulimits'))
    for group in h.get('GroupAdd') or []:
        args += ['--group-add', str(group)]
    if c.get('StopSignal') and c.get('StopSignal') != old_image['Config'].get('StopSignal'):
        args += ['--stop-signal', c['StopSignal']]
    if c.get('StopTimeout') is not None:
        args += ['--stop-timeout', str(c['StopTimeout'])]
    cap = cfg['candidate_memory_mib'] * 1024**2
    require(not h.get('Memory') or cap <= h['Memory'], 'candidate budget exceeds existing memory limit')
    require(not h.get('NanoCpus') or cfg['candidate_cpus'] * 10**9 <= h['NanoCpus'], 'candidate CPU budget exceeds existing limit')
    require(not h.get('CpuQuota') or h['CpuQuota'] < 0, 'custom CPU quota requires review')
    require(not h.get('MemoryReservation') or h['MemoryReservation'] <= cap, 'memory reservation exceeds budget')
    args += ['--memory', str(cap), '--memory-swap', str(cap), '--cpus', str(cfg['candidate_cpus'])]
    for key, flag in [('MemoryReservation', '--memory-reservation'), ('CpuShares', '--cpu-shares'), ('PidsLimit', '--pids-limit'), ('ShmSize', '--shm-size')]:
        if h.get(key):
            args += [flag, str(h[key])]
    log = h.get('LogConfig') or {}
    if log.get('Type'):
        args += ['--log-driver', log['Type']]
        for k, v in (log.get('Config') or {}).items():
            args += ['--log-opt', f'{k}={v}']
    existing_mounts = {m['Destination']: m for m in old.get('Mounts', [])}
    require(set(existing_mounts) <= {'/run/secrets/aws/credentials', '/var/lib/bremen/model-staging', '/var/lib/bremen/release-cache', ANALYTICS, CONTROL}, 'unexpected mounts require manual review')
    require({'/run/secrets/aws/credentials', '/var/lib/bremen/model-staging', '/var/lib/bremen/release-cache'} <= set(existing_mounts), 'required persistent mounts missing')
    for target, m in existing_mounts.items():
        if target in (CONTROL, ANALYTICS):
            continue
        require(m['Type'] == 'bind' and Path(m['Source']).exists(), 'unsupported or missing bind source')
        require(',' not in m['Source'] and m.get('Propagation') in ('rprivate', '', None), 'unsupported bind syntax')
        if target == '/run/secrets/aws/credentials':
            require(not m['RW'], 'AWS credentials must be read-only')
        args += ['--mount', f"type=bind,src={m['Source']},dst={target}" + ('' if m['RW'] else ',readonly')]
    # Staging and shared cache are deliberately preserved; discovery uses unique temp dirs.
    directory = control(slot['name'])
    directory.mkdir(mode=0o750, parents=True, exist_ok=False)
    os.chown(directory, 0, gid)
    os.chmod(directory, 0o750)
    atomic(directory / 'token', secrets.token_hex(32).encode() + b'\n', 0o440, 0, gid)
    mark(slot['name'], True)
    args += ['--mount', f'type=bind,src={directory},dst={CONTROL},readonly']
    analytics = Path(cfg['analytics_dir'])
    if not analytics.exists():
        analytics.mkdir(mode=0o700, parents=True)
        os.chown(analytics, uid, gid)
    require(analytics.is_dir() and not analytics.is_symlink() and analytics.stat().st_uid == uid and not analytics.stat().st_mode & 0o007, 'analytics directory owner/permissions require review')
    if cfg['local_ownership_confirmed']:
        fs = run(['findmnt', '-n', '-o', 'FSTYPE', '-T', str(analytics)], 'analytics filesystem').stdout.decode().strip()
        require(fs in ('xfs', 'ext4'), 'ownership recovery requires reviewed local filesystem')
    args += ['--mount', f'type=bind,src={analytics},dst={ANALYTICS}']
    return args, overrides


def log(event, digest='', detail=''):
    print(json.dumps({'component': 'bremen-cd', 'event': event, 'digest': digest,
                      'detail': detail, 'time': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}), flush=True)
    try:
        portal_history.record(BASE, event, digest, detail)
    except Exception:  # noqa: BLE001 -- observability must never change deployment outcome
        print('Bremen CD event ledger unavailable', file=sys.stderr, flush=True)


def announce(cfg, event, digest, detail):
    log(event, digest, detail)
    if not notify.send(cfg['webhook_file'], event, digest, detail):
        log('TEAMS_NOTIFICATION_FAILED', digest, event)


def prepare(cfg, st, expected_digest=None):
    """Plan only. No candidate or shared-cache operations before quiescence."""
    require(not TXN.exists(), 'unresolved transaction; use status / abort / finalize')
    require(cfg['accept_ephemeral_history_loss'] is True, 'explicit ephemeral history acceptance required')
    require(not cfg['local_ownership_confirmed'] or cfg['enable_analytics'], 'ownership requires enabled analytics')
    digest = approved(cfg)
    if expected_digest is not None:
        require(digest == expected_digest, 'approved digest differs from operator selection')
    if st['active'].get('digest') == digest or digest in st.get('blocked', []):
        log('UNCHANGED_OR_QUARANTINED', digest)
        return None
    log('APPROVAL_RESOLVED', digest)
    log('PREFLIGHT_START', digest)
    old = st['active']
    require(health(old), 'active health not ready')
    require(inspect(old['name'])['Image'] == old['image_id'], 'active identity changed')
    if is_managed(old):
        require(not status(old)['draining'], 'active already draining')
        proxy_health(cfg, old)
    old_models = catalog(old['port'])
    require(set(cfg['required_models']) <= old_models, 'active missing required models')
    preflight_resources(cfg, st, old, digest)
    port = 8080 if old['port'] == 8081 else 8081
    require(not run(['ss', '-H', '-lnt', f'sport = :{port}'], 'port check').stdout.strip(), 'candidate port occupied')
    route = find_route(cfg['nginx_config'], old['port'])
    name = f"bremen-cd-{port}-{digest[7:19]}-{secrets.token_hex(3)}"
    new = {'name': name, 'port': port, 'digest': digest, 'image_id': None, 'managed': True}
    tx = {'phase': 'prepared', 'old': old, 'new': new, 'nginx': str(route),
          'original': base64.b64encode(route.read_bytes()).decode(), 'models': sorted(old_models)}
    save(TXN, tx)
    log('PREFLIGHT_OK', digest)
    log('PREPARED', digest, 'plan only; candidate starts after old quiescence')
    return tx


def qualify(cfg, tx):
    """Old admission closed and idle (legacy: explicit supervised quiescence)."""
    old, new = tx['old'], tx['new']
    name, digest = new['name'], new['digest']
    resource_gate(cfg)
    require(approved(cfg) == digest, 'approval changed before pull')
    log('PULL_START', digest)
    ref = pull(cfg, digest)
    log('PULL_OK', digest)
    image = inspect(ref, image=True)
    old_inspect = inspect(old['name'])
    require(old_inspect['Image'] == old['image_id'] and old_inspect['State']['Running'], 'active identity changed')
    require(old_inspect['Image'] != image['Id'], 'already running approved image')
    require(not is_managed(old) or idle(old), 'old no longer drained')
    resource_gate(cfg)
    log('RESOURCE_OK', digest)
    new['image_id'] = image['Id']
    tx['phase'] = 'qualifying'
    save(TXN, tx)
    uid = int(docker('exec', old['name'], 'id', '-u').stdout.strip())
    gid = int(docker('exec', old['name'], 'id', '-g').stdout.strip())
    args, overrides = clone_args(old_inspect, inspect(old_inspect['Image'], image=True), image, cfg, new, uid, gid)
    log('RUNTIME_CONFIG', digest, 'research=' + (','.join(k for k in RESEARCH_KEYS if k in overrides) or 'none')
        + ' engineering=' + (','.join(k for k in ENGINEERING_KEYS if k in overrides) or 'none'))
    log('CANDIDATE_START', digest)
    fd, env = tempfile.mkstemp(prefix='bremen-cd-env-', dir='/run')
    try:
        with os.fdopen(fd, 'w') as file:
            for k, v in overrides.items():
                file.write(f'{k}={v}\n')
        docker(*args, '--env-file', env, ref, stage='candidate create', timeout=180)
    finally:
        os.unlink(env)
    wait_until(lambda: health(new) and status(new)['draining'] and ledger_required(cfg, status(new)), cfg['startup_seconds'], 'candidate readiness')
    require(inspect(name)['Image'] == image['Id'], 'candidate image mismatch')
    require(status(new)['pending'] == status(new)['inflight'] == 0, 'candidate not idle')
    candidate_status = status(new)
    require(set(tx['models']) <= set(candidate_status.get('available_models', [])), 'candidate catalog regressed')
    require(candidate_status.get('catalog_complete') is True, 'candidate catalog incomplete')
    verify_budget(name, cfg)
    require(not is_managed(old) or idle(old), 'old no longer drained')
    log('CANDIDATE_READY', digest)
    log('CACHE_PREPARE_START', digest)
    prepared = docker('exec', '-i', name, 'python', '-', stage='release cache preparation',
                      data=(HERE / 'prepare.py').read_bytes(), timeout=cfg.get('prepare_seconds', cfg['golden_seconds']))
    preps = [line[len(b'PREPARED_OK '):] for line in prepared.stdout.splitlines() if line.startswith(b'PREPARED_OK ')]
    require(len(preps) == 1, 'release cache preparation report missing')
    prep = json.loads(preps[0])
    require(status(new).get('release_fingerprints') == candidate_status.get('release_fingerprints'), 'candidate catalog changed')
    require(health(new) and status(new)['draining'] and ledger_required(cfg, status(new)), 'candidate degraded after cache preparation')
    log('CACHE_PREPARED', digest, f"reused {int(prep['reused'])}, installed {len(prep['installed'])}")
    log('GOLDEN_START', digest)
    golden = docker('exec', '-i', name, 'python', '-', stage='release golden smoke',
                    data=(HERE / 'golden.py').read_bytes(), timeout=cfg['golden_seconds'])
    reports = [line[len(b'GOLDEN_OK '):] for line in golden.stdout.splitlines() if line.startswith(b'GOLDEN_OK ')]
    require(len(reports) == 1 and json.loads(reports[0]) == candidate_status.get('release_fingerprints'), 'golden catalog snapshot mismatch')
    require(status(new).get('release_fingerprints') == candidate_status.get('release_fingerprints'), 'candidate catalog changed')
    require(health(new) and status(new)['draining'] and ledger_required(cfg, status(new)), 'candidate degraded after golden smoke')
    tx['fingerprints'] = candidate_status['release_fingerprints']
    save(TXN, tx)
    log('QUALIFIED', digest, 'catalog and release-bound golden checks passed')


def wait_legacy_probe(check, label):
    deadline = time.monotonic() + 45
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            check(min(10, remaining))
        except (OSError, ValueError, Blocked):
            pass
        else:
            if time.monotonic() < deadline:
                return
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(2, remaining))
    raise Blocked(label + ' timeout')


def maintenance_probe(cfg):
    wait_legacy_probe(
        lambda timeout: maintenance_probe_once(cfg, timeout),
        'legacy maintenance readiness',
    )


def maintenance_probe_once(cfg, timeout=10):
    p = run(['curl', '--noproxy', '*', '--silent', '--max-time', str(min(10, timeout)),
             '--resolve', cfg['hostname'] + ':443:127.0.0.1', '-o', '/dev/null',
             '-w', '%{http_code}', 'https://' + cfg['hostname'] + '/health'], 'legacy maintenance probe', timeout=timeout)
    require(p.stdout == b'503', 'legacy maintenance not active')


def proxy_basic_health(cfg, timeout=15):
    # TLS verification stays enabled; local Nginx, actual hostname/SNI.
    p = run(['curl', '--noproxy', '*', '--silent', '--show-error', '--fail', '--max-time', str(min(10, timeout)),
             '--resolve', cfg['hostname'] + ':443:127.0.0.1',
             'https://' + cfg['hostname'] + '/health'], 'proxied health', timeout=timeout)
    v = json.loads(p.stdout)
    require(v.get('status') == 'ok' and v.get('model_ready') is True, 'proxied health failed')


def proxy_health(cfg, slot):
    proxy_basic_health(cfg)
    # Prove route identity by reading a unique authenticated candidate control token via nginx.
    # Token is passed via curl config stdin, not argv, and never printed.
    token = (control(slot['name']) / 'token').read_text().strip()
    conf = f'header = "X-Bremen-CD-Token: {token}"\n'.encode()
    p = run(['curl', '--config', '-', '--noproxy', '*', '--silent', '--show-error', '--fail', '--max-time', '10',
             '--resolve', cfg['hostname'] + ':443:127.0.0.1',
             'https://' + cfg['hostname'] + '/__bremen_cd/status'], 'proxied identity check', data=conf, timeout=15)
    require(json.loads(p.stdout).get('protocol') == 2 and json.loads(p.stdout).get('pid') == 1, 'proxy routed to unexpected instance')


def stop_candidate(tx):
    name = tx['new']['name']
    # A failed inspect is not proof of absence; daemon must return a successful list.
    names = docker('ps', '-a', '--format', '{{.Names}}', stage='candidate existence').stdout.decode().splitlines()
    if name not in names:
        return
    v = inspect(name)
    require(v['Config']['Labels'].get('bremen.cd.managed') == 'true' and v['Image'] == tx['new']['image_id'], 'candidate identity changed')
    if v['State']['Running']:
        require((control(name) / 'drain').is_file(), 'candidate gate marker missing')
        docker('stop', '--time', '30', name, stage='stop unadmitted candidate', timeout=60)


def abort(cfg, st, detail='operator abort', legacy_route_verified=False):
    tx = load(TXN)
    require(tx['phase'] != 'committed', 'committed deployment cannot be aborted; finalize or manual recovery')
    digest = tx['new']['digest']
    log('ROLLBACK_START', digest, detail)
    try:
        old = tx['old']
        require(inspect(old['name'])['Image'] == old['image_id'], 'old identity changed')
        if is_managed(old):
            nginx_apply(tx, original(tx))
            require(health(old), 'old container not healthy after route restore')
            wait_until(lambda: proxy_health(cfg, old) is None, 45, 'restored proxy identity')
            stop_candidate(tx)
            mark(old['name'], False)
            require(not status(old)['draining'], 'old admission did not reopen')
        else:
            # A legacy instance has no authenticated identity endpoint. If a candidate was
            # attempted, keep ingress in maintenance until its synthetic work is stopped.
            if tx['phase'] != 'legacy-restored':
                if tx['new']['image_id'] is not None:
                    nginx_apply(tx, route_for(original(tx), old['port'], maintenance=True))
                    maintenance_probe(cfg)
                    stop_candidate(tx)
                nginx_apply(tx, original(tx))
                require(health(old), 'legacy container unhealthy after restore')
                wait_legacy_probe(
                    lambda timeout: proxy_basic_health(cfg, timeout),
                    'legacy rollback readiness',
                )
                tx['phase'] = 'legacy-restored'
                save(TXN, tx)
                # Never accept an attestation before the operator has seen the restored route.
                raise Blocked('legacy route restored; verify upstream then repeat abort with --legacy-route-verified')
            require(legacy_route_verified, 'supervised legacy route verification required')
            require(Path(tx['nginx']).read_bytes() == original(tx), 'legacy route changed')
            require(find_route(cfg['nginx_config'], old['port']) == Path(tx['nginx']), 'legacy proxy file not active')
            require(health(old), 'legacy container unhealthy')
            proxy_basic_health(cfg)
        st['blocked'] = sorted(set(st.get('blocked', [])) | {digest})
        st['last_rollback_epoch'] = int(time.time())
        save(STATE, st)
        clear(TXN)
        announce(cfg, 'ROLLBACK_OK', digest, detail)
    except Exception:
        announce(cfg, 'ROLLBACK_FAILED', digest, 'transaction retained; operator recovery required')
        raise


def promote(cfg, st, legacy=False):
    tx = load(TXN)
    require(tx['phase'] in ('prepared', 'legacy-maintenance'), 'candidate not prepared')
    old, new = tx['old'], tx['new']
    require(inspect(old['name'])['Image'] == old['image_id'], 'old identity changed')
    require(approved(cfg) == new['digest'], 'approved digest changed; abort and prepare current release')
    require(find_route(cfg['nginx_config'], old['port']) == Path(tx['nginx']), 'active route changed')
    if is_managed(old):
        require(tx['phase'] == 'prepared', 'unexpected legacy maintenance state')
        require(Path(tx['nginx']).read_bytes() == original(tx), 'proxy configuration changed')
        proxy_health(cfg, old)
        log('DRAIN_START', new['digest'])
        mark(old['name'], True)
        wait_until(lambda: idle(old), cfg['drain_seconds'], 'old requests and executor drain')
        log('DRAIN_OK', new['digest'])
    else:
        require(legacy and tx['phase'] == 'legacy-maintenance', 'legacy requires maintenance and human quiescence confirmation')
        require(Path(tx['nginx']).read_bytes() == route_for(original(tx), old['port'], maintenance=True), 'legacy maintenance configuration changed')
        maintenance_probe(cfg)
    qualify(cfg, tx)
    require(approved(cfg) == new['digest'], 'approved digest changed during qualification')
    require(not is_managed(old) or idle(old), 'old no longer drained')
    require(idle(new) and health(new) and ledger_required(cfg, status(new)), 'candidate not ready')
    require(status(new)['release_fingerprints'] == tx['fingerprints'], 'candidate snapshot changed')
    tx['phase'] = 'switching'
    save(TXN, tx)
    log('SWITCH_START', new['digest'])
    nginx_apply(tx, route_for(original(tx), old['port'], new['port']))
    wait_until(lambda: proxy_health(cfg, new) is None, 45, 'Nginx cutover validation')
    require(approved(cfg) == new['digest'], 'approval changed before commit')
    tx['phase'] = 'committed'
    save(TXN, tx)
    log('COMMITTED', new['digest'])
    finalize(cfg, st)


def finalize(cfg, st):
    tx = load(TXN)
    require(tx['phase'] == 'committed', 'transaction has not committed')
    new, old = tx['new'], tx['old']
    log('FINALIZE_START', new['digest'])
    require(Path(tx['nginx']).read_bytes() == route_for(original(tx), old['port'], new['port']), 'unexpected committed proxy route')
    require(inspect(new['name'])['Image'] == new['image_id'] and health(new), 'committed candidate health failed; operator recovery required')
    proxy_health(cfg, new)
    # State first; if process dies, next invocation sees committed journal and can finish.
    st['active'], st['previous'] = new, old
    save(STATE, st)
    v = inspect(old['name'])
    require(v['Image'] == old['image_id'], 'old container identity changed')
    if v['State']['Running']:
        if is_managed(old):
            s = status(old)
            require(s['draining'] and s['inflight'] == s['pending'] == 0, 'old not drained; leave running')
        docker('stop', '--time', '60', old['name'], stage='retire old container', timeout=90)
    docker('update', '--restart', 'unless-stopped', new['name'], stage='enable committed restart policy')
    mark(new['name'], False)
    require(not status(new)['draining'], 'new admission failed to open')
    st['last_success_epoch'] = int(time.time())
    save(STATE, st)
    clear(TXN)
    announce(cfg, 'DEPLOYED', new['digest'], f"active {new['name']} on {new['port']}; previous retained stopped")


def initialize(cfg):
    require(not STATE.exists() and not TXN.exists(), 'already initialized')
    old = {'name': cfg['initial_container'], 'port': cfg['initial_port'], 'digest': None, 'managed': False}
    v = inspect(old['name'])
    require(v['State']['Running'] and health(old), 'initial container not ready')
    require((v['Config'].get('Labels') or {}).get('bremen.cd.managed') != 'true', 'managed container requires existing state')
    old['image_id'] = v['Image']
    binding = v['HostConfig'].get('PortBindings', {}).get('8080/tcp', [])
    require(binding == [{'HostIp': '127.0.0.1', 'HostPort': str(old['port'])}], 'initial port binding mismatch')
    path = find_route(cfg['nginx_config'], old['port'])
    require(set(cfg['required_models']) <= catalog(old['port']), 'initial catalog not complete')
    save(STATE, {'active': old, 'previous': None, 'blocked': []})
    log('INITIALIZED', detail=str(path))


def run_deployment(cfg, st, command, legacy=False, expected_digest=None):
    """Shared managed/manual execution boundary; caller must hold controller lock."""
    try:
        if command in ('prepare', 'run'):
            tx = prepare(cfg, st, expected_digest=expected_digest) if expected_digest is not None else prepare(cfg, st)
            if tx is None or command == 'prepare':
                return
        promote(cfg, st, legacy)
    except Exception as exc:  # noqa: BLE001 -- transaction recovery boundary
        detail = str(exc) if isinstance(exc, Blocked) else type(exc).__name__
        if TXN.exists():
            tx = load(TXN)
            log('DEPLOYMENT_ERROR', tx['new']['digest'], detail)
            if tx['phase'] != 'committed':
                abort(cfg, st, detail)
            else:
                announce(cfg, 'FINALIZE_FAILED', tx['new']['digest'], detail)
        else:
            log('DEPLOYMENT_BLOCKED', detail=detail)
        raise Blocked(detail) from None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['init','status','prepare','legacy-maintenance','promote','run','abort','finalize','unblock'])
    parser.add_argument('--legacy-quiesced', action='store_true')
    parser.add_argument('--digest')
    parser.add_argument('--legacy-route-verified', action='store_true', help='supervised legacy rollback only; attest actual restored upstream')
    a = parser.parse_args()
    require(os.geteuid() == 0, 'run as root')
    BASE.mkdir(mode=0o700, exist_ok=True)
    os.umask(0o077)
    with open(BASE / 'lock', 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log('LOCKED_SKIP')
            return
        cfg = load(CONFIG)
        require(cfg['initial_port'] in (8080,8081), 'invalid port')
        if a.command == 'init':
            initialize(cfg)
            return
        st = load(STATE)
        if a.command == 'status':
            # No raw inspect, environment, webhook, Nginx configuration or patient data.
            t = load(TXN) if TXN.exists() else None
            print(json.dumps({'state': st, 'transaction': None if t is None else {k:t[k] for k in ('phase','old','new')}, 'auto_enabled':cfg['auto_enabled']}, indent=2))
            return
        if a.command == 'unblock':
            require(not TXN.exists() and a.digest and DIGEST.fullmatch(a.digest), 'explicit digest and no transaction required')
            st['blocked'] = [d for d in st.get('blocked', []) if d != a.digest]
            save(STATE, st)
            return
        if a.command == 'abort':
            abort(cfg, st, legacy_route_verified=a.legacy_route_verified)
            return
        if a.command == 'finalize':
            finalize(cfg, st)
            return
        if a.command == 'legacy-maintenance':
            tx = load(TXN)
            require(tx['phase'] == 'prepared' and not is_managed(tx['old']), 'legacy prepared transaction required')
            tx['phase'] = 'legacy-maintenance'
            save(TXN, tx)
            try:
                nginx_apply(tx, route_for(original(tx), tx['old']['port'], maintenance=True))
                maintenance_probe(cfg)
            except Exception:
                abort(cfg, st, 'legacy maintenance failed')
                raise
            log('LEGACY_MAINTENANCE', tx['new']['digest'], 'confirm all old jobs, clients and report exports have finished before promote')
            return
        if a.command == 'prepare':
            require(not TXN.exists(), 'existing transaction; use status / promote / abort')
        if a.command == 'run':
            if cfg['auto_enabled'] is not True:
                log('AUTO_DISABLED')
                return
            require(cfg.get('managed_acceptance_confirmed') is True, 'managed deployment acceptance required')
            require(not TXN.exists(), 'unresolved transaction; automatic deployment paused')
            require(is_managed(st['active']), 'first deployment requires manual legacy bootstrap')
        run_deployment(cfg, st, a.command, a.legacy_quiesced)


if __name__ == '__main__':
    try:
        main()
    except (Blocked, OSError, ValueError, KeyError) as exc:
        log('ERROR', detail=str(exc) if isinstance(exc, Blocked) else type(exc).__name__)
        sys.exit(1)
