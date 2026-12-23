import logging
import os
import psutil
import shutil
import time
from pathlib import Path
from typing import Optional, List, Dict

from fastapi import FastAPI, Depends, HTTPException, status, Request, Response, UploadFile, File, Form, BackgroundTasks
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from sqlalchemy.orm import Session
from sqlalchemy import desc
from pydantic import BaseModel

from .database import (
    SessionLocal,
    Story,
    Chapter,
    Source,
    DownloadHistory,
    EbookProfile,
    NotificationSettings,
    SOURCE_MODE_ENABLED,
    SOURCE_MODE_MONITOR_ONLY,
    SOURCE_MODE_DISABLED,
    VALID_SOURCE_MODES,
)
from .story_manager import StoryManager, get_story_polling_policy
from .library_manager import LibraryManager
from .import_manager import ImportManager
from .rate_limiter import rate_limiter, RateLimitError, resolve_source_key
import uuid
import secrets
import base64
from .ebook_builder import EbookBuilder
from .job_manager import JobManager
from .notifications import NotificationManager
from .config import config_manager
from .logger import setup_logging
from .auth import is_local_ip, verify_api_key, verify_password, get_password_hash

# Configure logging
setup_logging(log_level=config_manager.get('log_level'), log_file='logs/scrollarr.log')
logger = logging.getLogger(__name__)

def get_app_version() -> str:
    """Reads the application version from version.txt, falling back to version.json or a default."""
    try:
        txt_path = Path(__file__).parent / "version.txt"
        if txt_path.exists():
            return txt_path.read_text().strip()
        
        json_path = Path(__file__).parent / "version.json"
        if json_path.exists():
            import json
            data = json.loads(json_path.read_text())
            return f"{data.get('major', 0)}.{data.get('minor', 5)}.{data.get('patch', 1)}"
    except Exception as e:
         pass
    return "0.5.1"

START_TIME = time.time()

app = FastAPI(title="Scrollarr")


def _cors_headers_for_clip(request: Request) -> Dict[str, str]:
    origin = request.headers.get("origin") or "*"
    headers = {
        "Access-Control-Allow-Origin": origin,
        "Access-Control-Allow-Methods": "POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Api-Key",
        "Access-Control-Max-Age": "600",
        "Vary": "Origin",
    }
    if request.headers.get("access-control-request-private-network") == "true":
        headers["Access-Control-Allow-Private-Network"] = "true"
    return headers


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path

    # Allow CORS preflight requests for the browser clipper endpoint
    if path == "/api/clip" and request.method == "OPTIONS":
        return Response(status_code=204, headers=_cors_headers_for_clip(request))

    # Static files whitelist
    if path.startswith("/static") or path == "/favicon.ico":
        return await call_next(request)

    # Login/Setup routes whitelist
    whitelist = ["/login", "/api/login", "/setup", "/api/setup"]
    if path in whitelist:
        return await call_next(request)

    # Check setup_complete
    setup_complete = config_manager.get("setup_complete", False)
    auth_method = config_manager.get("auth_method", "None")

    if not setup_complete:
        # Allow access if NotDecided, so users can see the popup
        if auth_method != "NotDecided":
            if path.startswith("/api"):
                 return JSONResponse(status_code=401, content={"detail": "Setup required"})
            return RedirectResponse(url="/setup", status_code=302)

    # Auth Checks
    # auth_method already fetched above

    # 1. API Key (Header or Query)
    api_key = request.headers.get("X-Api-Key") or request.query_params.get("apikey")
    expected_key = config_manager.get("api_key")

    if api_key and verify_api_key(api_key, expected_key):
        return await call_next(request)

    # 2. Local Bypass
    if config_manager.get("local_auth_disabled", False):
         if request.client:
             client_ip = request.client.host
             if is_local_ip(client_ip):
                 return await call_next(request)

    # 3. Session Auth (for Web UI)
    if "user" in request.session:
         return await call_next(request)

    # 4. Auth Method "None" or "NotDecided"
    if auth_method == "None" or auth_method == "NotDecided":
        return await call_next(request)

    # 5. Basic Auth
    if auth_method == "Basic":
        auth_header = request.headers.get("Authorization")
        if auth_header:
             scheme, _, param = auth_header.partition(" ")
             if scheme.lower() == 'basic':
                 try:
                     decoded = base64.b64decode(param).decode("utf-8")
                     username, _, password = decoded.partition(":")
                     expected_username = config_manager.get("auth_username")
                     hashed_password = config_manager.get("auth_password")

                     # Safe compare username, verify password hash
                     if username and expected_username and secrets.compare_digest(username, expected_username) and verify_password(password, hashed_password):
                         return await call_next(request)
                 except Exception:
                     pass

        # Challenge
        return Response(status_code=401, headers={"WWW-Authenticate": "Basic realm=\"Scrollarr\""})

    # Authentication Failed (Forms Fallback)
    if path == "/api/clip":
        return JSONResponse(status_code=401, content={"detail": "Unauthorized"}, headers=_cors_headers_for_clip(request))
    if path.startswith("/api"):
        return JSONResponse(status_code=401, content={"detail": "Unauthorized"})
    else:
        return RedirectResponse(url="/login", status_code=302)

# Startup status tracking
startup_finished = os.getenv("DEFER_DB_INIT") != "true"
startup_status = "Ready" if startup_finished else "Initializing..."
startup_error = None

@app.middleware("http")
async def startup_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/static") or path == "/favicon.ico" or path == "/api/startup-status" or path == "/startup":
        return await call_next(request)

    if not startup_finished:
        if path.startswith("/api"):
            return JSONResponse(
                status_code=503,
                content={"detail": f"Scrollarr is starting up: {startup_status}", "error": startup_error}
            )
        return RedirectResponse(url="/startup", status_code=302)

    return await call_next(request)

@app.get("/api/startup-status")
async def get_startup_status():
    return {
        "finished": startup_finished,
        "status": startup_status,
        "error": startup_error
    }

@app.get("/startup", response_class=HTMLResponse)
async def startup_page(request: Request):
    return templates.TemplateResponse(
        request=request,
        name="startup.html",
        context={"request": request, "status": startup_status, "error": startup_error}
    )

# Auth Routes

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return templates.TemplateResponse(request=request, name="login.html", context={"request": request})

@app.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    auth_method = config_manager.get("auth_method")

    if auth_method == "None":
        return RedirectResponse(url="/", status_code=302)

    expected_username = config_manager.get("auth_username")
    hashed_password = config_manager.get("auth_password")

    if not expected_username or not hashed_password:
        return templates.TemplateResponse(request=request, name="login.html", context={"request": request, "error": "Authentication not configured correctly."})

    if secrets.compare_digest(username, expected_username) and verify_password(password, hashed_password):
        request.session["user"] = username
        return RedirectResponse(url="/", status_code=302)

    return templates.TemplateResponse(request=request, name="login.html", context={"request": request, "error": "Invalid credentials"})

@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse(url="/login", status_code=302)

@app.get("/setup", response_class=HTMLResponse)
async def setup_page(request: Request):
    # If setup already complete and auth decided, redirect to home (auth middleware will handle login check if needed)
    if config_manager.get("setup_complete") and config_manager.get("auth_method") != "NotDecided":
        return RedirectResponse(url="/", status_code=302)
    return templates.TemplateResponse(request=request, name="setup.html", context={"request": request})

@app.post("/setup")
async def setup(
    request: Request,
    auth_method: str = Form(...),
    username: Optional[str] = Form(None),
    password: Optional[str] = Form(None)
):
    if config_manager.get("setup_complete") and config_manager.get("auth_method") != "NotDecided":
        return RedirectResponse(url="/", status_code=302)

    updates = {
        "auth_method": auth_method,
        "setup_complete": True
    }

    if auth_method in ["Basic", "Forms"]:
        if not username or not password:
             return templates.TemplateResponse(request=request, name="setup.html", context={"request": request, "error": "Username and Password required for this method."})
        updates["auth_username"] = username
        # Debug logging
        logger.info(f"Hashing password: {password!r} (type: {type(password)})")
        updates["auth_password"] = get_password_hash(password)
    else:
        # Clear credentials if None selected
        updates["auth_username"] = ""
        updates["auth_password"] = ""

    config_manager.update(updates)

    # If using Forms, log the user in immediately
    if auth_method == "Forms" and username:
        request.session["user"] = username

    return RedirectResponse(url="/", status_code=302)

# Add Session Middleware (Must be added AFTER auth_middleware to run BEFORE it in request flow)
app.add_middleware(
    SessionMiddleware,
    secret_key=config_manager.get("session_secret"),
    session_cookie="scrollarr_session",
    max_age=86400 * 7 # 7 days
)

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.error(f"Global exception: {exc}", exc_info=True)
    return JSONResponse(
        status_code=500,
        content={"message": "Internal Server Error", "detail": str(exc)},
    )

# Mount Static Files
app.mount("/static", StaticFiles(directory="scrollarr/static"), name="static")

# Templates
templates = Jinja2Templates(directory="scrollarr/templates")

# Initialize StoryManager
try:
    story_manager = StoryManager()
except Exception as e:
    logger.error(f"Failed to initialize StoryManager: {e}")
    story_manager = None

# Initialize ImportManager
try:
    import_manager = ImportManager()
except Exception as e:
    logger.error(f"Failed to initialize ImportManager: {e}")
    import_manager = None

# Initialize BackupManager
try:
    from .backup_manager import BackupManager
    backup_manager = BackupManager()
except Exception as e:
    logger.error(f"Failed to initialize BackupManager: {e}")
    backup_manager = None

# Dependency for DB Session
def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

# Models for API
class UrlRequest(BaseModel):
    url: str
    profile_id: Optional[int] = None
    provider_key: Optional[str] = None

class MirrorRequest(BaseModel):
    alternative_source_url: Optional[str] = None

class SettingsRequest(BaseModel):
    download_path: str
    min_delay: float = 2.0
    max_delay: float = 5.0
    user_agent: str = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    update_interval_hours: int = 1
    completed_check_interval_hours: int = 168
    stale_after_days: int = 30
    stale_check_interval_hours: int = 48
    dormant_after_days: int = 180
    dormant_check_interval_hours: int = 168
    default_source_requests_per_minute: int = 30
    default_source_min_interval_seconds: float = 0.0
    default_max_polls_per_source_per_cycle: int = 0
    default_max_downloads_per_source_per_cycle: int = 0
    adaptive_rate_limiting_enabled: bool = True
    adaptive_min_rpm_floor: int = 2
    adaptive_max_interval_ceiling: float = 30.0
    adaptive_error_streak_threshold: int = 3
    queue_backlog_threshold: int = 50
    worker_sleep_min: float = 30.0
    worker_sleep_max: float = 60.0
    database_url: str = "sqlite:///library.db"
    log_level: str = "INFO"
    library_path: str = "library"
    compiled_filename_pattern: str = "{Title} - Vol {Volume}"
    story_folder_format: str = "{Title}"
    chapter_file_format: str = "{Index} - {Title}"
    volume_folder_format: str = "Volume {Volume}"
    single_chapter_name_format: str = "{Title} - {Index} - {Chapter}"
    chapter_group_name_format: str = "{Title} - {StartChapter} to {EndChapter}"
    volume_name_format: str = "{Title} - {Volume} - {VolName}"
    full_story_name_format: str = "{Title} - Full story to {EndChapter}"
    include_source_links: bool = True

    # Auth
    auth_method: str = "None"
    auth_username: Optional[str] = None
    auth_password: Optional[str] = None
    local_auth_disabled: bool = False
    discord_bot_token: Optional[str] = None
    update_webhook_url: Optional[str] = None

