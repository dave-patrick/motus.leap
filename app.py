"""motus.leap Main Application."""
# Deploy v2.2

import os
import uuid
from dotenv import load_dotenv

try:
    load_dotenv() # Load environment variables from .env
except Exception as e:
    import sys
    print(f"[WARN] load_dotenv failed: {e}", file=sys.stderr)
import logging
from core.logger import setup_logging, get_log_file_path, read_log_tail
log = logging.getLogger(__name__)

import asyncio
from datetime import datetime, timezone
import json
from core.utils import fast_dumps
import hashlib
import gzip
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from urllib.parse import urlencode

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect, HTTPException, Depends
from fastapi.responses import HTMLResponse, PlainTextResponse, FileResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse
from starlette.responses import Response
from starlette.middleware.cors import CORSMiddleware
from pydantic import BaseModel, field_validator, SecretStr
import aiofiles

# Video ID validation
YOUTUBE_VIDEO_ID_RE = re.compile(r'^[a-zA-Z0-9_-]{11}$')

def validate_video_id(vid: str) -> bool:
    """Validate that a string matches YouTube's video ID format (11 chars, alphanumeric + _-)."""
    return bool(YOUTUBE_VIDEO_ID_RE.match(vid))


# YouTube playlist IDs: 13+ chars, alphanumeric + _-
YOUTUBE_PLAYLIST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{13,}$")


def validate_playlist_id(pid: str) -> bool:
    """Validate that a string matches YouTube's playlist ID format."""
    return bool(YOUTUBE_PLAYLIST_ID_RE.match(pid))

# Auth dependency for page routes (raises 401 if not authenticated)
from api.auth import get_current_user, verify_origin, create_default_admin, check_role, RoleEnum

# Rate limiting


# Import external limiter
from core.limiter import limiter
from slowapi.errors import RateLimitExceeded # Add RateLimitExceeded import

# Import routers
from api.bulk_operations import router as bulk_router
from api.auth import router as auth_router



# Core imports
from core.http_client import shutdown_http_client
from core.config_manager import ConfigManager
from models.config import TubeManagerConfig, ProviderConnection, PROVIDER_TYPES, PROVIDER_BUILTIN_BASE_URLS
from models.task import Task, TaskStatus, TaskPriority

# Service imports
from services.youtube_service import YouTubeService, _best_thumbnail
from services import quota_ledger as _quota_ledger
from core.observability import (
    MetricsMiddleware,
    health_check as detailed_health_check,
    init_sentry,
    liveness_check,
    metrics_endpoint,
    readiness_check,
)

if TYPE_CHECKING:
    from services.background_worker import BackgroundWorker
# Setup logging

# Paths
BASE_DIR = Path(__file__).resolve().parent
WEB_DIR = BASE_DIR / "web"
CONFIG_DIR = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data")) if Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data")).exists() else BASE_DIR

# Initialize managers
config_manager = ConfigManager(CONFIG_DIR / "config.json")
youtube_service: Optional[YouTubeService] = None
# Captured in lifespan(); lets the synchronous OAuth token-refresh path
# (which may run on a worker thread) schedule config saves onto the loop.
_main_event_loop: Optional[asyncio.AbstractEventLoop] = None


def _persist_refreshed_youtube_token(
    access_token: str, token_expiry: int, refresh_token: Optional[str] = None
) -> None:
    """Write a refreshed OAuth token back to the live config and to disk.

    YouTubeClient refreshes the access token in memory, but without this the
    persisted config keeps the stale token, so any code reading
    config.oauth.access_token directly (diagnostics, one-shot clients) gets
    401 Invalid Credentials.
    """
    try:
        cfg = config_manager.config
        cfg.oauth.access_token = access_token
        cfg.oauth.token_expiry = token_expiry
        if refresh_token:
            cfg.oauth.refresh_token = refresh_token
    except Exception as exc:  # pragma: no cover - defensive
        log.warning(f"[YT-TOKEN] could not update in-memory config: {exc}")
        return
    try:
        loop = _main_event_loop
        if loop is not None and not loop.is_closed():
            asyncio.run_coroutine_threadsafe(config_manager.save(cfg), loop)
    except Exception as exc:  # pragma: no cover - defensive
        log.warning(f"[YT-TOKEN] could not schedule config save: {exc}")


try:
    from services.youtube_client import register_token_refresh_hook as _reg_token_hook
    _reg_token_hook(_persist_refreshed_youtube_token)
except Exception as exc:  # pragma: no cover - defensive
    log.warning(f"[YT-TOKEN] could not register refresh hook: {exc}")
background_worker: Optional["BackgroundWorker"] = None
worker = None  # backward compat alias


def _secret_val(val):
    """Safely extract the raw value from a SecretStr or return the string."""
    if hasattr(val, 'get_secret_value'):
        return val.get_secret_value()
    return str(val) if val else ""


def _redact_secrets(obj):
    """Recursively redact token/secret fields from a dict or list."""
    sensitive_keys = {"access_token", "refresh_token", "token", "secret", "client_secret", "api_key", "key", "authorization", "bearer"}
    if isinstance(obj, dict):
        return {
            k: "***REDACTED***" if k.lower() in sensitive_keys else _redact_secrets(v)
            for k, v in obj.items()
        }
    elif isinstance(obj, list):
        return [_redact_secrets(item) for item in obj]
    return obj


# WebSocket connection manager
class ConnectionManager:
    """Manages WebSocket connections with user scoping."""

    def __init__(self):
        self.active_connections: list[WebSocket] = []
        self._user_connections: dict[str, list[WebSocket]] = {}

    async def connect(self, websocket: WebSocket, user_id: str = None):
        """Accept a new WebSocket connection."""
        await websocket.accept()
        self.active_connections.append(websocket)
        if user_id:
            self._user_connections.setdefault(user_id, []).append(websocket)

    def disconnect(self, websocket: WebSocket, user_id: str = None):
        """Remove a WebSocket connection."""
        try:
            self.active_connections.remove(websocket)
        except ValueError:
            pass
        if user_id and user_id in self._user_connections:
            try:
                self._user_connections[user_id].remove(websocket)
            except ValueError:
                pass
            if not self._user_connections[user_id]:
                self._user_connections.pop(user_id, None)

    async def send_to_user(self, user_id: str, message: str):
        """Send message to all connections for a specific user."""
        connections = self._user_connections.get(user_id, [])
        for connection in connections:
            try:
                await connection.send_text(message)
            except Exception:
                pass

    async def broadcast(self, message: str, user_id: str = None):
        """Broadcast a message, optionally only to a specific user."""
        if user_id:
            await self.send_to_user(user_id, message)
        else:
            failed = []
            for connection in self.active_connections:
                try:
                    await connection.send_text(message)
                except Exception:
                    failed.append(connection)
            for connection in failed:
                self.disconnect(connection)


manager = ConnectionManager()


# =============================================================================
# Application lifespan
# =============================================================================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    global youtube_service, worker, _main_event_loop

    # Capture the running loop so the synchronous (possibly threaded) OAuth
    # token-refresh hook can schedule config saves back onto it.
    _main_event_loop = asyncio.get_running_loop()

    # Set up file logging
    log_file = get_log_file_path()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    setup_logging(log_file=log_file)

    # Quota ledger: track YouTube API units spent per UTC day so we can defer
    # mutations near the daily cap instead of burning the remainder and failing.
    _quota_ledger.configure(log_file.parent)

    config = await config_manager.load()
    youtube_service = YouTubeService(config)
    await create_default_admin()

    # Store in app state for routers
    app.state.config = config_manager.config
    app.state.config_manager = config_manager

    # Start background task processor
    from services.background_worker import BackgroundWorker
    worker = BackgroundWorker(youtube_service, manager, config_manager, task_queue)
    global background_worker
    background_worker = worker
    asyncio.create_task(worker.process_background_tasks())

    # P3: start the in-process job scheduler ticker (stdlib cron, no APScheduler).
    await worker.start()

    # Start background maintenance tasks non-blockingly so server accepts /health immediately
    async def _async_startup_tasks():
        """Run background initialization tasks after server is listening."""
        try:
            from services.db import db_engine
            await db_engine.async_init_db()
        except Exception as db_err:
            log.warning(f"Database engine init failed: {db_err}")

        try:
            if youtube_service:
                await youtube_service.disk_cache_cleanup(max_age_days=30)
        except Exception as e:
            log.warning(f"Startup disk cache cleanup failed (non-fatal): {e}")

        try:
            if youtube_service and hasattr(youtube_service, '_cache'):
                await youtube_service._cache.cleanup_stale()
        except Exception as e:
            log.warning(f"Startup LRU cleanup failed (non-fatal): {e}")

        try:
            from api.auth import cleanup_idle_sessions
            await cleanup_idle_sessions()
        except Exception as e:
            log.warning(f"Idle session cleanup failed (non-fatal): {e}")

        try:
            from api.bulk_operations import operations_storage
            await operations_storage.load()
        except Exception as e:
            log.warning(f"Failed to load bulk operations (non-fatal): {e}")

    asyncio.create_task(_async_startup_tasks())

    # Start nightly auto-apply mappings job if enabled
    async def nightly_auto_apply_mappings():
        """Nightly job to auto-apply AI mapping suggestions."""
        while True:
            try:
                await asyncio.sleep(86400)  # 24 hours
                config = config_manager.config
                if getattr(config, "ai_auto_apply_mappings", False):
                    log.info("[NIGHTLY] Running auto-apply mappings job...")
                    from services.ai_classifier import get_channel_mapping_suggestions
                    suggestions = await get_channel_mapping_suggestions()
                    excluded = set(getattr(config, "excluded_playlists", []) or [])
                    for s in suggestions:
                        if s.get("playlist_id") in excluded:
                            continue
                        if s["move_count"] >= 3:
                            config.channel_mappings[s["channel_id"]] = s["playlist_id"]
                            log.info(f"[NIGHTLY] Auto-applied mapping: {s['channel_title']} -> {s['playlist_name']}")
                    await config_manager.save(config)
                    log.info("[NIGHTLY] Auto-apply mappings complete")
            except Exception as e:
                log.error(f"[NIGHTLY] Auto-apply mappings failed: {e}")

    asyncio.create_task(nightly_auto_apply_mappings())

    # Log registered routes for diagnostics
    log.info("[DIAG] Registered bulk routes: %s", [getattr(r, 'path', None) for r in bulk_router.routes])
    log.info("[DIAG] Registered auth routes: %s", [getattr(r, 'path', None) for r in auth_router.routes])
    log.info("[DIAG] Total app routes: %s", [getattr(r, 'path', None) for r in app.routes])

    yield

    # Shutdown
    log.info("motus.leap shutting down")
    await shutdown_http_client()
    from services.ai_classifier import close_classifier_client
    await close_classifier_client()
    await worker.stop()


# =============================================================================
# Rate limit handler
# =============================================================================

async def _rate_limit_exceeded_handler(request: Request, exc: RateLimitExceeded) -> Response:
    """Handle rate limit exceeded errors."""
    return PlainTextResponse(f"Rate limit exceeded: {exc.detail}", status_code=429)


try:
    import orjson
    from fastapi.responses import ORJSONResponse
    fastapi_response_class = ORJSONResponse
except (ImportError, ModuleNotFoundError, AttributeError, AssertionError):
    fastapi_response_class = JSONResponse

app = FastAPI(
    title="motus.leap",
    description="YouTube Playlist Management System",
    version="2.0.0",
    lifespan=lifespan,
    default_response_class=fastapi_response_class,
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
init_sentry()
app.add_middleware(MetricsMiddleware)

# Add CORS middleware
# Get allowed origins from environment or use defaults
_render_url = os.environ.get("RENDER_EXTERNAL_URL", "https://tubemanager.onrender.com")
_extra_origins = os.environ.get("EXTRA_ALLOWED_ORIGINS", "").split(",") if os.environ.get("EXTRA_ALLOWED_ORIGINS") else []

# Generic error handler to avoid leaking internal paths/stack traces in production responses
@app.middleware("http")
async def generic_error_handler(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
    request.state.request_id = request_id
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception as exc:
        log.exception("Unhandled exception request_id=%s", request_id)
        response = JSONResponse(
            status_code=500,
            content={"error": "Internal server error", "request_id": request_id},
        )
    response.headers["X-Request-ID"] = request_id
    response.headers["Server-Timing"] = f'app;dur={(time.perf_counter() - started) * 1000:.1f}'
    return response

from fastapi.middleware.gzip import GZipMiddleware

app.add_middleware(GZipMiddleware, minimum_size=1000)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        _render_url,
        "https://motus-leap.onrender.com",
        'http://localhost:8000',
        'http://localhost:3000',
        'http://127.0.0.1:8000',
        'http://127.0.0.1:3000',
    ] + [o.strip() for o in _extra_origins if o.strip()],
    allow_credentials=True,
    allow_methods=['GET','POST','PUT','DELETE','PATCH'],
    allow_headers=['Authorization','Content-Type','X-CSRF-Token'],
)

# Register routers
app.include_router(bulk_router, tags=["bulk"])
app.include_router(auth_router)


_html_page_cache: dict[tuple[str, float], str] = {}

async def no_cache_file_response(file_path: Path) -> Response:
    """Return HTML response with strong no-cache headers to prevent CDN/browser caching."""
    try:
        mtime = file_path.stat().st_mtime if file_path.exists() else 0
        cache_key = (str(file_path), mtime)
        content = _html_page_cache.get(cache_key)

        if not content:
            async with aiofiles.open(file_path, mode='r', encoding="utf-8") as f:
                content = await f.read()

            deploy_tag = str(int(mtime)) if mtime else str(int(__import__('time').time()))
            content = content.replace(
                '<title>motus.leap</title>',
                f'<title>motus.leap</title>\n    <meta name="deploy-time" content="{deploy_tag}">'
            )
            import re
            content = re.sub(r"\?v=\d+", f'?v={deploy_tag}', content)
            _html_page_cache[cache_key] = content

        return Response(
            content=content,
            media_type="text/html; charset=utf-8",
            headers={
                "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
                "Pragma": "no-cache",
                "Expires": "0",
                "Surrogate-Control": "no-store",
            }
        )
    except Exception as e:
        log.error(f"Failed to read file {file_path}: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to load page: {str(e)}")


# Background task queue
task_queue: asyncio.Queue = asyncio.Queue()
background_tasks_running = False
current_task_name: Optional[str] = None
worker: Optional[Any] = None


def _sync_worker_youtube_service() -> None:
    """Point the running background worker at the current youtube_service.

    After endpoints (disconnect / save_settings / reset) replace the module
    global ``youtube_service`` with a fresh instance, the worker would
    otherwise keep a stale client reference. The worker's ``youtube_service``
    property reads ``app.youtube_service`` dynamically, so in-flight and
    future tasks use the new credentials.
    """
    if background_worker is not None and youtube_service is not None:
        background_worker._youtube_service = youtube_service








# Mount static files
if not any(getattr(route, "path", "") == "/static" for route in app.routes):
    app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")

FRONTEND_DIST_DIR = BASE_DIR / "frontend" / "dist"
if FRONTEND_DIST_DIR.exists():
    if not any(getattr(route, "path", "") == "/assets" for route in app.routes):
        app.mount("/assets", StaticFiles(directory=str(FRONTEND_DIST_DIR / "assets")), name="spa_assets")

    @app.get("/app", response_class=HTMLResponse)
    @app.get("/spa", response_class=HTMLResponse)
    async def serve_spa():
        """Serve compiled React 19 SPA frontend."""
        return FileResponse(FRONTEND_DIST_DIR / "index.html")




# Favicon route — serve favicon.png for /favicon.ico requests
@app.get("/favicon.ico")
async def favicon():
    """Serve favicon to prevent 404."""
    favicon_path = WEB_DIR / "static" / "favicon.png"
    if favicon_path.exists():
        return FileResponse(favicon_path, media_type="image/png")
    # Fallback: blank 1x1 ICO
    return Response(content=b"\x00\x00\x01\x00\x01\x00\x01\x01\x00\x00\x01\x00\x18\x00\x30\x00\x00\x00\x16\x00\x00\x00" + b"\x00" * 50, media_type="image/x-icon")

# H6 FIX: Gzip compression middleware for JSON responses
_compression_cache: dict[bytes, bytes] = {}

@app.middleware("http")
async def add_compression(request: Request, call_next):
    """Add gzip compression for JSON responses to reduce bandwidth."""
    response = await call_next(request)
    
    # Only compress JSON responses over 500 bytes
    accept_encoding = request.headers.get("accept-encoding", "")
    if "gzip" in accept_encoding and response.headers.get("content-type", "").startswith("application/json"):
        body = getattr(response, 'body', None)
        if body and len(body) > 500:
            compressed = _compression_cache.get(body)
            if not compressed:
                compressed = gzip.compress(body)
                if len(_compression_cache) > 100:
                    _compression_cache.clear()
                _compression_cache[body] = compressed
            if len(compressed) < len(body):
                from starlette.responses import Response
                response = Response(
                    content=compressed,
                    status_code=response.status_code,
                    headers=dict(response.headers)
                )
                response.headers["Content-Encoding"] = "gzip"
                response.headers["Content-Length"] = str(len(compressed))
    
    # H9/H17 FIX: Add ETag and Cache-Control headers for static assets
    path = request.url.path
    if path.startswith("/static/"):
        response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"

    return response


# --- CSP strictness (motus.leap CSP-hardening workstream) -------------------
# Default behavior is UNCHANGED: every response gets the original CSP that
# allows 'unsafe-inline' (so the 8 legacy pages keep working). Strict mode is
# opt-in per-route via the `X-CSP-Mode: strict` response header AND only takes
# effect when CSP_STRICT is enabled in the environment (default OFF). This lets
# us flip pages one at a time with a kill-switch, with zero risk to the others.
_CSP_STRICT_ENABLED = os.environ.get("CSP_STRICT", "0") == "1"

# All ancestors must match: arnés nests Control Center inside its own frame.
_FRAME_ANCESTORS = (
    "'self' http://127.0.0.1:9130 http://localhost:9130 "
    "http://127.0.0.1:9140 http://localhost:9140 "
    "https://galaxybook5pro.tail7a64f4.ts.net "
    "https://harness-hub-dave.davepatrick.chatgpt.site"
)

def _csp_header(strict: bool) -> str:
    if strict:
        # Strict: no 'unsafe-inline'. All JS external + handlers removed on the
        # opted-in routes. Tailwind is served as a static stylesheet.
        return (
            "default-src 'self'; "
            "script-src 'self' https://cdnjs.cloudflare.com; "
            "style-src 'self' https://fonts.googleapis.com https://cdnjs.cloudflare.com; "
            "font-src 'self' data: https://fonts.gstatic.com https://cdnjs.cloudflare.com; "
            "img-src 'self' https://*.ytimg.com https://yt3.ggpht.com https://picsum.photos data:; "
            "connect-src 'self' https://www.googleapis.com https://www.youtube.com https://cdnjs.cloudflare.com wss://tubemanager.onrender.com ws: wss:; "
            f"frame-ancestors {_FRAME_ANCESTORS}; "
            "frame-src 'none';"
        )
    # Legacy/permissive (unchanged from before the workstream).
    return (
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com https://cdnjs.cloudflare.com; "
        "font-src 'self' data: https://fonts.gstatic.com https://cdnjs.cloudflare.com; "
        "img-src 'self' https://*.ytimg.com https://yt3.ggpht.com https://picsum.photos; "
        "connect-src 'self' https://www.googleapis.com https://www.youtube.com https://cdnjs.cloudflare.com wss://tubemanager.onrender.com ws: wss:; "
        f"frame-ancestors {_FRAME_ANCESTORS}; "
        "frame-src 'none';"
    )


@app.post("/api/csp-report")
async def csp_violation_report(request: Request):
    """Receive CSP violation reports (report-only mode).

    Lets us observe which inline scripts/handlers/styles would break on a
    strict CSP BEFORE enforcing it. Logs the violation; never errors.
    """
    try:
        body = await request.body()
        # Browsers POST either JSON or CSP-report envelope.
        try:
            data = json.loads(body)
        except Exception:
            data = {"raw": body.decode("utf-8", "replace")[:500]}
        report = data.get("csp-report", data) if isinstance(data, dict) else data
        log.warning("CSP violation report: %s", fast_dumps(report)[:500])
    except Exception as e:
        log.debug("csp-report parse failed: %s", e)
    return Response(status_code=204)


# Security middleware
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    """Add security headers including strict CSP.

    Strict mode per-route: if the downstream route set `X-CSP-Mode: strict`
    on the response AND CSP_STRICT env is enabled, emit the strict header.
    Otherwise the original permissive CSP is used (unchanged behavior).
    """
    response = await call_next(request)

    # Honor a per-route strict opt-in only when the global kill-switch is on.
    route_wants_strict = response.headers.get("X-CSP-Mode", "").lower() == "strict"
    strict = _CSP_STRICT_ENABLED and route_wants_strict

    csp = _csp_header(strict)
    # When strict is active, also attach a report-only header so any residual
    # inline usage is logged without breaking the page.
    if strict:
        response.headers["Content-Security-Policy-Report-Only"] = (
            _csp_header(strict) + " report-uri /api/csp-report"
        )
    response.headers["Content-Security-Policy"] = csp

    # Additional security headers
    # CSP frame-ancestors controls trusted cross-origin embedding. XFO cannot
    # express this allowlist, and DENY/SAMEORIGIN would block Control Center.
    if "X-Frame-Options" in response.headers:
        del response.headers["X-Frame-Options"]
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    return response



# Background task runners have been moved to services/background_worker.py


# API Models
class ActionIn(BaseModel):
    """Action request model."""
    action: str
    payload: dict[str, Any] | None = None


class MaintenanceActionIn(BaseModel):
    """Maintenance Queue action request model.

    Contract (Arwin's frontend calls this):
      action: "keep" | "remove" | "move" | "fix_all"
      type:   "dup" | "misplaced" | "move"
      video_id: str
      playlist_id: str                      (source playlist for remove/move)
      target_playlist_id: str | None        (target for move)
      playlist_item_id: str | None          (if known; otherwise looked up)
      video_title: str | None = None        (for AI training memory)
      channel_id: str | None = None         (for AI training memory)
      channel_title: str | None = None      (for AI training memory)
    """
    action: str
    type: str | None = None
    video_id: str | None = None
    playlist_id: str | None = None
    target_playlist_id: str | None = None
    playlist_item_id: str | None = None
    video_title: str | None = None
    channel_id: str | None = None
    channel_title: str | None = None


class MappingIn(BaseModel):
    """Channel mapping model."""
    channel: str
    playlist: str


class MappingsIn(BaseModel):
    """Bulk mappings model."""
    mappings: list[MappingIn] | dict[str, str] = []


class ConfigUpdateIn(BaseModel):
    """Config update model."""
    youtube_api_key: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    rules: str | None = None


# =============================================================================
# Page routes
# =============================================================================


@app.get("/")
async def index():
    """Serve root page - redirects to /auth if not authenticated."""
    return await no_cache_file_response(WEB_DIR / "dashboard.html")

@app.get("/dashboard")
async def dashboard():
    """Dashboard page - available without auth (frontend handles auth check)."""
    return await no_cache_file_response(WEB_DIR / "dashboard.html")


@app.get("/auth")
async def auth():
    """Auth page."""
    return await no_cache_file_response(WEB_DIR / "auth.html")



@app.get("/playlists")
async def playlists():
    """Playlists page."""
    return await no_cache_file_response(WEB_DIR / "playlists.html")


@app.get("/subscriptions")
async def subscriptions():
    """Subscriptions page."""
    return await no_cache_file_response(WEB_DIR / "subscriptions.html")


@app.get("/maintenance")
async def maintenance():
    """Maintenance page."""
    return await no_cache_file_response(WEB_DIR / "maintenance.html")


@app.get("/rules")
async def rules():
    """Rules & Mappings page."""
    return await no_cache_file_response(WEB_DIR / "settings.html")


@app.get("/privacy")
async def privacy():
    """Privacy Policy page (public, no auth gate — required for YouTube API compliance)."""
    return await no_cache_file_response(WEB_DIR / "privacy.html")


@app.get("/terms")
async def terms():
    """Terms of Use page (public, no auth gate — required for YouTube API compliance)."""
    return await no_cache_file_response(WEB_DIR / "terms.html")


@app.get("/ai")
@app.get("/ai/providers")
@app.get("/ai/rules")
@app.get("/ai/jobs")
async def ai_hub():
    """AI Management Hub (P1+P2+P3 wired UI)."""
    return await no_cache_file_response(WEB_DIR / "ai-hub.html")


@app.get("/bulk")
async def bulk():
    """Bulk operations page."""
    return await no_cache_file_response(WEB_DIR / "bulk.html")


@app.get("/settings")
async def settings():
    """Settings page."""
    return await no_cache_file_response(WEB_DIR / "settings.html")


@app.get("/roadmap")
async def roadmap_page() -> Response:
    return await no_cache_file_response(WEB_DIR / "roadmap.html")


@app.get("/test")
async def test_page():
    """Test page."""
    return await no_cache_file_response(WEB_DIR / "test.html")
# Health check
@app.get("/health")
async def health():
    """Health check endpoint."""
    return JSONResponse({"status": "ok"})


@app.get("/health/details")
async def health_details():
    return await detailed_health_check()


@app.get("/ready")
async def ready():
    result = await readiness_check()
    return JSONResponse(result, status_code=200 if result.get("status") == "ready" else 503)


@app.get("/live")
async def live():
    return await liveness_check()


@app.get("/metrics", dependencies=[Depends(check_role([RoleEnum.ADMIN]))])
async def metrics():
    return metrics_endpoint()


# Single-request endpoint - QUOTA OPTIMIZED
@app.get("/api/youtube/fetch-all", dependencies=[Depends(get_current_user)])
@limiter.limit("10/minute")  # Rate limit: 10 requests per minute
async def fetch_all_youtube_data(request: Request, force_refresh: bool = False):
    """Fetch ALL YouTube data in one optimized request (subscriptions, playlists, videos with duration).

    This is the QUOTA-OPTIMIZED endpoint. Use this to get everything in one call.
    Data is cached for 10 minutes to minimize API quota usage.

    Query params:
        force_refresh: If True, bypass cache and fetch fresh data
    """
    if not youtube_service:
        return {"error": "YouTube service not initialized"}
    
    # Fix 6 (quota): a forced full re-sync is the single most expensive operation
    # (hundreds of read calls). If the daily ledger is already near/at the soft
    # cap, defer it instead of firing the calls and burning the last of the
    # budget on a sync that will likely fail partway with a 403. A normal cached
    # read (force_refresh=False) is always permitted — it's ~1 unit from cache.
    if force_refresh and not _quota_ledger.ledger().can_spend(500):
        return {
            "status": "quota_deferred",
            "error": (
                f"Full re-sync deferred: daily YouTube API quota is nearly "
                f"exhausted ({_quota_ledger.ledger().used_today()}/"
                f"{_quota_ledger.SOFT_CAP} units used). Serving cached data "
                f"instead — the sync will run once quota resets."
            ),
            "used_units_today": _quota_ledger.ledger().used_today(),
            "soft_cap": _quota_ledger.SOFT_CAP,
        }

    result = await youtube_service.fetch_all_data(force_refresh=force_refresh)
    return result


@app.get("/api/playlists/names", dependencies=[Depends(get_current_user)])
async def api_playlist_names():
    """Return lightweight playlist ID+name pairs for dropdowns (fast, cached)."""
    if not youtube_service:
        return {"playlists": []}
    try:
        data = await youtube_service.list_playlists()
        playlists = data.get("playlists", [])
        def _clean_title(pid: str, title: str) -> str:
            if pid == "PL7y0zeb_CORJD72rD7pNoAoWtDW5k8oSy" or (title and title.lower() in ("to sort", "1sort", "1~sort")):
                return "1~Sort"
            return title
        return {"playlists": [{"id": p["id"], "title": _clean_title(p.get("id", ""), p.get("title", "")), "video_count": p.get("video_count", 0)} for p in playlists]}
    except Exception as e:
        log.warning(f"Failed to load playlist names: {e}")
        return {"playlists": []}


