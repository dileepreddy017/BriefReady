import io
import logging
import os
import re
import sqlite3
import time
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

if __package__:
    from .ai_provider import (
        AIProviderError,
        generate_json_completion,
        is_configured as is_ai_configured,
    )
else:
    from ai_provider import (
        AIProviderError,
        generate_json_completion,
        is_configured as is_ai_configured,
    )

logger = logging.getLogger("briefready")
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
    def __init__(
        self,
        connection,
        is_postgres: bool,
        connect_duration_ms: float = 0,
    ):
        self.connection = connection
        self.is_postgres = is_postgres
        self.connect_duration_ms = connect_duration_ms
        self.query_count = 0
        self.query_duration_ms = 0.0

    def execute(self, query: str, parameters=()):
        if self.is_postgres:
            query = query.replace("?", "%s")
        started = time.perf_counter()
        try:
            return self.connection.execute(query, parameters)
        finally:
            self.query_count += 1
            self.query_duration_ms += (time.perf_counter() - started) * 1000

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
    backend = "postgresql" if database_url else "sqlite"
    started = time.perf_counter()
    succeeded = False
    try:
        if database_url:
            import psycopg
            from psycopg.rows import dict_row

            connection = psycopg.connect(
                _normalize_database_url(database_url),
                row_factory=dict_row,
                prepare_threshold=None,
            )
            succeeded = True
            return DatabaseConnection(
                connection,
                is_postgres=True,
                connect_duration_ms=(time.perf_counter() - started) * 1000,
            )

        connection = sqlite3.connect(DB_PATH)
        connection.row_factory = sqlite3.Row
        succeeded = True
        return DatabaseConnection(
            connection,
            is_postgres=False,
            connect_duration_ms=(time.perf_counter() - started) * 1000,
        )
    finally:
        logger.info(
            "database_connect",
            extra={
                "database_backend": backend,
                "database_connect_succeeded": succeeded,
                "database_connect_duration_ms": round(
                    (time.perf_counter() - started) * 1000,
                    2,
                ),
            },
        )


def get_db() -> Generator[DatabaseConnection, None, None]:
    conn = connect_database()
    try:
        yield conn
    except BaseException:
        conn.rollback()
        raise
    finally:
        logger.info(
            "database_query_summary",
            extra={
                "database_backend": "postgresql" if conn.is_postgres else "sqlite",
                "database_connect_duration_ms": round(conn.connect_duration_ms, 2),
                "database_query_count": conn.query_count,
                "database_query_duration_ms": round(conn.query_duration_ms, 2),
            },
        )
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


