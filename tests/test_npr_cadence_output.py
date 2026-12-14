import asyncio
import json
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

import httpx

from app.outputs import check_npr_cadence, deliver_npr_cadence
from app.main import OutputCreate


class NPRCadenceOutputTests(unittest.TestCase):
    def setUp(self):
        self.destination = {
            "transport": "nprcadence",
            "cadence_base_url": "https://cadence.nprstations.org",
            "cadence_channel_id": "97d5e0e2-983a-4694-9ebe-1d628a009c77",
            "cadence_client_id": "test-client",
            "cadence_client_secret": "test-secret",
            "cadence_timezone": "America/Chicago",
        }
        self.metadata = {
            "artist": "Test Artist",
            "title": "Test Track",
            "album": "Test Album",
            "art": "https://images.example/art.jpg",
            "duration": 215,
            "played_at": "2026-12-10T18:30:00Z",
        }

    def run_sender(self, handler, metadata=None):
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await deliver_npr_cadence(self.destination, metadata or self.metadata, client)
        return asyncio.run(run())

    def test_posts_song_to_episode_covering_play_start(self):
        requests = []
        def handler(request):
            requests.append(request)
            if request.url.path == "/api/cadence/auth/token":
                return httpx.Response(200, json={"access_token": "access-token"})
            if request.url.path == "/api/cadence/episode":
                return httpx.Response(200, json={"episodes": [{
                    "episode": {
                        "episodeId": "episode-123",
                        "start": {"utc": "2026-12-10T17:00:00Z"},
                        "end": {"utc": "2026-12-10T21:00:00Z"},
                    }
                }]})
            if request.url.path == "/api/cadence/episode/episode-123/add-now":
                return httpx.Response(200, json={"success": True})
            return httpx.Response(404)
        result = self.run_sender(handler)
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(result["status_code"], 200)
        token_request = requests[0]
        self.assertEqual(json.loads(token_request.content), {
            "clientId": "test-client", "clientSecret": "test-secret"
        })
        episode_request = requests[1]
        self.assertEqual(episode_request.headers["Authorization"], "Bearer access-token")
        self.assertEqual(json.loads(episode_request.content)["channelId"], self.destination["cadence_channel_id"])
        song_request = requests[2]
        song = json.loads(song_request.content)
        self.assertEqual(song["title"], "Test Track")
        self.assertEqual(song["artist"], ["Test Artist"])
        self.assertEqual(song["duration"], 215000)
        self.assertEqual(song["album"], "Test Album")
        self.assertEqual(song["artworkUrl"], "https://images.example/art.jpg")
        self.assertTrue(song["start"].endswith("-06:00"))

    def test_does_not_send_when_no_episode_covers_track(self):
        def handler(request):
            if request.url.path.endswith("/auth/token"):
                return httpx.Response(200, json={"access_token": "access-token"})
            return httpx.Response(200, json={"episodes": []})
        result = self.run_sender(handler)
        self.assertFalse(result["success"])
        self.assertIn("no on-air episode", result["message"])

    def test_requires_duration_before_authentication(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={})
        metadata = {**self.metadata, "duration": None}
        result = self.run_sender(handler, metadata)
        self.assertFalse(result["success"])
        self.assertIn("valid track duration", result["message"])
        self.assertEqual(calls, [])

    def test_reports_authentication_failure_without_exposing_credentials(self):
        def handler(request):
            return httpx.Response(401, text="unauthorized")
        result = self.run_sender(handler)
        self.assertFalse(result["success"])
        self.assertEqual(result["status_code"], 401)
        self.assertNotIn("test-secret", result["message"])


    def test_connection_check_authenticates_without_writing_playlist(self):
        paths = []
        def handler(request):
            paths.append(request.url.path)
            return httpx.Response(200, json={"access_token": "access-token"})
        async def run():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                return await check_npr_cadence(self.destination, client)
        result = asyncio.run(run())
        self.assertTrue(result["success"])
        self.assertIn("No playlist entry", result["message"])
        self.assertEqual(paths, ["/api/cadence/auth/token"])

    def test_validates_channel_id_and_timezone(self):
        with self.assertRaises(ValueError):
            OutputCreate(
                name="Cadence", transport="nprcadence",
                cadence_channel_id="not-a-channel-id",
                cadence_client_id="id", cadence_client_secret="secret",
            )
        with self.assertRaises(ValueError):
            OutputCreate(
                name="Cadence", transport="nprcadence",
                cadence_channel_id=self.destination["cadence_channel_id"],
                cadence_client_id="id", cadence_client_secret="secret",
                cadence_timezone="Not/A_Real_Zone",
            )


    def test_skips_malformed_episode_time_objects_without_crashing(self):
        requests = []
        def handler(request):
            requests.append(request)
            if request.url.path.endswith("/auth/token"):
                return httpx.Response(200, json={"access_token": "access-token"})
            if request.url.path == "/api/cadence/episode":
                return httpx.Response(200, json={"episodes": [
                    {"episode": {
                        "episodeId": "bad-start",
                        "start": "not-an-object",
                        "end": {"utc": "2026-12-10T21:00:00Z"},
                    }},
                    {"episode": {
                        "episodeId": "bad-end",
                        "start": {"utc": "2026-12-10T17:00:00Z"},
                        "end": ["not-an-object"],
                    }},
                ]})
            return httpx.Response(500)
        result = self.run_sender(handler)
        self.assertFalse(result["success"])
        self.assertIn("no on-air episode", result["message"])
        self.assertEqual(len(requests), 2)
        self.assertFalse(any(request.url.path.endswith("/add-now") for request in requests))


if __name__ == "__main__":
    unittest.main()
