"""
Media downloader — uses yt-dlp Python API to fetch TikTok and Twitter/X
videos server-side so they can be served as plain <video> elements.

Optimisations:
  • yt-dlp imported once per process — no per-download Python startup cost
  • ~540p on the short side, h264 — small files every browser can decode
  • A poster frame per video, so thumbnails never depend on TikTok
  • Global semaphore — caps concurrent downloads at 6
  • 4 parallel HTTP fragments per video
  • In-memory progress tracking via yt-dlp progress hooks
"""
from __future__ import annotations

import logging
import re
import subprocess
import threading
from pathlib import Path
from collections.abc import Iterable
from typing import TypedDict

from app.database import SessionLocal

logger = logging.getLogger(__name__)

MEDIA_ROOT = Path(__file__).parent.parent / "media"

# Instagram is only half here: of a sample of real posts, yt-dlp fetched about
# half, a couple wanted a login and one was a photo gallery.  The half it does
# fetch comes back as VP9 rather than h264, since Instagram offers nothing
# else, so Safari will not play those.  Both are better than the iframe.
_DOWNLOADABLE = re.compile(
    r"(tiktok\.com|tiktokv\.com|twitter\.com|x\.com|instagram\.com)",
    re.IGNORECASE,
)

# Max 6 concurrent yt-dlp downloads
_DL_SEMAPHORE = threading.Semaphore(6)

# In-memory progress: meme_id -> {downloaded, total, speed}
_progress_lock = threading.Lock()
_download_progress: dict[int, dict] = {}


class SessionProgress(TypedDict):
    downloaded_bytes: int
    total_bytes: int
    speed_bps: float
    active_count: int


def get_session_progress(meme_ids: Iterable[int]) -> SessionProgress | None:
    """Return aggregate progress for whichever of *meme_ids* are downloading."""
    with _progress_lock:
        wanted = set(meme_ids)
        relevant = {k: v for k, v in _download_progress.items() if k in wanted}
    if not relevant:
        return None
    return SessionProgress(
        downloaded_bytes=sum(v["downloaded"] for v in relevant.values()),
        total_bytes=sum(v["total"] for v in relevant.values()),
        speed_bps=sum(v["speed"] for v in relevant.values()),
        active_count=len(relevant),
    )


def _make_progress_hook(meme_id: int):
    key = meme_id

    def hook(d: dict) -> None:
        if d["status"] == "downloading":
            with _progress_lock:
                _download_progress[key] = {
                    "downloaded": d.get("downloaded_bytes") or 0,
                    "total": d.get("total_bytes") or d.get("total_bytes_estimate") or 0,
                    "speed": d.get("speed") or 0.0,
                }
        elif d["status"] in ("finished", "error"):
            with _progress_lock:
                _download_progress.pop(key, None)

    return hook


def is_downloadable(url: str) -> bool:
    return bool(_DOWNLOADABLE.search(url))


def media_path(meme_id: int) -> Path:
    return MEDIA_ROOT / f"{meme_id}.mp4"


def poster_path(meme_id: int) -> Path:
    return MEDIA_ROOT / f"{meme_id}.jpg"


def video_codec(path: Path) -> str | None:
    """The codec of a file's first video stream, or None if ffprobe cannot say."""
    try:
        proc = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "v:0",
                "-show_entries", "stream=codec_name",
                "-of", "csv=p=0",
                str(path),
            ],
            capture_output=True,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.decode(errors="replace").strip() or None