@app.middleware("http")
async def log_analysis_request_duration(request, call_next):
    if request.method == "POST" and request.url.path == "/api/analyse":
        operation = "analysis_request"
    elif (
        request.method == "POST"
        and re.fullmatch(r"/api/projects/[^/]+/answers", request.url.path)
    ):
        operation = "analysis_update_request"
    else:
        return await call_next(request)

    started = time.perf_counter()
    response = None
    try:
        response = await call_next(request)
        return response
    finally:
        logger.info(
            operation,
            extra={
                "request_duration_ms": round(
                    (time.perf_counter() - started) * 1000,
                    2,
                ),
                "http_status": response.status_code if response else 500,
            },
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

CATEGORY_EVIDENCE_PATTERNS = {
    "Project Objective": (
        re.compile(
            r"\b(?:online\s+)?(?:food[\s-]+ordering|food delivery|"
            r"restaurant ordering)\s+(?:platform|app|website|service)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:goal|objective|aim|purpose)\b[^,.!?;\n]{0,100}",
            re.IGNORECASE,
        ),
    ),
    "Users & Audience": (
        re.compile(
            r"\b(?:target audience|primary users?|users? are|used by|"
            r"for (?:remote workers|freelancers|customers|students|patients|"
            r"small businesses|design teams|local restaurants?|restaurants?))\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:customers?|diners?|restaurants?|restaurant owners?|restaurant staff|"
            r"remote workers|freelancers|students|patients|testers)\b",
            re.IGNORECASE,
        ),
    ),
    "Functionality": (
        re.compile(
            r"\b(?:food[\s-]+ordering|place\s+(?:food\s+)?orders?|"
            r"order food|browse\s+(?:the\s+)?(?:restaurant\s+)?menus?|"
            r"track\s+(?:an?\s+)?orders?|checkout|payments?|bookings?|"
            r"search|filters?|dashboards?|notifications?|upload|chat|"
            r"inquiry forms?|integrations?|login|authentication)\b",
            re.IGNORECASE,
        ),
    ),
    "Design": (
        re.compile(
            r"\bvisual\s+(?:direction|style|identity)\s+"
            r"(?:(?:is|remains|still)\s+)?(?:unclear|undecided|unspecified)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:design|brand|logo|colou?rs?|layout|interface|responsive|"
            r"mobile|typography|modern|clean|simple|attractive|user-friendly)\b",
            re.IGNORECASE,
        ),
    ),
    "Project Constraints": (
        re.compile(
            r"\b(?:project\s+)?budget\b"
            r"(?:\s+(?:is|of|up to|around))?\s*"
            r"(?:(?:(?:₹|INR\b|Rs\.?|[$€£])\s*)?"
            r"\d[\d,]*(?:\.\d+)?(?:\s*(?:lakh(?:s)?|lac|crore|cr))?)?",
            re.IGNORECASE,
        ),
        re.compile(
            r"(?:₹|[$€£])\s?\d[\d,]*(?:\.\d+)?"
            r"(?:\s*(?:lakh(?:s)?|lac|crore|cr))?"
            r"\s*(?:project\s+)?(?:budget|limit|cap)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b\d+\s*[- ]?(?:days?|weeks?|months?|years?)"
            r"(?:\s+(?:project\s+)?(?:timeline|deadline))?\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:deadline|timeline|due date)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:by|before|due on)\s+"
            r"(?:\d{1,2}(?:st|nd|rd|th)?(?:[/-]\d{1,2}(?:[/-]\d{2,4})?)?"
            r"|[A-Za-z]+\s+\d{1,2}(?:,?\s+\d{4})?)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:must use|must run on|only supports?)\s+"
            r"(?:[A-Za-z0-9_.+-]+\s*){1,5}|"
            r"\btechnical constraint\b",
            re.IGNORECASE,
        ),
    ),
    "Project Expectations": (
        re.compile(
            r"\b(?:no|missing|lack of|without)\b[^.!?\n]{0,50}"
            r"\b(?:measurable\s+)?(?:success|acceptance)\s+(?:criteria|metrics)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:measurable\s+)?(?:success|acceptance)\s+"
            r"(?:criteria|metrics)\b[^.!?\n]{0,40}"
            r"\b(?:missing|not\s+(?:yet\s+)?(?:defined|specified|established|"
            r"provided|set)|absent|unclear|undefined)\b",
            re.IGNORECASE,
        ),
        re.compile(
            r"\b(?:measurable\s+)?(?:success|acceptance)\s+(?:criteria|metrics)\b|"
            r"\b(?:approval process|sign[- ]off|definition of done|"
            r"performance target|quality standard)\b",
            re.IGNORECASE,
        ),
    ),
}

VAGUE_TERMS = (
    "modern", "clean", "simple", "user-friendly", "asap", "attractive",
    "fast", "maybe", "not sure", "ideally",
)
EXPECTATION_NEGATION = re.compile(
    r"\b(?:no|missing|lack of|without)\b[^.!?\n]{0,50}"
    r"\b(?:measurable\s+)?(?:success|acceptance)\s+(?:criteria|metrics)\b|"
    r"\b(?:measurable\s+)?(?:success|acceptance)\s+(?:criteria|metrics)\b"
    r"[^.!?\n]{0,40}\b(?:missing|not\s+(?:yet\s+)?(?:defined|specified|"
    r"established|provided|set)|absent|unclear|undefined)\b",
    re.IGNORECASE,
)
UNCERTAINTY_PATTERN = re.compile(
    r"\b(?:unclear|not sure|not decided|undecided|unknown|tbd|"
    r"to be determined|not specified|unspecified|uncertain)\b",
    re.IGNORECASE,
)
MISSING_PATTERN = re.compile(
    r"\b(?:no|none|missing|not identified|not defined|not provided|"
    r"not established|not set|absent)\b",
    re.IGNORECASE,
)


def _extract_category_evidence(raw: str, category: str) -> str:
    patterns = CATEGORY_EVIDENCE_PATTERNS[category]
    evidence = []
    seen = set()
    for sentence in re.split(r"(?<=[.!?])\s+|\n+", raw):
        sentence_patterns = patterns
        if category == "Project Objective":
            product_pattern = patterns[0]
            if product_pattern.search(sentence):
                sentence_patterns = (product_pattern,)
        if category == "Project Expectations":
            negative_patterns = patterns[:2]
            sentence_patterns = (
                negative_patterns
                if any(pattern.search(sentence) for pattern in negative_patterns)
                else patterns[2:]
            )
        elif category == "Project Constraints" and patterns[2].search(sentence):
            sentence_patterns = tuple(
                pattern for index, pattern in enumerate(patterns)
                if index != 3
            )
        for pattern in sentence_patterns:
            for match in pattern.finditer(sentence):
                snippet = match.group(0).strip(" \t,;:")
                if category == "Project Objective":
                    constraint_marker = re.search(
                        r"\b(?:budget|timeline|deadline|due date|success criteria|"
                        r"acceptance criteria)\b|"
                        r"\bwithin\s+\d+\s*[- ]?(?:days?|weeks?|months?|years?)\b|"
                        r"(?:₹|[$€£])\s?\d|"
                        r"\b\d+\s*[- ]?(?:days?|weeks?|months?|years?)\b",
                        snippet,
                        re.IGNORECASE,
                    )
                    if constraint_marker:
                        snippet = snippet[:constraint_marker.start()].strip()
                key = snippet.casefold()
                if snippet and key not in seen:
                    evidence.append(snippet)
                    seen.add(key)
    return "; ".join(evidence)


def _is_explicitly_missing(category: str, text: str) -> bool:
    if category == "Project Expectations":
        return bool(EXPECTATION_NEGATION.search(text))
    return bool(MISSING_PATTERN.search(text))


def _is_unclear(category: str, text: str) -> bool:
    if any(
        re.search(rf"\b{re.escape(term)}\b", text, re.IGNORECASE)
        for term in VAGUE_TERMS
    ):
        return True
    if UNCERTAINTY_PATTERN.search(text):
        return True
    if category == "Project Constraints":
        if re.search(r"\bbudget\b", text, re.IGNORECASE) and not re.search(
            r"(?:₹|[$€£]|\bINR\b|\bRs\.?)?\s*\d[\d,]*(?:\.\d+)?",
            text,
            re.IGNORECASE,
        ):
            return True
        if re.search(r"\b(?:deadline|timeline|due date)\b", text, re.IGNORECASE) and not re.search(
            r"\b\d+\s*[- ]?(?:days?|weeks?|months?|years?)\b|\b\d{1,2}[/-]\d{1,2}\b",
            text,
            re.IGNORECASE,
        ):
            return True
    return False


def classify_categories(raw: str, clarification_answers: Optional[dict[str, str]] = None):
    sentences = [
        sentence.strip()
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", raw)
        if sentence.strip()
    ]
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
        candidate = _extract_category_evidence(raw, category)
        answer = answers.get(category, "").strip()
        evidence_parts = [candidate] if candidate else []
        if answer:
            evidence_parts.append(f"Client clarification: {answer}")
        evidence = " ".join(evidence_parts)

        status = "MISSING"
        if candidate:
            if _is_explicitly_missing(category, candidate):
                status = "MISSING"
            else:
                status = "UNCLEAR" if _is_unclear(category, candidate) else "CONFIRMED"
        if answer:
            if _is_explicitly_missing(category, answer):
                status = "MISSING"
            else:
                unclear_answer = len(answer) < 3 or _is_unclear(category, answer) or any(
                    term in answer.casefold()
                    for term in ("depends", "idk", "whatever")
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
    started = time.perf_counter()
    evidence = {finding.category: finding.evidence for finding in analysis.findings}
    unresolved = [
        finding.category
        for finding in analysis.findings
        if finding.status in ("UNCLEAR", "MISSING")
    ]
    brief = {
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
    logger.info(
        "brief_generation",
        extra={
            "brief_generation_duration_ms": round(
                (time.perf_counter() - started) * 1000,
                2,
            ),
        },
    )
    return brief


def record_requirement_history(
    conn,
    project_id: str,
    event: str,
    analysis,
    brief,
    created_at: str,
    question_history: Optional[list[dict]] = None,
):
    if question_history is None:
        questions = conn.execute(
            "SELECT category, question, answer FROM questions "
            "WHERE project_id = ? ORDER BY created_at, id",
            (project_id,),
        ).fetchall()
        question_history = [dict(row) for row in questions]
    history_id = str(uuid.uuid4())
    snapshot = {
        "analysis": analysis if isinstance(analysis, dict) else analysis.model_dump(),
        "brief": brief if isinstance(brief, dict) else json.loads(brief),
        "question_history": question_history,
    }
    conn.execute(
        "INSERT INTO requirement_history (id, project_id, event, snapshot, created_at) VALUES (?, ?, ?, ?, ?)",
        (history_id, project_id, event, json.dumps(snapshot), created_at),
    )
    return {
        "id": history_id,
        "event": event,
        "snapshot": snapshot,
        "created_at": created_at,
    }


ANALYSIS_RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "overview": {"type": "string"},
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": CATEGORIES},
                    "status": {
                        "type": "string",
                        "enum": ["CONFIRMED", "UNCLEAR", "MISSING"],
                    },
                    "evidence": {"type": "string"},
                    "explanation": {"type": "string"},
                },
                "required": ["category", "status", "evidence", "explanation"],
                "additionalProperties": False,
            },
        },
        "vague_expressions": {
            "type": "array",
            "items": {"type": "string"},
        },
        "questions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "enum": CATEGORIES},
                    "question": {"type": "string"},
                    "priority": {"type": "integer"},
                },
                "required": ["category", "question", "priority"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["overview", "findings", "vague_expressions", "questions"],
    "additionalProperties": False,
}

