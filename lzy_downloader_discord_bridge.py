import os
import re
import asyncio
import json
import socket
import sys
import time
import subprocess
import atexit
import logging
import math
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
import requests
import discord
from discord import app_commands
from aiohttp import web
from dotenv import load_dotenv
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse
from typing import Optional, Callable, Awaitable, Any, Dict, List, Set, Tuple

APP_VERSION: str = "1.2.9"
GATEWAY_RECOVERY_TIMEOUT_SECONDS: int = 120
LZYDOWNLOADER_URL: str = "https://github.com/vincentwetzel/lzy-downloader"
DISCORD_BRIDGE_URL: str = "https://github.com/vincentwetzel/lzy-downloader-discord-bot"
DISCORD_BRIDGE_SETUP_URL: str = f"{DISCORD_BRIDGE_URL}#installation"

SETUP_GUIDANCE_MESSAGE: str = (
    "**Set up LzyDownloader with your own Discord bot:**\n"
    f"1. Install LzyDownloader: <{LZYDOWNLOADER_URL}>\n"
    "2. Create your own Discord bot and invite it with the `bot` and "
    "`applications.commands` scopes.\n"
    f"3. Follow the bridge setup guide: <{DISCORD_BRIDGE_SETUP_URL}>"
)
UNAUTHORIZED_MESSAGE: str = (
    "❌ Unauthorized. This bot is configured for its owner only.\n\n"
    f"{SETUP_GUIDANCE_MESSAGE}"
)
ONLINE_MESSAGE: str = (
    "🟢 **LzyDownloader Discord Bridge is now online!**"
)
DOWNLOADS_FINISHED_MESSAGE: str = "✅ **All downloads are finished!**"

# Load the Discord token from the .env file located in the script's directory
script_dir = os.path.dirname(os.path.abspath(__file__))
env_path = os.path.join(script_dir, '.env')
# The Windows launcher checks this marker before restarting an exited bridge.
STOP_MARKER_PATH = os.path.join(script_dir, 'lzy_downloader_discord_bridge.stop')

# The normal launcher uses pythonw, so console output is unavailable in the
# background. Keep bridge, library, and uncaught-exception diagnostics in a
# bounded file beside this script.
LOG_PATH = os.path.join(script_dir, 'bot.log')

class TimestampedRotatingFileHandler(RotatingFileHandler):
    """Rotate by size and give archived files an unambiguous timestamp."""
    def doRollover(self) -> None:
        if self.stream:
            self.stream.close()

        timestamp = time.strftime('%Y-%m-%d_%H-%M-%S')
        archive_path = os.path.join(script_dir, f'bot_{timestamp}.log')
        suffix = 1
        while os.path.exists(archive_path):
            archive_path = os.path.join(script_dir, f'bot_{timestamp}_{suffix}.log')
            suffix += 1
        if os.path.exists(self.baseFilename):
            os.replace(self.baseFilename, archive_path)

        self.stream = self._open()
        archived_logs = sorted(
            (os.path.join(script_dir, name) for name in os.listdir(script_dir)
             if name.startswith('bot_') and name.endswith('.log')),
            key=os.path.getmtime,
            reverse=True,
        )
        for old_log in archived_logs[self.backupCount:]:
            try:
                os.remove(old_log)
            except OSError:
                pass

logger = logging.getLogger('lzy_downloader_discord_bridge')
logger.setLevel(logging.INFO)
file_handler = TimestampedRotatingFileHandler(LOG_PATH, maxBytes=10 * 1024 * 1024,
                                               backupCount=5, encoding='utf-8')
file_handler.setFormatter(logging.Formatter(
    '%(asctime)s %(levelname)s [%(name)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S'))
logger.addHandler(file_handler)

if sys.__stderr__ is not None:
    console_handler = logging.StreamHandler(sys.__stderr__)
    console_handler.setFormatter(logging.Formatter('%(levelname)s: %(message)s'))
    logger.addHandler(console_handler)

for library_name in ('discord', 'aiohttp', 'asyncio'):
    library_logger = logging.getLogger(library_name)
    library_logger.setLevel(logging.INFO)
    library_logger.addHandler(file_handler)

