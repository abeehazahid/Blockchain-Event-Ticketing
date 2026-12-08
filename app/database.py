"""Small SQLite helpers used by Flask routes and the init-db command."""

import sqlite3
from pathlib import Path

from flask import current_app, g

CURRENT_SCHEMA_VERSION = 4


def _table_exists(connection, table_name):
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone() is not None


def _run_version_one_migration(connection):
    migration_path = Path(__file__).with_name("migrations") / "001_purchase_records.sql"
    script = migration_path.read_text(encoding="utf-8")
    connection.executescript(
        "BEGIN IMMEDIATE;\n"
        + script
        + "\nPRAGMA user_version = 1;\nCOMMIT;"
    )


def _run_version_two_migration(connection):
    migration_path = Path(__file__).with_name("migrations") / "002_ticket_claims.sql"
    script = migration_path.read_text(encoding="utf-8")
    connection.executescript(
        "BEGIN IMMEDIATE;\n"
        + script
        + "\nPRAGMA user_version = 2;\nCOMMIT;"
    )


def _run_version_three_migration(connection):
    migration_path = Path(__file__).with_name("migrations") / "003_staff_sessions.sql"
    script = migration_path.read_text(encoding="utf-8")
    connection.executescript(
        "BEGIN IMMEDIATE;\n"
        + script
        + "\nPRAGMA user_version = 3;\nCOMMIT;"
    )


def _run_version_four_migration(connection):
    migration_path = Path(__file__).with_name("migrations") / "004_organizer_sessions.sql"
    script = migration_path.read_text(encoding="utf-8")
    connection.executescript(
        "BEGIN IMMEDIATE;\n"
        + script
        + f"\nPRAGMA user_version = {CURRENT_SCHEMA_VERSION};\nCOMMIT;"
    )


def get_db():
    """Return one SQLite connection for the current Flask request."""
    if "db" not in g:
        database_path = Path(current_app.config["DATABASE"])
        database_path.parent.mkdir(parents=True, exist_ok=True)

        connection = sqlite3.connect(database_path)
        connection.row_factory = sqlite3.Row
        # SQLite foreign keys are off by default, so enable them on every connection.
        connection.execute("PRAGMA foreign_keys = ON")
        g.db = connection

    return g.db


def close_db(_error=None):
    """Close this request's connection when Flask finishes the request."""
    connection = g.pop("db", None)
    if connection is not None:
        connection.close()


def init_db():
    """Create a new database or apply each unapplied, versioned migration."""
    database_path = Path(current_app.config["DATABASE"])
    database_path.parent.mkdir(parents=True, exist_ok=True)

    connection = sqlite3.connect(database_path)
    try:
        # SQLite cannot disable foreign-key checks in the middle of a
        # transaction. Migration 1 rebuilds tickets to make future attendee
        # fields optional, so checks are paused only for that atomic migration.
        connection.execute("PRAGMA foreign_keys = OFF")
        version = connection.execute("PRAGMA user_version").fetchone()[0]

        if version > CURRENT_SCHEMA_VERSION:
            raise RuntimeError(
                f"Database schema version {version} is newer than this app supports"
            )

        if not _table_exists(connection, "events"):
            schema_path = Path(__file__).with_name("schema.sql")
            connection.executescript(
                "BEGIN IMMEDIATE;\n"
                + schema_path.read_text(encoding="utf-8")
                + f"\nPRAGMA user_version = {CURRENT_SCHEMA_VERSION};\nCOMMIT;"
            )
        else:
            while version < CURRENT_SCHEMA_VERSION:
                if version == 0:
                    if not _table_exists(connection, "tickets"):
                        raise RuntimeError(
                            "Cannot migrate: the existing events table has no tickets table"
                        )
                    _run_version_one_migration(connection)
                elif version == 1:
                    _run_version_two_migration(connection)
                elif version == 2:
                    _run_version_three_migration(connection)
                elif version == 3:
                    _run_version_four_migration(connection)
                version += 1

        connection.execute("PRAGMA foreign_keys = ON")
        violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        if violations:
            raise RuntimeError(f"Database migration left foreign-key violations: {violations}")
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.close()
