# LzyDownloader System Architecture

## System Overview
The project is split into two distinct components: the frontend Python Discord bot and the backend C++ Qt6 desktop application. They communicate securely through a local REST API.

The bridge's Python runtime and platform data-path handling support Windows,
Linux, and macOS. The checked-in `.bat` launchers and detached PowerShell
supervisor are Windows conveniences; POSIX deployments run the Python entrypoint
under their own service or process supervisor.

### 1. Local API Server (C++ Backend)
- **Endpoint:** `127.0.0.1:<configured-port>` (default `8765`, discovered from the desktop app's `api_port.txt`)
- **Framework:** C++ Qt6
- **Features:**
  - Exposes `POST /enqueue` to add downloads to the queue, including the requested download type (`video`, `audio`, or `gallery`).
  - Exposes authenticated `POST /cancel` with `job_id` to route cancellation through the C++ download manager.
  - Exposes `GET /status` to retrieve active jobs with URL, title, progress, speed, ETA, and status data.
  - Pushes real-time state changes to the Discord bot's webhook server.
  - Persists coordinator-owned queue state in `downloads_backup.json` so interrupted or failed work can be inspected or recovered later.
- **Server Mode:** `--server --exit-after` starts a headless coordinator when none exists, or attaches to the existing GUI coordinator and asks it to expose the API. On Windows, the bridge does not pass `STARTF_USESHOWWINDOW`/`SW_HIDE`; the app owns initial window visibility so a later GUI activation can show it. Revealing that window preserves `--exit-after`, and the coordinator exits after its queue becomes idle.
- **Settings Ownership:** User preferences remain owned by the C++ app's shared `settings.ini`; the bridge does not create or modify settings files.

### 2. Discord Bridge Bot (Python Frontend)
- **Framework:** `discord.py`
- **Entrypoint:** `lzy_downloader_discord_bridge.py`
- **Windows launchers:** `start_lzy_downloader_discord_bridge.bat` and `stop_lzy_downloader_discord_bridge.bat`
- **Windows supervision:** The start launcher hands the supervisor loop to a minimized detached command child, then returns immediately. The bridge exits after prolonged Discord Gateway loss so the supervisor can restart it after sleep/wake failures; `on_ready` and `on_resumed` clear the watchdog after a successful reconnect. The launcher prevents duplicate supervisor loops, and both `/stop` and the stop launcher write a marker to prevent an intentional shutdown from being restarted.
- **Responsibilities:**
  - Handles `/download`, `/audio`, `/gallery`, `/downloads`, `/cancel`, `/retry_failed`, `/clear_failed`, `/help`, `/ping`, and `/stop` slash commands. `/gallery` submits `download_type: gallery` so the C++ app starts with `gallery-dl`; `/download` submits video and can use the C++ no-video gallery fallback.
  - Accepts HTTP(S) links from authorized direct messages, including links
    embedded in shared text or Markdown, as video-first requests. The C++
    manager may pivot eligible no-video failures to gallery when extractor data
    supports the URL.
  - Scans recent authorized DM history on startup for unacknowledged messages
    containing an HTTP(S) link and queues the extracted target when offline.
  - Sends concise DMs to the authorized user on connection, graceful shutdown, and after the tracked download batch drains on a terminal webhook event. The batch notice means work is finished, including failed or cancelled jobs.
  - Makes `/help` public and includes links for users who want to install LzyDownloader and run their own bridge; the authorized owner's online notification does not repeat those instructions.
  - Explains the same self-hosting setup when an unauthorized user invokes a restricted command or sends a direct message.
  - Attaches to the C++ coordinator when the local API is unavailable. It does not terminate the coordinator on bridge shutdown because it may also own the visible GUI.
  - Hosts a local webhook server (`127.0.0.1:8766`) to receive instant, event-driven progress updates from the C++ app. During startup recovery, unknown webhook payloads are bounded in memory and replayed after recovered jobs are registered, preventing a server-startup race from dropping progress events.
  - **Strictly Event-Driven:** Polling the local API (e.g., `GET /status`) for live progress updates is explicitly forbidden. All state tracking must rely solely on the push updates provided by the webhook server.
  - Tracks Discord-submitted jobs, updates each original progress message at its terminal state, and sends one green-check DM when the final tracked job reports a terminal state and tracking drains. GUI-origin jobs remain visible to the shared C++ coordinator only.
  - Prevents duplicate bot processes by binding a local single-instance lock socket.
  - Sanitizes dynamic data (video titles, API errors, status texts) from the C++ API to prevent unintended Discord markdown or spoiler formatting, and redacts Windows, POSIX, and local file-URI paths before diagnostics are sent to Discord.
  - Writes bridge output, Discord/aiohttp library diagnostics, incoming webhook payloads, and uncaught exception tracebacks to `bot.log` beside the entrypoint. The active file rotates at 10 MB into timestamped archives, retaining five. Because webhook payloads can contain URLs, titles, backend errors, and local diagnostic details, the log file must be treated as local-sensitive data.

## Security & Authentication
- **Local Bind Only:** The C++ API server only listens on localhost (`127.0.0.1`), preventing external network access.
- **Bearer Token Auth:** The C++ coordinator generates one random API key at `<platform data root>/LzyDownloader/api_token.txt`. The Python bot validates it against the local API and includes the working token in the `Authorization: Bearer <token>` header. The platform data root is `%LOCALAPPDATA%` on Windows, `$XDG_DATA_HOME` or `~/.local/share` on Linux, and `~/Library/Application Support` on macOS.
- **User Authorization:** The bridge requires `AUTHORIZED_USER_ID` and rejects restricted commands or download DMs from any other Discord user, while returning setup guidance so they can run their own private bridge. `/help` is intentionally public.
- **Local Single Instance:** The bridge binds a local UDP socket on `127.0.0.1:48765` to prevent multiple bot processes from issuing competing requests.
- **Environment Template:** `.env.example` documents the required bridge variables (`DISCORD_BOT_TOKEN`, `AUTHORIZED_USER_ID`, and `LZY_EXECUTABLE_PATH`) for local setup.

## Download Flow
1. An authorized user sends `/download`, `/audio`, or `/gallery`, or sends a
   URL or shared text containing an HTTP(S) link in DM. Markdown link targets
   are preferred. DM URLs and `/download` use the video-first path, with an
   eligible C++ pivot to gallery when no video is available; `/gallery` starts
   with gallery-dl.
   Active job IDs can be listed with `/downloads` and cancelled with `/cancel`;
   DMs also accept `cancel <job_id>`.
2. The bot validates the URL and checks whether the local API is already healthy.
3. If needed, the bot launches LzyDownloader with `--server --exit-after`.
   On Windows it leaves startup-window state unspecified; the app keeps the
   server window hidden until activation, then honors `--exit-after` after the
   queue becomes idle.
4. The bot reads the local API token and sends `POST /enqueue` with the URL,
   download type, and an explicit `override_archive` confirmation for
   intentional bot requests. `/gallery` selects the `gallery` type; the C++
   coordinator checks for `gallery-dl`, FFmpeg, and FFprobe.
   - Cancellation uses the same bearer token and sends `POST /cancel` with `job_id`; the bridge waits for the C++ `Cancelled` webhook state before closing its progress task.
   - New jobs use a bridge-generated UUID in both `job_id` and `id` before `/enqueue` is sent. If the backend rejects the URL asynchronously, the rejection webhook can therefore update and clean up the correct Discord job.
5. The bot receives instant webhook POST requests on `127.0.0.1:8766` and smoothly edits the original Discord message with progress, including the job's active queue position. (Polling is strictly prohibited).
   - *Note on URL Expansion:* If LzyDownloader expands a URL or playlist (which spawns a child item with a new internal ID), the bot dynamically routes webhook payloads back to the original tracked job using `parent_id`, a previously observed child ID, or URL matching. A terminal event from an unseen child matched only by URL is ignored as potentially stale.
6. When the job completes or leaves the active queue, the bot updates the original message with a final completion or failure status. Backend error text is included when available, then the job is removed from `active_jobs`. If the last tracked job reports a terminal webhook state as tracking drains, the bot sends the authorized user `✅ All downloads are finished!` by DM. This means the batch is finished, including when a job failed or was cancelled; each job's original message has its result.
   - Non-interactive validation failures use the caller-supplied job ID, include the generic backend diagnostic, update the Discord message, and are removed from `active_jobs` through the normal terminal cleanup path.

## Offline DM Catch-Up
- After Discord reports the bridge as ready, the bot sends the authorized user an online DM and reads the most recent DM messages.
- Authorized DM messages containing an HTTP/HTTPS link are treated as missed
  requests when no newer bot reply in scanned history references the extracted
  URL and that URL is not already tracked as a Discord-origin job.
- Missed requests are acknowledged in Discord and queued oldest-first using
  the same video-first request path as live DM URLs, including the C++ gallery
  fallback.
- The scan is intentionally limited to recent DM history so startup remains bounded and previously acknowledged requests are not replayed indefinitely.
- This duplicate-prevention step uses bridge-owned provenance so a GUI download with the same URL does not suppress a missed Discord request.

## Recovery Flow
- The bridge reads `<platform data root>/LzyDownloader/downloads_backup.json` for shared coordinator backup entries.
- Startup recovery is limited to Discord-owned jobs. Bridge state stores job provenance as well as active message references, allowing failed jobs to remain identifiable after their progress message closes. Legacy jobs can be claimed only when a matching bridge progress message is found in bounded DM history and the backup URL identity is unambiguous.
- The bridge persists Discord job provenance and active jobs' Discord channel/message IDs in `discord_message_state.json` using an atomic temporary-file replacement. Startup fetches those messages before creating any replacement; legacy jobs are migrated only when a matching progress message is found in at most the most recent 100 DM messages and the backup URL identity is unambiguous. If multiple legacy copies match, all copies are edited together so stale partial-progress messages do not remain frozen. A missing or invalid state file is ignored and rebuilt as jobs are registered.
- The coordinator owns the shared queue backup. The bridge does not prune entries during startup, and `/retry_failed` and `/clear_failed` operate only on bridge-owned jobs while preserving other coordinator entries.
- Recovery tracking entries are registered before the first LzyDownloader launch because server startup immediately emits events for every restored queue item. `on_ready()` completes this setup before missed-DM catch-up can start another task.
- Failed, stopped, or errored entries are treated as stranded jobs and are not assumed to auto-run safely.
- `/retry_failed` archives the previous backup, preserves other coordinator entries, and re-enqueues Discord-owned failed, stopped, or errored URLs for fresh tracking.
- Before `/retry_failed` enqueues work, the bridge keeps one record per generic normalized URL identity and download type. The same identity is used when comparing offline DM requests with Discord-owned jobs, so tracking/share query changes cannot create a second recovery job.
- `/clear_failed` archives the previous backup and removes only Discord-owned failed, stopped, errored, and completed entries.
- Bridge-created archive files use names like `downloads_backup.json.discord_recovery_<timestamp>.bak` and `downloads_backup.json.cleared_failed_<timestamp>.bak`.

## Local API Contract

- The C++ API listens on `127.0.0.1:<configured-port>` (default `8765`); the bridge webhook listener accepts `POST /webhook` on `127.0.0.1:8766`.
- The bridge reads and validates `<platform data root>/LzyDownloader/api_port.txt` before each API operation, falling back to `8765` when the discovery file is absent or invalid.
- API requests use the coordinator-wide `api_token.txt` and validate it against the local API. Enqueue requests include `url`, `download_type`, `override_archive: true`, and a caller-supplied `job_id`/`id`.
- Supported enqueue download types are `video`, `audio`, and `gallery`. The
  bridge's `/gallery` command selects `gallery` to route the job through
  `gallery-dl`.
- Cancellation sends `POST /cancel` with `{ "job_id": "..." }`. Cancellation is only sent for a job currently tracked by the bridge; the terminal result arrives through the webhook.
- Webhook payloads may identify a job with `job_id`, `id`, `jobId`, or `lzy_id`, and may include `parent_id`, `url`, `status`, `title`, progress fields, and `error`.
- Multi-stream webhook payloads may include `overall_progress` as a finite percentage from 0 through 100; the bridge uses that field for active Discord rendering because the ordinary `progress` field is scoped to the currently transferring stream and can reset at video/audio handoff. Regressive aggregate updates are ignored while the job remains active, while terminal updates may set the final raw progress value.
- Terminal webhook state is monotonic per backend child. Because the C++ client posts webhook requests asynchronously, progress queued before completion may arrive afterward; those old-child updates are ignored. A previously unseen child UUID routed to the same parent reopens that parent for a retry or explicit re-download, allowing the original Discord message to receive the replacement job's terminal result.
- The bridge registers a UUID locally before sending `/enqueue`. If the API returns a different ID, the temporary registration is replaced with the server ID; if the API rejects the request before returning a response, the caller ID remains available for matching the terminal webhook.
- The bridge treats `completed`, `failed`, `stopped`, `error`, `cancelled`, and `canceled` as terminal webhook statuses. The C++ worker's intermediate `complete` status only means yt-dlp finished its stream work; metadata, verification, sorting, and final-file movement may still be pending. A webhook `error` value is retained and included in the final Discord diagnostic after markdown escaping and length limiting.

### Request examples

```http
POST /enqueue
Authorization: Bearer <api-token>
Content-Type: application/json

{"url":"https://example.test/media","download_type":"video","override_archive":true,"job_id":"<uuid>","id":"<uuid>"}
```

```http
POST /cancel
Authorization: Bearer <api-token>
Content-Type: application/json

{"job_id":"<tracked-job-id>"}
```

The bridge does not poll `GET /status` for progress. `/status` may be used by
the local application for diagnostics, but Discord progress and terminal state
are driven exclusively by webhook events.

When the API is unavailable and a worker launch is required, the bridge reloads
`.env` immediately before reading `LZY_EXECUTABLE_PATH`. This permits a changed
executable path to be picked up by the next launch attempt without restarting
the bridge process.

## Runtime Files
- `.env` in the bridge directory stores `DISCORD_BOT_TOKEN`, `AUTHORIZED_USER_ID`, and `LZY_EXECUTABLE_PATH`.
- `<platform data root>/LzyDownloader/api_token.txt` is the coordinator-wide local API bearer-token path. The platform data root follows the Windows, Linux, and macOS locations described above.
- `<platform data root>/LzyDownloader/api_port.txt` is the coordinator-wide Local API port discovery path. The bridge validates its integer value and falls back to `8765` when it is absent or invalid.
- `<platform data root>/LzyDownloader/downloads_backup.json` stores shared queue recovery state.
- `<platform data root>/LzyDownloader/Server/discord_message_state.json` stores bridge-owned active-job Discord message references in a versioned JSON document; writes use an atomic replacement and terminal jobs are removed from it.
- `<platform data root>/LzyDownloader/downloads_backup.json.*.bak` stores bridge-created backup archives.
- `bot.log` beside `lzy_downloader_discord_bridge.py` stores active diagnostics, including incoming webhook payloads; rotated files use timestamped names such as `bot_2026-08-12_231530.log`. Restrict access because entries may contain requested URLs, titles, and backend errors.
