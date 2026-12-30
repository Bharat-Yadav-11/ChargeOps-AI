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
    initialize_escalations(db)


def initialize_escalations(db: sqlite3.Connection) -> None:
    escalation_schema = Path(__file__).with_name("escalations.sql").read_text(encoding="utf-8")
    with transaction(db):
        columns = {row[1] for row in db.execute("PRAGMA table_info(escalation_tickets)")}
        legacy = bool(columns) and "review_requested_at" not in columns
        if legacy:
            db.execute("ALTER TABLE escalation_tickets RENAME TO escalation_tickets_legacy")
        db.execute(escalation_schema)
        if legacy:
            db.execute("""INSERT INTO escalation_tickets
                          (id, session_id, priority, reason, summary, status, created_at, idempotency_key)
                          SELECT id, session_id, priority, reason, summary, status, created_at, idempotency_key
                          FROM escalation_tickets_legacy""")
            db.execute("DROP TABLE escalation_tickets_legacy")


@contextmanager
def transaction(db: sqlite3.Connection):
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
        db.commit()
    except BaseException:
        db.rollback()
        raise