def log_uncaught_exception(exc_type: type[BaseException], exc_value: BaseException,
                           exc_traceback: Any) -> None:
    """Write an uncaught exception before the background process exits."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc_value, exc_traceback)
        return
    logger.critical('Uncaught exception', exc_info=(exc_type, exc_value, exc_traceback))

sys.excepthook = log_uncaught_exception
logger.info('Bridge logging initialized.')

class _LoggingOutput:
    """Route legacy print output through the rotating logger."""
    def __init__(self, level: int) -> None:
        self.level = level
        self.buffer = ''

    def write(self, text: str) -> int:
        self.buffer += text
        while '\n' in self.buffer:
            line, self.buffer = self.buffer.split('\n', 1)
            if line:
                logger.log(self.level, line)
        return len(text)

    def flush(self) -> None:
        if self.buffer:
            logger.log(self.level, self.buffer)
            self.buffer = ''

sys.stdout = _LoggingOutput(logging.INFO)
sys.stderr = _LoggingOutput(logging.ERROR)
load_dotenv(dotenv_path=env_path)
TOKEN: Optional[str] = os.getenv('DISCORD_BOT_TOKEN')
AUTHORIZED_USER_ID: Optional[str] = os.getenv('AUTHORIZED_USER_ID')

# LzyDownloader Local API Settings
DEFAULT_API_PORT: int = 8765
BACKUP_ARCHIVE_RETENTION: int = 2
DISCORD_MESSAGE_HISTORY_LIMIT: int = 100
DISCORD_MESSAGE_STATE_FILENAME: str = "discord_message_state.json"
PENDING_WEBHOOK_LIMIT: int = 256

# Load from .env
LZY_EXECUTABLE_PATH: Optional[str] = os.getenv('LZY_EXECUTABLE_PATH')

# Pre-compiled regexes for high-frequency webhook parsing
YOUTUBE_ID_REGEX = re.compile(r"(?:youtu\.be/|v=|/shorts/|/live/)([0-9A-Za-z_-]{11})(?:\?|&|/|$)")
HTTP_URL_REGEX = re.compile(r"https?://[^\s<>\"']+", re.IGNORECASE)
MARKDOWN_LINK_URL_REGEX = re.compile(r"\]\((https?://[^\s)]+)\)", re.IGNORECASE)
NORMALIZE_URL_REGEX = re.compile(r"^https?://(www\.)?")
QUEUE_POSITION_REGEX = re.compile(r"\s*\(Position:?\s*\d+\)", re.IGNORECASE)
TERMINAL_WEBHOOK_STATUSES = frozenset({
    # The C++ worker reports "Complete" when yt-dlp has finished its stream
    # work, but finalization (metadata, verification, sorting, and moving) is
    # still pending.  Only the manager's "Completed" event is terminal for a
    # webhook job.
    "completed", "failed", "stopped", "cancelled", "canceled", "error",
})
RECOVERY_MESSAGE_PREFIXES = (
    "⏳ **Downloading:**",
    "⏳ **Starting download:**",
    "⏳ **Starting audio download:**",
    "🔄 **Resuming progress tracking:**",
    "🔄 **Retrying failed recovery job:**",
    "⏳ **Missed offline request detected. Starting download:**",
)

# Local filesystem paths must never be echoed into Discord messages. Keep URL
# paths intact while covering both native Windows and POSIX absolute paths.
WINDOWS_ABSOLUTE_PATH_REGEX = re.compile(
    r'(?i)(?<![\w])(?:[A-Z]:[\\/]|\\\\)'
    r'(?:[^\\/:*?"<>|\r\n]+[\\/])*[^\\/:*?"<>|\r\n]*'
)
QUOTED_POSIX_ABSOLUTE_PATH_REGEX = re.compile(
    r'''(?P<quote>["'])/(?!/)[^"'<>|\r\n]+(?P=quote)'''
)
DOUBLE_SLASH_POSIX_ABSOLUTE_PATH_REGEX = re.compile(
    r'''(?<![\w:])//(?!/)[^\r\n"'<>|,;!?()[\]{}]+'''
)
POSIX_ABSOLUTE_PATH_REGEX = re.compile(
    r'''(?<![\w/:])/(?!/)[^\r\n"'<>|,;!?()[\]{}]+'''
)
FILE_URI_PATH_REGEX = re.compile(
    r'''(?i)\bfile://(?:localhost)?/(?!/)[^\r\n"'<>|,;!?()[\]{}]+'''
)

# These parameters are commonly added by share links, campaigns, or referral
# layers and do not identify a different media resource. The identity helper
# deliberately operates on URL structure only; it has no extractor/domain
# branches. Content selectors such as `id`, `v`, `index`, and `playlist` are
# retained because they can change the requested resource.
GENERIC_TRACKING_QUERY_KEYS = {
    "fbclid", "gclid", "dclid", "msclkid", "si", "feature", "pp", "is"
}


def download_identity(url: str) -> str:
    """Returns a stable, extractor-independent identity for a download URL."""
    value = str(url or "").strip()
    parsed = urlparse(value)
    if not parsed.scheme or not parsed.netloc:
        return value.rstrip("/")

    host = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    netloc = host
    if port is not None and not ((parsed.scheme.lower() == "http" and port == 80)
                                or (parsed.scheme.lower() == "https" and port == 443)):
        netloc = f"{host}:{port}"

    path = parsed.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")

    kept_query = []
    for key, query_value in parse_qsl(parsed.query, keep_blank_values=True):
        key_lower = key.lower()
        if key_lower.startswith("utm_") or key_lower in GENERIC_TRACKING_QUERY_KEYS:
            continue
        kept_query.append((key_lower, query_value))
    kept_query.sort()

    return urlunparse((parsed.scheme.lower(), netloc, path, "", urlencode(kept_query), ""))


def redact_absolute_paths(value: Any) -> str:
    """Replace local absolute paths before text is sent to Discord."""
    redacted = str(value)
    redacted = FILE_URI_PATH_REGEX.sub("file://[local path redacted]", redacted)
    redacted = WINDOWS_ABSOLUTE_PATH_REGEX.sub("[local path redacted]", redacted)
    redacted = QUOTED_POSIX_ABSOLUTE_PATH_REGEX.sub("[local path redacted]", redacted)
    redacted = DOUBLE_SLASH_POSIX_ABSOLUTE_PATH_REGEX.sub("[local path redacted]", redacted)
    redacted = POSIX_ABSOLUTE_PATH_REGEX.sub("[local path redacted]", redacted)
    return redacted

# Global reference to prevent the socket from being garbage collected
_lock_socket: Optional[socket.socket] = None
_lzy_process: Optional[subprocess.Popen] = None

def request_supervised_stop() -> None:
    """Tell the detached Windows supervisor that the shutdown is intentional."""
    try:
        with open(STOP_MARKER_PATH, 'w', encoding='ascii') as marker:
            marker.write('stop\n')
        logger.info('Intentional shutdown marker written: %s', STOP_MARKER_PATH)
    except OSError as exc:
        logger.error('Unable to write shutdown marker %s: %s', STOP_MARKER_PATH, exc)

def enforce_single_instance() -> None:
    """Binds a local UDP socket to prevent multiple instances of the bot."""
    global _lock_socket
    _lock_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        _lock_socket.bind(('127.0.0.1', 48765))  # Arbitrary dedicated port for the lock
    except socket.error:
        print(
            "❌ Another instance of the LzyDownloader Discord Bridge "
            "is already running. Exiting."
        )
        sys.exit(1)

def cleanup_subprocess() -> None:
    """Release the launch handle without stopping the shared coordinator."""
    global _lzy_process
    if _lzy_process and _lzy_process.poll() is None:
        print("Leaving the shared LzyDownloader coordinator running.")
    _lzy_process = None

atexit.register(cleanup_subprocess)

def extract_url(text: str) -> str:
    """Extracts the first HTTP(S) URL from plain text or a shared Markdown link."""
    value = str(text or "")
    markdown_match = MARKDOWN_LINK_URL_REGEX.search(value)
    candidates = [markdown_match.group(1)] if markdown_match else []
    candidates.extend(
        match.group(0).split("](", 1)[0]
        for match in HTTP_URL_REGEX.finditer(value)
    )
    for candidate in candidates:
        candidate = candidate.rstrip(".,;!?")
        for closer, opener in ((")", "("), ("]", "["), ("}", "{")):
            while (
                candidate.endswith(closer)
                and candidate.count(closer) > candidate.count(opener)
            ):
                candidate = candidate[:-1]
        if is_valid_url(candidate):
            return candidate
    return ""


def is_valid_url(url: str) -> bool:
    """Validates that a string is a properly formatted HTTP/HTTPS URL."""
    try:
        result = urlparse(url)
        return (
            result.scheme.lower() in ('http', 'https')
            and bool(result.hostname)
            and not any(character.isspace() for character in url)
        )
    except Exception:
        return False

def create_progress_bar(progress: Any, length: int = 20) -> str:
    """Generates an ASCII progress bar for Discord messages."""
    try:
        if isinstance(progress, str):
            progress = progress.replace("%", "").strip()
        progress_val = float(progress)
    except (ValueError, TypeError):
        progress_val = 0.0
        
    progress_val = max(0.0, min(100.0, progress_val))
    filled_length = int(length * progress_val // 100)
    bar = '█' * filled_length + '░' * (length - filled_length)
    return f"`[{bar}] {progress_val:.1f}%`"

class LzyBot(discord.Client):
    def __init__(self) -> None:
        # Enable the message content intent so we can read DM text
        intents = discord.Intents.default()
        intents.message_content = True
        super().__init__(intents=intents)
        self.active_jobs: Dict[str, Dict[str, Any]] = {}
        self.tree = app_commands.CommandTree(self)
        
        # State encapsulated to the bot instance
        self.launch_lock: Optional[asyncio.Lock] = None
        self.jobs_lock: Optional[asyncio.Lock] = None
        self.recovery_lock: Optional[asyncio.Lock] = None
        self.active_job_count: int = 0
        self.startup_resume_started: bool = False
        self.gateway_disconnect_started_at: Optional[float] = None
        self.gateway_disconnect_event: Optional[asyncio.Event] = None
        self.gateway_watchdog_task: Optional[asyncio.Task] = None
        self.closing: bool = False
        self.startup_recovery_complete: bool = False
        self.pending_webhooks: Dict[str, Dict[str, Any]] = {}

    async def setup_hook(self) -> None:
        # Initialize locks within the active event loop
        self.launch_lock = asyncio.Lock()
        self.jobs_lock = asyncio.Lock()
        self.recovery_lock = asyncio.Lock()
        self.gateway_disconnect_event = asyncio.Event()
        self.gateway_watchdog_task = self.loop.create_task(
            self._watch_gateway_recovery()
        )

        # Sync the slash commands to Discord when the bot starts
        await self.tree.sync()
        
        # Start the local webhook server to listen for C++ push updates
        app = web.Application()
        app.router.add_post('/webhook', self.handle_webhook)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, '127.0.0.1', 8766)
        await site.start()
        print("Local webhook server listening on 127.0.0.1:8766")
        
        print("Bot is online and slash commands are synced!")

    async def _watch_gateway_recovery(self) -> None:
        """Exit so the launcher can restart us after a prolonged wake failure."""
        assert self.gateway_disconnect_event is not None
        while not self.closing:
            await self.gateway_disconnect_event.wait()
            if self.closing:
                return

            await asyncio.sleep(GATEWAY_RECOVERY_TIMEOUT_SECONDS)
            if (self.gateway_disconnect_event.is_set() and not self.closing
                    and self.gateway_disconnect_started_at is not None):
                elapsed = time.time() - self.gateway_disconnect_started_at
                if elapsed >= GATEWAY_RECOVERY_TIMEOUT_SECONDS:
                    logger.error(
                        "Discord gateway remained disconnected for %.1f seconds; "
                        "closing so the launcher can restart the bridge.", elapsed,
                    )
                    await self.close()
                    return

    async def handle_webhook(self, request: web.Request) -> web.Response:
        """Handles push updates from the C++ application."""
        try:
            data = await request.json()
            print(f"[Webhook IN] {data}")
        except Exception as e:
            print(f"[Webhook ERROR] Failed to parse JSON: {e}")
            return web.Response(status=400, text="Invalid JSON")

        return self._apply_webhook_data(data)

    def _apply_webhook_data(self, data: Dict[str, Any]) -> web.Response:
        """Applies one webhook payload, buffering startup events if necessary."""
            
        # Catch multiple common casing formats just in case
        job_key = data.get("job_id") or data.get("id") or data.get("jobId") or data.get("lzy_id")
        if not job_key:
            print("[Webhook ERROR] Rejected payload: Missing job ID.")
            return web.Response(status=400, text="Missing job_id in webhook payload")
        
        job_key = str(job_key)
        source_job_key = job_key
        
        if job_key not in self.active_jobs:
            # The C++ app might have expanded a URL and changed the job ID (e.g., PlaylistExpander).
            # Attempt to re-key the job using parent_id or fuzzy URL matching.
            webhook_parent = data.get("parent_id")
            webhook_url = data.get("url", "")
            found_key = None

            for existing_key, existing_data in self.active_jobs.items():
                if job_key in existing_data.get("_child_job_ids", set()):
                    found_key = existing_key
                    break

            if found_key is None and webhook_parent and str(webhook_parent) in self.active_jobs:
                found_key = str(webhook_parent)
            elif found_key is None and webhook_url:
                def normalize_url(u: str) -> str:
                    return NORMALIZE_URL_REGEX.sub("", u).rstrip("/")
                    
                incoming_norm = normalize_url(webhook_url)
                yt_id_incoming = None
                if "youtu" in webhook_url:
                    m = YOUTUBE_ID_REGEX.search(webhook_url)
                    if m:
                        yt_id_incoming = m.group(1)
                        
                for existing_key, existing_data in list(self.active_jobs.items()):
                    tracked_url = existing_data.get("url", "")
                    
                    if yt_id_incoming and "youtu" in tracked_url:
                        m2 = YOUTUBE_ID_REGEX.search(tracked_url)
                        if m2 and m2.group(1) == yt_id_incoming:
                            found_key = existing_key
                            break
                            
                    tracked_norm = normalize_url(tracked_url)
                    if tracked_norm and (tracked_norm in incoming_norm or incoming_norm in tracked_norm):
                        found_key = existing_key
                        break
            
            if found_key:
                print(f"[Webhook] Routing child ID {job_key} updates to parent job {found_key}")
                job_key = found_key
            else:
                if not self.startup_recovery_complete:
                    if len(self.pending_webhooks) >= PENDING_WEBHOOK_LIMIT:
                        self.pending_webhooks.pop(next(iter(self.pending_webhooks)))
                    self.pending_webhooks[job_key] = data
                    logger.info(
                        "Deferring webhook for untracked startup job %s until recovery finishes.",
                        job_key,
                    )
                    return web.Response(status=202, text="Webhook queued for startup recovery")
                print(f"[Webhook ERROR] Rejected payload: Job {job_key} not tracked by bridge.")
                return web.Response(status=404, text="Job not tracked by bridge")

        job_data = self.active_jobs[job_key]
        incoming_status = str(data.get("status") or "").lower().strip()
        has_explicit_parent = bool(data.get("parent_id")) and str(data.get("parent_id")) == job_key
        is_child_update = source_job_key != job_key
        child_job_ids = job_data.setdefault("_child_job_ids", set())

        # URL matching can associate a late terminal event from an old child
        # with a newly submitted request for the same URL. Only trust a child
        # terminal after we've seen that child become active, unless the
        # backend explicitly identifies its parent in this payload.
        if (is_child_update and incoming_status in TERMINAL_WEBHOOK_STATUSES
                and not has_explicit_parent and source_job_key not in child_job_ids):
            terminal_source_job_ids = job_data.setdefault(
                "_terminal_source_job_ids", set()
            )
            terminal_source_job_ids.add(source_job_key)
            logger.info(
                "Ignoring terminal webhook from unobserved child %s matched to Discord job %s by URL.",
                source_job_key,
                job_key,
            )
            return web.Response(text="OK")

        if is_child_update:
            child_job_ids.add(source_job_key)

        # A retry/re-download can replace a terminal child job while keeping
        # the same Discord parent.  Remember which backend child produced a
        # terminal event so that a new child UUID can revive the parent, while
        # late progress from the old child remains ignored.
        terminal_source_job_ids = job_data.setdefault(
            "_terminal_source_job_ids", set()
        )
        if source_job_key in terminal_source_job_ids:
            return web.Response(text="OK")

        # Webhooks are sent asynchronously by the C++ client.  A progress
        # request that was queued before the terminal request can therefore
        # arrive afterwards and regress a completed Discord message back to
        # "Downloading...".  Terminal state is monotonic for a job; discard
        # late non-terminal updates once completion/cancellation/failure has
        # been observed.
        if job_data.get("is_final") and incoming_status not in TERMINAL_WEBHOOK_STATUSES:
            # A different child ID for the same tracked parent is a retry or
            # explicit re-download, not a late event from the child that just
            # reached a terminal state.  Re-open the parent for that retry.
            # The source-ID guard above preserves terminal monotonicity for
            # delayed events from the old child.
            logger.info(
                "Reopening terminal Discord job %s for replacement child %s.",
                job_key,
                source_job_key,
            )
            job_data["is_final"] = False
            job_data["final_status"] = ""
            job_data["error"] = ""
        
        # Only update fields that are actually provided in this specific webhook payload
        if "status" in data and data["status"]:
            job_data["status_text"] = data["status"]
            
        if "queue_position" in data:
            job_data["queue_position"] = data["queue_position"]

        incoming_status = str(data.get("status") or job_data.get("status_text") or "").lower().strip()
        is_terminal_update = incoming_status in TERMINAL_WEBHOOK_STATUSES
        overall_progress = None
        if "overall_progress" in data and data["overall_progress"] is not None:
            try:
                candidate = float(data["overall_progress"])
                if math.isfinite(candidate) and 0.0 <= candidate <= 100.0:
                    previous = job_data.get("overall_progress")
                    if (not is_terminal_update and previous is not None
                            and candidate < float(previous)):
                        logger.debug(
                            "Ignoring regressive aggregate progress for %s: %.2f -> %.2f",
                            job_key, float(previous), candidate,
                        )
                        candidate = float(previous)
                    overall_progress = candidate
                    job_data["overall_progress"] = candidate
            except (TypeError, ValueError):
                logger.warning("Ignoring invalid overall_progress for webhook job %s", job_key)

        if "progress" in data and data["progress"] is not None:
            # Combined video/audio downloads report per-stream progress on
            # the ordinary field, which resets when yt-dlp switches streams.
            # Prefer the C++ aggregate for Discord while retaining the raw
            # field for single-stream and terminal updates.
            job_data["progress"] = (
                overall_progress if overall_progress is not None and not is_terminal_update
                else data["progress"]
            )

        if "speed" in data and data["speed"] is not None:
            job_data["speed"] = data["speed"]
            
        if "eta" in data and data["eta"] is not None:
            job_data["eta"] = data["eta"]
            
        if "title" in data and data["title"]:
            job_data["title"] = data["title"]
            
        current_status = str(job_data["status_text"]).lower()
        if current_status in TERMINAL_WEBHOOK_STATUSES:
            job_data["is_final"] = True
            job_data["final_status"] = current_status
            terminal_source_job_ids.add(source_job_key)

        if data.get("error"):
            job_data["error"] = str(data["error"])
            
        job_data["last_webhook_time"] = time.time()
            
        return web.Response(text="OK")

    async def find_recovery_messages(
        self,
        dm_channel: discord.abc.Messageable,
        items: List[Dict[str, Any]],
    ) -> Dict[int, List[discord.Message]]:
        """Fetches persisted status messages and migrates older messages from DM history."""
        try:
            history = [
                message async for message in dm_channel.history(
                    limit=DISCORD_MESSAGE_HISTORY_LIMIT
                )
            ]
        except Exception as error:
            logger.warning("Could not inspect Discord history for recovery: %s", error)
            history = []

        history_by_id = {
            int(message.id): message
            for message in history
            if getattr(message, "id", None) is not None
        }
        state = load_discord_message_state()
        bot_user_id = getattr(self.user, "id", None)
        result: Dict[int, List[discord.Message]] = {}
        used_message_ids: Set[int] = set()
        channel_cache: Dict[int, discord.abc.Messageable] = {}
        dm_channel_id = getattr(dm_channel, "id", None)
        if dm_channel_id is not None:
            channel_cache[int(dm_channel_id)] = dm_channel

        # Title matching is only safe when the title belongs to one recovery
        # item. Exact URLs and durable IDs remain safe even when titles repeat.
        title_owners: Dict[str, int] = {}
        for item in items:
            for title in backup_item_title_candidates(item):
                title_owners[title.casefold()] = title_owners.get(title.casefold(), 0) + 1

        for index, item in enumerate(items):
            url = str(item.get("url", ""))
            job_id = str(
                item.get("job_id") or item.get("id") or item.get("jobId")
                or item.get("lzy_id") or ""
            )
            matches: List[discord.Message] = []

            saved_entry = state.get(job_id)
            if not isinstance(saved_entry, dict):
                download_type = get_backup_item_download_type(item)
                candidates = [
                    entry for entry in state.values()
                    if isinstance(entry, dict)
                    and download_identity(str(entry.get("url", "")))
                    == download_identity(url)
                    and str(entry.get("download_type") or "video")
                    == download_type
                ]
                saved_entry = candidates[0] if len(candidates) == 1 else {}

            saved_references = (
                saved_entry.get("messages", [])
                if isinstance(saved_entry, dict) else []
            )
            if isinstance(saved_references, list):
                for reference in saved_references:
                    if not isinstance(reference, dict):
                        continue
                    channel_value = reference.get("channel_id")
                    message_value = reference.get("message_id")
                    if not isinstance(channel_value, (str, int)) or not isinstance(
                        message_value, (str, int)
                    ):
                        continue
                    try:
                        channel_id = int(channel_value)
                        message_id = int(message_value)
                    except (TypeError, ValueError):
                        continue
                    message = history_by_id.get(message_id)
                    saved_channel = channel_cache.get(channel_id)
                    if saved_channel is None:
                        try:
                            fetched_channel = await self.fetch_channel(channel_id)
                            if not isinstance(fetched_channel, discord.abc.Messageable):
                                continue
                            saved_channel = fetched_channel
                            channel_cache[channel_id] = saved_channel
                        except Exception as error:
                            logger.info(
                                "Could not fetch saved Discord channel %s: %s",
                                channel_id, error,
                            )
                            continue
                    if message is None:
                        try:
                            message = await saved_channel.fetch_message(message_id)
                        except Exception as error:
                            logger.info(
                                "Could not fetch saved Discord status message %s: %s",
                                message_id, error,
                            )
                            continue
                    if message.id not in used_message_ids:
                        matches.append(message)
                        used_message_ids.add(message.id)

            for message in history:
                message_id = getattr(message, "id", None)
                if not isinstance(message_id, int) or message_id in used_message_ids:
                    continue
                exact_url = bool(url and url in str(getattr(message, "content", "") or ""))
                title_match = any(
                    title_owners.get(title.casefold()) == 1
                    for title in backup_item_title_candidates(item)
                )
                if recovery_message_matches(
                    message, item, bot_user_id,
                    allow_title=title_match,
                ) and (exact_url or title_match):
                    matches.append(message)
                    used_message_ids.add(message_id)

            if matches:
                result[index] = matches
                if job_id:
                    remember_discord_messages(
                        job_id, url, get_backup_item_download_type(item), matches
                    )

        return result

    async def on_ready(self) -> None:
        self._mark_gateway_connected()
        print(f"Discord connection ready as {self.user}.")
        # Arm recovery tracking before missed-DM tasks can launch the worker.
        try:
            await resume_backed_up_downloads_on_startup()
        except Exception:
            logger.exception("Startup download recovery failed.")
        finally:
            self.startup_recovery_complete = True
            pending_webhooks = self.pending_webhooks
            self.pending_webhooks = {}
            for payload in pending_webhooks.values():
                self._apply_webhook_data(payload)

        if AUTHORIZED_USER_ID:
            try:
                user = await self.fetch_user(int(AUTHORIZED_USER_ID))
                await user.send(ONLINE_MESSAGE)

                # Check for missed DMs sent while the bot was offline
                dm_channel = await user.create_dm()
                messages = [m async for m in dm_channel.history(limit=20)]

                # Only bridge-owned jobs suppress an offline Discord request.
                # The coordinator backup also contains GUI-submitted jobs.
                resumed_urls = {
                    download_identity(entry.get("url", ""))
                    for entry in load_discord_owned_jobs().values()
                    if entry.get("url")
                }

                missed_msgs = []
                for i, msg in enumerate(messages):
                    if msg.author.id == int(AUTHORIZED_USER_ID):
                        content = extract_url(msg.content)
                        if is_valid_url(content):
                            # Skip if this URL is already slated to be resumed/tracked
                            content_identity = download_identity(content)
                            if content_identity in resumed_urls:
                                continue

                            # Check if the bot already replied to this specific request
                            # Since history is newest-to-oldest, newer messages are at indices < i
                            bot_replied = any(
                                (newer_msg.author == self.user and content in newer_msg.content)
                                for newer_msg in messages[:i]
                            )
                            if not bot_replied:
                                missed_msgs.append(msg)

                # Create closure-safe callbacks for our background task
                def create_callbacks(s_msg: discord.Message, chan: discord.abc.Messageable):
                    async def edit_callback(new_content: str) -> None:
                        await s_msg.edit(content=new_content)
                    async def send_callback(new_content: str) -> None:
                        await chan.send(new_content)
                    return edit_callback, send_callback

                # Process oldest missed messages first
                for msg in reversed(missed_msgs):
                    content = extract_url(msg.content)
                    sent_msg = await msg.channel.send(
                        f"⏳ **Missed offline request detected. Starting download:** <{content}>\n"
                        "*Running in background...*"
                    )
                    
                    edit_msg_cb, send_msg_cb = create_callbacks(sent_msg, msg.channel)
                    self.loop.create_task(
                        run_download_job(
                            content, edit_msg_cb, send_msg_cb,
                            status_messages=[sent_msg],
                        )
                    )

            except Exception as e:
                print(f"Failed to process startup DM or missed messages: {e}")

    async def on_resumed(self) -> None:
        """Logs successful gateway recovery after a network interruption or wake."""
        self._mark_gateway_connected()
        print("Discord gateway session resumed after interruption.")

    def _mark_gateway_connected(self) -> None:
        """Clears watchdog state whenever Discord has established a session."""
        self.gateway_disconnect_started_at = None
        if self.gateway_disconnect_event is not None:
            self.gateway_disconnect_event.clear()

    async def on_disconnect(self) -> None:
        """Logs gateway loss; discord.py will attempt its built-in reconnect."""
        if not self.closing and self.gateway_disconnect_started_at is None:
            self.gateway_disconnect_started_at = time.time()
            if self.gateway_disconnect_event is not None:
                self.gateway_disconnect_event.set()
        print("Discord gateway disconnected; waiting for automatic reconnect.")

    async def close(self) -> None:
        if self.closing:
            return
        self.closing = True
        if self.gateway_disconnect_event is not None:
            self.gateway_disconnect_event.clear()
        if AUTHORIZED_USER_ID:
            try:
                user = await self.fetch_user(int(AUTHORIZED_USER_ID))
                await user.send("🔴 **LzyDownloader Discord Bridge is now offline.**")
            except Exception as e:
                print(f"Failed to send shutdown DM: {e}")
        cleanup_subprocess()
        await super().close()

    async def on_message(self, message: discord.Message) -> None:
        # Ignore messages from bots or messages in guilds (servers)
        if message.author.bot or message.guild is not None:
            return

        # Strictly enforce authorization, while explaining how another user
        # can run a private bridge for their own LzyDownloader installation.
        if str(message.author.id) != AUTHORIZED_USER_ID:
            await message.channel.send(UNAUTHORIZED_MESSAGE)
            return

        content = message.content.strip()
        if content.lower() in ["ping", "/ping"]:
            await message.channel.send("🏓 Pong! LzyDownloader Discord Bridge is online.")
            return

        cancel_prefixes = ("cancel ", "/cancel ")
        if content.lower().startswith(cancel_prefixes):
            job_id = content.split(maxsplit=1)[1].strip()
            success, result = await cancel_tracked_job(job_id)
            if success:
                await message.channel.send(f"🛑 Cancellation requested for `{job_id}`.")
            else:
                safe_result = discord.utils.escape_markdown(result).replace("|", "\\|")
                await message.channel.send(f"❌ {safe_result}")
            return

        content = extract_url(content)
        if is_valid_url(content):
            sent_msg = await message.channel.send(
                f"⏳ **Starting download:** <{content}>\n"
                "*Running in background...*"
            )
            
            async def edit_msg(new_content: str) -> None:
                await sent_msg.edit(content=new_content)
                
            async def send_msg(new_content: str) -> None:
                await message.channel.send(new_content)
                
            self.loop.create_task(
                run_download_job(content, edit_msg, send_msg, status_messages=[sent_msg])
            )

client = LzyBot()


def cancel_job_request(job_id: str) -> Tuple[bool, str]:
    """Requests cancellation of a tracked job without starting a new worker."""
    api_key = get_lzy_api_key()
    if not api_key:
        return False, "Failed to read `api_token.txt`. The downloader may not be running."

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    proxies = {"http": "", "https": ""}
    try:
        response = requests.post(
            f"{get_lzy_api_base_url()}/cancel",
            json={"job_id": job_id},
            headers=headers,
            timeout=10,
            proxies=proxies,
        )
    except requests.exceptions.RequestException as error:
        return False, f"Failed to reach the LzyDownloader Local API: {error}"

    if response.status_code != 200:
        detail = response.text.strip()
        if len(detail) > 400:
            detail = detail[:397] + "..."
        return False, f"Local API rejected cancellation (HTTP {response.status_code}). {detail}".strip()

    return True, "Cancellation requested."


async def cancel_tracked_job(job_id: str) -> Tuple[bool, str]:
    """Cancels a job only when it is currently tracked by this bridge."""
    if job_id not in client.active_jobs:
        return False, "No active Discord download was found for that job ID. Use `/downloads` to list active jobs."
    return await asyncio.to_thread(cancel_job_request, job_id)

@client.tree.command(name="ping", description="Ping the bot to check its status")
async def ping(interaction: discord.Interaction) -> None:
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        await interaction.response.send_message(UNAUTHORIZED_MESSAGE, ephemeral=True)
        return
    await interaction.response.send_message("🏓 Pong! LzyDownloader Discord Bridge is online.")

@client.tree.command(name="stop", description="Gracefully shut down the Discord bot")
async def stop(interaction: discord.Interaction) -> None:
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        await interaction.response.send_message(UNAUTHORIZED_MESSAGE, ephemeral=True)
        return
    request_supervised_stop()
    await interaction.response.send_message("🛑 Shutting down the bot gracefully...")
    await client.close()

@client.tree.command(name="help", description="List all available commands")
async def help_cmd(interaction: discord.Interaction) -> None:
    commands = client.tree.get_commands()
    help_text = "**Available Commands:**\n"
    for cmd in commands:
        if isinstance(cmd, app_commands.Command):
            help_text += f"`/{cmd.name}` - {cmd.description}\n"

    help_text += f"\n{SETUP_GUIDANCE_MESSAGE}"
    await interaction.response.send_message(help_text, ephemeral=True)

@client.tree.command(name="download", description="Start a new download")
@app_commands.describe(url="The URL of the media to download")
async def download(interaction: discord.Interaction, url: str) -> None:
    await start_interaction_download(interaction, url, "video")


@client.tree.command(name="gallery", description="Download an image gallery")
@app_commands.describe(url="The URL of the gallery to download")
async def gallery(interaction: discord.Interaction, url: str) -> None:
    await start_interaction_download(interaction, url, "gallery")


async def start_interaction_download(
    interaction: discord.Interaction, url: str, download_type: str
) -> None:
    """Validate and track an explicitly typed slash-command download."""
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        await interaction.response.send_message(UNAUTHORIZED_MESSAGE, ephemeral=True)
        return
        
    url = extract_url(url)
    if not is_valid_url(url):
        await interaction.response.send_message(
            "❌ Invalid URL provided. Please provide a valid HTTP/HTTPS link.", 
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"⏳ **Starting {download_type} download:** <{url}>\n"
        "*Running in background...*"
    )
    sent_msg = await interaction.original_response()
    
    async def edit_msg(new_content: str) -> None:
        await sent_msg.edit(content=new_content)
            
    async def send_msg(new_content: str) -> None:
        if isinstance(interaction.channel, discord.abc.Messageable):
            if interaction.guild is not None:
                await interaction.channel.send(f"{interaction.user.mention} {new_content}")
            else:
                await interaction.channel.send(new_content)
            
    client.loop.create_task(
        run_download_job(
            url,
            edit_msg,
            send_msg,
            download_type=download_type,
            status_messages=[sent_msg],
        )
    )


async def cancel_job_autocomplete(
    interaction: discord.Interaction, current: str
) -> List[app_commands.Choice[str]]:
    """Offers active bridge job IDs to the Discord cancellation command."""
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        return []

    current_lower = current.lower()
    choices: List[app_commands.Choice[str]] = []
    for job_id, data in list(client.active_jobs.items()):
        title = str(data.get("title") or data.get("url") or "download")
        label = f"{title[:70]} — {job_id}"
        if current_lower and current_lower not in job_id.lower() and current_lower not in title.lower():
            continue
        choices.append(app_commands.Choice(name=label[:100], value=job_id))
        if len(choices) >= 25:
            break
    return choices


@client.tree.command(name="downloads", description="List active downloads and their job IDs")
async def downloads(interaction: discord.Interaction) -> None:
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        await interaction.response.send_message(UNAUTHORIZED_MESSAGE, ephemeral=True)
        return

    if not client.active_jobs:
        await interaction.response.send_message("No active downloads are currently tracked.", ephemeral=True)
        return

    lines = ["**Active downloads:**"]
    for job_id, data in list(client.active_jobs.items())[:20]:
        title = str(data.get("title") or data.get("url") or "Untitled download")
        title = discord.utils.escape_markdown(title[:100]).replace("|", "\\|")
        status = discord.utils.escape_markdown(str(data.get("status_text") or "Processing"))
        lines.append(f"• `{job_id}` — **{title}** ({status})")
    if len(client.active_jobs) > 20:
        lines.append(f"…and {len(client.active_jobs) - 20} more.")
    await interaction.response.send_message("\n".join(lines), ephemeral=True)


@client.tree.command(name="cancel", description="Cancel an active download")
@app_commands.describe(job_id="The job ID from /downloads")
@app_commands.autocomplete(job_id=cancel_job_autocomplete)
async def cancel(interaction: discord.Interaction, job_id: str) -> None:
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        await interaction.response.send_message(UNAUTHORIZED_MESSAGE, ephemeral=True)
        return

    job_id = job_id.strip()
    if not job_id:
        await interaction.response.send_message("❌ A job ID is required. Use `/downloads` first.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)
    success, message = await cancel_tracked_job(job_id)
    if success:
        await interaction.followup.send(f"🛑 Cancellation requested for `{job_id}`.", ephemeral=True)
    else:
        safe_message = discord.utils.escape_markdown(
            redact_absolute_paths(message)
        ).replace("|", "\\|")
        await interaction.followup.send(f"❌ {safe_message}", ephemeral=True)

@client.tree.command(name="audio", description="Start a new audio-only download")
@app_commands.describe(url="The URL of the media to download as audio")
async def audio(interaction: discord.Interaction, url: str) -> None:
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        await interaction.response.send_message(UNAUTHORIZED_MESSAGE, ephemeral=True)
        return
        
    url = extract_url(url)
    if not is_valid_url(url):
        await interaction.response.send_message(
            "❌ Invalid URL provided. Please provide a valid HTTP/HTTPS link.", 
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"⏳ **Starting audio download:** <{url}>\n"
        "*Running in background...*"
    )
    sent_msg = await interaction.original_response()
    
    async def edit_msg(new_content: str) -> None:
        await sent_msg.edit(content=new_content)
            
    async def send_msg(new_content: str) -> None:
        if isinstance(interaction.channel, discord.abc.Messageable):
            if interaction.guild is not None:
                await interaction.channel.send(f"{interaction.user.mention} {new_content}")
            else:
                await interaction.channel.send(new_content)
            
    client.loop.create_task(
        run_download_job(
            url, edit_msg, send_msg, download_type="audio",
            status_messages=[sent_msg],
        )
    )

@client.tree.command(name="clear_failed", description="Clear failed recovery jobs from the backup file")
async def clear_failed(interaction: discord.Interaction) -> None:
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        await interaction.response.send_message(UNAUTHORIZED_MESSAGE, ephemeral=True)
        return

    removed_count, kept_count, archive_path = clear_failed_backup_items()
    if removed_count == 0:
        await interaction.response.send_message(
            "No inactive Discord-owned recovery jobs were found in `downloads_backup.json`.",
            ephemeral=True
        )
        return

    message = (
        f"Cleared {removed_count} inactive job(s) from "
        "`downloads_backup.json`."
    )
    if kept_count:
        message += f"\nKept {kept_count} queued resumable job(s)."
    else:
        message += "\nNo queued resumable jobs remain."
    if archive_path:
        message += "\nThe previous backup was archived."

    await interaction.response.send_message(message, ephemeral=True)

@client.tree.command(name="retry_failed", description="Retry failed recovery jobs without restarting the bot")
async def retry_failed(interaction: discord.Interaction) -> None:
    if str(interaction.user.id) != AUTHORIZED_USER_ID:
        await interaction.response.send_message(UNAUTHORIZED_MESSAGE, ephemeral=True)
        return

    backup_items = load_download_backup_items()
    owned_jobs = load_discord_owned_jobs()
    retry_count = len(deduplicate_retry_items([
        item for item in backup_items
        if should_retry_backup_item(item)
        and is_discord_owned_backup_item(item, owned_jobs, backup_items)
    ]))
    if retry_count == 0:
        await interaction.response.send_message(
            "No failed or stopped Discord-owned recovery jobs were found in `downloads_backup.json`.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"Retrying {retry_count} failed/stopped recovery job(s). "
        "I will DM progress updates.",
        ephemeral=True
    )
    client.loop.create_task(
        resume_backed_up_downloads_on_startup(force=True, user=interaction.user)
    )

def get_lzy_api_key() -> Optional[str]:
    """Reads and validates the coordinator-wide Local API token.

    The legacy Server path remains a read-only fallback for a running older
    desktop build during upgrade, but all current launches use the root path.
    """
    coordinator_dir = get_lzy_data_dir()
    legacy_server_dir = get_lzy_server_data_dir()
    
    keys_to_try = []
    for d in [coordinator_dir, legacy_server_dir]:
        key_path = os.path.join(d, 'api_token.txt')
        if os.path.exists(key_path):
            try:
                with open(key_path, 'r', encoding='utf-8') as f:
                    val = f.read().strip()
                    if val:
                        keys_to_try.append(val)
            except OSError:
                pass
                
    if not keys_to_try:
        return None
        
    proxies = {"http": "", "https": ""}
    for key in keys_to_try:
        try:
            headers = {"Authorization": f"Bearer {key}"}
            res = requests.get(f"{get_lzy_api_base_url()}/status", headers=headers, timeout=1, proxies=proxies)
            if res.status_code == 200:
                return key
        except requests.exceptions.RequestException:
            pass
            
    return keys_to_try[0]


def get_lzy_data_dir() -> str:
    """Returns LzyDownloader's shared Qt app-local data directory."""
    if os.name == 'nt':
        app_data = os.getenv('LOCALAPPDATA')
        if app_data:
            data_root = Path(app_data)
        else:
            user_profile = os.getenv('USERPROFILE')
            data_root = (Path(user_profile) / 'AppData' / 'Local'
                         if user_profile else Path.home() / 'AppData' / 'Local')
    elif sys.platform == 'darwin':
        # Matches QStandardPaths::AppLocalDataLocation on macOS.
        data_root = Path.home() / 'Library' / 'Application Support'
    else:
        # QStandardPaths follows XDG_DATA_HOME on Linux. The XDG spec only
        # accepts an absolute value; ignore malformed relative overrides.
        xdg_data_home = os.getenv('XDG_DATA_HOME')
        if xdg_data_home and Path(xdg_data_home).is_absolute():
            data_root = Path(xdg_data_home)
        else:
            data_root = Path.home() / '.local' / 'share'

    return str(data_root / 'LzyDownloader')


