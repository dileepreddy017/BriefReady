import argparse
import json
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
IS_PRODUCTION = bool(os.getenv("RENDER")) or os.getenv("ENVIRONMENT", "").lower() == "production"
DEFAULT_DB_PATH = Path(
    os.getenv("DB_PATH")
    or ("/var/data/briefready.db" if IS_PRODUCTION else str(BASE_DIR / "briefready.db"))
).expanduser()


TABLE_COLUMNS = {
    "projects": (
        "id", "title", "raw_request", "status", "completeness",
        "analysis", "brief", "created_at", "updated_at", "owner_id",
    ),
    "questions": (
        "id", "project_id", "category", "question", "answer",
        "priority", "created_at",
    ),
    "briefs": (
        "id", "project_id", "title", "content", "share_id",
        "created_at", "updated_at",
    ),
    "deliverables": ("id", "project_id", "title", "complete"),
    "requirement_history": ("id", "project_id", "event", "snapshot", "created_at"),
    "project_reviews": (
        "project_id", "client_reviewed_at", "developer_reviewed_at", "updated_at",
    ),
}
PRIMARY_KEYS = {
    "projects": "id",
    "questions": "id",
    "briefs": "id",
    "deliverables": "id",
    "requirement_history": "id",
    "project_reviews": "project_id",
}
FOREIGN_KEYS = {
    "questions": "project_id",
    "briefs": "project_id",
    "deliverables": "project_id",
    "requirement_history": "project_id",
    "project_reviews": "project_id",
}
PREFLIGHT_BATCH_SIZE = 500


@contextmanager
def _database_url_environment(database_url: str):
    previous_url = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = database_url
    try:
        yield
    finally:
        if previous_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous_url


def _connect_database(database_url: str):
    with _database_url_environment(database_url):
        from .app import connect_database

        return connect_database(database_url)


def _apply_migrations(database_url: str):
    with _database_url_environment(database_url):
        from .migrate_postgres import apply_migrations

        return apply_migrations(database_url)


def migrate_sqlite_data(source_path: Path, database_url: str) -> dict[str, int]:
    if not source_path.is_file():
        raise FileNotFoundError(f"SQLite source database does not exist: {source_path}")
    if not database_url:
        raise ValueError("DATABASE_URL is required for the PostgreSQL destination")

    _apply_migrations(database_url)
    source = sqlite3.connect(source_path)
    try:
        source.row_factory = sqlite3.Row
        project_columns = {
            row["name"] for row in source.execute("PRAGMA table_info(projects)")
        }
        destination = _connect_database(database_url)
        try:
            counts = {}
            for table, columns in TABLE_COLUMNS.items():
                ordering = " ORDER BY rowid" if table == "requirement_history" else ""
                select_columns = [
                    "NULL AS owner_id" if table == "projects"
                    and column == "owner_id"
                    and column not in project_columns
                    else column
                    for column in columns
                ]
                rows = source.execute(
                    f"SELECT {', '.join(select_columns)} FROM {table}{ordering}"
                )
                placeholders = ", ".join("?" for _ in columns)
                column_names = ", ".join(columns)
                insert = f"INSERT INTO {table} ({column_names}) VALUES ({placeholders})"
                count = 0
                for row in rows:
                    destination.execute(insert, tuple(row[column] for column in columns))
                    count += 1
                counts[table] = count
            destination.commit()
            return counts
        except BaseException:
            destination.rollback()
            raise
        finally:
            destination.close()
    finally:
        source.close()