class ProfileCreate(BaseModel):
    name: str
    description: Optional[str] = None
    css: Optional[str] = None
    output_format: str = 'epub'
    pdf_page_size: str = 'A4'

class ProfileUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    css: Optional[str] = None
    output_format: Optional[str] = None
    pdf_page_size: Optional[str] = None

class SetProfileRequest(BaseModel):
    profile_id: int

class ProfileResponse(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    css: Optional[str] = None
    output_format: str
    pdf_page_size: Optional[str] = 'A4'

    class Config:
        from_attributes = True

class NotificationResponse(BaseModel):
    id: int
    name: str
    kind: str
    target: str
    events: str
    attach_file: bool
    enabled: bool

    class Config:
        from_attributes = True

class NotificationCreate(BaseModel):
    name: str
    kind: str
    target: str
    events: str = ''
    attach_file: bool = False
    enabled: bool = True

class NotificationUpdate(BaseModel):
    name: Optional[str] = None
    kind: Optional[str] = None
    target: Optional[str] = None
    events: Optional[str] = None
    attach_file: Optional[bool] = None
    enabled: Optional[bool] = None

class SmtpSettingsRequest(BaseModel):
    smtp_host: str
    smtp_port: int
    smtp_user: Optional[str] = None
    smtp_password: Optional[str] = None
    smtp_from_email: Optional[str] = None

class TestNotificationRequest(BaseModel):
    target: str
    kind: str

class CustomCompileRequest(BaseModel):
    chapter_ids: List[int]

# JobManager instance
job_manager = JobManager()

@app.on_event("startup")
async def startup_event():
    """Pre-install Playwright chromium and start async database initialization."""
    import threading
    def ensure_playwright():
        try:
            import subprocess
            logger.info("Ensuring Playwright chromium is installed in background...")
            subprocess.run(["playwright", "install", "chromium"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            logger.info("Playwright chromium background check/install complete.")
        except Exception as startup_err:
            logger.warning(f"Failed to ensure Playwright chromium on startup: {startup_err}")

    threading.Thread(target=ensure_playwright, daemon=True).start()

    # Start database initialization thread
    def run_startup_initialization():
        global startup_status, startup_finished, startup_error, story_manager, job_manager
        try:
            # Unset DEFER_DB_INIT so database initialization functions can run
            os.environ.pop("DEFER_DB_INIT", None)

            from .database import check_and_repair_db, run_migrations, DB_URL

            db_path = None
            if DB_URL.startswith("sqlite:///"):
                db_path = DB_URL.split("sqlite:///")[1]
                if db_path == ":memory:":
                    db_path = None

            # 1. Run database integrity check & repair
            if db_path:
                logger.info("Startup sequence: Checking database integrity...")
                startup_status = "Verifying database integrity..."
                check_and_repair_db(db_path)

            # 2. Create automatic database backup
            logger.info("Startup sequence: Creating automatic database backup...")
            startup_status = "Creating automatic database backup..."
            try:
                from .backup_manager import BackupManager
                backup_mgr = BackupManager()
                backup_mgr.create_backup(is_auto=True)
            except Exception as backup_e:
                logger.warning(f"Failed to create startup backup: {backup_e}")

            # 3. Run database migrations
            logger.info("Startup sequence: Applying database schema migrations...")
            startup_status = "Applying database schema migrations..."
            run_migrations()

            # 4. Reload providers
            logger.info("Startup sequence: Loading content providers...")
            startup_status = "Loading content providers..."
            if story_manager:
                story_manager.reload_providers()

            # 5. Start background task scheduler
            logger.info("Startup sequence: Starting background task scheduler...")
            startup_status = "Starting background job scheduler..."
            if job_manager:
                job_manager.start()

            logger.info("Startup sequence complete! Scrollarr is ready.")
            startup_status = "Ready"
            startup_finished = True
        except Exception as e:
            logger.error(f"Startup sequence failed: {e}", exc_info=True)
            startup_error = str(e)
            startup_status = "Failed"

    threading.Thread(target=run_startup_initialization, daemon=True).start()

@app.on_event("shutdown")
async def shutdown_event():
    """Shutdown the job manager."""
    global job_manager
    if job_manager:
        job_manager.stop()

SOURCE_DISPLAY_INFO: Dict[str, Dict[str, str]] = {
    "royalroad": {
        "label": "Royal Road",
        "full_name": "Royal Road",
        "badge_class": "bg-sky-900/90 text-sky-100 border-sky-400/50",
    },
    "ao3": {
        "label": "AO3",
        "full_name": "Archive of Our Own",
        "badge_class": "bg-rose-900/90 text-rose-100 border-rose-400/50",
    },
    "fanfiction": {
        "label": "FanFiction.net",
        "full_name": "FanFiction.net / FictionPress",
        "badge_class": "bg-indigo-900/90 text-indigo-100 border-indigo-400/50",
    },
    "spacebattles": {
        "label": "SpaceBattles",
        "full_name": "SpaceBattles",
        "badge_class": "bg-amber-900/90 text-amber-100 border-amber-400/50",
    },
    "sufficientvelocity": {
        "label": "Sufficient Velocity",
        "full_name": "Sufficient Velocity",
        "badge_class": "bg-emerald-900/90 text-emerald-100 border-emerald-400/50",
    },
    "questionablequesting": {
        "label": "QQ",
        "full_name": "Questionable Questing",
        "badge_class": "bg-purple-900/90 text-purple-100 border-purple-400/50",
    },
    "questionablequesting_all": {
        "label": "QQ (All)",
        "full_name": "Questionable Questing (All Posts)",
        "badge_class": "bg-purple-900/90 text-purple-100 border-purple-400/50",
    },
    "scribblehub": {
        "label": "Scribble Hub",
        "full_name": "Scribble Hub",
        "badge_class": "bg-teal-900/90 text-teal-100 border-teal-400/50",
    },
    "patreon": {
        "label": "Patreon",
        "full_name": "Patreon",
        "badge_class": "bg-orange-900/90 text-orange-100 border-orange-400/50",
    },
    "kemono": {
        "label": "Kemono",
        "full_name": "Kemono",
        "badge_class": "bg-fuchsia-900/90 text-fuchsia-100 border-fuchsia-400/50",
    },
    "pawchive": {
        "label": "Pawchive",
        "full_name": "Pawchive",
        "badge_class": "bg-pink-900/90 text-pink-100 border-pink-400/50",
    },
    "inkitt": {
        "label": "Inkitt",
        "full_name": "Inkitt",
        "badge_class": "bg-cyan-900/90 text-cyan-100 border-cyan-400/50",
    },
    "tapas": {
        "label": "Tapas",
        "full_name": "Tapas",
        "badge_class": "bg-yellow-900/90 text-yellow-100 border-yellow-400/50",
    },
    "wattpad": {
        "label": "Wattpad",
        "full_name": "Wattpad",
        "badge_class": "bg-orange-900/90 text-orange-100 border-orange-400/50",
    },
    "webnovel": {
        "label": "WebNovel",
        "full_name": "WebNovel",
        "badge_class": "bg-blue-900/90 text-blue-100 border-blue-400/50",
    },
    "discord": {
        "label": "Discord",
        "full_name": "Discord Channel",
        "badge_class": "bg-indigo-900/90 text-indigo-100 border-indigo-400/50",
    },
}

DEFAULT_SOURCE_BADGE_CLASS = "bg-slate-900/90 text-slate-100 border-slate-500/50"


def resolve_story_source_info(
    story: Story,
    db_source_names: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Resolves canonical source key, display label, full name, and badge styling for a story."""
    raw_key = (getattr(story, "provider_name", None) or "").strip().lower()
    source_url = getattr(story, "source_url", None) or ""
    provider = None

    if story_manager and getattr(story_manager, "source_manager", None):
        if raw_key:
            provider = story_manager.source_manager.get_provider_by_key(raw_key)
        if not provider and source_url:
            provider = story_manager.source_manager.get_provider_for_url(source_url)

    if raw_key:
        source_key = raw_key
    elif provider and getattr(provider, "key", None):
        source_key = str(provider.key).strip().lower()
    elif source_url.lower().startswith("discord://"):
        source_key = "discord"
    else:
        source_key = resolve_source_key(raw_key or None, source_url or None)

    display = SOURCE_DISPLAY_INFO.get(source_key)
    if display:
        label = display["label"]
        full_name = display["full_name"]
        badge_class = display["badge_class"]
        if source_key == "fanfiction" and "fictionpress.com" in source_url.lower():
            label = "FictionPress"
            full_name = "FictionPress"
        return {
            "key": source_key,
            "label": label,
            "name": full_name,
            "badge_class": badge_class,
        }

    full_name = (db_source_names or {}).get(source_key)
    if not full_name and provider and getattr(provider, "name", None):
        full_name = str(provider.name)
    if not full_name:
        if source_key and source_key != "default":
            if "." in source_key:
                full_name = source_key[4:] if source_key.startswith("www.") else source_key
            else:
                full_name = source_key.replace("_", " ").title()
        else:
            full_name = "Unknown"

    return {
        "key": source_key,
        "label": full_name,
        "name": full_name,
        "badge_class": DEFAULT_SOURCE_BADGE_CLASS,
    }


@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request, db: Session = Depends(get_db)):
    """Render the dashboard with all stories."""
    stories = db.query(Story).order_by(Story.title).all()
    all_sources = db.query(Source).all()
    db_source_names = {s.key.strip().lower(): s.name for s in all_sources if s.key}

    stories_with_progress = []
    for story in stories:
        total = sum(1 for c in story.chapters if c.status != 'locked')
        downloaded = sum(1 for c in story.chapters if c.status == 'downloaded')
        failed = sum(1 for c in story.chapters if c.status == 'failed')
        progress = (downloaded / total * 100) if total > 0 else 0
        source_info = resolve_story_source_info(story, db_source_names)

        # Add attributes for the template
        story.progress = round(progress, 1)
        story.total_chapters = total
        story.downloaded_chapters = downloaded
        story.failed_chapters = failed
        story.source_key = source_info["key"]
        story.source_label = source_info["label"]
        story.source_name = source_info["name"]
        story.source_badge_class = source_info["badge_class"]
        stories_with_progress.append(story)

    sources_enabled_count = sum(1 for s in all_sources if s.is_enabled)
    auth_method = config_manager.get("auth_method", "None")

    return templates.TemplateResponse(request=request, name="index.html", context={
        "request": request,
        "stories": stories_with_progress,
        "sources_enabled_count": sources_enabled_count,
        "auth_method": auth_method
    })

@app.get("/add", response_class=HTMLResponse)
async def add_new_page(request: Request, db: Session = Depends(get_db)):
    """Render the add new story page."""
    sources_enabled_count = db.query(Source).filter(Source.is_enabled == True).count()
    return templates.TemplateResponse(request=request, name="add_new.html", context={"request": request, "sources_enabled_count": sources_enabled_count})

@app.get("/activity", response_class=HTMLResponse)
async def activity_page(request: Request):
    """Render the activity page."""
    return templates.TemplateResponse(request=request, name="activity.html", context={"request": request})

@app.get("/calendar", response_class=HTMLResponse)
async def calendar_page(request: Request):
    """Render the release calendar page."""
    return templates.TemplateResponse(request=request, name="calendar.html", context={"request": request})

@app.get("/status", response_class=HTMLResponse)
async def status_page(request: Request):
    """Render the status page."""
    return templates.TemplateResponse(request=request, name="status.html", context={"request": request})

@app.get("/events", response_class=HTMLResponse)
async def events_page(request: Request):
    """Render the events page."""
    return templates.TemplateResponse(request=request, name="events.html", context={"request": request})

@app.get("/logs", response_class=HTMLResponse)
async def logs_page(request: Request):
    """Render the logs page."""
    return templates.TemplateResponse(request=request, name="logs.html", context={"request": request})

@app.get("/system/tasks", response_class=HTMLResponse)
async def tasks_page(request: Request):
    """Render the tasks page."""
    return templates.TemplateResponse(request=request, name="tasks.html", context={"request": request})

@app.get("/system/backups", response_class=HTMLResponse)
async def backups_page(request: Request):
    """Render the backups page."""
    return templates.TemplateResponse(request=request, name="backups.html", context={"request": request})

@app.get("/system/updates", response_class=HTMLResponse)
async def updates_page(request: Request):
    """Render the updates page."""
    import subprocess
    version = get_app_version()
    commit_hash = "Unknown"
    commit_date = "Unknown"
    try:
        # Run in working directory to ensure it finds the repository
        cwd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        commit_hash = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=cwd).decode("utf-8").strip()
        commit_date = subprocess.check_output(["git", "show", "-s", "--format=%ci", "HEAD"], cwd=cwd).decode("utf-8").strip()
    except Exception:
        pass

    return templates.TemplateResponse(request=request, name="updates.html", context={
        "request": request,
        "version": version,
        "commit_hash": commit_hash,
        "commit_date": commit_date
    })

@app.get("/api/system/updates/check")
async def check_updates_api():
    """Queries the remote main branch on GitHub and maps tags to commit history."""
    import subprocess
    import httpx
    
    local_version = get_app_version()
    local_commit = "Unknown"
    try:
        cwd = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        local_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=cwd).decode("utf-8").strip()
    except Exception:
        pass

    commits_url = "https://api.github.com/repos/RationalAnarchist/Scrollarr/commits?sha=main"
    tags_url = "https://api.github.com/repos/RationalAnarchist/Scrollarr/tags"
    headers = {"User-Agent": "Scrollarr-App"}
    
    commits_data = []
    tags_data = []
    
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            # 1. Fetch commits
            commits_res = await client.get(commits_url, headers=headers)
            if commits_res.status_code == 200:
                commits_data = commits_res.json()
            else:
                raise Exception(f"Failed to fetch commits: status code {commits_res.status_code}")
                
            # 2. Fetch tags
            tags_res = await client.get(tags_url, headers=headers)
            if tags_res.status_code == 200:
                tags_data = tags_res.json()
    except Exception as e:
        logger.error(f"Error checking updates from GitHub: {e}")
        return {
            "error": f"Failed to check for updates: {str(e)}",
            "up_to_date": True,
            "pending_commits": []
        }

    # Map commit SHAs to Tag names
    commit_to_tag = {}
    if tags_data and isinstance(tags_data, list):
        for tag in tags_data:
            sha = tag.get("commit", {}).get("sha", "")
            if sha:
                commit_to_tag[sha] = tag.get("name", "")

    pending_commits = []
    up_to_date = True
    latest_commit = "Unknown"
    
    if commits_data and isinstance(commits_data, list):
        latest_commit = commits_data[0].get("sha", "")[:7]
        
        found_local = False
        for c in commits_data:
            sha = c.get("sha", "")
            if local_commit and (sha == local_commit or sha.startswith(local_commit)):
                found_local = True
                break
            
            commit_info = c.get("commit", {})
            author_info = commit_info.get("author", {})
            tag_name = commit_to_tag.get(sha, "")
            
            pending_commits.append({
                "sha": sha[:7],
                "message": commit_info.get("message", "").split("\n")[0],
                "author": author_info.get("name", "Unknown"),
                "date": author_info.get("date", ""),
                "tag": tag_name
            })
            
        if not found_local:
            up_to_date = (local_commit == commits_data[0].get("sha", ""))
        else:
            up_to_date = (len(pending_commits) == 0)

    return {
        "local_version": local_version,
        "local_commit": local_commit[:7] if local_commit != "Unknown" else "Unknown",
        "latest_commit": latest_commit[:7],
        "up_to_date": up_to_date,
        "pending_commits": pending_commits
    }

@app.post("/api/system/updates/trigger")
async def trigger_update():
    """Triggers the self-update process using K8s API, Docker socket, or custom webhook."""
    import os
    import httpx
    
    # 1. Kubernetes Mode
    k8s_token_path = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    k8s_namespace_path = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
    if os.path.exists(k8s_token_path) and os.path.exists(k8s_namespace_path):
        try:
            logger.info("Auto-updater: Kubernetes deployment environment detected.")
            with open(k8s_token_path, "r") as f:
                token = f.read().strip()
            with open(k8s_namespace_path, "r") as f:
                namespace = f.read().strip()
                
            # Rollout restart the deployment/scrollarr
            url = f"https://kubernetes.default.svc/apis/apps/v1/namespaces/{namespace}/deployments/scrollarr"
            headers = {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/strategic-merge-patch+json"
            }
            
            import datetime
            patch_data = {
                "spec": {
                    "template": {
                        "metadata": {
                            "annotations": {
                                "kubectl.kubernetes.io/restartedAt": datetime.datetime.now().isoformat()
                            }
                        }
                    }
                }
            }
            # Disable SSL verification since we connect internally to default cluster service
            async with httpx.AsyncClient(verify=False) as client:
                response = await client.patch(url, headers=headers, json=patch_data)
                if response.status_code == 200:
                    logger.info("Kubernetes rollout restart patch applied successfully.")
                    return {"status": "success", "message": "Kubernetes rollout restart triggered successfully."}
                else:
                    raise Exception(f"Kubernetes API returned {response.status_code}: {response.text}")
        except Exception as k8s_err:
            logger.error(f"Kubernetes self-update failed: {k8s_err}")
            raise HTTPException(status_code=500, detail=f"Kubernetes update failed: {str(k8s_err)}")
            
    # 2. Docker Socket Mode
    docker_socket_path = "/var/run/docker.sock"
    if os.path.exists(docker_socket_path):
        try:
            logger.info("Auto-updater: Docker socket deployment environment detected.")
            transport = httpx.AsyncHTTPTransport(uds=docker_socket_path)
            async with httpx.AsyncClient(transport=transport) as client:
                # Pull the latest image
                pull_url = "http://localhost/images/create?fromImage=ghcr.io/rationalanarchist/scrollarr:latest"
                pull_res = await client.post(pull_url)
                if pull_res.status_code != 200:
                    raise Exception(f"Failed to pull latest image from registry: {pull_res.text}")
                    
                # Recreate container / restart self
                import socket
                container_id = socket.gethostname()
                restart_url = f"http://localhost/containers/{container_id}/restart"
                
                # Trigger async restart so container has time to send HTTP success response
                import asyncio
                async def delayed_restart():
                    await asyncio.sleep(2)
                    async with httpx.AsyncClient(transport=transport) as c:
                        await c.post(restart_url)
                asyncio.create_task(delayed_restart())
                
                logger.info("Docker image pulled and container restart scheduled.")
                return {"status": "success", "message": "Latest Docker image pulled. Container restart scheduled."}
        except Exception as docker_err:
            logger.error(f"Docker self-update failed: {docker_err}")
            raise HTTPException(status_code=500, detail=f"Docker update failed: {str(docker_err)}")
            
    # 3. Webhook Mode (Fallback)
    webhook_url = config_manager.get("update_webhook_url")
    if webhook_url:
        try:
            logger.info(f"Auto-updater: Custom webhook trigger detected: {webhook_url}")
            async with httpx.AsyncClient() as client:
                response = await client.post(webhook_url, json={"trigger": "scrollarr_update", "version": "latest"})
                if response.status_code in [200, 201, 202, 204]:
                    logger.info("Custom update webhook triggered successfully.")
                    return {"status": "success", "message": "Update webhook triggered successfully."}
                else:
                    raise Exception(f"Webhook returned status code {response.status_code}")
        except Exception as web_err:
            logger.error(f"Webhook self-update failed: {web_err}")
            raise HTTPException(status_code=500, detail=f"Webhook update failed: {str(web_err)}")
            
    # 4. Development / Local Testing Dry-Run Mode
    # If running in development (has .git directory or SCROLLARR_DEV_MODE is enabled), simulate a successful trigger.
    cwd_git = os.path.exists(".git") or os.path.exists("../.git") or os.path.exists("../../.git")
    if cwd_git or os.getenv("SCROLLARR_DEV_MODE", "false").lower() in ("true", "1"):
        logger.info("Auto-updater: Development environment detected. Simulating dry-run update.")
        return {"status": "success", "message": "Development environment detected. Simulated update pull and reload successfully (dry-run)."}

    raise HTTPException(
        status_code=400,
        detail="No updater method configured. Mount /var/run/docker.sock, run in Kubernetes, or configure an Update Webhook URL in settings."
    )

@app.get("/api/system/backups")
async def get_system_backups():
    """Get list of database backups."""
    if not backup_manager:
        raise HTTPException(status_code=500, detail="BackupManager not initialized")
    try:
        return backup_manager.list_backups()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/system/backups/create")
async def create_system_backup():
    """Create a new database backup."""
    if not backup_manager:
        raise HTTPException(status_code=500, detail="BackupManager not initialized")
    try:
        filename = backup_manager.create_backup()
        return {"message": "Backup created successfully", "filename": filename}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/system/backups/{filename}/restore")
async def restore_system_backup(filename: str):
    """Restore database from backup."""
    if not backup_manager:
        raise HTTPException(status_code=500, detail="BackupManager not initialized")
    try:
        if job_manager:
            job_manager.pause()
        backup_manager.restore_backup(filename)
        if job_manager:
            job_manager.resume()
        return {"message": f"Restored backup {filename}"}
    except FileNotFoundError:
         raise HTTPException(status_code=404, detail="Backup file not found")
    except Exception as e:
        if job_manager:
             job_manager.resume()
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/system/backups/{filename}")
async def delete_system_backup(filename: str):
    """Delete a database backup."""
    if not backup_manager:
        raise HTTPException(status_code=500, detail="BackupManager not initialized")
    try:
        if backup_manager.delete_backup(filename):
            return {"message": f"Deleted backup {filename}"}
        else:
            raise HTTPException(status_code=404, detail="Backup file not found")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/system/tasks")
async def get_system_tasks():
    """Get system tasks status."""
    if not job_manager:
        raise HTTPException(status_code=500, detail="JobManager not initialized")
    return job_manager.get_tasks()

@app.post("/api/system/tasks/{task_id}/run")
async def run_system_task(task_id: str):
    """Trigger a system task manually."""
    if not job_manager:
        raise HTTPException(status_code=500, detail="JobManager not initialized")

    if job_manager.trigger_task(task_id):
        return {"message": f"Task {task_id} triggered successfully"}
    else:
        raise HTTPException(status_code=404, detail="Task not found")

@app.get("/api/status")
async def get_system_status():
    """Get system status metrics."""
    try:
        # Disk Usage
        total, used, free = shutil.disk_usage("/")
        disk_usage = {
            "total": f"{total / (1024**3):.2f} GB",
            "used": f"{used / (1024**3):.2f} GB",
            "free": f"{free / (1024**3):.2f} GB",
            "percent": f"{(used / total) * 100:.1f}%"
        }

        # Database Size
        db_url = config_manager.get("database_url", "sqlite:///library.db")
        db_size = "Unknown"
        if db_url.startswith("sqlite"):
            db_path = db_url.replace("sqlite:///", "")
            if os.path.exists(db_path):
                size_bytes = os.path.getsize(db_path)
                db_size = f"{size_bytes / (1024**2):.2f} MB"

        # Memory Usage
        mem = psutil.virtual_memory()
        memory_usage = {
            "total": f"{mem.total / (1024**3):.2f} GB",
            "available": f"{mem.available / (1024**3):.2f} GB",
            "percent": f"{mem.percent}%"
        }

        # Process Memory
        process = psutil.Process()
        process_mem = process.memory_info().rss / (1024**2) # MB

        # CPU Usage
        cpu_percent = psutil.cpu_percent(interval=None)

        # Uptime
        uptime_seconds = time.time() - START_TIME
        uptime_hours = int(uptime_seconds // 3600)
        uptime_minutes = int((uptime_seconds % 3600) // 60)
        uptime = f"{uptime_hours}h {uptime_minutes}m"

        return {
            "disk": disk_usage,
            "database_size": db_size,
            "memory": memory_usage,
            "process_memory": f"{process_mem:.2f} MB",
            "cpu_percent": f"{cpu_percent}%",
            "uptime": uptime
        }
    except Exception as e:
        logger.error(f"Error fetching status: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/events")
async def get_events(lines: int = 500):
    """Get parsed events from the log file."""
    log_file = "logs/scrollarr.log"
    if not os.path.exists(log_file):
        return {"events": []}

    import re
    
    events = []
    # Pattern: 2023-10-27 10:00:00,000 - INFO - root - Something happened
    pattern = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3}) - (\w+) - ([\w.]+) - (.*)$")
    
    try:
        with open(log_file, "r", encoding="utf-8") as f:
            all_lines = f.readlines()
            
        current_event = None
        # Process the last N*5 lines to account for multi-line logs, but ensuring we don't read the whole file if huge.
        for line in all_lines[-lines*5:]:
            match = pattern.match(line)
            if match:
                if current_event:
                    events.append(current_event)
                current_event = {
                    "timestamp": match.group(1),
                    "level": match.group(2),
                    "component": match.group(3),
                    "message": match.group(4)
                }
            elif current_event:
                current_event["message"] += "\n" + line.strip()
                
        if current_event:
            events.append(current_event)
            
        return {"events": events[-lines:]}
    except Exception as e:
        logger.error(f"Error reading events: {e}")
        return {"events": []}

@app.get("/api/system/logs")
async def get_system_logs():
    """Get list of log files."""
    log_dir = "logs"
    if not os.path.exists(log_dir):
        return []
        
    log_files = []
    for f in os.listdir(log_dir):
        if f.endswith(".log"):
            filepath = os.path.join(log_dir, f)
            stat = os.stat(filepath)
            from datetime import datetime
            modified_at = datetime.fromtimestamp(stat.st_mtime).isoformat()
            log_files.append({
                "filename": f,
                "size": stat.st_size,
                "modified_at": modified_at
            })
    return sorted(log_files, key=lambda x: x['modified_at'], reverse=True)

from fastapi.responses import FileResponse

@app.get("/api/system/logs/download/{filename}")
async def download_log_file(filename: str, background_tasks: BackgroundTasks):
    """Download a specific log file."""
    # Sanitize filename
    if ".." in filename or "/" in filename or "\\" in filename:
        raise HTTPException(status_code=400, detail="Invalid filename")
        
    filepath = os.path.join("logs", filename)
    if not os.path.exists(filepath):
        raise HTTPException(status_code=404, detail="File not found")
        
    import tempfile
    import shutil
    
    # Copy to a temporary file to avoid "Response content longer than Content-Length"
    # errors if the log file is being actively written to during download.
    temp_dir = tempfile.gettempdir()
    temp_filepath = os.path.join(temp_dir, f"scrollarr_download_{filename}")
    shutil.copy2(filepath, temp_filepath)
    
    # Register background task to remove the temp file after response is sent
    background_tasks.add_task(os.remove, temp_filepath)
    
    return FileResponse(path=temp_filepath, filename=filename, media_type='text/plain')

@app.get("/api/calendar")
async def get_calendar_events(response: Response, start: Optional[str] = None, end: Optional[str] = None):
    """Get calendar events for all stories."""
    # Prevent caching
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"

    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")

    try:
        events = story_manager.get_calendar_events(start, end)
        return events
    except Exception as e:
        logger.error(f"Error fetching calendar events: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    """Render the settings page."""
    return templates.TemplateResponse(request=request, name="settings.html", context={
        "request": request
    })

@app.get("/settings/naming", response_class=HTMLResponse)
async def naming_settings_page(request: Request):
    """Render the naming settings page."""
    return templates.TemplateResponse(request=request, name="naming_settings.html", context={"request": request})

@app.get("/api-docs", response_class=HTMLResponse)
async def api_docs_page(request: Request):
    """Render the API documentation page."""
    return templates.TemplateResponse(request=request, name="api_docs.html", context={"request": request})

@app.get("/sources", response_class=HTMLResponse)
async def sources_page(request: Request):
    """Render the sources page."""
    return templates.TemplateResponse(request=request, name="sources.html", context={"request": request})

@app.get("/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request):
    """Render the notifications page."""
    return templates.TemplateResponse(request=request, name="notifications.html", context={"request": request})

@app.get("/profiles", response_class=HTMLResponse)
async def profiles_page(request: Request):
    """Render the profiles page."""
    return templates.TemplateResponse(request=request, name="profiles.html", context={"request": request})

@app.get("/search", response_class=HTMLResponse)
async def search_page(request: Request):
    """Render the search page."""
    return templates.TemplateResponse(request=request, name="search.html", context={"request": request})

@app.get("/api/search")
def search_stories(query: str, provider: Optional[str] = None):
    """Search for stories."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")

    try:
        results = story_manager.search(query, provider)
        return results
    except Exception as e:
        logger.error(f"Search error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/sources/{source_key}/config")
async def config_source(source_key: str, config: Dict, db: Session = Depends(get_db)):
    """Update source configuration."""
    source = db.query(Source).filter(Source.key == source_key).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    try:
        import json
        payload = dict(config)
        merge_mode = bool(payload.pop("_merge", False))

        rate_limit_keys = {
            "rate_limit_requests_per_minute",
            "rate_limit_min_interval_seconds",
            "max_polls_per_cycle",
            "max_downloads_per_cycle",
        }
        changed_ceiling = any(k in payload for k in rate_limit_keys)

        if merge_mode:
            existing = {}
            if source.config:
                try:
                    loaded = json.loads(source.config)
                    if isinstance(loaded, dict):
                        existing = loaded
                except Exception:
                    existing = {}
            for k, v in payload.items():
                if v is None or v == "":
                    existing.pop(k, None)
                else:
                    existing[k] = v
            if changed_ceiling:
                existing.pop("_adaptive", None)
            final_config = existing
        else:
            final_config = payload

        source.config = json.dumps(final_config) if final_config else None
        db.commit()

        if changed_ceiling:
            rate_limiter.reset_adaptive(source_key)
        rate_limiter.configure_source(source_key, final_config)

        # Reload providers to apply new config
        if story_manager:
            story_manager.reload_providers()
        if job_manager and hasattr(job_manager, 'story_manager') and job_manager.story_manager:
            job_manager.story_manager.reload_providers()

        return {"message": f"Configuration for {source.name} updated"}
    except Exception as e:
        logger.error(f"Config update error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/queue")
async def get_queue(db: Session = Depends(get_db)):
    """Get pending chapters."""
    # Limit to top 50 to avoid huge response if backlog is large
    pending_chapters = db.query(Chapter).filter(Chapter.status == 'pending').order_by(Chapter.id.asc()).limit(50).all()

    result = []
    for chapter in pending_chapters:
        result.append({
            "id": chapter.id,
            "story_id": chapter.story_id,
            "story_title": chapter.story.title if chapter.story else "Unknown Story",
            "chapter_title": chapter.title,
            "index": chapter.index
        })
    return result

@app.get("/api/history")
async def get_history(db: Session = Depends(get_db)):
    """Get download history."""
    history = db.query(DownloadHistory).order_by(desc(DownloadHistory.timestamp)).limit(100).all()

    result = []
    for h in history:
        # Determine display titles based on event type or missing relations
        story_title = h.story.title if h.story else "System"
        chapter_title = h.chapter.title if h.chapter else ""

        if hasattr(h, 'event_type') and h.event_type == 'system':
             if not h.story:
                 story_title = "System Task"
             if not h.chapter:
                 chapter_title = h.details or "Task execution"

        result.append({
            "id": h.id,
            "story_title": story_title,
            "chapter_title": chapter_title,
            "status": h.status,
            "event_type": getattr(h, 'event_type', 'download'),
            "timestamp": h.timestamp.isoformat() if h.timestamp else None,
            "details": h.details,
            "chapter_id": h.chapter_id
        })
    return result

@app.post("/api/chapter/{chapter_id}/retry")
async def retry_chapter(chapter_id: int, db: Session = Depends(get_db)):
    """Retry a failed chapter."""
    chapter = db.query(Chapter).filter(Chapter.id == chapter_id).first()
    if not chapter:
        raise HTTPException(status_code=404, detail="Chapter not found")

    chapter.status = 'pending'
    db.commit()
    return {"message": "Chapter queued for retry"}

@app.get("/api/settings")
async def get_settings():
    """Get current configuration."""
    config = config_manager.config.copy()
    # Mask secrets
    config['auth_password'] = ""
    config['session_secret'] = ""
    if config.get('discord_bot_token'):
        config['discord_bot_token'] = "********"
    return config

@app.post("/api/settings")
async def update_settings(settings: SettingsRequest):
    """Update configuration."""
    try:
        updates = {
            "download_path": settings.download_path,
            "min_delay": settings.min_delay,
            "max_delay": settings.max_delay,
            "user_agent": settings.user_agent,
            "update_interval_hours": settings.update_interval_hours,
            "completed_check_interval_hours": settings.completed_check_interval_hours,
            "stale_after_days": settings.stale_after_days,
            "stale_check_interval_hours": settings.stale_check_interval_hours,
            "dormant_after_days": settings.dormant_after_days,
            "dormant_check_interval_hours": settings.dormant_check_interval_hours,
            "default_source_requests_per_minute": settings.default_source_requests_per_minute,
            "default_source_min_interval_seconds": settings.default_source_min_interval_seconds,
            "default_max_polls_per_source_per_cycle": settings.default_max_polls_per_source_per_cycle,
            "default_max_downloads_per_source_per_cycle": settings.default_max_downloads_per_source_per_cycle,
            "adaptive_rate_limiting_enabled": settings.adaptive_rate_limiting_enabled,
            "adaptive_min_rpm_floor": settings.adaptive_min_rpm_floor,
            "adaptive_max_interval_ceiling": settings.adaptive_max_interval_ceiling,
            "adaptive_error_streak_threshold": settings.adaptive_error_streak_threshold,
            "queue_backlog_threshold": settings.queue_backlog_threshold,
            "worker_sleep_min": settings.worker_sleep_min,
            "worker_sleep_max": settings.worker_sleep_max,
            "database_url": settings.database_url,
            "log_level": settings.log_level,
            "library_path": settings.library_path,
            "compiled_filename_pattern": settings.compiled_filename_pattern,
            "story_folder_format": settings.story_folder_format,
            "chapter_file_format": settings.chapter_file_format,
            "volume_folder_format": settings.volume_folder_format,
            "single_chapter_name_format": settings.single_chapter_name_format,
            "chapter_group_name_format": settings.chapter_group_name_format,
            "volume_name_format": settings.volume_name_format,
            "full_story_name_format": settings.full_story_name_format,
            "include_source_links": settings.include_source_links,
            "auth_method": settings.auth_method,
            "local_auth_disabled": settings.local_auth_disabled,
            "update_webhook_url": settings.update_webhook_url,
        }

        if settings.discord_bot_token is not None and settings.discord_bot_token != "********":
            updates["discord_bot_token"] = settings.discord_bot_token

        if settings.auth_username:
             updates["auth_username"] = settings.auth_username

        if settings.auth_password: # Only update if provided
             updates["auth_password"] = get_password_hash(settings.auth_password)

        config_manager.update(updates)

        # Update jobs with new settings
        if job_manager:
            job_manager.update_jobs()

        return {"message": "Settings updated successfully"}
    except Exception as e:
        logger.error(f"Error updating settings: {e}")
        raise HTTPException(status_code=500, detail="Failed to update settings")

@app.post("/api/settings/apikey")
async def regenerate_api_key():
    """Regenerate API Key."""
    new_key = str(uuid.uuid4())
    config_manager.set("api_key", new_key)
    return {"api_key": new_key}

@app.get("/api/discord/guilds")
async def get_discord_guilds():
    """Fetch available Discord guilds using the token."""
    token = config_manager.get('discord_bot_token', os.getenv('SCROLLARR_DISCORD_TOKEN', ''))
    if not token:
        raise HTTPException(status_code=400, detail="Discord bot token not configured in Settings.")
        
    token = token.strip().strip('"\'')
    
    headers_user = {
        "Authorization": token,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    headers_bot = {
        "Authorization": f"Bot {token}",
        "User-Agent": "DiscordBot (https://github.com/RationalAnarchist/Scrollarr, 1.0.0)"
    }
    
    import requests
    
    def make_discord_req(url):
        res = requests.get(url, headers=headers_user)
        if res.status_code == 401:
            res = requests.get(url, headers=headers_bot)
        return res
    
    try:
        # Get Guilds (we can use limit=200 to ensure we get up to 200 servers)
        guilds_res = make_discord_req("https://discord.com/api/v10/users/@me/guilds?limit=200")
        if guilds_res.status_code != 200:
            logger.error(f"Discord API Error (Guilds): {guilds_res.status_code} {guilds_res.text}")
            raise HTTPException(status_code=400, detail=f"Failed to fetch guilds. Error: {guilds_res.text}")
            
        guilds = guilds_res.json()
        result = [{"id": g['id'], "name": g['name']} for g in guilds]
        return sorted(result, key=lambda x: x['name'])
        
    except requests.RequestException as e:
        logger.error(f"Error communicating with Discord API: {e}")
        raise HTTPException(status_code=500, detail="Failed to communicate with Discord API.")

@app.get("/api/discord/guilds/{guild_id}/channels")
async def get_discord_guild_channels(guild_id: str):
    """Fetch channels for a specific guild."""
    token = config_manager.get('discord_bot_token', os.getenv('SCROLLARR_DISCORD_TOKEN', ''))
    if not token:
        raise HTTPException(status_code=400, detail="Token not configured.")
        
    token = token.strip().strip('"\'')
    
    headers_user = {
        "Authorization": token,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }
    headers_bot = {
        "Authorization": f"Bot {token}",
        "User-Agent": "DiscordBot (https://github.com/RationalAnarchist/Scrollarr, 1.0.0)"
    }
    
    import requests
    
    def make_discord_req(url):
        res = requests.get(url, headers=headers_user)
        if res.status_code == 401:
            res = requests.get(url, headers=headers_bot)
        return res
        
    try:
        channels_res = make_discord_req(f"https://discord.com/api/v10/guilds/{guild_id}/channels")
        if channels_res.status_code != 200:
            raise HTTPException(status_code=400, detail="Failed to fetch channels. Discord may have rate-limited this request.")
            
        channels = channels_res.json()
        # Type 0 is GUILD_TEXT, Type 5 is GUILD_ANNOUNCEMENT
        text_channels = [{"id": c['id'], "name": f"#{c['name']}"} for c in channels if c.get('type') in (0, 5)]
        return sorted(text_channels, key=lambda x: x['name'])
        
    except requests.RequestException as e:
        logger.error(f"Error fetching channels: {e}")
        raise HTTPException(status_code=500, detail="API communication failed.")

@app.get("/api/sources")
async def get_sources(db: Session = Depends(get_db)):
    """Get all sources along with library stats, backlog trends, effective rate limits, and live status."""
    import json
    from sqlalchemy import func as sqla_func

    sources = db.query(Source).order_by(Source.name.asc()).all()
    rate_limit_keys = {
        "rate_limit_requests_per_minute",
        "rate_limit_min_interval_seconds",
        "max_polls_per_cycle",
        "max_downloads_per_cycle",
    }
    internal_keys = rate_limit_keys | {"_adaptive", "_stats"}

    # Aggregate story and chapter counts per source key
    story_stats = {}
    stories = db.query(Story).all()
    story_to_source_key = {}
    for st in stories:
        skey = resolve_source_key(st.provider_name, st.source_url)
        story_to_source_key[st.id] = skey
        bucket = story_stats.setdefault(skey, {
            "story_count": 0,
            "monitored_story_count": 0,
            "chapter_count": 0,
            "downloaded_chapter_count": 0,
            "pending_chapter_count": 0,
            "failed_chapter_count": 0,
        })
        bucket["story_count"] += 1
        if st.is_monitored:
            bucket["monitored_story_count"] += 1

    chap_rows = (
        db.query(Chapter.story_id, Chapter.status, sqla_func.count(Chapter.id))
        .group_by(Chapter.story_id, Chapter.status)
        .all()
    )
    for story_id, chap_status, cnt in chap_rows:
        skey = story_to_source_key.get(story_id)
        if not skey or skey not in story_stats:
            continue
        bucket = story_stats[skey]
        bucket["chapter_count"] += cnt
        if chap_status == "downloaded":
            bucket["downloaded_chapter_count"] += cnt
        elif chap_status == "pending":
            bucket["pending_chapter_count"] += cnt
        elif chap_status == "failed":
            bucket["failed_chapter_count"] += cnt

    result = []
    for s in sources:
        overrides = {}
        has_extra_config = False
        saved_stats = {}
        if s.config:
            try:
                cfg = json.loads(s.config)
                if isinstance(cfg, dict):
                    for k in rate_limit_keys:
                        if k in cfg:
                            overrides[k] = cfg[k]
                    if isinstance(cfg.get("_stats"), dict):
                        saved_stats = cfg["_stats"]
                    has_extra_config = any(k not in internal_keys for k in cfg.keys())
            except Exception:
                pass

        status_info = rate_limiter.get_status(s.key)
        skey_norm = resolve_source_key(s.key)
        counts = story_stats.get(skey_norm, {
            "story_count": 0,
            "monitored_story_count": 0,
            "chapter_count": 0,
            "downloaded_chapter_count": 0,
            "pending_chapter_count": 0,
            "failed_chapter_count": 0,
        })

        backlog_delta_24h = None
        if "prev_pending" in saved_stats:
            try:
                backlog_delta_24h = counts["pending_chapter_count"] - int(saved_stats["prev_pending"])
            except (TypeError, ValueError):
                backlog_delta_24h = None

        eff_mode = s.effective_mode
        result.append({
            "name": s.name,
            "key": s.key,
            "is_enabled": eff_mode != SOURCE_MODE_DISABLED,
            "mode": eff_mode,
            "rate_limit": status_info,
            "rate_limit_overrides": overrides,
            "has_extra_config": has_extra_config,
            "stats": {
                **counts,
                "backlog_delta_24h": backlog_delta_24h,
                "prev_snapshot_at": saved_stats.get("prev_snapshot_at"),
            },
        })
    return result

@app.post("/api/sources/{source_key}/reset-rate-limit")
async def reset_source_rate_limit(source_key: str, db: Session = Depends(get_db)):
    """Resets adaptive rate-limit throttling, cooldown, and error state for a source."""
    import json
    source = db.query(Source).filter(Source.key == source_key).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    if source.config:
        try:
            cfg = json.loads(source.config)
            if isinstance(cfg, dict) and "_adaptive" in cfg:
                cfg.pop("_adaptive", None)
                source.config = json.dumps(cfg) if cfg else None
                db.commit()
        except Exception:
            pass

    rate_limiter.reset_adaptive(source_key)
    # Also reset isolated feed bucket (e.g. royalroad-feed) if this provider uses one
    if story_manager and hasattr(story_manager, 'source_manager'):
        provider = story_manager.source_manager.get_provider_by_key(source_key)
        feed_key = getattr(provider, 'feed_source_key', None) if provider else None
        if isinstance(feed_key, str) and feed_key.strip():
            rate_limiter.reset_adaptive(feed_key)

    return {
        "message": f"Adaptive rate limits and error state cleared for {source.name}",
        "rate_limit": rate_limiter.get_status(source_key),
    }


class SourceModeRequest(BaseModel):
    mode: str


@app.post("/api/sources/{source_key}/mode")
async def set_source_mode(source_key: str, payload: SourceModeRequest, db: Session = Depends(get_db)):
    """Sets a source mode: 'enabled', 'monitor_only', or 'disabled'."""
    mode = (payload.mode or "").strip().lower()
    if mode not in VALID_SOURCE_MODES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid mode '{payload.mode}'. Must be one of: {', '.join(VALID_SOURCE_MODES)}",
        )

    source = db.query(Source).filter(Source.key == source_key).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    source.mode = mode
    source.is_enabled = (mode != SOURCE_MODE_DISABLED)
    db.commit()

    if story_manager:
        story_manager.reload_providers()
    if job_manager and hasattr(job_manager, 'story_manager') and job_manager.story_manager:
        job_manager.story_manager.reload_providers()

    labels = {
        SOURCE_MODE_ENABLED: "enabled",
        SOURCE_MODE_MONITOR_ONLY: "monitor only (update checks only, no downloads)",
        SOURCE_MODE_DISABLED: "disabled",
    }
    return {
        "message": f"Source {source.name} set to {labels[mode]}",
        "mode": source.mode,
        "is_enabled": source.is_enabled,
    }


@app.post("/api/sources/{source_key}/toggle")
async def toggle_source(source_key: str, db: Session = Depends(get_db)):
    """Toggle a source between enabled and disabled."""
    source = db.query(Source).filter(Source.key == source_key).first()
    if not source:
        raise HTTPException(status_code=404, detail="Source not found")

    new_enabled = (source.effective_mode == SOURCE_MODE_DISABLED)
    source.is_enabled = new_enabled
    source.mode = SOURCE_MODE_ENABLED if new_enabled else SOURCE_MODE_DISABLED
    db.commit()

    # Reload providers in story_manager
    if story_manager:
        story_manager.reload_providers()
    if job_manager and hasattr(job_manager, 'story_manager') and job_manager.story_manager:
        job_manager.story_manager.reload_providers()

    return {
        "message": f"Source {source.name} {'enabled' if source.is_enabled else 'disabled'}",
        "is_enabled": source.is_enabled,
        "mode": source.mode,
    }

@app.post("/api/lookup")
def lookup_story(request: UrlRequest):
    """Lookup story metadata without saving."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")

    try:
        metadata = story_manager.lookup_metadata(request.url, request.provider_key)
        return metadata
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except HTTPException:
        raise
    except RateLimitError as rle:
        logger.warning(f"Lookup rate-limited: {rle}")
        raise HTTPException(
            status_code=429,
            detail=str(rle),
            headers={"Retry-After": str(max(1, int(round(rle.retry_after))))},
        )
    except Exception as e:
        logger.error(f"Lookup error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/add")
def add_story(request: UrlRequest):
    """Add a story to the database."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")

    try:
        story_id = story_manager.add_story(request.url, request.profile_id, request.provider_key)
        return {"story_id": story_id, "message": "Story added successfully"}
    except RateLimitError as rle:
        logger.warning(f"Add story rate-limited: {rle}")
        raise HTTPException(
            status_code=429,
            detail=str(rle),
            headers={"Retry-After": str(max(1, int(round(rle.retry_after))))},
        )
    except Exception as e:
        logger.error(f"Add story error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/add/queue")
def queue_add_story(request: UrlRequest):
    """Queue a story URL to be added automatically at highest priority once rate-limit cooldown clears."""
    if not job_manager:
        raise HTTPException(status_code=500, detail="JobManager not initialized")
    try:
        item = job_manager.queue_story_add(request.url, request.profile_id, request.provider_key)
        return {
            "message": (
                "Story is already queued to be added."
                if item.get("already_queued")
                else "Story queued — it will be added automatically as soon as the source cooldown clears."
            ),
            "item": item,
        }
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Queue add story error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/add/queue")
def get_queued_story_adds():
    """Returns user-queued story additions with live cooldown countdowns."""
    if not job_manager:
        return []
    return job_manager.get_queued_story_adds()

@app.get("/api/progress")
async def get_progress(db: Session = Depends(get_db)):
    """Get progress of all stories."""
    stories = db.query(Story).all()
    result = []
    for story in stories:
        total = sum(1 for c in story.chapters if c.status != 'locked')
        downloaded = sum(1 for c in story.chapters if c.status == 'downloaded')
        failed = sum(1 for c in story.chapters if c.status == 'failed')
        progress = (downloaded / total * 100) if total > 0 else 0

        result.append({
            "id": story.id,
            "title": story.title,
            "progress": round(progress, 1),
            "downloaded": downloaded,
            "failed": failed,
            "total": total,
            "status": story.status
        })
    return result

@app.post("/api/stories/bulk")
def bulk_action(payload: dict):
    """Perform a bulk action on multiple stories."""
    action = payload.get("action")
    story_ids = payload.get("story_ids", [])
    delete_content = payload.get("delete_content", False)
    
    if not action or not story_ids:
        raise HTTPException(status_code=400, detail="Action and story_ids required")
        
    with get_db() as session:
        stories = session.query(Story).filter(Story.id.in_(story_ids)).all()
        for story in stories:
            try:
                if action == "update":
                    story_manager.force_update_story(story.id)
                elif action == "pause":
                    story.is_monitored = False
                    story.status = "Paused"
                elif action == "resume":
                    story.is_monitored = True
                    story.status = "Monitoring"
                elif action == "delete":
                    story_manager.delete_story(story.id, delete_content=delete_content)
            except Exception as e:
                logger.error(f"Bulk action {action} failed on story {story.id}: {e}")
        
        session.commit()
        
    if job_manager:
        job_manager.trigger_queue_check()

    return {"message": f"Successfully performed {action} on {len(stories)} stories"}


@app.post("/api/stories/repair-titles")
def repair_corrupted_story_titles():
    """Repair stories whose titles were overwritten by bot-check/captcha pages (using RSS feeds where available)."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")
    try:
        result = story_manager.repair_corrupted_titles()
        return result
    except Exception as e:
        logger.error(f"Error repairing titles: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/story/{story_id}/update")
def update_story(story_id: int):
    """Force update a single story."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")
    try:
        new_chapters = story_manager.check_story_updates(story_id, force=True)
        return {"message": f"Update complete. Found {new_chapters} new chapters.", "new_chapters": new_chapters}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except RateLimitError as rle:
        logger.warning(f"Update rate-limited: {rle}")
        raise HTTPException(
            status_code=429,
            detail=str(rle),
            headers={"Retry-After": str(max(1, int(round(rle.retry_after))))},
        )
    except Exception as e:
        logger.error(f"Update error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/story/{story_id}/toggle-monitoring")
async def toggle_story_monitoring(story_id: int, db: Session = Depends(get_db)):
    """Toggle automatic update monitoring for a story."""
    story = db.query(Story).filter(Story.id == story_id).first()
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")

    story.is_monitored = not story.is_monitored
    story.status = "Monitoring" if story.is_monitored else "Paused"
    db.commit()
    return {
        "message": f"Monitoring {'enabled' if story.is_monitored else 'paused'}",
        "is_monitored": story.is_monitored,
        "status": story.status,
    }

@app.post("/api/story/{story_id}/mirror")
def update_mirror_url(story_id: int, request: MirrorRequest, db: Session = Depends(get_db)):
    story = db.query(Story).filter(Story.id == story_id).first()
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")
    
    story.alternative_source_url = request.alternative_source_url
    try:
        db.commit()
        return {"message": "Mirror URL updated successfully"}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/story/{story_id}/detect-mirror")
def detect_mirror(story_id: int, db: Session = Depends(get_db)):
    story = db.query(Story).filter(Story.id == story_id).first()
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")
    
    url = story.source_url
    detected = None
    import re
    if "kemono" in url:
        detected = re.sub(r'https?://kemono\.(?:cr|su|party)', 'https://pawchive.st', url)
    elif "pawchive.st" in url:
        detected = re.sub(r'https?://pawchive\.st', 'https://kemono.cr', url)
        
    return {"detected_url": detected}

@app.post("/api/story/{story_id}/retry")
def retry_story(story_id: int):
    """Retry all failed chapters for a story."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")
    try:
        count = story_manager.retry_failed_chapters(story_id)
        return {"message": f"Queued {count} failed chapters for retry.", "count": count}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Retry error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/story/{story_id}/scan-images")
def scan_story_images(story_id: int):
    """Scan existing chapters for images and download them."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")
    try:
        # This could be long running, ideally background task
        # For now, we run it synchronously but it might timeout for huge stories
        # Future improvement: BackgroundTasks
        count = story_manager.scan_story_images(story_id)
        return {"message": f"Scanned story. Updated {count} chapters with local images.", "updated_count": count}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Scan images error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.delete("/api/story/{story_id}")
