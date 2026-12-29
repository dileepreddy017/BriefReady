import pytest
from fastapi.testclient import TestClient
import backend.app as backend_app
from backend.app import app

client = TestClient(app)
real_try_gemini = backend_app.try_gemini


@pytest.fixture(autouse=True)
def isolate_database(tmp_path, monkeypatch):
    monkeypatch.setattr(backend_app, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(backend_app, "try_gemini", lambda _: (None, "test fallback"))
    backend_app.init_db()


def test_health():
    response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert "gemini_configured" in response.json()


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
    review = client.patch(
        f"/api/projects/{project_id}/review",
        json={"reviewer": "client", "reviewed": True},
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
        json={"reviewer": "client", "reviewed": True},
    )
    assert review.status_code == 200
    refreshed = client.get(f"/api/projects/{project_id}").json()
    assert refreshed["review"]["client_reviewed_at"]