ANALYSIS_SYSTEM_PROMPT = f"""Analyse client requirements using exactly these six categories: {CATEGORIES}.
Return one finding for each category, with status CONFIRMED, UNCLEAR, or MISSING.
Use short, direct quotations from the client text as evidence; never invent or paraphrase evidence.
A sentence may provide evidence for multiple categories, but assign only category-relevant phrases.
Do not classify a product description such as an online food-ordering platform as a budget, timeline, or technical constraint.
Recognize ordering, menu browsing, placing food orders, checkout, and order tracking as functionality when stated.
Treat negative statements accurately: if success criteria are stated to be missing, the Project Expectations status is MISSING.
Generate a unique clarification question for each UNCLEAR or MISSING category.
Return the required JSON fields only."""


def _analysis_from_provider_response(data: dict, source: str) -> Analysis:
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        raise ValueError("OpenRouter response is missing the findings list")
    supplied_findings = data["findings"]
    by_category = {}
    for item in supplied_findings:
        if not isinstance(item, dict):
            raise ValueError("OpenRouter response contains an invalid finding")
        category = item.get("category")
        if category not in CATEGORIES or category in by_category:
            raise ValueError("OpenRouter response contains invalid categories")
        status = item.get("status")
        evidence = item.get("evidence")
        explanation = item.get("explanation")
        if (
            status not in ("CONFIRMED", "UNCLEAR", "MISSING")
            or not isinstance(evidence, str)
            or not isinstance(explanation, str)
        ):
            raise ValueError("OpenRouter response contains an invalid finding")
        evidence = evidence.strip()
        if evidence and evidence.casefold() not in source.casefold():
            raise ValueError("OpenRouter response contains evidence absent from the source")
        if category == "Project Constraints" and evidence and not re.search(
            r"\bbudget\b|"
            r"(?:₹|[$€£]|\bINR\b|\bRs\.?)\s?\d|"
            r"\b\d+\s*[- ]?(?:days?|weeks?|months?|years?)\b|"
            r"\b(?:deadline|timeline|due date|must use|must run on|"
            r"only supports?|technical constraint)\b",
            evidence,
            re.IGNORECASE,
        ):
            status = "MISSING"
            evidence = ""
            explanation = "No budget, timeline, or technical constraint was provided."
        if category == "Project Expectations" and EXPECTATION_NEGATION.search(evidence):
            status = "MISSING"
        if status == "CONFIRMED" and not evidence:
            raise ValueError("OpenRouter marked a category confirmed without evidence")
        by_category[category] = CategoryFinding(
            category=category,
            status=status,
            evidence=evidence,
            explanation=explanation,
        )
    if set(by_category) != set(CATEGORIES):
        raise ValueError("OpenRouter response does not contain all six categories")

    vague_expressions = data.get("vague_expressions")
    questions_data = data.get("questions")
    overview = data.get("overview")
    if (
        not isinstance(vague_expressions, list)
        or not all(isinstance(item, str) for item in vague_expressions)
        or not isinstance(questions_data, list)
        or not isinstance(overview, str)
    ):
        raise ValueError("OpenRouter response contains invalid analysis fields")

    question_map = {}
    for item in questions_data:
        if not isinstance(item, dict):
            raise ValueError("OpenRouter response contains an invalid question")
        category = item.get("category")
        question = item.get("question")
        priority = item.get("priority")
        if (
            category not in CATEGORIES
            or not isinstance(question, str)
            or not question.strip()
            or not isinstance(priority, int)
            or isinstance(priority, bool)
        ):
            raise ValueError("OpenRouter response contains an invalid question")
        if category not in question_map:
            question_map[category] = ClarificationQuestion(
                category=category,
                question=question.strip(),
                priority=max(1, min(3, priority)),
            )

    findings = [by_category[category] for category in CATEGORIES]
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
    completeness = round(
        sum(weights[finding.status] for finding in findings) / len(CATEGORIES) * 100
    )
    return Analysis(
        overview=overview.strip() or source[:300],
        findings=findings,
        vague_expressions=list(dict.fromkeys(vague_expressions)),
        questions=questions,
        completeness=completeness,
        ai_status="connected",
    )


