import os
import re
import sqlite3
import uuid
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

import backend.app as backend_app
import backend.migrate_sqlite_to_postgres as sqlite_migration
from backend.migrate_postgres import apply_migrations
from backend.migrate_sqlite_to_postgres import migrate_sqlite_data, preflight_sqlite_data


CONFIRMATION_ENV = "BRIEFREADY_TEST_DATABASE_CONFIRMATION"
CONFIRMATION_VALUE = "I_CONFIRM_THIS_DATABASE_IS_DISPOSABLE"
TEST_USER_ID = "11111111-1111-4111-8111-111111111111"
PRODUCTION_MARKER = re.compile(r"(?i)(?:^|[._-])(prod(?:uction)?|live|primary)(?:$|[._-])")


def _database_identity(database_url):
    parsed = urlsplit(database_url)
    if parsed.scheme not in {"postgres", "postgresql"} or not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("TEST_DATABASE_URL must be a PostgreSQL connection URL.")
    hostname = parsed.hostname.lower()
    username = parsed.username or ""
    supabase_host = re.fullmatch(r"db\.([^.]+)\.supabase\.co", hostname)
    supabase_pooler_user = re.fullmatch(r"postgres\.([^.]+)", username, re.IGNORECASE)
    supabase_project_ref = (
        supabase_host.group(1)
        if supabase_host
        else supabase_pooler_user.group(1) if supabase_pooler_user else None
    )
    if supabase_project_ref:
        return "supabase", supabase_project_ref.lower(), parsed.path.rstrip("/").lower()
    return hostname, parsed.port or 5432, parsed.path.rstrip("/").lower()


def validate_disposable_test_database(database_url, confirmation, production_url=None):
    if not database_url:
        raise ValueError("TEST_DATABASE_URL is required; PostgreSQL tests will not run.")
    if confirmation != CONFIRMATION_VALUE:
        raise ValueError(
            f"Set {CONFIRMATION_ENV}={CONFIRMATION_VALUE} to confirm this is a disposable test database."
        )

    identity = _database_identity(database_url)
    if production_url:
        try:
            production_identity = _database_identity(production_url)
        except ValueError:
            production_identity = None
        if identity == production_identity:
            raise ValueError("TEST_DATABASE_URL must not point to DATABASE_URL.")

    parsed = urlsplit(database_url)
    target_parts = (parsed.hostname or "", parsed.username or "", parsed.path)
    if any(PRODUCTION_MARKER.search(part) for part in target_parts):
        raise ValueError("TEST_DATABASE_URL appears to target a production database.")
    return identity


@pytest.fixture
def postgres_client(monkeypatch):
    database_url = os.getenv("TEST_DATABASE_URL")
    try:
        validate_disposable_test_database(
            database_url,
            os.getenv(CONFIRMATION_ENV),
            os.getenv("DATABASE_URL"),
        )
    except ValueError as exc:
        pytest.fail(str(exc), pytrace=False)
    pytest.importorskip("psycopg")
    apply_migrations(database_url)
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr(backend_app, "try_openrouter", lambda _: (None, "test fallback"))
    monkeypatch.setitem(
        backend_app.app.dependency_overrides,
        backend_app.get_current_user,
        lambda: TEST_USER_ID,
    )
    return TestClient(backend_app.app), database_url


def test_postgres_test_database_guard_requires_explicit_disposable_confirmation():
    test_url = "postgresql://postgres.test-ref:password@pooler.test.invalid:6543/postgres"
    with pytest.raises(ValueError, match="TEST_DATABASE_URL is required"):
        validate_disposable_test_database(None, CONFIRMATION_VALUE)
    with pytest.raises(ValueError, match="disposable test database"):
        validate_disposable_test_database(test_url, None)
    with pytest.raises(ValueError, match="production database"):
        validate_disposable_test_database(
            "postgresql://postgres.prod-ref:password@pooler.test.invalid:6543/postgres",
            CONFIRMATION_VALUE,
        )
    with pytest.raises(ValueError, match="must not point to DATABASE_URL"):
        validate_disposable_test_database(test_url, CONFIRMATION_VALUE, test_url)
    with pytest.raises(ValueError, match="must not point to DATABASE_URL"):
        validate_disposable_test_database(
            "postgresql://postgres.test-ref:password@pooler.test.invalid:6543/postgres",
            CONFIRMATION_VALUE,
            "postgresql://postgres.test-ref:password@db.test-ref.invalid:5432/postgres",
        )


