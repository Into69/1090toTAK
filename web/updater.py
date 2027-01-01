"""
Peer update helper — compare local app files (.py/.html, plus static
assets under web/static/) against a remote
1090toTAK instance (or GitHub) and download changed files.
"""
import hashlib
import os
import threading
import time
import logging

log = logging.getLogger(__name__)

_APP_DIR = os.path.normpath(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SKIP_DIRS = {"__pycache__", "venv", "env", ".git", "node_modules", ".claude", "tile_cache", "tiles_cache", "update_backup", "logs"}

# Code files are synced from anywhere in the app tree. Static assets (icons,
# manifest, service worker) are only synced from web/static/ so that tile
# caches, databases and stray images elsewhere are never pulled in.
_CODE_EXTS = (".py", ".html")
_STATIC_PREFIX = "web/static/"
_STATIC_EXTS = (".png", ".ico", ".svg", ".webmanifest", ".js", ".css")


def is_update_file(rel_path: str) -> bool:
    """True if rel_path (forward-slash, relative to app dir) is synced by the updater."""
    rel = rel_path.replace("\\", "/")
    if rel.endswith(_CODE_EXTS):
        return True
    return rel.startswith(_STATIC_PREFIX) and rel.endswith(_STATIC_EXTS)

GITHUB_REPO = "Into69/1090toTAK"
GITHUB_BRANCH = "main"

# Shared state (read by /api/stats, written by check_for_updates)
_state: dict = {
    "available": False,
    "files": [],
    "checking": False,
    "last_check": 0.0,
    "error": None,
}
_state_lock = threading.Lock()


# ---------------------------------------------------------------------------
# File helpers
# ---------------------------------------------------------------------------

def app_files():
    """Yield (rel_path, abs_path) for every file the updater syncs."""
    for root, dirs, files in os.walk(_APP_DIR):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS and not d.startswith("."))
        for fn in sorted(files):
            abs_path = os.path.join(root, fn)
            rel = os.path.relpath(abs_path, _APP_DIR).replace("\\", "/")
            if is_update_file(rel):
                yield rel, abs_path


def local_manifest() -> dict:
    """Return {rel_path: sha256_hex} for all local app files."""
    out = {}
    for rel, abs_path in app_files():
        with open(abs_path, "rb") as f:
            out[rel] = hashlib.sha256(f.read()).hexdigest()
    return out


def git_blob_sha1(abs_path: str) -> str:
    """Compute the git blob SHA-1 for a file (same hash git uses internally)."""
    with open(abs_path, "rb") as f:
        data = f.read()
    blob = b"blob %d\0" % len(data) + data
    return hashlib.sha1(blob).hexdigest()


def local_manifest_git() -> dict:
    """Return {rel_path: git_blob_sha1} for all local app files."""
    out = {}
    for rel, abs_path in app_files():
        out[rel] = git_blob_sha1(abs_path)
    return out


def safe_abs_path(rel_path: str) -> str:
    """Return abs path only if within APP_DIR and is a synced file type, else raise."""
    abs_path = os.path.normpath(os.path.join(_APP_DIR, rel_path))
    if not (abs_path.startswith(_APP_DIR + os.sep) or abs_path == _APP_DIR):
        raise ValueError("path escapes app directory")
    rel = os.path.relpath(abs_path, _APP_DIR).replace("\\", "/")
    if not is_update_file(rel):
        raise ValueError("file type not served by updater")
    return abs_path


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _fmt_error(exc, url: str = "") -> str:
    """Return a human-readable error string for network/IO exceptions."""
    import urllib.error
    import json as _json
    prefix = f"{url} — " if url else ""
    if isinstance(exc, urllib.error.HTTPError):
        return f"{prefix}HTTP {exc.code} {exc.reason}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, OSError):
            msg = reason.strerror or str(reason)
            return f"{prefix}Connection failed: {msg}"
        return f"{prefix}URL error: {reason}"
    if isinstance(exc, TimeoutError):
        return f"{prefix}Connection timed out"
    if isinstance(exc, _json.JSONDecodeError):
        return f"{prefix}Invalid JSON in server response"
    return f"{prefix}{type(exc).__name__}: {exc}"


