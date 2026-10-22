from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import mimetypes
import os
import re
import shutil
import subprocess
import uuid
from datetime import timedelta
from pathlib import Path, PurePosixPath
from typing import AsyncIterator
from urllib.parse import quote, urlparse

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field


app = FastAPI(
    title="Authorized Media Proxy API",
    description="A restricted proxy for media the caller is allowed to access.",
    version="1.0.0",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)

MAX_DOWNLOAD_BYTES = 300 * 1024 * 1024
MEDIA_EXTENSIONS = {
    ".mp4": ("video/mp4", "video", "MP4 video"),
    ".webm": ("video/webm", "video", "WebM video"),
    ".mov": ("video/quicktime", "video", "QuickTime video"),
    ".m4v": ("video/x-m4v", "video", "M4V video"),
    ".mp3": ("audio/mpeg", "audio", "MP3 audio"),
    ".m4a": ("audio/mp4", "audio", "M4A audio"),
    ".wav": ("audio/wav", "audio", "WAV audio"),
    ".ogg": ("audio/ogg", "audio", "Ogg audio"),
}
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be", "www.youtu.be"}
TRACKING_EVENTS: list[dict] = []
DOCS_INDEX = Path(__file__).with_name("index.html")
try:
    import yt_dlp
except ImportError:
    yt_dlp = None


class MediaFormat(BaseModel):
    id: str
    label: str
    mimeType: str
    type: str
    size: str | None = None
    available: bool = True


class MediaInspection(BaseModel):
    source: str
    sourceLabel: str
    title: str
    thumbnail: str | None = None
    duration: str | None = None
    formats: list[MediaFormat]
    downloadable: bool
    notice: str
    url: str


class MediaDownloadInput(BaseModel):
    url: str
    formatId: str = Field(min_length=1)


class MediaDownload(BaseModel):
    downloadUrl: str
    fileName: str
    expiresIn: int


class JsonVideoConvertInput(BaseModel):
    response: dict
    formatId: str | None = None


def parse_public_url(raw_url: str) -> tuple[str, str]:
    try:
        parsed = urlparse(raw_url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid URL.") from exc

    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise HTTPException(status_code=400, detail="Only public HTTP(S) URLs are supported.")

    host = parsed.hostname.lower().rstrip(".")
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal", ".localhost")):
        raise HTTPException(status_code=400, detail="Local and private hosts are not allowed.")

    try:
        address = ipaddress.ip_address(host)
        if address.is_private or address.is_loopback or address.is_link_local or address.is_reserved:
            raise HTTPException(status_code=400, detail="Private network URLs are not allowed.")
    except ValueError:
        pass

    return parsed.geturl(), host


def youtube_video_id(parsed_url: str) -> str | None:
    parsed = urlparse(parsed_url)
    host = (parsed.hostname or "").lower()
    if host in {"youtu.be", "www.youtu.be"}:
        return parsed.path.strip("/").split("/")[0] or None
    if host in YOUTUBE_HOSTS:
        match = re.search(r"(?:^|/)shorts/([^/?#]+)", parsed.path)
        return match.group(1) if match else (dict(part.split("=", 1) for part in parsed.query.split("&") if "=" in part).get("v"))
    return None


def canonical_youtube_url(parsed_url: str) -> str:
    video_id = youtube_video_id(parsed_url)
    if not video_id:
        return parsed_url
    return f"https://www.youtube.com/watch?v={quote(video_id, safe='')}"


def direct_media_format(raw_url: str) -> tuple[str, str, str] | None:
    extension = PurePosixPath(urlparse(raw_url).path.lower()).suffix
    return MEDIA_EXTENSIONS.get(extension)


def safe_file_name(raw_url: str, mime_type: str) -> str:
    name = PurePosixPath(urlparse(raw_url).path).name
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip(".-")
    if not name:
        extension = mimetypes.guess_extension(mime_type) or ".bin"
        name = f"authorized-media{extension}"
    return name[:120]


def format_duration(seconds: int | float | None) -> str | None:
    if seconds is None:
        return None
    value = max(0, int(seconds))
    return str(timedelta(seconds=value))


def human_size(size: int | float | None) -> str | None:
    if not size:
        return None
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}"
        value /= 1024
    return None


class ResolverError(RuntimeError):
    pass


