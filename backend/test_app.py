import sqlite3
import psycopg
import time

import jwt
import pytest
from fastapi.testclient import TestClient
import backend.app as backend_app
from backend.app import app
from cryptography.hazmat.primitives.asymmetric import rsa

client = TestClient(app)
real_try_gemini = backend_app.try_gemini
TEST_USER_ID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def isolate_database(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(backend_app, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(backend_app, "try_gemini", lambda _: (None, "test fallback"))
    monkeypatch.setitem(
        app.dependency_overrides,
        backend_app.get_current_user,
        lambda: TEST_USER_ID,
    )
    backend_app.init_db()


def test_health():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert response.json()["database"] == "connected"
    assert "gemini_configured" in response.json()


def test_health_reports_database_connection_failure(monkeypatch):
    def fail_to_connect():
        raise sqlite3.OperationalError("database unavailable")

    monkeypatch.setattr(backend_app, "connect_database", fail_to_connect)
    response = client.get("/api/health")
    assert response.status_code == 503
    assert response.json()["detail"] == "Database unavailable"


def test_postgres_connection_encodes_reserved_password_characters(monkeypatch):
    database_url = "postgresql://postgres:p@ssword@db.example.com:5432/briefready"
    received = {}

    def fake_connect(url, **kwargs):
        received["url"] = url
        received["kwargs"] = kwargs
        return object()

    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setattr(psycopg, "connect", fake_connect)

    connection = backend_app.connect_database()

    assert received["url"] == (
        "postgresql://postgres:p%40ssword@db.example.com:5432/briefready"
    )
    assert received["kwargs"]["prepare_threshold"] is None
    assert connection.is_postgres is True


def test_private_endpoints_require_a_bearer_token(monkeypatch):
    monkeypatch.delitem(app.dependency_overrides, backend_app.get_current_user)
    assert client.get("/api/projects").status_code == 401
    assert client.post("/api/import", files={"file": ("notes.txt", "notes")}).status_code == 401


def test_sqlite_ownership_migration_preserves_unassigned_legacy_projects(tmp_path, monkeypatch):
    database_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(database_path)
    conn.execute(
        "CREATE TABLE projects (id TEXT PRIMARY KEY, title TEXT NOT NULL, "
        "raw_request TEXT NOT NULL, status TEXT NOT NULL, completeness INTEGER NOT NULL, "
        "analysis TEXT NOT NULL, brief TEXT NOT NULL, created_at TEXT NOT NULL, "
        "updated_at TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO projects VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("legacy-project", "Legacy", "Original request", "Ready", 75, "{}", "{}",
         "2026-01-01", "2026-01-01"),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(backend_app, "DB_PATH", database_path)

    backend_app.init_db()

    conn = sqlite3.connect(database_path)
    conn.row_factory = sqlite3.Row
    try:
        legacy = conn.execute(
            "SELECT title, raw_request, owner_id FROM projects WHERE id = ?",
            ("legacy-project",),
        ).fetchone()
        assert dict(legacy) == {
            "title": "Legacy",
            "raw_request": "Original request",
            "owner_id": None,
        }
    finally:
        conn.close()


def test_supabase_anonymous_jwt_is_verified_before_private_api_access(monkeypatch):
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    project_url = "https://briefready-test.supabase.co"
    monkeypatch.setattr(backend_app, "SUPABASE_URL", project_url)

    class SigningKey:
        key = private_key.public_key()

    class FakeJwksClient:
        def get_signing_key_from_jwt(self, token):
            return SigningKey()

    monkeypatch.setattr(backend_app, "_get_jwks_client", lambda: FakeJwksClient())
    monkeypatch.delitem(app.dependency_overrides, backend_app.get_current_user)
    token = jwt.encode(
        {
            "sub": TEST_USER_ID,
            "iss": f"{project_url}/auth/v1",
            "aud": "authenticated",
            "role": "authenticated",
            "is_anonymous": True,
            "exp": int(time.time()) + 60,
        },
        private_key,
        algorithm="RS256",
        headers={"kid": "test-key"},
    )
    response = client.get("/api/projects", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200
    assert response.json() == []


def test_hs256_access_token_uses_supabase_user_verification(monkeypatch):
    project_url = "https://briefready-test.supabase.co"
    monkeypatch.setattr(backend_app, "SUPABASE_URL", project_url)
    monkeypatch.setattr(backend_app, "SUPABASE_PUBLISHABLE_KEY", "sb_publishable_test")

    class AuthResponse:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

        def read(self):
            return f'{{"id":"{TEST_USER_ID}"}}'.encode()

    def fake_urlopen(request, timeout):
        assert request.full_url == f"{project_url}/auth/v1/user"
        assert request.get_header("Apikey") == "sb_publishable_test"
        assert request.get_header("Authorization").startswith("Bearer ")
        assert timeout == 5
        return AuthResponse()

    monkeypatch.setattr(backend_app, "urlopen", fake_urlopen)
    token = jwt.encode({"sub": TEST_USER_ID}, "test-secret", algorithm="HS256")
    assert backend_app.verify_supabase_access_token(token) == TEST_USER_ID


def test_project_and_brief_data_are_scoped_to_the_owner(monkeypatch):
    created = client.post("/api/analyse", json={
        "title": "Owner-scoped",
        "raw_request": "Build a small website.",
    })
    assert created.status_code == 200
    project_id = created.json()["id"]
    detail = client.get(f"/api/projects/{project_id}").json()
    saved = client.put(
        f"/api/projects/{project_id}/brief",
        json={"title": detail["title"], "content": detail["brief"]},
    ).json()

    legacy_id = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    conn = backend_app.connect_database()
    try:
        conn.execute(
            "INSERT INTO projects "
            "(id, title, raw_request, status, completeness, analysis, brief, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (legacy_id, "Unassigned legacy", "Old request", "Needs clarification",
             0, "{}", "{}", "2026-01-01", "2026-01-01"),
        )
        conn.commit()
    finally:
        conn.close()
    assert [item["id"] for item in client.get("/api/projects").json()] == [project_id]
    assert "owner_id" not in detail

    monkeypatch.setitem(
        app.dependency_overrides,
        backend_app.get_current_user,
        lambda: "22222222-2222-4222-8222-222222222222",
    )
    assert client.get("/api/projects").json() == []
    assert client.get(f"/api/projects/{project_id}").status_code == 404
    assert client.get(f"/api/projects/{legacy_id}").status_code == 404
    assert client.patch(f"/api/projects/{project_id}", json={"title": "Intruder"}).status_code == 404
    assert client.delete(f"/api/projects/{project_id}").status_code == 404
    assert client.post(f"/api/projects/{project_id}/answers", json={"answers": {}}).status_code == 404
    assert client.put(
        f"/api/projects/{project_id}/brief",
        json={"title": "Intruder", "content": {}},
    ).status_code == 404
    assert client.patch(
        f"/api/projects/{project_id}/deliverables/{detail['deliverables'][0]['id']}"
    ).status_code == 404
    assert client.patch(
        f"/api/projects/{project_id}/review",
        json={"reviewer": "developer", "reviewed": True},
    ).status_code == 404
    assert client.get("/api/briefs").json() == []
    assert client.delete(f"/api/briefs/{saved['id']}").status_code == 404
    assert client.get(f"/api/projects/{project_id}/pdf").status_code == 404

    monkeypatch.setitem(
        app.dependency_overrides,
        backend_app.get_current_user,
        lambda: TEST_USER_ID,
    )
    assert client.get(f"/api/projects/{project_id}").status_code == 200


def test_gemini_response_is_validated(monkeypatch):
    from types import SimpleNamespace
    import json
    from google import genai

    findings = [
        {
            "category": category,
            "status": "MISSING",
            "evidence": "",
            "explanation": "No details were supplied.",
        }
        for category in backend_app.CATEGORIES
    ]
    payload = {
        "overview": "A client wants a project.",
        "findings": findings,
        "vague_expressions": [],
        "questions": [],
    }

    class FakeGeminiClient:
        def __init__(self, **kwargs):
            assert kwargs["api_key"] == "test-gemini-key"
            self.models = SimpleNamespace(generate_content=self.generate_content)

        def generate_content(self, **kwargs):
            assert kwargs["model"] == "gemini-flash-latest"
            assert kwargs["contents"].endswith("Build a project.")
            return SimpleNamespace(text=json.dumps(payload))

    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setattr(genai, "Client", FakeGeminiClient)
    monkeypatch.setattr(backend_app, "try_gemini", real_try_gemini)
    analysis, status = backend_app.try_gemini("Build a project.")

    assert status == "connected"
    assert analysis is not None
    assert analysis.ai_status == "connected"
    assert len(analysis.findings) == len(backend_app.CATEGORIES)


def test_analysis_completeness_formula():
    response = client.post("/api/analyse", json={
        "title": "Test",
        "raw_request": "We need a website with a homepage and payment checkout. Budget is $5000.",
    })
    assert response.status_code == 200
    body = response.json()
    weights = {"CONFIRMED": 1.0, "UNCLEAR": 0.5, "MISSING": 0.0}
    expected = round(
        sum(weights[item["status"]] for item in body["analysis"]["findings"]) /
        len(body["analysis"]["findings"]) * 100
    )
    assert body["analysis"]["completeness"] == expected
    assert [item["category"] for item in body["analysis"]["findings"]] == [
        "Project Objective",
        "Users & Audience",
        "Functionality",
        "Design",
        "Project Constraints",
        "Project Expectations",
    ]


def test_fallback_does_not_repeat_evidence_or_invent_objective():
    analysis = backend_app.classify_categories(
        "Build a website with checkout for freelancers. Use modern green design. Budget is $5000."
    )
    assert analysis.findings[0].status == "MISSING"
    evidence = [item.evidence for item in analysis.findings if item.evidence]
    assert len(evidence) == len(set(evidence))
    assert analysis.findings[3].status == "UNCLEAR"


def test_answers_reanalyse_and_saved_brief_updates_in_place():
    created = client.post("/api/analyse", json={
        "title": "Answer Test",
        "raw_request": "Build a mobile app. Budget is $5000.",
    }).json()
    project_id = created["id"]
    detail = client.get(f"/api/projects/{project_id}").json()
    audience_question = next(q for q in detail["questions"] if q["category"] == "Users & Audience")
    answered = client.post(
        f"/api/projects/{project_id}/answers",
        json={"answers": {audience_question["id"]: "Freelancers building websites."}},
    )
    assert answered.status_code == 200
    updated = client.get(f"/api/projects/{project_id}").json()
    audience = next(f for f in updated["analysis"]["findings"] if f["category"] == "Users & Audience")
    assert audience["status"] == "CONFIRMED"
    assert "Freelancers building websites." in audience["evidence"]
    assert [entry["event"] for entry in updated["history"]] == [
        "Clarification responses analysed",
        "Initial analysis",
    ]

    brief_payload = {"title": "Answer Test", "content": updated["brief"]}
    first_save = client.put(f"/api/projects/{project_id}/brief", json=brief_payload).json()
    second_save = client.put(f"/api/projects/{project_id}/brief", json=brief_payload).json()
    assert first_save["id"] == second_save["id"]
    assert len(client.get("/api/briefs").json()) == 1
    shared = client.get(f"/api/share/{first_save['share_id']}")
    assert shared.status_code == 200
    assert shared.json()["review"]["client_reviewed_at"] is None
    assert set(shared.json()) == {"title", "content", "review"}
    review = client.patch(
        f"/api/share/{first_save['share_id']}/review",
        json={"reviewed": True},
    )
    assert review.status_code == 200
    assert client.get(f"/api/share/{first_save['share_id']}").json()["review"]["client_reviewed_at"]

    edited_content = dict(updated["brief"])
    edited_content["overview"] = "Client-approved project summary."
    edited = client.put(
        f"/api/projects/{project_id}/brief",
        json={"title": "Answer Test", "content": edited_content},
    )
    assert edited.status_code == 200
    latest = client.get(f"/api/projects/{project_id}").json()
    assert latest["history"][0]["event"] == "Project brief edited"

    pdf = client.get(f"/api/projects/{project_id}/pdf")
    assert pdf.status_code == 200
    assert pdf.headers["content-type"] == "application/pdf"


def test_review_deliverables_and_unclear_follow_up_persist():
    created = client.post("/api/analyse", json={
        "title": "Proposal Features",
        "raw_request": "Build an app with email login.",
    }).json()
    project_id = created["id"]
    detail = client.get(f"/api/projects/{project_id}").json()
    assert detail["history"][0]["event"] == "Initial analysis"
    assert detail["deliverables"]

    deliverable_id = detail["deliverables"][0]["id"]
    toggled = client.patch(
        f"/api/projects/{project_id}/deliverables/{deliverable_id}"
    )
    assert toggled.status_code == 200
    assert toggled.json()["complete"] is True

    question = next(
        item for item in detail["questions"]
        if item["category"] == "Users & Audience"
    )
    answered = client.post(
        f"/api/projects/{project_id}/answers",
        json={"answers": {question["id"]: "Maybe later"}},
    )
    assert answered.status_code == 200
    updated = client.get(f"/api/projects/{project_id}").json()
    assert any(
        item["category"] == "Users & Audience"
        and "specific choice or value" in item["question"]
        for item in updated["questions"]
    )

    review = client.patch(
        f"/api/projects/{project_id}/review",
        json={"reviewer": "developer", "reviewed": True},
    )
    assert review.status_code == 200
    refreshed = client.get(f"/api/projects/{project_id}").json()
    assert refreshed["review"]["developer_reviewed_at"]
