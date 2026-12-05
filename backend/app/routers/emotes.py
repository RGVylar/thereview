"""Session emotes borrowed from annoyfy, the soundboard running next door.

annoyfy (LXC 240) is the same idea as The Review's fun-tap buttons: someone
presses a meme and it plays for everyone in the room.  Rather than keep a
second, worse copy of that library here, we read its sounds over the LAN and
offer them as the session's emote buttons.

Everything is proxied through this API on purpose.  annoyfy sends no CORS
headers and is only addressed by its LAN IP here, so letting the browser talk
to it directly would mean editing and redeploying annoyfy and would break for
anyone outside the house.  Proxying keeps the page on a single origin and
leaves annoyfy untouched.

If annoyfy is unreachable the listing answers with an empty list rather than
an error: the session carries on with its built-in emoji.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from app.auth import get_current_user
from app.config import settings
from app.models import User

router = APIRouter(prefix="/api/emotes", tags=["emotes"])

_TIMEOUT = 4
_CACHE_TTL = 60  # seconds
_MAX_BYTES = 10 * 1024 * 1024

# annoyfy names its uploads with a uuid4 hex, so anything else is not ours.
_SAFE_NAME = re.compile(r"^[0-9a-f]{32}\.[a-z0-9]{1,5}$")

_lock = threading.Lock()
_cache: dict = {"at": 0.0, "emotes": [], "files": set()}


def _fetch_sounds() -> list[dict]:
    url = settings.annoyfy_url.rstrip("/") + "/api/sonidos"
    req = urllib.request.Request(url, headers={"User-Agent": "TheReview/1.0"})
    with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
        return json.loads(resp.read().decode())


def _media_name(media_url: str) -> str | None:
    """Pull the bare filename out of an annoyfy '/media/<name>' URL."""
    if not media_url:
        return None
    name = media_url.rsplit("/", 1)[-1]
    return name if _SAFE_NAME.match(name) else None


def _load(force: bool = False) -> tuple[list[dict], set[str]]:
    """Return (emotes, allowed filenames), re-reading annoyfy at most once a minute."""
    with _lock:
        fresh = time.time() - _cache["at"] < _CACHE_TTL
        if fresh and not force:
            return _cache["emotes"], _cache["files"]

    try:
        sounds = _fetch_sounds()
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        print(f"[emotes] annoyfy unreachable: {exc}")
        with _lock:
            # Keep serving the last good listing if we have one; an outage
            # mid-session should not empty everyone's emote bar.
            return _cache["emotes"], _cache["files"]

    emotes: list[dict] = []
    files: set[str] = set()
    for s in sounds:
        sound_name = _media_name(s.get("url", ""))
        if not sound_name:
            continue
        image_name = _media_name(s.get("imagen_url", ""))
        files.add(sound_name)
        if image_name:
            files.add(image_name)
        emotes.append(
            {
                "id": str(s.get("id")),
                "name": s.get("nombre") or "",
                "emoji": s.get("emoji") or "",
                "image": f"/api/emotes/media/{image_name}" if image_name else None,
                "sound": f"/api/emotes/media/{sound_name}",
            }
        )

    with _lock:
        _cache.update(at=time.time(), emotes=emotes, files=files)
    return emotes, files


@router.get("")
def list_emotes(_: User = Depends(get_current_user)):
    """The annoyfy soundboard, as emote buttons."""
    emotes, _files = _load()
    return emotes


@router.get("/media/{filename}")
def get_emote_media(filename: str, token: str = Query(...)):
    """Proxy one annoyfy image or sound.

    Auth is ?token= so plain <img src> and new Audio(...) work.  Only files
    annoyfy itself listed are passed through, which keeps this from becoming
    an open proxy into the LAN.
    """
    from jose import JWTError, jwt

    try:
        jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    except (JWTError, KeyError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid token")

    if not _SAFE_NAME.match(filename):
        raise HTTPException(status_code=404, detail="Unknown emote file")

    _emotes, files = _load()
    if filename not in files:
        # A sound added in the last minute is not in the cache yet.
        _emotes, files = _load(force=True)
        if filename not in files:
            raise HTTPException(status_code=404, detail="Unknown emote file")

    url = settings.annoyfy_url.rstrip("/") + "/media/" + urllib.parse.quote(filename)
    req = urllib.request.Request(url, headers={"User-Agent": "TheReview/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
            body = resp.read(_MAX_BYTES)
            content_type = resp.headers.get("Content-Type", "application/octet-stream")
    except (urllib.error.URLError, OSError) as exc:
        print(f"[emotes] fetch failed for {filename}: {exc}")
        raise HTTPException(status_code=502, detail="annoyfy unreachable")

    return Response(
        content=body,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )
