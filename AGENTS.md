# Application Agents

This document outlines the primary actors running in the LzyDownloader Discord Bridge environment.

## 1. The Interaction Agent (Discord Bot)
The primary Python process (`lzy_downloader_discord_bridge.py`) that maintains a connection to the Discord Gateway.

- **Lifecycle:** Runs continuously until `/stop`, `stop_lzy_downloader_discord_bridge.bat`, or process shutdown closes it. `/stop` and the stop batch file write the supervisor shutdown marker before intentional exit. A prolonged Discord Gateway outage causes a clean exit for the detached supervisor to restart; the start batch file prevents duplicate supervisor loops.
- **Tasks:**
  - Listens for `/download`, `/audio`, `/gallery`, `/downloads`, `/cancel`, `/retry_failed`, `/clear_failed`, `/help`, `/ping`, and `/stop`; `/help` is public and all other commands are restricted to the authorized Discord user.
  - Accepts HTTP(S) links embedded in authorized direct-message text,
    including Markdown links, as video-first requests. The C++ manager may
    pivot eligible no-video failures to gallery downloads when bundled
    gallery-dl extractor data matches. `/gallery` explicitly starts with the
    gallery worker. Other DM users receive self-hosting setup guidance.
  - `/download`, `/audio`, and `/gallery` URL arguments accept shared text and
    Markdown. `/download` and plain DM links submit the video type; C++ may
    pivot eligible failures to gallery. `/gallery` submits the gallery type
    directly, and C++ reports missing tool requirements.
  - Scans recent authorized direct messages on startup and queues unacknowledged
    offline requests containing HTTP(S) links oldest-first, while skipping
    extracted URLs already tracked as Discord-origin jobs to avoid duplicates.
  - Sends concise online and offline notification DMs to the authorized user when connecting or gracefully shutting down; setup links are reserved for public `/help` and unauthorized-user guidance.
  - Sends the authorized user a brief green-check DM when the last tracked download reports a terminal webhook state and bridge tracking drains; the notice means the tracked batch is finished, including failed or cancelled jobs.
  - Checks the health of the local C++ API and asks the shared downloader
    coordinator to expose it when necessary; it never terminates that
    coordinator on bridge shutdown.
  - Reads and validates the coordinator-wide local bearer token under the
    platform data root: `%LOCALAPPDATA%` on Windows, XDG data or
    `~/.local/share` on Linux, and `~/Library/Application Support` on macOS.
  - Hosts an asynchronous webhook listener (`aiohttp`) to receive push updates from the C++ app.
  - Formats webhook JSON payloads into compact Unicode progress bars, displays real-time queue positions, and updates Discord messages with a debounce mechanism. The C++ worker's intermediate `Complete` update is not terminal; display it as `Finalizing download...` below 100% until the manager sends its terminal `Completed` or `Failed` event after post-processing and final-file movement.
  - Uses the C++ `overall_progress` webhook field for multi-stream jobs so Discord percentages remain monotonic across video/audio stream handoff.
  - Treats terminal webhook state as monotonic, ignoring late non-terminal progress events from a completed child; remembers observed child UUIDs for routing, and ignores terminal events from unseen children matched only by URL so stale cancellation cannot close a newer request. A previously unseen non-terminal child UUID for the same tracked parent reopens that parent for a retry or explicit re-download.
  - Tracks active download jobs and updates the original message with a final status when individual downloads complete.
  - Sends authenticated cancellation requests for active job IDs and recognizes `Cancelled`/`Canceled` webhook states as terminal.
  - Generates and registers a UUID before each new enqueue request, passing it as both `job_id` and `id` so asynchronous backend validation failures remain associated with the originating Discord message.
  - Pre-registers caller-supplied job IDs before enqueueing so asynchronous validation failures can be matched, reported, and removed immediately.
  - Pre-registers only Discord-owned queued jobs before launching the C++ worker so startup webhook events cannot arrive before bridge tracking exists; GUI-submitted jobs remain owned by the shared coordinator and are not announced or retried by the bridge.
  - Buffers bounded webhook events received while startup recovery is registering jobs, then replays them after recovery; persisted message state also matches expanded child IDs by normalized URL and download type.
  - Persists Discord job provenance and active Discord message references with atomic state-file replacement; failed jobs remain identifiable after terminal messages close, and the bridge reconnects only Discord-owned jobs after restart. Missing or corrupt state is recoverable, while legacy progress messages are migrated from at most 100 recent DM messages only when their backup URL identity is unambiguous.
  - Sanitizes dynamic webhook text (like titles and status updates) to prevent accidental Discord markdown rendering, and redacts Windows, POSIX, and local file-URI paths before diagnostic text is sent to Discord.
  - Reads the coordinator-owned `downloads_backup.json` from the platform data
    root to reconnect Discord-owned jobs and retry or clear their inactive
    recovery entries. Durable bridge provenance is stored alongside Discord
    message references; startup recovery does not rewrite the shared backup.
  - Uses extractor-independent URL identity normalization to avoid re-queueing equivalent recovery entries or offline DM requests that differ only by tracking/share parameters.
  - Includes backend `error` diagnostics in terminal Discord messages when supplied by a webhook.
  - Archives previous backup files before recovery cleanup so recovery state is not discarded silently.
  - Clears the Gateway recovery watchdog from `on_ready` and `on_resumed` so a successful reconnect is not mistaken for a prolonged outage.
  - Uses a local single-instance lock so only one bridge process runs at a time.
  - Reloads `.env` immediately before launching the worker, allowing an updated `LZY_EXECUTABLE_PATH` to be used without restarting the bridge.
  - Writes bridge, library, exception, and incoming webhook diagnostics to `bot.log`; log files may contain URLs, titles, backend errors, and local diagnostic details and must be treated as sensitive local data. Resolved local paths must not be included in Discord-facing messages.

