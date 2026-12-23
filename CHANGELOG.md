# Changelog

All notable changes to the Discord bridge are recorded here. The current
release remains `v1.2.9`; the entries below describe the unreleased working
changes documented in this repository.

## Unreleased

### Added

- **Gallery downloads:** Added the authorized `/gallery <url>` command, which
  queues the request as `download_type: gallery` for the C++ `gallery-dl`
  pipeline.

### Changed

- **Video-first gallery fallback:** Plain authorized DM URLs and `/download`
  can now complete gallery-only links through the C++ manager's one-time
  extractor-checked pivot to `gallery-dl`; `/gallery` continues to select the
  gallery worker directly. The bridge still submits default requests as video.
- **Download progress display:** Show 100% worker progress as “Finalizing
  download...” at 99% until the C++ manager reports a terminal result, so an
  in-progress sort or file move is not presented as a completed download.

### Validation

- Documented the bridge test command and the focused-then-full validation
  workflow across the Discord bot, desktop C++ application, and browser
  companion repositories, including the native Windows versus WSL/Linux
  limitations for Windows-specific loader and heap failures.

### Changed

- **Discord download ownership:** Startup reconnects only to Discord-origin jobs, keeps GUI-origin downloads out of automatic Discord progress tracking, and leaves the coordinator-owned backup untouched during startup. Retry and cleanup commands are scoped to bridge-owned jobs and preserve other shared-queue entries.
- **Download completion DM:** Send the authorized user a green-check DM when the tracked batch drains after a terminal webhook event. The notice means the batch has ended, including failed or cancelled jobs; each original message retains its detailed result.
- **Shared-link input:** Extract HTTP(S) destinations from Markdown links and
  shared text in direct messages, slash commands, and offline DM recovery.
- **Self-hosting guidance:** Public `/help` and unauthorized slash commands
  or direct messages explain how users can install LzyDownloader and run the
  bridge with their own Discord bot instead of only saying `Unauthorized` or
  staying silent. The authorized owner's online notification remains
  status-only.
- **Headless launch diagnostics:** On Windows, the bridge validates that
  LzyDownloader can load before spawning it, reports missing runtime DLLs in
  Discord. LzyDownloader manages its server-window visibility so later GUI
  activation can show the coordinator.
- **Configurable desktop API port:** The bridge now reads the C++ app-local
  `api_port.txt` discovery file and falls back to the stable `8765` default.
- **Shared coordinator support:** The bridge now uses LzyDownloader's shared
  API token and queue backup, accepts a successful secondary `--server` launch
  as an attachment to an existing GUI coordinator, and never terminates that
  coordinator during bridge shutdown. It can still pre-register recovery items
  from a legacy Server backup during the one-time desktop migration.

### Documentation

- Documented explicit `aiohttp` installation, dynamic `.env` reloads before
  worker launch, Unicode progress-bar rendering, and the sensitive contents of
  diagnostic logs.
- Documented coordinator-wide API-token discovery and the read-only legacy
  Server-token fallback used during upgrades.
- Documented that resolved local paths are redacted from Discord-facing
  diagnostics and replaced the executable-path example with a symbolic value.
- Documented Windows-only launcher/supervisor conveniences separately from the
  portable Python entrypoint and platform data-root support.

### Security

- Redacted Windows, POSIX, and local file-URI paths from API errors, worker
  launch failures, webhook terminal diagnostics, and other Discord responses.
- Removed resolved backup and executable paths from routine Discord status
  messages.

### Fixed

- **Stale child cancellation correlation:** A terminal webhook from an old child
  matched only by URL can no longer close a newer Discord request. Once a child
  is observed, its ID remains routed to the parent through progress and terminal
  updates even when later payloads omit `parent_id` and `url`.
- **Coordinator GUI and exit lifecycle:** Removed the Windows hidden startup
  flag that could suppress the coordinator's first window show, and preserved
  explicit `--exit-after` when a GUI launch reveals the running server. The
  coordinator now closes after the shared queue becomes idle.
- **Retry webhook correlation:** A retry that replaces a failed or cancelled
  backend child job now reopens the original Discord parent message and tracks
  the new child UUID, while late events from the old child remain ignored.
- **Reconnect progress recovery:** A successful Discord Gateway reconnect now
  clears the recovery watchdog instead of allowing a stale sleep/wake timer to
  shut down the healthy bridge. Startup webhook events are buffered until
  recovery registration completes, and persisted Discord messages can be
  matched when the backup uses an expanded child job ID.
- **Premature completion reporting:** The bridge no longer treats the C++
  worker's intermediate `Complete` progress update as terminal, so downloads
  remain tracked through metadata, verification, sorting, and final-file
  movement until the manager emits `Completed`.
- **Pending enqueue handling:** Discord jobs rejected while the shared
  coordinator is already validating another request now receive the terminal
  failure webhook instead of remaining tracked until the timeout.
- Made bridge token, backup, and recovery-archive discovery follow the C++
  application's Windows, Linux, and macOS data directories instead of treating
  the Windows `%USERPROFILE%` template as a literal POSIX path.

### Added

- Added restart-safe Discord status tracking. Active jobs now persist their
  Discord message references, and legacy progress messages can be recovered
  from the most recent 100 DM messages without leaving old partial-progress
  messages frozen. State writes are atomic, and missing or corrupt state does
  not prevent startup.
- Added `/downloads` to list up to 20 active bridge jobs with private job IDs,
  titles, and current statuses.
- Added `/cancel <job_id>` with autocomplete for tracked active jobs.
- Added `cancel <job_id>` and `/cancel <job_id>` support in authorized DMs.
- Added authenticated forwarding to the C++ `POST /cancel` endpoint without
  launching a new worker process.
- Added bridge-generated UUIDs for new enqueue requests, sent as both `job_id`
  and the compatibility `id` field.

### Changed

- Prolonged Discord Gateway disconnections now cause a clean bridge exit after
  a bounded recovery window, allowing the detached supervisor to restart the
  process after sleep/wake failures. The start launcher also avoids creating
  duplicate supervisor loops.
- `/stop` now writes the supervisor shutdown marker before closing, preventing
  the Windows launcher from immediately restarting the bot.
- Cancellation now remains pending until a terminal `Cancelled`/`Canceled`
  webhook event is received.
- Terminal webhook handling now recognizes cancellation states and preserves
  backend `error` diagnostics for the final Discord message.
- Validation failures that arrive asynchronously can now be matched to and
  removed from the originating Discord job because tracking is registered
  before enqueue.
- Recovery and offline-DM duplicate checks now use generic URL identity
  normalization rather than raw URL equality. Tracking and campaign query
  parameters are ignored while content-selection parameters are retained.
- `/retry_failed` deduplicates recovery entries by normalized URL identity and
  download type before submitting new jobs.
- Active Discord progress prefers the C++ `overall_progress` webhook field for
  multi-stream downloads and ignores regressive aggregate updates, preventing
  percentage resets during video/audio handoff or webhook reordering.
- Terminal webhook state is now monotonic: late non-terminal progress updates
  cannot overwrite a completed, failed, stopped, or cancelled Discord message.
- Recovery documentation now specifies the authenticated local API contract,
  webhook terminal states, request payloads, and fallback runtime paths.

### Compatibility and safety

- Legacy server-mode recovery files remain readable through a read-only
  fallback while the C++ coordinator migrates active state to the shared
  queue and token locations.
- Only the authorized Discord user can inspect active jobs or request
  cancellation.
- Dynamic titles, statuses, and backend diagnostics continue to be escaped
  before being rendered in Discord messages.
