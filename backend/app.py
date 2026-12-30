import io
import os
import re
import sqlite3
import uuid
import json
import jwt
from dotenv import load_dotenv
from datetime import datetime, timezone
from pathlib import Path
from typing import Generator, List, Literal, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from urllib.request import Request as URLRequest, urlopen

from fastapi import Depends, FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError, PyJWKClientConnectionError, PyJWKClientError
from pydantic import BaseModel, Field
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
is_production = bool(os.getenv("RENDER")) or os.getenv("ENVIRONMENT", "").lower() == "production"
default_db_path = "/var/data/briefready.db" if is_production else str(BASE_DIR / "briefready.db")
DB_PATH = Path(os.getenv("DB_PATH") or default_db_path).expanduser()
SUPABASE_URL = os.getenv("SUPABASE_URL", "").rstrip("/")
SUPABASE_PUBLISHABLE_KEY = (
    os.getenv("SUPABASE_PUBLISHABLE_KEY")
    or os.getenv("SUPABASE_ANON_KEY")
    or ""
)
if not os.getenv("DATABASE_URL"):
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)

CATEGORIES = [
    "Project Objective",
    "Users & Audience",
    "Functionality",
    "Design",
    "Project Constraints",
    "Project Expectations",
]


def utcnow():
    return datetime.now(timezone.utc).isoformat()


class DatabaseConnection:
    def __init__(self, connection, is_postgres: bool):
        self.connection = connection
        self.is_postgres = is_postgres

    def execute(self, query: str, parameters=()):
        if self.is_postgres:
            query = query.replace("?", "%s")
        return self.connection.execute(query, parameters)

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        self.connection.close()


bearer_auth = HTTPBearer(auto_error=False)
_jwks_client: Optional[PyJWKClient] = None


def _get_jwks_client() -> PyJWKClient:
    global _jwks_client
    if _jwks_client is None:
        _jwks_client = PyJWKClient(
            f"{SUPABASE_URL}/auth/v1/.well-known/jwks.json",
            cache_jwk_set=True,
            lifespan=300,
            timeout=5,
        )
    return _jwks_client


