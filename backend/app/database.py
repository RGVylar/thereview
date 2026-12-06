from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import settings

if settings.database_url.startswith("sqlite"):
    connect_args = {"check_same_thread": False}
else:
    # The production database is SQL_ASCII. Without this, psycopg2 picks the
    # "ascii" codec for the connection and every statement carrying a non-ASCII
    # character (an accent in a session name) dies with UnicodeEncodeError.
    # SQL_ASCII performs no conversion, so the UTF-8 bytes we send are stored
    # and returned verbatim.
    connect_args = {"client_encoding": "utf8"}
engine = create_engine(settings.database_url, connect_args=connect_args)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


class Base(DeclarativeBase):
    pass


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
