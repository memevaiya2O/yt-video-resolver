# yt video resolver

Vercel-ready FastAPI REST API for authorized YouTube metadata and media operations.

## Project structure

- `app.py` — FastAPI YouTube metadata/media resolver engine and API entrypoint
- `requirements.txt` — Python dependencies
- `vercel.json` — Vercel deployment configuration

## API routes

```text
GET /
GET /api/healthz
GET /api/video/download?url=YOUTUBE_URL
GET /api/video/file?url=YOUTUBE_URL&formatId=FORMAT_ID
GET /api/media/inspect?url=YOUTUBE_URL
POST /api/media/download
GET /api/media/youtube-stream?url=YOUTUBE_URL&formatId=FORMAT_ID
GET /api/media/stream?url=DIRECT_MEDIA_URL
```

## Deploy to Vercel

Import this repository as a Vercel project. The root `/` returns API status JSON, and all REST endpoints are available under `/api/*`; no developer documentation page is included.

Use only media you are authorized to access or download. YouTube direct media URLs are temporary and may expire.
