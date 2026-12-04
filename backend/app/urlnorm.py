"""Canonical form for meme URLs.

Memes are deduplicated with plain string comparison — UNIQUE(user_id, url),
and the session-level dedup that feeds SessionMeme.extra_count — so the same
video reached through two different URLs is stored twice.  That happens easily
because TikTok and X append tracking parameters when you share a post:

    https://www.tiktok.com/@u/video/123?is_from_webapp=1&sender_device=pc

The browser extension already canonicalises TikTok links before importing
(see extension/tiktok-import.js).  This does the same server-side, so links
pasted by hand on the web get the same treatment.

Rules are per platform on purpose: stripping query strings blindly would
break YouTube, whose video id lives in ?v=.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit, urlunsplit

# https://www.tiktok.com/@user/video/1234567890  (also tiktokv.com)
_TIKTOK_VIDEO = re.compile(r"tiktok(?:v)?\.com/(@[^/?#]+/video/\d+)", re.IGNORECASE)

# Hosts whose query string is never meaningful for us
_STRIP_QUERY_HOSTS = {"twitter.com", "x.com", "instagram.com"}

_YOUTUBE_HOSTS = {"youtube.com", "m.youtube.com", "music.youtube.com"}


def _host(url_parts) -> str:
    return url_parts.netloc.lower().removeprefix("www.")


def canonical_url(url: str) -> str:
    """Return *url* in the form used for storage and comparison.

    Unknown or unparseable URLs are returned with only the fragment removed:
    this must never lose information a site needs to resolve the link.
    """
    if not url:
        return url

    raw = url.strip()

    tiktok = _TIKTOK_VIDEO.search(raw)
    if tiktok:
        return f"https://www.tiktok.com/{tiktok.group(1)}"

    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw
    if not parts.scheme or not parts.netloc:
        return raw

    host = _host(parts)
    path = parts.path.rstrip("/") or "/"

    # youtu.be/ID and youtube.com/watch?v=ID are the same video. The player
    # only ever uses the id (see frontend/src/lib/embed.js), so timestamps
    # and playlist parameters are dropped with the rest.
    video_id = ""
    if host == "youtu.be":
        video_id = path.lstrip("/").split("/")[0]
    elif host in _YOUTUBE_HOSTS and path == "/watch":
        video_id = (parse_qs(parts.query).get("v") or [""])[0]
    if video_id:
        return f"https://www.youtube.com/watch?v={video_id}"

    if host in _STRIP_QUERY_HOSTS:
        # The host is deliberately kept as it was: twitter.com and x.com are
        # both accepted downstream, and rewriting one into the other would
        # change what gets sent to the oEmbed endpoint.
        return urlunsplit((parts.scheme.lower(), host, path, "", ""))

    # Trailing slashes are dropped everywhere: shared links arrive with and
    # without them (vm.tiktok.com/XXXX/), and no meme link depends on one.
    return urlunsplit((parts.scheme.lower(), host, path, parts.query, ""))