## 2. The Download Worker Agent (C++ App)
The per-user LzyDownloader Qt6 coordinator, which can run headlessly or expose
the GUI without changing queue ownership.

- **Lifecycle:** Started or attached to on demand by the Interaction Agent via
  CLI (`--server --exit-after`). A secondary launch exits successfully after it
  asks an existing GUI coordinator to expose the API. The bridge never kills a
  coordinator because it may also be serving the user's GUI. On Windows, the
  bridge must not pass `STARTF_USESHOWWINDOW` with `SW_HIDE`; server-mode window
  visibility is managed by LzyDownloader so a later GUI activation can show
  the owner. Activation preserves explicit `--exit-after`, which remains in
  effect once the shared queue becomes idle.
- **Tasks:**
  - Processes the actual media downloads.
  - Applies the user's shared LzyDownloader GUI preferences from the main application settings.
  - Calculates speeds, ETAs, progress metrics, and job statuses.
  - Exposes these metrics over the local HTTP server
    (`127.0.0.1:<configured-port>`, default `8765`). The bridge reads the
    desktop app-local `api_port.txt` discovery file before API requests.
  - Pushes live state changes to the Interaction Agent via an HTTP `POST` webhook (`127.0.0.1:8766/webhook`).
  - Includes `parent_id` and `url` alongside the `job_id` in its webhook payloads, allowing the bridge to map expanded child jobs back to the original Discord requests.
  - Persists shared queue recovery data as
    `LzyDownloader/downloads_backup.json`, matching the bridge's Windows,
    Linux, and macOS token/backup locations.
  - Uses `LzyDownloader/api_port.txt` as the shared Local API port discovery
    file; an absent or invalid file falls back to port `8765`.

## 3. Development Requirements

Windows, Linux, and macOS are first-class supported platforms for the bridge.
Every path, process, launcher, and documentation change must preserve all
three platforms; Windows-only behavior must have an explicit platform guard
and an equivalent POSIX implementation or documented prerequisite.
The Python entrypoint is the portable runtime boundary; the checked-in batch
launchers and PowerShell supervisor are Windows-only conveniences, so POSIX
deployments must run the entrypoint under an equivalent supervisor.

All code modifying or interacting with these agents must strictly adhere to the guidelines established in CODING_STANDARDS.md.

Documentation must remain synchronized across this file, `README.md`,
`ARCHITECTURE.md`, and `CHANGELOG.md` whenever command behavior, lifecycle,
local API usage, recovery behavior, or runtime files change.

## Testing and handoff

- Run `python -m pytest -q tests -p no:cacheprovider` for bridge changes. Keep tests isolated from real
  Discord credentials, user data, local API tokens, downloaded media, and
  persistent platform data roots.
- When a GitHub Actions or cross-repository test fails, reproduce the focused
  failure locally before changing workflow configuration, then run the full
  suite. Use native Windows for Windows-specific failures when available;
  WSL/Linux is a valid portable Python/Qt fallback but cannot reproduce
  Windows-specific loader or heap failures.
- For changes crossing the desktop or browser boundary, the handoff must list
  copy-pasteable commands for the bot tests, the main repository's focused and
  full headless C++ tests, and the browser repository's `npm test`/native-host
  smoke checks when applicable. State which platform-specific behavior still
  requires verification and require an explicit passing result before push.
