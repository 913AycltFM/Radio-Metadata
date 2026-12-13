import asyncio
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from app import main


class UpdateStatusRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.status_file = Path(self.temp.name) / "update-status.json"
        self.status_patch = patch.object(main, "UPDATE_STATUS_FILE", self.status_file)
        self.status_patch.start()

    def tearDown(self):
        self.status_patch.stop()
        self.temp.cleanup()

    def write_status(self, state, updated_at):
        self.status_file.write_text(json.dumps({
            "state": state,
            "message": "Working",
            "updated_at": updated_at,
        }), encoding="utf-8")

    def test_recent_starting_status_gets_launch_grace_period(self):
        self.write_status("starting", datetime.now(timezone.utc).isoformat())
        with patch("app.main.subprocess.run") as run:
            result = asyncio.run(main.update_status())
        self.assertEqual(result["state"], "starting")
        run.assert_not_called()

    def test_stale_status_with_inactive_worker_recovers_to_failed(self):
        old = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        self.write_status("running", old)
        with patch("app.main.subprocess.run", return_value=type("Result", (), {
            "stdout": "inactive\n", "returncode": 3,
        })()) as run:
            result = asyncio.run(main.update_status())
        self.assertEqual(result["state"], "failed")
        self.assertIn("no longer running", result["message"])
        run.assert_called_once()
        saved = json.loads(self.status_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["state"], "failed")

    def test_stale_status_with_active_worker_remains_running(self):
        old = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
        self.write_status("running", old)
        with patch("app.main.subprocess.run", return_value=type("Result", (), {
            "stdout": "active\n", "returncode": 0,
        })()):
            result = asyncio.run(main.update_status())
        self.assertEqual(result["state"], "running")


if __name__ == "__main__":
    unittest.main()
