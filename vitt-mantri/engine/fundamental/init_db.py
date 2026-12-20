"""Startup script: create Supabase tables and indexes if they do not exist.

Usage:
    python init_db.py

Requires SUPABASE_DB_PASSWORD (or SUPABASE_DB_URL / DATABASE_URL) in .env or
the environment. Host, port, database and user default to the project's
Supabase Postgres connection.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")

from .supabase_store import (  # noqa: E402
    DEFAULT_SUPABASE_DB,
    DEFAULT_SUPABASE_HOST,
    DEFAULT_SUPABASE_PORT,
    DEFAULT_SUPABASE_USER,
    ensure_schema,
    has_db_config,
)


def main() -> int:
    if not has_db_config():
        host = os.environ.get("SUPABASE_DB_HOST") or DEFAULT_SUPABASE_HOST
        port = os.environ.get("SUPABASE_DB_PORT") or DEFAULT_SUPABASE_PORT
        database = os.environ.get("SUPABASE_DB_NAME") or DEFAULT_SUPABASE_DB
        user = os.environ.get("SUPABASE_DB_USER") or DEFAULT_SUPABASE_USER
        print(
            "Supabase database password is not configured.\n"
            f"  host={host} port={port} database={database} user={user}\n"
            "Add SUPABASE_DB_PASSWORD=<your-db-password> to .env (or set "
            "SUPABASE_DB_URL) and run `python init_db.py` again.",
            file=sys.stderr,
        )
        return 1
    try:
        result = ensure_schema()
    except Exception as exc:
        print(f"Could not initialise Supabase schema: {exc}", file=sys.stderr)
        return 1
    tables = ", ".join(result.get("tables") or []) or "(none)"
    print(f"Supabase schema ready ({result.get('statements')} DDL statements).")
    print(f"Tables present: {tables}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
