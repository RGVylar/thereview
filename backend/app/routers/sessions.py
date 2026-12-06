import json
import random
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import func
from sqlalchemy.orm import Session as DBSession, joinedload

from app.auth import get_current_user
from app.database import get_db
from app.downloader import delete_meme_media, download_and_update, ensure_media_row, get_session_progress, media_path
from app.models import (
    MediaCache,
    MediaStatus,
    Meme,
    Session,
    SessionMeme,
    SessionStatus,
    SessionUser,
    SuperFavorite,
    User,
)
from app.schemas import SessionCreate, SessionDetail, SessionOut

router = APIRouter(prefix="/api/sessions", tags=["sessions"])


# ── Helpers ──────────────────────────────────────────────────────────────────

def _user_from_session_user(su: SessionUser):
    from app.schemas import UserOut
    return UserOut.model_validate(su.user)


def _session_to_out(session: Session, meme_count: int) -> SessionOut:
    return SessionOut(
        id=session.id,
        name=session.name,
        status=session.status.value,
        created_by=session.created_by,
        created_at=session.created_at,
        started_at=session.started_at,
        finished_at=session.finished_at,
        meme_limit=session.meme_limit,
        mix_mode=session.mix_mode,
        advance_mode=session.advance_mode,
        is_test=session.is_test,
        participants=[_user_from_session_user(p) for p in session.participants],
        meme_count=meme_count,
    )


def _get_session_or_404(session_id: int, db: DBSession) -> Session:
    s = db.query(Session).filter(Session.id == session_id).first()
    if not s:
        raise HTTPException(status_code=404, detail="Session not found")
    return s


def _assert_participant(session: Session, user_id: int):
    ids = [p.user_id for p in session.participants]
    if user_id not in ids:
        raise HTTPException(status_code=403, detail="Not a participant")


# ── Create ────────────────────────────────────────────────────────────────────

