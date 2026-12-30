import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent


MIGRATION_FILES = (
    (1, BASE_DIR / "migrations" / "001_initial_schema.sql"),
    (2, BASE_DIR / "migrations" / "002_project_ownership.sql"),
)


def apply_migrations(database_url: str) -> bool:
    if not database_url:
        raise ValueError("DATABASE_URL is required to apply PostgreSQL migrations")

    from .app import connect_database, utcnow

    conn = connect_database(database_url)
    try:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
        )
        applied_versions = {
            row["version"]
            for row in conn.execute("SELECT version FROM schema_migrations").fetchall()
        }
        changed = False
        for version, migration_file in MIGRATION_FILES:
            if version in applied_versions:
                continue
            migration_sql = migration_file.read_text(encoding="utf-8")
            for statement in migration_sql.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (?, ?)",
                (version, utcnow()),
            )
            conn.commit()
            changed = True
        return changed
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def main():
    load_dotenv(BASE_DIR / ".env", override=True)
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        raise SystemExit("Set DATABASE_URL before applying PostgreSQL migrations.")
    changed = apply_migrations(database_url)
    print("Applied pending PostgreSQL migrations." if changed else "PostgreSQL schema is already current.")


if __name__ == "__main__":
    main()