def check_for_updates(host: str, port: int):
    """
    Fetch remote manifest, compare with local files, update shared state.
    Returns list of changed dicts or None on error.
    """
    import urllib.request
    import json as _json

    url = f"http://{host}:{port}/api/update/manifest"

    with _state_lock:
        _state["checking"] = True

    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            remote = _json.loads(resp.read().decode())

        local = local_manifest()
        changed = []
        for entry in remote.get("files", []):
            p = entry.get("path", "")
            if not p:
                continue
            if local.get(p) != entry.get("hash"):
                changed.append({
                    "path": p,
                    "status": "modified" if p in local else "new",
                })

        with _state_lock:
            _state["available"] = bool(changed)
            _state["files"] = changed
            _state["last_check"] = time.time()
            _state["error"] = None
            _state["checking"] = False

        return changed

    except Exception as e:
        msg = _fmt_error(e, url)
        with _state_lock:
            _state["error"] = msg
            _state["checking"] = False
        log.warning("Update check failed: %s", msg)
        return None


def check_for_updates_github():
    """
    Fetch the GitHub repo tree, compare git blob SHAs with local files.
    Returns list of changed dicts or None on error.
    """
    import urllib.request
    import json as _json

    url = f"https://api.github.com/repos/{GITHUB_REPO}/git/trees/{GITHUB_BRANCH}?recursive=1"

    with _state_lock:
        _state["checking"] = True

    try:
        req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            tree_data = _json.loads(resp.read().decode())

        remote_files = {}
        for item in tree_data.get("tree", []):
            if item.get("type") != "blob":
                continue
            p = item["path"]
            if is_update_file(p):
                remote_files[p] = item["sha"]

        local = local_manifest_git()
        changed = []
        for p, remote_sha in remote_files.items():
            local_sha = local.get(p)
            if local_sha != remote_sha:
                changed.append({
                    "path": p,
                    "status": "modified" if p in local else "new",
                })

        with _state_lock:
            _state["available"] = bool(changed)
            _state["files"] = changed
            _state["last_check"] = time.time()
            _state["error"] = None
            _state["checking"] = False

        return changed

    except Exception as e:
        msg = _fmt_error(e, url)
        with _state_lock:
            _state["error"] = msg
            _state["checking"] = False
        log.warning("GitHub update check failed: %s", msg)
        return None


def download_file_github(rel_path: str) -> bytes:
    """Download a single file from the GitHub repo and return raw bytes."""
    import urllib.request
    url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/{GITHUB_BRANCH}/{rel_path}"
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read()


def get_state() -> dict:
    with _state_lock:
        return dict(_state)


# ---------------------------------------------------------------------------
# Git-based update (used when the app directory is a git checkout)
#
# Writing files one by one into a git checkout leaves the working tree out of
# sync with HEAD (modified tracked files, untracked files that upstream also
# adds), which makes a later `git pull` refuse to run. When the app is a git
# clone we update through git instead: fetch, verify that any local drift is
# identical to upstream content (i.e. left over from an earlier file-based
# update), then move HEAD to origin/<branch> with `git reset --hard`.
# Genuine local edits are reported as conflicts and only overwritten when the
# caller passes force=True, after being backed up to update_backup/.
# ---------------------------------------------------------------------------

import shutil
import subprocess

GIT_REMOTE = "origin"
_BACKUP_DIR = "update_backup"


class GitUpdateError(Exception):
    pass


def _git(*args, check=True, timeout=60) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", _APP_DIR, *args],
            capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError:
        raise GitUpdateError("git is not installed")
    except subprocess.TimeoutExpired:
        raise GitUpdateError(f"git {args[0]} timed out")
    if check and proc.returncode != 0:
        msg = (proc.stderr or proc.stdout).strip() or f"exit code {proc.returncode}"
        raise GitUpdateError(f"git {args[0]}: {msg}")
    return proc.stdout


def _lines(out: str):
    return [l for l in out.splitlines() if l]


def is_git_checkout() -> bool:
    """True if the app directory is a usable git work tree."""
    if not os.path.isdir(os.path.join(_APP_DIR, ".git")):
        return False
    try:
        return _git("rev-parse", "--is-inside-work-tree").strip() == "true"
    except GitUpdateError:
        return False


def _upstream_ref() -> str:
    return f"{GIT_REMOTE}/{GITHUB_BRANCH}"


def _git_fetch():
    _git("fetch", "--quiet", GIT_REMOTE, GITHUB_BRANCH, timeout=120)


def _same_as_upstream(path: str, upstream: str) -> bool:
    # hash-object --path applies the same filters (e.g. CRLF) git itself uses
    local = _git("hash-object", f"--path={path}", "--", path, check=False).strip()
    remote = _git("rev-parse", "--verify", "--quiet", f"{upstream}:{path}", check=False).strip()
    return bool(local) and local == remote


