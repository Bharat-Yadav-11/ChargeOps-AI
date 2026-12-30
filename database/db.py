from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3

INDIA = timezone(timedelta(hours=5, minutes=30), "Asia/Kolkata")


def now_india() -> datetime:
    return datetime.now(INDIA)


def connect(path: str | Path = ":memory:") -> sqlite3.Connection:
    db = sqlite3.connect(path, isolation_level=None, timeout=2, check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def initialize(db: sqlite3.Connection) -> None:
    db.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))


@contextmanager
def transaction(db: sqlite3.Connection):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise
