"""
Server-side tile proxy with disk cache.

Tiles are fetched from upstream providers and stored under:
  tile_cache/<source>/<z>/<x>/<y>.<ext>

Base map tiles are cached permanently (no TTL) — they don't change.
Weather tiles are stored per time frame, and old frames are pruned automatically.

However many browsers are open, each tile is requested from its provider once:
the server decides which weather frame is current, simultaneous requests for
the same tile share one download, and refusals are remembered for a while.
"""

import itertools
import json
import logging
import os
import shutil
import threading
import time
import urllib.request
import urllib.error
from concurrent.futures import Future

log = logging.getLogger(__name__)

# Root directory for cached tiles (next to 1090toTAK.py)
CACHE_DIR = os.path.join(os.path.dirname(__file__), "..", "tile_cache")

# Round-robin counter for Google subdomain rotation (thread-safe)
_google_counter = itertools.cycle(range(4))
_google_lock = threading.Lock()

def _next_google_sub():
    with _google_lock:
        return next(_google_counter)

# Map source name → callable(z, x, y) → (url, headers)
def _upstream(source: str, z: int, x: int, y: int):
    s = {
        "osm":            (f"https://tile.openstreetmap.org/{z}/{x}/{y}.png",
                           {"Referer": "https://www.openstreetmap.org/"}),
        "satellite":      (f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}", {}),
        "dark":           (f"https://a.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}.png", {}),
        "topo":           (f"https://a.tile.opentopomap.org/{z}/{x}/{y}.png", {}),
        "google_hybrid":  (f"https://mt{_next_google_sub()}.google.com/vt/lyrs=y&x={x}&y={y}&z={z}", {}),
        "google_roads":   (f"https://mt{_next_google_sub()}.google.com/vt/lyrs=m&x={x}&y={y}&z={z}", {}),
        "google_terrain": (f"https://mt{_next_google_sub()}.google.com/vt/lyrs=p&x={x}&y={y}&z={z}", {}),
        "esri_dark":      (f"https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}", {}),
        "esri_dark_labels": (f"https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Reference/MapServer/tile/{z}/{y}/{x}", {}),
        "esri_street":    (f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}", {}),
        "esri_topo":      (f"https://server.arcgisonline.com/ArcGIS/rest/services/World_Topo_Map/MapServer/tile/{z}/{y}/{x}", {}),
        "esri_natgeo":    (f"https://server.arcgisonline.com/ArcGIS/rest/services/NatGeo_World_Map/MapServer/tile/{z}/{y}/{x}", {}),
    }.get(source)
    return s  # None if unknown source

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; 1090toTAK/1.0)",
}

_EXT_FOR_CT = {
    "image/png":  "png",
    "image/jpeg": "jpg",
    "image/jpg":  "jpg",
    "image/webp": "webp",
}

_FETCH_TIMEOUT = 10          # seconds
_REFUSED_TTL = 300.0         # remember a 4xx answer for this long
_RATE_LIMIT_COOLDOWN = 300.0 # after a 429, leave that provider alone for this long

_state_lock = threading.Lock()
_inflight: dict = {}         # key -> Future for a download in progress
_refused: dict = {}          # url -> (monotonic expiry, HTTP status)
_blocked_until: dict = {}    # provider -> monotonic time


class UpstreamUnavailable(Exception):
    """The provider refused recently, so it was not asked again."""


def _single_flight(key, work):
    """Run work() once for concurrent callers with the same key; all share the outcome."""
    with _state_lock:
        fut = _inflight.get(key)
        leader = fut is None
        if leader:
            fut = _inflight[key] = Future()
    if not leader:
        return fut.result(timeout=_FETCH_TIMEOUT * 3)
    try:
        fut.set_result(work())
    except BaseException as e:
        fut.set_exception(e)
    finally:
        with _state_lock:
            _inflight.pop(key, None)
    return fut.result()


def _download(provider: str, url: str, headers: dict):
    """GET url and return (bytes, content_type), honouring earlier refusals.

    Timeouts and 5xx answers are not remembered, so a retry can still succeed.
    """
    now = time.monotonic()
    with _state_lock:
        if now < _blocked_until.get(provider, 0.0):
            raise UpstreamUnavailable(f"{provider} rate limit hit, backing off")
        expiry, status = _refused.get(url, (0.0, 0))
        if now < expiry:
            raise UpstreamUnavailable(f"{provider} answered HTTP {status} recently")
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=_FETCH_TIMEOUT) as resp:
            return resp.read(), resp.headers.get("Content-Type", "image/png").split(";")[0].strip()
    except urllib.error.HTTPError as e:
        now = time.monotonic()
        with _state_lock:
            if e.code == 429:
                _blocked_until[provider] = now + _RATE_LIMIT_COOLDOWN
            elif 400 <= e.code < 500 and e.code != 408:
                if len(_refused) > 5000:
                    for u in [u for u, (t, _) in _refused.items() if t <= now]:
                        del _refused[u]
                _refused[url] = (now + _REFUSED_TTL, e.code)
        raise