def get_lzy_api_port() -> int:
    """Reads the desktop API port, falling back to the stable default."""
    port_path = Path(get_lzy_data_dir()) / 'api_port.txt'
    try:
        port = int(port_path.read_text(encoding='ascii').strip())
        if 1024 <= port <= 65535:
            return port
    except (OSError, ValueError):
        pass
    return DEFAULT_API_PORT


def get_lzy_api_base_url() -> str:
    """Returns the current localhost API base URL published by the desktop app."""
    return f"http://127.0.0.1:{get_lzy_api_port()}"


def validate_windows_executable_loadable(executable_path: str) -> None:
    """Rejects broken Windows binaries before the loader can show a modal error."""
    if os.name != 'nt':
        return

    import ctypes

    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel32.LoadLibraryExW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_uint32]
    kernel32.LoadLibraryExW.restype = ctypes.c_void_p
    kernel32.FreeLibrary.argtypes = [ctypes.c_void_p]
    kernel32.FreeLibrary.restype = ctypes.c_int

    ctypes.set_last_error(0)
    handle = kernel32.LoadLibraryExW(executable_path, None, 0)
    if not handle:
        error_code = ctypes.get_last_error()
        if error_code == 126:
            raise RuntimeError(
                "**LzyDownloader cannot start.** A required Windows runtime DLL is missing "
                "beside the executable. Rebuild or reinstall LzyDownloader so its runtime "
                "DLLs are deployed with the application."
            )
        raise RuntimeError(
            f"**LzyDownloader cannot start.** Windows loader error {error_code}."
        )

    kernel32.FreeLibrary(handle)


