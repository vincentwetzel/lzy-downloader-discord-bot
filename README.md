# LzyDownloader Discord Bridge

Current release: `v1.2.9`

A lightweight Python Discord bot that acts as a remote control for **[LzyDownloader](https://github.com/vincentwetzel/lzy-downloader)**, a local C++ Qt6 desktop application.

The bridge runs from the Python entrypoint on Windows, Linux, and macOS. The
included `.bat` launchers and detached PowerShell supervisor are Windows-only;
on Linux or macOS, run the Python entrypoint directly or provide an equivalent
process supervisor.

## Overview
Instead of baking heavy Discord SDKs directly into the C++ desktop app, LzyDownloader exposes a secure local API (`127.0.0.1:<configured-port>`, default `8765`). This Python bot listens for Discord slash commands and authorized DMs, communicates with the local C++ API, and provides real-time progress updates directly in Discord. The bridge reads the app-local `api_port.txt` discovery file, so changing the port in LzyDownloader's Advanced Settings does not require a bridge configuration change.

## Available Commands
*Project Requirement: This list must be kept updated as new commands are added to the bot.*
- `/audio <url>` - Start a new audio-only download.
- `/downloads` - List active Discord-tracked downloads and their job IDs.
- `/cancel <job_id>` - Request cancellation of an active download.
- `/clear_failed` - Clear Discord-owned inactive recovery jobs (failed, stopped, errored, or completed) from `downloads_backup.json`.
- `/download <url>` - Download a media URL, trying video first and using the gallery fallback when yt-dlp reports no video and gallery-dl supports the URL.
- `/gallery <url>` - Download an image gallery with `gallery-dl`.
- `/help` - List all available commands.
- `/ping` - Ping the bot to check its status.
- `/retry_failed` - Retry Discord-owned failed, stopped, or errored recovery jobs from `downloads_backup.json`.
- `/stop` - Gracefully shut down the Discord bot.

`/help` is available to everyone so users can discover the project and its
setup instructions. All other slash commands and direct-message actions are
private to the authorized user. The
`job_id` argument supports Discord autocomplete, which lists currently tracked
jobs by title and ID. Cancellation is asynchronous: the command confirms that
the request was accepted, and the original progress message is updated when
the C++ backend emits the terminal `Cancelled`/`Canceled` webhook state.

Authorized users can also DM the bot an HTTP/HTTPS URL to start a download
without using a slash command. DM URLs use the same video-first and eligible
gallery-fallback behavior as `/download`. Use `/gallery` to start directly with
gallery-dl, or `/audio` for audio extraction. DM text and the
`/download`, `/audio`, and `/gallery` URL values may contain shared text or
Markdown links, and the bot extracts the HTTP(S) link target, including from
Android share messages. In DMs, send `ping` to verify that the bot is online or
`cancel <job_id>` to request cancellation. Other users receive setup
instructions instead of a silent response.

## Features
- **Slash Commands:** Supports `/download <url>`, `/audio <url>`, `/gallery <url>`, `/downloads`, `/cancel <job_id>`, `/retry_failed`, `/clear_failed`, `/help`, `/ping`, and `/stop`.
- **Self-serve Setup Guidance:** Public `/help` and unauthorized command/DM
  responses link users to LzyDownloader and explain how to run the bridge with
  their own Discord bot; the authorized owner's online notification remains a
  concise status message.
- **Direct Message Downloads:** Send the bot a URL or text containing an
  HTTP(S) link in DMs; Markdown link targets are extracted before enqueueing.
- **Offline DM Catch-Up:** On startup, the bot checks recent authorized DM history for missed messages containing HTTP(S) links and starts unacknowledged requests oldest-first, while skipping extracted URLs already tracked as Discord-origin jobs. GUI-origin downloads do not suppress a missed Discord request.
- **Coordinator attach:** If the Local API is unavailable, the bot launches
  `--server --exit-after`. That starts a headless coordinator when needed or
  attaches to an existing GUI coordinator without creating a second queue. On
  Windows the bridge does not force a hidden first-show state; LzyDownloader
  keeps its server window hidden until a GUI activation request. That request
  preserves `--exit-after`, so the visible app closes after the queue becomes
  idle.
- **Startup Recovery:** The bot reconnects only to Discord-owned active downloads recorded in `downloads_backup.json`; it does not announce GUI-submitted downloads or rewrite the shared coordinator backup during startup. A request/expanded-child ID mismatch is recovered by normalized URL and download type.
- **Restart-Safe Discord Status:** Discord job provenance and active Discord channel/message IDs are saved atomically in a bridge-owned state file so a bot restart edits the original status message instead of posting a new one. Legacy jobs are migrated only when a matching progress message is found in the most recent 100 DMs and the backup identity is unambiguous; duplicate legacy status messages are updated together. A missing or corrupt state file is treated as empty and does not prevent startup.
- **Dynamic URL Expansion:** Seamlessly maps internal ID changes from URL expansions (e.g., YouTube Shorts or playlists) back to the original Discord request to keep the UI perfectly synced.
- **Failed Job Recovery:** Discord-owned failed, stopped, or errored backup entries can be retried without restarting the bot; GUI-owned entries are left alone.
- **Recovery Deduplication:** `/retry_failed` collapses equivalent failed/stopped entries by generic URL identity and download type before submitting API requests; URL normalization has no extractor-specific branches.
- **Inactive Job Cleanup:** Discord-owned failed, stopped, errored, and completed backup entries can be cleared after archiving the previous backup file; other coordinator entries are preserved.
- **Backup Archiving:** Recovery and clear operations preserve old `downloads_backup.json` files as `.bak` archives and prune older bridge-created archives.
- **Lifecycle Notifications:** Sends a DM to the authorized user when the bot connects to Discord and when it gracefully shuts down.
- **Queue-Finished Notification:** When the last tracked job reports a terminal state and bridge tracking drains, the bot sends `✅ All downloads are finished!` by DM. This confirms the batch has ended, including failed or cancelled jobs; each original message shows its result.
- **Shared Preferences:** Downloads use the same LzyDownloader preferences configured in the GUI; the bridge does not maintain a separate settings file.
- **Live Progress Bars:** Updates Discord messages with a compact Unicode progress bar, ETA, download speed, dynamic queue position, and status. Worker progress at 100% is displayed as “Finalizing download...” at 99% until the C++ manager confirms completion or failure. For multi-stream downloads, the bridge prefers the C++ `overall_progress` field because ordinary `progress` is scoped to the current stream and can reset during video/audio handoff; stale lower aggregate updates are ignored while the job is active, observed child IDs stay correlated to the parent, and an unseen child's URL-matched terminal event is ignored as potentially stale.
- **Unsupported-link cleanup:** Generic non-interactive validation failures from LzyDownloader are delivered as terminal webhook errors, shown with the diagnostic in Discord, and removed from active bridge tracking immediately.
- **Early Job Tracking:** Each enqueue request receives a bridge-generated job ID before the API call, so validation failures that arrive by webhook can still be matched to the original Discord message.
- **Completion Status:** Updates the original Discord progress message with a final completion or failure status after the C++ manager finishes post-processing and final-file movement; yt-dlp's intermediate `Complete` progress update does not close the Discord job.
- **Remote Cancellation:** `/downloads` exposes active job IDs and `/cancel` sends an authenticated `POST /cancel` request to LzyDownloader; the final cancellation is delivered through the normal webhook event.
- **Intentional Re-downloads:** Bot enqueue requests explicitly confirm archive override, so a URL already completed in the shared archive does not wait for the GUI duplicate-download dialog.
- **Message Sanitization:** Safely escapes markdown and spoiler tags from dynamic content (like video titles and status text) to ensure clean formatting in the Discord UI.
- **Secure Communication:** Uses auto-generated local API tokens so only the bot can communicate with the local application.
- **Single-Instance Guard:** Prevents accidentally running multiple bridge processes at the same time.
- **Sleep/Wake Recovery:** The bridge watches prolonged Discord Gateway loss and exits after a bounded recovery period so the Windows supervisor can restart it; `on_ready` and `on_resumed` clear the watchdog after a successful reconnect. The launcher also prevents duplicate supervisor loops. `/stop` and the stop script write the shutdown marker before exiting so an intentional stop is not restarted.
- **Non-Blocking Launcher:** The Windows start script returns immediately after starting its detached supervisor, while the supervisor continues managing the bridge in the background.
- **Coordinator-Safe Cleanup:** The bridge does not terminate LzyDownloader when it exits because the coordinator may own the visible GUI or other automation work. Recovery state remains available for the next bridge session.
- **Persistent Diagnostics:** Bridge output, `discord.py`/`aiohttp` diagnostics, and uncaught Python tracebacks are written to `bot.log` beside the bridge script. Incoming webhook payloads are also logged for troubleshooting, so protect this file because it may contain requested URLs, titles, or backend error text. The active file rotates at 10 MB; archived files are timestamped and five are retained.

## Prerequisites
- Python 3.9+ (Required for `asyncio.to_thread` support)
- [LzyDownloader](https://github.com/vincentwetzel/lzy-downloader) installed on your machine.
- A registered Discord Bot application with a valid token.

## Setting Up The Discord Bot
1. Go to the [Discord Developer Portal](https://discord.com/developers/applications).
2. Click **New Application** in the top right and give it a name.
3. Navigate to the **Bot** tab on the left sidebar.
4. Click **Reset Token** or **Copy** and save the generated token. This is your `DISCORD_BOT_TOKEN`.
5. To invite the bot to your server, go to **OAuth2 > OAuth2 URL Generator** in the sidebar.
6. Check the `bot` and `applications.commands` scopes.
7. Copy the generated URL, paste it into your browser, and select the server to invite your bot to.

## Installation
1. Clone this repository.
2. Create and activate a repository-local virtual environment, then install the required Python packages:
   ```bash
   python -m venv .venv
   # Windows: .venv\\Scripts\\activate
   # Linux/macOS: source .venv/bin/activate
   python -m pip install -r requirements.txt
   ```
3. Copy `.env.example` to `.env` in the root of the project, then fill in your Discord bot token, authorized user ID, and LzyDownloader executable path:
   ```env
   DISCORD_BOT_TOKEN=your_discord_bot_token_here
   AUTHORIZED_USER_ID=your_user_id_here
   LZY_EXECUTABLE_PATH=<path-to-LzyDownloader-executable>
   ```
4. To get your Discord user ID, enable Developer Mode in Discord (`Settings > Advanced > Developer Mode`), then right-click your profile and select **Copy User ID**.
5. In the Discord Developer Portal, enable the **Message Content Intent** for the bot if you want direct-message URL downloads.

For local type checking, keep the `.venv` selected as the VSCode Python interpreter and run `pyright`. The repository's `pyrightconfig.json` is also used by Pylance and targets Python 3.9 for cross-platform compatibility.

## Usage
Run the bot via the command line:
```bash
python lzy_downloader_discord_bridge.py
```

On Windows, you can also use the helper scripts:
```bat
start_lzy_downloader_discord_bridge.bat
stop_lzy_downloader_discord_bridge.bat
```

On Linux and macOS, run `python lzy_downloader_discord_bridge.py` directly and
manage it with the host operating system's service or process supervisor.

Once the bot is online, open Discord and run:
```text
/download url:https://www.youtube.com/watch?v=...
/audio url:https://www.youtube.com/watch?v=...
/gallery url:https://example.test/gallery/123
/downloads
/cancel job_id:<job-id-from-downloads>
```

The bot starts the download locally on your PC and reports progress in Discord.
Use `/gallery` to route a URL directly through the C++ app's `gallery-dl`
pipeline, which requires `gallery-dl`, FFmpeg, and FFprobe. `/download` and
plain DM links try video first and pivot to gallery when yt-dlp reports no
video and gallery-dl supports the URL. Use `/downloads` to
view Discord-tracked job IDs, `/cancel` to request cancellation, `/retry_failed`
to requeue Discord-owned failed, stopped, or errored jobs, and `/clear_failed`
to remove Discord-owned inactive backup entries after archiving the previous
backup. GUI-submitted jobs are not listed, retried, or cleared by these
commands. If the worker is unavailable, the bridge reloads
`LZY_EXECUTABLE_PATH` from `.env` before attempting a launch, so path changes
take effect without restarting the bridge.

The bot receives progress and terminal states through the local webhook at
`127.0.0.1:8766/webhook`; it does not poll the C++ `/status` endpoint for live
Discord updates. Cancellation remains pending until the backend reports a
`Cancelled` or `Canceled` terminal state.

For direct messages, send `cancel <job-id>` to request cancellation. The bridge
only forwards cancellation for a job currently in its
active tracking table; it never starts a replacement downloader process for
this operation.

## Runtime Files
- API token: `<platform data root>/LzyDownloader/api_token.txt`
- API port discovery: `<platform data root>/LzyDownloader/api_port.txt`
- Shared backup queue: `<platform data root>/LzyDownloader/downloads_backup.json`
- Discord status and ownership state: `<platform data root>/LzyDownloader/Server/discord_message_state.json` (Discord job IDs, URLs, download types, and active message references; written atomically. Message references are removed at terminal state while job provenance remains available for failed-job recovery.)
- Bridge-created recovery archives: `<platform data root>/LzyDownloader/downloads_backup.json.*.bak`
- Example environment template: `.env.example`
- Bridge log: `bot.log` beside `lzy_downloader_discord_bridge.py`; rotated archives use names such as `bot_2026-08-12_231530.log` and five are retained. Logs can contain webhook URLs, titles, and errors; restrict access to them.

The platform data root follows the same locations as the C++ application.
Resolved local paths are kept inside the machine and are redacted from
Discord responses.

## Architecture
Read [ARCHITECTURE.md](ARCHITECTURE.md) for technical context on the local API schema, auth flow, recovery behavior, and state management. Read [AGENTS.md](AGENTS.md) for the active background actors.

## Development & Contributing
When contributing to the codebase, keep Python code PEP 8 compliant and include type hints for function arguments and return types.

### Validation

Run the Discord bridge tests from this repository before pushing:

```bash
python -m pytest -q tests -p no:cacheprovider
```

For changes that touch the shared C++ Local API, coordinator lifecycle,
webhook payloads, or browser-companion boundary, validate the matching
repositories as well:

1. Run the focused or cached C++ tests in the main LzyDownloader repository,
   then its full `tests/run_headless_tests.py` suite. Prefer native Windows for
   Windows workflow failures; WSL/Linux is a portable fallback but cannot
   reproduce Windows-specific loader or heap failures.
2. Run `npm test` and the native-host smoke harness in the browser-extension
   repository when the browser boundary is affected.
3. Use separate build directories for reruns and require `Result: PASS` from
   the full C++ suite before pushing a cross-repository change.

The Discord bridge's Python tests validate bridge behavior only; they do not
replace the desktop Qt suite or the browser-companion smoke checks.