def try_openrouter(raw: str):
    if not is_ai_configured():
        return None, "OpenRouter API key is not configured"
    source = raw[:12000]
    started = time.perf_counter()
    try:
        response_text = generate_json_completion(
            ANALYSIS_SYSTEM_PROMPT,
            source,
            "briefready_requirement_analysis",
            ANALYSIS_RESPONSE_SCHEMA,
        )
    except AIProviderError as exc:
        error_details = {
            "ai_provider": "openrouter",
            "ai_http_status": exc.status_code,
            "ai_error_category": exc.error_category,
            "ai_provider_error_type": exc.provider_error_type,
            "ai_provider_error_code": exc.provider_error_code,
            "ai_provider_error_message": exc.provider_error_message,
        }
        logger.warning(
            "ai_request_failed %s",
            json.dumps(error_details, separators=(",", ":"), ensure_ascii=True),
            extra={
                "ai_provider": "openrouter",
                "ai_request_duration_ms": round(
                    (time.perf_counter() - started) * 1000,
                    2,
                ),
                "ai_http_status": exc.status_code,
                "ai_error_type": type(exc).__name__,
                "ai_error_category": exc.error_category,
                "ai_provider_error_type": exc.provider_error_type,
                "ai_provider_error_code": exc.provider_error_code,
                "ai_provider_error_message": exc.provider_error_message,
            },
        )
        return None, str(exc)

    logger.info(
        "ai_request_completed",
        extra={
            "ai_provider": "openrouter",
            "ai_request_duration_ms": round(
                (time.perf_counter() - started) * 1000,
                2,
            ),
            "ai_request_succeeded": True,
        },
    )
    try:
        data = json.loads(response_text)
        analysis = _analysis_from_provider_response(data, source)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        logger.warning(
            "ai_response_validation_failed",
            extra={
                "ai_provider": "openrouter",
                "ai_error_type": type(exc).__name__,
            },
        )
        return None, "OpenRouter returned invalid structured output"
    return analysis, "connected"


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
    return {
        "status": "ok",
        "database": "connected",
        "ai_configured": is_ai_configured(),
        "gemini_configured": False,
    }