@router.post("", response_model=SessionOut, status_code=status.HTTP_201_CREATED)
def create_session(
    body: SessionCreate,
    background_tasks: BackgroundTasks,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    user_ids = list(set(body.user_ids) | {current_user.id})

    users = db.query(User).filter(User.id.in_(user_ids)).all()
    if len(users) != len(user_ids):
        raise HTTPException(status_code=400, detail="One or more user IDs are invalid")

    # Meme IDs already locked in an active/pending session. Test sessions are
    # not real plans to watch anything, so they neither claim memes nor respect
    # a claim: you can rehearse on whatever is in the pool without stopping the
    # others from reviewing it for real tonight.
    from sqlalchemy import select
    locked_meme_ids = [] if body.is_test else db.scalars(
        select(SessionMeme.meme_id)
        .join(Session, Session.id == SessionMeme.session_id)
        .where(
            Session.status.in_([SessionStatus.PENDING, SessionStatus.ACTIVE]),
            Session.is_test.is_(False),
        )
    ).all()

    # A download that failed never plays: it puts an error where the video
    # should be, the room scores the error, and that is what the bottom of the
    # last ranking turned out to be made of.  They stay in the collection,
    # unreviewed, but they do not go into a session.
    failed_meme_ids = (
        db.query(MediaCache.meme_id)
        .filter(MediaCache.status == MediaStatus.FAILED.value)
        .scalar_subquery()
    )

    memes = (
        db.query(Meme)
        .filter(
            Meme.user_id.in_(user_ids),
            Meme.reviewed_at.is_(None),
            Meme.id.notin_(failed_meme_ids),
            Meme.id.notin_(locked_meme_ids) if locked_meme_ids else True,
        )
        .all()
    )
    if not memes:
        raise HTTPException(status_code=400, detail="No pending memes for selected users")

    mix_mode = body.mix_mode or "shuffle"
    if mix_mode == "batched":
        from collections import defaultdict
        by_user: dict = defaultdict(list)
        for m in memes:
            by_user[m.user_id].append(m)
        for uid_memes in by_user.values():
            random.shuffle(uid_memes)
        ordered = []
        for uid in user_ids:
            ordered.extend(by_user.get(uid, []))
        memes = ordered
    else:
        random.shuffle(memes)

    if body.meme_limit and body.meme_limit > 0:
        memes = memes[: body.meme_limit]

    if not memes:
        raise HTTPException(status_code=400, detail="No pending memes for selected users")

    # Deduplicate by URL: keep one representative per URL, track extra submitters
    from collections import defaultdict
    url_count: dict[str, int] = defaultdict(int)
    for m in memes:
        url_count[str(m.url)] += 1
    seen_urls: set[str] = set()
    deduped: list = []
    for m in memes:
        url = str(m.url)
        if url not in seen_urls:
            seen_urls.add(url)
            deduped.append(m)
    memes = deduped

    session = Session(
        name=body.name,
        created_by=current_user.id,
        status=SessionStatus.PENDING,
        meme_limit=body.meme_limit,
        mix_mode=mix_mode,
        advance_mode=body.advance_mode or "vote",
        is_test=body.is_test,
    )
    db.add(session)
    db.flush()

    for uid in user_ids:
        db.add(SessionUser(session_id=session.id, user_id=uid))

    for idx, meme in enumerate(memes):
        extra = url_count[str(meme.url)] - 1  # submitters beyond the first
        db.add(SessionMeme(session_id=session.id, meme_id=meme.id, position=idx, extra_count=extra))

    # Memes are downloaded when they are added, so normally everything is
    # already local by now. Cover the ones that predate that (or whose row was
    # never created) so a session never starts with nothing to play.
    missing = [m for m in memes if ensure_media_row(db, m)]

    db.commit()
    db.refresh(session)

    for meme in missing:
        background_tasks.add_task(download_and_update, meme.id, str(meme.url))

    return _session_to_out(session, len(memes))


# ── Superfavorites ────────────────────────────────────────────────────────────

@router.get("/superfavorites")
def list_superfavorites(
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return the most recent super-favorites (shown during session loading)."""
    sfavs = (
        db.query(SuperFavorite)
        .join(Meme, Meme.id == SuperFavorite.meme_id)
        .join(Session, Session.id == SuperFavorite.session_id)
        .filter(Session.is_test.is_(False))  # rehearsals do not make favourites
        .order_by(SuperFavorite.created_at.desc())
        .limit(30)
        .all()
    )
    return [
        {"meme_id": s.meme_id, "url": str(s.meme.url), "created_at": s.created_at.isoformat()}
        for s in sfavs
    ]


# ── List ──────────────────────────────────────────────────────────────────────

@router.get("/invite-count")
def get_invite_count(
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Lightweight endpoint: count pending sessions where the user is a participant but not the creator."""
    count = (
        db.query(func.count(Session.id))
        .join(SessionUser, SessionUser.session_id == Session.id)
        .filter(
            SessionUser.user_id == current_user.id,
            Session.status == SessionStatus.PENDING,
            Session.created_by != current_user.id,
        )
        .scalar()
    )
    return {"count": count or 0}


@router.get("", response_model=list[SessionOut])
def list_sessions(
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # Single query: sessions + participants + meme counts via subquery
    meme_count_sub = (
        db.query(SessionMeme.session_id, func.count(SessionMeme.id).label("cnt"))
        .group_by(SessionMeme.session_id)
        .subquery()
    )
    rows = (
        db.query(Session, func.coalesce(meme_count_sub.c.cnt, 0))
        .join(SessionUser, SessionUser.session_id == Session.id)
        .outerjoin(meme_count_sub, meme_count_sub.c.session_id == Session.id)
        .filter(SessionUser.user_id == current_user.id)
        .options(joinedload(Session.participants).joinedload(SessionUser.user))
        .order_by(Session.created_at.desc())
        .all()
    )
    return [_session_to_out(s, cnt) for s, cnt in rows]


# ── Get ───────────────────────────────────────────────────────────────────────

@router.get("/{session_id}", response_model=SessionDetail)
def get_session(
    session_id: int,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session = (
        db.query(Session)
        .options(
            joinedload(Session.participants).joinedload(SessionUser.user),
            joinedload(Session.session_memes).joinedload(SessionMeme.meme),
        )
        .filter(Session.id == session_id)
        .first()
    )
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    _assert_participant(session, current_user.id)

    return SessionDetail(
        id=session.id,
        name=session.name,
        status=session.status.value,
        created_by=session.created_by,
        created_at=session.created_at,
        started_at=session.started_at,
        finished_at=session.finished_at,
        meme_limit=session.meme_limit,
        mix_mode=session.mix_mode,
        advance_mode=session.advance_mode,
        is_test=session.is_test,
        participants=[_user_from_session_user(p) for p in session.participants],
        session_memes=sorted(session.session_memes, key=lambda sm: sm.position),
    )


# ── Start ─────────────────────────────────────────────────────────────────────

@router.post("/{session_id}/start", response_model=SessionDetail)
def start_session(
    session_id: int,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session = _get_session_or_404(session_id, db)
    if session.status != SessionStatus.PENDING:
        raise HTTPException(status_code=400, detail="Session already started/finished")

    session.status = SessionStatus.ACTIVE
    session.started_at = datetime.now(timezone.utc)
    db.commit()

    return get_session(session_id, db, current_user)


# ── Finish ────────────────────────────────────────────────────────────────────

@router.post("/{session_id}/finish", response_model=SessionDetail)
def finish_session(
    session_id: int,
    background_tasks: BackgroundTasks,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session = _get_session_or_404(session_id, db)
    if session.status != SessionStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="Session is not active")

    # Mark only the memes that were actually viewed (positions 0..current_position)
    viewed_meme_ids = [
        sm.meme_id
        for sm in db.query(SessionMeme)
        .filter(
            SessionMeme.session_id == session_id,
            SessionMeme.position <= session.current_position,
        )
        .all()
    ]
    # A test run is a rehearsal: the memes stay unreviewed and keep their
    # downloads, so the same ones can be used again straight away.
    if viewed_meme_ids and not session.is_test:
        now = datetime.now(timezone.utc)
        # Get the URLs of viewed memes so we can also mark duplicate submissions
        # (same URL saved by different participants) that were deduplicated at creation.
        viewed_urls = [
            str(m.url)
            for m in db.query(Meme.url).filter(Meme.id.in_(viewed_meme_ids)).all()
        ]
        participant_ids = [p.user_id for p in session.participants]
        db.query(Meme).filter(
            Meme.url.in_(viewed_urls),
            Meme.user_id.in_(participant_ids),
        ).update({"reviewed_at": now}, synchronize_session="fetch")

    session.status = SessionStatus.FINISHED
    session.finished_at = datetime.now(timezone.utc)
    db.commit()

    # A reviewed meme will never be shown again, so its download can go.
    if not session.is_test:
        for meme_id in viewed_meme_ids:
            background_tasks.add_task(delete_meme_media, meme_id)

    return get_session(session_id, db, current_user)


# ── Delete ────────────────────────────────────────────────────────────────────

@router.delete("/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_session(
    session_id: int,
    background_tasks: BackgroundTasks,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session = _get_session_or_404(session_id, db)
    if session.created_by != current_user.id:
        raise HTTPException(status_code=403, detail="Only the creator can delete a session")
    db.delete(session)
    db.commit()
    # No media cleanup here: deleting a session returns its memes to the pool,
    # and their downloads stay valid for whatever session picks them up next.
    return None


# ── Media status ──────────────────────────────────────────────────────────────

@router.get("/{session_id}/media")
def get_media_status(
    session_id: int,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """Return download status for all downloadable memes in the session.
    Returns {meme_id: "pending"|"ready"|"failed"}.
    """
    session = _get_session_or_404(session_id, db)
    _assert_participant(session, current_user.id)

    rows = (
        db.query(MediaCache)
        .join(SessionMeme, SessionMeme.meme_id == MediaCache.meme_id)
        .filter(SessionMeme.session_id == session_id)
        .all()
    )
    result: dict = {}
    for r in rows:
        entry: dict = {"status": r.status}
        if r.dl_metadata:
            try:
                entry["meta"] = json.loads(r.dl_metadata)
            except Exception:
                pass
        result[str(r.meme_id)] = entry
    progress = get_session_progress([r.meme_id for r in rows])
    if progress:
        result["_progress"] = progress
    return result


# ── Media streaming ───────────────────────────────────────────────────────────

@router.get("/{session_id}/media/{meme_id}")
def stream_media(
    session_id: int,
    meme_id: int,
    token: str = Query(...),
    db: DBSession = Depends(get_db),
):
    """Stream the downloaded video file.
    Auth via ?token= query param so <video src="..."> works without JS headers.
    """
    from app.auth import get_current_user as _gcr
    from fastapi.security import OAuth2PasswordBearer
    from jose import JWTError, jwt
    from app.config import settings

    # Validate token manually (can't use Depends here because token is in query)
    try:
        payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
        user_id = int(payload["sub"])
    except (JWTError, KeyError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid token")

    session = _get_session_or_404(session_id, db)
    participant_ids = [p.user_id for p in session.participants]
    if user_id not in participant_ids:
        raise HTTPException(status_code=403, detail="Not a participant")

    cache = (
        db.query(MediaCache)
        .filter_by(meme_id=meme_id)
        .first()
    )
    if not cache or cache.status != "ready":
        raise HTTPException(status_code=404, detail="Media not ready")

    path = media_path(meme_id)
    if not path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(
        path=str(path),
        media_type="video/mp4",
        filename=f"{meme_id}.mp4",
    )
