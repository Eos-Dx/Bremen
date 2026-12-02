#!/usr/bin/env bash
# Install the Bremen memory snapshot locally; no deployment, network or Git staging.
set -euo pipefail
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
ARCHIVE="${1:-$SCRIPT_DIR/Bremen_Project_Memory_2026-12-02.zip}"
REPO="${2:-$PWD}"
MEMORY="${3:-}"
if [[ ${1:-} == --help || ${1:-} == -h ]]; then
  printf '%s\n' 'Usage: bash install_bremen_project_memory.sh [archive.zip] [Bremen repo path] [relative memory directory]' 'Default: detect existing Project Memory directory, otherwise create Project Memory.'; exit 0
fi
command -v git >/dev/null || { echo 'git is required' >&2; exit 1; }
command -v python3 >/dev/null || { echo 'python3 is required' >&2; exit 1; }
[[ -f "$ARCHIVE" ]] || { echo "Archive not found: $ARCHIVE" >&2; exit 1; }
ROOT="$(git -C "$REPO" rev-parse --show-toplevel)" || { echo 'Provide a valid Bremen Git checkout' >&2; exit 1; }
python3 - "$ARCHIVE" "$ROOT" "$MEMORY" <<'PY'
import hashlib, json, os, shutil, stat, sys, tempfile, zipfile
from pathlib import Path, PurePosixPath
archive, root, requested = sys.argv[1:]
root=Path(root).resolve(); name='Bremen_Project_Memory_2026-12-02'
if requested:
    relative=PurePosixPath(requested)
    if relative.is_absolute() or not relative.parts or any(p in ('..','.git') for p in relative.parts):
        sys.exit('Invalid relative memory directory')
    memory=root.joinpath(*relative.parts)
else:
    candidates=[root/n for n in ('Project Memory','project-memory','.project-memory','Project_Memory','project_memory','ProjectMemory','PROJECT_MEMORY') if (root/n).exists() or (root/n).is_symlink()]
    if len(candidates)>1: sys.exit('Multiple memory directories found; specify the third argument explicitly.')
    memory=candidates[0] if candidates else root/'Project Memory'
# Reject symlink traversal and paths outside the Git worktree.
if root not in memory.parents: sys.exit('Memory directory must be inside repository.')
for parent in (memory,*memory.parents):
    if parent==root: break
    if parent.is_symlink(): sys.exit('Refusing symlinked memory path: '+str(parent))
    if parent.exists() and not parent.is_dir(): sys.exit('Memory path is not a directory: '+str(parent))

def digest(p):
    h=hashlib.sha256()
    with p.open('rb') as f:
        for block in iter(lambda:f.read(1024*1024),b''): h.update(block)
    return h.hexdigest()

def validate(folder):
    manifest=folder/'SHA256SUMS.json'
    if not manifest.is_file() or manifest.is_symlink(): raise ValueError('missing SHA256SUMS.json')
    expected=json.loads(manifest.read_text(encoding='utf-8'))
    if not isinstance(expected,dict) or not expected: raise ValueError('invalid checksums')
    files={p.relative_to(folder).as_posix():p for p in folder.rglob('*') if p.is_file() or p.is_symlink()}
    if any(p.is_symlink() for p in folder.rglob('*')): raise ValueError('symlink found')
    files.pop('SHA256SUMS.json',None)
    if set(files)!=set(expected): raise ValueError('file set mismatch')
    for key,p in files.items():
        if digest(p)!=expected[key]: raise ValueError('checksum mismatch: '+key)
    return expected

# Verify and stage before creating the final snapshot. Restrictive permissions protect local raw evidence.
os.umask(0o077)
memory.mkdir(parents=True,exist_ok=True)
dest=memory/name
with tempfile.TemporaryDirectory(prefix='.bremen-memory-install-',dir=memory) as temp:
    stage=Path(temp)/name; stage.mkdir()
    with zipfile.ZipFile(archive) as z:
        if len(z.infolist())>1000 or sum(i.file_size for i in z.infolist())>100*1024*1024: raise ValueError('archive exceeds expected bounds')
        seen=set()
        for i in z.infolist():
            parts=i.filename.rstrip('/').split('/')
            if len(parts)<1 or parts[0]!=name or any(p in ('','.','..') or '\\' in p or '\x00' in p for p in parts): raise ValueError('unsafe archive path')
            mode=(i.external_attr>>16)&0xffff
            if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0,stat.S_IFREG,stat.S_IFDIR)): raise ValueError('unsupported archive entry')
            if i.filename in seen: raise ValueError('duplicate archive entry')
            seen.add(i.filename)
            target=stage.joinpath(*parts[1:])
            if i.is_dir(): target.mkdir(parents=True,exist_ok=True); continue
            target.parent.mkdir(parents=True,exist_ok=True)
            with z.open(i) as source,target.open('xb') as out: shutil.copyfileobj(source,out)
            target.chmod(0o700 if (mode&0o111) else 0o600)
    expected=validate(stage)
    if dest.is_symlink(): sys.exit('Refusing symlink destination')
    if dest.exists():
        if not dest.is_dir() or validate(dest)!=expected: sys.exit('Existing snapshot differs; no overwrite performed.')
        print('Already installed and verified: '+str(dest))
    else:
        # Stage is on the same filesystem as dest. Never merge over an existing snapshot.
        stage.rename(dest)
        print('Installed and verified: '+str(dest))
    print('Verified files: '+str(len(expected)))
    print('Start here: '+str(dest/'README.md'))
    print('Restricted evidence: audit/raw/ (ignored by the package .gitignore; do not commit).')
PY