async def delete_story(story_id: int, delete_content: bool = False):
    """Delete a story."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")
    try:
        story_manager.delete_story(story_id, delete_content)
        return {"message": "Story deleted successfully"}
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        logger.error(f"Delete error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/story/{story_id}/toggle-notifications")
async def toggle_story_notifications(story_id: int, db: Session = Depends(get_db)):
    """Toggle notification settings for a story."""
    story = db.query(Story).filter(Story.id == story_id).first()
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")

    story.notify_on_new_chapter = not story.notify_on_new_chapter
    db.commit()
    return {"message": "Notifications updated", "notify_on_new_chapter": story.notify_on_new_chapter}

@app.post("/api/story/{story_id}/verify")
async def verify_story(story_id: int, background_tasks: BackgroundTasks):
    """Start content verification for a story."""
    if not story_manager:
        raise HTTPException(status_code=500, detail="StoryManager not initialized")

    background_tasks.add_task(story_manager.verify_story_content, story_id)
    return {"message": "Verification started. You will be notified when complete."}

@app.get("/api/chapter/{chapter_id}/content")
async def get_chapter_content(chapter_id: int, db: Session = Depends(get_db)):
    """Get the local content of a chapter."""
    chapter = db.query(Chapter).filter(Chapter.id == chapter_id).first()
    if not chapter:
        raise HTTPException(status_code=404, detail="Chapter not found")

    if not chapter.local_path or not os.path.exists(chapter.local_path):
        raise HTTPException(status_code=404, detail="Content file not found")

    try:
        with open(chapter.local_path, "r", encoding="utf-8") as f:
            content = f.read()

        # Parse HTML and rewrite image src for web viewer
        import urllib.parse
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(content, 'html.parser')
        images = soup.find_all('img')
        modified = False
        if images:
            for img in images:
                src = img.get('src')
                if not src: continue
                # if it's a relative path (not starting with http or data:), it's a local file
                if not src.startswith(('http://', 'https://', 'data:')):
                    encoded_src = urllib.parse.quote(src)
                    img['src'] = f"/api/chapter/{chapter.id}/image?path={encoded_src}"
                    modified = True

            if modified:
                content = str(soup)

        return HTMLResponse(content=content)
    except Exception as e:
        logger.error(f"Error reading chapter {chapter_id}: {e}")
        raise HTTPException(status_code=500, detail="Error reading file")

@app.get("/api/chapter/{chapter_id}/image")
async def get_chapter_image(chapter_id: int, path: str, db: Session = Depends(get_db)):
    """Serve local images for a chapter."""
    chapter = db.query(Chapter).filter(Chapter.id == chapter_id).first()
    if not chapter:
        raise HTTPException(status_code=404, detail="Chapter not found")

    if not chapter.local_path:
        raise HTTPException(status_code=404, detail="Chapter content missing")

    try:
        import urllib.parse
        from pathlib import Path

        decoded_path = urllib.parse.unquote(path)
        chapter_dir = Path(chapter.local_path).parent

        # Resolve path
        image_path = (chapter_dir / decoded_path).resolve()

        # Prevent directory traversal by making sure the file is inside the story folder
        lm = LibraryManager()
        story = chapter.story
        if not story:
             raise HTTPException(status_code=404, detail="Story missing")

        story_dir = lm.get_story_path(story).resolve()

        # Check if the image path starts with the story dir path
        if not str(image_path).startswith(str(story_dir)):
            raise HTTPException(status_code=403, detail="Forbidden")

        if not image_path.exists() or not image_path.is_file():
            raise HTTPException(status_code=404, detail="Image not found")

        # Determine MIME type roughly from extension
        ext = image_path.suffix.lower()
        mime_type = "image/jpeg"
        if ext == ".png": mime_type = "image/png"
        elif ext == ".gif": mime_type = "image/gif"
        elif ext == ".webp": mime_type = "image/webp"

        return FileResponse(path=image_path, media_type=mime_type)

    except Exception as e:
        logger.error(f"Error serving image for chapter {chapter_id}: {e}")
        raise HTTPException(status_code=500, detail="Error serving image")

@app.post("/api/chapter/{chapter_id}/redownload")
async def redownload_chapter(chapter_id: int, db: Session = Depends(get_db)):
    """Mark a chapter for re-download."""
    chapter = db.query(Chapter).filter(Chapter.id == chapter_id).first()
    if not chapter:
        raise HTTPException(status_code=404, detail="Chapter not found")

    chapter.status = 'pending'
    # Optional: Reset local path if you want to force fresh logic,
    # but keeping it allows overwriting the same file.

    db.commit()
    return {"message": "Chapter queued for re-download"}

@app.get("/story/{story_id}", response_class=HTMLResponse)
async def story_details(story_id: int, request: Request, db: Session = Depends(get_db)):
    """Render story details page."""
    story = db.query(Story).filter(Story.id == story_id).first()
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")

    chapters = db.query(Chapter).filter(Chapter.story_id == story_id).order_by(Chapter.volume_number, Chapter.index).all()

    # Identify available volumes
    volume_numbers = sorted(list(set(c.volume_number for c in chapters if c.volume_number is not None)))
    if not volume_numbers and chapters:
        volume_numbers = [1]

    # Group chapters by volume
    grouped_volumes = {}
    for chapter in chapters:
        v_num = chapter.volume_number if chapter.volume_number is not None else 1
        if v_num not in grouped_volumes:
            grouped_volumes[v_num] = {
                'number': v_num,
                'title': chapter.volume_title or f"Volume {v_num}",
                'chapters': [],
                'downloaded_count': 0,
                'failed_count': 0,
                'unlocked_count': 0
            }
        # Update title if it was missing but found later (though usually consistent within volume)
        if not grouped_volumes[v_num]['title'] or grouped_volumes[v_num]['title'].startswith("Volume "):
             if chapter.volume_title:
                 grouped_volumes[v_num]['title'] = chapter.volume_title

        grouped_volumes[v_num]['chapters'].append(chapter)

        # Update volume stats
        if chapter.status == 'downloaded':
            grouped_volumes[v_num]['downloaded_count'] += 1
        elif chapter.status == 'failed':
            grouped_volumes[v_num]['failed_count'] += 1

        if chapter.status != 'locked':
            grouped_volumes[v_num]['unlocked_count'] += 1

    # Sort volumes
    volumes = sorted(grouped_volumes.values(), key=lambda x: x['number'])

    # Sort chapters within volumes
    for vol in volumes:
        vol['chapters'].sort(key=lambda c: c.index if c.index is not None else 0)

    stats = {
        'total_volumes': len(volumes),
        'total_chapters': sum(1 for c in chapters if c.status != 'locked'),
        'downloaded_chapters': sum(1 for c in chapters if c.status == 'downloaded'),
        'failed_chapters': sum(1 for c in chapters if c.status == 'failed')
    }

    # Get all profiles
    profiles = db.query(EbookProfile).all()

    # Check for email notifications
    email_targets_count = db.query(NotificationSettings).filter(
        NotificationSettings.kind == 'email',
        NotificationSettings.enabled == True
    ).count()
    has_email_notifications = email_targets_count > 0

    # Compute adaptive polling policy for display
    pub_dates = [c.published_date for c in chapters if c.published_date is not None]
    latest_pub_date = max(pub_dates) if pub_dates else None
    polling_policy = get_story_polling_policy(story, latest_chapter_date=latest_pub_date)

    db_source_names = {s.key.strip().lower(): s.name for s in db.query(Source).all() if s.key}
    story_source = resolve_story_source_info(story, db_source_names)

    return templates.TemplateResponse(request=request, name="story_details.html", context={
        "request": request,
        "story": story,
        "story_source": story_source,
        "chapters": chapters,
        "volumes": volumes,
        "stats": stats,
        "profiles": profiles,
        "has_email_notifications": has_email_notifications,
        "polling_policy": polling_policy,
    })

@app.post("/api/compile/{story_id}/{volume_number:int}")
async def compile_volume(story_id: int, volume_number: int):
    """Compile a volume into an EPUB."""
    try:
        builder = EbookBuilder()
        output_path = builder.compile_volume(story_id, volume_number)

        if not output_path or not os.path.exists(output_path):
             raise HTTPException(status_code=500, detail="Failed to create ebook file")

        filename = os.path.basename(output_path)
        return FileResponse(output_path, media_type='application/epub+zip', filename=filename)

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Compile error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/compile/{story_id}/full")
async def compile_full_story(story_id: int):
    """Compile the full story into an EPUB."""
    try:
        builder = EbookBuilder()
        output_path = builder.compile_full_story(story_id)

        if not output_path or not os.path.exists(output_path):
             raise HTTPException(status_code=500, detail="Failed to create ebook file")

        filename = os.path.basename(output_path)
        return FileResponse(output_path, media_type='application/epub+zip', filename=filename)

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Compile full story error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/compile/{story_id}/custom")
async def compile_custom_story(story_id: int, request: CustomCompileRequest):
    """Compile a custom selection of chapters."""
    try:
        builder = EbookBuilder()
        output_path = builder.compile_filtered(story_id, request.chapter_ids)

        if not output_path or not os.path.exists(output_path):
             raise HTTPException(status_code=500, detail="Failed to create ebook file")

        filename = os.path.basename(output_path)
        return FileResponse(output_path, media_type='application/epub+zip', filename=filename)

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Compile custom story error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/email/{story_id}/{volume_number:int}")
async def email_volume(story_id: int, volume_number: int, db: Session = Depends(get_db)):
    """Compile and email a volume."""
    try:
        # Check for enabled email notifications
        email_targets = db.query(NotificationSettings).filter(
            NotificationSettings.kind == 'email',
            NotificationSettings.enabled == True
        ).all()

        if not email_targets:
            raise HTTPException(status_code=400, detail="No enabled email notifications found.")

        if not config_manager.get('smtp_host'):
             raise HTTPException(status_code=400, detail="SMTP settings are not configured. Please check Settings > Notifications.")

        builder = EbookBuilder()
        output_path = builder.compile_volume(story_id, volume_number)

        if not output_path or not os.path.exists(output_path):
             raise HTTPException(status_code=500, detail="Failed to create ebook file")

        nm = NotificationManager()
        story = db.query(Story).filter(Story.id == story_id).first()
        story_title = story.title if story else "Unknown Story"
        subject = f"Ebook: {story_title} - Volume {volume_number}"

        body_with_file = f"Attached is the compiled ebook for {story_title}, Volume {volume_number}."
        body_without_file = f"The compiled ebook for {story_title}, Volume {volume_number} has been created and sent to your other devices."

        # Filter targets
        targets_with_attach = [t for t in email_targets if t.attach_file]
        targets_without_attach = [t for t in email_targets if not t.attach_file]

        # If no one is explicitly set to receive files, then everyone receives the file (fallback)
        send_file_to_all_others = len(targets_with_attach) == 0

        sent_count = 0

        # 1. Targets explicitly requesting files
        for target in targets_with_attach:
            nm.send_email(target.target, subject, body_with_file, str(output_path))
            sent_count += 1

        # 2. Targets NOT requesting files
        for target in targets_without_attach:
            if send_file_to_all_others:
                # Fallback: Send file anyway because no one else is getting it
                nm.send_email(target.target, subject, body_with_file, str(output_path))
            else:
                # Send notification only
                nm.send_email(target.target, subject, body_without_file, None)
            sent_count += 1

        return {"message": f"Ebook sent to {sent_count} recipients."}

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Email volume error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/email/{story_id}/full")
async def email_full_story(story_id: int, db: Session = Depends(get_db)):
    """Compile and email the full story."""
    try:
        # Check for enabled email notifications
        email_targets = db.query(NotificationSettings).filter(
            NotificationSettings.kind == 'email',
            NotificationSettings.enabled == True
        ).all()

        if not email_targets:
            raise HTTPException(status_code=400, detail="No enabled email notifications found.")

        if not config_manager.get('smtp_host'):
             raise HTTPException(status_code=400, detail="SMTP settings are not configured. Please check Settings > Notifications.")

        builder = EbookBuilder()
        output_path = builder.compile_full_story(story_id)

        if not output_path or not os.path.exists(output_path):
             raise HTTPException(status_code=500, detail="Failed to create ebook file")

        nm = NotificationManager()
        story = db.query(Story).filter(Story.id == story_id).first()
        story_title = story.title if story else "Unknown Story"
        subject = f"Ebook: {story_title} - Full Story"

        body_with_file = f"Attached is the compiled ebook for the full story: {story_title}."
        body_without_file = f"The compiled ebook for the full story: {story_title} has been created and sent to your other devices."

        # Filter targets
        targets_with_attach = [t for t in email_targets if t.attach_file]
        targets_without_attach = [t for t in email_targets if not t.attach_file]

        # If no one is explicitly set to receive files, then everyone receives the file (fallback)
        send_file_to_all_others = len(targets_with_attach) == 0

        sent_count = 0

        # 1. Targets explicitly requesting files
        for target in targets_with_attach:
            nm.send_email(target.target, subject, body_with_file, str(output_path))
            sent_count += 1

        # 2. Targets NOT requesting files
        for target in targets_without_attach:
            if send_file_to_all_others:
                # Fallback: Send file anyway because no one else is getting it
                nm.send_email(target.target, subject, body_with_file, str(output_path))
            else:
                # Send notification only
                nm.send_email(target.target, subject, body_without_file, None)
            sent_count += 1

        return {"message": f"Ebook sent to {sent_count} recipients."}

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Email full story error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/email/{story_id}/custom")
async def email_custom_story(story_id: int, request: CustomCompileRequest, db: Session = Depends(get_db)):
    """Compile and email a custom selection of chapters."""
    try:
        # Check for enabled email notifications
        email_targets = db.query(NotificationSettings).filter(
            NotificationSettings.kind == 'email',
            NotificationSettings.enabled == True
        ).all()

        if not email_targets:
            raise HTTPException(status_code=400, detail="No enabled email notifications found.")

        if not config_manager.get('smtp_host'):
             raise HTTPException(status_code=400, detail="SMTP settings are not configured. Please check Settings > Notifications.")

        builder = EbookBuilder()
        output_path = builder.compile_filtered(story_id, request.chapter_ids)

        if not output_path or not os.path.exists(output_path):
             raise HTTPException(status_code=500, detail="Failed to create ebook file")

        nm = NotificationManager()
        story = db.query(Story).filter(Story.id == story_id).first()
        story_title = story.title if story else "Unknown Story"
        subject = f"Ebook: {story_title} - Custom Selection"

        body_with_file = f"Attached is the compiled ebook for {story_title} (Custom Selection)."
        body_without_file = f"The compiled ebook for {story_title} (Custom Selection) has been created and sent to your other devices."

        # Filter targets
        targets_with_attach = [t for t in email_targets if t.attach_file]
        targets_without_attach = [t for t in email_targets if not t.attach_file]

        # If no one is explicitly set to receive files, then everyone receives the file (fallback)
        send_file_to_all_others = len(targets_with_attach) == 0

        sent_count = 0

        # 1. Targets explicitly requesting files
        for target in targets_with_attach:
            nm.send_email(target.target, subject, body_with_file, str(output_path))
            sent_count += 1

        # 2. Targets NOT requesting files
        for target in targets_without_attach:
            if send_file_to_all_others:
                # Fallback: Send file anyway because no one else is getting it
                nm.send_email(target.target, subject, body_with_file, str(output_path))
            else:
                # Send notification only
                nm.send_email(target.target, subject, body_without_file, None)
            sent_count += 1

        return {"message": f"Ebook sent to {sent_count} recipients."}

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException as e:
        raise e
    except Exception as e:
        logger.error(f"Email custom story error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/profiles", response_model=List[ProfileResponse])
async def get_profiles(db: Session = Depends(get_db)):
    """Get all profiles."""
    profiles = db.query(EbookProfile).all()
    return profiles

@app.post("/api/profiles", response_model=ProfileResponse)
async def create_profile(profile: ProfileCreate, db: Session = Depends(get_db)):
    """Create a new profile."""
    # Check if name exists
    existing = db.query(EbookProfile).filter(EbookProfile.name == profile.name).first()
    if existing:
        raise HTTPException(status_code=400, detail="Profile with this name already exists")

    new_profile = EbookProfile(
        name=profile.name,
        description=profile.description,
        css=profile.css,
        output_format=profile.output_format,
        pdf_page_size=profile.pdf_page_size
    )
    db.add(new_profile)
    db.commit()
    db.refresh(new_profile)
    return new_profile

@app.put("/api/profiles/{profile_id}", response_model=ProfileResponse)
async def update_profile(profile_id: int, profile: ProfileUpdate, db: Session = Depends(get_db)):
    """Update a profile."""
    db_profile = db.query(EbookProfile).filter(EbookProfile.id == profile_id).first()
    if not db_profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    if profile.name:
        # Check uniqueness if name changed
        if profile.name != db_profile.name:
             existing = db.query(EbookProfile).filter(EbookProfile.name == profile.name).first()
             if existing:
                 raise HTTPException(status_code=400, detail="Profile with this name already exists")
        db_profile.name = profile.name

    if profile.description is not None:
        db_profile.description = profile.description
    if profile.css is not None:
        db_profile.css = profile.css
    if profile.output_format is not None:
        db_profile.output_format = profile.output_format
    if profile.pdf_page_size is not None:
        db_profile.pdf_page_size = profile.pdf_page_size

    db.commit()
    return db_profile

@app.delete("/api/profiles/{profile_id}")
async def delete_profile(profile_id: int, db: Session = Depends(get_db)):
    """Delete a profile."""
    # Prevent deleting default profile (id=1)
    if profile_id == 1:
        raise HTTPException(status_code=400, detail="Cannot delete the default profile")

    db_profile = db.query(EbookProfile).filter(EbookProfile.id == profile_id).first()
    if not db_profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    # Check if used by stories
    used_count = db.query(Story).filter(Story.profile_id == profile_id).count()
    if used_count > 0:
        raise HTTPException(status_code=400, detail=f"Cannot delete profile because it is used by {used_count} stories")

    db.delete(db_profile)
    db.commit()
    return {"message": "Profile deleted"}

@app.post("/api/story/{story_id}/set_profile")
async def set_story_profile(story_id: int, request: SetProfileRequest, db: Session = Depends(get_db)):
    """Assign a profile to a story."""
    story = db.query(Story).filter(Story.id == story_id).first()
    if not story:
        raise HTTPException(status_code=404, detail="Story not found")

    profile = db.query(EbookProfile).filter(EbookProfile.id == request.profile_id).first()
    if not profile:
        raise HTTPException(status_code=404, detail="Profile not found")

    story.profile_id = request.profile_id
    db.commit()
    return {"message": f"Profile set to {profile.name}"}

# Notification API Endpoints

@app.get("/api/notifications/settings")
async def get_notification_settings(db: Session = Depends(get_db)):
    """Get all notification settings and SMTP config."""
    targets = db.query(NotificationSettings).all()

    smtp_config = {
        "smtp_host": config_manager.get("smtp_host", ""),
        "smtp_port": int(config_manager.get("smtp_port", 587)),
        "smtp_user": config_manager.get("smtp_user", ""),
        "smtp_password": config_manager.get("smtp_password", ""),
        "smtp_from_email": config_manager.get("smtp_from_email", "")
    }

    return {
        "targets": [NotificationResponse.model_validate(t) for t in targets],
        "smtp": smtp_config
    }

@app.post("/api/notifications/smtp")
async def update_smtp_settings(settings: SmtpSettingsRequest):
    """Update SMTP configuration."""
    try:
        config_manager.set("smtp_host", settings.smtp_host)
        config_manager.set("smtp_port", settings.smtp_port)
        config_manager.set("smtp_user", settings.smtp_user)
        config_manager.set("smtp_password", settings.smtp_password)
        config_manager.set("smtp_from_email", settings.smtp_from_email)
        return {"message": "SMTP settings updated"}
    except Exception as e:
        logger.error(f"Error updating SMTP settings: {e}")
        raise HTTPException(status_code=500, detail="Failed to update SMTP settings")

@app.post("/api/notifications/targets", response_model=NotificationResponse)
async def create_notification_target(target: NotificationCreate, db: Session = Depends(get_db)):
    """Create a new notification target."""
    new_target = NotificationSettings(
        name=target.name,
        kind=target.kind,
        target=target.target,
        events=target.events,
        attach_file=target.attach_file,
        enabled=target.enabled
    )
    db.add(new_target)
    db.commit()
    db.refresh(new_target)
    return new_target

@app.put("/api/notifications/targets/{target_id}", response_model=NotificationResponse)
async def update_notification_target(target_id: int, target: NotificationUpdate, db: Session = Depends(get_db)):
    """Update a notification target."""
    db_target = db.query(NotificationSettings).filter(NotificationSettings.id == target_id).first()
    if not db_target:
        raise HTTPException(status_code=404, detail="Target not found")

    if target.name is not None:
        db_target.name = target.name
    if target.kind is not None:
        db_target.kind = target.kind
    if target.target is not None:
        db_target.target = target.target
    if target.events is not None:
        db_target.events = target.events
    if target.attach_file is not None:
        db_target.attach_file = target.attach_file
    if target.enabled is not None:
        db_target.enabled = target.enabled

    db.commit()
    return db_target

@app.delete("/api/notifications/targets/{target_id}")
async def delete_notification_target(target_id: int, db: Session = Depends(get_db)):
    """Delete a notification target."""
    db_target = db.query(NotificationSettings).filter(NotificationSettings.id == target_id).first()
    if not db_target:
        raise HTTPException(status_code=404, detail="Target not found")

    db.delete(db_target)
    db.commit()
    return {"message": "Target deleted"}

@app.post("/api/notifications/test")
async def test_notification(request: TestNotificationRequest):
    """Send a test notification."""
    nm = NotificationManager()
    try:
        if request.kind == 'email':
            nm.send_email(request.target, "Scrollarr Test", "This is a test notification from Scrollarr.")
        elif request.kind == 'webhook':
            nm.send_webhook(request.target, "This is a test notification from Scrollarr.", {"source": "test"})
        else:
            raise HTTPException(status_code=400, detail="Invalid kind")

        return {"message": "Test notification sent"}
    except Exception as e:
        logger.error(f"Test notification failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/import", response_class=HTMLResponse)
async def import_page(request: Request):
    """Render the import page."""
    return templates.TemplateResponse(request=request, name="import.html", context={"request": request})


@app.get("/clip", response_class=HTMLResponse)
async def clip_popup_page(request: Request):
    """Lightweight receiver page for the Send to Scrollarr browser bookmarklet popup fallback."""
    return templates.TemplateResponse(request=request, name="clip.html", context={"request": request})


class ClipRequest(BaseModel):
    url: str
    html: str
    story_id: Optional[int] = None
    story_url: Optional[str] = None
    story_title: Optional[str] = None
    author: Optional[str] = None
    chapter_title: Optional[str] = None
    profile_id: Optional[int] = None


@app.options("/api/clip")
async def clip_preflight(request: Request):
    """CORS preflight handler for the Send to Scrollarr browser bookmarklet."""
    return Response(status_code=204, headers=_cors_headers_for_clip(request))


@app.post("/api/clip")
async def clip_page_endpoint(clip_req: ClipRequest, request: Request):
    """Ingest a single story or chapter page sent directly from the user's browser."""
    cors_headers = _cors_headers_for_clip(request)
    if not story_manager:
        return JSONResponse(
            status_code=500,
            content={"detail": "StoryManager not initialized"},
            headers=cors_headers,
        )
    try:
        result = story_manager.clip_page(
            url=clip_req.url,
            html_content=clip_req.html,
            story_id=clip_req.story_id,
            story_url=clip_req.story_url,
            story_title=clip_req.story_title,
            author=clip_req.author,
            chapter_title=clip_req.chapter_title,
            profile_id=clip_req.profile_id,
        )
        return JSONResponse(content=result, headers=cors_headers)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)}, headers=cors_headers)
    except RuntimeError as e:
        return JSONResponse(status_code=422, content={"detail": str(e)}, headers=cors_headers)
    except Exception as e:
        logger.error(f"Clip error: {e}")
        return JSONResponse(status_code=500, content={"detail": str(e)}, headers=cors_headers)

