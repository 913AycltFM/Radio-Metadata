import unittest
from unittest.mock import AsyncMock, patch

from app import main as app_main


class FailedOutputRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.pending_before = dict(app_main.pending_output_metadata)
        self.last_push_before = dict(app_main.last_output_push_at)
        app_main.pending_output_metadata.clear()
        app_main.last_output_push_at.clear()

    async def asyncTearDown(self):
        app_main.pending_output_metadata.clear()
        app_main.pending_output_metadata.update(self.pending_before)
        app_main.last_output_push_at.clear()
        app_main.last_output_push_at.update(self.last_push_before)

    async def test_failed_delivery_is_retained_for_retry(self):
        destination = {
            "id": "retry-destination",
            "name": "Retry destination",
            "enabled": True,
            "push_interval_seconds": 1,
        }
        metadata = {"artist": "Test Artist", "title": "Test Track"}
        app_main.pending_output_metadata[destination["id"]] = metadata

        with (
            patch("app.main.list_outputs", return_value=[destination]),
            patch(
                "app.main.deliver_output",
                new=AsyncMock(return_value={
                    "success": False,
                    "status_code": 503,
                    "message": "Temporary destination failure",
                }),
            ),
            patch("app.main.record_output_log"),
        ):
            await app_main.flush_pending_output_metadata()

        self.assertEqual(
            app_main.pending_output_metadata.get(destination["id"]),
            metadata,
            "Failed metadata must remain queued for a later retry.",
        )
        self.assertIn(destination["id"], app_main.last_output_push_at)

    async def test_newer_metadata_is_not_overwritten_by_failed_older_delivery(self):
        destination = {
            "id": "retry-destination",
            "name": "Retry destination",
            "enabled": True,
            "push_interval_seconds": 1,
        }
        old_metadata = {"artist": "Old Artist", "title": "Old Track"}
        new_metadata = {"artist": "New Artist", "title": "New Track"}
        app_main.pending_output_metadata[destination["id"]] = old_metadata

        async def fail_after_new_track(*args, **kwargs):
            app_main.pending_output_metadata[destination["id"]] = new_metadata
            return {
                "success": False,
                "status_code": 503,
                "message": "Temporary destination failure",
            }

        with (
            patch("app.main.list_outputs", return_value=[destination]),
            patch("app.main.deliver_output", new=AsyncMock(side_effect=fail_after_new_track)),
            patch("app.main.record_output_log"),
        ):
            await app_main.flush_pending_output_metadata()

        self.assertEqual(app_main.pending_output_metadata[destination["id"]], new_metadata)


if __name__ == "__main__":
    unittest.main()
