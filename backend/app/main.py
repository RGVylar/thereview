import asyncio
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.database import Base, engine
from app.routers import emotes, memes, sessions, users, votes, ws

Base.metadata.create_all(bind=engine)

# SQLite dev: add new columns to existing tables if missing
from app.database import engine as _engine
with _engine.connect() as _conn:
    try:
        _conn.execute(__import__('sqlalchemy').text(
            "ALTER TABLE sessions ADD COLUMN advance_mode VARCHAR(20) NOT NULL DEFAULT 'vote'"
        ))
        _conn.commit()
    except Exception:
        pass  # column already exists


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Re-queue any downloads that were pending when the server last shut down
    _requeue_pending_downloads()
    # Videos downloaded before posters existed have none; cut them in the
    # background so a restart is never held up by ffmpeg.
    threading.Thread(target=_backfill_posters, daemon=True).start()
    yield


def _backfill_posters():
    """Cut a poster for any downloaded video that does not have one yet.

    Idempotent, so it doubles as the backfill for the library that predates
    poster generation and as a repair pass if ffmpeg ever failed mid-run.
    """
    from app.downloader import MEDIA_ROOT, extract_poster

    if not MEDIA_ROOT.exists():
        return
    missing = [
        int(path.stem)
        for path in MEDIA_ROOT.glob("*.mp4")
        if path.stem.isdigit() and not path.with_suffix(".jpg").exists()
    ]
    if not missing:
        return
    print(f"[DL] Cutting {len(missing)} missing posters")
    done = sum(1 for meme_id in missing if extract_poster(meme_id))
    print(f"[DL] Posters ready: {done}/{len(missing)}")


def _requeue_pending_downloads():
    """At startup, find any media_cache rows still in 'pending' and restart their downloads."""
    from app.database import SessionLocal
    from app.models import MediaCache, Meme
    from app.downloader import download_and_update

    db = SessionLocal()
    try:
        pending = db.query(MediaCache).filter(MediaCache.status == "pending").all()
        if not pending:
            return
        print(f"[DL] Re-queuing {len(pending)} pending downloads from previous run")
        for cache in pending:
            meme = db.query(Meme).filter(Meme.id == cache.meme_id).first()
            if not meme:
                continue
            asyncio.get_event_loop().run_in_executor(
                None, download_and_update, cache.meme_id, str(meme.url)
            )
    finally:
        db.close()


app = FastAPI(title="The Review", version="0.1.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # restrict in production
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(users.router)
app.include_router(memes.router)
app.include_router(sessions.router)
app.include_router(votes.router)
app.include_router(emotes.router)
app.include_router(ws.router)


@app.get("/health")
def health():
    return {"status": "ok"}