def _verify_hs256_access_token(token: str) -> str:
    if not SUPABASE_PUBLISHABLE_KEY:
        raise HTTPException(503, "Supabase publishable key is required for HS256 token verification")
    request = URLRequest(
        f"{SUPABASE_URL}/auth/v1/user",
        headers={
            "apikey": SUPABASE_PUBLISHABLE_KEY,
            "Authorization": f"Bearer {token}",
        },
    )
    try:
        with urlopen(request, timeout=5) as response:
            user = json.loads(response.read())
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise HTTPException(401, "Invalid or expired access token") from exc
        raise HTTPException(503, "Supabase Auth is temporarily unavailable") from exc
    except (URLError, TimeoutError, ValueError) as exc:
        raise HTTPException(503, "Supabase Auth is temporarily unavailable") from exc

    try:
        return str(uuid.UUID(user["id"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "Invalid Supabase user response") from exc


def verify_supabase_access_token(token: str) -> str:
    if not SUPABASE_URL:
        raise HTTPException(503, "Supabase Auth is not configured")
    try:
        header = jwt.get_unverified_header(token)
    except InvalidTokenError as exc:
        raise HTTPException(401, "Invalid or expired access token") from exc

    algorithm = header.get("alg")
    if algorithm == "HS256":
        return _verify_hs256_access_token(token)
    if algorithm not in {"ES256", "ES384", "ES512", "EdDSA", "RS256", "RS384", "RS512"}:
        raise HTTPException(401, "Unsupported access-token signing algorithm")

    try:
        signing_key = _get_jwks_client().get_signing_key_from_jwt(token).key
    except PyJWKClientConnectionError as exc:
        raise HTTPException(503, "Supabase signing keys are temporarily unavailable") from exc
    except PyJWKClientError as exc:
        raise HTTPException(401, "Invalid or expired access token") from exc

    issuer = f"{SUPABASE_URL}/auth/v1"
    try:
        claims = jwt.decode(
            token,
            signing_key,
            algorithms=[algorithm],
            audience="authenticated",
            issuer=issuer,
            options={"require": ["exp", "iss", "aud", "sub"]},
        )
        if claims.get("role") != "authenticated":
            raise InvalidTokenError("Token is not a user access token")
        return str(uuid.UUID(claims["sub"]))
    except (InvalidTokenError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(401, "Invalid or expired access token") from exc


def get_current_user(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(bearer_auth),
) -> str:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            401,
            "Bearer access token required",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return verify_supabase_access_token(credentials.credentials)


def _normalize_database_url(database_url: str) -> str:
    parsed = urlsplit(database_url)
    if parsed.password is None or "@" not in parsed.password:
        return database_url

    username = quote(unquote(parsed.username or ""), safe="")
    password = quote(unquote(parsed.password), safe="")
    hostname = parsed.hostname
    if not hostname:
        raise ValueError("DATABASE_URL must include a hostname")
    if ":" in hostname:
        hostname = f"[{hostname}]"
    if parsed.port:
        hostname = f"{hostname}:{parsed.port}"
    netloc = f"{username}:{password}@{hostname}"
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def connect_database(database_url: Optional[str] = None) -> DatabaseConnection:
    database_url = database_url or os.getenv("DATABASE_URL")
    if database_url:
        import psycopg
        from psycopg.rows import dict_row

        connection = psycopg.connect(
            _normalize_database_url(database_url),
            row_factory=dict_row,
            prepare_threshold=None,
        )
        return DatabaseConnection(connection, is_postgres=True)

    connection = sqlite3.connect(DB_PATH)
    connection.row_factory = sqlite3.Row
    return DatabaseConnection(connection, is_postgres=False)


def get_db() -> Generator[DatabaseConnection, None, None]:
    conn = connect_database()
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.executescript("""
    CREATE TABLE IF NOT EXISTS projects (
      id TEXT PRIMARY KEY, title TEXT NOT NULL, raw_request TEXT NOT NULL,
      status TEXT NOT NULL, completeness INTEGER NOT NULL,
      analysis TEXT NOT NULL, brief TEXT NOT NULL,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL, owner_id TEXT
    );
    CREATE TABLE IF NOT EXISTS questions (
      id TEXT PRIMARY KEY, project_id TEXT NOT NULL, category TEXT NOT NULL,
      question TEXT NOT NULL, answer TEXT, priority INTEGER NOT NULL,
      created_at TEXT NOT NULL,
      FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS briefs (
      id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
      content TEXT NOT NULL, share_id TEXT UNIQUE NOT NULL,
      created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
      FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS deliverables (
      id TEXT PRIMARY KEY, project_id TEXT NOT NULL, title TEXT NOT NULL,
      complete INTEGER NOT NULL DEFAULT 0,
      FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS requirement_history (
      id TEXT PRIMARY KEY, project_id TEXT NOT NULL, event TEXT NOT NULL,
      snapshot TEXT NOT NULL, created_at TEXT NOT NULL,
      FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS project_reviews (
      project_id TEXT PRIMARY KEY, client_reviewed_at TEXT,
      developer_reviewed_at TEXT, updated_at TEXT NOT NULL,
      FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
    );
        """)
        project_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(projects)")
        }
        if "owner_id" not in project_columns:
            conn.execute("ALTER TABLE projects ADD COLUMN owner_id TEXT")
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_projects_owner_updated_at "
            "ON projects(owner_id, updated_at DESC)"
        )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


if not os.getenv("DATABASE_URL"):
    init_db()

origins = [
    origin.strip()
    for origin in os.getenv(
        "CORS_ORIGINS",
        "http://localhost:5173,http://127.0.0.1:5173",
    ).split(",")
    if origin.strip()
]
if is_production and "*" in origins:
    raise RuntimeError("Wildcard CORS origins are not allowed in production")
app = FastAPI(title="BriefReady API", version="1.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


class CategoryFinding(BaseModel):
    category: str
    status: Literal["CONFIRMED", "UNCLEAR", "MISSING"]
    evidence: str = ""
    explanation: str = ""


class ClarificationQuestion(BaseModel):
    category: str
    question: str
    priority: int = 2


class Analysis(BaseModel):
    overview: str
    findings: List[CategoryFinding]
    vague_expressions: List[str] = []
    questions: List[ClarificationQuestion]
    completeness: int
    ai_status: str = "fallback"


class GenerateRequest(BaseModel):
    title: Optional[str] = None
    raw_request: str = Field(min_length=1, max_length=12000)


class AnswerRequest(BaseModel):
    answers: dict[str, str]


class BriefUpdate(BaseModel):
    title: str
    content: dict


class ReviewUpdate(BaseModel):
    reviewer: Literal["client", "developer"]
    reviewed: bool


class ShareReviewUpdate(BaseModel):
    reviewed: bool


def require_owned_project(conn: DatabaseConnection, project_id: str, user_id: str):
    project = conn.execute(
        "SELECT * FROM projects WHERE id = ? AND owner_id = ?",
        (project_id, user_id),
    ).fetchone()
    if not project:
        raise HTTPException(404, "Project not found")
    return project


QUESTION_TEMPLATES = {
    "Project Objective": "What specific outcome should this project achieve?",
    "Users & Audience": "Who are the primary users, and what do they need to accomplish?",
    "Functionality": "Which functions are essential for the first release?",
    "Design": "What visual direction, brand assets, and device requirements should guide the design?",
    "Project Constraints": "What budget, deadline, platform, or technical constraints are confirmed?",
    "Project Expectations": "What measurable success criteria or approval conditions define completion?",
}

CATEGORY_PATTERNS = {
    "Project Objective": re.compile(
        r"\b(goal|objective|aim|purpose|so that|in order to|"
        r"increase|reduce|improve|help .{1,40} to)\b",
        re.IGNORECASE,
    ),
    "Users & Audience": re.compile(
        r"\b(for (?:remote workers|freelancers|customers|students|patients|"
        r"small businesses|design teams|[a-z]+ users)|target audience|"
        r"primary users|used by|customers|remote workers|freelancers|"
        r"students|patients|testers)\b",
        re.IGNORECASE,
    ),
    "Functionality": re.compile(
        r"\b(login|authentication|checkout|payment|inquiry form|booking|"
        r"search|filter|tracker|reminder|dashboard|store locator|"
        r"notifications?|upload|chat|integration|feature|check-?ins?)\b",
        re.IGNORECASE,
    ),
    "Design": re.compile(
        r"\b(design|brand|logo|colou?rs?|visual|layout|interface|"
        r"responsive|mobile|style|typography|modern|simple|attractive|"
        r"user-friendly)\b",
        re.IGNORECASE,
    ),
    "Project Constraints": re.compile(
        r"([$€£₹]\s?\d|\bbudget\b|\bcost\b|\b(?:by|before)\s+"
        r"(?:\w+\s+){0,2}\d{1,2}|\b\d+\s*(?:weeks?|months?|days?)\b|"
        r"\bdeadline\b|\bplatform\b|\btechnology\b|\btechnical constraint\b)",
        re.IGNORECASE,
    ),
    "Project Expectations": re.compile(
        r"\b(acceptance criteria|success metric|success criteria|"
        r"approval process|sign[- ]off|definition of done|"
        r"must pass|performance target|quality standard)\b",
        re.IGNORECASE,
    ),
}

VAGUE_TERMS = ("modern", "simple", "user-friendly", "asap", "attractive", "fast", "maybe", "not sure", "ideally")


def classify_categories(raw: str, clarification_answers: Optional[dict[str, str]] = None):
    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", raw)
        if sentence.strip()
    ]
    used_evidence = set()
    findings = []
    questions = []
    vague = sorted({
        term
        for sentence in sentences
        for term in VAGUE_TERMS
        if re.search(rf"\b{re.escape(term)}\b", sentence, re.IGNORECASE)
    })
    answers = clarification_answers or {}

    for category in CATEGORIES:
        candidate = next(
            (
                sentence for sentence in sentences
                if CATEGORY_PATTERNS[category].search(sentence)
                and sentence.casefold() not in used_evidence
            ),
            "",
        )
        answer = answers.get(category, "").strip()
        if candidate:
            used_evidence.add(candidate.casefold())
        evidence_parts = [candidate] if candidate else []
        if answer:
            evidence_parts.append(f"Client clarification: {answer}")
        evidence = " ".join(evidence_parts)

        status = "MISSING"
        if candidate:
            candidate_is_vague = any(
                re.search(rf"\b{re.escape(term)}\b", candidate, re.IGNORECASE)
                for term in VAGUE_TERMS
            )
            status = "UNCLEAR" if candidate_is_vague else "CONFIRMED"
        if answer:
            unclear_answer = (
                len(answer) < 3
                or any(term in answer.casefold() for term in (
                    "not sure", "not decided", "tbd", "unknown", "depends",
                    "maybe", "idk", "whatever",
                ))
            )
            status = "UNCLEAR" if unclear_answer else "CONFIRMED"

        explanation = (
            "The request or client response gives a specific requirement."
            if status == "CONFIRMED"
            else "The information is mentioned but remains too vague to plan confidently."
            if status == "UNCLEAR"
            else "No clear requirement was provided for this category."
        )
        findings.append(CategoryFinding(
            category=category,
            status=status,
            evidence=evidence,
            explanation=explanation,
        ))
        if status != "CONFIRMED":
            question_text = QUESTION_TEMPLATES[category]
            if answer and status == "UNCLEAR":
                question_text = (
                    f"Could you clarify the {category.lower()} details with a specific "
                    "choice or value? Your response is still uncertain."
                )
            questions.append(ClarificationQuestion(
                category=category,
                question=question_text,
                priority=1 if status == "UNCLEAR" else 2,
            ))

    weights = {"CONFIRMED": 1.0, "UNCLEAR": 0.5, "MISSING": 0.0}
    completeness = round(sum(weights[item.status] for item in findings) / len(CATEGORIES) * 100)
    overview = next((sentence for sentence in sentences if sentence), "")[:300]
    return Analysis(
        overview=overview,
        findings=findings,
        vague_expressions=vague,
        questions=questions,
        completeness=completeness,
    )


def create_brief(raw: str, analysis: Analysis, title: str):
    evidence = {finding.category: finding.evidence for finding in analysis.findings}
    unresolved = [
        finding.category
        for finding in analysis.findings
        if finding.status in ("UNCLEAR", "MISSING")
    ]
    return {
        "overview": analysis.overview,
        "project_objective": evidence.get("Project Objective") or "To be confirmed",
        "users_and_audience": evidence.get("Users & Audience") or "To be confirmed",
        "functionality": evidence.get("Functionality") or "To be confirmed",
        "design_requirements": evidence.get("Design") or "To be confirmed",
        "project_constraints": evidence.get("Project Constraints") or "To be confirmed",
        "project_expectations": evidence.get("Project Expectations") or "To be confirmed",
        "assumptions": [
            f"{category} requires confirmation before implementation."
            for category in unresolved
        ] if unresolved else ["No unresolved proposal categories remain."],
        "deliverables": [
            f"{finding.category}: {finding.evidence}"
            for finding in analysis.findings
            if finding.status == "CONFIRMED" and finding.evidence
        ] or ["Confirm required deliverables after clarification."],
    }


def record_requirement_history(conn, project_id: str, event: str, analysis, brief, created_at: str):
    questions = conn.execute(
        "SELECT category, question, answer FROM questions WHERE project_id = ? ORDER BY created_at, id",
        (project_id,),
    ).fetchall()
    snapshot = {
        "analysis": analysis if isinstance(analysis, dict) else analysis.model_dump(),
        "brief": brief if isinstance(brief, dict) else json.loads(brief),
        "question_history": [dict(row) for row in questions],
    }
    conn.execute(
        "INSERT INTO requirement_history (id, project_id, event, snapshot, created_at) VALUES (?, ?, ?, ?, ?)",
        (str(uuid.uuid4()), project_id, event, json.dumps(snapshot), created_at),
    )


def try_gemini(raw: str):
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        return None, "Gemini API key is not configured"
    try:
        from google import genai
        from google.genai import types

        client = genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(timeout=30000),
        )
        prompt = f"""Analyse the following client request and return only valid JSON.
Use exactly these categories: {CATEGORIES}.
For each category return: category, status (CONFIRMED, UNCLEAR, or MISSING), evidence (direct evidence only or empty), and explanation.
Do not repeat the same sentence across categories.
Do not invent requirements.
Detect vague expressions and generate a unique clarification question for each UNCLEAR or MISSING category.
Return JSON with overview, findings, vague_expressions, and questions (category, question, priority).
Do not include markdown.
Client request and clarification answers:
{raw[:12000]}"""
        response = client.models.generate_content(
            model=os.getenv("GEMINI_MODEL", "gemini-flash-latest"),
            contents=prompt,
            config=types.GenerateContentConfig(response_mime_type="application/json"),
        )
        if not response.text:
            return None, "Gemini returned an empty response"
        data = json.loads(response.text.strip())
        if not isinstance(data.get("findings"), list):
            raise ValueError("Gemini response is missing the findings list")
        findings = []
        for finding in data["findings"]:
            status = str(finding.get("status", "MISSING")).upper()
            if status not in ("CONFIRMED", "UNCLEAR", "MISSING"):
                status = "MISSING"
            findings.append(CategoryFinding(
                category=finding.get("category", ""),
                status=status,
                evidence=finding.get("evidence", ""),
                explanation=finding.get("explanation", ""),
            ))
        by_category = {finding.category: finding for finding in findings if finding.category in CATEGORIES}
        seen_evidence = set()
        normalized_findings = []
        for category in CATEGORIES:
            finding = by_category.get(category, CategoryFinding(
                category=category,
                status="MISSING",
                explanation="No clear requirement was provided for this category.",
            ))
            evidence_key = finding.evidence.strip().casefold()
            if evidence_key and evidence_key in seen_evidence:
                finding.evidence = ""
                if finding.status == "CONFIRMED":
                    finding.status = "MISSING"
            elif evidence_key:
                seen_evidence.add(evidence_key)
            if finding.status == "CONFIRMED" and not finding.evidence.strip():
                finding.status = "MISSING"
            normalized_findings.append(finding)
        findings = normalized_findings
        question_map = {}
        for item in data.get("questions", []):
            category = item.get("category")
            question = str(item.get("question", "")).strip()
            if category in CATEGORIES and question and category not in question_map:
                question_map[category] = ClarificationQuestion(
                    category=category,
                    question=question,
                    priority=max(1, min(3, int(item.get("priority", 2)))),
                )
        questions = [
            question_map.get(finding.category) or ClarificationQuestion(
                category=finding.category,
                question=QUESTION_TEMPLATES[finding.category],
                priority=1 if finding.status == "UNCLEAR" else 2,
            )
            for finding in findings
            if finding.status != "CONFIRMED"
        ]
        weights = {"CONFIRMED": 1.0, "UNCLEAR": 0.5, "MISSING": 0.0}
        completeness = round(sum(weights[f.status] for f in findings) / len(CATEGORIES) * 100)
        return Analysis(
            overview=data.get("overview", raw[:300]),
            findings=findings,
            vague_expressions=data.get("vague_expressions", []),
            questions=questions,
            completeness=completeness,
            ai_status="connected",
        ), "connected"
    except Exception as exc:
        message = str(exc).lower()
        code = getattr(exc, "code", None)
        if callable(code):
            code = code()
        if code in (401, 403) or "api key" in message or "unauthorized" in message or "permission_denied" in message:
            return None, "Gemini rejected the API key"
        if code == 429 or "429" in message or "quota" in message or "resource_exhausted" in message:
            return None, "Gemini quota exceeded"
        if "deadline" in message or "timeout" in message or "timed out" in message:
            return None, "Gemini request timed out"
        return None, f"Gemini request failed ({type(exc).__name__})"


