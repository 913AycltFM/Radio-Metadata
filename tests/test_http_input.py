import json
import unittest

from app.main import read_http_input


class FakeResponse:
    def __init__(self, payload, content=None):
        self.content = content if content is not None else json.dumps(payload).encode()
        self.headers = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, traceback):
        return False

    def raise_for_status(self):
        return None

    async def aiter_bytes(self):
        for offset in range(0, len(self.content), 4096):
            yield self.content[offset:offset + 4096]


class FakeClient:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def stream(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.response


class HttpInputTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_json_configuration_returns_offline_error(self):
        result = await read_http_input(FakeClient(FakeResponse({})), {
            "id": "http-source", "name": "HTTP Source",
            "base_url": "https://example.com/metadata",
            "input_config": "{invalid",
        }, record_history=False)
        self.assertFalse(result["online"])
        self.assertIn("invalid JSON", result["error"])

    async def test_non_object_configuration_returns_clear_error(self):
        result = await read_http_input(FakeClient(FakeResponse({})), {
            "id": "http-source", "name": "HTTP Source",
            "base_url": "https://example.com/metadata",
            "input_config": "[]",
        }, record_history=False)
        self.assertFalse(result["online"])
        self.assertIn("JSON object", result["error"])

    async def test_rejects_invalid_field_mapping_shapes(self):
        for mapping in ([], {"artist": ["artist"], "title": "title"}, {"artist": "artist"}):
            result = await read_http_input(FakeClient(FakeResponse({})), {
                "id": "http-source", "name": "HTTP Source",
                "base_url": "https://example.com/metadata",
                "input_config": json.dumps({"field_mapping": mapping}),
            }, record_history=False)
            self.assertFalse(result["online"])
            self.assertIn("field mapping", result["error"].lower())

    async def test_rejects_invalid_custom_headers_and_methods(self):
        for config, expected in [
            ({"custom_headers": []}, "custom headers"),
            ({"request_method": "DELETE"}, "GET or POST"),
        ]:
            result = await read_http_input(FakeClient(FakeResponse({})), {
                "id": "http-source", "name": "HTTP Source",
                "base_url": "https://example.com/metadata",
                "input_config": json.dumps(config),
            }, record_history=False)
            self.assertFalse(result["online"])
            self.assertIn(expected, result["error"])

    async def test_empty_optional_mapping_paths_are_ignored(self):
        response = FakeResponse({"current-track": {"artist": "Artist", "title": "Track"}})
        source = {
            "id": "http-source", "name": "HTTP Source",
            "base_url": "https://example.com/metadata",
            "input_config": json.dumps({
                "field_mapping": {
                    "title": "current-track.title",
                    "artist": "current-track.artist",
                    "album": "",
                    "art": "",
                },
            }),
        }
        result = await read_http_input(FakeClient(response), source, record_history=False)
        self.assertTrue(result["online"])
        self.assertEqual(result["title"], "Track")
        self.assertEqual(result["artist"], "Artist")
        self.assertEqual(result["album"], "")
        self.assertEqual(result["art"], "")


    async def test_live365_current_track_mapping(self):
        response = FakeResponse({
            "mount-id": "a70687",
            "name": "TEXRED MUSIC",
            "current-track": {
                "title": "Christmas '87",
                "artist": "Brandon Hixson",
                "art": "https://example.com/cover.jpg",
                "duration": 251.3,
                "status": "playing",
            },
            "last-played": [],
        })
        source = {
            "id": "live365-source", "name": "TEXRED MUSIC",
            "base_url": "https://api.live365.com/station/a70687",
            "input_config": json.dumps({
                "response_format": "json",
                "field_mapping": {
                    "title": "current-track.title",
                    "artist": "current-track.artist",
                    "art": "current-track.art",
                    "duration": "current-track.duration",
                    "album": "",
                },
            }),
        }
        result = await read_http_input(FakeClient(response), source, record_history=False)
        self.assertTrue(result["online"])
        self.assertEqual(result["title"], "Christmas '87")
        self.assertEqual(result["artist"], "Brandon Hixson")
        self.assertEqual(result["art"], "https://example.com/cover.jpg")
        self.assertEqual(result["duration"], 251)
        self.assertEqual(result["album"], "")

    async def test_missing_nested_title_reports_available_json_keys(self):
        response = FakeResponse({"id": "a70687", "name": "Example Station", "stream-url": "https://example.invalid/live"})
        source = {
            "id": "http-source", "name": "HTTP Source",
            "base_url": "https://example.com/metadata",
            "input_config": json.dumps({"field_mapping": {"title": "current-track.title"}}),
        }
        result = await read_http_input(FakeClient(response), source, record_history=False)
        self.assertFalse(result["online"])
        self.assertIn("current-track.title", result["error"])
        self.assertIn("id, name, stream-url", result["error"])

    async def test_nested_json_mapping_and_bearer_auth(self):
        response = FakeResponse({"now_playing": {"song": {"artist": "Artist", "title": "Track"}}})
        client = FakeClient(response)
        source = {
            "id": "http-source", "name": "HTTP Source",
            "base_url": "https://example.com/metadata",
            "input_config": json.dumps({
                "request_method": "GET", "auth_type": "bearer",
                "auth_token": "secret-token", "custom_headers": {"X-Station": "main"},
                "field_mapping": {"artist": "now_playing.song.artist", "title": "now_playing.song.title"},
            }),
        }
        result = await read_http_input(client, source, record_history=False)
        self.assertTrue(result["online"])
        self.assertEqual(result["artist"], "Artist")
        self.assertEqual(result["title"], "Track")
        kwargs = client.calls[0][2]
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer secret-token")
        self.assertEqual(kwargs["headers"]["X-Station"], "main")

    async def test_basic_auth_and_post_method(self):
        response = FakeResponse({"title": "Track"})
        client = FakeClient(response)
        source = {
            "id": "http-source", "name": "HTTP Source", "base_url": "https://example.com/metadata",
            "input_config": json.dumps({
                "request_method": "POST", "auth_type": "basic",
                "auth_username": "radio", "auth_password": "password",
                "field_mapping": {"title": "title"},
            }),
        }
        result = await read_http_input(client, source, record_history=False)
        self.assertTrue(result["online"])
        self.assertEqual(result["title"], "Track")
        self.assertEqual(client.calls[0][0], "POST")
        self.assertEqual(client.calls[0][2]["auth"], ("radio", "password"))
        self.assertEqual(client.calls[0][2]["json"], {})

    async def test_requires_mapped_title(self):
        response = FakeResponse({"artist": "Artist"})
        client = FakeClient(response)
        source = {
            "id": "http-source", "name": "HTTP Source", "base_url": "https://example.com/metadata",
            "input_config": json.dumps({"field_mapping": {"title": "track.title"}}),
        }
        result = await read_http_input(client, source, record_history=False)
        self.assertFalse(result["online"])
        self.assertIn("Title", result["error"])

    async def test_xml_response_with_nested_paths_and_namespaces(self):
        xml = b"""<?xml version="1.0" encoding="UTF-8"?>
<nowplaying xmlns="urn:radio-metadata:test">
  <song>
    <artist>XML Artist</artist>
    <title>XML Track</title>
    <album>XML Album</album>
    <duration>215</duration>
  </song>
</nowplaying>"""
        response = FakeResponse({}, content=xml)
        client = FakeClient(response)
        source = {
            "id": "http-xml-source", "name": "HTTP XML Source",
            "base_url": "https://example.com/nowplaying.xml",
            "input_config": json.dumps({
                "response_format": "xml",
                "field_mapping": {
                    "artist": "nowplaying/song/artist",
                    "title": "nowplaying/song/title",
                    "album": "nowplaying/song/album",
                    "duration": "nowplaying/song/duration",
                },
            }),
        }
        result = await read_http_input(client, source, record_history=False)
        self.assertTrue(result["online"])
        self.assertEqual(result["artist"], "XML Artist")
        self.assertEqual(result["title"], "XML Track")
        self.assertEqual(result["album"], "XML Album")
        self.assertEqual(result["duration"], 215)
        self.assertIn("application/xml", client.calls[0][2]["headers"]["Accept"])

    async def test_invalid_xml_response_returns_error(self):
        response = FakeResponse({}, content=b"<nowplaying><title>unfinished")
        client = FakeClient(response)
        source = {
            "id": "http-xml-source", "name": "HTTP XML Source",
            "base_url": "https://example.com/nowplaying.xml",
            "input_config": json.dumps({
                "response_format": "xml",
                "field_mapping": {"title": "nowplaying/title"},
            }),
        }
        result = await read_http_input(client, source, record_history=False)
        self.assertFalse(result["online"])
        self.assertTrue(result.get("error"))

    async def test_rejects_oversized_response(self):
        response = FakeResponse({"title": "Track"}, content=b"x" * 262145)
        client = FakeClient(response)
        source = {
            "id": "http-source", "name": "HTTP Source", "base_url": "https://example.com/metadata",
            "input_config": json.dumps({"field_mapping": {"title": "title"}}),
        }
        result = await read_http_input(client, source, record_history=False)
        self.assertFalse(result["online"])
        self.assertIn("256 KiB", result["error"])


if __name__ == "__main__":
    unittest.main()