class ScanRequest(BaseModel):
    path: str

@app.post("/api/import/scan")
async def scan_import(request: ScanRequest):
    """Scan directory for importable files."""
    if not import_manager:
         raise HTTPException(status_code=500, detail="ImportManager not initialized")
    try:
        results = import_manager.scan_directory(request.path)
        # Mark as not temporary
        for r in results:
            r['is_temp'] = False
        return results
    except Exception as e:
        logger.error(f"Scan error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/import/upload")
async def upload_import(file: UploadFile = File(...)):
    """Handle uploaded file for import."""
    if not import_manager:
         raise HTTPException(status_code=500, detail="ImportManager not initialized")

    try:
        # Save to temp
        temp_dir = Path("temp_uploads")
        temp_dir.mkdir(exist_ok=True)
        # Generate safe unique filename
        ext = Path(file.filename).suffix
        unique_name = f"{uuid.uuid4()}{ext}"
        temp_path = temp_dir / unique_name

        with open(temp_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        metadata = import_manager.extract_metadata(temp_path)
        metadata['is_temp'] = True
        return [metadata] # Return as list to match scan format
    except Exception as e:
        logger.error(f"Upload error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

class ImportConfirmRequest(BaseModel):
    url: str
    source_path: Optional[str] = None
    copy_file: bool = False
    is_temp: bool = False

@app.post("/api/import/confirm")
async def confirm_import(request: ImportConfirmRequest):
    """Confirm and execute import."""
    if not import_manager:
         raise HTTPException(status_code=500, detail="ImportManager not initialized")

    try:
        story_id = import_manager.import_story(
            request.url,
            request.source_path,
            request.copy_file,
            delete_source=request.is_temp
        )
        return {"message": "Import successful", "story_id": story_id}
    except Exception as e:
        logger.error(f"Import execution error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/migration/check")
async def check_migration(db: Session = Depends(get_db)):
    """Check if library migration is needed."""
    stories_count = db.query(Story).count()
    if stories_count == 0:
        return {"migration_needed": False}

    old_path = config_manager.get('download_path', 'verification_downloads')
    if os.path.exists(old_path):
        import glob
        # Check for directories starting with a digit (ID)
        candidates = glob.glob(os.path.join(old_path, "[0-9]*_*"))
        if candidates:
            return {"migration_needed": True}

    return {"migration_needed": False}

@app.post("/api/migration/start")
def start_migration(db: Session = Depends(get_db)):
    """Start library migration."""
    try:
        # Pause background jobs to prevent conflicts
        if job_manager:
            job_manager.pause()

        stories = db.query(Story).all()
        lm = LibraryManager()
        success = 0
        total = len(stories)

        for story in stories:
            if lm.migrate_story(db, story):
                success += 1

        return {"message": f"Migrated {success}/{total} stories successfully."}
    finally:
        # Resume background jobs
        if job_manager:
            job_manager.resume()