@app.get("/api/health")
def health():
    try:
        conn = connect_database()
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception as exc:
        raise HTTPException(503, "Database unavailable") from exc
    key_configured = bool(os.getenv("GEMINI_API_KEY"))
    return {"status": "ok", "database": "connected", "gemini_configured": key_configured}


@app.post("/api/analyse")
def analyse(
    request: GenerateRequest,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    ai_result, ai_status = try_gemini(request.raw_request)
    analysis = ai_result or classify_categories(request.raw_request)
    analysis.ai_status = ai_status
    title = request.title or "Untitled Project"
    brief = create_brief(request.raw_request, analysis, title)
    project_id = str(uuid.uuid4())
    now = utcnow()
    status = "Ready for planning" if analysis.completeness >= 75 else "Needs clarification"
    conn.execute(
        "INSERT INTO projects "
        "(id, title, raw_request, status, completeness, analysis, brief, created_at, updated_at, owner_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (project_id, title, request.raw_request, status, analysis.completeness,
         analysis.model_dump_json(), __import__("json").dumps(brief), now, now, user_id),
    )
    for question in sorted(analysis.questions, key=lambda item: item.priority):
        conn.execute(
            "INSERT INTO questions (id, project_id, category, question, answer, priority, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), project_id, question.category, question.question, None, question.priority, now),
        )
    for item in brief["deliverables"]:
        conn.execute(
            "INSERT INTO deliverables (id, project_id, title, complete) VALUES (?, ?, ?, ?)",
            (str(uuid.uuid4()), project_id, item, 0),
        )
    conn.execute(
        "INSERT INTO project_reviews (project_id, updated_at) VALUES (?, ?)",
        (project_id, now),
    )
    record_requirement_history(conn, project_id, "Initial analysis", analysis, brief, now)
    conn.commit()
    return {
        "id": project_id,
        "title": title,
        "raw_request": request.raw_request,
        "analysis": analysis.model_dump(),
        "brief": brief,
        "ai_status": ai_status,
    }


