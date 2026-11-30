from __future__ import annotations

import re
from pathlib import Path

import duckdb

from worktrace.schema import DDL, MIGRATIONS


class DatabaseNotFound(RuntimeError):
    pass


def connect(path: Path | str, *, read_only: bool = False) -> duckdb.DuckDBPyConnection:
    path = Path(path)
    if read_only:
        if not path.exists():
            raise DatabaseNotFound(
                f"No WorkTrace database at {path}. Run `worktrace seed` (synthetic data) "
                "or a connector import first."
            )
        con = duckdb.connect(str(path), read_only=True)
        if _needs_upgrade(con):
            # Schema changes are additive, so upgrade in place once.
            con.close()
            _upgrade(duckdb.connect(str(path))).close()
            con = duckdb.connect(str(path), read_only=True)
        return con
    path.parent.mkdir(parents=True, exist_ok=True)
    return _upgrade(duckdb.connect(str(path)))


def _upgrade(con: duckdb.DuckDBPyConnection) -> duckdb.DuckDBPyConnection:
    con.execute(DDL)
    for statement in MIGRATIONS:
        con.execute(statement)
    return con


def _needs_upgrade(con: duckdb.DuckDBPyConnection) -> bool:
    present = {r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()}
    if set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", DDL)) - present:
        return True
    columns = {(r[0], r[1]) for r in con.execute(
        "SELECT table_name, column_name FROM information_schema.columns").fetchall()}
    return any((m[1], m[2]) not in columns
               for m in (re.match(r"ALTER TABLE (\w+) ADD COLUMN IF NOT EXISTS (\w+)", x) for x in MIGRATIONS) if m)


def rows_as_dicts(cur: duckdb.DuckDBPyConnection) -> list[dict]:
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]
