from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session as DBSession

from app.auth import get_current_user
from app.database import get_db
from app.models import (
    MediaCache,
    MediaStatus,
    Meme,
    Session,
    SessionMeme,
    SessionStatus,
    SessionUser,
    User,
    Vote,
)
from app.schemas import RankingEntry, RankingPage, VoteCreate, VoteOut
from app.downloader import poster_path
from app.thumbnails import batch_embed_thumbnails

router = APIRouter(prefix="/api/sessions/{session_id}/votes", tags=["votes"])


@router.post("", response_model=VoteOut, status_code=status.HTTP_201_CREATED)
def cast_vote(
    session_id: int,
    body: VoteCreate,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    session = db.query(Session).filter(Session.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    if session.status != SessionStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="Session is not active")

    # Check participant
    is_participant = (
        db.query(SessionUser)
        .filter(
            SessionUser.session_id == session_id,
            SessionUser.user_id == current_user.id,
        )
        .first()
    )
    if not is_participant:
        raise HTTPException(status_code=403, detail="Not a participant")

    # Check meme is in session
    session_meme = (
        db.query(SessionMeme)
        .filter(
            SessionMeme.session_id == session_id,
            SessionMeme.meme_id == body.meme_id,
        )
        .first()
    )
    if not session_meme:
        raise HTTPException(
            status_code=400, detail="Meme is not part of this session"
        )

    # Check duplicate vote
    existing = (
        db.query(Vote)
        .filter(
            Vote.user_id == current_user.id,
            Vote.meme_id == body.meme_id,
            Vote.session_id == session_id,
        )
        .first()
    )
    if existing:
        # Update vote
        existing.value = body.value
        db.commit()
        db.refresh(existing)
        return existing

    vote = Vote(
        user_id=current_user.id,
        meme_id=body.meme_id,
        session_id=session_id,
        value=body.value,
    )
    db.add(vote)
    db.commit()
    db.refresh(vote)
    return vote


@router.get("", response_model=list[VoteOut])
def list_votes(
    session_id: int,
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    return (
        db.query(Vote).filter(Vote.session_id == session_id).all()
    )


@router.get("/ranking", response_model=RankingPage)
def get_ranking(
    session_id: int,
    top: int = Query(default=5, ge=0, le=50),
    bottom: int = Query(default=5, ge=0, le=50),
    db: DBSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # A meme whose download failed never played: everyone stared at an error
    # where the video should have been, so whatever it scored says nothing
    # about the meme.  Those scores are what filled the bottom of the board,
    # so they are out of the ranking entirely, not just hidden.
    failed_meme_ids = (
        db.query(MediaCache.meme_id)
        .filter(MediaCache.status == MediaStatus.FAILED.value)
        .scalar_subquery()
    )

    results = (
        db.query(
            Meme.id.label("meme_id"),
            Meme.url,
            Meme.thumbnail_url,
            User.display_name.label("submitted_by"),
            func.coalesce(func.sum(Vote.value), 0).label("total_score"),
            func.count(Vote.id).label("vote_count"),
        )
        .join(SessionMeme, SessionMeme.meme_id == Meme.id)
        .join(User, User.id == Meme.user_id)
        .outerjoin(
            Vote, (Vote.meme_id == Meme.id) & (Vote.session_id == session_id)
        )
        .filter(SessionMeme.session_id == session_id)
        .filter(Meme.id.notin_(failed_meme_ids))
        .group_by(Meme.id, Meme.url, Meme.thumbnail_url, User.display_name)
        .having(func.count(Vote.id) > 0)  # exclude memes nobody voted on
        .order_by(func.coalesce(func.sum(Vote.value), 0).desc())
        .all()
    )

    # If top/bottom requested, return only those slices (avoids thumbnail
    # fetches for hundreds of memes we'll never display).
    if top > 0 or bottom > 0:
        top_rows = results[:top] if top > 0 else []
        # Avoid duplicates if top and bottom overlap
        top_ids = {r.meme_id for r in top_rows}
        bottom_rows = [r for r in results[-bottom:] if r.meme_id not in top_ids] if bottom > 0 else []
        selected = top_rows + bottom_rows
    else:
        selected = results

    # Prefer the still we cut from our own copy of the video: it is already on
    # disk, it loads instantly and it never expires.  TikTok's oEmbed stopped
    # returning thumbnail_url altogether and its signed CDN links 403 after a
    # few months, so asking the network first is what left the playoff showing
    # two identical placeholders.
    posters = {r.meme_id: poster_path(r.meme_id).exists() for r in selected}

    needs_lookup = [
        r.url for r in selected if not posters[r.meme_id] and not r.thumbnail_url
    ]
    thumbs = batch_embed_thumbnails(needs_lookup) if needs_lookup else {}

    return RankingPage(
        ranked_count=len(results),
        entries=[
            RankingEntry(
                meme_id=r.meme_id,
                url=r.url,
                submitted_by=r.submitted_by,
                total_score=r.total_score,
                vote_count=r.vote_count,
                has_poster=posters[r.meme_id],
                thumbnail_url=r.thumbnail_url or thumbs.get(r.url),
            )
            for r in selected
        ],
    )