def ensure_h264(meme_id: int) -> bool:
    """Re-encode the download to h264 unless it already is.

    Instagram serves VP9 and nothing else, so the format preference for h264
    has nothing to pick and the file lands in a codec Safari and iOS refuse,
    which is a black rectangle during the session with nothing in the console
    to explain it.  These are a few seconds of phone video, so re-encoding
    costs a moment and buys a file every browser plays.

    Returns True when the file is h264 afterwards.  A failure here is not
    fatal: the original stays, and most browsers still play it.
    """
    video = media_path(meme_id)
    if not video.exists():
        return False

    codec = video_codec(video)
    if codec is None:
        print(f"[DL] codec unknown, leaving as is [meme={meme_id}]")
        return False
    if codec == "h264":
        return True

    tmp = video.with_suffix(".h264.mp4")
    print(f"[DL] re-encoding {codec} -> h264 [meme={meme_id}]")
    try:
        proc = subprocess.run(
            [
                "ffmpeg", "-y", "-loglevel", "error",
                "-i", str(video),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-pix_fmt", "yuv420p",      # 10-bit source would not play either
                "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart",  # the player can start before the end arrives
                str(tmp),
            ],
            capture_output=True,
            timeout=300,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        tmp.unlink(missing_ok=True)
        print(f"[DL] re-encode failed [meme={meme_id}]: {exc}")
        return False

    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        err = proc.stderr.decode(errors="replace").strip()[:200]
        print(f"[DL] re-encode failed [meme={meme_id}]: {err}")
        return False

    tmp.replace(video)
    print(f"[DL] re-encoded to h264 [meme={meme_id}], {video.stat().st_size // 1024} KB")
    return True


def extract_poster(meme_id: int) -> bool:
    """Grab a still from the downloaded video to use as its thumbnail.

    We used to ask TikTok's oEmbed endpoint for a thumbnail at render time.
    It now answers 200 with no thumbnail_url at all, and the signed CDN links
    yt-dlp reports expire after a few months, so both leave the ranking and
    the playoff showing identical placeholder icons.  A frame of our own
    never expires and needs nobody else to be up.
    """
    video = media_path(meme_id)
    poster = poster_path(meme_id)
    if not video.exists():
        return False
    if poster.exists():
        return True

    # One second in, to skip the black frame many TikToks open on; videos
    # shorter than that fall back to the very first frame.
    for seek in ("00:00:01", "00:00:00"):
        try:
            proc = subprocess.run(
                [
                    "ffmpeg", "-y", "-loglevel", "error",
                    "-ss", seek, "-i", str(video),
                    "-frames:v", "1",
                    "-vf", "scale=360:-2",
                    "-q:v", "6",
                    str(poster),
                ],
                capture_output=True,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"[DL] poster failed [meme={meme_id}]: {exc}")
            return False
        if proc.returncode == 0 and poster.exists() and poster.stat().st_size > 0:
            return True
        poster.unlink(missing_ok=True)

    print(f"[DL] poster failed [meme={meme_id}]: ffmpeg produced no frame")
    return False


def download_and_update(meme_id: int, url: str) -> None:
    """Download *url* and update MediaCache. Runs in a background thread."""
    from app.models import MediaCache

    print(f"[DL] Starting download: meme={meme_id}, url={url}")

    out = media_path(meme_id)
    out.parent.mkdir(parents=True, exist_ok=True)

    db = SessionLocal()
    try:
        cache = db.query(MediaCache).filter_by(meme_id=meme_id).first()
        if not cache:
            return

        if out.exists():
            cache.status = "ready"
            db.commit()
            return

        # Register as active immediately — shows in stats during URL extraction
        # and semaphore wait, not just during data transfer.
        with _progress_lock:
            _download_progress[meme_id] = {"downloaded": 0, "total": 0, "speed": 0.0}

        meta = _run_ytdlp(out, url, meme_id)

        # Re-fetch — session may have been deleted while downloading
        cache = db.query(MediaCache).filter_by(meme_id=meme_id).first()
        if not cache:
            if out.exists():
                out.unlink(missing_ok=True)
            return

        if out.exists():
            cache.status = "ready"
            if meta:
                import json
                cache.dl_metadata = json.dumps(meta, ensure_ascii=True)
            ensure_h264(meme_id)
            extract_poster(meme_id)
        else:
            # No file produced — if we got metadata the extraction ran but yielded
            # no downloadable video (e.g. image/slideshow post); otherwise it failed.
            if meta:
                cache.status = "slideshow"
                cache.error = None
                print(f"[DL] Detected slideshow (no output file) [meme={meme_id}]")
            else:
                cache.status = "failed"
                cache.error = "yt-dlp produced no output file"
                print(f"[DL] yt-dlp no output [meme={meme_id}]")

        # Update meme thumbnail if we extracted one
        if meta and meta.get("thumbnail"):
            from app.models import Meme
            meme = db.query(Meme).filter_by(id=meme_id).first()
            if meme and not meme.thumbnail_url:
                meme.thumbnail_url = meta["thumbnail"]

        db.commit()

    except _SlideshowError:
        # TikTok image/slideshow post — no video to download; frontend uses iframe
        print(f"[DL] Slideshow detected [meme={meme_id}], marking as slideshow")
        try:
            cache = db.query(MediaCache).filter_by(meme_id=meme_id).first()
            if cache:
                cache.status = "slideshow"
                cache.error = None
                db.commit()
        except Exception:
            pass

    except Exception as exc:
        error_msg = str(exc)[:500]
        print(f"[DL] yt-dlp failed [meme={meme_id}]: {error_msg}")
        try:
            cache = db.query(MediaCache).filter_by(meme_id=meme_id).first()
            if cache:
                cache.status = "failed"
                cache.error = error_msg
                db.commit()
        except Exception:
            pass
    finally:
        with _progress_lock:
            _download_progress.pop(meme_id, None)
        db.close()


_META_FIELDS = (
    "uploader", "uploader_id", "uploader_url",
    "like_count", "comment_count", "view_count",
    "duration", "title", "description", "thumbnail",
)


class _SlideshowError(Exception):
    """Raised when yt-dlp detects a TikTok image/slideshow post (no video stream)."""


def _is_slideshow(ie: dict) -> bool:
    """Return True if the extracted info represents an image slideshow, not a video."""
    if not ie:
        return False

    # Playlist of images → slideshow
    if ie.get("_type") == "playlist":
        entries = ie.get("entries") or []
        if entries and all(
            e.get("ext") in ("jpeg", "jpg", "png", "webp") or not e.get("formats")
            for e in entries
            if e
        ):
            print(f"[DL] Detected slideshow via _type=playlist")
            return True

    # Single info entry with images list but no playable video formats
    if ie.get("images") and not ie.get("formats"):
        print(f"[DL] Detected slideshow via images field without formats")
        return True

    # yt-dlp marks these as "photos" or "images" in some extractors
    if ie.get("webpage_url_basename") == "photo":
        print(f"[DL] Detected slideshow via webpage_url_basename=photo")
        return True

    # TikTok carousel: has entries but all are images (no video format)
    entries = ie.get("entries") or []
    if entries and all(not e.get("formats") for e in entries if e):
        print(f"[DL] Detected slideshow via entries without video formats")
        return True

    # Check if there are no formats at all (typical for image-only posts)
    formats = ie.get("formats") or []
    if not formats and ie.get("ext") not in ("mp4", "webm", "mkv", "avi"):
        print(f"[DL] Detected slideshow via no formats and non-video ext: {ie.get('ext')}")
        return True

    return False


def _run_ytdlp(out: Path, url: str, meme_id: int) -> dict:
    """Run yt-dlp via its Python API.  Returns extracted metadata dict (may be empty).
    Raises _SlideshowError if detected as TikTok image post.
    """
    print(f"[DL] _run_ytdlp starting: {url}")
    try:
        import yt_dlp
    except ImportError:
        raise RuntimeError("yt-dlp not installed in this environment")

    meta: dict = {}
    with _DL_SEMAPHORE:
        print(f"[DL] Entered semaphore for {meme_id}, starting YoutubeDL...")
        ydl_opts = {
            "outtmpl": str(out),
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
            # [height<=480] never matched: these videos are portrait, so height is
            # the long side (1024, 1280, 1920) and every format fell through to
            # /best — which fetched 1080p. "res" is yt-dlp's smallest dimension,
            # so it caps correctly whichever way the video is turned.
            #
            # h264 is preferred over TikTok's smaller h265: Chrome only plays h265
            # where the machine decodes it in hardware, and a participant whose
            # does not just sees a black frame, with nothing in the logs to say so.
            "format": (
                "bestvideo[vcodec^=h264]+bestaudio/best[vcodec^=h264]"
                "/bestvideo+bestaudio/best"
            ),
            "format_sort": ["res:540"],
            "merge_output_format": "mp4",
            "socket_timeout": 15,
            "retries": 2,
            "fragment_retries": 2,
            "concurrent_fragment_downloads": 4,
            "nopart": True,
            "progress_hooks": [_make_progress_hook(meme_id)],
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                print(f"[DL] Calling extract_info for {url}")
                ie = ydl.extract_info(url, download=True)
                print(f"[DL] extract_info done, got result: {ie is not None}")
                if ie:
                    # Check for slideshow (image post with no video)
                    if _is_slideshow(ie):
                        print(f"[DL] Detected slideshow for {meme_id}, marking as slideshow")
                        raise _SlideshowError()
                    meta = {k: ie[k] for k in _META_FIELDS if ie.get(k) is not None}
                    print(f"[DL] Extracted metadata for {meme_id}: {list(meta.keys())}")
                else:
                    print(f"[DL] extract_info returned None for {meme_id}")
        except _SlideshowError:
            raise
        except Exception as e:
            error_str = str(e).lower()
            # A post with nothing to download is not a failure: it is a photo
            # post, and the frontend has an iframe for it.  TikTok says
            # "image"/"photo"/"slideshow"; Instagram says "there is no video in
            # this post" and Twitter "no video could be found in this tweet".
            if (
                "image" in error_str
                or "slideshow" in error_str
                or "photo" in error_str
                or "no video in this post" in error_str      # Instagram
                or "no video could be found" in error_str     # Twitter/X
            ):
                print(f"[DL] Detected slideshow error for {meme_id}: {e}")
                raise _SlideshowError()
            print(f"[DL] ERROR in YoutubeDL: {e}")
            raise
        print(f"[DL] _run_ytdlp completed for {meme_id}, meta keys: {list(meta.keys())}")
    return meta


def delete_meme_media(meme_id: int) -> None:
    """Drop the video for a reviewed meme, keeping its poster.

    The ranking and the playoff are drawn *after* the session is finished,
    so deleting the poster here would blank out the very screen that sums
    the night up.  A poster is a few tens of KB against a few MB of video.
    """
    media_path(meme_id).unlink(missing_ok=True)


def delete_meme_files(meme_id: int) -> None:
    """Drop everything for a meme that no longer exists."""
    media_path(meme_id).unlink(missing_ok=True)
    poster_path(meme_id).unlink(missing_ok=True)


def ensure_media_row(db, meme) -> bool:
    """Create the pending MediaCache row for *meme* if it needs one.

    Returns True when the caller should schedule a download. The caller owns
    the commit, so a batch import can create every row in one transaction.
    """
    from app.models import MediaCache

    if not is_downloadable(str(meme.url)):
        return False
    if db.query(MediaCache).filter_by(meme_id=meme.id).first():
        return False
    db.add(MediaCache(meme_id=meme.id, status="pending"))
    return True
