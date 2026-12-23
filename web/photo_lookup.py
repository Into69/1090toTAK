"""
Aircraft photo lookups via the Planespotters.net API, shared by all viewers.

Only the lookup result (image address, photo page, photographer) is cached, in
memory and for under 24 hours. The image itself is never stored or proxied:
browsers load it from Planespotters, with the photographer credited and linked.
"""

import json
import re
import threading
import time

from version import __version__
from .tile_proxy import _download, _single_flight

_API_URL = "https://api.planespotters.net/pub/photos/hex/{}"
# Planespotters rejects server requests that carry no contact address
_HEADERS = {
    "User-Agent": f"1090toTAK/{__version__} (+https://github.com/Into69/1090toTAK)",
    "Accept": "application/json",
}
_TTL = 23 * 3600.0       # seconds; also applies to "no photo" answers
_MAX_ENTRIES = 5000

_HEX = re.compile(r"[0-9A-F]{6}")
_lock = threading.Lock()
_cache: dict = {}        # ICAO -> (monotonic expiry, photo dict or None)


def _cached(icao: str):
    with _lock:
        entry = _cache.get(icao)
    return entry if entry and time.monotonic() < entry[0] else None


def _store(icao: str, photo) -> None:
    now = time.monotonic()
    with _lock:
        if len(_cache) >= _MAX_ENTRIES:
            for k in [k for k, (t, _) in _cache.items() if t <= now]:
                del _cache[k]
            while len(_cache) >= _MAX_ENTRIES:
                del _cache[next(iter(_cache))]   # oldest first
        _cache.pop(icao, None)
        _cache[icao] = (now + _TTL, photo)


def lookup_photo(icao: str):
    """Return {"src", "link", "by"} for an aircraft, or None if it has no photo."""
    icao = icao.upper()
    if not _HEX.fullmatch(icao):
        raise ValueError(f"Invalid ICAO address: {icao!r}")
    entry = _cached(icao)
    if entry:
        return entry[1]

    def work():
        entry = _cached(icao)
        if entry:
            return entry[1]
        data, _ = _download("Planespotters", _API_URL.format(icao), _HEADERS)
        photos = json.loads(data).get("photos") or []
        photo = None
        if photos:
            p = photos[0]
            src = (p.get("thumbnail_large") or {}).get("src")
            if src:
                photo = {"src": src, "link": p.get("link"), "by": p.get("photographer")}
        _store(icao, photo)
        return photo

    return _single_flight(("photo", icao), work)
