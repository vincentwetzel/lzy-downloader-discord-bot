import asyncio
import os
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1]))

import lzy_downloader_discord_bridge as bridge


class FakeMessage:
    def __init__(self, message_id, content, author_id=99, channel_id=456):
        self.id = message_id
        self.content = content
        self.author = SimpleNamespace(id=author_id)
        self.channel = SimpleNamespace(id=channel_id)


class FakeChannel:
    id = 456

    def __init__(self, messages):
        self.messages = messages

    def history(self, limit):
        async def generate():
            for message in self.messages:
                yield message

        return generate()

    async def fetch_message(self, message_id):
        raise AssertionError("the migration test should use bounded history")


class FakeWebhookRequest:
    def __init__(self, payload):
        self.payload = payload

    async def json(self):
        return self.payload


class DiscordMessageRecoveryTests(unittest.TestCase):
    def test_gallery_command_routes_to_gallery_download_type(self):
        command = bridge.client.tree.get_command("gallery")
        self.assertIsNotNone(command)
        self.assertEqual(command.description, "Download an image gallery")

        interaction = cast(Any, object())
        url = "https://example.test/gallery/123"
        with patch.object(
            bridge, "start_interaction_download", new_callable=AsyncMock
        ) as start_download:
            asyncio.run(command.callback(interaction, url))

        start_download.assert_awaited_once_with(interaction, url, "gallery")

    def test_extract_url_from_android_markdown_share(self):
        shared_text = (
            "Joe Trippi: Polling Problem "
            "[https://example.test/label](https://example.test/video?id=42)."
        )
        self.assertEqual(
            bridge.extract_url(shared_text), "https://example.test/video?id=42"
        )
        self.assertEqual(
            bridge.extract_url("Shared: https://example.test/video)."),
            "https://example.test/video",
        )
        self.assertEqual(bridge.extract_url("There is no link here."), "")

    @staticmethod
    def temporary_state_path():
        """Returns a unique repository-local state path for restricted runners."""
        return Path(__file__).parents[1] / (
            f".test-discord-message-state-{uuid.uuid4().hex}.json"
        )

    def test_message_state_round_trip(self):
        message = FakeMessage(123, "⏳ **Downloading:** **Example title**")
        state_path = self.temporary_state_path()
        try:
            with patch.object(
                bridge, "get_discord_message_state_path", return_value=str(state_path)
            ):
                bridge.remember_discord_messages(
                    "job-1", "https://example.test/video", "video", [message]
                )
                state = bridge.load_discord_message_state()

                self.assertEqual(
                    state["job-1"]["messages"][0]["message_id"], 123
                )
                bridge.forget_discord_messages("job-1")
                self.assertEqual(bridge.load_discord_message_state(), {})
                self.assertIn("job-1", bridge.load_discord_owned_jobs())
        finally:
            state_path.unlink(missing_ok=True)
            Path(str(state_path) + ".tmp").unlink(missing_ok=True)

    def test_recovery_ownership_excludes_gui_jobs_and_accepts_child_ids(self):
        discord_item = {
            "id": "child-job",
            "url": "https://example.test/video",
            "options": {"type": "video"},
        }
        gui_item = {
            "id": "gui-job",
            "url": "https://example.test/other",
            "options": {"type": "video"},
        }
        owned_jobs = {
            "parent-job": {
                "url": "https://example.test/video?utm_source=discord",
                "download_type": "video",
            }
        }

        self.assertTrue(
            bridge.is_discord_owned_backup_item(
                discord_item, owned_jobs, [discord_item, gui_item]
            )
        )
        self.assertFalse(
            bridge.is_discord_owned_backup_item(
                gui_item, owned_jobs, [discord_item, gui_item]
            )
        )

    def test_recovery_ownership_does_not_guess_when_urls_are_ambiguous(self):
        owned_jobs = {
            "discord-job": {
                "url": "https://example.test/video",
                "download_type": "video",
            }
        }
        backup_items = [
            {"id": "gui-job", "url": "https://example.test/video", "options": {"type": "video"}},
            {"id": "other-gui-job", "url": "https://example.test/video?utm_campaign=x", "options": {"type": "video"}},
        ]

        self.assertFalse(
            bridge.is_discord_owned_backup_item(
                backup_items[0], owned_jobs, backup_items
            )
        )

    def test_startup_recovery_only_migrates_legacy_items_with_unique_identity(self):
        discord_item = {"id": "discord-job", "url": "https://example.test/discord"}
        gui_item = {"id": "gui-job", "url": "https://example.test/gui"}
        ambiguous_gui_item = {"id": "gui-copy", "url": "https://example.test/discord?utm_campaign=gui"}
        backup_items = [discord_item, gui_item, ambiguous_gui_item]
        owned_jobs = {
            "discord-job": {
                "url": "https://example.test/discord",
                "download_type": "video",
            }
        }

        selected = bridge.select_discord_recovery_candidates(
            backup_items, backup_items, owned_jobs
        )

        # The unique GUI URL is eligible only for legacy-message matching;
        # the duplicate URL cannot be attributed safely to either source.
        self.assertEqual(selected, [discord_item, gui_item])

    def test_api_port_discovery_uses_valid_port_and_default_fallback(self):
        data_path = Path(__file__).parents[1] / f".test-api-port-{uuid.uuid4().hex}"
        data_path.mkdir()
        data_dir = str(data_path)
        try:
            with patch.object(bridge, "get_lzy_data_dir", return_value=data_dir):
                Path(data_dir, "api_port.txt").write_text("18765\n", encoding="ascii")
                self.assertEqual(bridge.get_lzy_api_port(), 18765)
                self.assertEqual(bridge.get_lzy_api_base_url(), "http://127.0.0.1:18765")

                Path(data_dir, "api_port.txt").write_text("70000\n", encoding="ascii")
                self.assertEqual(bridge.get_lzy_api_port(), bridge.DEFAULT_API_PORT)
        finally:
            shutil.rmtree(data_path, ignore_errors=True)

    def test_legacy_history_migration_finds_all_duplicate_status_messages(self):
        messages = [
            FakeMessage(1, "🟢 **LzyDownloader Discord Bridge is now online!**"),
            FakeMessage(2, "⏳ **Downloading:** **Example title**"),
            FakeMessage(3, "⏳ **Downloading:** **Example title**"),
        ]
        item = {
            "id": "job-1",
            "url": "https://example.test/video",
            "options": {"initial_title": "Example title"},
        }
        bot = bridge.LzyBot()
        cast(Any, bot._connection).user = SimpleNamespace(id=99)

        state_path = self.temporary_state_path()
        try:
            with patch.object(
                bridge, "get_discord_message_state_path", return_value=str(state_path)
            ):
                found = asyncio.run(
                    bot.find_recovery_messages(
                        cast(bridge.discord.abc.Messageable, FakeChannel(messages)),
                        [item],
                    )
                )
        finally:
            state_path.unlink(missing_ok=True)
            Path(str(state_path) + ".tmp").unlink(missing_ok=True)

        self.assertEqual([message.id for message in found[0]], [2, 3])

    def test_recovery_matches_saved_parent_state_to_child_backup_id(self):
        message = FakeMessage(12, "⏳ **Downloading:** **Example title**")
        item = {
            "id": "child-job",
            "url": "https://example.test/video?utm_source=discord",
            "options": {"download_type": "video", "initial_title": "Example title"},
        }
        state_path = self.temporary_state_path()
        try:
            with patch.object(
                bridge, "get_discord_message_state_path", return_value=str(state_path)
            ):
                bridge.remember_discord_messages(
                    "parent-job",
                    "https://example.test/video",
                    "video",
                    [message],
                )
                bot = bridge.LzyBot()
                cast(Any, bot._connection).user = SimpleNamespace(id=99)
                found = asyncio.run(
                    bot.find_recovery_messages(
                        cast(bridge.discord.abc.Messageable, FakeChannel([message])),
                        [item],
                    )
                )
        finally:
            state_path.unlink(missing_ok=True)
            Path(str(state_path) + ".tmp").unlink(missing_ok=True)

        self.assertEqual([found_message.id for found_message in found[0]], [12])

    def test_prune_retains_parent_state_for_child_backup_id(self):
        message = FakeMessage(13, "⏳ **Downloading:** **Example title**")
        item = {
            "id": "child-job",
            "url": "https://example.test/video",
            "options": {"download_type": "video"},
        }
        state_path = self.temporary_state_path()
        try:
            with patch.object(
                bridge, "get_discord_message_state_path", return_value=str(state_path)
            ):
                bridge.remember_discord_messages(
                    "parent-job", item["url"], "video", [message]
                )
                bridge.prune_discord_message_state([item])
                state = bridge.load_discord_message_state()
        finally:
            state_path.unlink(missing_ok=True)
            Path(str(state_path) + ".tmp").unlink(missing_ok=True)

        self.assertIn("parent-job", state)

    def test_startup_webhook_is_buffered_until_recovery_registration(self):
        bot = bridge.LzyBot()
        parent_id = "parent-job"
        payload = {
            "job_id": "child-job",
            "parent_id": parent_id,
            "url": "https://example.test/video",
            "status": "Downloading",
            "progress": 42,
        }

        response = asyncio.run(
            bot.handle_webhook(
                cast(bridge.web.Request, FakeWebhookRequest(payload))
            )
        )
        self.assertEqual(response.status, 202)
        self.assertIn("child-job", bot.pending_webhooks)

        bot.active_jobs[parent_id] = bridge.build_active_job_data(payload["url"])
        bot.startup_recovery_complete = True
        bot._apply_webhook_data(bot.pending_webhooks.pop("child-job"))

        self.assertEqual(bot.active_jobs[parent_id]["progress"], 42)

    def test_gateway_connection_clears_recovery_watchdog(self):
        bot = bridge.LzyBot()
        bot.gateway_disconnect_started_at = 123.0
        bot.gateway_disconnect_event = asyncio.Event()
        bot.gateway_disconnect_event.set()

        bot._mark_gateway_connected()

        self.assertIsNone(bot.gateway_disconnect_started_at)
        self.assertFalse(bot.gateway_disconnect_event.is_set())

    def test_queue_backup_uses_shared_coordinator_directory(self):
        with patch.object(bridge, "get_lzy_data_dir", return_value="/shared/LzyDownloader"):
            self.assertEqual(
                bridge.get_download_backup_path(),
                os.path.join("/shared/LzyDownloader", "downloads_backup.json"),
            )
            self.assertEqual(
                bridge.get_discord_message_state_path(),
                os.path.join(
                    "/shared/LzyDownloader", "Server", "discord_message_state.json"
                ),
            )

    def test_queue_backup_reads_legacy_file_until_coordinator_migrates_it(self):
        shared_dir = "/shared/LzyDownloader"
        legacy_path = os.path.join(shared_dir, "Server", "downloads_backup.json")
        with patch.object(bridge, "get_lzy_data_dir", return_value=shared_dir), \
             patch.object(bridge.os.path, "exists", side_effect=lambda path: path == legacy_path):
            self.assertEqual(bridge.get_download_backup_path(), legacy_path)

    def test_cleanup_does_not_terminate_shared_coordinator(self):
        process = Mock()
        process.poll.return_value = None
        previous_process = bridge._lzy_process
        try:
            bridge._lzy_process = process
            bridge.cleanup_subprocess()
            process.terminate.assert_not_called()
            self.assertIsNone(bridge._lzy_process)
        finally:
            bridge._lzy_process = previous_process

    def test_terminal_enqueue_rejection_closes_tracked_job(self):
        bot = bridge.LzyBot()
        job_id = "pending-request-job"
        url = "https://example.test/video"
        bot.active_jobs[job_id] = bridge.build_active_job_data(url)

        response = asyncio.run(
            bot.handle_webhook(
                cast(
                    bridge.web.Request,
                    FakeWebhookRequest(
                        {
                            "job_id": job_id,
                            "url": url,
                            "status": "failed",
                            "error": "Another download request is already being processed.",
                        }
                    ),
                )
            )
        )

        self.assertEqual(response.status, 200)
        self.assertTrue(bot.active_jobs[job_id]["is_final"])
        self.assertEqual(bot.active_jobs[job_id]["final_status"], "failed")
        self.assertEqual(
            bot.active_jobs[job_id]["error"],
            "Another download request is already being processed.",
        )

    def test_completion_dm_is_sent_once_when_tracked_jobs_drain(self):
        tracked_client = bridge.client
        old_jobs = tracked_client.active_jobs
        old_count = tracked_client.active_job_count
        old_lock = tracked_client.jobs_lock
        old_closing = tracked_client.closing
        try:
            tracked_client.active_jobs = {
                job_id: {"is_final": True}
                for job_id in ("first-job", "last-job")
            }
            tracked_client.active_job_count = 2
            tracked_client.jobs_lock = asyncio.Lock()
            tracked_client.closing = False
            user = SimpleNamespace(send=AsyncMock())
            fetch_user = AsyncMock(return_value=user)

            async def unregister_jobs() -> None:
                with patch.object(bridge, "AUTHORIZED_USER_ID", "123"), \
                     patch.object(bridge, "forget_discord_messages"), \
                     patch.object(tracked_client, "fetch_user", fetch_user):
                    await bridge.unregister_active_job("first-job")
                    fetch_user.assert_not_awaited()
                    await bridge.unregister_active_job("last-job")
                    await bridge.unregister_active_job("last-job")

            asyncio.run(unregister_jobs())

            fetch_user.assert_awaited_once_with(123)
            user.send.assert_awaited_once_with(
                bridge.DOWNLOADS_FINISHED_MESSAGE
            )
            self.assertEqual(tracked_client.active_job_count, 0)
        finally:
            tracked_client.active_jobs = old_jobs
            tracked_client.active_job_count = old_count
            tracked_client.jobs_lock = old_lock
            tracked_client.closing = old_closing

    def test_stream_complete_does_not_close_job_before_finalization(self):
        bot = bridge.LzyBot()
        job_id = "post-processing-job"
        url = "https://example.test/video"
        bot.active_jobs[job_id] = bridge.build_active_job_data(url)

        for status in ("Complete", "Applying metadata..."):
            response = asyncio.run(
                bot.handle_webhook(
                    cast(
                        bridge.web.Request,
                        FakeWebhookRequest(
                            {"job_id": job_id, "url": url, "status": status}
                        ),
                    )
                )
            )
            self.assertEqual(response.status, 200)
            self.assertFalse(bot.active_jobs[job_id]["is_final"])

        response = asyncio.run(
            bot.handle_webhook(
                cast(
                    bridge.web.Request,
                    FakeWebhookRequest(
                        {
                            "job_id": job_id,
                            "url": url,
                            "status": "Completed",
                            "progress": 100,
                        }
                    ),
                )
            )
        )

        self.assertEqual(response.status, 200)
        self.assertTrue(bot.active_jobs[job_id]["is_final"])
        self.assertEqual(bot.active_jobs[job_id]["final_status"], "completed")

    def test_retry_child_reopens_parent_after_old_terminal_event(self):
        bot = bridge.LzyBot()
        parent_id = "retry-parent"
        url = "https://x.com/example/status/123"
        bot.active_jobs[parent_id] = bridge.build_active_job_data(url)

        old_terminal = bot._apply_webhook_data(
            {
                "job_id": "old-child",
                "parent_id": parent_id,
                "url": url,
                "status": "Cancelled",
                "progress": 0,
            }
        )
        self.assertEqual(old_terminal.status, 200)
        self.assertTrue(bot.active_jobs[parent_id]["is_final"])

        replacement = bot._apply_webhook_data(
            {
                "job_id": "replacement-child",
                "parent_id": parent_id,
                "url": url,
                "status": "Queued",
                "progress": 0,
            }
        )
        self.assertEqual(replacement.status, 200)
        self.assertFalse(bot.active_jobs[parent_id]["is_final"])
        self.assertEqual(bot.active_jobs[parent_id]["status_text"], "Queued")

        late_old_progress = bot._apply_webhook_data(
            {
                "job_id": "old-child",
                "parent_id": parent_id,
                "url": url,
                "status": "Downloading",
                "progress": 42,
            }
        )
        self.assertEqual(late_old_progress.status, 200)
        self.assertEqual(bot.active_jobs[parent_id]["progress"], 0)

    def test_unobserved_stale_child_terminal_does_not_close_new_request(self):
        bot = bridge.LzyBot()
        parent_id = "new-request"
        url = "https://www.youtube.com/watch?v=example123"
        bot.startup_recovery_complete = True
        bot.active_jobs[parent_id] = bridge.build_active_job_data(url)

        stale_terminal = bot._apply_webhook_data(
            {
                "job_id": "previous-child",
                "url": url,
                "status": "Cancelled",
                "progress": 0,
            }
        )
        self.assertEqual(stale_terminal.status, 200)
        self.assertFalse(bot.active_jobs[parent_id]["is_final"])

        queued_child = bot._apply_webhook_data(
            {
                "job_id": "replacement-child",
                "url": url,
                "status": "Queued",
                "progress": -1,
            }
        )
        self.assertEqual(queued_child.status, 200)
        self.assertEqual(
            bot.active_jobs[parent_id]["status_text"], "Queued"
        )

        child_progress = bot._apply_webhook_data(
            {
                "job_id": "replacement-child",
                "status": "Downloading video stream...",
                "progress": 12,
            }
        )
        self.assertEqual(child_progress.status, 200)
        self.assertEqual(bot.active_jobs[parent_id]["progress"], 12)

    def test_secondary_server_exit_waits_for_existing_api(self):
        process = Mock()
        process.poll.return_value = 0
        response = Mock(status_code=200)
        previous_process = bridge._lzy_process
        try:
            with patch.object(bridge, "get_lzy_api_key", side_effect=[None, "shared-token"]), \
                 patch.object(bridge, "load_dotenv"), \
                 patch.object(bridge.os.path, "exists", return_value=True), \
                 patch.object(bridge, "validate_windows_executable_loadable"), \
                 patch.object(bridge.subprocess, "Popen", return_value=process) as popen_mock, \
                 patch.object(bridge.requests, "get", return_value=response), \
                 patch.object(bridge.time, "sleep"):
                bridge.check_api_health()
            process.terminate.assert_not_called()
            self.assertNotIn("startupinfo", popen_mock.call_args.kwargs)
        finally:
            bridge._lzy_process = previous_process


if __name__ == "__main__":
    unittest.main()