def _local_drift(upstream: str):
    """
    Return (safe, conflicts): paths where the working tree differs from HEAD
    in a way that `git reset --hard <upstream>` would overwrite.
      safe      — working file already identical to upstream, or deleted locally
      conflicts — working file content matches neither upstream nor HEAD
    """
    upstream_files = set(_lines(_git("ls-tree", "-r", "--name-only", upstream)))
    safe, conflicts = [], []

    # Tracked files changed vs HEAD (staged or unstaged)
    for line in _lines(_git("diff", "--name-status", "--no-renames", "HEAD")):
        status, path = line.split("\t", 1)
        if status.startswith("D"):
            safe.append(path)            # restoring a deleted file loses nothing
        elif path in upstream_files and _same_as_upstream(path, upstream):
            safe.append(path)
        else:
            conflicts.append(path)

    # Untracked files that upstream now tracks (reset would overwrite them)
    for path in _lines(_git("ls-files", "--others", "--exclude-standard")):
        if path not in upstream_files:
            continue                     # reset leaves these alone
        if _same_as_upstream(path, upstream):
            safe.append(path)
        else:
            conflicts.append(path)
    return safe, conflicts


def check_for_updates_git():
    """
    Fetch upstream and list files that differ between HEAD and upstream.
    Returns list of changed dicts or None on error (same shape as the others).
    """
    with _state_lock:
        _state["checking"] = True
    try:
        _git_fetch()
        upstream = _upstream_ref()
        head = _git("rev-parse", "HEAD").strip()
        remote = _git("rev-parse", upstream).strip()
        changed = []
        if head != remote:
            for line in _lines(_git("diff", "--name-status", "--no-renames", "HEAD", upstream)):
                status, path = line.split("\t", 1)
                changed.append({
                    "path": path,
                    "status": {"A": "new", "D": "deleted"}.get(status[0], "modified"),
                })
            if not changed:
                # Upstream commits with no net file changes still need HEAD moved
                changed.append({"path": "(git history only)", "status": "modified"})
        with _state_lock:
            _state.update(available=bool(changed), files=changed,
                          last_check=time.time(), error=None, checking=False)
        return changed
    except GitUpdateError as e:
        with _state_lock:
            _state["error"] = str(e)
            _state["checking"] = False
        log.warning("Git update check failed: %s", e)
        return None


def apply_update_git(force: bool = False) -> dict:
    """
    Move the checkout to upstream. Returns:
      {"ok": True, "from", "to", "files", "repaired", "backup"}
      {"ok": False, "error", "conflicts"}   (conflicts may be empty)
    """
    try:
        _git_fetch()
        upstream = _upstream_ref()
        head = _git("rev-parse", "HEAD").strip()
        remote = _git("rev-parse", upstream).strip()

        is_ancestor = subprocess.run(
            ["git", "-C", _APP_DIR, "merge-base", "--is-ancestor", head, remote],
            capture_output=True,
        ).returncode == 0
        if not is_ancestor:
            return {"ok": False, "conflicts": [],
                    "error": f"This install has local commits not on {upstream}; "
                             f"update it manually with git."}

        safe, conflicts = _local_drift(upstream)
        backup = None
        if conflicts:
            if not force:
                return {"ok": False, "conflicts": conflicts,
                        "error": f"{len(conflicts)} locally modified file(s) differ from upstream"}
            backup = _backup_files(conflicts)

        files = _lines(_git("diff", "--name-only", "--no-renames", "HEAD", upstream))
        _git("reset", "--hard", "--quiet", upstream)
        log.info("Updated %s -> %s via git (%d files, %d drifted repaired, backup=%s)",
                 head[:7], remote[:7], len(files), len(safe), backup)
        with _state_lock:
            _state.update(available=False, files=[], error=None)
        return {"ok": True, "from": head, "to": remote, "files": files,
                "repaired": safe, "backup": backup}
    except GitUpdateError as e:
        log.warning("Git update failed: %s", e)
        return {"ok": False, "conflicts": [], "error": str(e)}


def _exclude_backup_dir():
    """Keep update_backup/ out of `git status` on this install."""
    path = os.path.join(_APP_DIR, ".git", "info", "exclude")
    entry = f"/{_BACKUP_DIR}/"
    try:
        existing = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
        if entry not in existing.splitlines():
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "a", encoding="utf-8") as f:
                f.write(("" if existing.endswith("\n") or not existing else "\n") + entry + "\n")
    except OSError as e:
        log.debug("Could not update git exclude: %s", e)


def _backup_files(paths) -> str:
    _exclude_backup_dir()
    rel_dir = f"{_BACKUP_DIR}/{time.strftime('%Y%m%d-%H%M%S')}"
    for p in paths:
        src = os.path.join(_APP_DIR, p)
        if not os.path.isfile(src):
            continue
        dst = os.path.join(_APP_DIR, rel_dir, p)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
    return rel_dir