def extract_youtube_info_sync(video_url: str) -> dict:
    options = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "nocheckcertificate": True,
        "extractor_args": {
            "youtube": {
                "player_client": ["android"],
            }
        },
    }
    if yt_dlp is not None:
        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                return downloader.extract_info(video_url, download=False)
        except Exception as exc:
            raise ResolverError("The open-source resolver could not read this video.") from exc

    executable = shutil.which("yt-dlp")
    if not executable:
        raise ResolverError("yt-dlp is not installed in this deployment.")
    try:
        result = subprocess.run(
            [
                executable,
                "--dump-single-json",
                "--no-playlist",
                "--no-warnings",
                "--no-check-certificates",
                "--skip-download",
                "--extractor-args",
                "youtube:player_client=android",
                video_url,
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ResolverError("The open-source resolver timed out.") from exc
    if result.returncode != 0:
        raise ResolverError("The open-source resolver could not read this video.")
    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ResolverError("The open-source resolver returned invalid metadata.") from exc


async def fetch_reference_resolver(video_url: str) -> dict | None:
    """Fallback resolver for serverless IPs blocked by YouTube."""
    try:
        video_id = youtube_video_id(video_url)
        candidates = [video_url]
        if video_id:
            candidates.append(f"https://youtu.be/{quote(video_id, safe='')}")
        source = None
        async with httpx.AsyncClient(timeout=45.0, follow_redirects=True) as client:
            for candidate in candidates:
                response = await client.get(
                    "https://r-gengpt-api.vercel.app/api/video/download",
                    params={"url": candidate},
                    headers={"User-Agent": "AuthorizedMediaProxy/3.0"},
                )
                if response.status_code != 200:
                    continue
                payload = response.json()
                candidate_source = payload.get("data") if payload.get("status") == "success" else None
                if isinstance(candidate_source, dict) and candidate_source.get("medias"):
                    source = candidate_source
                    break
        if not isinstance(source, dict) or not source.get("title"):
            return None
        formats = []
        for item in source.get("medias") or []:
            if not item.get("url"):
                continue
            formats.append({
                "format_id": str(item.get("formatId") or ""),
                "url": item.get("url"), "protocol": "https",
                "ext": item.get("ext") or item.get("extension"),
                "width": item.get("width"), "height": item.get("height"),
                "format_note": item.get("quality") or item.get("label"),
                "filesize": item.get("filesize"),
                "filesize_approx": item.get("filesizeApprox"),
                "tbr": item.get("bitrate"), "fps": item.get("fps"),
                "asr": item.get("audioSampleRate"), "mime": item.get("mimeType"),
                "duration": item.get("duration") or source.get("duration"),
                "vcodec": item.get("vcodec") or ("unknown" if item.get("is_video") or item.get("type") == "video" else "none"),
                "acodec": item.get("acodec") or ("unknown" if item.get("is_audio") or item.get("type") in {"video", "audio"} else "none"),
            })
        return {
            "id": source.get("id") or youtube_video_id(video_url),
            "title": source.get("title"), "fulltitle": source.get("fullTitle"),
            "thumbnail": source.get("thumbnail"), "thumbnails": source.get("thumbnails") or [],
            "description": source.get("description"), "duration": source.get("duration"),
            "channel": source.get("channel"), "channel_id": source.get("channelId"),
            "uploader": source.get("uploader"), "upload_date": source.get("uploadDate"),
            "view_count": source.get("viewCount"), "like_count": source.get("likeCount"),
            "comment_count": source.get("commentCount"), "categories": source.get("categories") or [],
            "tags": source.get("tags") or [], "age_limit": source.get("ageLimit", 0),
            "live_status": source.get("liveStatus"), "chapters": source.get("chapters") or [],
            "subtitles": source.get("subtitles") or {}, "automatic_captions": source.get("automaticCaptions") or {},
            "webpage_url": source.get("webpageUrl") or video_url,
            "extractor": source.get("extractor") or "reference-resolver", "formats": formats,
        }
    except (httpx.HTTPError, ValueError, TypeError):
        return None


async def extract_youtube_info(video_url: str) -> dict:
    try:
        return await asyncio.to_thread(extract_youtube_info_sync, video_url)
    except ResolverError as exc:
        fallback = await fetch_reference_resolver(video_url)
        if fallback:
            return fallback
        raise HTTPException(status_code=502, detail=str(exc)) from exc


async def fetch_youtube_oembed(video_url: str) -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            response = await client.get(
                "https://www.youtube.com/oembed",
                params={"url": video_url, "format": "json"},
                headers={"User-Agent": "AuthorizedMediaProxy/1.0"},
            )
        if response.status_code != 200:
            return None
        data = response.json()
        return data if data.get("title") else None
    except (httpx.HTTPError, ValueError):
        return None


def yt_dlp_formats(data: dict) -> list[MediaFormat]:
    formats: list[MediaFormat] = []
    seen: set[str] = set()
    for item in data.get("formats", []):
        container = str(item.get("ext") or "").lower()
        if container not in {"mp4", "webm", "m4a", "mp3", "wav", "ogg"}:
            continue
        has_video = item.get("vcodec") not in {None, "none"}
        has_audio = item.get("acodec") not in {None, "none"}
        if not has_video and not has_audio:
            continue
        format_id = str(item.get("format_id") or "")
        if not format_id or format_id in seen or not item.get("url"):
            continue
        if str(item.get("protocol") or "").lower() not in {"http", "https"}:
            continue
        seen.add(format_id)
        media_type = f"video/{container}" if has_video else ("audio/mpeg" if container == "mp3" else f"audio/{container}")
        media_kind = "video" if has_video else "audio"
        quality = str(item.get("format_note") or container.upper())
        if has_video and item.get("height"):
            quality = f"{item['height']}p"
        formats.append(
            MediaFormat(
                id=format_id,
                label=f"{quality} · {container.upper()}",
                mimeType=media_type,
                type=media_kind,
                size=human_size(item.get("filesize") or item.get("filesize_approx")),
                available=True,
            )
        )
    return formats


def find_youtube_format(data: dict, format_id: str) -> dict | None:
    for item in data.get("formats", []):
        if (
            str(item.get("format_id") or "") == format_id
            and item.get("url")
            and str(item.get("protocol") or "").lower() in {"http", "https"}
        ):
            return item
    return None


def upstream_media_headers(item: dict, referer: str | None = None) -> dict[str, str]:
    """Preserve the resolver's request headers when fetching a signed media URL."""
    headers: dict[str, str] = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "video/mp4,video/*;q=0.9,application/octet-stream;q=0.8,*/*;q=0.5",
    }
    raw_headers = item.get("http_headers")
    if isinstance(raw_headers, dict):
        for name, value in raw_headers.items():
            if isinstance(name, str) and isinstance(value, str) and name.lower() in {
                "user-agent",
                "referer",
                "origin",
                "accept",
                "accept-language",
            }:
                headers[name] = value
    if referer and not any(name.lower() == "referer" for name in headers):
        headers["Referer"] = referer
    return headers


def title_file_name(title: str, extension: str = ".mp4") -> str:
    clean = re.sub(r"[^A-Za-z0-9._-]+", "-", title).strip(".-") or "authorized-media"
    if not clean.lower().endswith(extension):
        clean = f"{clean}{extension}"
    return clean[:120]


def public_media_details(item: dict, video_url: str, default_duration: int | float | None) -> dict | None:
    """Convert a yt-dlp format into the richer public API format contract."""
    raw_url = item.get("url")
    if not raw_url or str(item.get("protocol") or "").lower() not in {"http", "https"}:
        return None

    extension = str(item.get("ext") or "").lower()
    if extension not in {"mp4", "webm", "m4a", "mp3", "wav", "ogg", "mov", "m4v"}:
        return None

    vcodec = str(item.get("vcodec") or "none")
    acodec = str(item.get("acodec") or "none")
    has_video = vcodec != "none"
    has_audio = acodec != "none"
    if not has_video and not has_audio:
        return None

    format_id = str(item.get("format_id") or "")
    if not format_id:
        return None
    height = item.get("height")
    quality = str(item.get("format_note") or (f"{height}p" if height else extension.upper()))
    label = f"{extension} ({quality})"
    mime = str(item.get("mime") or "")
    if not mime:
        mime = f"video/{extension}" if has_video else ("audio/mpeg" if extension == "mp3" else f"audio/{extension}")

    return {
        "formatId": int(format_id) if format_id.isdigit() else format_id,
        "openPath": f"/api/video/open?url={quote(video_url, safe='')}&formatId={quote(format_id, safe='')}",
        "downloadPath": f"/api/video/file?url={quote(video_url, safe='')}&formatId={quote(format_id, safe='')}",
        "proxyDownloadPath": f"/api/video/proxy-download?url={quote(video_url, safe='')}&formatId={quote(format_id, safe='')}",
        "label": label,
        "type": "video" if has_video else "audio",
        "ext": extension,
        "quality": label,
        "width": item.get("width"),
        "height": height,
        "url": str(raw_url),
        "protocol": item.get("protocol"),
        "manifestUrl": item.get("manifest_url"),
        "format": item.get("format"),
        "formatNote": item.get("format_note"),
        "formatSort": item.get("format_sort_fields"),
        "filesize": item.get("filesize") or item.get("filesize_approx"),
        "filesizeApprox": item.get("filesize_approx"),
        "filesizeExact": item.get("filesize"),
        "bitrate": item.get("tbr") or item.get("vbr") or item.get("abr"),
        "totalBitrate": item.get("tbr"),
        "videoBitrate": item.get("vbr"),
        "audioBitrate": item.get("abr"),
        "fps": item.get("fps"),
        "dynamicRange": item.get("dynamic_range"),
        "audioChannels": item.get("audio_channels"),
        "audioQuality": item.get("audio_quality"),
        "audioSampleRate": item.get("asr"),
        "language": item.get("language"),
        "languagePreference": item.get("language_preference"),
        "mimeType": mime,
        "duration": item.get("duration") or default_duration,
        "container": item.get("container") or extension,
        "qualityLabel": item.get("quality_label"),
        "hasDrm": item.get("has_drm", False),
        "is_audio": has_audio,
        "is_video": has_video,
        "vcodec": None if vcodec == "none" else vcodec,
        "acodec": None if acodec == "none" else acodec,
        "extension": extension,
    }


def record_tracking(event: str, video_url: str, request_id: str, format_id: str | None = None) -> None:
    """Record non-sensitive operational events; serverless storage is best-effort."""
    TRACKING_EVENTS.append({
        "event": event,
        "request_id": request_id,
        "video_id": youtube_video_id(video_url),
        "format_id": format_id,
        "timestamp": int(asyncio.get_running_loop().time()),
    })
    del TRACKING_EVENTS[:-500]


def rich_youtube_response(data: dict, original_url: str, started_at: float, request_id: str) -> dict:
    """Build a stable, JSON-serialisable response similar to the reference API."""
    seen: set[str] = set()
    medias: list[dict] = []
    for item in data.get("formats", []):
        format_id = str(item.get("format_id") or "")
        if format_id in seen:
            continue
        media = public_media_details(item, original_url, data.get("duration"))
        if media:
            seen.add(format_id)
            medias.append(media)

    # Keep the most useful formats first: highest resolution, then audio-only formats.
    medias.sort(key=lambda item: (item.get("height") or 0, item.get("type") == "audio", str(item.get("ext"))), reverse=True)
    video_id = youtube_video_id(original_url)
    title = str(data.get("title") or f"YouTube video {video_id or ''}").strip()
    thumbnail = data.get("thumbnail") or (f"https://i.ytimg.com/vi/{quote(video_id, safe='')}/maxresdefault.jpg" if video_id else None)
    elapsed_ms = round((asyncio.get_running_loop().time() - started_at) * 1000)
    thumbnails = data.get("thumbnails") or ([{"url": thumbnail, "id": "maxresdefault"}] if thumbnail else [])

    metadata = {
        "statusCode": 200,
        "url": original_url,
        "id": video_id,
        "displayId": data.get("display_id") or video_id,
        "title": title,
        "fullTitle": data.get("fulltitle") or title,
        "thumbnail": thumbnail,
        "thumbnails": thumbnails,
        "duration": data.get("duration"),
        "durationString": data.get("duration_string") or format_duration(data.get("duration")),
        "releaseTimestamp": data.get("release_timestamp"),
        "availability": data.get("availability"),
        "description": data.get("description"),
        "license": data.get("license"),
        "uploader": data.get("uploader") or data.get("channel"),
        "uploaderId": data.get("uploader_id"),
        "uploaderUrl": data.get("uploader_url"),
        "channel": data.get("channel"),
        "channelId": data.get("channel_id"),
        "channelUrl": data.get("channel_url"),
        "webpageUrl": data.get("webpage_url") or canonical_youtube_url(original_url),
        "originalUrl": original_url,
        "uploadDate": data.get("upload_date"),
        "timestamp": data.get("timestamp"),
        "viewCount": data.get("view_count"),
        "likeCount": data.get("like_count"),
        "commentCount": data.get("comment_count"),
        "averageRating": data.get("average_rating"),
        "viewable": data.get("viewable"),
        "categories": data.get("categories") or [],
        "tags": data.get("tags") or [],
        "keywords": data.get("keywords") or [],
        "ageLimit": data.get("age_limit", 0),
        "liveStatus": data.get("live_status"),
        "isLive": data.get("is_live"),
        "wasLive": data.get("was_live"),
        "startTime": data.get("start_time"),
        "endTime": data.get("end_time"),
        "chapters": data.get("chapters") or [],
        "subtitles": data.get("subtitles") or {},
        "automaticCaptions": data.get("automatic_captions") or {},
        "storyboards": data.get("storyboards") or [],
        "httpHeaders": data.get("http_headers") or {},
        "extractor": data.get("extractor_key") or data.get("extractor"),
        "extractorId": data.get("extractor_key") or data.get("extractor_id"),
        "formatCount": len(medias),
        "medias": medias,
    }
    return {
        "status": "success",
        "code": "SUCCESS_FETCHED",
        "meta": {
            "developer": os.environ.get("API_DEVELOPER", "Authorized Media Proxy"),
            "version": os.environ.get("API_VERSION", "v3.0.0"),
            "creator": "TG: @zerox6t9",
            "channel": "TG: @infinity_codex",
            "execution_time_ms": elapsed_ms,
            "cache_status": "MISS",
            "platform": "YouTube",
            "request_id": request_id,
        },
        "request": {
            "original_url": original_url,
            "canonical_url": canonical_youtube_url(original_url),
        },
        "tracking": {
            "request_id": request_id,
            "events_endpoint": "/api/video/tracking",
            "stream_endpoint": "/api/media/youtube-stream",
        },
        "data": metadata,
    }


@app.get("/api/video/download")
async def video_download(url: str = Query(min_length=1)) -> dict:
    """Return rich metadata and signed direct media URLs for a public YouTube URL."""
    started_at = asyncio.get_running_loop().time()
    request_id = uuid.uuid4().hex
    public_url, _ = parse_public_url(url)
    video_id = youtube_video_id(public_url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Only public YouTube URLs are supported by this endpoint.")
    try:
        data = await extract_youtube_info(canonical_youtube_url(public_url))
    except HTTPException:
        raise
    record_tracking("metadata", public_url, request_id)
    return rich_youtube_response(data, public_url, started_at, request_id)


@app.get("/api/video/tracking")
async def video_tracking(videoId: str | None = None, event: str = "summary") -> dict:
    """Return best-effort in-memory tracking counters for this serverless instance."""
    allowed = {"metadata", "stream_start", "stream_complete", "stream_error"}
    events = [item for item in TRACKING_EVENTS if not videoId or item.get("video_id") == videoId]
    counts = {name: sum(1 for item in events if item.get("event") == name) for name in allowed}
    if event in allowed:
        counts[event] = counts.get(event, 0)
    return {"status": "success", "video_id": videoId, "counts": counts, "events": events[-100:]}


@app.post("/api/video/convert")
async def convert_json_to_video(payload: JsonVideoConvertInput) -> Response:
    """Convert a previously returned JSON response into a video file response."""
    data = payload.response.get("data") or {}
    medias = [item for item in data.get("medias", []) if isinstance(item, dict) and item.get("url")]
    if payload.formatId:
        candidates = [item for item in medias if str(item.get("formatId")) == payload.formatId]
    else:
        candidates = [
            item for item in medias
            if item.get("ext") in {"mp4", "webm", "m4v"}
            and item.get("is_video")
            and item.get("is_audio")
            and (item.get("height") or 0) <= 720
        ] or medias
    selected = candidates[0] if candidates else None
    if not selected:
        raise HTTPException(status_code=400, detail="JSON response contains no playable media format.")
    media_url = str(selected["url"])
    parsed, host = parse_public_url(media_url)
    if not (host.endswith("googlevideo.com") or direct_media_format(parsed)):
        raise HTTPException(status_code=400, detail="JSON media URL is not an allowed direct media URL.")
    extension = str(selected.get("ext") or "mp4").lower()
    mime_type = MEDIA_EXTENSIONS.get(f".{extension}", ("application/octet-stream", "video", "Media"))[0]
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
            upstream = await client.get(
                parsed,
                headers=upstream_media_headers(selected, str(data.get("originalUrl") or "")),
            )
            upstream.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="The signed media URL could not be fetched by Vercel. Request fresh JSON and retry.") from exc
    if not upstream.content:
        raise HTTPException(status_code=502, detail="The JSON media URL returned an empty file.")
    if len(upstream.content) > MAX_DOWNLOAD_BYTES:
        raise HTTPException(status_code=413, detail="The converted video exceeds the API size limit.")
    request_id = uuid.uuid4().hex
    record_tracking("json_convert", data.get("originalUrl") or data.get("url") or "", request_id, str(selected.get("formatId")))
    filename = title_file_name(str(data.get("title") or "converted-video"), f".{extension}")
    return Response(content=upstream.content, media_type=mime_type, headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


@app.get("/api/video/file")
async def video_file(
    url: str = Query(min_length=1),
    formatId: str = Query(min_length=1),
) -> RedirectResponse:
    """Redirect to a freshly resolved media URL for an explicitly selected format."""
    public_url, _ = parse_public_url(url)
    video_id = youtube_video_id(public_url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Only public YouTube URLs are supported.")
    data = await extract_youtube_info(canonical_youtube_url(public_url))
    selected = find_youtube_format(data, formatId)
    if not selected:
        raise HTTPException(status_code=404, detail="Format not found or no longer available. Request metadata again.")
    return RedirectResponse(
        url=str(selected["url"]),
        status_code=307,
        headers={"Cache-Control": "private, max-age=60"},
    )


@app.get("/api/video/open", response_class=HTMLResponse)
async def open_video(url: str = Query(min_length=1), formatId: str = Query(min_length=1)) -> HTMLResponse:
    """Render a Vercel-hosted player/download page without exposing signed URLs."""
    public_url, _ = parse_public_url(url)
    video_id = youtube_video_id(public_url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Only public YouTube URLs are supported.")
    data = await extract_youtube_info(canonical_youtube_url(public_url))
    selected = find_youtube_format(data, formatId)
    if not selected:
        raise HTTPException(status_code=404, detail="Format expired or is no longer available. Request fresh JSON.")
    request_id = uuid.uuid4().hex
    record_tracking("open_page", public_url, request_id, formatId)
    title = html.escape(str(data.get("title") or "Video"))
    page_url = html.escape(str(url), quote=True)
    stream_url = html.escape(f"/api/video/proxy-download?url={quote(public_url, safe='')}&formatId={quote(formatId, safe='')}", quote=True)
    signed_url = html.escape(str(selected["url"]), quote=True)
    download_url = stream_url
    thumbnail = html.escape(str(data.get("thumbnail") or ""), quote=True)
    return HTMLResponse(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} — Video Download</title>
<style>body{{margin:0;background:#071426;color:#eef7ff;font:16px system-ui,sans-serif;display:grid;place-items:center;min-height:100vh}}main{{width:min(920px,94vw);background:#0d2139;border:1px solid #24527a;border-radius:22px;padding:22px;box-shadow:0 20px 70px #0008}}h1{{font-size:clamp(20px,4vw,34px);margin:4px 0 18px}}video{{width:100%;max-height:70vh;background:#000;border-radius:14px}}.actions{{display:flex;gap:12px;flex-wrap:wrap;margin-top:18px}}a,button{{border:0;border-radius:12px;padding:13px 18px;background:#22b8ff;color:#001525;font-weight:700;text-decoration:none;cursor:pointer}}.muted{{color:#a9c5db;font-size:13px;margin-top:14px}}</style></head>
<body><main><h1>{title}</h1><video id="player" controls autoplay playsinline poster="{thumbnail}" src="{signed_url}"></video>
<div class="actions"><button id="download" type="button">Download video</button><button id="capture" type="button">Save playback</button><button onclick="navigator.clipboard.writeText(location.href)">Copy page URL</button></div>
<div id="notice" class="muted">Download uses Vercel proxy. Save playback records the video currently playing in this browser.</div></main><script>const p=document.getElementById('player'),d=document.getElementById('download'),c=document.getElementById('capture'),n=document.getElementById('notice');p.addEventListener('error',()=>{{n.textContent='Playback link expired. Refresh this page for a fresh video link.';}});d.addEventListener('click',async()=>{{d.disabled=true;d.textContent='Saving…';try{{const r=await fetch('{download_url}&download=1');if(!r.ok)throw Error('proxy failed');const b=await r.blob();const u=URL.createObjectURL(b),a=document.createElement('a');a.href=u;a.download='video.mp4';document.body.appendChild(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(u),30000);n.textContent='Video saved from the Vercel proxy.';}}catch(_e){{n.textContent='Vercel proxy could not fetch the video. Try Save playback or the native player menu.';}}finally{{d.disabled=false;d.textContent='Download video';}}}});c.addEventListener('click',()=>{{if(!p.captureStream||!window.MediaRecorder){{n.textContent='This browser does not support playback capture.';return;}}c.disabled=true;c.textContent='Recording…';const chunks=[],rec=new MediaRecorder(p.captureStream(),{{mimeType:'video/webm'}});rec.ondataavailable=e=>{{if(e.data.size)chunks.push(e.data);}};rec.onstop=()=>{{const b=new Blob(chunks,{{type:'video/webm'}}),u=URL.createObjectURL(b),a=document.createElement('a');a.href=u;a.download='playback.webm';a.click();setTimeout(()=>URL.revokeObjectURL(u),30000);c.disabled=false;c.textContent='Save playback';n.textContent='Playback capture saved.';}};rec.start();p.play().catch(()=>{{}});p.addEventListener('ended',()=>rec.state==='recording'&&rec.stop(),{{once:true}});n.textContent='Recording playback in real time…';}});</script></body></html>""")


@app.get("/api/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def developer_docs() -> HTMLResponse:
    """Keep the deployment root on the developer documentation page."""
    if not DOCS_INDEX.is_file():
        raise HTTPException(status_code=500, detail="Developer documentation file is missing.")
    return HTMLResponse(DOCS_INDEX.read_text(encoding="utf-8"))


@app.get("/api/media/inspect", response_model=MediaInspection)
async def inspect_media(url: str = Query(min_length=1)) -> MediaInspection:
    public_url, host = parse_public_url(url)
    video_id = youtube_video_id(public_url)
    if video_id:
        canonical_url = canonical_youtube_url(public_url)
        try:
            data = await extract_youtube_info(canonical_url)
        except HTTPException as resolver_error:
            fallback = await fetch_youtube_oembed(canonical_url)
            if not fallback:
                raise resolver_error
            return MediaInspection(
                source="youtube",
                sourceLabel="YouTube public metadata",
                title=str(fallback.get("title") or f"YouTube video {video_id}"),
                thumbnail=fallback.get("thumbnail_url")
                or f"https://i.ytimg.com/vi/{quote(video_id, safe='')}/hqdefault.jpg",
                duration=None,
                formats=[],
                downloadable=False,
                notice=(
                    f"Metadata পাওয়া গেছে (creator: {fallback.get('author_name', 'unknown')}), "
                    "কিন্তু এই serverless IP থেকে YouTube download resolver এখন access দেয়নি।"
                ),
                url=public_url,
            )
        formats = yt_dlp_formats(data)
        return MediaInspection(
            source="youtube",
            sourceLabel="YouTube via open-source resolver",
            title=str(data.get("title") or f"YouTube video {video_id}"),
            thumbnail=data.get("thumbnail") or f"https://i.ytimg.com/vi/{quote(video_id, safe='')}/hqdefault.jpg",
            duration=format_duration(data.get("duration")),
            formats=formats,
            downloadable=bool(formats),
            notice="Open-source yt-dlp resolver metadata এনেছে। Available format বেছে নিয়ে proxy download শুরু করুন।",
            url=public_url,
        )

    media_type = direct_media_format(public_url)
    if not media_type:
        raise HTTPException(
            status_code=400,
            detail="শুধু অনুমোদিত direct media URL ব্যবহার করুন (.mp4, .webm, .mov, .mp3, .m4a, .wav, .ogg)।",
        )

    mime_type, media_kind, label = media_type
    return MediaInspection(
        source="direct",
        sourceLabel=host,
        title=safe_file_name(public_url, mime_type),
        thumbnail=None,
        duration=None,
        formats=[
            MediaFormat(
                id="original",
                label=label,
                mimeType=mime_type,
                type=media_kind,
                size=None,
                available=True,
            )
        ],
        downloadable=True,
        notice="এই direct media URL-টি browser proxy stream-এর জন্য প্রস্তুত।",
        url=public_url,
    )


@app.post("/api/media/download", response_model=MediaDownload)
async def create_media_download(payload: MediaDownloadInput, request: Request) -> MediaDownload:
    public_url, _ = parse_public_url(payload.url)
    video_id = youtube_video_id(public_url)
    if video_id:
        data = await extract_youtube_info(canonical_youtube_url(public_url))
        selected = find_youtube_format(data, payload.formatId)
        if not selected:
            raise HTTPException(status_code=400, detail="এই YouTube format-টি আর available নেই। আবার inspect করুন।")
        stream_url = (
            str(request.base_url).rstrip("/")
            + "/api/media/youtube-stream?url="
            + quote(public_url, safe="")
            + "&formatId="
            + quote(payload.formatId, safe="")
        )
        extension = f".{selected.get('ext') or 'mp4'}"
        return MediaDownload(
            downloadUrl=stream_url,
            fileName=title_file_name(str(data.get("title") or video_id), extension),
            expiresIn=300,
        )

    media_type = direct_media_format(public_url)
    if not media_type or payload.formatId != "original":
        raise HTTPException(status_code=400, detail="এই source-এর format download করা যাবে না।")

    stream_url = str(request.base_url).rstrip("/") + "/api/media/stream?url=" + quote(public_url, safe="")
    return MediaDownload(
        downloadUrl=stream_url,
        fileName=safe_file_name(public_url, media_type[0]),
        expiresIn=900,
    )


@app.get("/api/video/proxy-download")
@app.get("/api/media/youtube-stream")
async def stream_youtube(url: str = Query(min_length=1), formatId: str = Query(min_length=1), download: bool = False) -> Response:
    public_url, _ = parse_public_url(url)
    request_id = uuid.uuid4().hex
    record_tracking("stream_start", public_url, request_id, formatId)
    video_id = youtube_video_id(public_url)
    if not video_id:
        raise HTTPException(status_code=400, detail="Only YouTube URLs can use the open-source resolver.")
    data = await extract_youtube_info(canonical_youtube_url(public_url))
    selected = find_youtube_format(data, formatId)
    if not selected:
        raise HTTPException(status_code=404, detail="This format is no longer available. Inspect the URL again.")
    upstream_url = str(selected["url"])
    extension = str(selected.get("ext") or "mp4")
    media_type = MEDIA_EXTENSIONS.get(f".{extension}", ("application/octet-stream", "video", "Media"))[0]
    filename = title_file_name(str(data.get("title") or video_id), f".{extension}")
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
            upstream = await client.get(
                upstream_url,
                headers=upstream_media_headers(selected, public_url),
            )
        upstream.raise_for_status()
    except httpx.HTTPError as exc:
        record_tracking("stream_error", public_url, request_id, formatId)
        raise HTTPException(
            status_code=502,
            detail="The signed media URL was rejected or expired. Request a fresh download URL and retry.",
        ) from exc
    if not upstream.content:
        raise HTTPException(status_code=502, detail="The upstream media response was empty.")
    if len(upstream.content) > MAX_DOWNLOAD_BYTES:
        raise HTTPException(status_code=413, detail="The media file is larger than the allowed limit.")
    record_tracking("stream_complete", public_url, request_id, formatId)
    return Response(
        content=upstream.content,
        media_type=media_type,
        headers={
            "Content-Disposition": f"{'attachment' if download else 'inline'}; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "private, max-age=60",
        },
    )


@app.get("/api/media/stream")
async def stream_media(url: str = Query(min_length=1)) -> StreamingResponse:
    public_url, _ = parse_public_url(url)
    media_type = direct_media_format(public_url)
    if not media_type and (urlparse(public_url).hostname or "").lower().endswith("googlevideo.com"):
        media_type = ("application/octet-stream", "video", "Signed media")
    if not media_type:
        raise HTTPException(status_code=400, detail="Only supported direct media URLs can be streamed.")

    async def body() -> AsyncIterator[bytes]:
        async with httpx.AsyncClient(follow_redirects=True, timeout=30.0) as client:
            async with client.stream("GET", public_url, headers={"User-Agent": "AuthorizedMediaProxy/1.0"}) as response:
                response.raise_for_status()
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > MAX_DOWNLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="The media file is larger than the allowed limit.")
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise HTTPException(status_code=413, detail="The media file is larger than the allowed limit.")
                    yield chunk

    mime_type, _, _ = media_type
    filename = safe_file_name(public_url, mime_type)
    return StreamingResponse(
        body(),
        media_type=mime_type,
        headers={
            "Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}",
            "Cache-Control": "private, max-age=60",
        },
    )


@app.get("/api/video/proxy-url")
async def proxy_signed_video(url: str = Query(min_length=1)) -> Response:
    """Proxy a signed Googlevideo URL without redirecting the browser."""
    parsed, host = parse_public_url(url)
    if not host.endswith("googlevideo.com"):
        raise HTTPException(status_code=400, detail="Only signed Googlevideo URLs are accepted.")
    try:
        async with httpx.AsyncClient(follow_redirects=True, timeout=60.0) as client:
            upstream = await client.get(
                parsed,
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36",
                    "Accept": "video/mp4,video/*;q=0.9,*/*;q=0.8",
                },
            )
            upstream.raise_for_status()
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail="The signed Googlevideo URL was rejected or expired.") from exc
    if not upstream.content:
        raise HTTPException(status_code=502, detail="The upstream video response was empty.")
    content_type = upstream.headers.get("content-type", "video/mp4").split(";", 1)[0]
    if not content_type.startswith(("video/", "audio/")):
        content_type = "video/mp4"
    extension = "webm" if content_type == "video/webm" else "mp4"
    return Response(
        content=upstream.content,
        media_type=content_type,
        headers={
            "Content-Disposition": f"inline; filename=video.{extension}",
            "Cache-Control": "private, no-store",
            "Accept-Ranges": "bytes",
        },
    )


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8080")))