@app.get("/api/youtube/videos", dependencies=[Depends(get_current_user)])
async def get_youtube_videos(
    playlist_id: Optional[str] = None,
    force_refresh: bool = False,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    search: Optional[str] = None,
    sort: str = "title",
):
    """Get videos with duration (cached).

    Query params:
        playlist_id: If provided, filter by specific playlist
        force_refresh: If True, bypass cache
    """
    if playlist_id and playlist_id.upper() == "WL":
        try:
            from services.watch_later_service import load_watch_later_videos
            wl_videos = load_watch_later_videos()
            result = {"videos": wl_videos, "cached": True, "is_watch_later": True}
            return _paginate_video_result(result, page, page_size, search, sort)
        except Exception as e:
            log.warning(f"Error loading watch later videos: {e}")

    if not youtube_service:
        return {"videos": [], "error": "YouTube service not initialized"}
    
    result = await youtube_service.get_videos(playlist_id=playlist_id, force_refresh=force_refresh)
    return _paginate_video_result(result, page, page_size, search, sort)


def _paginate_video_result(result, page, page_size, search, sort):
    if page is None and page_size is None and not search:
        return result
    videos = list(result.get("videos") or [])
    if search:
        needle = search.casefold()
        videos = [v for v in videos if needle in f"{v.get('title', '')} {v.get('channel_title', '')}".casefold()]
    reverse = sort.startswith("-")
    sort_key = sort.lstrip("-")
    if sort_key not in {"title", "channel_title", "published_at", "video_id"}:
        raise HTTPException(status_code=400, detail="unsupported video sort")
    videos.sort(key=lambda v: (v.get(sort_key) is None, v.get(sort_key) or ""), reverse=reverse)
    size = min(max(page_size or 100, 1), 500)
    number = max(page or 1, 1)
    start = (number - 1) * size
    return {
        **result,
        "videos": videos[start:start + size],
        "pagination": {"page": number, "page_size": size, "total": len(videos), "has_more": start + size < len(videos)},
    }


@app.get("/api/youtube/duplicates", dependencies=[Depends(get_current_user)])
async def scan_duplicates_endpoint(playlist_id: Optional[str] = None):
    """Scan for duplicate videos in a playlist or all playlists.

    Reads from maintenance.json (populated by the background worker) when
    available. If that cache is absent, returns status="not_ready" rather than
    falling through to a live get_videos()/fetch_all_data() enumeration (which
    would burn the daily YouTube quota). Run Full Playlist Sync to populate it.
    """
    if not youtube_service:
        return {"duplicates": 0, "error": "YouTube service not initialized"}
    
    # Try reading from worker's maintenance.json first
    _data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
    maintenance_file = _data_dir / "maintenance.json"
    try:
        if maintenance_file.exists():
            maintenance = json.loads(await asyncio.to_thread(maintenance_file.read_text))
            dup_videos = maintenance.get("duplicated_videos", [])
            return {"duplicates": len(dup_videos), "total_videos": len(dup_videos), "playlist_id": playlist_id, "items": dup_videos}
    except Exception:
        pass

    # QUOTA GUARD: never fall through to a live get_videos()/fetch_all_data()
    # when maintenance.json is absent. That full enumeration is what exhausts
    # the daily YouTube quota on every dashboard reload/poll. Read-only cache
    # only — a full scan is an explicit user action (Full Playlist Sync).
    return {
        "duplicates": 0,
        "items": [],
        "playlist_id": playlist_id,
        "status": "not_ready",
        "error": "maintenance data not available",
    }


@app.get("/api/youtube/misplaced", dependencies=[Depends(get_current_user)])
async def scan_misplaced_endpoint(playlist_id: Optional[str] = None):
    """Scan for misplaced videos based on channel mappings.

    Reads from maintenance.json (populated by the background worker) when
    available. If that cache is absent, returns status="not_ready" rather than
    falling through to a live get_videos()/fetch_all_data() enumeration (which
    would burn the daily YouTube quota). Run Full Playlist Sync to populate it.
    """
    if not youtube_service:
        return {"misplaced": [], "error": "YouTube service not initialized"}
    
    # Try reading from worker's maintenance.json first
    _data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
    maintenance_file = _data_dir / "maintenance.json"
    try:
        if maintenance_file.exists():
            maintenance = json.loads(await asyncio.to_thread(maintenance_file.read_text))
            mis_videos = maintenance.get("misplaced_videos", [])
            if playlist_id:
                mis_videos = [v for v in mis_videos if v.get("current_playlist_id") == playlist_id]
            # Drop per-playlist "not misplaced" overrides the user has taught us.
            from services.playlist_protection import (
                is_staging_playlist,
                is_sort_staging_playlist,
                is_playlist_opted_in,
                is_video_protected_in_current_playlist
            )
            excluded = {
                (str(e.get("video_id") or e.get("id")), str(e.get("playlist_id") or e.get("current_playlist_id")))
                for e in (maintenance.get("not_misplaced") or []) if e and not is_sort_staging_playlist(
                    e.get("playlist_id") or e.get("current_playlist_id"),
                    e.get("playlist_title") or e.get("current_playlist_title"),
                )
            }

            def _is_staging_dst(item):
                tid = str(item.get("mapped_playlist_id") or item.get("target_playlist_id") or "")
                ttitle = str(item.get("mapped_playlist_title") or item.get("target_playlist_title") or "")
                return is_staging_playlist(tid, ttitle)

            cfg = config_manager.config
            opt_in_pls = getattr(cfg, 'mapped_playlists', []) or []

            def _is_opted_in(item):
                cid = str(item.get("current_playlist_id") or item.get("source_playlist_id") or "")
                ctitle = str(item.get("current_playlist_title") or item.get("source_playlist_title") or "")
                return is_playlist_opted_in(cid, ctitle, opt_in_pls)

            def _is_protected(item):
                vtitle = str(item.get("video_title") or item.get("title") or "")
                cid = str(item.get("current_playlist_id") or item.get("source_playlist_id") or "")
                ctitle = str(item.get("current_playlist_title") or item.get("source_playlist_title") or "")
                tid = str(item.get("mapped_playlist_id") or item.get("target_playlist_id") or "")
                ttitle = str(item.get("mapped_playlist_title") or item.get("target_playlist_title") or "")
                return is_video_protected_in_current_playlist(vtitle, cid, ctitle, tid, ttitle, cfg)

            mis_videos = [
                v for v in mis_videos
                if not _is_staging_dst(v)
                and _is_opted_in(v)
                and not _is_protected(v)
                and (
                    is_sort_staging_playlist(v.get("current_playlist_id") or v.get("playlist_id"), v.get("current_playlist_title"))
                    or (str(v.get("video_id") or v.get("id")), str(v.get("current_playlist_id") or v.get("playlist_id"))) not in excluded
                )
            ]

            # Enrich each item with the target playlist's display name so the
            # UI shows the title instead of the raw id. Resolve from the live
            # playlist list; fall back to the stored title, then the id itself.
            try:
                _pls = await youtube_service.list_playlists()
                _title_map = {p.get("id"): p.get("title") for p in (_pls.get("playlists") or []) if p.get("id")}
            except Exception:
                _title_map = {}
            for _v in mis_videos:
                _mid = _v.get("mapped_playlist_id") or ""
                _stored_title = _v.get("mapped_playlist_title") or ""
                # Only enrich when we have a real name — never stamp the raw id
                # as the "title" (it would mask the client-side allPlaylists
                # lookup and force the id to display).
                _resolved = _title_map.get(_mid)
                if not _resolved and _stored_title and _stored_title != _mid:
                    _resolved = _stored_title
                if _resolved:
                    _v["mapped_playlist_title"] = _resolved
                _v.setdefault("match_reason", "Channel mapping rule")
                _v.setdefault("confidence", 1.0)
                _v.setdefault("protection_reason", "No keep-in-place protection matched")
            return {"misplaced": mis_videos, "count": len(mis_videos)}
    except Exception:
        pass
    
    # QUOTA GUARD: never fall through to a live get_videos()/fetch_all_data()
    # when maintenance.json is absent. That full enumeration is what exhausts
    # the daily YouTube quota on every dashboard reload/poll. Read-only cache
    # only — a full scan is an explicit user action (Full Playlist Sync).
    return {
        "misplaced": [],
        "count": 0,
        "status": "not_ready",
    }


def _save_maintenance(maintenance: dict) -> None:
    _data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
    _data_dir.mkdir(parents=True, exist_ok=True)
    ( _data_dir / "maintenance.json").write_text(json.dumps(maintenance, separators=(',', ':')))