def get_lzy_server_data_dir() -> str:
    """Returns the bridge-private state directory retained for compatibility."""
    return os.path.join(get_lzy_data_dir(), 'Server')


def get_download_backup_path() -> str:
    """Returns the shared queue backup, with read-only legacy fallback.

    A current C++ coordinator migrates the old Server backup at startup. The
    fallback lets the bridge pre-register legacy recovery items before that
    startup, so its first webhook events still have Discord message owners.
    """
    shared_path = os.path.join(get_lzy_data_dir(), 'downloads_backup.json')
    if os.path.exists(shared_path):
        return shared_path

    legacy_path = os.path.join(get_lzy_server_data_dir(), 'downloads_backup.json')
    return legacy_path if os.path.exists(legacy_path) else shared_path


def get_discord_message_state_path() -> str:
    """Returns the bridge-owned mapping of jobs to Discord status messages."""
    return os.path.join(get_lzy_server_data_dir(), DISCORD_MESSAGE_STATE_FILENAME)


def load_discord_message_state() -> Dict[str, Dict[str, Any]]:
    """Loads durable Discord message references, tolerating an absent/corrupt file."""
    state_path = get_discord_message_state_path()
    try:
        with open(state_path, 'r', encoding='utf-8') as state_file:
            data = json.load(state_file)
    except (OSError, json.JSONDecodeError):
        return {}

    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, dict):
        return {}
    return {
        str(job_id): entry
        for job_id, entry in jobs.items()
        if isinstance(entry, dict)
    }