@app.post("/api/analyse")
def analyse(
    request: GenerateRequest,
    conn: DatabaseConnection = Depends(get_db),
    user_id: str = Depends(get_current_user),
):
    ai_result, ai_status = try_openrouter(request.raw_request)
    analysis = ai_result or classify_categories(request.raw_request)
    analysis.ai_status = ai_status
    title = request.title or "Untitled Project"
    brief = create_brief(request.raw_request, analysis, title)
    project_id = str(uuid.uuid4())
    now = utcnow()
    status = "Ready for planning" if analysis.completeness >= 75 else "Needs clarification"
    persistence_started = time.perf_counter()
    conn.execute(
        "INSERT INTO projects "
        "(id, title, raw_request, status, completeness, analysis, brief, created_at, updated_at, owner_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (project_id, title, request.raw_request, status, analysis.completeness,
         analysis.model_dump_json(), __import__("json").dumps(brief), now, now, user_id),
    )
    question_rows = []
    for question in sorted(analysis.questions, key=lambda item: item.priority):
        question_row = {
            "id": str(uuid.uuid4()),
            "project_id": project_id,
            "category": question.category,
            "question": question.question,
            "answer": None,
            "priority": question.priority,
            "created_at": now,
        }
        conn.execute(
            "INSERT INTO questions (id, project_id, category, question, answer, priority, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                question_row["id"],
                project_id,
                question.category,
                question.question,
                None,
                question.priority,
                now,
            ),
        )
        question_rows.append(question_row)
    deliverable_rows = []
    for item in brief["deliverables"]:
        deliverable_row = {
            "id": str(uuid.uuid4()),
            "project_id": project_id,
            "title": item,
            "complete": 0,
        }
        conn.execute(
            "INSERT INTO deliverables (id, project_id, title, complete) VALUES (?, ?, ?, ?)",
            (deliverable_row["id"], project_id, item, 0),
        )
        deliverable_rows.append(deliverable_row)
    conn.execute(
        "INSERT INTO project_reviews (project_id, updated_at) VALUES (?, ?)",
        (project_id, now),
    )
    question_history = [
        {
            "category": question["category"],
            "question": question["question"],
            "answer": question["answer"],
        }
        for question in sorted(
            question_rows,
            key=lambda item: (item["created_at"], item["id"]),
        )
    ]
    history_entry = record_requirement_history(
        conn,
        project_id,
        "Initial analysis",
        analysis,
        brief,
        now,
        question_history=question_history,
    )
    conn.commit()
    logger.info(
        "project_persistence",
        extra={
            "persistence_operation": "initial_analysis",
            "persistence_duration_ms": round(
                (time.perf_counter() - persistence_started) * 1000,
                2,
            ),
        },
    )
    project_data = {
        "id": project_id,
        "title": title,
        "raw_request": request.raw_request,
        "status": status,
        "completeness": analysis.completeness,
        "analysis": analysis.model_dump(),
        "brief": brief,
        "created_at": now,
        "updated_at": now,
        "questions": sorted(
            question_rows,
            key=lambda item: (item["priority"], item["created_at"]),
        ),
        "deliverables": deliverable_rows,
        "history": [history_entry],
        "review": {
            "client_reviewed_at": None,
            "developer_reviewed_at": None,
            "updated_at": now,
        },
    }
    return {
        "id": project_id,
        "title": title,
        "raw_request": request.raw_request,
        "analysis": analysis.model_dump(),
        "brief": brief,
        "ai_status": ai_status,
        "project": project_data,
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
    question_rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM questions WHERE project_id = ?",
            (project_id,),
        ).fetchall()
    ]
    questions_by_id = {question["id"]: question for question in question_rows}
    for question_id, answer in payload.answers.items():
        question = questions_by_id.get(question_id)
        if not question:
            raise HTTPException(400, "A clarification question does not belong to this project")
        normalized_answer = answer.strip() or None
        conn.execute(
            "UPDATE questions SET answer = ? WHERE id = ? AND project_id = ?",
            (normalized_answer, question_id, project_id),
        )
        question["answer"] = normalized_answer
    answered_rows = [row for row in question_rows if row["answer"]]
    answers_by_category = {}
    for row in answered_rows:
        answers_by_category[row["category"]] = row["answer"]
    answer_text = "\n".join(
        f"{row['category']}: {row['answer']}"
        for row in answered_rows
    )
    combined = f"{project['raw_request']}\n\nClarification responses:\n{answer_text}"
    ai_result, ai_status = try_openrouter(combined)
    analysis = ai_result or classify_categories(project["raw_request"], answers_by_category)
    analysis.ai_status = ai_status
    brief = create_brief(combined, analysis, project["title"])
    now = utcnow()
    persistence_started = time.perf_counter()
    known_questions = {
        (question["category"], question["question"])
        for question in question_rows
    }
    for question in analysis.questions:
        key = (question.category, question.question)
        if key in known_questions:
            continue
        question_row = {
            "id": str(uuid.uuid4()),
            "project_id": project_id,
            "category": question.category,
            "question": question.question,
            "answer": None,
            "priority": question.priority,
            "created_at": now,
        }
        conn.execute(
            "INSERT INTO questions (id, project_id, category, question, answer, priority, created_at) VALUES (?, ?, ?, ?, NULL, ?, ?)",
            (
                question_row["id"],
                project_id,
                question.category,
                question.question,
                question.priority,
                now,
            ),
        )
        question_rows.append(question_row)
        known_questions.add(key)
    question_rows.sort(
        key=lambda item: (item["priority"], item["created_at"], item["id"])
    )
    question_history = [
        {
            "category": question["category"],
            "question": question["question"],
            "answer": question["answer"],
        }
        for question in sorted(
            question_rows,
            key=lambda item: (item["created_at"], item["id"]),
        )
    ]
    status = (
        "Ready for planning"
        if analysis.completeness >= 75
        else "Needs clarification"
    )
    conn.execute(
        "UPDATE projects SET analysis = ?, brief = ?, completeness = ?, status = ?, updated_at = ? WHERE id = ?",
        (
            __import__("json").dumps(analysis.model_dump()),
            __import__("json").dumps(brief),
            analysis.completeness,
            status,
            now,
            project_id,
        ),
    )
    history_entry = record_requirement_history(
        conn,
        project_id,
        "Clarification responses analysed",
        analysis,
        brief,
        now,
        question_history=question_history,
    )
    conn.commit()
    logger.info(
        "project_persistence",
        extra={
            "persistence_operation": "analysis_update",
            "persistence_duration_ms": round(
                (time.perf_counter() - persistence_started) * 1000,
                2,
            ),
        },
    )
    return {
        "completeness": analysis.completeness,
        "answered": len(answered_rows),
        "status": status,
        "ai_status": ai_status,
        "analysis": analysis.model_dump(),
        "brief": brief,
        "questions": question_rows,
        "history_entry": history_entry,
        "updated_at": now,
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