@app.post("/api/youtube/misplaced/exclude", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("30/minute")
async def exclude_misplaced_videos(request: Request):
    """Mark specific videos as 'not misplaced' for a given playlist (per-playlist).

    Body: {"playlist_id": str, "video_ids": [str, ...]} OR {"items": [{"video_id": str, "playlist_id": str}, ...]}
    Persisted under maintenance.json -> not_misplaced as {video_id, playlist_id}.
    Future scans of that playlist will skip these videos.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON body")

    to_exclude = []
    if "items" in body and isinstance(body["items"], list):
        for item in body["items"]:
            if isinstance(item, dict) and item.get("video_id") and item.get("playlist_id"):
                to_exclude.append((str(item["video_id"]), str(item["playlist_id"])))
    else:
        playlist_id = body.get("playlist_id") or ""
        video_ids = body.get("video_ids") or []
        if playlist_id and isinstance(video_ids, list):
            for vid in video_ids:
                if vid:
                    to_exclude.append((str(vid), str(playlist_id)))

    if not to_exclude:
        raise HTTPException(status_code=422, detail="Valid items or (playlist_id and video_ids[]) required")

    maintenance = _load_maintenance_data()
    excluded = maintenance.get("not_misplaced") or []
    seen = {
        (str(e.get("video_id") or e.get("id")), str(e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id")))
        for e in excluded if e and (e.get("video_id") or e.get("id")) and (e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id"))
    }
    added = 0
    for vid, pid in to_exclude:
        key = (str(vid), str(pid))
        if key not in seen:
            excluded.append({"video_id": str(vid), "playlist_id": str(pid)})
            seen.add(key)
            added += 1

    exc_set = {
        (str(e.get("video_id") or e.get("id")), str(e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id")))
        for e in excluded if e and (e.get("video_id") or e.get("id")) and (e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id"))
    }
    misplaced = maintenance.get("misplaced_videos") or []
    move_x_y = maintenance.get("move_from_x_to_y") or []

    maintenance["misplaced_videos"] = [
        v for v in misplaced 
        if (str(v.get("video_id") or v.get("id")), str(v.get("current_playlist_id") or v.get("playlist_id"))) not in exc_set
    ]
    maintenance["move_from_x_to_y"] = [
        v for v in move_x_y 
        if (str(v.get("video_id") or v.get("id")), str(v.get("source_playlist_id") or v.get("playlist_id"))) not in exc_set
    ]

    maintenance["not_misplaced"] = excluded
    _save_maintenance(maintenance)
    return {"status": "success", "added": added, "total_excluded": len(excluded)}


@app.post("/api/youtube/misplaced/clear-all", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("10/minute")
async def clear_all_misplaced_endpoint(request: Request):
    """Clear all misplaced video suggestions, mark all current videos as correctly placed, and optionally reset channel mappings."""
    try:
        body = await request.json()
    except Exception:
        body = {}

    reset_mappings = body.get("reset_channel_mappings", False)
    target_playlist_id = body.get("playlist_id")

    maintenance = _load_maintenance_data()
    misplaced = maintenance.get("misplaced_videos") or []
    move_x_y = maintenance.get("move_from_x_to_y") or []

    excluded = maintenance.get("not_misplaced") or []
    seen = {
        (str(e.get("video_id") or e.get("id")), str(e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id")))
        for e in excluded if e and (e.get("video_id") or e.get("id")) and (e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id"))
    }

    all_mis = misplaced + move_x_y
    if target_playlist_id and target_playlist_id.lower() != "all":
        tpid = target_playlist_id.lower()
        all_mis = [v for v in all_mis if tpid in (
            str(v.get("current_playlist_id") or "").lower(),
            str(v.get("source_playlist_id") or "").lower(),
            str(v.get("current_playlist_title") or "").lower(),
            str(v.get("source_playlist_title") or "").lower(),
            str(v.get("mapped_playlist_id") or "").lower(),
            str(v.get("target_playlist_id") or "").lower(),
            str(v.get("mapped_playlist_title") or "").lower(),
            str(v.get("target_playlist_title") or "").lower()
        )]

    added = 0
    for v in all_mis:
        vid = str(v.get("video_id") or v.get("id") or "")
        pid = str(v.get("current_playlist_id") or v.get("source_playlist_id") or v.get("playlist_id") or "")
        if vid and pid and (vid, pid) not in seen:
            excluded.append({"video_id": vid, "playlist_id": pid})
            seen.add((vid, pid))
            added += 1

    exc_set = {
        (str(e.get("video_id") or e.get("id")), str(e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id")))
        for e in excluded if e and (e.get("video_id") or e.get("id")) and (e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id"))
    }
    maintenance["misplaced_videos"] = [
        v for v in misplaced 
        if (str(v.get("video_id") or v.get("id")), str(v.get("current_playlist_id") or v.get("playlist_id"))) not in exc_set
    ]
    maintenance["move_from_x_to_y"] = [
        v for v in move_x_y 
        if (str(v.get("video_id") or v.get("id")), str(v.get("source_playlist_id") or v.get("playlist_id"))) not in exc_set
    ]
    maintenance["not_misplaced"] = excluded
    _save_maintenance(maintenance)

    if reset_mappings:
        try:
            config = config_manager.config
            config.channel_mappings = {}
            await config_manager.save(config)
            log.info("[RULES] Channel mappings successfully reset by user")
        except Exception as _cfg_err:
            log.warning(f"Error resetting channel mappings: {_cfg_err}")

    return {"status": "success", "cleared": added, "total_excluded": len(excluded)}


@app.post("/api/youtube/misplaced/reset-exemptions", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("10/minute")
async def reset_misplaced_exemptions_endpoint(request: Request):
    """Reset all 'Keep Here' exemptions so misplaced videos can be re-evaluated and displayed."""
    maintenance = _load_maintenance_data()
    before_count = len(maintenance.get("not_misplaced") or [])
    maintenance["not_misplaced"] = []
    _save_maintenance(maintenance)

    if background_worker:
        try:
            background_worker.enqueue_job("scan_misplaced")
        except Exception:
            pass

    return {"status": "success", "reset_count": before_count}


@app.get("/api/rules/mapped-playlists", dependencies=[Depends(get_current_user)])
async def get_mapped_playlists_endpoint():
    """Get list of playlists explicitly opted-in for automatic channel mapping. All playlists are exceptions by default."""
    cfg = config_manager.config
    mapped_pls = getattr(cfg, "mapped_playlists", []) or []
    all_pls = []
    if youtube_service:
        try:
            res = await youtube_service.list_playlists()
            all_pls = res.get("playlists", []) if isinstance(res, dict) else res
        except Exception:
            pass
    return {"mapped_playlists": mapped_pls, "all_playlists": all_pls}


@app.post("/api/rules/mapped-playlists", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def update_mapped_playlists_endpoint(request: Request):
    """Update list of playlists enabled for channel mapping. Playlists not listed are treated as exceptions."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    mapped_pls = body.get("mapped_playlists")
    if isinstance(mapped_pls, list):
        cfg = config_manager.config
        cfg.mapped_playlists = [str(p) for p in mapped_pls]
        await config_manager.save(cfg)

        # Build comprehensive opt_in_set containing both IDs and titles
        opt_in_set = {str(p).lower() for p in cfg.mapped_playlists}
        if youtube_service:
            try:
                pls = await youtube_service.list_playlists()
                for p in (pls.get("playlists") or []):
                    pid = str(p.get("id") or "").lower()
                    ptitle = str(p.get("title") or "").lower()
                    if pid in opt_in_set or ptitle in opt_in_set:
                        if pid: opt_in_set.add(pid)
                        if ptitle: opt_in_set.add(ptitle)
            except Exception:
                pass

        # Dynamically prune maintenance.json so unmapped playlists disappear immediately
        maintenance = _load_maintenance_data()
        def _is_opted_in(item):
            cid = str(item.get("current_playlist_id") or item.get("source_playlist_id") or "").lower()
            ctitle = str(item.get("current_playlist_title") or item.get("source_playlist_title") or "").lower()
            return cid in opt_in_set or ctitle in opt_in_set

        for key in ("misplaced_videos", "move_from_x_to_y"):
            if key in maintenance and isinstance(maintenance[key], list):
                maintenance[key] = [item for item in maintenance[key] if _is_opted_in(item)]
        _save_maintenance(maintenance)

        # Trigger an immediate background scan for misplaced videos with the new mapping rules
        if background_worker:
            try:
                background_worker.enqueue_job("scan_misplaced")
            except Exception as e:
                log.warning(f"Could not enqueue scan_misplaced job: {e}")

        # Broadcast dynamic update to connected clients
        try:
            await manager.broadcast(fast_dumps({"type": "maintenance_updated", "mapped_playlists": cfg.mapped_playlists}))
        except Exception:
            pass

        return {"status": "success", "mapped_playlists": cfg.mapped_playlists}
    raise HTTPException(status_code=422, detail="mapped_playlists list required")



@app.post("/api/youtube/misplaced/correct-mapping", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("30/minute")
async def correct_misplaced_mapping(request: Request):
    """Correct the system channel->playlist mapping for misplaced videos.

    Body: {"playlist_id": str, "channel_ids": [str, ...]}
    Sets config.channel_mappings[channel_id] = playlist_id for each channel, so
    those channels are thereafter considered to BELONG in this playlist and are
    no longer flagged as misplaced anywhere. Persisted via config_manager.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=422, detail="Invalid JSON body")
    playlist_id = body.get("playlist_id") or ""
    channel_ids = body.get("channel_ids") or []
    if not playlist_id or not isinstance(channel_ids, list):
        raise HTTPException(status_code=422, detail="playlist_id and channel_ids[] required")
    channel_ids = [str(c) for c in channel_ids if c]

    config = config_manager.config
    mappings = dict(config.channel_mappings or {})
    for cid in channel_ids:
        mappings[cid] = playlist_id
    config.channel_mappings = mappings
    await config_manager.save(config)

    # Prune updated channel items from maintenance.json misplaced_videos cache
    _data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
    m_file = _data_dir / "maintenance.json"
    if m_file.exists():
        try:
            m_data = json.loads(await asyncio.to_thread(m_file.read_text))
            if isinstance(m_data, dict) and "misplaced_videos" in m_data:
                cid_set = set(channel_ids)
                m_data["misplaced_videos"] = [
                    v for v in m_data.get("misplaced_videos", [])
                    if not (v.get("channel_id") in cid_set and v.get("current_playlist_id") == playlist_id)
                ]
                await asyncio.to_thread(lambda: m_file.write_text(json.dumps(m_data, separators=(',', ':'))))
        except Exception as m_err:
            log.warning(f"Failed to update maintenance.json in correct-mapping: {m_err}")

    return {"status": "success", "mappings": mappings}


# Stats endpoint
@app.get("/api/stats", dependencies=[Depends(get_current_user)])
@limiter.limit("30/minute")
async def stats(request: Request) -> dict[str, Any]:
    """Dashboard statistics endpoint."""
    if youtube_service:
        yt_stats = await youtube_service.get_basic_stats()
    else:
        yt_stats = {"total_playlists": 0, "total_videos": 0}

    total_playlists = yt_stats.get("total_playlists", 0)
    total_videos = yt_stats.get("total_videos", 0)

    config = config_manager.config
    # Calculate real stats from config
    ai_learning_active = getattr(config, 'ai_learning_enabled', False)
    channel_mappings_count = len(config.channel_mappings) if hasattr(config, 'channel_mappings') else 0
    total_subscriptions = yt_stats.get("total_subscriptions", 0)

    # Get real cache stats
    cache_hit_rate = "N/A"
    if youtube_service and hasattr(youtube_service, '_cache'):
        cache_stats = youtube_service._cache.get_stats()
        cache_hit_rate = cache_stats['hit_rate']

    return {
        **yt_stats,
        "total_playlists": total_playlists,
        "total_videos": total_videos,
        "playlists_count": total_playlists,
        "tracked_videos": total_videos,
        "items_data": 0,
        "still_items": 0,
        "pending_actions": task_queue.qsize(),
        "running_tasks": 1 if worker and worker.current_task_name else 0,
        "current_task": worker.current_task_name if worker else None,
        "ai_learning": ai_learning_active,
        "learning_rate": f"{(channel_mappings_count / max(total_subscriptions, 1) * 100):.1f}%" if total_subscriptions > 0 else "0%",
        "learning_rates": str(channel_mappings_count),
        "cache_hit_rate": cache_hit_rate,
        "last_scan": config.last_scan_time or "Never",
        "quota": {
            "used": _quota_ledger.ledger().used_today(),
            "remaining": _quota_ledger.ledger().remaining(),
            "daily_cap": _quota_ledger.DAILY_CAP,
            "soft_cap": _quota_ledger.SOFT_CAP,
            "scope": "locally tracked operations",
        },
        "job_progress": worker.progress_snapshot() if worker else {"state": "idle"},
    }


@app.get("/api/quota", dependencies=[Depends(get_current_user)])
async def api_quota() -> dict[str, Any]:
    used = _quota_ledger.ledger().used_today()
    return {
        "used_units": used,
        "remaining_operational_units": _quota_ledger.ledger().remaining(),
        "daily_cap": _quota_ledger.DAILY_CAP,
        "reserved_units": _quota_ledger.SAFE_MARGIN,
        "percent_used": round((used / max(_quota_ledger.DAILY_CAP, 1)) * 100, 2),
        "authoritative": False,
        "note": "Local estimate; Google Cloud Console remains authoritative.",
    }


@app.get("/api/jobs/current", dependencies=[Depends(get_current_user)])
async def api_current_job() -> dict[str, Any]:
    return worker.progress_snapshot() if worker else {"state": "idle", "completed": 0, "total": 0}


# Playlists endpoint
@app.get("/api/playlists", dependencies=[Depends(get_current_user)])
@limiter.limit("30/minute")
async def api_playlists(
    request: Request,
    force_refresh: bool = False,
    page: Optional[int] = None,
    page_size: Optional[int] = None,
    search: Optional[str] = None,
    sort: str = "title",
) -> dict[str, Any]:
    """Get playlists data."""
    if youtube_service:
        result = await youtube_service.list_playlists(force_refresh=force_refresh)
        if page is None and page_size is None and not search:
            return result
        playlists = list(result.get("playlists") or [])
        if search:
            needle = search.casefold()
            playlists = [p for p in playlists if needle in str(p.get("title") or "").casefold()]
        reverse = sort.startswith("-")
        sort_key = sort.lstrip("-")
        if sort_key not in {"title", "item_count", "id"}:
            raise HTTPException(status_code=400, detail="sort must be title, item_count, id, or prefixed with -")
        playlists.sort(key=lambda p: (p.get(sort_key) is None, p.get(sort_key) or ""), reverse=reverse)
        size = min(max(page_size or 100, 1), 500)
        number = max(page or 1, 1)
        start = (number - 1) * size
        return {
            **result,
            "playlists": playlists[start:start + size],
            "pagination": {"page": number, "page_size": size, "total": len(playlists), "has_more": start + size < len(playlists)},
        }
    return {"playlists": [], "error": "YouTube service not available"}


@app.get("/api/youtube/watch-later-count", dependencies=[Depends(get_current_user)])
async def api_watch_later_count() -> dict[str, Any]:
    """Return the number of videos in the authenticated user's Watch Later playlist."""
    # Check local snapshot first to avoid failing on Google Data API v3 WL restriction
    try:
        from services.watch_later_service import load_watch_later_videos
        vlist = load_watch_later_videos(allow_browser=False)
        if vlist:
            return {"count": len(vlist)}
    except Exception:
        pass

    if not youtube_service:
        return {"count": None, "error": "YouTube service not available"}
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        return {"count": None, "error": "YouTube not authenticated"}
    try:
        # Use get_videos which handles caching and pagination via list_videos
        result = await youtube_service.get_videos("WL")
        vlist = result.get("videos", []) if isinstance(result, dict) else (result if isinstance(result, list) else [])
        return {"count": len(vlist)}
    except Exception as e:
        log.warning(f"[WL count] Could not fetch Watch Later count: {e}")
        return {"count": None, "error": str(e)}


@app.post("/api/youtube/playlists/rename", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def rename_playlist_endpoint(payload: dict):
    playlist_id = payload.get("playlist_id")
    new_title = payload.get("new_title")
    if not playlist_id or not new_title:
        raise HTTPException(status_code=400, detail="Missing playlist_id or new_title")
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    
    try:
        google_client = yt_client._get_client(require_oauth=True)
        if google_client is None:
            raise HTTPException(status_code=500, detail="OAuth client not available")
        google_client.playlists().update(
            part="snippet",
            body={
                "id": playlist_id,
                "snippet": {
                    "title": new_title
                }
            }
        ).execute()
        # In-place cache update: update the renamed playlist in caches
        config = config_manager.config
        user_id = hashlib.sha256((config.oauth.access_token or "").encode()).hexdigest()[:16]
        all_key = f"all_data_{user_id}"
        if youtube_service._cache:
            cached_all = await youtube_service._cache.get(all_key)
            if cached_all and "playlists" in cached_all:
                for p in cached_all["playlists"]:
                    if p.get("id") == playlist_id:
                        p["title"] = new_title
                        break
                await youtube_service._cache.set(all_key, cached_all)
        return {"status": "success", "message": f"Playlist renamed to {new_title}"}
    except Exception as e:
        log.error(f"Error renaming playlist: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/youtube/playlists/delete", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def delete_playlist_endpoint(payload: dict):
    playlist_id = payload.get("playlist_id")
    if not playlist_id:
        raise HTTPException(status_code=400, detail="Missing playlist_id")
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    
    try:
        google_client = yt_client._get_client(require_oauth=True)
        if google_client is None:
            raise HTTPException(status_code=500, detail="OAuth client not available")
        google_client.playlists().delete(id=playlist_id).execute()
        
        # In-place cache update: remove the deleted playlist from caches
        config = config_manager.config
        user_id = hashlib.sha256((config.oauth.access_token or "").encode()).hexdigest()[:16]
        all_key = f"all_data_{user_id}"
        # Remove from memory cache
        if youtube_service._cache:
            cached_all = await youtube_service._cache.get(all_key)
            if cached_all and "playlists" in cached_all:
                cached_all["playlists"] = [p for p in cached_all["playlists"] if p.get("id") != playlist_id]
                stats = cached_all.get("stats") or {}
                stats["total_playlists"] = len(cached_all["playlists"])
                cached_all["stats"] = stats
                await youtube_service._cache.set(all_key, cached_all)
        
        return {"status": "success", "message": "Playlist deleted successfully"}
    except Exception as e:
        log.error(f"Error deleting playlist: {e}")
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/api/youtube/playlists/create", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def create_playlist_endpoint(body: dict):
    """Create a new YouTube playlist."""
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    title = body.get("title", "New Playlist")
    description = body.get("description", "")
    privacy = body.get("privacy", "private")
    result = await asyncio.to_thread(yt_client.create_playlist, title=title, description=description, privacy_status=privacy)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    return result


@app.post("/api/subscriptions/subscribe", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def subscribe_channel(body: dict):
    """Subscribe to a YouTube channel (accepts channel ID, @handle, or user URL)."""
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    query = (body.get("channel_id") or "").strip()
    if not query:
        raise HTTPException(status_code=400, detail="channel_id is required")
    # Accept bare ID, channel/ID, @handle, user/URL, or youtu.be URL
    m = re.search(r"channel\/([A-Za-z0-9_-]+)", query)
    if not m:
        m = re.search(r"@([A-Za-z0-9._-]+)", query)
    if not m:
        m = re.search(r"user\/([A-Za-z0-9._-]+)", query)
    if not m:
        m = re.search(r"^([A-Za-z0-9_-]{20,})$", query)
    target = m.group(1) if m else query
    # Let YouTubeClient.subscribe_to_channel handle it; on 400/not found, surface error
    result = await asyncio.to_thread(yt_client.subscribe_to_channel, target)
    if "error" in result:
        raise HTTPException(status_code=400, detail=result["error"])
    await youtube_service._cache.delete(f"subscriptions_{youtube_service._get_user_id()}")
    return result


@app.post("/api/subscriptions/unsubscribe", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def unsubscribe_channel(body: dict):
    """Unsubscribe from a YouTube channel."""
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    subscription_id = body.get("subscription_id")
    if not subscription_id:
        raise HTTPException(status_code=400, detail="subscription_id is required")
    try:
        await asyncio.to_thread(lambda: yt_client._get_client(require_oauth=True).subscriptions().delete(id=subscription_id).execute())
        await youtube_service._cache.delete(f"subscriptions_{youtube_service._get_user_id()}")
        return {"status": "success"}
    except Exception as e:
        log.error(f"Unsubscribe failed: {e}")
        raise HTTPException(status_code=400, detail=str(e))

@app.post("/api/youtube/playlists/duplicate", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def duplicate_playlist_endpoint(payload: dict):
    playlist_id = payload.get("playlist_id")
    new_title = payload.get("new_title")
    if not playlist_id or not new_title:
        raise HTTPException(status_code=400, detail="Missing playlist_id or new_title")
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    
    try:
        google_client = yt_client._get_client(require_oauth=True)
        if google_client is None:
            raise HTTPException(status_code=500, detail="OAuth client not available")
        
        # 1. Create a new playlist
        new_pl = google_client.playlists().insert(
            part="snippet,status",
            body={
                "snippet": {
                    "title": new_title,
                    "description": "Duplicated from original"
                },
                "status": {
                    "privacyStatus": "private"
                }
            }
        ).execute()
        new_playlist_id = new_pl["id"]
        
        # 2. Get videos from original playlist and copy them (in background task)
        async def copy_videos_task():
            try:
                # Retrieve all videos of original playlist
                orig_videos = await youtube_service.get_videos(playlist_id=playlist_id)
                videos_list = orig_videos.get("videos", [])
                
                # Insert each video into the new playlist
                for v in videos_list:
                    try:
                        google_client.playlistItems().insert(
                            part="snippet",
                            body={
                                "snippet": {
                                    "playlistId": new_playlist_id,
                                    "resourceId": {
                                        "kind": "youtube#video",
                                        "videoId": v.get("video_id")
                                    }
                                }
                            }
                        ).execute()
                    except Exception as ve:
                        log.error(f"Error copying video {v.get('video_id')}: {ve}")
                
                # Invalidate cache so next load picks up changes without burning quota on full re-sync
                await youtube_service._cache.delete("all_data")
                await youtube_service._cache.delete("playlists")
            except Exception as te:
                log.error(f"Error in background copy task: {te}")
                
        # Run copy task in background
        asyncio.create_task(copy_videos_task())
        
        return {"status": "success", "message": f"Duplication started. Playlist '{new_title}' is being populated."}
    except Exception as e:
        log.error(f"Error duplicating playlist: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/youtube/playlistitems/delete", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def delete_playlist_item_endpoint(payload: dict):
    playlist_item_id = payload.get("playlist_item_id")
    playlist_id = payload.get("playlist_id")
    video_id = payload.get("video_id")
    
    if not playlist_item_id and not video_id:
        raise HTTPException(status_code=400, detail="Missing playlist_item_id or video_id")
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    
    try:
        # If playlist_item_id is not provided, look it up by video_id in the playlist
        if not playlist_item_id and video_id and playlist_id:
            items = yt_client.list_playlist_items(playlist_id=playlist_id, max_results=50)
            for item in items.get("items", []):
                snippet = item.get("snippet", {})
                if snippet.get("resourceId", {}).get("videoId") == video_id:
                    playlist_item_id = item.get("id")
                    break

        if not playlist_item_id:
            raise HTTPException(status_code=404, detail="Playlist item ID not found for this video")

        yt_client.remove_video_from_playlist(playlist_item_id)
        if playlist_id:
            await youtube_service._cache_invalidate_playlist(playlist_id)
            
        return {"status": "success", "message": "Video removed from playlist"}
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"Error removing video from playlist: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# Subscriptions endpoint
@app.get("/api/subscriptions", dependencies=[Depends(get_current_user)])
async def api_subscriptions() -> dict[str, Any]:
    """Get subscriptions data."""
    if youtube_service:
        result = await youtube_service.list_subscriptions()
        # The list_subscriptions method returns {"channels": [], "total_subscriptions": N}
        # Ensure we return only the "channels" list or an empty list if an error occurred
        return {"channels": result.get("channels", []), "error": result.get("error")}
    return {"channels": [], "error": "YouTube service not available"}


# Maintenance endpoint
@app.get("/api/maintenance", dependencies=[Depends(get_current_user)])
async def api_maintenance() -> dict[str, Any]:
    """Get maintenance data enriched with resolved playlist titles, deleted count, and private count."""
    maintenance_file = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data")) / "maintenance.json"
    data: dict[str, Any] = {
        "move_from_x_to_y": [],
        "duplicated_videos": [],
        "misplaced_videos": [],
        "deleted_count": 0,
        "private_count": 0,
        "info": "Maintenance analysis requires full video scan."
    }
    if maintenance_file.exists():
        try:
            raw_data = json.loads(await asyncio.to_thread(maintenance_file.read_text))
            if isinstance(raw_data, dict):
                data.update(raw_data)
        except Exception as e:
            log.warning(f"Error reading maintenance.json: {e}")

    if youtube_service:
        # Fallback: If maintenance.json has 0 duplicate records, compute from live cached videos
        if not data.get("duplicated_videos"):
            try:
                videos_data = await youtube_service.get_videos()
                vids = videos_data.get("videos", []) if isinstance(videos_data, dict) else []
                if vids:
                    from services.duplicate_detector import compute_duplicate_groups
                    groups = compute_duplicate_groups(vids)
                    data["duplicated_videos"] = [
                        {
                            "video_id": g["canonical_video_id"],
                            "video_title": g["video_title"],
                            "channel_title": g["channel_title"],
                            "thumbnail": next((c.get("thumbnail", "") for c in g["copies"] if c.get("thumbnail")), ""),
                            "variant_ids": g["variant_ids"],
                            "exact_duplicate": g["exact_duplicate"],
                            "copy_count": g["copy_count"],
                            "playlists": g["playlists"],
                        }
                        for g in groups
                    ]
                    if background_worker:
                        await background_worker._persist_maintenance(duplicated_videos=data["duplicated_videos"])
            except Exception as _live_err:
                log.warning(f"Live duplicate calculation warning in api_maintenance: {_live_err}")

    if youtube_service:
        try:
            pls = await youtube_service.list_playlists()
            title_map = {p.get("id"): p.get("title") for p in (pls.get("playlists") or []) if p.get("id")}
            
            for key in ("misplaced_videos", "move_from_x_to_y", "duplicated_videos"):
                for item in data.get(key, []):
                    if "mapped_playlist_id" in item:
                        mid = item["mapped_playlist_id"]
                        if mid and mid in title_map:
                            item["mapped_playlist_title"] = title_map[mid]
                    if "target_playlist_id" in item:
                        tid = item["target_playlist_id"]
                        if tid and tid in title_map:
                            item["target_playlist_title"] = title_map[tid]
                    if "current_playlist_id" in item:
                        cid = item["current_playlist_id"]
                        if cid and cid in title_map:
                            item["current_playlist_title"] = title_map[cid]
                    if "source_playlist_id" in item:
                        sid = item["source_playlist_id"]
                        if sid and sid in title_map:
                            item["source_playlist_title"] = title_map[sid]
                    if "playlists" in item and isinstance(item["playlists"], list):
                        for p in item["playlists"]:
                            pid = p.get("id") or p.get("playlist_id")
                            if pid and pid in title_map:
                                p["title"] = title_map[pid]
        except Exception as e:
            log.warning(f"Failed to enrich playlist titles in api_maintenance: {e}")

        from services.playlist_protection import (
            is_staging_playlist,
            is_sort_staging_playlist,
            is_playlist_opted_in,
            is_video_protected_in_current_playlist
        )

        def _is_staging_dst(item):
            tid = str(item.get("mapped_playlist_id") or item.get("target_playlist_id") or "")
            ttitle = str(item.get("mapped_playlist_title") or item.get("target_playlist_title") or "")
            return is_staging_playlist(tid, ttitle)

        def _is_staging_source(item):
            cid = str(item.get("current_playlist_id") or item.get("source_playlist_id") or "")
            ctitle = str(item.get("current_playlist_title") or item.get("source_playlist_title") or "")
            return is_sort_staging_playlist(cid, ctitle)

        cfg = config_manager.config
        opt_in_pls = getattr(cfg, 'mapped_playlists', []) or []

        def _is_opted_in(item):
            cid = str(item.get("current_playlist_id") or item.get("source_playlist_id") or "")
            ctitle = str(item.get("current_playlist_title") or item.get("source_playlist_title") or "")
            return is_playlist_opted_in(cid, ctitle, opt_in_pls)

        def _is_protected(item):
            vtitle = str(item.get("video_title") or item.get("title") or "")
            cid = str(item.get("current_playlist_id") or item.get("source_playlist_id") or "")
            ctitle = str(item.get("current_playlist_title") or item.get("source_playlist_title") or "")
            tid = str(item.get("mapped_playlist_id") or item.get("target_playlist_id") or "")
            ttitle = str(item.get("mapped_playlist_title") or item.get("target_playlist_title") or "")
            return is_video_protected_in_current_playlist(vtitle, cid, ctitle, tid, ttitle, cfg)

        excluded = {
            (str(e.get("video_id") or e.get("id")), str(e.get("playlist_id") or e.get("current_playlist_id") or e.get("source_playlist_id")))
            for e in (data.get("not_misplaced") or []) if e
        }
        for key in ("misplaced_videos", "move_from_x_to_y"):
            if key in data and isinstance(data[key], list):
                orig_len = len(data[key])
                data[key] = [
                    item for item in data[key]
                    if not _is_staging_dst(item)
                    and _is_opted_in(item)
                    and not _is_protected(item)
                    and (
                        _is_staging_source(item)
                        or (str(item.get("video_id") or item.get("id")), str(item.get("current_playlist_id") or item.get("source_playlist_id") or item.get("playlist_id"))) not in excluded
                    )
                ]
                if len(data[key]) != orig_len:
                    _save_maintenance(data)

        data["mapped_playlists"] = opt_in_pls

        restricted_private = set(data.get("restricted_private_videos", []))
        try:
            all_videos = await youtube_service.get_videos()
            vlist = all_videos.get("videos", []) if isinstance(all_videos, dict) else []
            if vlist:
                deleted_vids = []
                private_vids = []
                for v in vlist:
                    t = (v.get("title") or "").strip().lower()
                    d = (v.get("description") or "").strip().lower()
                    st = (v.get("status") or "").strip().lower()
                    priv = (v.get("privacy_status") or "").strip().lower()
                    vid_id = v.get("video_id") or v.get("id")
                    if st == "deleted" or t in ["[deleted video]", "deleted video", "deleted"] or "this video is unavailable" in d:
                        deleted_vids.append(v)
                    elif (st == "private" or priv == "private" or t == "private video") and vid_id not in restricted_private:
                        private_vids.append(v)
                data["deleted_count"] = len(deleted_vids)
                data["private_count"] = len(private_vids)
        except Exception as e:
            log.warning(f"Failed to calculate deleted/private counts: {e}")

    return data


@app.post("/api/maintenance/remove-deleted", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def api_maintenance_remove_deleted(allow_uncached: bool = False):
    """Scan all playlists and remove deleted/unavailable videos.

    QUOTA-OPTIMIZED: Uses cached video data from the last full sync to
    identify deleted videos. Only the actual playlistItems.delete() calls
    hit the YouTube API (50 units each). The old approach re-listed every
    playlist + every video via fresh API calls (~185 units) BEFORE any
    deletions even started.
    """
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")

    google_client = yt_client._get_client(require_oauth=True)
    if not google_client:
        raise HTTPException(status_code=401, detail="Authenticated Google API client unavailable")

    removed_count = 0
    errors = []
    scanned_from_cache = False

    try:
        # ── Strategy 1: Use cached video data (ZERO quota for reads) ──
        cached_all_data = await youtube_service._load_from_disk("all_data", max_age_days=30)
        cached_videos = (cached_all_data or {}).get("videos", []) if isinstance(cached_all_data, dict) else []

        if not cached_videos and not allow_uncached:
            log.warning("[REMOVE DELETED] No cached all_data.json found. Returning cache_missing warning.")
            return {
                "status": "cache_missing",
                "message": "No recent playlist data found locally to efficiently scan for deleted videos. Running this now will consume significant YouTube API quota (~200 units). For a faster, quota-optimized scan, please run 'Full Playlist Sync' first.",
                "quota_warning": True,
                "removed_count": 0
            }

        if cached_videos:
            scanned_from_cache = True
            log.info(f"[REMOVE DELETED] Using cached data: {len(cached_videos)} videos to scan (0 API quota used for reads)")

            # Find deleted/unavailable videos from cached data
            deleted_items = []
            for vid in cached_videos:
                title = (vid.get("title") or "").strip().lower()
                desc = (vid.get("description") or "").strip().lower()
                playlist_item_id = vid.get("playlist_item_id") or vid.get("id")
                video_id = vid.get("video_id", "")

                if title in ["[deleted video]", "deleted video", "deleted"] or \
                   "this video is unavailable" in desc or \
                   not video_id:
                    if playlist_item_id:
                        deleted_items.append({
                            "item_id": playlist_item_id,
                            "playlist_id": vid.get("playlist_id", ""),
                            "title": vid.get("title", ""),
                            "video_id": video_id,
                        })

            log.info(f"[REMOVE DELETED] Found {len(deleted_items)} deleted videos in cache")

            # Only call the API for actual deletions (50 units each)
            for item in deleted_items:
                try:
                    del_req = google_client.playlistItems().delete(id=item["item_id"])
                    await _retry_on_ssl_async(del_req.execute)
                    removed_count += 1
                    log.info(f"[REMOVE DELETED] Deleted item {item['item_id']} from playlist {item['playlist_id']}")
                except Exception as del_err:
                    err_str = str(del_err)
                    if "quotaExceeded" in err_str or "quota" in err_str.lower():
                        errors.append(f"Quota exceeded after removing {removed_count} items")
                        log.warning(f"[REMOVE DELETED] Quota exceeded after {removed_count} deletions")
                        break
                    errors.append(f"Failed item {item['item_id']} in {item['playlist_id']}: {del_err}")

            # Prune removed or non-existent deleted items from cached_all_data
            if deleted_items:
                del_ids = {item["item_id"] for item in deleted_items}
                cached_all_data["videos"] = [
                    v for v in cached_videos 
                    if (v.get("playlist_item_id") or v.get("id")) not in del_ids
                ]
                await youtube_service._save_to_disk("all_data", cached_all_data)

        else:
            # ── Strategy 2: Fallback to live API scan (no cached data available) ──
            log.info("[REMOVE DELETED] No cached data available, falling back to live API scan")

            playlists = []
            pl_token = None
            while True:
                pl_req = google_client.playlists().list(
                    part="snippet", mine=True, maxResults=50, pageToken=pl_token
                )
                pl_res = await _retry_on_ssl_async(pl_req.execute)
                items = pl_res.get("items", [])
                playlists.extend(items)
                pl_token = pl_res.get("nextPageToken")
                if not pl_token:
                    break

            for pl in playlists:
                pl_id = pl.get("id")
                if not pl_id:
                    continue

                page_token = None
                while True:
                    items_req = google_client.playlistItems().list(
                        part="snippet,status", playlistId=pl_id, maxResults=50, pageToken=page_token
                    )
                    items_resp = await _retry_on_ssl_async(items_req.execute)

                    items = items_resp.get("items", [])
                    for item in items:
                        item_id = item.get("id")
                        snippet = item.get("snippet", {})
                        title = (snippet.get("title") or "").strip().lower()
                        desc = (snippet.get("description") or "").strip().lower()

                        if title in ["[deleted video]", "deleted video", "deleted"] or "this video is unavailable" in desc or not snippet.get("resourceId", {}).get("videoId"):
                            if item_id:
                                try:
                                    del_req = google_client.playlistItems().delete(id=item_id)
                                    await _retry_on_ssl_async(del_req.execute)
                                    removed_count += 1
                                    log.info(f"[REMOVE DELETED] Deleted item {item_id} from playlist {pl_id}")
                                except Exception as del_err:
                                    errors.append(f"Failed item {item_id} in {pl_id}: {del_err}")

                    page_token = items_resp.get("nextPageToken")
                    if not page_token:
                        break

        # Update maintenance.json deleted_count to 0 or remaining count
        _data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
        m_file = _data_dir / "maintenance.json"
        if m_file.exists():
            try:
                m_data = json.loads(await asyncio.to_thread(m_file.read_text))
                if isinstance(m_data, dict):
                    m_data["deleted_count"] = 0 if (scanned_from_cache and not deleted_items) else max(0, (m_data.get("deleted_count") or 0) - removed_count)
                    await asyncio.to_thread(lambda: m_file.write_text(json.dumps(m_data, indent=2)))
            except Exception as m_err:
                log.warning(f"Failed to update maintenance.json deleted_count: {m_err}")

        # SCOPED invalidation (quota fix): only drop the per-playlist caches that
        # were actually touched, NEVER the global all_data/playlists blobs — those
        # force a full ~200-unit re-sync on the next read.
        if removed_count > 0 and youtube_service:
            try:
                touched = {item.get("playlist_id") for item in deleted_items if item.get("playlist_id")}
                for pid in touched:
                    await youtube_service._cache_invalidate_playlist(pid)
            except Exception:
                pass

        source = "cached data" if scanned_from_cache else "live API"
        msg = f"Successfully removed {removed_count} deleted video(s) across all playlists (scanned from {source})." if removed_count > 0 else f"No deleted videos were found (scanned from {source})."
        return {
            "status": "success",
            "removed_count": removed_count,
            "errors": errors,
            "message": msg
        }

    except Exception as e:
        log.error(f"Error in remove_deleted: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/maintenance/move-private", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def api_maintenance_move_private(allow_uncached: bool = False):
    """Move all private videos to a new or existing playlist 'Check Later'.

    QUOTA-OPTIMIZED: Uses cached video + playlist data to identify private
    videos and the 'Check Later' playlist (ZERO quota for reads). Only the
    actual playlistItems.insert() + .delete() mutations hit the YouTube API.
    """
    if not youtube_service:
        raise HTTPException(status_code=500, detail="YouTube service not initialized")
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    
    google_client = yt_client._get_client(require_oauth=True)
    if not google_client:
        raise HTTPException(status_code=401, detail="Authenticated Google API client unavailable")

    moved_count = 0
    errors = []
    restricted_video_ids = []
    quota_exceeded = False
    check_later_id = None

    try:
        # ── Step 1: Find or create "Check Later" playlist ──
        # Try cached playlists first (0 quota)
        cached_all_data = await youtube_service._load_from_disk("all_data", max_age_days=30)
        cached_playlists = (cached_all_data or {}).get("playlists", []) if isinstance(cached_all_data, dict) else []
        cached_videos = (cached_all_data or {}).get("videos", []) if isinstance(cached_all_data, dict) else []

        if not cached_videos and not allow_uncached:
            log.warning("[MOVE PRIVATE] No cached all_data.json found. Returning cache_missing warning.")
            return {
                "status": "cache_missing",
                "message": "No recent playlist data found locally to efficiently scan for private videos. Running this now will consume significant YouTube API quota (~200 units). For a faster, quota-optimized scan, please run 'Full Playlist Sync' first.",
                "quota_warning": True,
                "moved_count": 0
            }

        # Look up "Check Later" from cache
        for pl in cached_playlists:
            if (pl.get("title") or "").strip().lower() == "check later":
                check_later_id = pl.get("id")
                log.info(f"[MOVE PRIVATE] Found 'Check Later' playlist {check_later_id} in cache")
                break

        if not check_later_id:
            # Fall back to live API to find it (1 API call — can't avoid if not cached)
            try:
                pl_token = None
                while True:
                    pl_req = google_client.playlists().list(
                        part="snippet", mine=True, maxResults=50, pageToken=pl_token
                    )
                    pl_res = await _retry_on_ssl_async(pl_req.execute)
                    for pl in pl_res.get("items", []):
                        if (pl.get("snippet", {}).get("title") or "").strip().lower() == "check later":
                            check_later_id = pl.get("id")
                            break
                    if check_later_id:
                        break
                    pl_token = pl_res.get("nextPageToken")
                    if not pl_token:
                        break
            except Exception as pl_err:
                if "quotaExceeded" in str(pl_err) or "quota" in str(pl_err).lower():
                    quota_exceeded = True
                else:
                    raise

        if not quota_exceeded and not check_later_id:
            # Create "Check Later" playlist (50 units — unavoidable)
            try:
                create_req = google_client.playlists().insert(
                    part="snippet,status",
                    body={
                        "snippet": {
                            "title": "Check Later",
                            "description": "Private videos moved from other playlists for review"
                        },
                        "status": {
                            "privacyStatus": "private"
                        }
                    }
                )
                new_pl = await _retry_on_ssl_async(create_req.execute)
                if isinstance(new_pl, dict):
                    check_later_id = new_pl.get("id")
                log.info(f"[MOVE PRIVATE] Created 'Check Later' playlist with ID {check_later_id}")
            except Exception as create_err:
                if "quotaExceeded" in str(create_err) or "quota" in str(create_err).lower():
                    quota_exceeded = True
                else:
                    log.error(f"[MOVE PRIVATE] Failed to create 'Check Later' playlist: {create_err}")
                    raise HTTPException(status_code=500, detail=f"Failed to create 'Check Later' playlist: {create_err}")

        # ── Step 2: Identify and move private videos ──
        if not quota_exceeded and check_later_id:
            if cached_videos:
                # CACHE PATH: identify private videos from cached data (0 quota for reads)
                log.info(f"[MOVE PRIVATE] Scanning {len(cached_videos)} cached videos for private items (0 API quota for reads)")

                private_items = []
                for vid in cached_videos:
                    title = (vid.get("title") or "").strip().lower()
                    playlist_item_id = vid.get("playlist_item_id") or vid.get("id")
                    video_id = vid.get("video_id", "")
                    pl_id = vid.get("playlist_id", "")

                    # Skip items already in Check Later
                    if pl_id == check_later_id:
                        continue

                    if title in ["[private video]", "private video", "private"]:
                        if playlist_item_id:
                            private_items.append({
                                "item_id": playlist_item_id,
                                "video_id": video_id,
                                "playlist_id": pl_id,
                            })

                log.info(f"[MOVE PRIVATE] Found {len(private_items)} private videos in cache")

                for item in private_items:
                    if quota_exceeded:
                        break
                    inserted_ok = False
                    if item["video_id"]:
                        try:
                            ins_req = google_client.playlistItems().insert(
                                part="snippet",
                                body={
                                    "snippet": {
                                        "playlistId": check_later_id,
                                        "resourceId": {
                                            "kind": "youtube#video",
                                            "videoId": item["video_id"]
                                        }
                                    }
                                }
                            )
                            await _retry_on_ssl_async(ins_req.execute)
                            inserted_ok = True
                        except Exception as add_err:
                            err_str = str(add_err)
                            log.warning(f"Could not insert video {item['video_id']} into Check Later: {add_err}")
                            if "quotaExceeded" in err_str or "quota" in err_str.lower():
                                quota_exceeded = True
                                break
                            elif "failedPrecondition" in err_str or "400" in err_str:
                                log.info(f"Video {item['video_id']} restricted by uploader. Keeping in original playlist.")
                                errors.append(f"Video {item['video_id']}: Restricted by uploader")
                                if item["video_id"]:
                                    restricted_video_ids.append(item["video_id"])

                    if item["item_id"] and (inserted_ok or not item["video_id"]):
                        try:
                            del_req = google_client.playlistItems().delete(id=item["item_id"])
                            await _retry_on_ssl_async(del_req.execute)
                            moved_count += 1
                            log.info(f"[MOVE PRIVATE] Moved private item {item['item_id']} (video {item['video_id']}) to Check Later")
                        except Exception as del_err:
                            err_str = str(del_err)
                            log.warning(f"Could not remove item {item['item_id']}: {del_err}")
                            if "quotaExceeded" in err_str or "quota" in err_str.lower():
                                quota_exceeded = True
                                break
                            errors.append(f"Remove item {item['item_id']}: {del_err}")
            else:
                # FALLBACK: No cached data — scan live (old behavior)
                log.info("[MOVE PRIVATE] No cached data available, falling back to live API scan")

                playlists = []
                pl_token = None
                while True:
                    pl_req = google_client.playlists().list(
                        part="snippet,status", mine=True, maxResults=50, pageToken=pl_token
                    )
                    try:
                        pl_res = await _retry_on_ssl_async(pl_req.execute)
                    except Exception as pl_err:
                        if "quotaExceeded" in str(pl_err) or "quota" in str(pl_err).lower():
                            quota_exceeded = True
                            break
                        raise
                    playlists.extend(pl_res.get("items", []))
                    pl_token = pl_res.get("nextPageToken")
                    if not pl_token:
                        break

                if not quota_exceeded:
                    touched_playlists = set()
                    for pl in playlists:
                        if quota_exceeded:
                            break
                        pl_id = pl.get("id")
                        if not pl_id or pl_id == check_later_id:
                            continue

                        page_token = None
                        while True:
                            items_req = google_client.playlistItems().list(
                                part="snippet,status", playlistId=pl_id, maxResults=50, pageToken=page_token
                            )
                            try:
                                items_resp = await _retry_on_ssl_async(items_req.execute)
                            except Exception as items_err:
                                if "quotaExceeded" in str(items_err) or "quota" in str(items_err).lower():
                                    quota_exceeded = True
                                    break
                                log.warning(f"Failed to list items for playlist {pl_id}: {items_err}")
                                break

                            items = items_resp.get("items", [])
                            for item in items:
                                if quota_exceeded:
                                    break
                                item_id = item.get("id")
                                snippet = item.get("snippet", {})
                                title = (snippet.get("title") or "").strip().lower()
                                video_id = snippet.get("resourceId", {}).get("videoId")

                                if title in ["[private video]", "private video", "private"]:
                                    inserted_ok = False
                                    if video_id:
                                        try:
                                            ins_req = google_client.playlistItems().insert(
                                                part="snippet",
                                                body={
                                                    "snippet": {
                                                        "playlistId": check_later_id,
                                                        "resourceId": {
                                                            "kind": "youtube#video",
                                                            "videoId": video_id
                                                        }
                                                    }
                                                }
                                            )
                                            await _retry_on_ssl_async(ins_req.execute)
                                            inserted_ok = True
                                        except Exception as add_err:
                                            err_str = str(add_err)
                                            log.warning(f"Could not insert video {video_id} into Check Later: {add_err}")
                                            if "quotaExceeded" in err_str or "quota" in err_str.lower():
                                                quota_exceeded = True
                                                break
                                            elif "failedPrecondition" in err_str or "400" in err_str:
                                                log.info(f"Video {video_id} restricted by uploader. Keeping in original playlist.")
                                                errors.append(f"Video {video_id}: Restricted by uploader")
                                                if video_id:
                                                    restricted_video_ids.append(video_id)

                                    if item_id and (inserted_ok or not video_id):
                                        try:
                                            del_req = google_client.playlistItems().delete(id=item_id)
                                            await _retry_on_ssl_async(del_req.execute)
                                            moved_count += 1
                                            touched_playlists.add(pl_id)
                                        except Exception as del_err:
                                            err_str = str(del_err)
                                            if "quotaExceeded" in err_str or "quota" in err_str.lower():
                                                quota_exceeded = True
                                                break
                                            errors.append(f"Remove item {item_id}: {del_err}")

                            page_token = items_resp.get("nextPageToken")
                            if not page_token or quota_exceeded:
                                break

        # Record restricted_video_ids in maintenance.json
        if restricted_video_ids:
            _data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
            m_file = _data_dir / "maintenance.json"
            if m_file.exists():
                try:
                    m_data = json.loads(await asyncio.to_thread(m_file.read_text))
                    if isinstance(m_data, dict):
                        existing_r = set(m_data.get("restricted_private_videos", []))
                        existing_r.update(restricted_video_ids)
                        m_data["restricted_private_videos"] = list(existing_r)
                        await asyncio.to_thread(lambda: m_file.write_text(json.dumps(m_data, indent=2)))
                except Exception as m_err:
                    log.warning(f"Failed to update maintenance.json restricted_private_videos: {m_err}")

        # SCOPED invalidation (quota fix): only the playlists actually touched,
        # never the global all_data/playlists blobs (those force a ~200-unit
        # full re-sync on the next read).
        if moved_count > 0 and youtube_service:
            try:
                for pid in set(touched_playlists) | {check_later_id}:
                    await youtube_service._cache_invalidate_playlist(pid)
            except Exception:
                pass

        if quota_exceeded:
            msg = f"YouTube API daily quota exceeded. Moved {moved_count} private video(s) before quota limit was reached. Quota resets daily." if moved_count > 0 else "YouTube API daily quota limit reached. Please try again tomorrow when quota resets."
        elif moved_count > 0:
            msg = f"Successfully moved {moved_count} private video(s) to 'Check Later' playlist."
        elif restricted_video_ids:
            msg = f"0 private videos moved. {len(restricted_video_ids)} private video(s) are restricted by YouTube / uploader and cannot be added to playlists via the API."
        else:
            msg = "No private videos were moved across your playlists."

        return {
            "status": "success" if not quota_exceeded else "warning",
            "quota_exceeded": quota_exceeded,
            "moved_count": moved_count,
            "target_playlist_id": check_later_id,
            "errors": errors,
            "message": msg
        }
    except Exception as e:
        log.error(f"Error in move_private: {e}")
        if "quotaExceeded" in str(e) or "quota" in str(e).lower():
            return {
                "status": "warning",
                "quota_exceeded": True,
                "moved_count": moved_count,
                "target_playlist_id": check_later_id,
                "message": f"YouTube API daily quota exceeded. Moved {moved_count} private video(s) before quota limit was reached." if moved_count > 0 else "YouTube API daily quota limit reached. Please try again tomorrow."
            }
        raise HTTPException(status_code=500, detail=str(e))


async def _retry_on_ssl_async(call_fn, *args, **kwargs):
    """Retry a sync call on transient SSL errors asynchronously with await asyncio.sleep.

    ENCRYPTED_LENGTH_TOO_LONG and WRONG_VERSION_NUMBER are transient TLS
    negotiation issues that resolve on their own. Retry up to 3 times with
    a short delay between attempts, resetting the connection each time.
    """
    import ssl

    last_exc = None
    for attempt in range(3):
        try:
            return await asyncio.to_thread(call_fn, *args, **kwargs)
        except ssl.SSLError as e:
            last_exc = e
            log.warning(f"SSL error in maintenance action (attempt {attempt + 1}/3): {e}. Retrying...")
            if attempt < 2:
                await asyncio.sleep(2)
    raise last_exc



def _load_maintenance_data() -> dict[str, Any]:
    """Load maintenance.json (scan output). Returns empty-shape dict on miss."""
    maintenance_file = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data")) / "maintenance.json"
    if maintenance_file.exists():
        try:
            return json.loads(maintenance_file.read_text())
        except Exception:
            pass
    return {
        "move_from_x_to_y": [],
        "duplicated_videos": [],
        "misplaced_videos": [],
    }


def _maintenance_items_by_type(maintenance: dict[str, Any], item_type: str) -> list[dict[str, Any]]:
    """Return the list of maintenance records for a given type key."""
    if item_type == "dup":
        return maintenance.get("duplicated_videos", [])
    if item_type in ("misplaced", "move"):
        recs = maintenance.get("misplaced_videos", []) if item_type == "misplaced" else maintenance.get("move_from_x_to_y", [])
        from services.playlist_protection import (
            is_staging_playlist,
            is_sort_staging_playlist,
            is_playlist_opted_in,
            is_video_protected_in_current_playlist
        )

        def _is_staging_dst(item):
            tid = str(item.get("mapped_playlist_id") or item.get("target_playlist_id") or "")
            ttitle = str(item.get("mapped_playlist_title") or item.get("target_playlist_title") or "")
            return is_staging_playlist(tid, ttitle)

        cfg = config_manager.config
        opt_in_pls = getattr(cfg, 'mapped_playlists', []) or []

        def _is_opted_in(item):
            cid = str(item.get("current_playlist_id") or item.get("source_playlist_id") or "")
            ctitle = str(item.get("current_playlist_title") or item.get("source_playlist_title") or "")
            return is_playlist_opted_in(cid, ctitle, opt_in_pls)

        def _is_protected(item):
            vtitle = str(item.get("video_title") or item.get("title") or "")
            cid = str(item.get("current_playlist_id") or item.get("source_playlist_id") or "")
            ctitle = str(item.get("current_playlist_title") or item.get("source_playlist_title") or "")
            tid = str(item.get("mapped_playlist_id") or item.get("target_playlist_id") or "")
            ttitle = str(item.get("mapped_playlist_title") or item.get("target_playlist_title") or "")
            return is_video_protected_in_current_playlist(vtitle, cid, ctitle, tid, ttitle, cfg)

        excluded = {(str(e.get("video_id") or e.get("id")), str(e.get("playlist_id") or e.get("current_playlist_id"))) for e in (maintenance.get("not_misplaced") or []) if e}
        return [
            v for v in recs
            if not _is_staging_dst(v)
            and _is_opted_in(v)
            and not _is_protected(v)
            and (
                is_sort_staging_playlist(v.get("current_playlist_id") or v.get("source_playlist_id"), v.get("current_playlist_title") or v.get("source_playlist_title"))
                or (str(v.get("video_id") or v.get("id")), str(v.get("current_playlist_id") or v.get("source_playlist_id") or v.get("playlist_id"))) not in excluded
            )
        ]
    return []


async def _maintenance_resolve_item_id(
    yt_client, playlist_id: str, video_id: str, supplied_item_id: str | None
) -> str | None:
    """Resolve a playlistItem ID for delete/move.

    If the caller already supplied a playlist_item_id, use it directly.
    Otherwise look it up via list_videos/find_playlist_item_id (maintenance
    records do NOT store playlistItem IDs).
    """
    if supplied_item_id:
        return supplied_item_id
    # find_playlist_item_id iterates pages internally and returns the id or None.
    return yt_client.find_playlist_item_id(playlist_id, video_id)


def _maintenance_drop_record(video_id: str, item_type: str) -> None:
    """Remove a record from maintenance.json by video_id and type."""
    if not video_id:
        return
    maintenance = _load_maintenance_data()
    key_map = {"dup": "duplicated_videos", "misplaced": "misplaced_videos", "move": "move_from_x_to_y"}
    list_key = key_map.get(item_type)
    if not list_key:
        return
    items = maintenance.get(list_key, [])
    before = len(items)
    maintenance[list_key] = [r for r in items if r.get("video_id") != video_id]
    if len(maintenance[list_key]) < before:
        _save_maintenance(maintenance)


def _is_staging_playlist_dict(cp) -> bool:
    if not isinstance(cp, dict):
        p_str = str(cp).lower()
        return any(kw in p_str for kw in ("1~sort", "inbox", "unsorted", "watch later", "wl", "check later"))
    pid = (cp.get("id") or cp.get("playlist_id") or "").lower()
    ptitle = (cp.get("title") or "").lower()
    staging_kws = ("1~sort", "inbox", "unsorted", "watch later", "wl", "check later")
    return any(kw in pid or kw in ptitle for kw in staging_kws)


async def _maintenance_apply_one(
    yt_client: Any,
    *,
    action: str,
    item_type: str,
    record: dict[str, Any],
    playlist_id: str | None = None,
    target_playlist_id: str | None = None,
    playlist_item_id: str | None = None,
    video_id: str | None = None,
) -> dict[str, Any]:
    """Applies a single maintenance action to a single record using yt_client."""
    video_id = video_id or record.get("video_id")
    if not playlist_id:
        playlist_id = record.get("current_playlist_id") or record.get("source_playlist_id")
        # dup records store copies as playlists: [{id,title}] — use the first copy.
        if not playlist_id and item_type == "dup":
            _pls = record.get("playlists") or []
            if _pls:
                playlist_id = (_pls[0].get("id") if isinstance(_pls[0], dict) else None) or _pls[0]

    if action == "keep":
        # Dismiss the item from the maintenance queue.
        _maintenance_drop_record(video_id, item_type)
        return {"status": "ok", "action": "keep", "video_id": video_id,
                "message": "Item dismissed from queue"}

    if not video_id:
        return {"status": "error", "action": action, "error": "missing video_id"}

    try:
        if action == "remove":
            if not playlist_id:
                return {"status": "error", "action": "remove", "error": "missing playlist_id"}
            item_id = await _maintenance_resolve_item_id(
                yt_client, playlist_id, video_id, playlist_item_id
            )
            if not item_id:
                # Item likely already removed from the playlist — dismiss from queue.
                _maintenance_drop_record(video_id, item_type)
                return {"status": "ok", "action": "remove", "video_id": video_id,
                        "message": "Item not found in playlist (already removed), dismissed from queue"}
            try:
                # Quota guard: a remove is 1 mutation (50 units). Defer instead
                # of burning the last of the daily budget and failing.
                if not _quota_ledger.ledger().can_spend(50):
                    return _quota_ledger.ledger().deferred_result("remove", 50, video_id)
                yt_client.remove_video_from_playlist_item(item_id)
            except Exception as del_err:
                # 404 playlistItemNotFound = item already gone from YouTube.
                # Goal (video not in playlist) is met -> dismiss from the queue.
                if "404" in str(del_err) or "playlistItemNotFound" in str(del_err):
                    _maintenance_drop_record(video_id, item_type)
                    return {"status": "ok", "action": "remove", "video_id": video_id,
                            "message": "Item already removed from YouTube (playlistItem gone), dismissed from queue"}
                raise
            # Mutually successful: 1 mutation (50 units) spent.
            _quota_ledger.ledger().spend(50)
            # Invalidate cache so the change shows immediately.
            try:
                await youtube_service._cache_invalidate_playlist(playlist_id)
            except Exception:
                pass
            _maintenance_drop_record(video_id, item_type)
            return {"status": "ok", "action": "remove", "video_id": video_id,
                    "playlist_item_id": item_id}

        if action == "move":
            target_playlist_id = target_playlist_id or record.get(
                "mapped_playlist_id"
            ) or record.get("target_playlist_id")
            if not target_playlist_id:
                return {"status": "error", "action": "move", "error": "missing target_playlist_id"}

            source_pids: list[str] = []
            if item_type == "dup":
                # Find all current copies of this duplicate video
                dup_copies = record.get("copies") or record.get("playlists") or []
                if not dup_copies:
                    try:
                        m_data = _load_maintenance_data()
                        m_dups = m_data.get("duplicated_videos") or []
                        m_match = next((d for d in m_dups if d.get("video_id") == video_id), None)
                        if m_match:
                            dup_copies = m_match.get("copies") or m_match.get("playlists") or []
                    except Exception:
                        pass

                for cp in dup_copies:
                    pid = (cp.get("id") or cp.get("playlist_id")) if isinstance(cp, dict) else str(cp)
                    if pid and pid not in source_pids:
                        source_pids.append(pid)
                if playlist_id and playlist_id not in source_pids:
                    source_pids.append(playlist_id)

                if not source_pids:
                    return {"status": "error", "action": "move", "error": "missing source playlist_id"}

                already_in_target = target_playlist_id in source_pids
                pids_to_remove = [p for p in source_pids if p != target_playlist_id]
                ops_needed = (0 if already_in_target else 1) + len(pids_to_remove)
                quota_needed = ops_needed * 50

                if not _quota_ledger.ledger().can_spend(quota_needed):
                    return _quota_ledger.ledger().deferred_result("move", quota_needed, video_id)

                # Add to target playlist if not already there
                if not already_in_target:
                    yt_client.add_video_to_playlist(target_playlist_id, video_id)
                    _quota_ledger.ledger().spend(50)

                # Remove from all copies that are not the target
                for src_pid in pids_to_remove:
                    try:
                        item_id = await _maintenance_resolve_item_id(
                            yt_client, src_pid, video_id, playlist_item_id if src_pid == playlist_id else None
                        )
                        if item_id:
                            yt_client.remove_video_from_playlist_item(item_id)
                            _quota_ledger.ledger().spend(50)
                    except Exception as del_err:
                        log.warning(f"Error removing duplicate copy {video_id} from {src_pid}: {del_err}")

            else:
                if not playlist_id:
                    return {"status": "error", "action": "move", "error": "missing source playlist_id"}
                if playlist_id == target_playlist_id:
                    return {"status": "error", "action": "move", "error": "Source and destination playlists must differ"}
                # 1 delete (source) + 1 insert (target) = 2 ops (100 quota units).
                item_id = await _maintenance_resolve_item_id(
                    yt_client, playlist_id, video_id, playlist_item_id
                )
                if not item_id:
                    return {"status": "error", "action": "move",
                            "error": f"playlistItem id not found for video {video_id} in playlist {playlist_id}"}
                # A retry after a failed source deletion must reuse the saved copy.
                target_item_id = yt_client.find_playlist_item_id(target_playlist_id, video_id)
                quota_needed = 50 if target_item_id else 100
                if not _quota_ledger.ledger().can_spend(quota_needed):
                    return _quota_ledger.ledger().deferred_result("move", quota_needed, video_id)
                try:
                    if not target_item_id:
                        yt_client.add_video_to_playlist(target_playlist_id, video_id)
                        _quota_ledger.ledger().spend(50)
                    yt_client.remove_video_from_playlist_item(item_id)
                    _quota_ledger.ledger().spend(50)
                finally:
                    # Partial moves are real changes too, including failed deletes.
                    for pid in (playlist_id, target_playlist_id):
                        try:
                            await youtube_service._cache_invalidate_playlist(pid)
                        except Exception:
                            log.warning("Could not invalidate playlist cache after move: %s", pid)

            # Automatic System Learning: record video content & title training memory
            learned_content = False
            v_title = record.get("video_title") or record.get("title") or ""
            v_channel_id = record.get("channel_id") or ""
            v_channel_title = record.get("channel_title") or record.get("channel") or ""

            # Robust metadata lookup if title or channel was omitted in call
            if not v_title or v_title == video_id or not v_channel_id:
                try:
                    m_data = _load_maintenance_data()
                    m_records = (m_data.get("misplaced_videos") or []) + (m_data.get("duplicated_videos") or [])
                    m_found = next((x for x in m_records if x.get("video_id") == video_id), None)
                    if m_found:
                        if not v_title or v_title == video_id:
                            v_title = m_found.get("video_title") or m_found.get("title") or ""
                        v_channel_id = v_channel_id or m_found.get("channel_id") or ""
                        v_channel_title = v_channel_title or m_found.get("channel_title") or m_found.get("channel") or ""
                except Exception as _m_err:
                    log.warning(f"Maintenance record lookup warning for AI learning: {_m_err}")

            if (not v_title or v_title == video_id or not v_channel_id) and youtube_service:
                try:
                    v_cache = await youtube_service._cache.get("all_data")
                    if v_cache and isinstance(v_cache, dict):
                        v_list = v_cache.get("videos") or []
                        v_match = next((x for x in v_list if (isinstance(x, dict) and (x.get("video_id") == video_id or x.get("id") == video_id))), None)
                        if v_match:
                            if not v_title or v_title == video_id:
                                v_title = v_match.get("title") or ""
                            v_channel_id = v_channel_id or v_match.get("channel_id") or ""
                            v_channel_title = v_channel_title or v_match.get("channel_title") or ""
                except Exception as _c_err:
                    log.warning(f"Cache video lookup warning for AI learning: {_c_err}")

            v_title = v_title or video_id

            # Resolve source & target playlist names
            target_name = target_playlist_id
            from_name = playlist_id or (source_pids[0] if (item_type == "dup" and source_pids) else "")
            try:
                if youtube_service:
                    all_pls = await youtube_service.list_playlists()
                    for p in all_pls:
                        pid = p.get("id")
                        if pid == target_playlist_id:
                            target_name = p.get("title") or target_playlist_id
                        if pid == from_name:
                            from_name = p.get("title") or from_name
            except Exception:
                pass

            try:
                from services.ai_classifier import record_move
                await record_move(
                    video_id=video_id,
                    title=v_title,
                    channel_id=v_channel_id,
                    channel_title=v_channel_title,
                    from_playlist_name=from_name,
                    from_playlist_id=playlist_id or (source_pids[0] if (item_type == "dup" and source_pids) else ""),
                    to_playlist_name=target_name,
                    to_playlist_id=target_playlist_id,
                    source="user_move"
                )
                learned_content = True
                log.info(f"[AI LEARNING] Recorded training move: '{v_title}' ({v_channel_title}) from '{from_name}' => '{target_name}'")
            except Exception as learn_err:
                log.warning(f"[AI LEARNING] Failed to record AI content memory: {learn_err}")

            pids_to_invalidate = set([target_playlist_id, playlist_id] + (source_pids if item_type == "dup" else []))
            for pid in pids_to_invalidate:
                if pid:
                    try:
                        await youtube_service._cache_invalidate_playlist(pid)
                    except Exception:
                        pass

            _maintenance_drop_record(video_id, item_type)
            return {"status": "ok", "action": "move", "video_id": video_id,
                    "source": playlist_id or (source_pids[0] if (item_type == "dup" and source_pids) else ""),
                    "target": target_playlist_id, "learned": learned_content}
    except Exception as exc:
        err_str = str(exc)
        if "playlistNotFound" in err_str:
            return {"status": "error", "action": action, "video_id": video_id,
                    "error": "YouTube cannot access a required playlist. Refresh playlists and choose an existing destination or update its channel mapping."}
        if "quotaExceeded" in err_str or "quota" in err_str.lower() or "403" in err_str:
            log.warning(f"[QUOTA] YouTube API daily quota exceeded during maintenance '{action}': {err_str}")
            return {"status": "error", "quota_exceeded": True, "action": action, "video_id": video_id,
                    "error": f"YouTube API daily quota limit reached ({_quota_ledger.DAILY_CAP:,} units/day). Google resets quota daily."}
        log.error(f"[MAINTENANCE] Error during '{action}': {err_str}")
        return {"status": "error", "action": action, "video_id": video_id, "error": err_str}

    return {"status": "error", "action": action, "error": f"unknown action '{action}'"}


# Maintenance action endpoint
@app.post("/api/maintenance/action", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def api_maintenance_action(payload: MaintenanceActionIn) -> dict[str, Any]:
    """Apply a Maintenance Queue action (keep/remove/move/fix_all).

    Body JSON (see MaintenanceActionIn):
      { "action": "keep"|"remove"|"move"|"fix_all",
        "type": "dup"|"misplaced"|"move",
        "video_id": str, "playlist_id": str,
        "target_playlist_id": str|null, "playlist_item_id": str|null }
    """
    action = (payload.action or "").lower()
    item_type = (payload.type or "").lower()

    if action not in ("keep", "remove", "move", "fix_all"):
        return {"status": "error", "error": f"invalid action '{payload.action}'"}
    if action != "fix_all" and item_type not in ("dup", "misplaced", "move"):
        return {"status": "error", "error": f"invalid or missing type '{payload.type}'"}

    # Defense-in-depth: validate ID shapes (Sheldon's hardening note).
    if payload.video_id and not validate_video_id(payload.video_id):
        return {"status": "error", "error": "invalid video_id format"}
    if payload.playlist_id and not validate_playlist_id(payload.playlist_id):
        return {"status": "error", "error": "invalid playlist_id format"}
    if payload.target_playlist_id and not validate_playlist_id(payload.target_playlist_id):
        return {"status": "error", "error": "invalid target_playlist_id format"}
    if payload.playlist_item_id and not validate_playlist_id(payload.playlist_item_id):
        return {"status": "error", "error": "invalid playlist_item_id format"}

    if youtube_service is None:
        return {"status": "error", "error": "YouTube service not initialized"}

    yt_client = youtube_service.get_client(require_oauth=True)
    if yt_client is None:
        return {"status": "error", "error": "OAuth client not available"}

    # Single-item actions
    if action != "fix_all":
        try:
            if background_worker and background_worker.manager:
                vid_text = f" video {payload.video_id}" if payload.video_id else ""
                await background_worker._safe_broadcast({"type": "log", "message": f"[WORKER] Maintenance '{action}' on {item_type}{vid_text}..."})
            result = await _maintenance_apply_one(
                yt_client,
                action=action,
                item_type=item_type,
                record={
                    "video_title": payload.video_title,
                    "channel_id": payload.channel_id,
                    "channel_title": payload.channel_title,
                },
                playlist_id=payload.playlist_id,
                target_playlist_id=payload.target_playlist_id,
                playlist_item_id=payload.playlist_item_id,
                video_id=payload.video_id,
            )
            if result.get("status") == "ok":
                if background_worker and background_worker.manager:
                    await background_worker._safe_broadcast({"type": "log", "message": f"[WORKER] Maintenance '{action}' succeeded"})
                clean = {k: v for k, v in result.items() if k != "status"}
                return {"status": "success", **clean}
            if background_worker and background_worker.manager:
                await background_worker._safe_broadcast({"type": "log", "message": f"[ERROR] Maintenance '{action}' failed: {result.get('error')}"})
            return result
        except Exception as e:
            err_str = str(e)
            log.error(f"Maintenance action '{action}' failed: {err_str}")
            if background_worker and background_worker.manager:
                await background_worker._safe_broadcast({"type": "log", "message": f"[ERROR] Maintenance '{action}' exception: {err_str}"})
            is_quota = "quotaExceeded" in err_str or "quota" in err_str.lower() or "403" in err_str
            return {"status": "error", "quota_exceeded": is_quota, "error": err_str}

    # fix_all: apply the given action to every record of the given type.
    maintenance = _load_maintenance_data()
    records = _maintenance_items_by_type(maintenance, item_type)

    if not records and item_type == "dup" and youtube_service:
        try:
            videos_data = await youtube_service.get_videos()
            vids = videos_data.get("videos", []) if isinstance(videos_data, dict) else []
            if vids:
                from services.duplicate_detector import compute_duplicate_groups
                groups = compute_duplicate_groups(vids)
                records = [
                    {
                        "video_id": g["canonical_video_id"],
                        "video_title": g["video_title"],
                        "channel_title": g["channel_title"],
                        "thumbnail": next((c.get("thumbnail", "") for c in g["copies"] if c.get("thumbnail")), ""),
                        "variant_ids": g["variant_ids"],
                        "exact_duplicate": g["exact_duplicate"],
                        "copy_count": g["copy_count"],
                        "playlists": g["playlists"],
                        "copies": g.get("copies", []),
                    }
                    for g in groups
                ]
                if background_worker:
                    await background_worker._persist_maintenance(duplicated_videos=records)
        except Exception as _live_err:
            log.warning(f"Live duplicate fallback detection failed: {_live_err}")

    if payload.playlist_id and payload.playlist_id.lower() != "all":
        target_pid = payload.playlist_id.lower()
        filtered = []
        for rec in records:
            if item_type == "dup":
                pids = {str(cp.get("id") or cp.get("playlist_id") if isinstance(cp, dict) else cp).lower() for cp in (rec.get("playlists") or [])}
                ptitles = {str(cp.get("title") or "").lower() for cp in (rec.get("playlists") or []) if isinstance(cp, dict) and cp.get("title")}
                if target_pid in pids or target_pid in ptitles:
                    filtered.append(rec)
            else:
                cur_id = str(rec.get("current_playlist_id") or rec.get("source_playlist_id") or "").lower()
                cur_title = str(rec.get("current_playlist_title") or rec.get("source_playlist_title") or "").lower()
                tgt_id = str(rec.get("mapped_playlist_id") or rec.get("target_playlist_id") or "").lower()
                tgt_title = str(rec.get("mapped_playlist_title") or rec.get("target_playlist_title") or "").lower()
                if target_pid in (cur_id, cur_title, tgt_id, tgt_title):
                    filtered.append(rec)
        records = filtered
    needs_destination = 0
    if item_type in ("misplaced", "move"):
        try:
            destination_data = await youtube_service.list_playlists()
            destinations = destination_data.get("playlists") if isinstance(destination_data, dict) else destination_data
            if not isinstance(destinations, list):
                raise ValueError("Playlist list is unavailable")
            available_destinations = {p.get("id") for p in destinations if p.get("id")}
        except Exception:
            return {"status": "error", "error": "Could not verify destination playlists. Refresh playlists before retrying."}
        ready_records = [r for r in records if (r.get("mapped_playlist_id") or r.get("target_playlist_id")) in available_destinations]
        needs_destination = len(records) - len(ready_records)
        records = ready_records
    processed = 0
    succeeded = 0
    failed = 0
    errors = []
    quota_hit = False

    # Fix 2 (quota): resolve playlistItem IDs ONCE per source playlist instead
    # of one API read per record. A list call returns up to 50 items; for a
    # queue of N records spread across M playlists this drops the resolve reads
    # from N to M (often 1) — the single biggest read saving in fix_all.
    bulk_item_map: dict[str, dict[str, list[str]]] = {}
    _src_pids: set[str] = set()
    for _rec in records:
        if item_type == "dup":
            for _cp in (_rec.get("copies") or _rec.get("playlists") or []):
                _pid = (_cp.get("id") or _cp.get("playlist_id")) if isinstance(_cp, dict) else str(_cp)
                if _pid:
                    _src_pids.add(_pid)
        else:
            _pid = _rec.get("current_playlist_id") or _rec.get("source_playlist_id")
            if _pid:
                _src_pids.add(_pid)
    for _pid in _src_pids:
        _mapping: dict[str, list[str]] = {}
        try:
            _pt = None
            _seen_pages = set()
            while True:
                _resp = yt_client.list_videos(_pid, _pt)
                _items = _resp.get("items", [])
                if not _items:
                    break
                for _it in _items:
                    _snip = _it.get("snippet", {}) or {}
                    _rid = _snip.get("resourceId", {}) or {}
                    _vid = _rid.get("videoId")
                    _item_id = _it.get("id")
                    if _vid and _item_id:
                        _mapping.setdefault(_vid, []).append(_item_id)
                _pt = _resp.get("nextPageToken")
                if not _pt or _pt in _seen_pages:
                    break
                _seen_pages.add(_pt)
        except Exception as _map_err:
            log.warning(f"Fix2 bulk resolve failed for playlist {_pid}: {_map_err}")
        bulk_item_map[_pid] = _mapping

    used_item_ids: set[str] = set()
    for rec in records:
        if quota_hit:
            break
        if item_type == "dup":
            sub_action = "remove"
            copies_list = rec.get("copies") or []
            playlists_list = rec.get("playlists") or []
            copy_playlists = copies_list if len(copies_list) >= len(playlists_list) else playlists_list
            if not copy_playlists:
                copy_playlists = playlists_list

            # Sort: Category/destination playlists first (0), staging playlists (1~Sort, Inbox, Watch Later) last (1).
            sorted_copy_playlists = sorted(copy_playlists, key=lambda cp: 1 if _is_staging_playlist_dict(cp) else 0)
            for idx, cp in enumerate(sorted_copy_playlists):
                cp_id = (cp.get("id") or cp.get("playlist_id")) if isinstance(cp, dict) else str(cp)
                if not cp_id:
                    continue
                if idx == 0:
                    continue  # Keep the primary copy (Category playlist if available)

                copy_vid = (cp.get("video_id") if isinstance(cp, dict) else None) or rec.get("video_id")
                copy_item_id = cp.get("playlist_item_id") if isinstance(cp, dict) else None

                if not copy_item_id and copy_vid:
                    avail_ids = (bulk_item_map.get(cp_id) or {}).get(copy_vid, [])
                    for cand_id in avail_ids:
                        if cand_id not in used_item_ids:
                            copy_item_id = cand_id
                            break
                if copy_item_id:
                    used_item_ids.add(copy_item_id)

                processed += 1
                try:
                    res = await _maintenance_apply_one(
                        yt_client,
                        action=sub_action,
                        item_type=item_type,
                        record=rec,
                        playlist_id=cp_id,
                        target_playlist_id=None,
                        playlist_item_id=copy_item_id,
                        video_id=copy_vid,
                    )
                    if res.get("status") == "ok":
                        succeeded += 1
                    else:
                        err_msg = res.get("error", "unknown error")
                        is_quota = res.get("quota_exceeded") or res.get("status") == "quota_deferred" or "quota" in str(err_msg).lower()
                        if is_quota:
                            quota_hit = True
                            errors.append(err_msg)
                            break
                        failed += 1
                        errors.append(err_msg)
                except Exception as e:
                    err_str = str(e)
                    if "quotaExceeded" in err_str or "quota" in err_str.lower() or "403" in err_str:
                        quota_hit = True
                        errors.append(err_str)
                        break
                    failed += 1
                    errors.append(err_str)
            continue
        # misplaced / move
        sub_action = "move"
        processed += 1
        _src_pid = rec.get("current_playlist_id") or rec.get("source_playlist_id")
        _resolved_item_ids = (bulk_item_map.get(_src_pid) or {}).get(rec.get("video_id") or "", [])
        _resolved_item_id = next((iid for iid in _resolved_item_ids if iid not in used_item_ids), None)
        try:
            res = await _maintenance_apply_one(
                yt_client,
                action=sub_action,
                item_type=item_type,
                record=rec,
                playlist_id=_src_pid,
                target_playlist_id=None,
                playlist_item_id=_resolved_item_id,
                video_id=rec.get("video_id"),
            )
            if res.get("status") == "ok":
                if _resolved_item_id:
                    used_item_ids.add(_resolved_item_id)
                succeeded += 1
            else:
                err_msg = res.get("error", "unknown error")
                is_quota = res.get("quota_exceeded") or res.get("status") == "quota_deferred" or "quota" in str(err_msg).lower()
                if is_quota:
                    quota_hit = True
                    errors.append(err_msg)
                    break
                failed += 1
                errors.append(err_msg)
        except Exception as e:
            err_str = str(e)
            if "quotaExceeded" in err_str or "quota" in err_str.lower() or "403" in err_str:
                quota_hit = True
                errors.append(err_str)
                break
            failed += 1
            errors.append(err_str)

    if quota_hit:
        return {
            "status": "warning",
            "quota_exceeded": True,
            "processed": processed,
            "succeeded": succeeded,
            "failed": failed,
            "needs_destination": needs_destination,
            "error": f"YouTube API daily quota limit reached ({_quota_ledger.DAILY_CAP:,} units/day). Processed {succeeded} item(s) before limit. Google resets quota daily.",
            "errors": errors[:25],
        }

    return {
        "status": "success" if failed == 0 else "partial",
        "processed": processed,
        "succeeded": succeeded,
        "failed": failed,
        "needs_destination": needs_destination,
        "errors": errors[:25],
    }


class MoveWatchLaterIn(BaseModel):
    target_playlist_id: str
    source_playlist_id: str = "WL"


async def _move_all_watch_later(yt_client, target_pid: str) -> dict[str, Any]:
    """Move every Watch Later video into target_pid, confirming each save first.

    Watch Later is read and emptied over YouTube's web API, so this needs neither
    a browser nor YouTube Data API access to Watch Later (which does not exist).
    """
    from services.watch_later_transfer import read_current_watch_later, transfer_item

    target_title = target_pid
    try:
        pls_resp = await youtube_service.list_playlists()
        all_pls = pls_resp.get("playlists", []) if isinstance(pls_resp, dict) else (pls_resp if isinstance(pls_resp, list) else [])
        for p in all_pls:
            if isinstance(p, dict) and p.get("id") == target_pid:
                target_title = p.get("title") or target_pid
                break
    except Exception:
        pass

    try:
        videos = await asyncio.to_thread(read_current_watch_later)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Could not read Watch Later: {exc}")

    if not videos:
        return {"status": "ok", "moved": 0, "failed": 0,
                "message": "Watch Later is empty; nothing was moved."}

    moved_count = 0
    failed_count = 0
    for video in videos:
        try:
            await asyncio.to_thread(transfer_item, yt_client, None, target_pid, video)
            moved_count += 1
        except Exception as err:
            vid = video.get("video_id") or video.get("id")
            log.warning(f"Failed moving video {vid} from Watch Later to {target_pid}: {err}")
            failed_count += 1

    for pid in ("WL", target_pid):
        try:
            await youtube_service._cache_invalidate_playlist(pid)
        except Exception:
            pass

    return {
        "status": "ok",
        "moved": moved_count,
        "failed": failed_count,
        "message": f"Successfully moved {moved_count} video(s) from Watch Later to '{target_title}'!"
    }


@app.post("/api/maintenance/move-watch-later", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def api_move_watch_later(payload: MoveWatchLaterIn) -> dict[str, Any]:
    """Move all videos from Watch Later (or a specified source playlist) to a target playlist."""
    if youtube_service is None:
        raise HTTPException(status_code=400, detail="YouTube service not initialized")
    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=400, detail="YouTube client not authenticated")

    target_pid = payload.target_playlist_id
    source_pid = payload.source_playlist_id or "WL"
    if not target_pid:
        raise HTTPException(status_code=422, detail="target_playlist_id is required")

    if source_pid.strip().upper() == "WL" or source_pid.strip().casefold() == "watch later":
        return await _move_all_watch_later(yt_client, target_pid)

    # Fetch videos from source playlist
    source_payload = None
    try:
        source_payload = await youtube_service.get_videos(source_pid)
    except Exception as e:
        log.warning(f"Cached videos lookup for {source_pid} returned error: {e}")

    vlist = []
    if isinstance(source_payload, dict):
        vlist = source_payload.get("videos", [])
    elif isinstance(source_payload, list):
        vlist = source_payload

    if not vlist:
        try:
            # Fallback: live fetch using list_videos (correct client method)
            fetched = await youtube_service._fetch_all_paginated(
                lambda max_results, page_token: yt_client.list_videos(source_pid, page_token=page_token, max_results=max_results),
                max_results=50, max_items=500
            )
            vlist = [
                {
                    "id": it.get("contentDetails", {}).get("videoId"),
                    "playlist_item_id": it.get("id"),
                    "title": it.get("snippet", {}).get("title"),
                }
                for it in fetched if isinstance(it, dict) and it.get("contentDetails", {}).get("videoId")
            ]
        except Exception as e:
            log.warning(f"Live API fetch failed for source playlist {source_pid}: {e}")

    # Fallback to local snapshot for Watch Later if API returned 0 items
    if not vlist and (source_pid == "WL" or "watch later" in str(source_pid).lower()):
        try:
            from services.watch_later_service import load_watch_later_videos
            vlist = load_watch_later_videos(allow_browser=False)
            if not vlist:
                # Attempt browser scan if authenticated
                vlist = load_watch_later_videos(allow_browser=True)
        except Exception as snap_err:
            log.warning(f"Snapshot fallback for Watch Later failed: {snap_err}")

    if not vlist:
        return {"status": "ok", "moved": 0, "message": "No videos found in Watch Later to move. Try clicking 'Rescan' to extract latest videos from your browser session."}

    moved_count = 0
    failed_count = 0

    target_title = target_pid
    try:
        pls_resp = await youtube_service.list_playlists()
        all_pls = pls_resp.get("playlists", []) if isinstance(pls_resp, dict) else (pls_resp if isinstance(pls_resp, list) else [])
        for p in all_pls:
            if isinstance(p, dict) and p.get("id") == target_pid:
                target_title = p.get("title") or target_pid
                break
    except Exception:
        pass

    for v in vlist:
        if isinstance(v, dict):
            vid = v.get("id") or v.get("video_id")
            pli_id = v.get("playlist_item_id")
            v_title = v.get("title", vid)
            v_cid = v.get("channel_id", "")
            v_ctitle = v.get("channel_title", "")
        else:
            vid = str(v)
            pli_id = None
            v_title = vid
            v_cid = ""
            v_ctitle = ""

        if not vid:
            continue
        try:
            if not pli_id:
                pli_id = await _maintenance_resolve_item_id(yt_client, source_pid, vid, None)
            if pli_id:
                yt_client.remove_video_from_playlist_item(pli_id)
            yt_client.add_video_to_playlist(target_pid, vid)
            moved_count += 1

            try:
                from services.ai_classifier import record_move
                await record_move(
                    video_id=vid,
                    title=v_title,
                    channel_id=v_cid,
                    channel_title=v_ctitle,
                    from_playlist_name=source_pid,
                    from_playlist_id=source_pid,
                    to_playlist_name=target_title,
                    to_playlist_id=target_pid,
                    source="batch_watch_later_move"
                )
            except Exception:
                pass
        except Exception as err:
            log.warning(f"Failed moving video {vid} from {source_pid} to {target_pid}: {err}")
            failed_count += 1

    for pid in (source_pid, target_pid):
        try:
            await youtube_service._cache_invalidate_playlist(pid)
        except Exception:
            pass

    return {
        "status": "ok",
        "moved": moved_count,
        "failed": failed_count,
        "message": f"Successfully moved {moved_count} video(s) from Watch Later to '{target_title}'!"
    }


class AutoSortWatchLaterIn(BaseModel):
    items: list[dict[str, Any]]
    remove_from_watch_later: bool = False


@app.get("/api/maintenance/watch-later-preview", dependencies=[Depends(get_current_user)])
async def api_watch_later_preview(allow_browser: bool = False) -> dict[str, Any]:
    """Return a preview of Watch Later videos categorized into target playlists."""
    from services.watch_later_service import preview_watch_later_sorting
    extra_pls = {}
    if youtube_service:
        try:
            pl_resp = await youtube_service.list_playlists()
            pls = pl_resp.get("playlists", []) if isinstance(pl_resp, dict) else (pl_resp if isinstance(pl_resp, list) else [])
            for p in pls:
                if isinstance(p, dict):
                    pid = p.get("id")
                    title = p.get("title") or p.get("name")
                    if pid and title:
                        if pid == "PL7y0zeb_CORJD72rD7pNoAoWtDW5k8oSy" or title.lower() in ("to sort", "1sort", "1~sort"):
                            extra_pls["1~Sort"] = pid
                        else:
                            extra_pls[title] = pid
        except Exception as ple:
            log.warning(f"Could not load playlists for watch-later preview: {ple}")

    try:
        preview_res = preview_watch_later_sorting(allow_browser=allow_browser, extra_playlists=extra_pls)
        # If preview found 0 items, check if youtube_service has any cached WL videos
        if (not preview_res.get("items") or preview_res.get("total_count", 0) == 0) and youtube_service:
            try:
                cached_wl = await youtube_service.get_videos("WL")
                raw_vids = cached_wl.get("videos", []) if isinstance(cached_wl, dict) else (cached_wl if isinstance(cached_wl, list) else [])
                if raw_vids:
                    # Save into watch_later_snapshot.json so service can read it
                    from services.watch_later_service import DATA_DIR, BASE_DIR, _normalize_videos
                    norm = _normalize_videos(raw_vids)
                    if norm:
                        for d in [DATA_DIR, BASE_DIR]:
                            try:
                                os.makedirs(d, exist_ok=True)
                                with open(os.path.join(d, "watch_later_snapshot.json"), "w", encoding="utf-8") as f:
                                    json.dump(norm, f, indent=2, ensure_ascii=False)
                            except Exception:
                                pass
                        preview_res = preview_watch_later_sorting(allow_browser=False, extra_playlists=extra_pls)
            except Exception as wle:
                log.warning(f"Fallback check of youtube_service for WL videos failed: {wle}")

        return preview_res
    except Exception as e:
        log.error(f"Error generating Watch Later preview: {e}")
        return {
            "status": "error",
            "error": str(e),
            "items": [],
            "total_count": 0,
            "classified_count": 0,
            "unclassified_count": 0,
            "category_summary": [],
            "unmatched_channels": [],
            "available_categories": []
        }


@app.post("/api/maintenance/auto-sort-watch-later", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def api_auto_sort_watch_later(payload: AutoSortWatchLaterIn) -> dict[str, Any]:
    """Auto-sort selected Watch Later videos into their matched destination playlists."""
    if not payload.items:
        return {"status": "ok", "moved": 0, "failed": 0, "message": "No items selected to sort."}

    yt_client = None
    if youtube_service:
        try:
            yt_client = youtube_service.get_client(require_oauth=True)
        except Exception as ce:
            log.warning(f"Could not acquire OAuth YouTube client: {ce}")

    # Watch Later removal runs over YouTube's web API (InnerTube), so a browser is
    # only needed when there is no OAuth client to add the copy with.
    driver = None
    if not yt_client:
        try:
            from core.actions import get_browser
            driver = get_browser()
        except Exception as be:
            log.warning(f"Browser unavailable for adding Watch Later videos: {be}")

    from services.watch_later_service import execute_auto_sort
    try:
        result = await execute_auto_sort(
            items=payload.items,
            yt_client=yt_client,
            remove_from_source=payload.remove_from_watch_later,
            driver=driver
        )

        # Invalidate cache for all affected target playlists
        target_pids = {it.get("target_playlist_id") for it in payload.items if it.get("target_playlist_id")}
        if youtube_service:
            for pid in target_pids:
                try:
                    await youtube_service._cache_invalidate_playlist(pid)
                except Exception:
                    pass

        return result
    finally:
        if driver:
            try:
                driver.quit()
            except Exception:
                pass


# Mappings endpoints
def _norm_name(s: str) -> str:
    """Aggressively normalize a channel/playlist display name for matching.

    Exported subscription names frequently differ from the live API title by
    casing, unicode form, emoji, punctuation, or collapsed whitespace. We
    normalize to a canonical key so near-identical names still match:
      - NFKC unicode normalization (full-width -> ascii, etc.)
      - lowercase
      - strip emoji / symbols / punctuation
      - collapse all whitespace runs to a single space, then remove spaces
    """
    import unicodedata as _ud
    if not s:
        return ""
    s = _ud.normalize("NFKC", s).lower().strip()
    out = []
    for ch in s:
        cat = _ud.category(ch)
        # keep letters (L*) and numbers (N*); drop marks, punctuation, symbols
        if cat[0] in ("L", "N"):
            out.append(ch)
    return "".join(out)


def _normalize_mappings(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Normalize mappings to standard format."""
    seen: dict[str, dict[str, Any]] = {}
    for item in items or []:
        channel_id = (item.get("channel_id") or item.get("channel") or "").strip()
        playlist_id = (item.get("playlist") or item.get("playlist_id") or "").strip()
        if not channel_id:
            continue
        seen[channel_id] = {
            "channel": channel_id,
            "channel_id": channel_id,
            "playlist": playlist_id,
        }
    return list(seen.values())


def _serialize_mappings(items: list[dict[str, Any]]) -> dict[str, str]:
    """Serialize mappings to dictionary."""
    result: dict[str, str] = {}
    for item in items or []:
        channel_id = (item.get("channel_id") or item.get("channel") or "").strip()
        playlist_id = (item.get("playlist") or item.get("playlist_id") or "").strip()
        if channel_id:
            result[channel_id] = playlist_id
    return result


def _extract_mapping_items(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract mappings from request body."""
    mappings = body.get("mappings", {})
    if isinstance(mappings, list):
        return mappings
    if isinstance(mappings, dict):
        return [
            {"channel_id": channel_id, "playlist": playlist_id}
            for channel_id, playlist_id in mappings.items()
        ]
    return []


@app.get("/api/mappings", dependencies=[Depends(get_current_user)])
async def api_mappings() -> dict[str, Any]:
    """Get channel mappings."""
    config = config_manager.config
    raw = config.channel_mappings
    formatted: list[dict[str, Any]] = []
    
    if isinstance(raw, dict):
        formatted.extend(
            {
                "channel": channel_id,
                "channel_id": channel_id,
                "playlist": playlist_id,
            }
            for channel_id, playlist_id in raw.items()
        )
    elif isinstance(raw, list):
        formatted.extend(
            {
                "channel": item.get("channel_id") or item.get("channel") or "",
                "channel_id": item.get("channel_id") or item.get("channel") or "",
                "playlist": item.get("playlist") or item.get("playlist_id") or "",
            }
            for item in raw
        )
    
    return {"mappings": _normalize_mappings(formatted), "metadata": config.channel_metadata or {}}


@app.post("/api/channels/titles", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("20/minute")
async def api_channel_titles(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """Batch-resolve channel IDs -> {title, thumbnail} via channels.list.

    Used by the mappings UI to show real channel names for Auto-mapped
    channels that aren't in the user's subscriptions (so they can be
    reviewed/corrected instead of showing raw UC... IDs).
    """
    channel_ids = body.get("channel_ids") or []
    if not isinstance(channel_ids, list):
        channel_ids = [channel_ids]
    # De-dupe, keep valid-looking UC IDs, cap to avoid abuse.
    seen = set()
    cleaned = []
    for cid in channel_ids:
        cid = (cid or "").strip()
        if cid and cid not in seen and cid.startswith("UC") and len(cid) > 10:
            seen.add(cid)
            cleaned.append(cid)
    cleaned = cleaned[:1000]

    result: dict[str, Any] = {}
    if not cleaned:
        return {"titles": result}

    yt_client = youtube_service.get_client(require_oauth=True)
    if not yt_client:
        raise HTTPException(status_code=401, detail="OAuth client not available")
    try:
        google_client = yt_client._get_client(require_oauth=True)
        if google_client is None:
            raise HTTPException(status_code=401, detail="OAuth client not available")
    except Exception as e:
        log.error(f"Error getting YouTube client for channel titles: {e}")
        raise HTTPException(status_code=401, detail="OAuth client not available")

    # channels.list accepts up to 50 ids per call.
    for i in range(0, len(cleaned), 50):
        batch = cleaned[i:i + 50]
        try:
            resp = google_client.channels().list(
                part="snippet", id=",".join(batch), maxResults=50
            ).execute()
            for item in resp.get("items", []):
                cid = item["id"]
                sn = item.get("snippet", {})
                thumbs = sn.get("thumbnails", {})
                thumb = (thumbs.get("default") or thumbs.get("medium") or {}).get("url", "")
                result[cid] = {"title": sn.get("title", ""), "thumbnail": thumb}
        except Exception as e:
            log.error(f"Error resolving channel titles batch {i}: {e}")
            # Leave unresolved IDs out; frontend keeps the raw ID fallback.

    return {"titles": result}


@app.post("/api/mappings", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("30/minute")  # Rate limit: 30 save operations per minute
async def save_mappings(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """Save channel mappings."""
    mappings = _normalize_mappings(_extract_mapping_items(body))
    config = config_manager.config
    config.channel_mappings = _serialize_mappings(mappings)
    await config_manager.save(config)
    return {"message": "Mappings saved", "mappings": mappings}


@app.post("/api/channels/metadata", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("10/minute")
async def save_channel_metadata(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """Persist resolved channel metadata (name/avatar) keyed by channel ID.

    Merged losslessly into existing config.channel_metadata (never clobbers
    other keys; save() also preserves mappings + credentials). Keeps channel
    names on disk so the UI can render them immediately after a reload without
    re-hitting the YouTube API.
    """
    incoming = body.get("metadata") or {}
    if not isinstance(incoming, dict):
        raise HTTPException(status_code=422, detail="metadata must be an object")

    # Keep only well-formed entries.
    clean = {}
    for cid, info in incoming.items():
        if not isinstance(cid, str) or not cid.startswith("UC"):
            continue
        if isinstance(info, dict) and info.get("title"):
            clean[cid] = {
                "title": str(info.get("title"))[:200],
                "thumbnail": str(info.get("thumbnail", ""))[:500],
            }
    if len(clean) > 2000:
        # Cap to bound disk growth; keep the first N.
        clean = dict(list(clean.items())[:2000])

    config = config_manager.config
    merged = dict(config.channel_metadata or {})
    merged.update(clean)
    config.channel_metadata = merged
    await config_manager.save(config)
    return {"status": "success", "count": len(merged)}


@app.get("/api/channels/metadata", dependencies=[Depends(get_current_user)])
@limiter.limit("30/minute")
async def get_channel_metadata(request: Request) -> dict[str, Any]:
    """Read-only: return persisted channel metadata (name/avatar) keyed by ID.

    Clients use this to render real channel names everywhere (dashboard,
    maintenance queue, bulk) without re-hitting the YouTube API — purely a
    disk read of config.channel_metadata.
    """
    return {"metadata": config_manager.config.channel_metadata or {}}


@app.post("/api/mappings/import", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("10/minute")
async def import_mappings(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    """Import channel->playlist mappings by NAME, resolving against the
    user's live YouTube playlists + subscriptions (name->ID) using the
    app's authenticated client. No raw credentials leave the browser."""
    text = (body.get("text") or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="No mapping text provided")

    if not youtube_service:
        raise HTTPException(status_code=503, detail="YouTube service unavailable")

    # Build name->ID lookups from the authenticated account.
    # Playlists: title -> id (from list_playlists).
    # Channels: title -> id. subscriptions.list snippet carries BOTH the
    # channel title and channelId directly, so read it straight from the raw
    # items (the enriched list_subscriptions() can drop titles if the
    # secondary channels.list call fails).
    try:
        pl_data = await youtube_service.list_playlists(force_refresh=False)
        subs_data = await youtube_service.list_subscriptions(force_refresh=False)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Failed to read account data: {e}")

    playlist_by_name = {
        (p.get("title") or "").strip().lower(): p.get("id")
        for p in (pl_data.get("playlists") or [])
        if p.get("id")
    }
    # Fuzzy (normalized) fallback index: canonical-name -> id.
    playlist_by_norm: dict[str, str] = {}
    for p in (pl_data.get("playlists") or []):
        if p.get("id"):
            playlist_by_norm.setdefault(_norm_name(p.get("title") or ""), p["id"])

    channel_by_name: dict[str, str] = {}
    channel_by_norm: dict[str, str] = {}
    for sub in (subs_data.get("channels") or []):
        cid = sub.get("id") or sub.get("channel_id") or ""
        title = (sub.get("title") or "").strip()
        if cid and title:
            channel_by_name.setdefault(title.lower(), cid)
            channel_by_norm.setdefault(_norm_name(title), cid)

    # Second pass: many channel names are actually YouTube HANDLES (single
    # tokens like "0musa07", "2CELLOS") that aren't in the user's
    # subscriptions. Resolve those cheaply via channels.list?forHandle
    # (API-key client, ~1 quota unit, no OAuth). Only resolve names not
    # already found via subscriptions to conserve quota.
    try:
        candidate_names = [
            ln.strip().split(" : ")[0].split(":")[0].split("-")[0].strip()
            for ln in text.splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        handle_candidates = [
            n for n in candidate_names
            if n and " " not in n and n.lower() not in channel_by_name
        ]
        if handle_candidates:
            resolved_handles = await youtube_service.resolve_channel_handles(handle_candidates)
            for h, cid in resolved_handles.items():
                channel_by_name.setdefault(h, cid)  # match by exact handle text
                channel_by_name.setdefault("@" + h, cid)  # and with leading @
    except Exception as e:
        log.warning(f"[import_mappings] handle fallback skipped: {e}")

    resolved: dict[str, str] = {}
    unmatched_channels: list[str] = []
    unmatched_playlists: list[str] = []
    skipped: int = 0

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        # Accept "channel : playlist" or "channel - playlist"
        if " : " in line:
            ch_name, pl_name = line.split(" : ", 1)
        elif ":" in line:
            ch_name, pl_name = line.split(":", 1)
        elif "-" in line:
            ch_name, pl_name = line.split("-", 1)
        else:
            skipped += 1
            continue
        ch_name = ch_name.strip()
        pl_name = pl_name.strip()
        if not ch_name or not pl_name:
            skipped += 1
            continue
        ch_key = ch_name.lower()
        pl_key = pl_name.lower()
        # Channel: exact (lower) -> handle text -> fuzzy normalized.
        cid = (
            channel_by_name.get(ch_key)
            or channel_by_name.get(ch_key.lstrip("@"))
            or channel_by_name.get("@" + ch_key.lstrip("@"))
            or channel_by_norm.get(_norm_name(ch_name))
        )
        # Playlist: exact (lower) -> fuzzy normalized.
        pid = playlist_by_name.get(pl_key) or playlist_by_norm.get(_norm_name(pl_name))
        if not cid:
            unmatched_channels.append(ch_name)
            continue
        if not pid:
            unmatched_playlists.append(pl_name)
            continue
        resolved[cid] = pid

    # Merge into existing mappings (keep prior entries not in this import).
    config = config_manager.config
    existing = config.channel_mappings or {}
    if isinstance(existing, list):
        existing = _serialize_mappings(_normalize_mappings(existing))
    merged = dict(existing)
    merged.update(resolved)
    config.channel_mappings = merged
    await config_manager.save(config)

    return {
        "message": f"Imported {len(resolved)} mappings",
        "imported": len(resolved),
        "skipped": skipped,
        "unmatched_channels": unmatched_channels,
        "unmatched_playlists": unmatched_playlists,
        "total_mappings": len(merged),
        "debug": {
            "subs_fetched": len(subs_data.get("channels") or []),
            "channels_indexed": len(channel_by_name),
            "playlists_fetched": len(playlist_by_name),
            "sample_sub_titles": sorted(channel_by_name.keys())[:15],
            "sample_playlist_titles": sorted(playlist_by_name.keys())[:15],
        },
    }


@app.post("/api/mappings/from-playlists", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("5/minute")
async def map_from_playlists(request: Request, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Derive channel->playlist mappings from the videos already in each
    playlist (majority vote per channel). Resolves non-subscribed channels
    from ground-truth data — no search-API quota needed.

    body: {"apply": bool}. apply=false (default) previews; apply=true merges
    the derived mappings into config (existing entries win on conflict unless
    "overwrite": true).
    """
    if not youtube_service:
        raise HTTPException(status_code=503, detail="YouTube service unavailable")
    body = body or {}
    apply = bool(body.get("apply"))
    overwrite = bool(body.get("overwrite"))

    result = await youtube_service.map_channels_from_playlist_contents()
    if result.get("error"):
        raise HTTPException(status_code=503, detail=result["error"])

    derived: dict[str, str] = result["mapping"]
    config = config_manager.config
    existing = config.channel_mappings or {}
    if isinstance(existing, list):
        existing = _serialize_mappings(_normalize_mappings(existing))

    new_count = sum(1 for cid in derived if cid not in existing)
    conflicts = [
        {"channel_id": cid, "existing": existing[cid], "derived": derived[cid], "channel": result["channel_titles"].get(cid, cid)}
        for cid in derived
        if cid in existing and existing[cid] != derived[cid]
    ]

    applied = 0
    if apply:
        merged = dict(existing)
        for cid, pid in derived.items():
            if overwrite or cid not in merged:
                if merged.get(cid) != pid:
                    applied += 1
                merged[cid] = pid
        config.channel_mappings = merged
        # Persist the free channel titles we already harvested from
        # playlistItems.list (videoOwnerChannelTitle) — no extra quota. This
        # is how non-subscribed channels get real names without channels.list.
        titles = result.get("channel_titles") or {}
        if titles:
            md = dict(config.channel_metadata or {})
            for cid, t in titles.items():
                if t and t != cid and not md.get(cid, {}).get("title"):
                    md[cid] = {"title": t, "thumbnail": md.get(cid, {}).get("thumbnail", "")}
            config.channel_metadata = md
        await config_manager.save(config)

    return {
        "applied": applied,
        "would_add": new_count,
        "conflicts": conflicts,
        "playlists_scanned": result["playlists_scanned"],
        "videos_scanned": result["videos_scanned"],
        "channels_found": len(derived),
        "total_mappings": len(config.channel_mappings or {}),
    }


@app.post("/api/channels/backfill-names", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@limiter.limit("3/minute")
async def backfill_channel_names(request: Request) -> dict[str, Any]:
    """Harvest real channel names from already-cached playlist contents.

    Reads video snippets (videoOwnerChannelTitle) from the disk-cached
    all_data.json. To survive OAuth token rotation (which changes the cache
    dir hash), this also scans sibling user dirs for an all_data.json that
    actually contains videos. Returns diagnostics so the live box reports
    ground truth instead of a silent 0.
    """
    if not youtube_service:
        raise HTTPException(status_code=503, detail="YouTube service unavailable")

    # ---- DIAGNOSTIC: what is actually on disk? ----
    import glob, os
    diag: dict[str, Any] = {}
    try:
        base = youtube_service._user_data_dir
        diag["user_id"] = youtube_service._get_user_id()
        diag["cache_dir"] = str(base)
        diag["cache_dir_exists"] = await asyncio.to_thread(base.exists)
        # Scan ALL sibling user dirs for any all_data.json with videos.
        parent = base.parent
        candidates = []
        if await asyncio.to_thread(parent.exists):
            for d in await asyncio.to_thread(lambda: list(parent.iterdir())):
                ad = d / "all_data.json"
                if await asyncio.to_thread(ad.exists):
                    try:
                        data = json.loads(await asyncio.to_thread(ad.read_text))
                        n_vids = len(data.get("videos", []) or [])
                        candidates.append({"dir": str(d), "videos": n_vids})
                    except Exception:
                        candidates.append({"dir": str(d), "videos": -1})
        diag["all_data_candidates"] = candidates
    except Exception as e:  # noqa: BLE001
        diag["error"] = str(e)

    result = await youtube_service.map_channels_from_playlist_contents()
    if result.get("error"):
        raise HTTPException(status_code=503, detail=result["error"])
    titles = dict(result.get("channel_titles") or {})
    thumbs = {}

    # Zero-quota avatar fallback: harvest a representative VIDEO thumbnail
    # per channel from the cached playlist data (all_data.json). This is the
    # only free image available for non-subscribed mapped channels; combined
    # with the real channel logo from subscriptions.list (free, subscribers
    # only) it replaces every monogram circle with a real picture. A video
    # poster is not the channel logo, but it is a real image and beats a
    # letter — and channels.list (the only true-logo source) is quota-blocked.
    def _harvest(data):
        t, th = {}, {}
        for v in data.get("videos", []) or []:
            snip = v.get("snippet", {}) or {}
            cid = v.get("channel_id") or snip.get("videoOwnerChannelId") or snip.get("channelId")
            if not cid:
                continue
            nm = v.get("channel_title") or snip.get("videoOwnerChannelTitle") or snip.get("channelTitle")
            if nm:
                t.setdefault(cid, nm)
            thb = v.get("thumbnail") or _best_thumbnail(snip.get("thumbnails"))
            if thb:
                th.setdefault(cid, thb)
            else:
                vid = (
                    v.get("video_id")
                    or (v.get("contentDetails", {}) or {}).get("videoId")
                    or next((val for key, val in v.items() if isinstance(val, str) and YOUTUBE_VIDEO_ID_RE.match(val)), "")
                )
                if vid:
                    th.setdefault(cid, f"https://i.ytimg.com/vi/{vid}/mqdefault.jpg")
        return t, th

    # Primary cache (same dir map_channels reads from).
    primary_path = base / "all_data.json"
    try:
        ad = json.loads(await asyncio.to_thread(primary_path.read_text))
        pt, pth = _harvest(ad)
        for k, v in pt.items():
            titles.setdefault(k, v)
        for k, v in pth.items():
            thumbs.setdefault(k, v)
        diag["primary_cache_read"] = "ok"
    except Exception as e:  # noqa: BLE001
        diag["primary_cache_read"] = f"error: {e}"
        pass

    # Merge orphan siblings AFTER primary so setdefault wins.
    def _count_and_harvest_files(paths):
        t = {}
        th = {}
        total = 0
        for p in paths:
            try:
                data = json.loads(Path(p).read_text())
                total += len(data.get("videos", []) or [])
                ft, fth = _harvest(data)
                for k, v in ft.items():
                    t.setdefault(k, v)
                for k, v in fth.items():
                    th.setdefault(k, v)
            except Exception:
                pass
        return t, th, total

    primary_path = str(base / "all_data.json")
    pt2, pth2, primary_total = await asyncio.to_thread(_count_and_harvest_files, [primary_path])
    titles.update(pt2)
    thumbs.update(pth2)

    # Orphaned sibling caches (token-rotation recovery) — merge ALL of them.
    orphan_paths = []
    for cand in diag.get("all_data_candidates", []):
        if cand.get("videos", 0) > 0:
            orphan_paths.append(str(Path(cand["dir"]) / "all_data.json"))
    ot2, oth2, orphan_total = await asyncio.to_thread(_count_and_harvest_files, orphan_paths)
    titles.update(ot2)
    thumbs.update(oth2)

    thumbs_applied = 0
    config = config_manager.config
    md = dict(config.channel_metadata or {})
    added = 0
    for cid, t in titles.items():
        if not t or t == cid:
            continue
        existing = md.get(cid, {}) or {}
        new_title = not existing.get("title")
        new_thumb = not existing.get("thumbnail") and thumbs.get(cid)
        if new_title or new_thumb:
            md[cid] = {
                "title": t,
                "thumbnail": existing.get("thumbnail") or thumbs.get(cid, ""),
            }
            if new_title:
                added += 1
            if new_thumb:
                thumbs_applied += 1
    config.channel_metadata = md
    await config_manager.save(config)
    all_data_scanned = primary_total + orphan_total
    log.info(
        f"[backfill-names] playlists_scanned={result.get('playlists_scanned')} "
        f"videos_scanned={result.get('videos_scanned')} "
        f"all_data_scanned={all_data_scanned} "
        f"titles_found={len(titles)} names_added={added} thumbs_applied={thumbs_applied} "
        f"total_named={len(md)} diag={diag}"
    )
    return {
        "names_added": added,
        "total_named": len(md),
        "playlists_scanned": result.get("playlists_scanned", 0),
        "videos_scanned": result.get("videos_scanned", 0),
        "all_data_scanned": all_data_scanned,
        "titles_found": len(titles),
        "thumbs_applied": thumbs_applied,
        "thumbs_found": len(thumbs),
        "diagnostics": diag,
    }


# Playlist detail page
@app.get("/playlist/{playlist_id}")
async def playlist_detail(playlist_id: str):
    """Serve playlist detail page."""
    return await no_cache_file_response(WEB_DIR / "playlist.html")


@app.get("/api/actions/status", dependencies=[Depends(get_current_user)])
async def action_status():
    """Get action status."""
    return {"queue_size": task_queue.qsize(), "running": worker.background_tasks_running if worker else False}


# YouTube OAuth
from secrets import token_urlsafe

# In-memory state store (in production, use Redis or similar)
_oauth_states = {}

def _generate_state() -> str:
    return token_urlsafe(32)

def _store_state(state: str, data: dict = None):
    _oauth_states[state] = {"data": data or {}, "created": time.time()}

def _validate_and_consume_state(state: str) -> dict:
    """Validate and remove state. Returns stored data or empty dict if invalid."""
    if state not in _oauth_states:
        return {}
    stored = _oauth_states.pop(state)
    # Check if state is older than 10 minutes
    if time.time() - stored["created"] > 600:
        return {}
    return stored["data"]



def _is_real_token(token) -> bool:
    """Return True if *token* is a genuine credential, not a placeholder."""
    # Handle SecretStr (Pydantic) objects transparently
    if hasattr(token, 'get_secret_value'):
        val = (token.get_secret_value() or "").strip()
    else:
        val = (str(token) if token else "").strip()
    return bool(val) and not val.startswith("PLACEHOLDER") and val.lower() != "none"


@app.get("/api/youtube/status", dependencies=[Depends(get_current_user)])
async def youtube_status():
    """Check YouTube OAuth connection status."""
    config = config_manager.config
    raw_ref = config.oauth.refresh_token
    raw_acc = config.oauth.access_token
    has_ref = _is_real_token(raw_ref)
    has_acc = _is_real_token(raw_acc)
    log.info(f"[YT-STATUS] refresh_token type={type(raw_ref).__name__} len={len(raw_ref or '')} is_real={has_ref} | access_token type={type(raw_acc).__name__} len={len(raw_acc or '')} is_real={has_acc}")
    return {
        "connected": bool(has_ref or has_acc),
        "has_refresh": has_ref,
        "api_key_configured": _is_real_token(config.youtube_api_key),
    }


@app.get(
    "/api/youtube/debug-status",
    dependencies=[Depends(check_role([RoleEnum.ADMIN]))],
)
async def youtube_debug_status():
    """Return non-sensitive connection diagnostics to administrators."""
    config = config_manager.config
    return {
        "has_refresh_token": _is_real_token(config.oauth.refresh_token),
        "has_access_token": _is_real_token(config.oauth.access_token),
        "refresh_is_real": _is_real_token(config.oauth.refresh_token),
        "access_is_real": _is_real_token(config.oauth.access_token),
        "api_key_configured": _is_real_token(config.youtube_api_key),
    }


@app.post("/api/youtube/disconnect", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def youtube_disconnect():
    """Clear stored YouTube OAuth tokens."""
    global youtube_service
    config = config_manager.config
    config.oauth.access_token = ""
    config.oauth.refresh_token = ""
    config.oauth.token_expiry = 0
    await config_manager.save(config)
    # Recreate YouTubeService without OAuth tokens
    youtube_service = YouTubeService(config)
    _sync_worker_youtube_service()
    return {"message": "YouTube OAuth disconnected. Re-authorize in Settings to reconnect."}


class ImportYTCookiesIn(BaseModel):
    """Raw Netscape-format cookie file exported from a signed-in YouTube tab."""
    cookies_txt: str


@app.post("/api/import-yt-cookies", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def import_yt_cookies(payload: ImportYTCookiesIn):
    """Import a Netscape cookie export into the persistent browser profile.

    Playwright Chromium reads its cookies from
    core.actions.get_youtube_cookies_path() on every launch, so writing there is
    what actually signs the server-side browser session in. This replaces the old
    Camofox-based flow, which is not part of this deployment.
    """
    from core.actions import get_youtube_cookies_write_path
    from core.utils import append_agent_log

    cookies = []
    for line in payload.cookies_txt.splitlines():
        line = line.strip()
        if not line or (line.startswith("#") and not line.startswith("#HttpOnly_")):
            continue
        http_only = False
        if line.startswith("#HttpOnly_"):
            http_only = True
            line = line[len("#HttpOnly_"):]
        parts = line.split("\t")
        if len(parts) < 7:
            continue
        try:
            expires = float(parts[4])
        except ValueError:
            expires = -1
        cookies.append({
            "name": parts[5],
            "value": "\t".join(parts[6:]),
            "domain": parts[0],
            "path": parts[2],
            "expires": expires,
            "httpOnly": http_only,
            "secure": parts[3].upper() == "TRUE",
        })

    if not cookies:
        raise HTTPException(status_code=400, detail="No valid cookies found in the pasted text.")

    yt_cookies = [c for c in cookies if any(tag in c["domain"] for tag in ("youtube", "google", "goog"))]
    if not yt_cookies:
        raise HTTPException(status_code=400, detail="No YouTube/Google cookies found. Export cookies from youtube.com while signed in.")

    cookies_path = get_youtube_cookies_write_path()
    cookies_dir = os.path.dirname(cookies_path) or "."
    try:
        os.makedirs(cookies_dir, exist_ok=True)
        with open(cookies_path, "w", encoding="utf-8") as fh:
            json.dump(yt_cookies, fh, indent=2)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not write the cookie store at {cookies_path}: {exc}")

    # Keep a Netscape copy beside the JSON store for debugging / manual reuse.
    try:
        with open(os.path.join(cookies_dir, "youtube_cookies.txt"), "w", encoding="utf-8") as fh:
            fh.write("# Netscape HTTP Cookie File\n")
            for c in yt_cookies:
                prefix = "#HttpOnly_" if c["httpOnly"] else ""
                secure = "TRUE" if c["secure"] else "FALSE"
                exp = int(c["expires"]) if c["expires"] > 0 else 0
                fh.write(f"{prefix}{c['domain']}\tTRUE\t{c['path']}\t{secure}\t{exp}\t{c['name']}\t{c['value']}\n")
    except OSError as exc:
        append_agent_log(f"Warning: could not mirror Netscape cookie file: {exc}")

    # Saving is the import's job; reporting a dead session is a courtesy that
    # must never fail the import. check_watch_later_session() reads the store we
    # just wrote and never raises, so a signed-out export still imports and is
    # told why instead of only failing later, mid-move.
    from services.youtube_innertube import check_watch_later_session

    session = check_watch_later_session()
    signed_in = session.get("signed_in")
    warning = None
    message = f"Imported {len(yt_cookies)} cookies. They apply the next time the browser starts."
    if signed_in is False:
        warning = session["message"]
        message = f"Imported {len(yt_cookies)} cookies. {warning}"

    append_agent_log(f"Imported {len(yt_cookies)} YouTube/Google cookies to {cookies_path}.")
    return {
        "success": True,
        "count": len(yt_cookies),
        "path": cookies_path,
        "signed_in": signed_in,
        "warning": warning,
        "message": message,
    }

class SettingsIn(BaseModel):
    """Settings input model."""
    youtube_api_key: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = None
    # Raw Google client_secret.json (web or installed OAuth client). When
    # supplied we extract client_id + client_secret automatically so the user
    # never has to hand-copy them out of the downloaded file.
    oauth_client_secret_json: str | None = None
    default_privacy: str | None = None
    scan_interval: str | None = None
    max_concurrent: int | None = None
    auto_sort: bool | None = None
    notify_failures: bool | None = None
    dark_mode: bool | None = None
    log_level: str | None = None
    ai_provider: str | None = None
    ai_api_key: str | None = None
    ai_mode: str | None = None
    ai_classification_prompt: str | None = None
    ai_custom_endpoint: str | None = None
    ai_custom_model: str | None = None
    ai_auto_apply_mappings: bool | None = None


@app.get("/api/settings", dependencies=[Depends(get_current_user)])
async def get_settings():
    """Get settings."""
    config = config_manager.config
    has_ref = _is_real_token(config.oauth.refresh_token)
    has_acc = _is_real_token(config.oauth.access_token)
    yt_connected = bool(has_ref or has_acc)
    log.info(f"[GET-SETTINGS] youtube_connected={yt_connected} has_ref={has_ref} has_acc={has_acc} ref_type={type(config.oauth.refresh_token).__name__} acc_type={type(config.oauth.access_token).__name__}")
    return {
        "youtube_api_key": (_secret_val(config.youtube_api_key) or "")[:4] + "••••" if _secret_val(config.youtube_api_key) else "",
        "oauth_client_id": config.oauth.client_id,
        "oauth_client_secret": "••••••••" if _secret_val(config.oauth.client_secret) else "",
        "oauth_access_token": config.oauth.access_token or "",
        "oauth_refresh_token": config.oauth.refresh_token or "",
        "youtube_connected": yt_connected,
        "default_privacy": config.default_privacy,
        "scan_interval": config.scan_interval,
        "max_concurrent": config.max_concurrent,
        "auto_sort": config.auto_sort,
        "notify_failures": config.notify_failures,
        "dark_mode": config.dark_mode,
        "log_level": config.log_level,
        "ai_provider": config.ai_provider,
        "ai_api_key": "••••••••" if _secret_val(config.ai_api_key) else "",
        "ai_mode": config.ai_mode,
        "ai_classification_prompt": config.ai_classification_prompt,
        "ai_custom_endpoint": config.ai_custom_endpoint,
        "ai_custom_model": config.ai_custom_model,
        "ai_auto_apply_mappings": config.ai_auto_apply_mappings,
    }


def parse_google_client_secret_json(raw: str) -> tuple[str, str]:
    """Extract (client_id, client_secret) from a Google OAuth client_secret.json.

    Handles both the ``web`` and ``installed`` client shapes Google emits.
    Returns ("", "") if extraction fails; callers should surface a clear error.
    """
    import json
    raw = (raw or "").strip()
    if not raw:
        return "", ""
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return "", ""
    # Installed/web clients nest creds under either key.
    creds = data.get("web") or data.get("installed") or {}
    client_id = (creds.get("client_id") or "").strip()
    client_secret = (creds.get("client_secret") or "").strip()
    return client_id, client_secret


@app.post("/api/settings", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def save_settings(body: SettingsIn):
    """Save settings."""
    config = config_manager.config

    # Auto-extract client_id/secret from an uploaded Google client_secret.json.
    if body.oauth_client_secret_json:
        cid, csec = parse_google_client_secret_json(body.oauth_client_secret_json)
        if not cid or not csec:
            return {"error": "Could not parse client_id/client_secret from the provided client_secret.json"}, 400
        # Prefer the JSON-derived values, but let explicit fields override them.
        if not body.oauth_client_id:
            body.oauth_client_id = cid
        if not body.oauth_client_secret:
            body.oauth_client_secret = csec

    for key, value in body.model_dump(exclude_none=True).items():
        if hasattr(config, key):
            setattr(config, key, value)
        elif key == "oauth_client_id":
            config.oauth.client_id = value
        elif key == "oauth_client_secret":
            config.oauth.client_secret = value
    
    await config_manager.save(config)
    
    # Update YouTube service if credentials changed
    global youtube_service
    youtube_service = YouTubeService(config)
    _sync_worker_youtube_service()

    return {
        "status": "saved",
        "youtube_api_key": (_secret_val(config.youtube_api_key) or "")[:4] + "••••" if _secret_val(config.youtube_api_key) else "",
        "oauth_client_id": config.oauth.client_id,
        "oauth_client_secret": "••••••••" if _secret_val(config.oauth.client_secret) else "",
    }


class AIClassifyIn(BaseModel):
    video_ids: list[str]
    playlist_names: list[dict] | None = None  # optional override
    metadata: list[dict] | None = None  # [{video_id, title, channel, description}]


# ── Pre-wiring allow-list gate (MoA / Gwen gap b) ──────────────────────
# The classify endpoint must NOT be callable until an AI provider is
# explicitly wired in Settings → AI Providers.  This dependency runs
# synchronously (no await) so it blocks the request before any YouTube
# API calls are made.  Returns HTTP 409 Conflict with a helpful message
# when no provider is pre-configured.
_ALLOW_LIST_GATE_ERROR = {
    "error": "AI classification unavailable — please configure an AI provider "
             "in Settings → AI Providers first.",
}


def _require_ai_provider() -> None:
    """FastAPI dependency: gate /api/ai/classify behind pre-wired provider."""
    cfg = config_manager.config
    active = _get_active_provider(cfg)
    if active is not None and _secret_val(active.api_key):
        return  # provider pre-wired and key present
    # Fallback: legacy scalar path (pre-migration).
    if cfg.ai_provider and _secret_val(cfg.ai_api_key):
        return
    raise HTTPException(status_code=409, detail=_ALLOW_LIST_GATE_ERROR["error"])


@app.post(
    "/api/ai/classify",
    dependencies=[
        Depends(get_current_user),
        Depends(verify_origin),
        Depends(_require_ai_provider),  # MoA: pre-wiring allow-list gate
    ],
)
async def ai_classify_videos(body: AIClassifyIn):
    """Classify videos using the configured AI provider.

    Accepts optional metadata to avoid extra YouTube API calls.
    If metadata is provided, it is used directly instead of fetching from YouTube.
    """
    config = config_manager.config

    # P1: resolve the active provider connection. Fall back to legacy scalars
    # for back-compat (e.g. if no providers list yet but legacy fields set).
    active = _get_active_provider(config)
    if active is not None:
        provider = active.type
        api_key = _secret_val(active.api_key)
        prompt = config.ai_classification_prompt
        custom_endpoint = active.base_url
        custom_model = active.selected_models[0] if active.selected_models else ""
        base_url = active.base_url
        selected_models = active.selected_models
    else:
        # Legacy single-provider path (pre-migration config).
        provider = config.ai_provider
        api_key = _secret_val(config.ai_api_key)
        prompt = config.ai_classification_prompt
        custom_endpoint = config.ai_custom_endpoint
        custom_model = config.ai_custom_model
        base_url = ""
        selected_models = None

    if not provider or not api_key:
        return {"error": "AI provider not configured"}
    
    # Get playlists for classification targets
    playlists = []
    if body.playlist_names:
        playlists = body.playlist_names
    else:
        from services.youtube_service import YouTubeService
        ys = YouTubeService(config)
        pl_data = await ys.list_playlists()
        playlists = [{"id": p["id"], "title": p["title"]} for p in pl_data.get("playlists", [])]
    
    if not playlists:
        return {"error": "No playlists available"}
    
    from services.ai_classifier import classify_video

    # Bounded concurrency: classify all videos at once instead of serially, but
    # cap in-flight calls with a semaphore so a large batch can't open hundreds of
    # simultaneous HTTP connections / hammer the LLM provider. Results stay in
    # input order with the exact per-video (matched_playlist, error) shape the
    # frontend expects.
    #
    # MoA fix: cap batch size to prevent Render proxy 504s.  A batch of N videos
    # with Semaphore(5) serialises into ceil(N/5) waves; each wave can take up to
    # 20 s (httpx timeout) × 3 retries ≈ 60 s, which exceeds Render's 30 s proxy
    # timeout.  We cap the total batch at 15 videos (3 waves × 5 concurrent) so
    # even a slow wave finishes well within the proxy budget.  Larger batches are
    # split into sub-waves that the caller can poll for.
    MAX_CLASSIFY_BATCH = 15
    if len(body.video_ids) > MAX_CLASSIFY_BATCH:
        return {
            "error": f"Batch too large ({len(body.video_ids)}); maximum is {MAX_CLASSIFY_BATCH}. "
                     "Split your request into smaller batches.",
        }

    sem = asyncio.Semaphore(5)

    async def _classify_one(vid, meta):
        async with sem:
            try:
                title = meta.get("title", "") if meta else ""
                channel = meta.get("channel", "") if meta else ""
                description = meta.get("description", "") if meta else ""
                matched_playlist, error = await classify_video(
                    title=title, channel=channel, description=description,
                    playlists=playlists, provider=provider, api_key=api_key,
                    prompt_template=prompt,
                    custom_endpoint=custom_endpoint, custom_model=custom_model,
                    base_url=base_url, selected_models=selected_models,
                )
                result = {
                    "video_id": vid,
                    "title": title,
                    "channel": channel,
                    "matched_playlist": matched_playlist,
                }
                if error:
                    result["error"] = error
                return result
            except Exception as e:
                return {"video_id": vid, "error": str(e)}

    results = await asyncio.gather(
        *(_classify_one(vid, (body.metadata[i] if body.metadata and i < len(body.metadata) else None))
          for i, vid in enumerate(body.video_ids))
    )

    return {"results": results}


class RecordMoveIn(BaseModel):
    video_id: str
    title: str = ""
    channel_id: str = ""
    channel_title: str = ""
    from_playlist_name: str = ""
    from_playlist_id: str = ""
    to_playlist_name: str = ""
    to_playlist_id: str = ""
    source: str = "manual"


@app.post("/api/ai/record-move", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_record_move(body: RecordMoveIn):
    """Record a video move for AI training memory."""
    from services.ai_classifier import record_move
    await record_move(
        video_id=body.video_id,
        title=body.title,
        channel_id=body.channel_id,
        channel_title=body.channel_title,
        from_playlist_name=body.from_playlist_name,
        from_playlist_id=body.from_playlist_id,
        to_playlist_name=body.to_playlist_name,
        to_playlist_id=body.to_playlist_id,
        source=body.source,
    )
    return {"status": "recorded"}


@app.get("/api/ai/suggestions", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_get_suggestions():
    """Get channel mapping suggestions from training memory."""
    from services.ai_classifier import get_channel_mapping_suggestions
    suggestions = await get_channel_mapping_suggestions()
    return {"suggestions": suggestions}


@app.get("/api/ai/memory", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_get_memory():
    """Get raw training memory entries."""
    from services.ai_classifier import _load_memory
    memory = await _load_memory()
    return {"moves": memory[-100:]}


# =============================================================================
# P1 — AI Management: multi-provider config + dynamic model discovery
# (DESIGN_SPEC §7 contract; Gwen §A.2 / §B). Every mutating route carries
# get_current_user + verify_origin. Keys are redacted on all read responses.
# =============================================================================

class ProviderConnectIn(BaseModel):
    """Body for POST /api/ai/providers (connect a new connection)."""
    name: str
    type: str                          # one of PROVIDER_TYPES
    api_key: str = ""
    base_url: str = ""                 # required for custom; ignored for builtins
    # optional pre-selection of models at connect time (skips manual entry)
    selected_models: list[str] = []


class ProviderUpdateIn(BaseModel):
    """Body for PUT /api/ai/providers/{provider_id} (update an existing connection)."""
    name: str
    type: str                          # one of PROVIDER_TYPES
    api_key: str = ""
    base_url: str = ""


class ProviderSelectModelsIn(BaseModel):
    """Body for PUT /api/ai/providers/{id}/models (select active + default)."""
    active: list[str] = []
    default: str = ""


def _get_active_provider(config: TubeManagerConfig) -> ProviderConnection | None:
    """Resolve the currently active ProviderConnection by ai_active_provider_id."""
    if not config.ai_providers:
        return None
    if config.ai_active_provider_id:
        for p in config.ai_providers:
            if p.id == config.ai_active_provider_id:
                return p
    # Fallback: first enabled provider.
    for p in config.ai_providers:
        if p.enabled:
            return p
    return None


async def _discover_models_for_type(conn: ProviderConnection, api_key: str) -> dict:
    """Run model discovery for a connection.

    Returns a dict with:
      - {"models": [{"id", "name"}], "manual_entry": False}  — live probe succeeded
      - {"models": [...catalog...], "manual_entry": True}    — curated catalog (anthropic/google)
      - {"error": <msg>, "manual_entry": True}               — probe failed
    """
    import httpx

    # ------------------------------------------------------------------ #
    # Curated catalogs for providers whose APIs don't expose /v1/models   #
    # ------------------------------------------------------------------ #
    ANTHROPIC_CATALOG = [
        {"id": "claude-opus-4-5",          "name": "Claude Opus 4.5"},
        {"id": "claude-sonnet-4-5",        "name": "Claude Sonnet 4.5"},
        {"id": "claude-haiku-3-5",         "name": "Claude Haiku 3.5"},
        {"id": "claude-opus-4-0",          "name": "Claude Opus 4"},
        {"id": "claude-sonnet-4-0",        "name": "Claude Sonnet 4"},
        {"id": "claude-haiku-3-0",         "name": "Claude Haiku 3"},
        {"id": "claude-3-5-sonnet-latest", "name": "Claude 3.5 Sonnet (latest)"},
        {"id": "claude-3-5-haiku-latest",  "name": "Claude 3.5 Haiku (latest)"},
        {"id": "claude-3-opus-20240229",   "name": "Claude 3 Opus"},
    ]

    GOOGLE_CATALOG = [
        {"id": "gemini-2.5-pro",           "name": "Gemini 2.5 Pro"},
        {"id": "gemini-2.5-flash",         "name": "Gemini 2.5 Flash"},
        {"id": "gemini-2.0-flash",         "name": "Gemini 2.0 Flash"},
        {"id": "gemini-2.0-flash-lite",    "name": "Gemini 2.0 Flash-Lite"},
        {"id": "gemini-1.5-pro",           "name": "Gemini 1.5 Pro"},
        {"id": "gemini-1.5-flash",         "name": "Gemini 1.5 Flash"},
        {"id": "gemini-1.5-flash-8b",      "name": "Gemini 1.5 Flash-8B"},
    ]

    if conn.type == "anthropic":
        return {"models": ANTHROPIC_CATALOG, "manual_entry": True}

    is_google = conn.type == "google" or "googleapis.com" in (conn.base_url or "")
    if is_google:
        return {"models": GOOGLE_CATALOG, "manual_entry": True}

    # ------------------------------------------------------------------ #
    # Live probe for OpenAI-compatible providers                          #
    # ------------------------------------------------------------------ #
    base = (conn.base_url or "").rstrip("/")
    if not base:
        return {"manual_entry": True, "error": "No base_url configured"}

    # Groq's OpenAI-compat surface is under /openai/v1, not /v1
    if conn.type == "groq":
        models_url = f"{base}/openai/v1/models"
    else:
        import re
        if re.search(r"/v\d+(\.\d+)?$", base):
            models_url = f"{base}/models"
        elif base.endswith("/chat/completions"):
            clean_base = base[:-17]
            models_url = f"{clean_base}/models"
        else:
            # Some base URLs already include /v1 (e.g. https://openrouter.ai/api/v1).
            # Strip a trailing /v1 before appending /v1/models to avoid double-v1.
            base_no_v1 = base[:-3] if base.endswith("/v1") else base
            models_url = f"{base_no_v1}/v1/models"

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    from core.http_client import get_http_client
    resp = None
    last_err = None
    for attempt in range(3):
        try:
            client = get_http_client()
            resp = await client.get(models_url, headers=headers)
            if resp.status_code == 200:
                break
            body_snippet = resp.text[:120].strip().replace("\n", " ")
            last_err = f"HTTP {resp.status_code}: {body_snippet}"
            if resp.status_code not in {429, 500, 502, 503, 504}:
                break
            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))
        except Exception as e:
            last_err = str(e)
            if attempt < 2:
                await asyncio.sleep(1.5 * (attempt + 1))

    if resp is None or resp.status_code != 200:
        return {"manual_entry": True, "error": f"Discovery probe failed: {last_err}"}

    try:
        payload = resp.json()
    except Exception:
        return {"manual_entry": True, "error": "Provider returned non-JSON body"}

    # Accept any response that has a "data" list — many OpenAI-compatible providers
    # (OpenRouter, Mistral, Perplexity, Together AI, Fireworks…) return {"data": [...]}
    # without the "object": "list" field that OpenAI itself adds.
    if not isinstance(payload, dict):
        return {"manual_entry": True, "error": "Provider returned non-JSON object"}
    data_items = payload.get("data") or payload.get("models") or []
    if not isinstance(data_items, list):
        return {"manual_entry": True, "error": "Response is not OpenAI-shaped (no data array)"}

    models = []
    try:
        for item in data_items:
            mid = item.get("id") or item.get("name") or ""
            if not mid:
                continue
            models.append({
                "id": mid,
                "name": item.get("name") or item.get("display_name") or mid,
                "owned_by": item.get("owned_by") or item.get("created_by"),
            })
    except Exception:
        return {"manual_entry": True, "error": "Malformed model list"}

    return {"models": models, "manual_entry": False}




@app.get("/api/ai/providers", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_list_providers():
    """List provider connections (keys redacted)."""
    config = config_manager.config
    providers = []
    for p in config.ai_providers:
        d = p.redacted()
        d["status"] = "active" if (p.id == config.ai_active_provider_id) else ("enabled" if p.enabled else "disabled")
        d["active_model_count"] = len(p.selected_models)
        d["discovered_model_count"] = len(p.discovered_models)
        d["is_active"] = (p.id == config.ai_active_provider_id)
        providers.append(d)
    return {"providers": providers}


@app.post("/api/ai/providers", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_connect_provider(body: ProviderConnectIn):
    """Connect (add) a new provider connection."""
    if body.type not in PROVIDER_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid provider type '{body.type}'")
    if body.type == "custom" and not body.base_url:
        raise HTTPException(status_code=400, detail="base_url is required for custom providers")

    config = config_manager.config

    # Derive base_url for builtins.
    if body.type == "custom":
        base_url = body.base_url.rstrip("/")
    else:
        base_url = PROVIDER_BUILTIN_BASE_URLS.get(body.type, body.base_url)

    conn = ProviderConnection(
        id=uuid.uuid4().hex,
        name=body.name,
        type=body.type,
        base_url=base_url,
        api_key=SecretStr(body.api_key) if body.api_key else SecretStr(""),
        enabled=True,
        selected_models=list(body.selected_models),
        is_builtin=(body.type in PROVIDER_BUILTIN_BASE_URLS),
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    config.ai_providers.append(conn)
    # First provider connected becomes the active one if none is set.
    if not config.ai_active_provider_id:
        config.ai_active_provider_id = conn.id

    await config_manager.save(config)
    return {"id": conn.id, "status": "connected"}


@app.put("/api/ai/providers/{provider_id}", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_update_provider(provider_id: str, body: ProviderUpdateIn):
    """Update an existing provider connection."""
    if body.type not in PROVIDER_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid provider type '{body.type}'")
    if body.type == "custom" and not body.base_url:
        raise HTTPException(status_code=400, detail="base_url is required for custom providers")

    config = config_manager.config
    conn = next((p for p in config.ai_providers if p.id == provider_id), None)
    if conn is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    # Derive base_url for builtins.
    if body.type == "custom":
        base_url = body.base_url.rstrip("/")
    else:
        base_url = PROVIDER_BUILTIN_BASE_URLS.get(body.type, body.base_url)

    conn.name = body.name
    conn.type = body.type
    conn.base_url = base_url
    conn.is_builtin = (body.type in PROVIDER_BUILTIN_BASE_URLS)

    # Only update API key if provided and not equal to redacted placeholder
    key_str = body.api_key.strip()
    if key_str and key_str != "**********" and key_str != "***REDACTED***":
        conn.api_key = SecretStr(key_str)

    await config_manager.save(config)
    return {"id": conn.id, "status": "updated"}


@app.delete("/api/ai/providers/{provider_id}", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_disconnect_provider(provider_id: str):
    """Disconnect (remove) a provider connection."""
    config = config_manager.config
    before = len(config.ai_providers)
    config.ai_providers = [p for p in config.ai_providers if p.id != provider_id]
    if len(config.ai_providers) == before:
        raise HTTPException(status_code=404, detail="Provider not found")
    # If we removed the active provider, clear/advance the active pointer.
    if config.ai_active_provider_id == provider_id:
        config.ai_active_provider_id = next((p.id for p in config.ai_providers if p.enabled), None)
    await config_manager.save(config)
    return {"ok": True}


@app.get("/api/ai/providers/{provider_id}/models", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_discover_provider_models(provider_id: str):
    """Discover available models for a provider connection.

    openai/groq/custom -> live GET {base}/v1/models probe (B.3/B.4).
    anthropic/google  -> probe skipped, returns manual_entry:true.
    The discovered list is cached onto the connection (discovered_models).
    """
    config = config_manager.config
    conn = next((p for p in config.ai_providers if p.id == provider_id), None)
    if conn is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    api_key = _secret_val(conn.api_key)
    result = await _discover_models_for_type(conn, api_key)

    if ("error" in result and not result.get("manual_entry")) or (result.get("manual_entry") and conn.discovered_models):
        # Probe failed (genuine error, or non-OpenAI 404/catalog fallback)
        # AND we have a previous discovery cache. Serve it so the Providers
        # page still lists known models instead of going blank when a key
        # is temporarily invalid/rotated or the host has no /v1/models.
        cached = [{"id": m, "name": m} for m in (conn.discovered_models or [])]
        if cached:
            log.warning("Discovery probe failed; serving cached %d models", len(cached))
            return {
                "provider_id": provider_id,
                "type": conn.type,
                "models": cached,
                "manual_entry": False,
                "error": None,
                "cached": True,
                "active": list(conn.selected_models),
                "default": conn.selected_models[0] if conn.selected_models else None,
            }
        if "error" in result:
            return {"provider_id": provider_id, "models": [], "manual_entry": True,
                    "error": result["error"]}
        return {"provider_id": provider_id, "models": [], "manual_entry": True}

    models = result.get("models", [])
    manual = result.get("manual_entry", False)
    error = result.get("error")

    # Cache discovered models — both live probes AND curated catalogs so that
    # the "X / Y models active" counter on the Providers page is populated.
    if models and not error:
        conn.discovered_models = [m["id"] for m in models if m.get("id")]
        conn.discovered_at = datetime.now(timezone.utc).isoformat()
        try:
            await config_manager.save(config)
        except Exception as e:
            log.warning(f"Failed to persist discovered models: {e}")

    return {
        "provider_id": provider_id,
        "type": conn.type,
        "models": models,
        "manual_entry": manual,
        "error": error,
        # Reflect the connection's saved selection so the UI can pre-check
        # active models and mark the default (Sheldon finding #8).
        "active": list(conn.selected_models),
        "default": conn.selected_models[0] if conn.selected_models else None,
    }


@app.put("/api/ai/providers/{provider_id}/models", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_select_provider_models(provider_id: str, body: ProviderSelectModelsIn):
    """Select active models for a provider and activate it.

    Sets selected_models on the connection and makes it the active provider
    (ai_active_provider_id). `default` (optional) is recorded in selected_models
    ordering / stored as the first element for classify precedence.
    """
    config = config_manager.config
    conn = next((p for p in config.ai_providers if p.id == provider_id), None)
    if conn is None:
        raise HTTPException(status_code=404, detail="Provider not found")

    # Validate requested model ids against discovered/catalog when available.
    valid = set(conn.discovered_models) if conn.discovered_models else set(body.active)
    selected = []
    for m in body.active:
        if valid and m not in valid:
            # Allow manual-entry models through even if not in discovered set.
            if conn.discovered_models:
                raise HTTPException(status_code=400, detail=f"Unknown model id: {m}")
        selected.append(m)
    if body.default and body.default not in selected:
        # Same validation as `active`: block arbitrary model ids unless manual
        # entry is in play (no discovered set yet).
        if conn.discovered_models and body.default not in conn.discovered_models:
            raise HTTPException(status_code=400, detail=f"Unknown model id: {body.default}")
        selected.insert(0, body.default)

    conn.selected_models = selected
    conn.enabled = True
    config.ai_active_provider_id = conn.id
    await config_manager.save(config)
    return {"ok": True, "active_provider_id": conn.id, "selected_models": selected}


@app.get("/api/ai/models", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_list_active_models():
    """All active (selected) models grouped by provider."""
    config = config_manager.config
    providers = []
    for p in config.ai_providers:
        if not p.enabled or not p.selected_models:
            continue
        providers.append({
            "id": p.id,
            "name": p.name,
            "type": p.type,
            "is_active": (p.id == config.ai_active_provider_id),
            "models": [
                {"id": m, "name": m, "active": True,
                 "default": (m == (p.selected_models[0] if p.selected_models else None))}
                for m in p.selected_models
            ],
        })
    return {"providers": providers}




# =============================================================================
# P2 — AI Management: Rules CRUD + AI Chat with tool-calling
# (DESIGN_SPEC §7 contract; Gwen §A.2 / §C. Every mutating route carries
# get_current_user + verify_origin. Destructive chat actions are held PENDING
# (ai_chat.store_pending_action) and execute only on /api/ai/chat/confirm.)
# Chat rate-limit (M8) enforced here at the endpoint layer.
# =============================================================================

class AIRuleIn(BaseModel):
    """Body for POST /api/ai/rules."""
    name: str
    description: str = ""
    target_playlist: str                 # playlist id (uniqueness key, Decision 2)
    playlist_name: str = ""
    model: str = ""
    enabled: bool = True
    is_global: bool = False
    priority: int = 0


class AIRuleUpdateIn(BaseModel):
    """Body for PUT /api/ai/rules/{id} (partial)."""
    name: Optional[str] = None
    description: Optional[str] = None
    target_playlist: Optional[str] = None
    playlist_name: Optional[str] = None
    model: Optional[str] = None
    enabled: Optional[bool] = None
    is_global: Optional[bool] = None
    priority: Optional[int] = None


class ChatIn(BaseModel):
    """Body for POST /api/ai/chat."""
    message: str
    conversation_id: Optional[str] = None
    provider_id: Optional[str] = None
    model: Optional[str] = None


class ChatConfirmIn(BaseModel):
    """Body for POST /api/ai/chat/confirm."""
    action_id: str


# ── M8: per-user chat rate-limit (simple in-memory token bucket) ──────────
_chat_limit = 20          # requests
_chat_window = 60.0       # seconds
_chat_buckets: dict[str, list[float]] = {}


def _chat_rate_ok(user_id: str) -> bool:
    """Return True if the user is under the chat rate limit (M8)."""
    now = __import__("time").monotonic()
    hits = _chat_buckets.setdefault(user_id, [])
    # Drop hits outside the window.
    _chat_buckets[user_id] = [t for t in hits if now - t < _chat_window]
    if len(_chat_buckets[user_id]) >= _chat_limit:
        return False
    _chat_buckets[user_id].append(now)
    return True


def _rules_list(config) -> list:
    """Redacted rule list (no secrets — rules carry none, but keep shape stable)."""
    return [r.model_dump() for r in config.ai_rules]


@app.get("/api/ai/rules", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_list_rules():
    """List AI classification rules."""
    return {"rules": _rules_list(config_manager.config)}


@app.post("/api/ai/rules", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_create_rule(body: AIRuleIn):
    """Create a rule. 409 if target_playlist already has a rule (Decision 2)."""
    config = config_manager.config
    if any(r.target_playlist == body.target_playlist for r in config.ai_rules):
        raise HTTPException(
            status_code=409,
            detail=f"Rule already exists for target_playlist '{body.target_playlist}'",
        )
    from models.config import AIRule
    rule = AIRule(
        name=body.name, description=body.description,
        target_playlist=body.target_playlist, playlist_name=body.playlist_name,
        model=body.model, enabled=body.enabled,
        is_global=body.is_global, priority=body.priority,
    )
    config.ai_rules.append(rule)
    await config_manager.save(config)
    return {"id": rule.id, "status": "created"}


@app.patch("/api/ai/rules/{rule_id}", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_patch_rule(rule_id: str, body: AIRuleUpdateIn):
    """PATCH alias for ai_update_rule (matches DESIGN_SPEC §7 + frontend convention)."""
    return await ai_update_rule(rule_id, body)


@app.put("/api/ai/rules/{rule_id}", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_update_rule(rule_id: str, body: AIRuleUpdateIn):
    """Update a rule. Re-checks 409 if target_playlist changes to an occupied one."""
    config = config_manager.config
    rule = next((r for r in config.ai_rules if r.id == rule_id), None)
    if rule is None:
        raise HTTPException(status_code=404, detail="Rule not found")
    data = body.model_dump(exclude_unset=True)
    if "target_playlist" in data and data["target_playlist"] != rule.target_playlist:
        if any(r.target_playlist == data["target_playlist"] and r.id != rule_id
               for r in config.ai_rules):
            raise HTTPException(
                status_code=409,
                detail=f"Rule already exists for target_playlist '{data['target_playlist']}'",
            )
    for k, v in data.items():
        setattr(rule, k, v)
    await config_manager.save(config)
    return {"id": rule.id, "status": "updated"}


class ExcludedPlaylistsIn(BaseModel):
    excluded_playlists: list[str]


class ExcludedPlaylistToggleIn(BaseModel):
    playlist_id: str


@app.delete("/api/ai/rules/{rule_id}", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_delete_rule(rule_id: str):
    """Delete a rule."""
    config = config_manager.config
    before = len(config.ai_rules)
    config.ai_rules = [r for r in config.ai_rules if r.id != rule_id]
    if len(config.ai_rules) == before:
        raise HTTPException(status_code=404, detail="Rule not found")
    await config_manager.save(config)
    return {"ok": True}


@app.get("/api/playlists/excluded", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def get_excluded_playlists():
    """Get list of excluded playlist IDs."""
    config = config_manager.config
    return {"excluded_playlists": getattr(config, "excluded_playlists", []) or []}


@app.put("/api/playlists/excluded", dependencies=[Depends(get_current_user), Depends(verify_origin)])
@app.post("/api/playlists/excluded", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def update_excluded_playlists(body: ExcludedPlaylistsIn):
    """Update list of excluded playlist IDs."""
    config = config_manager.config
    config.excluded_playlists = list(dict.fromkeys(body.excluded_playlists))
    await config_manager.save(config)
    return {"ok": True, "excluded_playlists": config.excluded_playlists}


@app.post("/api/playlists/excluded/toggle", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def toggle_excluded_playlist(body: ExcludedPlaylistToggleIn):
    """Toggle exclusion status for a playlist ID."""
    config = config_manager.config
    current = list(getattr(config, "excluded_playlists", []) or [])
    pid = body.playlist_id
    if pid in current:
        current.remove(pid)
        status = "included"
    else:
        current.append(pid)
        status = "excluded"
    config.excluded_playlists = current
    await config_manager.save(config)
    return {"ok": True, "status": status, "excluded_playlists": config.excluded_playlists}


@app.post("/api/ai/chat", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_chat(body: ChatIn, request: Request):
    """Conversational management with constrained tool-calling (ai_chat.run_chat).

    Destructive tools (move/delete/remove-duplicates) are held pending and
    returned as previews; they execute only on /api/ai/chat/confirm.
    """
    from services import ai_chat as chat_mod
    user = getattr(request.state, "user", None)
    user_id = user.get("sub") if isinstance(user, dict) else "anon"
    if not _chat_rate_ok(user_id):
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(int(_chat_window))},
            content={"error": "Chat rate limit exceeded. Retry later."},
        )
    config = config_manager.config
    key = chat_mod.conversation_key(user_id, body.conversation_id)
    history = chat_mod.get_conversation(key)
    result = chat_mod.run_chat(
        message=body.message, config=config,
        youtube_service=youtube_service, history=history,
        provider_id=body.provider_id, model=body.model,
    )
    # Persist the turn (with any pending actions) for /history.
    chat_mod.append_turn(key, "user", body.message,
                          pending=result.get("pending_actions"))
    chat_mod.append_turn(key, "assistant", result.get("reply", ""),
                          pending=result.get("pending_actions"))
    return result


@app.post("/api/ai/chat/confirm", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_chat_confirm(body: ChatConfirmIn):
    """Execute a retained pending destructive action (P1-9 / M4).

    Reads the in-memory pending record, dispatches the REAL bulk op
    (api.bulk_operations_impl), and consumes the record (one-shot).
    """
    from services import ai_chat as chat_mod
    pending = chat_mod.consume_pending_action(body.action_id)
    if pending is None:
        raise HTTPException(status_code=404, detail="Pending action not found or already executed")
    action = pending.get("action")
    params = pending.get("params", {})
    try:
        if action == "move_video":
            from api.bulk_operations_impl import BulkOperationsService
            svc = BulkOperationsService(config_manager.config, config_manager)
            await svc.move_video(
                params["video_id"],
                target_playlist_id=params["to_playlist"],
                source_playlist_id=params["from_playlist"],
            )
        elif action == "delete_video":
            from api.bulk_operations_impl import BulkOperationsService
            svc = BulkOperationsService(config_manager.config, config_manager)
            await svc.delete_video(params["video_id"], params["playlist_id"])
        elif action == "remove_duplicates":
            from api.bulk_operations_impl import BulkOperationsService
            svc = BulkOperationsService(config_manager.config, config_manager)
            del_ids = pending.get("params", {}).get("duplicate_video_ids", [])
            pid = pending.get("params", {}).get("playlist_id", "")
            deleted = 0
            for vid in del_ids:
                ok = await svc.delete_video(vid, pid)
                if ok:
                    deleted += 1
            return {"ok": True, "action": action, "deleted": deleted,
                    "action_id": body.action_id}
        else:
            raise HTTPException(status_code=400, detail=f"Unknown pending action '{action}'")
    except HTTPException:
        raise
    except Exception as e:
        # Redact secrets in surfaced errors (M3).
        return JSONResponse(status_code=200, content={
            "ok": False, "error": chat_mod._redact(str(e)), "action_id": body.action_id})
    return {"ok": True, "action": action, "action_id": body.action_id}


@app.get("/api/ai/chat/history", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_chat_history(conversation_id: Optional[str] = None, request: Request = None):
    """Return prior chat turns for a conversation."""
    from services import ai_chat as chat_mod
    user = getattr(request.state, "user", None) if request else None
    user_id = user.get("sub") if isinstance(user, dict) else "anon"
    key = chat_mod.conversation_key(user_id, conversation_id)
    return {"conversation_id": conversation_id, "turns": chat_mod.get_conversation(key)}


# =============================================================================
# P3 — AI Job Scheduling (scheduled_jobs.json, NOT config.json)
#
# Endpoints (all mutating routes carry Depends(get_current_user) +
# Depends(verify_origin), matching P1/P2 — clause P3-5):
#   GET    /api/ai/jobs            list jobs
#   POST   /api/ai/jobs            create job (privilege gate P1-2 on destructive)
#   POST   /api/ai/jobs/parse      NL -> {cron, task} via active provider
#   POST   /api/ai/jobs/{id}/run   run now (Flow C confirm for destructive)
#   POST   /api/ai/jobs/{id}/cancel hard-cancel an in-flight run (no future effect)
#   PATCH  /api/ai/jobs/{id}       enable/pause
#   DELETE /api/ai/jobs/{id}       delete
# =============================================================================

from models.scheduled_job import (
    ScheduledJob,
    ScheduledJobTask,
    ALLOWED_JOB_ACTIONS,
    DESTRUCTIVE_JOB_ACTIONS,
)
from services import cron_util
from services import job_store
from services import job_parse


class JobIn(BaseModel):
    """Body for POST /api/ai/jobs (create)."""
    name: str
    cron: str
    task: dict                       # {"type": <action>, "payload": {...}}
    enabled: bool = True
    # P1-2: MUST be True to schedule a destructive task. Never defaults open.
    confirm_destructive: bool = False


class JobPatchIn(BaseModel):
    """Body for PATCH /api/ai/jobs/{id} (enable/pause)."""
    enabled: Optional[bool] = None


def _validate_task(task: dict) -> ScheduledJobTask:
    """Strict validation (M4): enumerated type + additionalProperties:false."""
    if not isinstance(task, dict):
        raise ValueError("task must be an object")
    ttype = task.get("type")
    if ttype not in ALLOWED_JOB_ACTIONS:
        raise ValueError(f"unknown task type '{ttype}'")
    if "payload" not in task:
        raise ValueError("task.payload is required")
    payload = task.get("payload")
    if not isinstance(payload, dict):
        raise ValueError("task.payload must be an object")
    # additionalProperties:false — reject any key other than type/payload.
    extra = set(task.keys()) - {"type", "payload"}
    if extra:
        raise ValueError(f"task has unknown fields: {sorted(extra)}")
    return ScheduledJobTask(type=ttype, payload=payload)


def _job_summary(job: ScheduledJob) -> dict:
    """Stable client shape (no secrets)."""
    return job.model_dump()


@app.get("/api/ai/jobs", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_list_jobs():
    """List scheduled jobs (no secrets in the shape)."""
    jobs = job_store.load_jobs()
    return {"jobs": [_job_summary(j) for j in jobs]}


@app.post("/api/ai/jobs", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_create_job(body: JobIn):
    """Create a scheduled job.

    Validation (M4): cron must parse; task.type must be in ALLOWED_JOB_ACTIONS;
    task must be {type, payload} only. Destructive tasks (P1-2) require
    confirm_destructive=True — otherwise 400. On success the job is persisted
    and next_run recomputed (the scheduler reads it on its next tick).
    """
    cron = body.cron.strip()
    if not cron_util.cron_valid(cron):
        raise HTTPException(status_code=400, detail=f"invalid cron expression: {cron!r}")

    try:
        task = _validate_task(body.task)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Privilege gate P1-2: destructive payloads need explicit creation-time
    # confirmation. We never allow a destructive job to be scheduled silently.
    if task.type in DESTRUCTIVE_JOB_ACTIONS and not body.confirm_destructive:
        raise HTTPException(
            status_code=400,
            detail=(
                "Refusing to schedule destructive task "
                f"'{task.type}' without confirm_destructive=true. "
                "Destructive jobs execute automatically once created; this "
                "confirmation is the only consent point."
            ),
        )

    job = ScheduledJob(
        name=body.name,
        cron=cron,
        task=task,
        enabled=body.enabled,
    )
    nxt = cron_util.next_run(cron)
    job.next_run = nxt.isoformat() if nxt else None
    job_store.add_job(job)
    return JSONResponse(status_code=201,
                        content={"id": job.id, "next_run": job.next_run, "status": "created"})


@app.post("/api/ai/jobs/parse", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_parse_job(body: dict):
    """Parse natural-language into {cron, task} via the active AI provider.

    Returns a validated structured object, or 400/502 if the model returns
    something unparseable or no provider is configured (M4 — never forward raw
    model text into a schedule).
    """
    text = (body or {}).get("text", "")
    if not text or not text.strip():
        raise HTTPException(status_code=400, detail="missing 'text'")
    try:
        parsed = job_parse.parse_schedule_nl(text, config_manager.config)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=f"could not parse schedule: {str(e)[:300]}")
    except RuntimeError as e:
        raise HTTPException(status_code=502, detail=str(e))
    return {"cron": parsed["cron"], "name": parsed["name"],
            "task": parsed["task"], "explain": parsed["explain"]}


@app.post("/api/ai/jobs/{job_id}/run", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_run_job(job_id: str):
    """Run a job immediately (Flow D / Run now).

    Non-destructive: dispatched synchronously through the shared handler (like
    the scheduler). Destructive: held PENDING via the existing ai_chat pending
    store (P1-9 / Flow C) and returned as a preview needing explicit confirm
    through POST /api/ai/chat/confirm — i.e. we reuse the existing confirm
    wiring rather than duplicating the bulk-ops service.
    """
    from services import ai_chat as chat_mod

    job = job_store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")

    action = job.task.type
    if action not in DESTRUCTIVE_JOB_ACTIONS:
        # Non-destructive: run like a scheduled fire (tracked + persisted).
        if background_worker is not None:
            try:
                await background_worker._execute_job(job)
            except Exception as e:
                return JSONResponse(status_code=200, content={
                    "job_run_id": job.id, "ok": False,
                    "error": chat_mod._redact(str(e))})
            return {"job_run_id": job.id, "ok": True, "last_status": job.last_status}
        raise HTTPException(status_code=503, detail="scheduler worker unavailable")

    # Destructive: build preview + hold pending (Flow C). Execution only via
    # POST /api/ai/chat/confirm (reuses BulkOperationsService wiring).
    params = dict(job.task.payload or {})
    if action == "remove_duplicates":
        # Capture dupe ids NOW (read-only scan) so /confirm can delete without
        # a second call.
        try:
            from services.ai_chat import _tool_find_duplicates
            dup = _tool_find_duplicates(
                getattr(background_worker, "youtube_service", None),
                params.get("playlist_id", ""))
            ids = []
            for g in dup.get("duplicate_groups", []):
                ids.extend(g.get("video_ids", []))
            params["duplicate_video_ids"] = ids
        except Exception:
            params.setdefault("duplicate_video_ids", [])
    pending = {
        "action": action,
        "preview": {"action": action, **params},
        "display": f"{action} (scheduled job {job.name})",
        "params": params,
    }
    action_id = chat_mod.store_pending_action(pending)
    return {
        "job_run_id": job.id,
        "needs_confirm": True,
        "pending_action_id": action_id,
        "preview": pending["preview"],
        "action": action,
    }


@app.patch("/api/ai/jobs/{job_id}", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_patch_job(job_id: str, body: JobPatchIn):
    """Enable / pause a job."""
    job = job_store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    if body.enabled is not None:
        job.enabled = body.enabled
        nxt = cron_util.next_run(job.cron) if job.enabled else None
        job.next_run = nxt.isoformat() if nxt else None
    job_store.update_job(job)
    return {"ok": True, "enabled": job.enabled, "id": job.id}


@app.post("/api/ai/jobs/{job_id}/cancel", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_cancel_job(job_id: str):
    """Hard-cancel an in-flight run of this job (Dave's "hard cancel").

    Stops a scheduled/Run-now job that is CURRENTLY executing. Does not affect
    future ticks (use DELETE to remove, or PATCH {enabled:false} to pause).
    Returns {"ok": true, "cancelled": <bool>} — cancelled is False if nothing
    was running.
    """
    job = job_store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job not found")
    if background_worker is None:
        raise HTTPException(status_code=503, detail="scheduler worker unavailable")
    cancelled = background_worker.cancel_in_flight()
    return {"ok": True, "cancelled": cancelled, "id": job_id}


@app.delete("/api/ai/jobs/{job_id}", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def ai_delete_job(job_id: str):
    """Delete a job (removed from store; scheduler skips it next tick)."""
    removed = job_store.remove_job(job_id)
    if not removed:
        raise HTTPException(status_code=404, detail="job not found")
    return {"ok": True}


# Reset settings

# Reset settings
@app.post("/api/settings/reset", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def reset_settings():
    """Reset all settings to defaults."""
    config = TubeManagerConfig()
    await config_manager.save(config)
    
    global youtube_service
    youtube_service = YouTubeService(config)
    _sync_worker_youtube_service()

    return {"message": "Settings reset to defaults"}


# Action dispatch endpoint for dashboard buttons
@app.post("/api/action", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def dispatch_action(body: dict):
    """Dispatch a dashboard action (sync_playlists, sync_watch_later)."""
    action = body.get("action", "")
    payload = body.get("payload", None)

    if not action:
        return {"status": "error", "error": "No action specified"}

    actions = {
        "sync_playlists": "Full Playlist Sync",
        "scan_duplicates": "Scan Duplicates",
        "scan_misplaced": "Scan Misplaced",
    }

    name = actions.get(action, action)
    log.info(f"Action dispatched: {name}")

    # Process based on action type
    try:
        if not background_worker:
            return {"status": "error", "error": "Background worker not initialized"}

        known_actions = {
            "sync_playlists",
            "scan_duplicates",
            "scan_misplaced",
            "full_cluster_scan",
            "diagnose_failures",
            "apply_rules",
        }
        if action not in known_actions:
            return {"status": "error", "error": f"Unknown action: {action}"}

        # Enqueue onto the task queue. The single background consumer
        # (process_background_tasks) serializes actions and dispatches them,
        # so cancel_current_task() can drain pending work and hard-cancel the
        # in-flight task. Launching via asyncio.create_task here would bypass
        # the queue, making cancellation and queue stats ineffective.
        await task_queue.put({"action": action, "payload": payload or {}})
        # Broadcast an immediate status update so the dashboard Scan Details
        # panel reflects the queued task without waiting for a poll.
        if background_worker:
            await background_worker._broadcast_status()
    except Exception as e:
        log.error(f"Action {action} failed: {e}")
        return {"status": "error", "error": str(e)}

    return {"status": "started", "action": action}


@app.post("/api/action/cancel", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def cancel_action():
    """Cancel the currently running background task."""
    global background_worker
    if background_worker:
        background_worker.cancel_current_task()
    await manager.broadcast(fast_dumps({"type": "log", "message": "[AGENT] Action cancelled by user"}))
    return {"status": "cancelled"}


# Diagnostic endpoints
@app.get("/api/diagnostics/youtube", dependencies=[Depends(get_current_user), Depends(check_role([RoleEnum.ADMIN, RoleEnum.USER]))])
async def diagnostics_youtube() -> dict[str, Any]:
    """Check YouTube OAuth status and test API connectivity."""
    if not youtube_service:
        return {"status": "error", "message": "YouTube service not initialized"}
    
    config = config_manager.config
    result = {
        "status": "ok",
        "oauth_configured": bool(config.oauth.access_token and config.oauth.refresh_token),
        "client_id_configured": bool(config.oauth.client_id),
        "client_secret_configured": bool(config.oauth.client_secret),
        "token_expiry": config.oauth.token_expiry,
        "playlist_count": 0,
        "error": None,
    }
    
    client = youtube_service.get_client(require_oauth=True)
    if not client:
        result["status"] = "error"
        result["error"] = "OAuth client could not be built (missing/invalid credentials)"
        return result
    
    try:
        resp = client.list_mine_playlists(max_results=10)
        result["playlist_count"] = len(resp.get("items", []))
        result["googleapi_items"] = len(resp.get("items", []))
        if resp.get("items"):
            first = resp["items"][0]
            result["googleapi_first_item_id"] = first.get("id")
            result["googleapi_first_item_title"] = first.get("snippet", {}).get("title")
        result["raw_response_keys"] = list(resp.keys())
        
        # Also fetch channel info to verify which account is connected
        channel_resp = client.list_mine_channels()
        channel_items = channel_resp.get("items", [])
        if channel_items:
            snippet = channel_items[0].get("snippet", {})
            result["channel_title"] = snippet.get("title", "Unknown")
            result["channel_id"] = channel_items[0].get("id", "")

        # Raw HTTP check bypassing googleapiclient to confirm API response.
        # Prefer the client's live access token: config.oauth.access_token can
        # lag until a refresh has been persisted (see the refresh hook above).
        raw_access_token = getattr(client, "oauth_access_token", None) or config.oauth.access_token
        result["token_expiry"] = getattr(client, "token_expiry", None) or config.oauth.token_expiry
        from core.http_client import get_http_client
        http_client = get_http_client()
        raw_playlists = await http_client.get(
            "https://www.googleapis.com/youtube/v3/playlists",
            headers={"Authorization": f"Bearer {raw_access_token}"},
            params={"part": "snippet,contentDetails", "mine": "true", "maxResults": 10},
        )
        result["raw_api_status"] = raw_playlists.status_code
        try:
            raw_resp = raw_playlists.json()
            # Redact any token/secret fields from the response
            raw_resp = _redact_secrets(raw_resp)
            result["raw_api_response"] = raw_resp
        except Exception:
            result["raw_api_body"] = raw_playlists.text[:500]
    except Exception as e:
        result["status"] = "error"
        result["error"] = f"{type(e).__name__}: {str(e)}"
    
    return result


@app.get("/api/diagnostics/oauth-user", dependencies=[Depends(get_current_user)])
async def diagnostics_oauth_user() -> dict[str, Any]:
    """Return the Google account and YouTube channel linked to the stored OAuth token."""
    config = config_manager.config
    result: dict[str, Any] = {
        "oauth_configured": bool(config.oauth.access_token and config.oauth.refresh_token),
        "token_expiry": config.oauth.token_expiry,
    }
    if not config.oauth.access_token:
        result["error"] = "No OAuth access token stored"
        return result

    try:
        from core.http_client import get_http_client
        client = get_http_client()
        userinfo_resp = await client.get(
            "https://www.googleapis.com/oauth2/v2/userinfo",
            headers={"Authorization": f"Bearer {config.oauth.access_token}"},
        )
        result["userinfo_status"] = userinfo_resp.status_code
        if userinfo_resp.status_code == 200:
            userinfo = userinfo_resp.json()
            result["google_email"] = userinfo.get("email")
            result["google_name"] = userinfo.get("name")
            result["google_id"] = userinfo.get("id")
        else:
            # YouTube-only tokens don't have userinfo scope; this is normal.
                result["userinfo_note"] = "Token lacks OpenID/email scope (expected for YouTube-only OAuth)"

        yt_client = youtube_service.get_client(require_oauth=True) if youtube_service else None
        if yt_client:
            channel_resp = yt_client.list_mine_channels()
            channel_items = channel_resp.get("items", [])
            result["youtube_channel_count"] = len(channel_items)
            if channel_items:
                snippet = channel_items[0].get("snippet", {})
                result["youtube_channel_title"] = snippet.get("title")
                result["youtube_channel_id"] = channel_items[0].get("id")
        else:
            result["youtube_client_error"] = "Could not build YouTube OAuth client"
    except Exception as e:
        result["error"] = f"{type(e).__name__}: {str(e)}"
    return result

    











@app.get("/api/system/logs", dependencies=[Depends(get_current_user), Depends(check_role([RoleEnum.ADMIN, RoleEnum.USER]))])
async def get_system_logs():
    """Get recent system logs from the log file."""
    log_file = get_log_file_path()
    if not log_file.exists():
        return {
            "logs": [],
            "info": "No log file found. Logs are written to stdout by default.",
            "total": 0,
        }
    try:
        last_200 = await asyncio.to_thread(read_log_tail, log_file, 200)
        return {
            "logs": last_200,
            "total": len(last_200),
            "returned": len(last_200),
            "scope": "recent_tail",
        }
    except Exception as e:
        return {
            "logs": [],
            "info": f"Failed to read logs: {str(e)}",
            "total": 0,
        }


@app.post("/api/system/logs/clear", dependencies=[Depends(get_current_user), Depends(verify_origin), Depends(check_role([RoleEnum.ADMIN, RoleEnum.USER]))])
async def clear_system_logs():
    """Clear system log file."""
    log_file = get_log_file_path()
    try:
        if log_file.exists():
            await asyncio.to_thread(log_file.write_text, "")
        return {"status": "success", "message": "System logs cleared"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to clear logs: {e}")


@app.get("/system/logs")
async def system_logs_page():
    """System logs viewer page.

    Served without server-side auth so it can render inside the Hub's
    cross-origin iframe, where the SameSite=Lax session cookie is not sent and
    a server-side 401 would surface as raw JSON. The log content stays gated:
    the page loads it from /api/system/logs with the bearer token the global
    auth layer keeps in localStorage, which redirects to /auth when absent.
    """
    return HTMLResponse(f"""<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>System Logs - motus.leap</title>
    <link rel="icon" type="image/png" href="/static/favicon.png?v=20260717e">
    <script src="/static/shared-shell.js?v=20260720b"></script>
    <link rel="stylesheet" href="/static/tailwind.css">
    <link href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.4.0/css/all.min.css" rel="stylesheet">
    <link rel="stylesheet" href="/static/ux-enhancements.css?v=20260720b">
    <link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
    <style>
        body {{ font-family: 'Inter', sans-serif; background-color: #121419; color: #e5e5e5; margin: 0; min-height: 100vh; }}
        .font-mono {{ font-family: 'JetBrains Mono', monospace; }}
        .bento-card {{ background-color: #1a1d24; border: 1px solid #2a2f3a; border-radius: 16px; box-shadow: 0 4px 20px -2px rgba(0, 0, 0, 0.4); }}
        .filter-btn.active {{ background-color: #2f8fc9 !important; color: #ffffff !important; border-color: #2f8fc9 !important; }}
        ::-webkit-scrollbar {{ width: 6px; height: 6px; }}
        ::-webkit-scrollbar-track {{ background: #14171f; }}
        ::-webkit-scrollbar-thumb {{ background: #2a2f3a; border-radius: 3px; }}
        ::-webkit-scrollbar-thumb:hover {{ background: #374151; }}
    </style>
    <script src="/static/auth-check.js?v=1781919149"></script>
    <script src="/static/global_scripts.js?v=1781919149"></script>
    <script src="/static/ux-enhancements.js?v=20260720b"></script>
</head>
<body class="bg-[#121419] text-gray-200 flex flex-col min-h-screen h-screen overflow-hidden">
    <div class="flex flex-1 min-h-0 overflow-hidden">
        <main class="flex-1 overflow-y-auto p-4 md:p-6 bg-[#0f1115] pb-24">
            <div class="max-w-7xl mx-auto space-y-4">
                <!-- Top Title Bar -->
                <div class="flex items-center justify-between bg-[#1a1d24] border border-[#2a2f3a] p-4 rounded-xl shadow-lg">
                    <div class="flex items-center gap-3">
                        <div class="w-9 h-9 rounded-lg bg-[#2f8fc9]/10 border border-[#2f8fc9]/20 flex items-center justify-center text-[#2f8fc9]">
                            <i class="fa-solid fa-file-lines text-base"></i>
                        </div>
                        <div>
                            <h1 class="text-base font-bold text-white tracking-wide flex items-center gap-2">
                                System Logs
                                <span class="text-[10px] px-2 py-0.5 rounded-full bg-[#2f8fc9]/20 text-[#2f8fc9] border border-[#2f8fc9]/30">Live Stream</span>
                            </h1>
                            <p class="text-[11px] text-gray-400">Diagnostic server output and background execution logs</p>
                        </div>
                    </div>
                    <a href="/settings" class="px-3.5 py-2 bg-[#20242c] hover:bg-[#2a2f3a] border border-[#2a2f3a] text-gray-300 hover:text-white rounded-lg text-xs font-medium transition-all flex items-center gap-2">
                        <i class="fa-solid fa-arrow-left text-[11px]"></i> Back to Settings
                    </a>
                </div>

                <!-- Controls & Log Viewer Card -->
                <div class="bento-card flex-1 flex flex-col overflow-hidden border border-[#2a2f3a]">
                    <!-- Toolbar -->
                    <div class="p-3 bg-[#14171f] border-b border-[#2a2f3a] flex flex-wrap items-center justify-between gap-3">
                        <div class="flex items-center gap-2 flex-wrap">
                            <button onclick="location.reload()" class="px-3 py-1.5 bg-[#20242c] hover:bg-[#2a2f3a] border border-[#2a2f3a] text-gray-300 hover:text-white text-xs rounded-lg font-medium transition-all flex items-center gap-1.5">
                                <i class="fa-solid fa-rotate-right text-[11px] text-[#2f8fc9]"></i> Refresh
                            </button>
                            <button onclick="copyLogs(this)" class="px-3 py-1.5 bg-[#20242c] hover:bg-[#2a2f3a] border border-[#2a2f3a] text-gray-300 hover:text-white text-xs rounded-lg font-medium transition-all flex items-center gap-1.5">
                                <i class="fa-solid fa-copy text-[11px] text-gray-400"></i> Copy Logs
                            </button>
                            <button onclick="clearLogs(this)" class="px-3 py-1.5 bg-[#20242c] hover:bg-red-500/20 border border-red-500/30 text-red-400 text-xs rounded-lg font-medium transition-all flex items-center gap-1.5">
                                <i class="fa-solid fa-trash-can text-[11px]"></i> Clear Logs
                            </button>
                            <div class="h-4 w-px bg-[#2a2f3a] mx-1"></div>
                            <button onclick="scrollToBottom()" class="px-2.5 py-1.5 bg-[#20242c] hover:bg-[#2a2f3a] border border-[#2a2f3a] text-gray-300 hover:text-white text-xs rounded-lg font-medium transition-all flex items-center gap-1">
                                <i class="fa-solid fa-arrow-down text-[10px]"></i> Bottom
                            </button>
                            <button onclick="scrollToTop()" class="px-2.5 py-1.5 bg-[#20242c] hover:bg-[#2a2f3a] border border-[#2a2f3a] text-gray-300 hover:text-white text-xs rounded-lg font-medium transition-all flex items-center gap-1">
                                <i class="fa-solid fa-arrow-up text-[10px]"></i> Top
                            </button>
                        </div>
                        <!-- Filters -->
                        <div class="flex items-center gap-1.5">
                            <span class="text-[11px] text-gray-400 font-medium mr-1">Filter:</span>
                            <button class="filter-btn active px-2.5 py-1 bg-[#20242c] border border-[#2a2f3a] text-gray-300 rounded-md text-[11px] font-medium transition-all" onclick="filterLogs('ALL', this)">ALL</button>
                            <button class="filter-btn px-2.5 py-1 bg-[#20242c] border border-[#2a2f3a] text-gray-300 rounded-md text-[11px] font-medium transition-all" onclick="filterLogs('DEBUG', this)">DEBUG</button>
                            <button class="filter-btn px-2.5 py-1 bg-[#20242c] border border-[#2a2f3a] text-gray-300 rounded-md text-[11px] font-medium transition-all" onclick="filterLogs('INFO', this)">INFO</button>
                            <button class="filter-btn px-2.5 py-1 bg-[#20242c] border border-[#2a2f3a] text-gray-300 rounded-md text-[11px] font-medium transition-all" onclick="filterLogs('WARNING', this)">WARNING</button>
                            <button class="filter-btn px-2.5 py-1 bg-[#20242c] border border-[#2a2f3a] text-gray-300 rounded-md text-[11px] font-medium transition-all" onclick="filterLogs('ERROR', this)">ERROR</button>
                        </div>
                    </div>
                    <!-- Log Output Terminal Area -->
                    <div class="p-4 flex-1 bg-[#0e1015] font-mono text-[11px] leading-relaxed overflow-y-auto max-h-[70vh] min-h-[400px] border-t border-[#2a2f3a]" id="log-container">
                        <div class="text-gray-500">Loading logs…</div>
                    </div>
                </div>
            </div>
        </main>
    </div>

    <script>
        window.scrollTo({{ top: document.body.scrollHeight, behavior: 'instant' }});

        function scrollToBottom() {{
            const el = document.getElementById('log-container');
            if (el) el.scrollTo({{ top: el.scrollHeight, behavior: 'smooth' }});
        }}

        function scrollToTop() {{
            const el = document.getElementById('log-container');
            if (el) el.scrollTo({{ top: 0, behavior: 'smooth' }});
        }}

        let activeFilter = 'ALL';

        function filterLogs(level, btn) {{
            activeFilter = level;
            document.querySelectorAll('.filter-btn').forEach(b => b.classList.remove('active'));
            if (btn) btn.classList.add('active');
            document.querySelectorAll('.log-line').forEach(line => {{
                if (level === 'ALL' || line.dataset.level === level) {{
                    line.style.display = '';
                }} else {{
                    line.style.display = 'none';
                }}
            }});
        }}

        async function fetchLogs() {{
            try {{
                const resp = await authFetch('/api/system/logs');
                if (!resp.ok) return;
                const data = await resp.json();
                if (!data.logs) return;
                const container = document.getElementById('log-container');
                if (!container) return;
                
                const isAtBottom = container.scrollHeight - container.scrollTop <= container.clientHeight + 50;
                let html = '';
                for (const line of data.logs) {{
                    const escaped = line.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
                    let level = "OTHER";
                    let style = "";
                    if (line.includes("ERROR") || line.includes("CRITICAL")) {{
                        level = "ERROR";
                        style = 'style="color:#ff6b6b"';
                    }} else if (line.includes("WARNING")) {{
                        level = "WARNING";
                        style = 'style="color:#ffa94d"';
                    }} else if (line.includes("INFO")) {{
                        level = "INFO";
                        style = 'style="color:#69db7c"';
                    }} else if (line.includes("DEBUG")) {{
                        level = "DEBUG";
                        style = 'style="color:#74c0fc"';
                    }}
                    const disp = (activeFilter === 'ALL' || level === activeFilter) ? '' : 'display:none;';
                    html += `<div class="log-line" data-level="${{level}}" ${{style}} style="${{disp}}">${{escaped}}</div>`;
                }}
                container.innerHTML = html || '<div class="text-gray-500">No logs.</div>';
                if (isAtBottom) scrollToBottom();
            }} catch(e) {{}}
        }}

        setInterval(fetchLogs, 3000);

        async function clearLogs(btn) {{
            if (!confirm('Clear all system logs?')) return;
            try {{
                const resp = await authFetch('/api/system/logs/clear', {{ method: 'POST' }});
                if (resp.ok) {{
                    document.getElementById('log-container').innerHTML = '<div class="text-gray-500">Logs cleared.</div>';
                }} else {{
                    alert('Failed to clear logs');
                }}
            }} catch (e) {{
                alert('Failed to clear logs: ' + e.message);
            }}
        }}

        function copyLogs(btn) {{
            const container = document.getElementById('log-container');
            const text = container.innerText || container.textContent;
            navigator.clipboard.writeText(text).then(() => {{
                const orig = btn.innerHTML;
                btn.innerHTML = '<i class="fa-solid fa-check text-green-400"></i> Copied!';
                setTimeout(() => btn.innerHTML = orig, 2000);
            }}).catch(err => {{
                console.error('Copy failed:', err);
                const textArea = document.createElement('textarea');
                textArea.value = text;
                document.body.appendChild(textArea);
                textArea.select();
                try {{
                    document.execCommand('copy');
                    const orig = btn.innerHTML;
                    btn.innerHTML = '<i class="fa-solid fa-check text-green-400"></i> Copied!';
                    setTimeout(() => btn.innerHTML = orig, 2000);
                }} catch (e) {{
                    alert('Failed to copy logs');
                }}
                document.body.removeChild(textArea);
            }});
        }}
    </script>
</body>
</html>""")


async def _storage_info() -> dict:
    data_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data"))
    cache_size_bytes = 0
    try:
        cache_size_bytes = _dir_size(data_dir)
    except Exception:
        cache_size_bytes = 0
    thumb_count = 0
    thumb_dir = data_dir / "thumbnails"
    try:
        thumb_count = sum(1 for _ in thumb_dir.rglob("*") if _.is_file()) if thumb_dir.exists() else 0
    except Exception:
        thumb_count = 0
    db_size_bytes = 0
    try:
        db_size_bytes = sum(
            f.stat().st_size
            for f in data_dir.iterdir()
            if f.is_file() and f.suffix in {".db", ".sqlite", ".sqlite3", ".json", ".log"}
        )
    except Exception:
        db_size_bytes = 0
    return {
        "cache_size_bytes": cache_size_bytes,
        "cache_size_human": _human_bytes(cache_size_bytes),
        "thumb_count": thumb_count,
        "thumb_dir": str(thumb_dir),
        "db_size_bytes": db_size_bytes,
        "db_size_human": _human_bytes(db_size_bytes),
    }


def _dir_size(path: Path) -> int:
    total = 0
    for entry in os.scandir(path):
        try:
            if entry.is_file(follow_symlinks=True):
                total += entry.stat().st_size
            elif entry.is_dir(follow_symlinks=True):
                total += _dir_size(Path(entry.path))
        except OSError:
            continue
    return total


def _human_bytes(n: int) -> str:
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


@app.get("/api/storage/info", dependencies=[Depends(get_current_user)])
async def storage_info():
    try:
        return await _storage_info()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Storage endpoints
@app.post("/api/storage/clear-thumbnails", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def clear_thumbnails():
    """Clear thumbnail cache."""
    import shutil
    try:
        thumb_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data")) / "thumbnails"
        if thumb_dir.exists():
            shutil.rmtree(thumb_dir)
        thumb_dir.mkdir(parents=True, exist_ok=True)
        return {"message": "Thumbnail cache cleared"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


async def _clear_cache() -> dict:
    """Shared cache-clear logic for cache and clear-all."""
    import shutil
    try:
        if youtube_service is not None:
            try:
                await youtube_service._cache.clear()
            except Exception:
                pass
        thumb_dir = Path(os.getenv("TUBE_MANAGER_DATA_DIR", "/app/data")) / "thumbnails"
        if thumb_dir.exists():
            shutil.rmtree(thumb_dir)
        thumb_dir.mkdir(parents=True, exist_ok=True)
        return {"message": "Cache cleared"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/storage/clear-cache", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def clear_cache_endpoint():
    """Clear app cache + thumbnail/processed cache."""
    return await _clear_cache()


@app.post("/api/storage/clear-all", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def clear_all_data():
    """Wipe app cache + thumbnails and reset stored data flags."""
    try:
        await _clear_cache()
        config = TubeManagerConfig()
        await config_manager.save(config)
        global youtube_service
        youtube_service = YouTubeService(config)
        _sync_worker_youtube_service()
        return {"message": "All data cleared"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# Webhook endpoints
@app.post("/api/webhook/test", dependencies=[Depends(get_current_user), Depends(verify_origin)])
async def test_webhook(body: dict):
    """Test webhook URL."""
    from core.http_client import get_http_client
    url = body.get("url")
    if not url:
        raise HTTPException(status_code=400, detail="URL required")
    
    try:
        client = get_http_client()
        resp = await client.post(url, json={"test": True, "source": "motus.leap"})
        return {"message": f"Webhook test sent. Status: {resp.status_code}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Webhook test failed: {str(e)}")


# WebSocket terminal
@app.websocket("/ws/terminal")
async def websocket_terminal(websocket: WebSocket):
    """WebSocket endpoint for terminal interaction."""
    # Validate token from query param before accepting connection
    if websocket.headers.get("origin"):
        try:
            await verify_origin(websocket)
        except HTTPException:
            await websocket.close(code=4003, reason="Untrusted origin")
            return
    token = websocket.query_params.get("token") or websocket.cookies.get("token")
    if not token:
        await websocket.close(code=4001, reason="Missing authentication token")
        return

    from api.auth import decode_access_token, is_token_revoked, get_users_db
    try:
        payload = decode_access_token(token)
        if is_token_revoked(token):
            await websocket.close(code=4001, reason="Token has been revoked")
            return
        username = payload.get("sub")
        if not username:
            await websocket.close(code=4001, reason="Invalid token")
            return
        users_db = await get_users_db()
        user = users_db.get(username)
        if not user:
            await websocket.close(code=4001, reason="User not found")
            return
    except Exception:
        await websocket.close(code=4001, reason="Authentication failed")
        return

    await manager.connect(websocket)
    ping_interval = 30
    max_ping_failures = 3
    ping_failures = 0
    last_pong = time.monotonic()

    try:
        await websocket.send_text(fast_dumps({"type": "log", "message": "[WS] Connected to agent terminal"}))

        # ping_loop only SENDS pings and checks staleness of last_pong.
        # It must never call receive_text() — the main loop below is the
        # single reader that owns the WebSocket. Concurrent reads on a
        # Starlette WebSocket are unsafe and silently steal each other's
        # messages.
        async def ping_loop():
            nonlocal ping_failures, last_pong
            while True:
                await asyncio.sleep(ping_interval)
                try:
                    await websocket.send_text(fast_dumps({"type": "ping"}))
                    # If we haven't seen a pong since the last ping, count a failure.
                    if time.monotonic() - last_pong > ping_interval + 5:
                        ping_failures += 1
                    if ping_failures >= max_ping_failures:
                        await manager.broadcast(fast_dumps({"type": "log", "message": "[WS] Connection lost - max ping failures reached"}))
                        break
                except Exception as e:
                    log.debug(f"WebSocket handler terminated: {e}")
                    break

        ping_task = asyncio.create_task(ping_loop())

        # Single reader — owns all incoming messages and dispatches them.
        while True:
            data = await websocket.receive_text()
            msg = json.loads(data)
            mtype = msg.get("type")
            if mtype == "ping":
                await websocket.send_text(fast_dumps({"type": "pong"}))
            elif mtype == "pong":
                ping_failures = 0
                last_pong = time.monotonic()

    except WebSocketDisconnect:
        pass
    except Exception as e:
        log.error(f"Broad WebSocket error: {e}")
        # Send the error only to the affected connection, not broadcast to all clients.
        try:
            await websocket.send_text(fast_dumps({"type": "log", "message": "[WS ERROR] connection error"}))
        except Exception:
            pass
        # Log error but don't break - let the connection be handled normally
    finally:
        ping_task.cancel()
        manager.disconnect(websocket)


# Entry point
if __name__ == "__main__":
    import uvicorn
    setup_logging()
    uvicorn.run("app:app", host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")), reload=True)