def load_discord_owned_jobs() -> Dict[str, Dict[str, str]]:
    """Loads durable provenance for jobs submitted through Discord."""
    state_path = get_discord_message_state_path()
    try:
        with open(state_path, 'r', encoding='utf-8') as state_file:
            data = json.load(state_file)
    except (OSError, json.JSONDecodeError):
        return {}

    owned_jobs = data.get("owned_jobs") if isinstance(data, dict) else None
    if not isinstance(owned_jobs, dict):
        return {}
    return {
        str(job_id): {
            "url": str(entry.get("url") or ""),
            "download_type": str(entry.get("download_type") or "video"),
        }
        for job_id, entry in owned_jobs.items()
        if isinstance(entry, dict)
    }


def save_discord_message_state(
    state: Dict[str, Dict[str, Any]],
    owned_jobs: Optional[Dict[str, Dict[str, str]]] = None,
) -> None:
    """Atomically saves Discord status references and job provenance."""
    state_path = get_discord_message_state_path()
    state_dir = os.path.dirname(state_path)
    temp_path = f"{state_path}.tmp"
    try:
        os.makedirs(state_dir, exist_ok=True)
        with open(temp_path, 'w', encoding='utf-8') as state_file:
            json.dump({
                "version": 2,
                "jobs": state,
                "owned_jobs": owned_jobs if owned_jobs is not None else load_discord_owned_jobs(),
            }, state_file, indent=2)
            state_file.write("\n")
        os.replace(temp_path, state_path)
    except (OSError, TypeError) as error:
        logger.warning("Could not save Discord message state: %s", error)
        try:
            os.remove(temp_path)
        except OSError:
            pass


def discord_message_reference(message: Any) -> Optional[Dict[str, int]]:
    """Extracts the stable channel/message IDs needed to fetch a Discord message."""
    channel_id = getattr(getattr(message, "channel", None), "id", None)
    message_id = getattr(message, "id", None)
    if channel_id is None or message_id is None:
        return None
    try:
        return {"channel_id": int(channel_id), "message_id": int(message_id)}
    except (TypeError, ValueError):
        return None


def remember_discord_messages(
    job_id: str,
    url: str,
    download_type: str,
    messages: List[Any],
) -> None:
    """Persists all status messages currently representing one download."""
    references = []
    seen_ids: Set[int] = set()
    for message in messages:
        reference = discord_message_reference(message)
        if not reference or reference["message_id"] in seen_ids:
            continue
        seen_ids.add(reference["message_id"])
        references.append(reference)
    if not references:
        return

    state = load_discord_message_state()
    state[str(job_id)] = {
        "url": str(url),
        "download_type": str(download_type),
        "messages": references,
    }
    owned_jobs = load_discord_owned_jobs()
    owned_jobs[str(job_id)] = {
        "url": str(url),
        "download_type": str(download_type),
    }
    save_discord_message_state(state, owned_jobs)


def forget_discord_messages(job_id: str) -> None:
    """Removes a terminal job's Discord references from durable bridge state."""
    state = load_discord_message_state()
    if str(job_id) not in state:
        return
    del state[str(job_id)]
    save_discord_message_state(state)


