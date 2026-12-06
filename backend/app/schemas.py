from datetime import datetime

from pydantic import BaseModel, HttpUrl


# ── Auth ──────────────────────────────────────────────────────────────────────
class Token(BaseModel):
    access_token: str
    token_type: str = "bearer"


# ── User ──────────────────────────────────────────────────────────────────────
class UserCreate(BaseModel):
    username: str
    display_name: str
    password: str


class UserLogin(BaseModel):
    username: str
    password: str


class UserOut(BaseModel):
    id: int
    username: str
    display_name: str
    created_at: datetime

    model_config = {"from_attributes": True}


# ── Meme ──────────────────────────────────────────────────────────────────────
class MemeCreate(BaseModel):
    url: HttpUrl


class MemeOut(BaseModel):
    id: int
    url: str
    user_id: int
    reviewed_at: datetime | None
    created_at: datetime
    title: str | None = None          # from the yt-dlp metadata we already store
    uploader: str | None = None
    has_poster: bool = False          # a still we cut ourselves; also means "downloaded"
    media_status: str | None = None   # pending | ready | failed | slideshow | None

    model_config = {"from_attributes": True}


class MemeStats(BaseModel):
    """Counts for the collection's stat cards, over the whole collection."""

    total: int
    pending: int
    reviewed: int
    since_count: int = 0   # added at or after the `since` the caller asked about
    # Unreviewed, but the download failed, so no session will ever pick them
    # up.  Counted apart from `pending` or they would sit in that number for
    # good, waiting for a review that cannot happen.
    broken: int = 0


class MemeList(BaseModel):
    items: list[MemeOut]
    total: int
    page: int
    per_page: int

    model_config = {"from_attributes": True}


class DeadCheckRequest(BaseModel):
    urls: list[str]


class DeadCheckResponse(BaseModel):
    dead: list[str]


class MemeBatchCreate(BaseModel):
    urls: list[HttpUrl]


class MemeBatchResult(BaseModel):
    imported: int
    skipped: int
    failed: int


# ── Session ───────────────────────────────────────────────────────────────────
class SessionCreate(BaseModel):
    name: str
    user_ids: list[int]
    meme_limit: int | None = None
    mix_mode: str = "shuffle"  # "shuffle" | "batched"
    # Kept so old rows and clients still validate.  Nothing reads it any more:
    # a session advances when everyone has voted the meme, and "Siguiente"
    # moves the room on at once.
    advance_mode: str = "vote"
    is_test: bool = False  # dry run: no memes are consumed


class SessionMemeOut(BaseModel):
    id: int
    meme_id: int
    position: int
    extra_count: int = 0  # number of extra submitters beyond the first
    meme: MemeOut

    model_config = {"from_attributes": True}


class SessionOut(BaseModel):
    id: int
    name: str
    status: str
    created_by: int
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    meme_limit: int | None = None
    mix_mode: str = "shuffle"
    advance_mode: str = "vote"
    is_test: bool = False
    participants: list[UserOut]
    meme_count: int

    model_config = {"from_attributes": True}


class SessionDetail(BaseModel):
    id: int
    name: str
    status: str
    created_by: int
    created_at: datetime
    started_at: datetime | None = None
    finished_at: datetime | None = None
    meme_limit: int | None = None
    mix_mode: str = "shuffle"
    advance_mode: str = "vote"
    is_test: bool = False
    participants: list[UserOut]
    session_memes: list[SessionMemeOut]

    model_config = {"from_attributes": True}

    model_config = {"from_attributes": True}


# ── Vote ──────────────────────────────────────────────────────────────────────
class VoteCreate(BaseModel):
    meme_id: int
    value: int


class VoteOut(BaseModel):
    id: int
    user_id: int
    meme_id: int
    session_id: int
    value: int
    created_at: datetime

    model_config = {"from_attributes": True}


class RankingEntry(BaseModel):
    meme_id: int
    url: str
    submitted_by: str
    total_score: int
    vote_count: int
    thumbnail_url: str | None = None
    has_poster: bool = False


class RankingPage(BaseModel):
    """A slice of the ranking, plus how much it was sliced out of."""

    entries: list[RankingEntry]
    # Memes with at least one vote, downloads that failed left out.  The page
    # only ever holds the top and bottom few, so counting what came back would
    # answer "how many did we rank?" with the size of the slice.
    ranked_count: int
