# BriefReady

BriefReady turns informal client requirements into structured, editable project briefs.

## Features

- Requirement analysis across the six approved proposal categories
- Confirmed, unclear, and missing classifications with evidence
- Dynamic completeness score calculated from confirmed categories
- Prioritized clarification questions and answer history
- Requirement change history and client/developer review markers
- Editable project briefs
- SQLite project and brief persistence
- TXT, Markdown, PDF, and DOCX import
- Deliverable tracking
- PDF export and shareable brief links
- Spoken clarification questions and voice-transcribed client answers where browser speech APIs are supported
- Responsive white-and-green interface

## Run locally

### Frontend

```powershell
npm.cmd install
npm.cmd run dev
```

The frontend runs at `http://localhost:5173`. Copy the root `.env.example` to `.env` and set `VITE_SUPABASE_URL` and `VITE_SUPABASE_PUBLISHABLE_KEY` from Supabase.

### Backend

```powershell
py -3.12 -m pip install -r backend/requirements.txt
py -3.12 -m uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

The API runs at `http://127.0.0.1:8000`. API documentation is available at `/docs`.

## AI provider configuration

Copy `backend/.env.example` to `backend/.env`, then set the key and Supabase project settings locally:

```env
OPENROUTER_API_KEY=your_key_here
OPENROUTER_MODEL=openai/gpt-oss-20b
OPENROUTER_TIMEOUT_SECONDS=15
SUPABASE_URL=https://your-project.supabase.co
SUPABASE_PUBLISHABLE_KEY=your-publishable-key
```

`OPENROUTER_API_KEY` is required for AI-generated analysis. `OPENROUTER_MODEL` defaults to `openai/gpt-oss-20b`; `OPENROUTER_TIMEOUT_SECONDS` defaults to 15 and may be adjusted to fit the backend platform's request limit. OpenRouter's JSON Schema response mode is used to validate the six-category analysis. Without a key, BriefReady continues to use its local fallback classifier.

Use the same Supabase project URL and publishable key in the frontend `VITE_` variables. Publishable/anon keys are designed for client use; never use a service-role key in the frontend or commit credentials.

Enable anonymous sign-ins in Supabase under **Authentication → Sign-In Providers**. BriefReady restores the existing browser session or creates an anonymous session automatically; there is no visible account flow. Anonymous sessions are specific to a browser profile. Clearing its site data or switching devices creates a new identity, and projects owned by the previous identity cannot be recovered automatically.

## Tests

```powershell
py -3.12 -m pip install pytest httpx
py -3.12 -m pytest backend/test_app.py -q
npm.cmd run build
```

The PostgreSQL integration tests require a separate disposable PostgreSQL database. They refuse to run without both variables below, reject production-looking targets, and reject a target identical to `DATABASE_URL`:

```powershell
$env:TEST_DATABASE_URL = "your disposable PostgreSQL connection string"
$env:BRIEFREADY_TEST_DATABASE_CONFIRMATION = "I_CONFIRM_THIS_DATABASE_IS_DISPOSABLE"
py -3.12 -m pytest backend/test_postgres.py -q
```

## PostgreSQL schema

Set `DATABASE_URL` to the Supabase PostgreSQL connection string to use PostgreSQL. When it is absent, the backend continues to use SQLite at `DB_PATH` (or `backend/briefready.db` by default), including the existing Render persistent-disk configuration. Apply pending PostgreSQL schema migrations before starting the API backend:

```powershell
py -3.12 -m backend.migrate_postgres
```

Migration 002 adds `projects.owner_id`. Existing projects are preserved with a null owner and are deliberately not visible to authenticated browser sessions until an administrator assigns them to the correct Supabase user ID. Do not assign all legacy projects to the first user automatically.

Run a read-only preflight first. It reports row counts for all six tables, duplicate IDs, existing target records, and unresolved foreign keys. It does not apply schema migrations or write to either database:

```powershell
$env:DATABASE_URL = "your PostgreSQL destination connection string"
py -3.12 -m backend.migrate_sqlite_to_postgres --dry-run
```

Copy the SQLite data into PostgreSQL from the repository root after reviewing the preflight. The migration command applies the versioned schema and copies all six tables in a transaction. It leaves the SQLite source untouched and fails on duplicate target records rather than overwriting them:

```powershell
$env:DATABASE_URL = "your Supabase PostgreSQL connection string"
py -3.12 -m backend.migrate_sqlite_to_postgres
```

Use `--source` if the SQLite file is not at `DB_PATH`. To create only an empty PostgreSQL schema, run `py -3.12 -m backend.migrate_postgres`. The PostgreSQL test command and its required disposable-database confirmation are listed in the Tests section above.

## Deployment

### Render backend

1. Push the project to a Git repository.
2. In Render, create a Blueprint from the root-level `render.yaml`.
3. Set `OPENROUTER_API_KEY` in the Render environment for OpenRouter-enabled analysis. `OPENROUTER_MODEL` defaults to `openai/gpt-oss-20b`; `OPENROUTER_TIMEOUT_SECONDS` defaults to 15.
4. Set `CORS_ORIGINS` to the exact Vercel frontend origin, for example `https://briefready.vercel.app`.
5. The Blueprint uses the `briefready-data` persistent disk mounted at `/var/data` and sets `DB_PATH=/var/data/briefready.db`.

Keep API keys in Render environment variables, never in `render.yaml` or source control.

### Vercel frontend

1. Import the repository in Vercel.
2. Set the project root to `briefready-app` if the repository contains it as a subdirectory.
3. Use `npm run build` as the build command and `dist` as the output directory.
4. Set `VITE_API_URL` to the public Render backend URL, such as `https://briefready-api.onrender.com`.
5. Set `VITE_SUPABASE_URL` and `VITE_SUPABASE_PUBLISHABLE_KEY` to the same Supabase project used by the backend.
6. Enable anonymous sign-ins in Supabase under **Authentication → Sign-In Providers**. Anonymous sessions do not require an email redirect URL.

If the backend itself is deployed on Vercel, set `OPENROUTER_API_KEY` and `OPENROUTER_MODEL=openai/gpt-oss-20b` in the backend project's environment. `OPENROUTER_TIMEOUT_SECONDS` is optional and defaults to 15; keep it within the function's configured maximum duration. Set the existing database and Supabase backend variables there as before.

Set `SUPABASE_URL` and `SUPABASE_PUBLISHABLE_KEY` in the Render backend environment as well. The backend verifies asymmetric Supabase JWTs from the project JWKS; for legacy HS256 projects it verifies tokens through Supabase Auth's `/auth/v1/user` endpoint. Do not configure a JWT signing secret or service-role key in the frontend.

Production builds require `VITE_API_URL` and the Supabase frontend variables; missing Supabase configuration or an anonymous-session failure displays a retry option. For local development, the API continues to default to `http://127.0.0.1:8000`.

SQLite is kept in a persistent Render disk. It remains a single-instance data store and is not a horizontally scaled database solution.
