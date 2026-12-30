import sqlite3
import psycopg
import time
import json
import io
import logging
from email.message import Message
from urllib.error import HTTPError

import jwt
import pytest
from fastapi.testclient import TestClient
import backend.app as backend_app
import backend.ai_provider as ai_provider
from backend.app import app
from cryptography.hazmat.primitives.asymmetric import rsa

client = TestClient(app)
real_try_openrouter = backend_app.try_openrouter
TEST_USER_ID = "11111111-1111-4111-8111-111111111111"


@pytest.fixture(autouse=True)
def isolate_database(tmp_path, monkeypatch):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setattr(backend_app, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(backend_app, "try_openrouter", lambda _: (None, "test fallback"))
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
    assert "ai_configured" in response.json()
    assert response.json()["gemini_configured"] is False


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


def test_openrouter_response_is_validated(monkeypatch):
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

    def fake_completion(system_prompt, user_prompt, schema_name, schema):
        assert "six categories" in system_prompt
        assert user_prompt == "Build a project."
        assert schema_name == "briefready_requirement_analysis"
        assert schema["required"] == [
            "overview", "findings", "vague_expressions", "questions",
        ]
        return json.dumps(payload)

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("OPENROUTER_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setattr(
        backend_app,
        "generate_json_completion",
        fake_completion,
    )
    monkeypatch.setattr(backend_app, "try_openrouter", real_try_openrouter)
    analysis, status = backend_app.try_openrouter("Build a project.")

    assert status == "connected"
    assert analysis is not None
    assert analysis.ai_status == "connected"
    assert len(analysis.findings) == len(backend_app.CATEGORIES)


def test_openrouter_validation_rejects_product_as_constraint_and_honours_negation():
    source = (
        "The objective is an online food-ordering platform. "
        "Measurable success criteria are missing."
    )
    findings = []
    for category in backend_app.CATEGORIES:
        findings.append({
            "category": category,
            "status": "MISSING",
            "evidence": "",
            "explanation": "No details were supplied.",
        })
    findings[0].update({
        "status": "CONFIRMED",
        "evidence": "online food-ordering platform",
    })
    findings[4].update({
        "status": "CONFIRMED",
        "evidence": "online food-ordering platform",
    })
    findings[5].update({
        "status": "CONFIRMED",
        "evidence": "Measurable success criteria are missing",
    })
    analysis = backend_app._analysis_from_provider_response({
        "overview": source,
        "findings": findings,
        "vague_expressions": [],
        "questions": [],
    }, source)
    by_category = {item.category: item for item in analysis.findings}

    assert by_category["Project Objective"].status == "CONFIRMED"
    assert by_category["Project Constraints"].status == "MISSING"
    assert by_category["Project Constraints"].evidence == ""
    assert by_category["Project Expectations"].status == "MISSING"
    assert by_category["Project Expectations"].evidence == (
        "Measurable success criteria are missing"
    )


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


def test_fallback_keeps_evidence_in_its_relevant_categories():
    analysis = backend_app.classify_categories(
        "Build a website with checkout for freelancers. Use modern green design. Budget is $5000."
    )
    assert analysis.findings[0].status == "MISSING"
    assert "checkout" in analysis.findings[2].evidence.lower()
    assert "freelancers" in analysis.findings[1].evidence.lower()
    assert "$5000" in analysis.findings[4].evidence
    assert "platform" not in analysis.findings[4].evidence.lower()
    assert analysis.findings[3].status == "UNCLEAR"


def test_restaurant_food_ordering_fallback_categories_and_negation():
    analysis = backend_app.classify_categories(
        "The objective is an online food-ordering platform for local restaurants and diners, "
        "with a budget of ₹2 lakh and a 2-month timeline. "
        "Customers can browse menus, place food orders, and pay online. "
        "The design should be modern, clean, and responsive, but the visual direction is unclear. "
        "Measurable success criteria are missing."
    )
    findings = {item.category: item for item in analysis.findings}

    assert findings["Project Objective"].status == "CONFIRMED"
    assert "online food-ordering platform" in findings["Project Objective"].evidence
    assert findings["Users & Audience"].status == "CONFIRMED"
    assert "restaurants" in findings["Users & Audience"].evidence.lower()
    assert findings["Functionality"].status == "CONFIRMED"
    assert "food-ordering" in findings["Functionality"].evidence.lower()
    assert findings["Design"].status == "UNCLEAR"
    assert findings["Project Constraints"].status == "CONFIRMED"
    assert "₹2 lakh" in findings["Project Constraints"].evidence
    assert "2-month timeline" in findings["Project Constraints"].evidence
    assert "platform" not in findings["Project Constraints"].evidence.lower()
    assert findings["Project Expectations"].status == "MISSING"
    assert "success criteria are missing" in findings["Project Expectations"].evidence.lower()


def _api_response(content):
    return type(
        "FakeResponse",
        (),
        {
            "__enter__": lambda self: self,
            "__exit__": lambda self, *args: False,
            "read": lambda self: json.dumps({
                "choices": [{"message": {"content": content}}],
            }).encode("utf-8"),
        },
    )()


def test_openrouter_provider_sends_strict_json_schema_with_configured_model(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("OPENROUTER_MODEL", "openai/gpt-oss-20b")
    monkeypatch.setenv("OPENROUTER_TIMEOUT_SECONDS", "12")
    received = {}

    def fake_urlopen(request, timeout):
        received["url"] = request.full_url
        received["authorization"] = request.get_header("Authorization")
        received["content_type"] = request.get_header("Content-type")
        received["payload"] = json.loads(request.data)
        received["timeout"] = timeout
        return _api_response('{"result": "ok"}')

    monkeypatch.setattr(ai_provider, "urlopen", fake_urlopen)
    content = ai_provider.generate_json_completion(
        "system prompt",
        "private client notes",
        "schema_name",
        {"type": "object"},
    )

    assert content == '{"result": "ok"}'
    assert received["url"] == ai_provider.OPENROUTER_API_URL
    assert received["authorization"] == "Bearer test-openrouter-key"
    assert received["content_type"] == "application/json"
    assert received["payload"]["model"] == "openai/gpt-oss-20b"
    assert received["payload"]["response_format"]["json_schema"]["strict"] is True
    assert received["payload"]["response_format"]["json_schema"]["schema"] == {
        "type": "object",
    }
    assert received["timeout"] == 12


def test_openrouter_provider_retries_a_rate_limit_once(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    headers = Message()
    headers["Retry-After"] = "0"
    attempts = []

    def fake_urlopen(request, timeout):
        attempts.append(request)
        if len(attempts) == 1:
            raise HTTPError(request.full_url, 429, "rate limited", headers, None)
        return _api_response('{"result": "ok"}')

    monkeypatch.setattr(ai_provider, "urlopen", fake_urlopen)
    monkeypatch.setattr(ai_provider.time, "sleep", lambda _: None)

    assert ai_provider.generate_json_completion(
        "system", "user", "schema", {"type": "object"}
    ) == '{"result": "ok"}'
    assert len(attempts) == 2


def test_openrouter_provider_failure_is_sanitized_and_not_retried(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    attempts = []

    def fake_urlopen(request, timeout):
        attempts.append(request)
        body = json.dumps({
            "error": {
                "type": "authentication_error",
                "code": "invalid_api_key",
                "message": "Invalid key: test-openrouter-key",
            },
        }).encode("utf-8")
        raise HTTPError(
            request.full_url,
            401,
            "unauthorized",
            Message(),
            io.BytesIO(body),
        )

    monkeypatch.setattr(ai_provider, "urlopen", fake_urlopen)
    with pytest.raises(ai_provider.AIProviderError, match="OpenRouter rejected the API key") as error:
        ai_provider.generate_json_completion(
            "system", "user", "schema", {"type": "object"}
        )

    assert len(attempts) == 1
    assert "test-openrouter-key" not in str(error.value)
    assert error.value.status_code == 401
    assert error.value.error_category == "authentication"
    assert error.value.provider_error_type == "authentication_error"
    assert error.value.provider_error_code == "invalid_api_key"
    assert "test-openrouter-key" not in error.value.provider_error_message


@pytest.mark.parametrize(
    ("status_code", "provider_error", "category", "message"),
    [
        (
            403,
            {"type": "permission_error", "code": "access_denied"},
            "permission",
            "OpenRouter API key lacks permission for this request",
        ),
        (
            429,
            {"type": "rate_limit_error", "code": "rate_limit_exceeded"},
            "rate_limit",
            "OpenRouter rate limit reached",
        ),
        (
            400,
            {"type": "invalid_request_error", "code": "model_not_found"},
            "unsupported_model",
            "OpenRouter model is unavailable or unsupported",
        ),
        (
            400,
            {"type": "invalid_request_error", "code": "invalid_schema"},
            "malformed_request",
            "OpenRouter rejected a malformed request",
        ),
        (
            503,
            {"type": "server_error", "code": "overloaded"},
            "service_unavailable",
            "OpenRouter service is temporarily unavailable",
        ),
    ],
)
def test_openrouter_provider_classifies_http_errors(
    monkeypatch,
    status_code,
    provider_error,
    category,
    message,
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    def fake_urlopen(request, timeout):
        body = json.dumps({"error": provider_error}).encode("utf-8")
        raise HTTPError(
            request.full_url,
            status_code,
            "provider error",
            Message(),
            io.BytesIO(body),
        )

    monkeypatch.setattr(ai_provider, "urlopen", fake_urlopen)
    with pytest.raises(ai_provider.AIProviderError, match=message) as error:
        ai_provider.generate_json_completion(
            "system", "user", "schema", {"type": "object"}
        )

    assert error.value.status_code == status_code
    assert error.value.error_category == category
    assert error.value.provider_error_type == provider_error["type"]
    assert error.value.provider_error_code == provider_error["code"]


def test_openrouter_failure_logs_sanitized_provider_details(
    monkeypatch,
    caplog,
):
    client_text = "Private restaurant client note"
    api_key = "test-openrouter-key"
    monkeypatch.setenv("OPENROUTER_API_KEY", api_key)

    def fake_urlopen(request, timeout):
        body = json.dumps({
            "error": {
                "type": "invalid_request_error",
                "code": "invalid_schema",
                "message": (
                    f"Invalid schema for {client_text}; "
                    f"key={api_key}; Bearer {api_key}"
                ),
            },
        }).encode("utf-8")
        raise HTTPError(
            request.full_url,
            400,
            "bad request",
            Message(),
            io.BytesIO(body),
        )

    monkeypatch.setattr(ai_provider, "urlopen", fake_urlopen)
    monkeypatch.setattr(backend_app, "try_openrouter", real_try_openrouter)
    caplog.set_level(logging.WARNING, logger="briefready")

    analysis, status = backend_app.try_openrouter(client_text)

    assert analysis is None
    assert status == "OpenRouter rejected a malformed request"
    assert client_text not in caplog.text
    assert api_key not in caplog.text
    request_log = next(
        record for record in caplog.records
        if record.message.startswith("ai_request_failed ")
    )
    assert request_log.ai_http_status == 400
    assert request_log.ai_error_category == "malformed_request"
    assert request_log.ai_provider_error_type == "invalid_request_error"
    assert request_log.ai_provider_error_code == "invalid_schema"
    assert "[redacted]" in request_log.ai_provider_error_message


def test_openrouter_malformed_analysis_falls_back_without_logging_client_text(
    monkeypatch,
    caplog,
):
    client_text = "Private restaurant client note: invalid model output."
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setattr(
        backend_app,
        "generate_json_completion",
        lambda *args: "{malformed",
    )
    monkeypatch.setattr(backend_app, "try_openrouter", real_try_openrouter)
    caplog.set_level(logging.INFO, logger="briefready")

    analysis, status = backend_app.try_openrouter(client_text)

    assert analysis is None
    assert status == "OpenRouter returned invalid structured output"
    assert "ai_request_completed" in caplog.text
    assert "ai_response_validation_failed" in caplog.text
    assert client_text not in caplog.text
    request_log = next(
        record for record in caplog.records
        if record.message == "ai_request_completed"
    )
    assert request_log.ai_provider == "openrouter"
    assert request_log.ai_request_duration_ms >= 0


def test_analysis_returns_complete_workspace_after_one_ai_request(monkeypatch):
    raw_request = "An online food-ordering platform with checkout. Budget is ₹2 lakh."
    calls = []
    analysis = backend_app.classify_categories(raw_request)

    def fake_ai_request(text):
        calls.append(text)
        return analysis, "connected"

    monkeypatch.setattr(backend_app, "try_openrouter", fake_ai_request)
    response = client.post("/api/analyse", json={
        "title": "Restaurant Orders",
        "raw_request": raw_request,
    })

    assert response.status_code == 200
    assert calls == [raw_request]
    project = response.json()["project"]
    assert project["id"] == response.json()["id"]
    assert project["analysis"] == response.json()["analysis"]
    assert project["brief"] == response.json()["brief"]
    assert project["questions"]
    assert project["deliverables"]
    assert project["history"][0]["event"] == "Initial analysis"
    assert "owner_id" not in project
    persisted = client.get(f"/api/projects/{project['id']}").json()
    assert project["analysis"] == persisted["analysis"]
    assert project["brief"] == persisted["brief"]
    assert project["questions"] == persisted["questions"]
    assert project["deliverables"] == persisted["deliverables"]


def test_analysis_timings_do_not_log_client_content(caplog):
    private_text = "Private food client reference: do not log this."
    caplog.set_level(logging.INFO, logger="briefready")

    response = client.post("/api/analyse", json={
        "title": "Timing test",
        "raw_request": private_text,
    })

    assert response.status_code == 200
    events = {record.message for record in caplog.records}
    assert {
        "database_connect",
        "database_query_summary",
        "brief_generation",
        "project_persistence",
        "analysis_request",
    } <= events
    assert private_text not in caplog.text


def test_answers_reanalyse_and_saved_brief_updates_in_place():
    created = client.post("/api/analyse", json={
        "title": "Answer Test",
        "raw_request": "Build a mobile app. Budget is $5000.",
    }).json()
    project_id = created["id"]
    detail = created["project"]
    audience_question = next(q for q in detail["questions"] if q["category"] == "Users & Audience")
    answered = client.post(
        f"/api/projects/{project_id}/answers",
        json={"answers": {audience_question["id"]: "Freelancers building websites."}},
    )
    assert answered.status_code == 200
    answer_result = answered.json()
    assert answer_result["history_entry"]["event"] == "Clarification responses analysed"
    assert answer_result["questions"]
    assert answer_result["analysis"]["completeness"] == answer_result["completeness"]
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


def test_openrouter_configuration_requires_key_and_uses_model_defaults(monkeypatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_MODEL", raising=False)
    assert ai_provider.is_configured() is False
    assert ai_provider.get_model() == ai_provider.DEFAULT_OPENROUTER_MODEL
    with pytest.raises(ai_provider.AIProviderError, match="OpenRouter API key is not configured"):
        ai_provider.generate_json_completion("system", "user", "schema", {"type": "object"})

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("OPENROUTER_MODEL", "provider/test-model")
    assert ai_provider.is_configured() is True
    assert ai_provider.get_model() == "provider/test-model"


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (TimeoutError(), "OpenRouter request timed out"),
        (OSError("connection reset"), "OpenRouter service is unreachable"),
    ],
)
def test_openrouter_provider_handles_timeout_and_network_failures(
    monkeypatch,
    failure,
    message,
):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    def fail_urlopen(request, timeout):
        raise failure

    monkeypatch.setattr(ai_provider, "urlopen", fail_urlopen)
    with pytest.raises(ai_provider.AIProviderError, match=message):
        ai_provider.generate_json_completion(
            "system", "user", "schema", {"type": "object"}
        )


def test_openrouter_provider_falls_back_when_api_fails(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")

    def fail_urlopen(request, timeout):
        body = json.dumps({"error": {"message": "provider is unavailable"}}).encode()
        raise HTTPError(
            request.full_url, 502, "bad gateway", Message(), io.BytesIO(body)
        )

    monkeypatch.setattr(ai_provider, "urlopen", fail_urlopen)
    monkeypatch.setattr(backend_app, "try_openrouter", real_try_openrouter)
    analysis, status = backend_app.try_openrouter("Build a project.")

    assert analysis is None
    assert status == "OpenRouter service is temporarily unavailable"
    response = client.post("/api/analyse", json={
        "title": "Fallback project",
        "raw_request": "Build a project.",
    })
    assert response.status_code == 200
    assert response.json()["analysis"]["ai_status"] == status
    assert response.json()["analysis"]["findings"]
