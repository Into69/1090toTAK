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
_SKIP_DIRS = {"__pycache__", "venv", "env", ".git", "node_modules", ".claude", "tile_cache", "tiles_cache"}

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