def is_discord_owned_backup_item(
    item: Dict[str, Any], owned_jobs: Optional[Dict[str, Dict[str, str]]] = None,
    backup_items: Optional[List[Dict[str, Any]]] = None,
) -> bool:
    """Checks persisted Discord provenance by job ID, then an unambiguous URL."""
    owned = owned_jobs if owned_jobs is not None else load_discord_owned_jobs()
    if backup_item_job_ids(item).intersection(owned):
        return True

    item_key = (
        download_identity(str(item.get("url", ""))),
        get_backup_item_download_type(item),
    )
    if not item_key[0]:
        return False
    if backup_items is not None:
        matching_backup_items = [
            candidate for candidate in backup_items
            if candidate.get("url") and (
                download_identity(str(candidate.get("url", ""))),
                get_backup_item_download_type(candidate),
            ) == item_key
        ]
        if len(matching_backup_items) != 1:
            return False
    matching_jobs = {
        job_id for job_id, entry in owned.items()
        if (
            download_identity(entry.get("url", "")),
            entry.get("download_type", "video"),
        ) == item_key
    }
    return len(matching_jobs) == 1


def select_discord_recovery_candidates(
    candidates: List[Dict[str, Any]],
    all_backup_items: List[Dict[str, Any]],
    owned_jobs: Dict[str, Dict[str, str]],
) -> List[Dict[str, Any]]:
    """Selects owned jobs and unambiguous legacy candidates for message migration."""
    selected = []
    backup_key_counts: Dict[Tuple[str, str], int] = {}
    for item in all_backup_items:
        if not item.get("url"):
            continue
        key = (
            download_identity(str(item.get("url", ""))),
            get_backup_item_download_type(item),
        )
        backup_key_counts[key] = backup_key_counts.get(key, 0) + 1

    for item in candidates:
        key = (
            download_identity(str(item.get("url", ""))),
            get_backup_item_download_type(item),
        )
        if (
            is_discord_owned_backup_item(item, owned_jobs, all_backup_items)
            or (key[0] and backup_key_counts.get(key) == 1)
        ):
            selected.append(item)
    return selected


def backup_item_job_ids(item: Dict[str, Any]) -> Set[str]:
    """Returns all backend and placeholder IDs that can represent one item."""
    identifiers: Set[str] = set()
    for container in (item, item.get("options"), item.get("metadata")):
        if not isinstance(container, dict):
            continue
        for key in ("job_id", "id", "jobId", "lzy_id", "playlist_placeholder_id"):
            value = str(container.get(key) or "").strip()
            if value:
                identifiers.add(value)
    return identifiers


def prune_discord_message_state(backup_items: Any) -> None:
    """Drops references absent from recovery state, including expanded IDs.

    A Discord request can be stored under its placeholder ID while the
    coordinator backup stores the expanded child ID.  URL identity is the
    stable fallback that keeps that message mapping recoverable across a
    bridge restart.
    """
    state = load_discord_message_state()
    if isinstance(backup_items, set):
        backup_ids = {str(job_id) for job_id in backup_items}
        backup_keys: Set[Tuple[str, str]] = set()
    else:
        items = [item for item in backup_items if isinstance(item, dict)]
        backup_ids = {
            job_id
            for item in items
            for job_id in backup_item_job_ids(item)
        }
        backup_keys = {
            (
                download_identity(str(item.get("url", ""))),
                get_backup_item_download_type(item),
            )
            for item in items
            if item.get("url")
        }

    retained = {}
    for job_id, entry in state.items():
        if job_id in backup_ids:
            retained[job_id] = entry
            continue
        if isinstance(entry, dict):
            state_key = (
                download_identity(str(entry.get("url", ""))),
                str(entry.get("download_type") or "video"),
            )
            if state_key in backup_keys:
                retained[job_id] = entry
    owned_jobs = load_discord_owned_jobs()
    retained_owned = {}
    backup_key_counts: Dict[Tuple[str, str], int] = {}
    if not isinstance(backup_items, set):
        for item in items:
            if not item.get("url"):
                continue
            key = (
                download_identity(str(item.get("url", ""))),
                get_backup_item_download_type(item),
            )
            backup_key_counts[key] = backup_key_counts.get(key, 0) + 1
    for job_id, entry in owned_jobs.items():
        if job_id in backup_ids:
            retained_owned[job_id] = entry
            continue
        owned_key = (
            download_identity(entry.get("url", "")),
            entry.get("download_type", "video"),
        )
        matching_owners = [
            candidate for candidate in owned_jobs.values()
            if (
                download_identity(candidate.get("url", "")),
                candidate.get("download_type", "video"),
            ) == owned_key
        ]
        if backup_key_counts.get(owned_key) == 1 and len(matching_owners) == 1:
            retained_owned[job_id] = entry
    if retained != state or retained_owned != owned_jobs:
        save_discord_message_state(retained, retained_owned)


def backup_item_title_candidates(item: Dict[str, Any]) -> Set[str]:
    """Returns title fields that can identify pre-persistence recovery messages."""
    candidates: Set[str] = set()
    for container in (item, item.get("options"), item.get("metadata")):
        if not isinstance(container, dict):
            continue
        for key in ("title", "fulltitle", "initial_title"):
            value = str(container.get(key) or "").strip()
            if len(value) >= 4:
                candidates.add(value)
    return candidates


def is_recovery_status_message(message: Any, bot_user_id: Optional[int]) -> bool:
    """Identifies the bridge's editable progress messages in DM history."""
    author_id = getattr(getattr(message, "author", None), "id", None)
    content = str(getattr(message, "content", "") or "")
    return (
        bot_user_id is not None
        and author_id == bot_user_id
        and content.startswith(RECOVERY_MESSAGE_PREFIXES)
    )


def recovery_message_matches(
    message: Any,
    item: Dict[str, Any],
    bot_user_id: Optional[int],
    allow_title: bool = True,
) -> bool:
    """Matches a historical progress message to a backed-up download."""
    if not is_recovery_status_message(message, bot_user_id):
        return False

    content = str(getattr(message, "content", "") or "")
    url = str(item.get("url", "")).strip()
    if url and url in content:
        return True
    if not allow_title:
        return False

    content_lower = content.casefold()
    return any(title.casefold() in content_lower for title in backup_item_title_candidates(item))


def prune_backup_archives() -> None:
    """Keeps only the newest backup archive files created by the Discord bridge."""
    backup_path = get_download_backup_path()
    backup_dir = os.path.dirname(backup_path)
    backup_name = os.path.basename(backup_path)
    if not os.path.isdir(backup_dir):
        return

    archive_names = [
        name for name in os.listdir(backup_dir)
        if (
            name.startswith(f"{backup_name}.discord_recovery_")
            or name.startswith(f"{backup_name}.cleared_failed_")
        )
        and name.endswith(".bak")
    ]
    archive_paths = [os.path.join(backup_dir, name) for name in archive_names]
    archive_paths.sort(key=lambda path: os.path.getmtime(path), reverse=True)

    for old_archive in archive_paths[BACKUP_ARCHIVE_RETENTION:]:
        try:
            os.remove(old_archive)
        except OSError as e:
            print(f"Could not prune old backup archive {old_archive}: {e}")