@app.get("/api/projects")
def projects(
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    rows = conn.execute(
        "SELECT * FROM projects WHERE owner_id = ? ORDER BY updated_at DESC",
        (user_id,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item.pop("owner_id", None)
        result.append(item)
    return result


@app.get("/api/projects/{project_id}")
def project_detail(
    project_id: str,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    project = require_owned_project(conn, project_id, user_id)
    questions = conn.execute("SELECT * FROM questions WHERE project_id = ? ORDER BY priority, created_at", (project_id,)).fetchall()
    deliverables = conn.execute("SELECT * FROM deliverables WHERE project_id = ?", (project_id,)).fetchall()
    history_tie_breaker = "history_order DESC" if conn.is_postgres else "rowid DESC"
    history = conn.execute(
        "SELECT id, event, snapshot, created_at FROM requirement_history "
        f"WHERE project_id = ? ORDER BY created_at DESC, {history_tie_breaker}",
        (project_id,),
    ).fetchall()
    review = conn.execute("SELECT * FROM project_reviews WHERE project_id = ?", (project_id,)).fetchone()
    data = dict(project)
    data.pop("owner_id", None)
    data["analysis"] = __import__("json").loads(project["analysis"])
    data["brief"] = __import__("json").loads(project["brief"])
    data["questions"] = [dict(row) for row in questions]
    data["deliverables"] = [dict(row) for row in deliverables]
    data["history"] = [
        {**dict(row), "snapshot": json.loads(row["snapshot"])}
        for row in history
    ]
    data["review"] = dict(review) if review else {
        "client_reviewed_at": None,
        "developer_reviewed_at": None,
    }
    return data


@app.patch("/api/projects/{project_id}")
def update_project(
    project_id: str,
    payload: dict,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    project = require_owned_project(conn, project_id, user_id)
    title = payload.get("title", project["title"])
    status = payload.get("status", project["status"])
    conn.execute("UPDATE projects SET title = ?, status = ?, updated_at = ? WHERE id = ?", (title, status, utcnow(), project_id))
    conn.commit()
    return {"id": project_id, "title": title, "status": status}


@app.delete("/api/projects/{project_id}")
def delete_project(
    project_id: str,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    require_owned_project(conn, project_id, user_id)
    conn.execute("DELETE FROM deliverables WHERE project_id = ?", (project_id,))
    conn.execute("DELETE FROM questions WHERE project_id = ?", (project_id,))
    conn.execute("DELETE FROM briefs WHERE project_id = ?", (project_id,))
    conn.execute("DELETE FROM requirement_history WHERE project_id = ?", (project_id,))
    conn.execute("DELETE FROM project_reviews WHERE project_id = ?", (project_id,))
    conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))
    conn.commit()
    return {"deleted": True}


@app.post("/api/projects/{project_id}/answers")
def submit_answers(
    project_id: str,
    payload: AnswerRequest,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    project = require_owned_project(conn, project_id, user_id)
    for question_id, answer in payload.answers.items():
        question = conn.execute(
            "SELECT id FROM questions WHERE id = ? AND project_id = ?",
            (question_id, project_id),
        ).fetchone()
        if not question:
            raise HTTPException(400, "A clarification question does not belong to this project")
        conn.execute(
            "UPDATE questions SET answer = ? WHERE id = ? AND project_id = ?",
            (answer.strip() or None, question_id, project_id),
        )
    rows = conn.execute("SELECT * FROM questions WHERE project_id = ?", (project_id,)).fetchall()
    answered_rows = [row for row in rows if row["answer"]]
    answers_by_category = {}
    for row in answered_rows:
        answers_by_category[row["category"]] = row["answer"]
    answer_text = "\n".join(
        f"{row['category']}: {row['answer']}"
        for row in answered_rows
    )
    combined = f"{project['raw_request']}\n\nClarification responses:\n{answer_text}"
    ai_result, ai_status = try_gemini(combined)
    analysis = ai_result or classify_categories(project["raw_request"], answers_by_category)
    analysis.ai_status = ai_status
    brief = create_brief(combined, analysis, project["title"])
    now = utcnow()
    for question in analysis.questions:
        exists = conn.execute(
            "SELECT 1 FROM questions WHERE project_id = ? AND category = ? AND question = ?",
            (project_id, question.category, question.question),
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO questions (id, project_id, category, question, answer, priority, created_at) VALUES (?, ?, ?, ?, NULL, ?, ?)",
                (str(uuid.uuid4()), project_id, question.category, question.question, question.priority, now),
            )
    conn.execute(
        "UPDATE projects SET analysis = ?, brief = ?, completeness = ?, status = ?, updated_at = ? WHERE id = ?",
        (
            __import__("json").dumps(analysis.model_dump()),
            __import__("json").dumps(brief),
            analysis.completeness,
            "Ready for planning" if analysis.completeness >= 75 else "Needs clarification",
            now,
            project_id,
        ),
    )
    record_requirement_history(conn, project_id, "Clarification responses analysed", analysis, brief, now)
    conn.commit()
    return {
        "completeness": analysis.completeness,
        "answered": len(answered_rows),
        "status": "Ready for planning" if analysis.completeness >= 75 else "Needs clarification",
        "ai_status": ai_status,
    }


@app.put("/api/projects/{project_id}/brief")
def save_brief(
    project_id: str,
    payload: BriefUpdate,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    project = require_owned_project(conn, project_id, user_id)
    now = utcnow()
    content = __import__("json").dumps(payload.content)
    previous_brief = json.loads(project["brief"])
    existing = conn.execute(
        "SELECT id, share_id FROM briefs WHERE project_id = ? ORDER BY updated_at DESC LIMIT 1",
        (project_id,),
    ).fetchone()
    if existing:
        brief_id = existing["id"]
        share_id = existing["share_id"]
        conn.execute(
            "UPDATE briefs SET title = ?, content = ?, updated_at = ? WHERE id = ?",
            (payload.title, content, now, brief_id),
        )
    else:
        brief_id = str(uuid.uuid4())
        share_id = str(uuid.uuid4())
        conn.execute(
            "INSERT INTO briefs (id, project_id, title, content, share_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (brief_id, project_id, payload.title, content, share_id, now, now),
        )
    conn.execute("UPDATE projects SET title = ?, brief = ?, updated_at = ? WHERE id = ?", (payload.title, content, now, project_id))
    if previous_brief != payload.content:
        record_requirement_history(
            conn,
            project_id,
            "Project brief edited",
            json.loads(project["analysis"]),
            payload.content,
            now,
        )
    conn.commit()
    return {"id": brief_id, "share_id": share_id, "title": payload.title}


@app.get("/api/briefs")
def briefs(
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    rows = conn.execute(
        "SELECT b.*, p.raw_request FROM briefs b JOIN projects p ON p.id = b.project_id "
        "WHERE p.owner_id = ? ORDER BY b.updated_at DESC",
        (user_id,),
    ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["content"] = __import__("json").loads(item["content"])
        result.append(item)
    return result


@app.get("/api/share/{share_id}")
def shared_brief(share_id: str, conn: DatabaseConnection = Depends(get_db)):
    row = conn.execute(
        """SELECT b.title, b.content, r.client_reviewed_at
        FROM briefs b JOIN projects p ON p.id = b.project_id
        LEFT JOIN project_reviews r ON r.project_id = p.id
        WHERE b.share_id = ?""",
        (share_id,),
    ).fetchone()
    if not row:
        raise HTTPException(404, "Shared brief not found")
    item = dict(row)
    item["content"] = __import__("json").loads(item["content"])
    item["review"] = {"client_reviewed_at": item.pop("client_reviewed_at")}
    return item


@app.patch("/api/share/{share_id}/review")
def update_shared_client_review(
    share_id: str,
    payload: ShareReviewUpdate,
    conn: DatabaseConnection = Depends(get_db),
):
    brief = conn.execute(
        "SELECT project_id FROM briefs WHERE share_id = ?",
        (share_id,),
    ).fetchone()
    if not brief:
        raise HTTPException(404, "Shared brief not found")
    now = utcnow()
    conn.execute(
        "INSERT INTO project_reviews (project_id, updated_at) VALUES (?, ?) "
        "ON CONFLICT(project_id) DO NOTHING",
        (brief["project_id"], now),
    )
    reviewed_at = now if payload.reviewed else None
    conn.execute(
        "UPDATE project_reviews SET client_reviewed_at = ?, updated_at = ? WHERE project_id = ?",
        (reviewed_at, now, brief["project_id"]),
    )
    review = conn.execute(
        "SELECT client_reviewed_at FROM project_reviews WHERE project_id = ?",
        (brief["project_id"],),
    ).fetchone()
    conn.commit()
    return dict(review)


@app.delete("/api/briefs/{brief_id}")
def delete_brief(
    brief_id: str,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    brief = conn.execute(
        "SELECT b.id FROM briefs b JOIN projects p ON p.id = b.project_id "
        "WHERE b.id = ? AND p.owner_id = ?",
        (brief_id, user_id),
    ).fetchone()
    if not brief:
        raise HTTPException(404, "Brief not found")
    conn.execute("DELETE FROM briefs WHERE id = ?", (brief_id,))
    conn.commit()
    return {"deleted": True}


@app.patch("/api/projects/{project_id}/deliverables/{deliverable_id}")
def toggle_deliverable(
    project_id: str,
    deliverable_id: str,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    require_owned_project(conn, project_id, user_id)
    row = conn.execute("SELECT complete FROM deliverables WHERE id = ? AND project_id = ?", (deliverable_id, project_id)).fetchone()
    if not row:
        raise HTTPException(404, "Deliverable not found")
    complete = 0 if row["complete"] else 1
    conn.execute("UPDATE deliverables SET complete = ? WHERE id = ?", (complete, deliverable_id))
    conn.commit()
    return {"complete": bool(complete)}


@app.patch("/api/projects/{project_id}/review")
def update_project_review(
    project_id: str,
    payload: ReviewUpdate,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    require_owned_project(conn, project_id, user_id)
    now = utcnow()
    conn.execute(
        "INSERT INTO project_reviews (project_id, updated_at) VALUES (?, ?) ON CONFLICT(project_id) DO NOTHING",
        (project_id, now),
    )
    column = "client_reviewed_at" if payload.reviewer == "client" else "developer_reviewed_at"
    reviewed_at = now if payload.reviewed else None
    conn.execute(
        f"UPDATE project_reviews SET {column} = ?, updated_at = ? WHERE project_id = ?",
        (reviewed_at, now, project_id),
    )
    review = conn.execute(
        "SELECT client_reviewed_at, developer_reviewed_at, updated_at FROM project_reviews WHERE project_id = ?",
        (project_id,),
    ).fetchone()
    conn.commit()
    return dict(review)


@app.post("/api/import")
async def import_file(
    file: UploadFile = File(...),
    user_id: str = Depends(get_current_user),
):
    if file.size and file.size > 5 * 1024 * 1024:
        raise HTTPException(413, "File exceeds 5 MB")
    name = (file.filename or "").lower()
    data = await file.read()
    if not data:
        raise HTTPException(400, "The uploaded file is empty")
    if name.endswith(".txt") or name.endswith(".md"):
        text = data.decode("utf-8", errors="replace")
    elif name.endswith(".pdf"):
        try:
            from pypdf import PdfReader
            text = "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(data)).pages)
        except Exception:
            raise HTTPException(400, "Unreadable PDF")
    elif name.endswith(".docx"):
        try:
            from docx import Document
            text = "\n".join(p.text for p in Document(io.BytesIO(data)).paragraphs)
        except Exception:
            raise HTTPException(400, "Unreadable DOCX")
    else:
        raise HTTPException(400, "Unsupported file type. Use TXT, PDF, or DOCX.")
    text = text.strip()
    if not text:
        raise HTTPException(400, "No readable text was found")
    return {"filename": file.filename, "text": text[:12000]}


@app.get("/api/projects/{project_id}/pdf")
def project_pdf(
    project_id: str,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    project = require_owned_project(conn, project_id, user_id)
    brief = __import__("json").loads(project["brief"])
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=letter)
    width, height = letter
    y = height - 60
    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawString(50, y, project["title"][:80])
    y -= 40
    pdf.setFont("Helvetica", 10)
    for key, value in brief.items():
        heading = key.replace("_", " ").title()
        text = "\n".join(value) if isinstance(value, list) else str(value)
        pdf.setFont("Helvetica-Bold", 11)
        pdf.drawString(50, y, heading)
        y -= 16
        pdf.setFont("Helvetica", 9)
        for line in textwrap(text, 95):
            pdf.drawString(50, y, line)
            y -= 12
            if y < 50:
                pdf.showPage()
                y = height - 50
    pdf.save()
    buffer.seek(0)
    return StreamingResponse(buffer, media_type="application/pdf", headers={"Content-Disposition": f'attachment; filename="{project["title"][:30].replace(" ", "-")}.pdf"'})


def textwrap(text: str, width: int):
    words = str(text).split()
    line = ""
    for word in words:
        if len(line + " " + word) > width:
            yield line
            line = word
        else:
            line = (line + " " + word).strip()
    if line:
        yield line