def test_sqlite_preflight_uses_read_only_source_and_destination(
    tmp_path, monkeypatch
):
    source_path = tmp_path / "readonly-preflight.db"
    monkeypatch.setattr(backend_app, "DB_PATH", source_path)
    backend_app.init_db()

    class Result:
        def __init__(self, row):
            self.row = row

        def fetchone(self):
            return self.row

    class ReadOnlyDestination:
        def __init__(self):
            self.statements = []
            self.rolled_back = False
            self.closed = False

        def execute(self, query, parameters=()):
            self.statements.append(query.strip())
            normalized = query.strip().lower()
            if normalized == "set transaction read only":
                return Result(None)
            if "to_regclass" in normalized:
                return Result({"relation": parameters[0]})
            if normalized.startswith("select count(*)"):
                return Result({"count": 0})
            raise AssertionError(f"Unexpected preflight SQL: {query}")

        def rollback(self):
            self.rolled_back = True

        def close(self):
            self.closed = True

    destination = ReadOnlyDestination()
    monkeypatch.setattr(
        sqlite_migration, "_connect_database", lambda _: destination
    )
    report = preflight_sqlite_data(source_path, "postgresql://test.invalid/db")

    assert report["source_counts"] == {table: 0 for table in sqlite_migration.TABLE_COLUMNS}
    assert report["destination_counts"] == {table: 0 for table in sqlite_migration.TABLE_COLUMNS}
    assert report["destination_schema_ready"] is True
    assert report["has_conflicts"] is False
    assert destination.statements[0] == "SET TRANSACTION READ ONLY"
    assert all(statement.lower().startswith(("select ", "set transaction read only"))
               for statement in destination.statements)
    assert destination.rolled_back is True
    assert destination.closed is True


def test_postgres_project_clarification_history_brief_deliverable_and_review(postgres_client):
    client, database_url = postgres_client
    project_id = None
    try:
        created = client.post("/api/analyse", json={
            "title": "PostgreSQL integration",
            "raw_request": "Build a mobile app. Budget is $5000.",
        })
        assert created.status_code == 200
        project_id = created.json()["id"]

        assert any(item["id"] == project_id for item in client.get("/api/projects").json())
        detail = client.get(f"/api/projects/{project_id}").json()
        audience_question = next(
            question for question in detail["questions"]
            if question["category"] == "Users & Audience"
        )
        answered = client.post(
            f"/api/projects/{project_id}/answers",
            json={"answers": {audience_question["id"]: "Freelancers building websites."}},
        )
        assert answered.status_code == 200

        detail = client.get(f"/api/projects/{project_id}").json()
        assert detail["history"][0]["event"] == "Clarification responses analysed"
        brief_payload = {"title": detail["title"], "content": detail["brief"]}
        first_save = client.put(f"/api/projects/{project_id}/brief", json=brief_payload)
        second_save = client.put(f"/api/projects/{project_id}/brief", json=brief_payload)
        assert first_save.status_code == second_save.status_code == 200
        assert first_save.json()["id"] == second_save.json()["id"]
        assert any(
            brief["project_id"] == project_id
            for brief in client.get("/api/briefs").json()
        )

        share_id = first_save.json()["share_id"]
        shared = client.get(f"/api/share/{share_id}")
        assert shared.status_code == 200
        assert shared.json()["review"]["client_reviewed_at"] is None

        deliverable_id = detail["deliverables"][0]["id"]
        toggled = client.patch(
            f"/api/projects/{project_id}/deliverables/{deliverable_id}"
        )
        assert toggled.status_code == 200
        assert toggled.json()["complete"] is True

        review = client.patch(
            f"/api/projects/{project_id}/review",
            json={"reviewer": "client", "reviewed": True},
        )
        assert review.status_code == 200
        assert client.get(f"/api/share/{share_id}").json()["review"]["client_reviewed_at"]

        updated = client.patch(
            f"/api/projects/{project_id}",
            json={"title": "PostgreSQL project updated"},
        )
        assert updated.status_code == 200
        assert client.get(f"/api/projects/{project_id}").json()["title"] == "PostgreSQL project updated"

        deleted_brief = client.delete(f"/api/briefs/{first_save.json()['id']}")
        assert deleted_brief.status_code == 200
        assert client.get(f"/api/share/{share_id}").status_code == 404

        deleted_project = client.delete(f"/api/projects/{project_id}")
        assert deleted_project.status_code == 200
        assert client.get(f"/api/projects/{project_id}").status_code == 404
        project_id = None
    finally:
        if project_id:
            conn = backend_app.connect_database(database_url)
            try:
                conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
                conn.commit()
            finally:
                conn.close()