def _write_atomic(path: str, data: bytes) -> None:
    """Write via a temp file so a concurrent reader never sees a partial tile."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.{threading.get_ident()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


# Weather overlay providers. Tiles for different time slices live in separate
# `frame` cache subdirs: RainViewer's own frame id, or a time bucket for the
# providers that only ever serve "latest".
_OWM_LAYER_NAME = {
    "owm-precipitation": "precipitation_new",
    "owm-clouds":        "clouds_new",
    "owm-temp":          "temp_new",
    "owm-wind":          "wind_new",
    "owm-pressure":      "pressure_new",
}
_WEATHER_SOURCES = {"rv-radar", "rv-sat", "gibs"} | set(_OWM_LAYER_NAME)


# Seconds per time bucket. Longer for OWM, whose tiles count against an API quota.
_BUCKET_SECONDS = {"gibs": 600, **{name: 1800 for name in _OWM_LAYER_NAME}}

_RV_INDEX_URL = "https://api.rainviewer.com/public/weather-maps.json"
_RV_INDEX_TTL = 120.0        # seconds; RainViewer publishes a frame every 10 min
_RV_INDEX_RETRY = 30.0       # seconds to wait after a failed index request
_RV_INDEX_MAX_STALE = 3600.0 # keep using the last index this long if RainViewer is down
_rv_index: dict = {"frame": None, "fetched": 0.0, "next": 0.0}


def _refresh_rainviewer_index() -> None:
    now = time.monotonic()
    if _rv_index["next"] and now < _rv_index["next"]:
        return  # another request refreshed it just before this one
    try:
        data, _ = _download("rainviewer-index", _RV_INDEX_URL, _HEADERS)
        past = (json.loads(data).get("radar") or {}).get("past") or []
        frame = past[-1]["path"].rstrip("/").rsplit("/", 1)[-1]
    except Exception as e:
        log.warning("RainViewer index fetch failed: %s", e)
        _rv_index["next"] = time.monotonic() + _RV_INDEX_RETRY
        return
    now = time.monotonic()
    _rv_index.update(frame=frame, fetched=now, next=now + _RV_INDEX_TTL)


def current_weather_frame(source: str) -> str:
    """Return the frame every client should be showing for this source right now."""
    if source in _BUCKET_SECONDS:
        return f"b{int(time.time() // _BUCKET_SECONDS[source])}"
    if source != "rv-radar":
        raise ValueError(f"Unknown weather source: {source!r}")
    if not _rv_index["next"] or time.monotonic() >= _rv_index["next"]:
        _single_flight("rainviewer-index", _refresh_rainviewer_index)
    if _rv_index["frame"] is None or time.monotonic() - _rv_index["fetched"] > _RV_INDEX_MAX_STALE:
        raise UpstreamUnavailable("RainViewer has no radar frame available")
    return _rv_index["frame"]


# Weather frames are superseded within 30 min; keep a few hours, then delete.
_WEATHER_MAX_AGE = 3 * 3600.0      # seconds
_WEATHER_PRUNE_INTERVAL = 600.0    # seconds between cleanup passes
_next_weather_prune = 0.0
_weather_prune_lock = threading.Lock()


def prune_weather_cache() -> int:
    """Delete weather frame directories older than _WEATHER_MAX_AGE. Returns count removed."""
    cutoff = time.time() - _WEATHER_MAX_AGE
    removed = 0
    for source in _WEATHER_SOURCES:
        root = os.path.join(CACHE_DIR, "weather", source)
        try:
            with os.scandir(root) as it:
                frames = list(it)
        except OSError:
            continue  # source never used, or cache just cleared
        for frame in frames:
            try:
                if frame.is_dir(follow_symlinks=False) and frame.stat().st_mtime < cutoff:
                    shutil.rmtree(frame.path)
                    removed += 1
            except OSError as e:
                log.warning("Could not remove old weather frame %s: %s", frame.path, e)
    if removed:
        log.info("Removed %d old weather frame(s) from tile cache", removed)
    return removed


def _maybe_prune_weather() -> None:
    """Start a background cleanup pass if one is due."""
    global _next_weather_prune
    with _weather_prune_lock:
        now = time.monotonic()
        if _next_weather_prune and now < _next_weather_prune:
            return
        _next_weather_prune = now + _WEATHER_PRUNE_INTERVAL
    threading.Thread(target=prune_weather_cache, name="weather-prune", daemon=True).start()


def _weather_upstream(source: str, frame: str, z: int, x: int, y: int, owm_key: str = ""):
    if source == "rv-radar":
        # Color palette 2 (universal blue), smoothed, snow rendering on
        return f"https://tilecache.rainviewer.com/v2/radar/{frame}/256/{z}/{x}/{y}/2/1_1.png"
    if source == "rv-sat":
        return f"https://tilecache.rainviewer.com/v2/satellite/{frame}/256/{z}/{x}/{y}/0/0_0.png"
    if source == "gibs":
        # NASA GIBS GOES-East ABI Band 13 Clean IR — server always returns the latest frame.
        return (f"https://gibs.earthdata.nasa.gov/wmts/epsg3857/best/"
                f"GOES-East_ABI_Band13_Clean_Infrared/default/default/"
                f"GoogleMapsCompatible_Level6/{z}/{y}/{x}.png")
    layer = _OWM_LAYER_NAME.get(source)
    if layer:
        if not owm_key:
            return None
        return f"https://tile.openweathermap.org/map/{layer}/{z}/{x}/{y}.png?appid={owm_key}"
    return None


def fetch_weather_tile(source: str, frame: str, z: int, x: int, y: int, owm_key: str = ""):
    """
    Return (bytes, content_type) for the requested weather tile, using disk cache.
    Cache layout: tile_cache/weather/<source>/<frame>/<z>/<x>/<y>.png
    """
    if source not in _WEATHER_SOURCES:
        raise ValueError(f"Unknown weather source: {source!r}")
    if not (0 <= z <= 22 and 0 <= x < 2**z and 0 <= y < 2**z):
        raise ValueError(f"Invalid tile coordinates: z={z} x={x} y={y}")
    # Frame must be a safe single path component to prevent traversal
    if not frame or len(frame) > 64 or not all(c.isalnum() or c in "-_" for c in frame):
        raise ValueError(f"Invalid frame: {frame!r}")

    # These providers only serve "latest", so the server's clock picks the bucket.
    # A browser with a wrong clock can't trigger a second set of downloads.
    if source in _BUCKET_SECONDS:
        frame = current_weather_frame(source)

    _maybe_prune_weather()

    cache_path = os.path.join(CACHE_DIR, "weather", source, frame, str(z), str(x), f"{y}.png")
    def cached():
        try:
            with open(cache_path, "rb") as f:
                return f.read(), "image/png"
        except FileNotFoundError:
            return None

    hit = cached()
    if hit:
        return hit

    url = _weather_upstream(source, frame, z, x, y, owm_key)
    if url is None:
        raise ValueError(f"Source {source!r} requires an OpenWeatherMap API key")
    provider = "OpenWeatherMap" if source in _OWM_LAYER_NAME else "GIBS" if source == "gibs" else "RainViewer"

    def work():
        hit = cached()  # may have landed between the check above and now
        if hit:
            return hit
        data, ct = _download(provider, url, _HEADERS)
        _write_atomic(cache_path, data)
        return data, ct

    return _single_flight(cache_path, work)


def _cache_path(source: str, z: int, x: int, y: int, ext: str) -> str:
    return os.path.join(CACHE_DIR, source, str(z), str(x), f"{y}.{ext}")


def _find_cached(source: str, z: int, x: int, y: int):
    """Return (path, ext) if any cached variant exists, else (None, None)."""
    base = os.path.join(CACHE_DIR, source, str(z), str(x))
    for ext in ("png", "jpg", "webp"):
        p = os.path.join(base, f"{y}.{ext}")
        if os.path.exists(p):
            return p, ext
    return None, None


def fetch_tile(source: str, z: int, x: int, y: int):
    """
    Return (bytes, content_type) for the requested tile, using disk cache.
    Raises ValueError for unknown sources, requests.RequestException on fetch failure.
    """
    # Validate z/x/y ranges to prevent path traversal
    if not (0 <= z <= 22 and 0 <= x < 2**z and 0 <= y < 2**z):
        raise ValueError(f"Invalid tile coordinates: z={z} x={x} y={y}")

    def cached():
        path, ext = _find_cached(source, z, x, y)
        if not path:
            return None
        with open(path, "rb") as f:
            return f.read(), f"image/{ext}" if ext != "jpg" else "image/jpeg"

    hit = cached()
    if hit:
        return hit

    upstream = _upstream(source, z, x, y)
    if upstream is None:
        raise ValueError(f"Unknown tile source: {source!r}")
    url, extra_headers = upstream

    def work():
        hit = cached()
        if hit:
            return hit
        data, ct = _download(source, url, {**_HEADERS, **extra_headers})
        _write_atomic(_cache_path(source, z, x, y, _EXT_FOR_CT.get(ct, "png")), data)
        return data, ct

    return _single_flight((source, z, x, y), work)


def cache_stats() -> dict:
    """Return total tile count and bytes in the disk cache."""
    total_bytes = 0
    total_tiles = 0
    if not os.path.isdir(CACHE_DIR):
        return {"tiles": 0, "bytes": 0}
    for dirpath, _dirs, files in os.walk(CACHE_DIR):
        for fname in files:
            try:
                total_bytes += os.path.getsize(os.path.join(dirpath, fname))
                total_tiles += 1
            except OSError:
                pass
    return {"tiles": total_tiles, "bytes": total_bytes}


def clear_cache() -> dict:
    """Delete all cached tiles. Returns stats before deletion."""
    stats = cache_stats()
    if os.path.isdir(CACHE_DIR):
        shutil.rmtree(CACHE_DIR)
    return stats