def preflight_sqlite_data(source_path: Path, database_url: str) -> dict:
    if not source_path.is_file():
        raise FileNotFoundError(f"SQLite source database does not exist: {source_path}")
    if not database_url:
        raise ValueError("DATABASE_URL is required for the PostgreSQL destination")

    source = sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    destination = None
    try:
        source_tables = {
            row["name"]
            for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        missing_source_tables = sorted(set(TABLE_COLUMNS) - source_tables)
        if missing_source_tables:
            raise RuntimeError(
                "SQLite source is missing expected tables: "
                + ", ".join(missing_source_tables)
            )

        source_counts = {
            table: source.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in TABLE_COLUMNS
        }
        duplicate_source_ids = {}
        duplicate_source_share_ids = 0
        for table, primary_key in PRIMARY_KEYS.items():
            duplicates = source.execute(
                f"SELECT COUNT(*) FROM ("
                f"SELECT {primary_key} FROM {table} GROUP BY {primary_key} "
                "HAVING COUNT(*) > 1)"
            ).fetchone()[0]
            if duplicates:
                duplicate_source_ids[table] = duplicates
        duplicate_source_share_ids = source.execute(
            "SELECT COUNT(*) FROM ("
            "SELECT share_id FROM briefs GROUP BY share_id HAVING COUNT(*) > 1)"
        ).fetchone()[0]

        source_orphans = {}
        source_orphan_project_ids = {}
        source_orphan_null_counts = {}
        for table, foreign_key in FOREIGN_KEYS.items():
            orphan_rows = source.execute(
                f"SELECT child.{PRIMARY_KEYS[table]}, child.{foreign_key} "
                f"FROM {table} AS child LEFT JOIN projects AS parent "
                f"ON parent.id = child.{foreign_key} "
                f"WHERE parent.id IS NULL"
            ).fetchall()
            if orphan_rows:
                source_orphans[table] = len(orphan_rows)
                source_orphan_project_ids[table] = [
                    row[1] for row in orphan_rows if row[1] is not None
                ]
                source_orphan_null_counts[table] = sum(
                    row[1] is None for row in orphan_rows
                )

        destination = _connect_database(database_url)
        destination.execute("SET TRANSACTION READ ONLY")
        destination_tables = {}
        destination_counts = {}
        for table in TABLE_COLUMNS:
            relation = destination.execute(
                "SELECT to_regclass(?) AS relation", (table,)
            ).fetchone()["relation"]
            destination_tables[table] = relation is not None
            destination_counts[table] = (
                destination.execute(f"SELECT COUNT(*) AS count FROM {table}").fetchone()["count"]
                if relation is not None else 0
            )

        duplicate_destination_ids = {}
        existing_primary_keys = {}
        existing_share_ids = 0
        for table, primary_key in PRIMARY_KEYS.items():
            if not destination_tables[table]:
                continue
            duplicates = destination.execute(
                f"SELECT COUNT(*) AS count FROM ("
                f"SELECT {primary_key} FROM {table} GROUP BY {primary_key} "
                "HAVING COUNT(*) > 1) AS duplicate_ids"
            ).fetchone()["count"]
            if duplicates:
                duplicate_destination_ids[table] = duplicates

            source_ids = source.execute(
                f"SELECT {primary_key} FROM {table}"
            )
            matching_ids = set()
            while True:
                batch = source_ids.fetchmany(PREFLIGHT_BATCH_SIZE)
                if not batch:
                    break
                ids = [row[0] for row in batch]
                matching_ids.update(
                    row[primary_key]
                    for row in destination.execute(
                        f"SELECT {primary_key} FROM {table} "
                        f"WHERE {primary_key} = ANY(?)",
                        (ids,),
                    ).fetchall()
                )
            if matching_ids:
                existing_primary_keys[table] = len(matching_ids)

        if destination_tables["briefs"]:
            source_share_ids = source.execute("SELECT share_id FROM briefs")
            matching_share_ids = set()
            while True:
                batch = source_share_ids.fetchmany(PREFLIGHT_BATCH_SIZE)
                if not batch:
                    break
                share_ids = [row[0] for row in batch]
                matching_share_ids.update(
                    row["share_id"]
                    for row in destination.execute(
                        "SELECT share_id FROM briefs WHERE share_id = ANY(?)",
                        (share_ids,),
                    ).fetchall()
                )
            existing_share_ids = len(matching_share_ids)
            duplicate_destination_share_ids = destination.execute(
                "SELECT COUNT(*) AS count FROM ("
                "SELECT share_id FROM briefs GROUP BY share_id "
                "HAVING COUNT(*) > 1) AS duplicate_share_ids"
            ).fetchone()["count"]
        else:
            duplicate_destination_share_ids = 0

        unresolved_foreign_keys = {}
        for table, count in source_orphan_null_counts.items():
            if count:
                unresolved_foreign_keys[table] = count
        orphan_project_ids = {
            project_id
            for project_ids in source_orphan_project_ids.values()
            for project_id in project_ids
        }
        if orphan_project_ids:
            known_destination_projects = set()
            if destination_tables["projects"]:
                ids = list(orphan_project_ids)
                for start in range(0, len(ids), PREFLIGHT_BATCH_SIZE):
                    batch = ids[start:start + PREFLIGHT_BATCH_SIZE]
                    known_destination_projects.update(
                        row["id"]
                        for row in destination.execute(
                            "SELECT id FROM projects WHERE id = ANY(?)", (batch,)
                        ).fetchall()
                    )
            for table, project_ids in source_orphan_project_ids.items():
                unresolved_count = sum(
                    project_id not in known_destination_projects
                    for project_id in project_ids
                )
                if unresolved_count:
                    unresolved_foreign_keys[table] = (
                        unresolved_foreign_keys.get(table, 0) + unresolved_count
                    )

        report = {
            "source_counts": source_counts,
            "destination_counts": destination_counts,
            "destination_schema_ready": all(destination_tables.values()),
            "missing_destination_tables": sorted(
                table for table, exists in destination_tables.items() if not exists
            ),
            "duplicate_source_ids": duplicate_source_ids,
            "duplicate_source_share_ids": duplicate_source_share_ids,
            "duplicate_destination_ids": duplicate_destination_ids,
            "duplicate_destination_share_ids": duplicate_destination_share_ids,
            "existing_primary_keys": existing_primary_keys,
            "existing_share_ids": existing_share_ids,
            "source_foreign_key_orphans": source_orphans,
            "unresolved_foreign_key_conflicts": unresolved_foreign_keys,
        }
        report["has_conflicts"] = any((
            duplicate_source_ids,
            duplicate_source_share_ids,
            duplicate_destination_ids,
            duplicate_destination_share_ids,
            existing_primary_keys,
            existing_share_ids,
            unresolved_foreign_keys,
        ))
        return report
    finally:
        try:
            if destination is not None:
                try:
                    destination.rollback()
                finally:
                    destination.close()
        finally:
            source.close()


def main():
    parser = argparse.ArgumentParser(description="Copy BriefReady SQLite data into PostgreSQL.")
    parser.add_argument("--source", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read both databases and report counts/conflicts without applying migrations or writing data.",
    )
    args = parser.parse_args()
    database_url = os.getenv("DATABASE_URL")
    if args.dry_run:
        report = preflight_sqlite_data(args.source, database_url)
        print(json.dumps(report, indent=2))
        return 2 if report["has_conflicts"] else 0

    counts = migrate_sqlite_data(args.source, database_url)
    print("Copied rows without modifying the SQLite source:")
    for table, count in counts.items():
        print(f"  {table}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