def load_download_backup_items() -> List[Dict[str, Any]]:
    """Reads resumable server-mode downloads from LzyDownloader's backup file."""
    backup_path = get_download_backup_path()
    if not os.path.exists(backup_path):
        return []

    try:
        with open(backup_path, 'r', encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []

    if not isinstance(data, list):
        return []

    return [item for item in data if isinstance(item, dict)]


def get_backup_item_download_type(item: Dict[str, Any]) -> str:
    """Returns the download type stored in a backup item or API response."""
    options = item.get("options")
    if isinstance(options, dict):
        return str(options.get("type") or "video")
    return str(item.get("download_type") or item.get("type") or "video")


def find_backup_item(url: str, download_type: str) -> Optional[Dict[str, Any]]:
    """Finds a matching item in the current server-mode backup file."""
    requested_identity = download_identity(url)
    for item in load_download_backup_items():
        item_url = str(item.get("url", ""))
        if (
            download_identity(item_url) == requested_identity
            and get_backup_item_download_type(item) == download_type
        ):
            return item
    return None


def should_retry_backup_item(item: Dict[str, Any]) -> bool:
    """Returns true for backed-up items that LzyDownloader will not auto-run."""
    status = str(item.get("status", "queued")).lower()
    options = item.get("options")
    if not isinstance(options, dict):
        options = {}

    return bool(item.get("url")) and (
        status in {"stopped", "failed", "error"}
        or bool(options.get("is_failed"))
        or bool(options.get("is_stopped"))
    )

def is_completed_backup_item(item: Dict[str, Any]) -> bool:
    """Returns true for backed-up items that have already completed."""
    status = str(item.get("status", "")).lower()
    options = item.get("options")
    if not isinstance(options, dict):
        options = {}

    if status in {"error", "failed", "stopped"}:
        return False
    if bool(options.get("is_failed")) or bool(options.get("is_stopped")):
        return False

    if status in {"completed", "complete", "finished", "downloaded", "done", "success"}:
        return True
    if bool(options.get("is_finished")) or bool(options.get("is_completed")):
        return True

    progress = item.get("progress")
    try:
        if progress is not None and float(progress) >= 100.0:
            return True
    except (ValueError, TypeError):
        pass

    return False


def deduplicate_retry_items(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keeps one retry record per generic URL identity and download type."""
    unique_items: List[Dict[str, Any]] = []
    seen: Set[Tuple[str, str]] = set()
    for item in items:
        url = str(item.get("url", "")).strip()
        key = (download_identity(url), get_backup_item_download_type(item))
        if not url or key in seen:
            logger.warning("Skipping duplicate recovery entry for URL identity %s", key[0])
            continue
        seen.add(key)
        unique_items.append(item)
    return unique_items


def prepare_download_backup_for_recovery(
    retry_items: List[Dict[str, Any]],
    keep_items: List[Dict[str, Any]]
) -> None:
    """Prevents stopped backup entries from blocking fresh recovery enqueues."""
    if not retry_items:
        return

    backup_path = get_download_backup_path()
    if not os.path.exists(backup_path):
        return

    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive_path = f"{backup_path}.discord_recovery_{stamp}.bak"
    try:
        os.replace(backup_path, archive_path)
        print(f"Archived stranded download backup to {archive_path}")
        prune_backup_archives()
    except OSError as e:
        print(f"Could not archive stranded download backup: {e}")
        return

    if keep_items:
        try:
            with open(backup_path, 'w', encoding='utf-8') as f:
                json.dump(keep_items, f, indent=4)
        except OSError as e:
            print(f"Could not rewrite remaining download backup items: {e}")


def clear_failed_backup_items() -> Tuple[int, int, Optional[str]]:
    """Removes inactive Discord-owned jobs, preserving the shared GUI queue."""
    backup_path = get_download_backup_path()
    items = load_download_backup_items()
    if not items or not os.path.exists(backup_path):
        return 0, 0, None

    owned_jobs = load_discord_owned_jobs()
    removable_items = [
        item for item in items
        if is_discord_owned_backup_item(item, owned_jobs, items)
        and (should_retry_backup_item(item) or is_completed_backup_item(item))
    ]
    removable_ids = {
        job_id for item in removable_items for job_id in backup_item_job_ids(item)
    }
    removable_keys = {
        (download_identity(str(item.get("url", ""))), get_backup_item_download_type(item))
        for item in removable_items if item.get("url")
    }
    kept_items = [
        item for item in items
        if not (
            backup_item_job_ids(item).intersection(removable_ids)
            or (
                item.get("url")
                and (download_identity(str(item.get("url", ""))), get_backup_item_download_type(item))
                in removable_keys
                and is_discord_owned_backup_item(item, owned_jobs, items)
            )
        )
    ]
    failed_items = [item for item in removable_items if should_retry_backup_item(item)]
    completed_items = [item for item in removable_items if is_completed_backup_item(item)]
    if not failed_items and not completed_items:
        return 0, len(kept_items), None

    stamp = time.strftime("%Y%m%d_%H%M%S")
    archive_path = f"{backup_path}.cleared_failed_{stamp}.bak"
    try:
        os.replace(backup_path, archive_path)
        prune_backup_archives()
    except OSError as e:
        print(f"Could not archive failed download backup: {e}")
        return 0, len(kept_items), None

    if kept_items:
        try:
            with open(backup_path, 'w', encoding='utf-8') as f:
                json.dump(kept_items, f, indent=4)
        except OSError as e:
            print(f"Could not rewrite remaining backup items: {e}")
            return len(failed_items) + len(completed_items), len(kept_items), archive_path

    prune_discord_message_state(kept_items)

    return len(failed_items) + len(completed_items), len(kept_items), archive_path


def check_api_health() -> None:
    """Checks if the Local API is responding. If not, launches the app and waits for it."""
    global _lzy_process

    proxies = {"http": "", "https": ""}

    # First, try a quick ping to see if it's already running
    try:
        api_key = get_lzy_api_key()
        if api_key:
            headers = {"Authorization": f"Bearer {api_key}"}
            res = requests.get(
                f"{get_lzy_api_base_url()}/status", headers=headers, timeout=2, proxies=proxies
            )
            if res.status_code == 200:
                return  # It's running and authorized, we're good.
    except requests.exceptions.ConnectionError:
        pass  # App is not running, proceed to launch logic.
    except requests.exceptions.RequestException:
        pass  # Some other issue, but we'll try re-launching anyway.

    # If we're here, the app is not running or not responding correctly. Launch it.
    # Re-read the .env file to allow dynamic updates to LZY_EXECUTABLE_PATH
    load_dotenv(dotenv_path=env_path, override=True)
    lzy_executable_path = os.getenv('LZY_EXECUTABLE_PATH')
    
    if not lzy_executable_path or not os.path.exists(lzy_executable_path):
        raise RuntimeError(
            "**LzyDownloader Not Found.**\nExecutable not found at the "
            "the configured executable path.\n\n"
            "Please ensure `LZY_EXECUTABLE_PATH` is set correctly in your `.env` file."
        )

    validate_windows_executable_loadable(lzy_executable_path)

    print("LzyDownloader not detected. Launching in server mode...")
    app_dir = os.path.dirname(lzy_executable_path)
    # LzyDownloader is a GUI-subsystem executable and keeps its server-mode
    # window unmapped itself. Do not pass STARTF_USESHOWWINDOW/SW_HIDE here:
    # Windows applies that startup show state to the first ShowWindow call,
    # which is the later coordinator GUI-activation request.
    creation_flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    _lzy_process = subprocess.Popen(
        [lzy_executable_path, "--server", "--exit-after"], 
        cwd=app_dir, 
        creationflags=creation_flags,
    )

    # Now, poll for it to become ready
    last_error = "Timed out."
    for _ in range(20):  # Poll for up to 20 seconds
        time.sleep(1)
        
        launch_exit_code = _lzy_process.poll()
        if launch_exit_code is not None and launch_exit_code != 0:
            raise RuntimeError(
                f"**LzyDownloader crashed or closed immediately.** Exit code: {launch_exit_code}.\n"
                "Try running the desktop executable manually to check for missing runtime dependencies."
            )

        try:
            # It's crucial to re-read the key in case the app just generated a new one
            api_key = get_lzy_api_key()
            if not api_key:
                last_error = "Waiting for api_token.txt to be created..."
                continue

            headers = {"Authorization": f"Bearer {api_key}"}
            res = requests.get(
                f"{get_lzy_api_base_url()}/status", headers=headers, timeout=2, proxies=proxies
            )
            if res.status_code == 200:
                if launch_exit_code == 0:
                    print("Attached to the existing LzyDownloader coordinator.")
                return  # It's running and authorized, we're good.
            last_error = f"API returned status {res.status_code}"
        except requests.exceptions.RequestException as e:
            last_error = str(e)

    raise RuntimeError(
        "**LzyDownloader failed to launch or respond.**\n"
        f"Last error: {redact_absolute_paths(last_error)}"
    )


def build_active_job_data(url: str) -> Dict[str, Any]:
    """Creates the initial event-driven state for a tracked download."""
    return {
        "url": url,
        "status_text": "Processing",
        "queue_position": None,
        "progress": 0.0,
        "overall_progress": None,
        "speed": "",
        "eta": "",
        "title": "",
        "is_final": False,
        "final_status": "",
        "_terminal_source_job_ids": set(),
        "last_content": "",
        "last_webhook_time": time.time(),
    }


async def register_active_job(
    job_key: str,
    url: str,
    download_type: str = "video",
    status_messages: Optional[List[discord.Message]] = None,
) -> bool:
    """Registers a job before launch so restored webhook events cannot be lost."""
    if job_key in client.active_jobs:
        return False

    client.active_jobs[job_key] = build_active_job_data(url)
    if status_messages:
        remember_discord_messages(job_key, url, download_type, status_messages)
    assert client.jobs_lock is not None
    async with client.jobs_lock:
        client.active_job_count += 1
    return True


async def unregister_active_job(job_key: str) -> None:
    """Removes a job and notifies the owner when terminal work drains."""
    job_data = client.active_jobs.pop(job_key, None)
    if job_data is None:
        return
    forget_discord_messages(job_key)

    assert client.jobs_lock is not None
    async with client.jobs_lock:
        client.active_job_count = max(0, client.active_job_count - 1)
        notify_finished = (
            client.active_job_count == 0
            and bool(job_data.get("is_final"))
            and not client.closing
        )

    if not notify_finished or not AUTHORIZED_USER_ID:
        return

    try:
        user = await client.fetch_user(int(AUTHORIZED_USER_ID))
        await user.send(DOWNLOADS_FINISHED_MESSAGE)
    except Exception:
        logger.exception("Could not send the all-downloads-finished DM.")


async def resume_backed_up_downloads_on_startup(
    force: bool = False,
    user: Any = None
) -> None:
    """Resumes tracking of backed up downloads or retries failed ones."""
    assert client.recovery_lock is not None
    async with client.recovery_lock:
        if not force and client.startup_resume_started:
            return
        if not force:
            client.startup_resume_started = True

        items = await asyncio.to_thread(load_download_backup_items)
        await asyncio.to_thread(prune_discord_message_state, items)
        if not items:
            return

        if force:
            owned_jobs = load_discord_owned_jobs()
            retry_items = deduplicate_retry_items([
                item for item in items
                if should_retry_backup_item(item)
                and is_discord_owned_backup_item(item, owned_jobs, items)
            ])
            retry_ids = {
                job_id for item in items
                if should_retry_backup_item(item)
                and is_discord_owned_backup_item(item, owned_jobs, items)
                for job_id in backup_item_job_ids(item)
            }
            keep_items = [
                item for item in items
                if not backup_item_job_ids(item).intersection(retry_ids)
            ]
            if not retry_items:
                return

            await asyncio.to_thread(
                prepare_download_backup_for_recovery, retry_items, keep_items
            )
            target_items = retry_items
            prefix = "🔄 **Retrying failed recovery job:**"
            skip_enqueue = False
        else:
            candidate_items = [
                item for item in items 
                if not should_retry_backup_item(item) and not is_completed_backup_item(item) and item.get("url")
            ]
            if not candidate_items:
                return

            if user is None and AUTHORIZED_USER_ID:
                try:
                    user = await client.fetch_user(int(AUTHORIZED_USER_ID))
                except Exception:
                    pass
            if user is None:
                return
            try:
                dm_channel = await user.create_dm()
            except Exception as e:
                print(f"Could not create DM channel for recovery tracking: {e}")
                return

            owned_jobs = load_discord_owned_jobs()
            recovery_candidates = select_discord_recovery_candidates(
                candidate_items, items, owned_jobs
            )
            if not recovery_candidates:
                return
            recovered_messages = await client.find_recovery_messages(dm_channel, recovery_candidates)
            target_items = []
            target_recovered_messages = {}
            for index, item in enumerate(recovery_candidates):
                if (
                    is_discord_owned_backup_item(item, owned_jobs, items)
                    or index in recovered_messages
                ):
                    if index in recovered_messages:
                        target_recovered_messages[len(target_items)] = recovered_messages[index]
                    target_items.append(item)
            if not target_items:
                return
            recovered_messages = target_recovered_messages
            prefix = "🔄 **Resuming progress tracking:**"
            skip_enqueue = True

        if user is None and AUTHORIZED_USER_ID:
            try:
                user = await client.fetch_user(int(AUTHORIZED_USER_ID))
            except Exception:
                pass

        if user is None:
            return

        try:
            dm_channel = await user.create_dm()
        except Exception as e:
            print(f"Could not create DM channel for recovery tracking: {e}")
            return

        if not skip_enqueue:
            recovered_messages = {}

        # Closure-safe callback factory. A legacy restart can leave several
        # copies of one progress message in history; edit all matched copies
        # so none remain frozen at an old percentage.
        def make_cbs(messages: List[discord.Message], c: discord.abc.Messageable):
            async def edit_cb(new_content: str) -> None:
                results = await asyncio.gather(
                    *(message.edit(content=new_content) for message in messages),
                    return_exceptions=True,
                )
                for message, result in zip(messages, results):
                    if isinstance(result, Exception):
                        logger.warning(
                            "Failed to edit recovery message %s: %s",
                            getattr(message, "id", "unknown"), result,
                        )
            async def send_cb(new_content: str) -> None:
                await c.send(new_content)
            return edit_cb, send_cb

        pending_tasks = []
        for item_index, item in enumerate(target_items):
            url = str(item.get("url", ""))
            if not url or not is_valid_url(url):
                continue

            download_type = get_backup_item_download_type(item)
            job_id = str(item.get("job_id") or item.get("id") or item.get("jobId") or item.get("lzy_id") or "")

            try:
                status_messages = recovered_messages.get(item_index, [])
                if not status_messages:
                    sent_msg = await dm_channel.send(
                        f"{prefix} <{url}>\n*Connecting to LzyDownloader...*"
                    )
                    status_messages = [sent_msg]
                else:
                    logger.info(
                        "Reconnected recovery job %s to %d existing Discord message(s).",
                        job_id or "unknown", len(status_messages),
                    )
                message_channel = (
                    getattr(status_messages[0], "channel", None)
                    if status_messages else None
                ) or dm_channel
                edit_msg_cb, send_msg_cb = make_cbs(status_messages, message_channel)

                job_registered = False
                if skip_enqueue:
                    if not job_id:
                        await edit_msg_cb("? Missing job_id for resumed download.")
                        continue
                    job_registered = await register_active_job(
                        job_id, url, download_type, status_messages
                    )
                    if not job_registered:
                        print(f"Recovery job {job_id} is already tracked; skipping duplicate.")
                        continue

                pending_tasks.append(
                    (
                        url,
                        edit_msg_cb,
                        send_msg_cb,
                        download_type,
                        skip_enqueue,
                        job_id,
                        job_registered,
                        status_messages,
                    )
                )
            except Exception as e:
                print(f"Failed to start recovery task for {url}: {e}")

        # Register all restored jobs before launching the first task. The first
        # task may start LzyDownloader, which immediately emits events for the
        # entire restored queue.
        for (
            task_url,
            task_edit_msg,
            task_send_msg,
            task_download_type,
            task_skip_enqueue,
            task_job_id,
            task_job_registered,
            task_status_messages,
        ) in pending_tasks:
            client.loop.create_task(
                run_download_job(
                    task_url,
                    task_edit_msg,
                    task_send_msg,
                    download_type=task_download_type,
                    skip_enqueue=task_skip_enqueue,
                    job_id=task_job_id,
                    job_registered=task_job_registered,
                    status_messages=task_status_messages,
                )
            )


async def run_download_job(
    url: str,
    edit_msg: Callable[[str], Awaitable[None]],
    send_msg: Callable[[str], Awaitable[None]],
    download_type: str = "video",
    skip_enqueue: bool = False,
    job_id: Optional[str] = None,
    job_registered: bool = False,
    status_messages: Optional[List[discord.Message]] = None,
) -> None:
    """Enqueues a single download via the local API and polls until it finishes."""
    # Register before enqueueing. The C++ validator can reject a URL before the
    # /enqueue response returns, so waiting for the server-generated ID loses
    # the terminal failure webhook and leaves the Discord task orphaned.
    if not skip_enqueue and not job_id:
        job_id = str(uuid.uuid4())
    job_key = str(job_id) if job_id else None
    if job_registered and not job_key:
        await edit_msg("? Missing job_id for resumed download.")
        return

    if not job_registered and job_key:
        await register_active_job(
            job_key, url, download_type, status_messages
        )
        job_registered = True
    assert client.launch_lock is not None
    async with client.launch_lock:
        try:
            # Ensure the API is running before we queue
            await asyncio.to_thread(check_api_health)

        except Exception as e:
            if job_key:
                await unregister_active_job(job_key)
            await edit_msg(f"❌ {redact_absolute_paths(e)}")
            return

    api_key = await asyncio.to_thread(get_lzy_api_key)
    if not api_key:
        if job_key:
            await unregister_active_job(job_key)
        await edit_msg("❌ Failed to read `api_token.txt`. The app may not have generated it.")
        return

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    proxies = {"http": "", "https": ""}
    
    if not skip_enqueue:
        payload = {
            "url": url, 
            "type": download_type,
            "download_type": download_type,
            # Server-mode requests have no GUI dialog in which to confirm a
            # duplicate.  Tell the C++ API explicitly that this is intentional.
            "override_archive": True,
            "options": {
                "type": download_type,
                "override_archive": True
            }
        }
        
        if job_id:
            payload["job_id"] = job_id
            # LocalApiServer historically accepts `id`; keep the explicit
            # caller ID in that field so validation webhooks match this job.
            payload["id"] = job_id

        # Enqueue the download
        try:
            res = await asyncio.to_thread(
                requests.post,
                f"{get_lzy_api_base_url()}/enqueue",
                json=payload,
                headers=headers,
                timeout=30,
                proxies=proxies
            )
            if res.status_code != 200:
                if job_key:
                    await unregister_active_job(job_key)
                raw_err = redact_absolute_paths(res.text)
                if len(raw_err) > 500:
                    raw_err = raw_err[:497] + "..."
                safe_text = discord.utils.escape_markdown(raw_err).replace("|", "\\|")
                await edit_msg(f"❌ API rejected the download: HTTP {res.status_code}\n{safe_text}")
                return
                
            try:
                res_data = res.json()
                response_job_key = res_data.get("job_id") or res_data.get("id")
            except ValueError:
                response_job_key = None
                
            if not response_job_key:
                if job_registered and job_key:
                    await unregister_active_job(job_key)
                await edit_msg("❌ API response missing 'job_id'. Please update the C++ backend.")
                return

            response_job_key = str(response_job_key)
            if response_job_key != job_key:
                if job_key:
                    await unregister_active_job(job_key)
                job_key = response_job_key
                await register_active_job(
                    job_key, url, download_type, status_messages
                )
            
        except requests.exceptions.RequestException as e:
            if job_key:
                await unregister_active_job(job_key)
            await edit_msg(
                "❌ Failed to reach the LzyDownloader Local API.\n"
                f"`{redact_absolute_paths(e)}`"
            )
            return
    else:
        if not job_id:
            await edit_msg("❌ Missing job_id for resumed download.")
            return
        job_key = str(job_id)

    assert job_key is not None

    try:
        while job_key in client.active_jobs:
            current_data = client.active_jobs[job_key]
            
            if current_data["is_final"]:
                final_status = current_data["final_status"]
                display_title = current_data.get("title")
                if display_title:
                    if len(display_title) > 200:
                        display_title = display_title[:197] + "..."
                    display_title = discord.utils.escape_markdown(display_title).replace("|", "\\|")
                title_str = f"**{display_title}**\n<{url}>" if display_title else f"<{url}>"
                
                if final_status in {"completed", "complete", "finished"}:
                    final_msg = f"✅ **Download Complete:** {title_str}"
                else:
                    error_text = redact_absolute_paths(current_data.get("error", ""))
                    if len(error_text) > 700:
                        error_text = error_text[:697] + "..."
                    if error_text:
                        error_text = discord.utils.escape_markdown(error_text).replace("|", "\\|")
                        final_msg = f"❌ **Download failed:** {title_str}\n**Reason:** {error_text}"
                    else:
                        final_msg = f"❌ **Download {final_status.title()}:** {title_str}"
                    
                if len(final_msg) > 1950:
                    final_msg = final_msg[:1950] + "...\n[Message Truncated]"
                    
                try:
                    await edit_msg(final_msg)
                except Exception as e:
                    print(f"Failed to edit final message: {e}")
                break
                
            # Garbage collector timeout (12 hours without any webhook pushes)
            if time.time() - current_data["last_webhook_time"] > 43200:
                current_data["is_final"] = True
                current_data["final_status"] = "failed (timed out)"
                continue
                
            raw_status = str(current_data["status_text"])
            display_progress = current_data["progress"]
            try:
                if float(display_progress) >= 100.0:
                    # Worker progress reaches 100% before the manager completes
                    # verification, sorting, and moving. Keep Discord nonterminal
                    # until the manager sends its final Completed/Failed event.
                    raw_status = "Finalizing download..."
                    display_progress = 99.0
            except (TypeError, ValueError):
                pass
            queue_position = current_data.get("queue_position")
            if isinstance(queue_position, (int, float)) and queue_position > 0:
                raw_status = QUEUE_POSITION_REGEX.sub("", raw_status)
                raw_status += f" (Position: {queue_position})"
            if len(raw_status) > 200:
                raw_status = raw_status[:197] + "..."
            status_text = discord.utils.escape_markdown(raw_status).replace("|", "\\|")
            progress_bar = create_progress_bar(display_progress)
            
            display_title = current_data.get("title")
            if display_title:
                if len(display_title) > 200:
                    display_title = display_title[:197] + "..."
                display_title = discord.utils.escape_markdown(display_title).replace("|", "\\|")
            title_str = f"**{display_title}**" if display_title else f"<{url}>"
            
            current_message = (
                f"⏳ **Downloading:** {title_str}\n"
                f"**Status:** {status_text}\n"
                f"**Progress:** {progress_bar}\n"
            )
            if current_data["speed"]:
                current_message += f"**Speed:** {current_data['speed']}\n"
            if current_data["eta"]:
                current_message += f"**ETA:** {current_data['eta']}\n"
                
            if len(current_message) > 1950:
                current_message = current_message[:1950] + "...\n[Message Truncated]"
                
            if current_message != current_data["last_content"]:
                try:
                    await edit_msg(current_message)
                    current_data["last_content"] = current_message
                except Exception as e:
                    print(f"Failed to edit progress message: {e}")
                    
            await asyncio.sleep(1.5)
    finally:
        await unregister_active_job(job_key)


if __name__ == "__main__":
    if not TOKEN:
        print("❌ DISCORD_BOT_TOKEN is not set in the .env file. Exiting.")
        sys.exit(1)
        
    enforce_single_instance()
    client.run(TOKEN)
