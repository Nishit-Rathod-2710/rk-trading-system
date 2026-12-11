"""Database engine and session factory (SQLite, WAL mode).

Schema: ``create_all`` makes missing tables. Columns added to an existing table later are listed in
``ADDED_COLUMNS`` and added at startup with ``ALTER TABLE ... ADD COLUMN`` when an older database lacks them.
That step is idempotent (it checks ``PRAGMA table_info`` first) and only ever adds nullable columns: it never
drops, renames or rewrites data, so existing rows keep their values and get NULL in the new columns.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from fxbot.storage.models import Base

# (table, column, SQLite type) added after the first release. Nullable, no default: old rows read as NULL.
ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("trades", "swap", "FLOAT"),
    ("trades", "commission", "FLOAT"),
    ("trades", "account_login", "INTEGER"),
    ("trades", "strategy", "VARCHAR(16)"),
)


def migrate(engine: Engine) -> list[str]:
    """Add any ``ADDED_COLUMNS`` the database does not have yet. Returns ``table.column`` for each one added."""
    added = []
    with engine.begin() as conn:
        for table, column, sql_type in ADDED_COLUMNS:
            existing = {row[1] for row in conn.execute(text(f"PRAGMA table_info({table})"))}
            if not existing or column in existing:  # table missing (create_all makes it) or already migrated
                continue
            conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))
            added.append(f"{table}.{column}")
    return added


class Database:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.engine: Engine = create_engine(f"sqlite:///{path}", future=True)

        @event.listens_for(self.engine, "connect")
        def _pragmas(dbapi_conn, _):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA synchronous=NORMAL")
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

        Base.metadata.create_all(self.engine)
        self.migrated = migrate(self.engine)
        self._factory = sessionmaker(self.engine, expire_on_commit=False)

    @contextmanager
    def session(self) -> Iterator[Session]:
        s = self._factory()
        try:
            yield s
            s.commit()
        except Exception:
            s.rollback()
            raise
        finally:
            s.close()