def test_sqlite_copy_preserves_rows_and_leaves_source_intact(
    postgres_client, tmp_path, monkeypatch
):
    _, database_url = postgres_client
    source_path = tmp_path / "source.db"
    monkeypatch.setattr(backend_app, "DB_PATH", source_path)
    backend_app.init_db()

    project_id = str(uuid.uuid4())
    question_id = str(uuid.uuid4())
    brief_id = str(uuid.uuid4())
    history_id = str(uuid.uuid4())
    created_at = "2026-01-01T00:00:00+00:00"
    source = sqlite3.connect(source_path)
    try:
        source.execute(
            "INSERT INTO projects "
            "(id, title, raw_request, status, completeness, analysis, brief, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, "Copy test", "Original request", "Needs clarification",
             0, "{}", "{}", created_at, created_at),
        )
        source.execute(
            "INSERT INTO questions VALUES (?, ?, ?, ?, ?, ?, ?)",
            (question_id, project_id, "Users & Audience", "Who uses it?", "Clients",
             1, created_at),
        )
        source.execute(
            "INSERT INTO briefs VALUES (?, ?, ?, ?, ?, ?, ?)",
            (brief_id, project_id, "Copy test", "{}", "share-" + brief_id,
             created_at, created_at),
        )
        source.execute(
            "INSERT INTO deliverables VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), project_id, "First deliverable", 1),
        )
        source.execute(
            "INSERT INTO requirement_history (id, project_id, event, snapshot, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (history_id, project_id, "Initial analysis", "{}", created_at),
        )
        source.execute(
            "INSERT INTO project_reviews VALUES (?, ?, ?, ?)",
            (project_id, created_at, None, created_at),
        )
        source.commit()
    finally:
        source.close()

    try:
        counts = migrate_sqlite_data(source_path, database_url)
        assert counts == {
            "projects": 1,
            "questions": 1,
            "briefs": 1,
            "deliverables": 1,
            "requirement_history": 1,
            "project_reviews": 1,
        }

        destination = backend_app.connect_database(database_url)
        try:
            project = destination.execute(
                "SELECT title, analysis, brief FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            history = destination.execute(
                "SELECT id, event FROM requirement_history WHERE project_id = ? "
                "ORDER BY history_order",
                (project_id,),
            ).fetchall()
            assert project == {"title": "Copy test", "analysis": "{}", "brief": "{}"}
            assert history == [{"id": history_id, "event": "Initial analysis"}]
        finally:
            destination.close()
    finally:
        destination = backend_app.connect_database(database_url)
        try:
            destination.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            destination.commit()
        finally:
            destination.close()

    source = sqlite3.connect(source_path)
    try:
        assert source.execute(
            "SELECT title FROM projects WHERE id = ?", (project_id,)
        ).fetchone() == ("Copy test",)
    finally:
        source.close()


def test_sqlite_preflight_reports_conflicts_without_changing_either_database(
    postgres_client, tmp_path, monkeypatch
):
    _, database_url = postgres_client
    source_path = tmp_path / "preflight.db"
    monkeypatch.setattr(backend_app, "DB_PATH", source_path)
    backend_app.init_db()

    project_id = str(uuid.uuid4())
    created_at = "2026-01-01T00:00:00+00:00"
    source = sqlite3.connect(source_path)
    try:
        source.execute(
            "INSERT INTO projects "
            "(id, title, raw_request, status, completeness, analysis, brief, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, "Source record", "Request", "Ready", 100, "{}", "{}",
             created_at, created_at),
        )
        source.commit()
    finally:
        source.close()

    destination = backend_app.connect_database(database_url)
    try:
        destination.execute(
            "INSERT INTO projects "
            "(id, title, raw_request, status, completeness, analysis, brief, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (project_id, "Existing record", "Request", "Ready", 100, "{}", "{}",
             created_at, created_at),
        )
        destination.commit()
    finally:
        destination.close()

    try:
        report = preflight_sqlite_data(source_path, database_url)
        repeated_report = preflight_sqlite_data(source_path, database_url)
        assert report["source_counts"]["projects"] == 1
        assert report["destination_counts"] == repeated_report["destination_counts"]
        assert report["existing_primary_keys"] == {"projects": 1}
        assert report["has_conflicts"] is True

        destination = backend_app.connect_database(database_url)
        try:
            existing = destination.execute(
                "SELECT title FROM projects WHERE id = ?", (project_id,)
            ).fetchone()
            assert existing["title"] == "Existing record"
        finally:
            destination.close()
    finally:
        destination = backend_app.connect_database(database_url)
        try:
            destination.execute("DELETE FROM projects WHERE id = ?", (project_id,))
            destination.commit()
        finally:
            destination.close()
