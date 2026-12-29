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

The frontend runs at `http://localhost:5173`.

### Backend

```powershell
py -3.12 -m pip install -r backend/requirements.txt
py -3.12 -m uvicorn backend.app:app --host 127.0.0.1 --port 8000
```

The API runs at `http://127.0.0.1:8000`. API documentation is available at `/docs`.

## Gemini configuration

Copy `backend/.env.example` to `backend/.env`, then set the key locally:

```env
GEMINI_API_KEY=your_key_here
GEMINI_MODEL=gemini-flash-latest
```

Keep the key in the backend environment only. Never paste it into frontend code or commit it.

## Tests

```powershell
py -3.12 -m pip install pytest httpx
py -3.12 -m pytest backend/test_app.py -q
npm.cmd run build
```

## Deployment

### Render backend

1. Push the project to a Git repository.
2. In Render, create a Blueprint from the root-level `render.yaml`.
3. Set `GEMINI_API_KEY` in the Render environment for Gemini-enabled analysis.
4. Set `CORS_ORIGINS` to the exact Vercel frontend origin, for example `https://briefready.vercel.app`.
5. The Blueprint uses the `briefready-data` persistent disk mounted at `/var/data` and sets `DB_PATH=/var/data/briefready.db`.

`GEMINI_MODEL` defaults to `gemini-flash-latest`. Keep API keys in Render environment variables, never in `render.yaml` or source control.

### Vercel frontend

1. Import the repository in Vercel.
2. Set the project root to `briefready-app` if the repository contains it as a subdirectory.
3. Use `npm run build` as the build command and `dist` as the output directory.
4. Set `VITE_API_URL` to the public Render backend URL, such as `https://briefready-api.onrender.com`.

Production builds require `VITE_API_URL`; otherwise API operations fail with a clear configuration error. For local development, the frontend continues to default to `http://127.0.0.1:8000`.

SQLite is kept in a persistent Render disk. It remains a single-instance data store and is not a horizontally scaled database solution.
