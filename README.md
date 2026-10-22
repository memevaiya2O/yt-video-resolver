# yt video resolver

This is the complete Vercel-ready project. The root URL serves the developer documentation from `index.html`; the FastAPI engine is exported from the supported root entrypoint `app.py`.

## Project structure

- `index.html` — developer documentation shown at the deployment root
- `app.py` — complete FastAPI YouTube metadata/media resolver engine
- `requirements.txt` — Python dependencies
- `app.py` — Vercel-supported FastAPI entrypoint

## API routes

```text
GET /api/healthz
GET /api/video/download?url=YOUTUBE_URL
GET /api/video/file?url=YOUTUBE_URL&formatId=FORMAT_ID
GET /api/media/inspect?url=YOUTUBE_URL
POST /api/media/download
GET /api/media/youtube-stream?url=YOUTUBE_URL&formatId=FORMAT_ID
GET /api/media/stream?url=DIRECT_MEDIA_URL
```

## Deploy to Vercel

Import this repository as a Vercel project. No build command or output directory is required. Vercel detects FastAPI from the root `app.py` and serves `index.html` at `/`. The `/api/*` paths and root documentation page are handled by the same FastAPI function.

Use only media you are authorized to access or download. YouTube direct media URLs are temporary and may expire.
