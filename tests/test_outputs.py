import asyncio
import json
import tempfile
import xml.etree.ElementTree as ET
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app import database
from app.outputs import DEFAULT_TEMPLATE, deliver_output, render_template
from app.main import OutputCreate, output_payload, update_output


class DiscordOutputPersistenceTests(unittest.TestCase):
    def test_discord_embed_website_and_custom_fields_survive_output_payload(self):
        item = OutputCreate(
            name="Discord Now Playing",
            output_type="discord_webhook",
            transport="http",
            url="https://discord.com/api/webhooks/example/token",
            discord_url_template="https://www.913aycltfm.com/",
            discord_message_template="Now playing on {{ station.name }}:",
            discord_title_template="{{ now_playing.song.title }}",
            discord_description_template="{{ now_playing.song.artist }}",
            discord_author_template="{{ live.streamer_name }}",
            discord_thumbnail_template="{{ now_playing.song.art }}",
            discord_footer_text="La Marque Texas #1 Hit Music Station",
            discord_embed_color="#e2e2e2",
            discord_include_timestamp=False,
        )
        payload = output_payload(item)
        self.assertEqual(payload["discord_url_template"], "https://www.913aycltfm.com/")
        self.assertEqual(payload["discord_message_template"], "Now playing on {{ station.name }}:")
        self.assertEqual(payload["discord_title_template"], "{{ now_playing.song.title }}")
        self.assertEqual(payload["discord_description_template"], "{{ now_playing.song.artist }}")
        self.assertEqual(payload["discord_author_template"], "{{ live.streamer_name }}")
        self.assertEqual(payload["discord_thumbnail_template"], "{{ now_playing.song.art }}")
        self.assertEqual(payload["discord_footer_text"], "La Marque Texas #1 Hit Music Station")
        self.assertEqual(payload["discord_embed_color"], "#e2e2e2")
        self.assertFalse(payload["discord_include_timestamp"])


class OutputPushIntervalTests(unittest.TestCase):
    def test_output_push_interval_defaults_to_one_second_and_is_returned(self):
        item = OutputCreate(
            name="Interval Default",
            output_type="custom_http",
            transport="http",
            url="https://example.com/metadata",
        )
        self.assertEqual(item.push_interval_seconds, 1)
        self.assertEqual(output_payload(item)["push_interval_seconds"], 1)

    def test_output_push_interval_accepts_maximum_of_300_seconds(self):
        item = OutputCreate(
            name="Interval Maximum",
            output_type="custom_http",
            transport="http",
            url="https://example.com/metadata",
            push_interval_seconds=300,
        )
        self.assertEqual(output_payload(item)["push_interval_seconds"], 300)

    def test_output_push_interval_rejects_values_outside_one_to_300_seconds(self):
        from pydantic import ValidationError

        for interval in (0, 301):
            with self.subTest(interval=interval), self.assertRaises(ValidationError):
                OutputCreate(
                    name="Invalid Interval",
                    output_type="custom_http",
                    transport="http",
                    url="https://example.com/metadata",
                    push_interval_seconds=interval,
                )


class PlannedOutputProfileTests(unittest.IsolatedAsyncioTestCase):
    async def test_planned_vendor_profile_fails_closed_without_http_request(self):
        with patch("app.outputs.httpx.AsyncClient") as client:
            result = await deliver_output({
                "output_type": "all_in_media_radio_app_api",
                "transport": "http",
                "method": "POST",
                "url": "https://example.invalid/metadata",
            }, {"artist": "Test Artist", "title": "Test Track"})
        client.assert_not_called()
        self.assertFalse(result["success"])
        self.assertIn("not implemented yet", result["message"])
        self.assertIn("No data was sent", result["message"])

    async def test_every_planned_general_profile_fails_closed(self):
        from app.output_registry import OUTPUT_PROFILES

        planned = {
            profile_id: profile
            for profile_id, profile in OUTPUT_PROFILES.items()
            if profile.adapter_status == "planned"
        }
        self.assertEqual(len(planned), 24)
        for profile_id, profile in planned.items():
            with self.subTest(profile=profile_id), patch("app.outputs.httpx.AsyncClient") as client:
                result = await deliver_output({
                    "id": "planned-" + profile_id,
                    "name": profile.label,
                    "output_type": profile_id,
                    "transport": profile.default_transport,
                    "method": "POST",
                    "url": "https://example.invalid/metadata",
                    "server_url": "https://example.invalid",
                    "host": "127.0.0.1",
                    "port": 9000,
                    "file_path": "/tmp/radio-metadata-planned-output-test.txt",
                    "payload_template": "{artist} - {title}",
                }, {"artist": "Test Artist", "title": "Test Track"})
                client.assert_not_called()
                self.assertFalse(result["success"])
                self.assertIn("not implemented yet", result["message"])
                self.assertIn("No data was sent", result["message"])


    async def test_unknown_output_profile_fails_closed_without_transport(self):
        with patch("app.outputs.httpx.AsyncClient") as client:
            result = await deliver_output({
                "output_type": "stale_or_unknown_profile",
                "transport": "http",
                "method": "POST",
                "url": "https://example.invalid/metadata",
            }, {"artist": "Test Artist", "title": "Test Track"})
        client.assert_not_called()
        self.assertFalse(result["success"])
        self.assertIn("Unknown output profile", result["message"])
        self.assertIn("No data was sent", result["message"])




class SocialMediaOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_mastodon_posts_status_with_bearer_token_and_visibility(self):
        class Response:
            status_code = 200
            is_success = True
            def json(self): return {"id": "123"}
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url, self.kwargs = url, kwargs
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({
                "output_type": "mastodon_post", "transport": "http",
                "mastodon_instance_url": "https://mastodon.social",
                "mastodon_access_token": "private-token",
                "mastodon_visibility": "unlisted",
                "mastodon_message_template": "Now Playing: {artist} - {title}",
            }, {"artist": "Test Artist", "title": "Test Track", "artwork_url": "https://example.invalid/cover.png", "station": {"name": "91.3 Ayclt FM"}, "streamer_name": "DJ WolfDen"})
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(client.url, "https://mastodon.social/api/v1/statuses")
        self.assertEqual(client.kwargs["data"], {"status": "Now Playing: Test Artist - Test Track", "visibility": "unlisted"})
        self.assertEqual(client.kwargs["headers"]["Authorization"], "Bearer private-token")

    async def test_bluesky_creates_session_then_feed_record(self):
        class Response:
            def __init__(self, status, data): self.status_code, self.is_success, self.data = status, True, data
            def json(self): return self.data
        class Client:
            def __init__(self, **kwargs): self.calls=[]
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if url.endswith("createSession"):
                    return Response(200, {"accessJwt":"jwt-private","did":"did:plc:station"})
                return Response(200, {"uri":"at://did:plc:station/app.bsky.feed.post/abc","cid":"bafy"})
        client=Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result=await deliver_output({
                "output_type":"bluesky_post","transport":"http",
                "bluesky_pds_url":"https://bsky.social","bluesky_handle":"station.bsky.social",
                "bluesky_app_password":"private-app-password",
                "bluesky_message_template":"Now Playing: {artist} - {title}",
            },{"artist":"Test Artist","title":"Test Track"})
        self.assertTrue(result["success"],result["message"])
        self.assertTrue(client.calls[0][0].endswith("/xrpc/com.atproto.server.createSession"))
        self.assertEqual(client.calls[0][1]["json"],{"identifier":"station.bsky.social","password":"private-app-password"})
        self.assertTrue(client.calls[1][0].endswith("/xrpc/com.atproto.repo.createRecord"))
        record=client.calls[1][1]["json"]["record"]
        self.assertEqual(record["text"],"Now Playing: Test Artist - Test Track")
        self.assertEqual(record["$type"],"app.bsky.feed.post")
        self.assertEqual(client.calls[1][1]["json"]["repo"],"did:plc:station")

    async def test_bluesky_uses_live_dj_template_when_streamer_is_present(self):
        class Response:
            def __init__(self, status, data): self.status_code, self.is_success, self.data = status, True, data
            def json(self): return self.data
        class Client:
            def __init__(self, **kwargs): self.calls=[]
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.calls.append((url, kwargs))
                if url.endswith("createSession"):
                    return Response(200, {"accessJwt":"jwt-private","did":"did:plc:station"})
                return Response(200, {"uri":"at://did:plc:station/app.bsky.feed.post/abc","cid":"bafy"})
        client=Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result=await deliver_output({
                "output_type":"bluesky_post","transport":"http",
                "bluesky_pds_url":"https://bsky.social","bluesky_handle":"station.bsky.social",
                "bluesky_app_password":"private-app-password",
                "bluesky_message_template":"Now Playing: {artist} - {title}",
                "bluesky_live_message_template":"Now playing on {{ station.name }}: {{ now_playing.song.title }} by {{ now_playing.song.artist }} with {{ live.streamer_name }}",
            },{
                "artist":"Test Artist","title":"Test Track","station":{"name":"91.3 Ayclt FM"},
                "live":{"streamer_name":"DJ WolfDen"},
                "now_playing":{"song":{"artist":"Test Artist","title":"Test Track"}},
            })
        self.assertTrue(result["success"],result["message"])
        record=client.calls[1][1]["json"]["record"]
        self.assertEqual(record["text"],"Now playing on 91.3 Ayclt FM: Test Track by Test Artist with DJ WolfDen")

    def test_social_profiles_validate_required_credentials_and_https(self):
        with self.assertRaisesRegex(ValueError,"Mastodon requires an HTTPS instance origin"):
            OutputCreate(name="Mastodon",output_type="mastodon_post",transport="http",
                         mastodon_instance_url="http://mastodon.social",mastodon_access_token="token")
        bluesky_edit=OutputCreate(name="Bluesky",output_type="bluesky_post",transport="http")
        self.assertEqual(bluesky_edit.bluesky_pds_url,"https://bsky.social")
        mastodon=OutputCreate(name="Mastodon",output_type="mastodon_post",transport="http",
            mastodon_instance_url="https://mastodon.social",mastodon_access_token="token")
        bluesky=OutputCreate(name="Bluesky",output_type="bluesky_post",transport="http",
            bluesky_handle="station.bsky.social",bluesky_app_password="app-password")
        self.assertEqual(mastodon.mastodon_visibility,"public")
        self.assertEqual(bluesky.bluesky_pds_url,"https://bsky.social")


class AnalyticsOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_ga4_sends_explicit_song_change_event(self):
        class Response:
            status_code = 204
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url, self.kwargs = url, kwargs
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({"output_type":"google_analytics_4","transport":"http",
                "ga4_measurement_id":"G-ABC123","ga4_api_secret":"private-secret",
                "ga4_client_id":"configured-server-client"},
                {"artist":"Test Artist","title":"Test Track","station":"Main FM"})
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(client.url, "https://www.google-analytics.com/mp/collect")
        self.assertEqual(client.kwargs["params"], {"measurement_id":"G-ABC123","api_secret":"private-secret"})
        event = client.kwargs["json"]["events"][0]
        self.assertEqual(event["name"], "radio_song_change")
        self.assertEqual(event["params"]["artist"], "Test Artist")
        self.assertIn("not a listener", result["message"])

    async def test_matomo_sends_song_change_event_with_configured_visitor(self):
        class Response:
            status_code = 200
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url, self.params = url, kwargs["data"]
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({"output_type":"matomo_analytics","transport":"http",
                "matomo_url":"https://analytics.example.invalid","matomo_site_id":"1",
                "matomo_visitor_id":"0123456789abcdef","matomo_token_auth":"secret"},
                {"artist":"Test Artist","title":"Test Track"})
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(client.url, "https://analytics.example.invalid/matomo.php")
        self.assertEqual(client.params["idsite"], "1")
        self.assertEqual(client.params["cid"], "0123456789abcdef")
        self.assertEqual(client.params["e_a"], "Song Change")
        self.assertEqual(client.params["token_auth"], "secret")
        self.assertIn("not a listener", result["message"])

    def test_analytics_profiles_validate_identifiers_and_https(self):
        with self.assertRaisesRegex(ValueError, "GA4 Measurement ID"):
            OutputCreate(name="GA4", output_type="google_analytics_4", transport="http")
        with self.assertRaisesRegex(ValueError, "HTTPS site origin"):
            OutputCreate(name="Matomo", output_type="matomo_analytics", transport="http",
                matomo_url="http://analytics.example.invalid", matomo_site_id="1",
                matomo_visitor_id="0123456789abcdef")


class StationDirectoryOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_radiode_sends_song_fields_once_via_https(self):
        class Response:
            status_code=200
            is_success=True
            text='{"errorCode":0}'
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self,*args): return False
            async def get(self,url,**kwargs): self.url,self.params=url,kwargs["params"];return Response()
        client=Client()
        with patch("app.outputs.httpx.AsyncClient",return_value=client):
            result=await deliver_output({"output_type":"radiode","transport":"http",
                "radiode_broadcast":"station","radiode_api_key":"private-key"},
                {"artist":"Test Artist","title":"Test Track","album":"Test Album"})
        self.assertTrue(result["success"],result["message"])
        self.assertEqual(client.url,"https://api.radio.net/info/v2/pushmetadata/playingsong")
        self.assertEqual(client.params,{"broadcast":"station","artist":"Test Artist","title":"Test Track","apikey":"private-key","album":"Test Album"})

    async def test_radioreg_posts_stream_update_with_org_token_and_cover_art(self):
        class Response:
            status_code=200
            is_success=True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self,*args): return False
            async def post(self,url,**kwargs): self.url,self.kwargs=url,kwargs;return Response()
        client=Client()
        with patch("app.outputs.httpx.AsyncClient",return_value=client):
            result=await deliver_output({"output_type":"radioreg_net","transport":"http",
                "radioreg_stream_id":"stream-uuid",
                "radioreg_org_token":"private-token","radioreg_send_cover_art":True},
                {"artist":"Test Artist","title":"Test Track","next_artist":"Next Artist",
                 "next_title":"Next Track","duration":180,"played_at":"2026-12-16T03:00:00Z",
                 "art":"https://cdn.example/current.jpg","next_art":"https://cdn.example/next.jpg"})
        self.assertTrue(result["success"],result["message"])
        self.assertEqual(client.url,"https://api.radioreg.net/stream/update/stream-uuid")
        self.assertEqual(client.kwargs["json"],{"title":"Test Track","artist":"Test Artist",
            "nextTitle":"Next Track","nextArtist":"Next Artist","songDuration":180,
            "songStartedAt":"2026-12-16T03:00:00Z","art":"https://cdn.example/current.jpg",
            "nextArt":"https://cdn.example/next.jpg"})
        self.assertEqual(client.kwargs["headers"]["X-API-KEY"],"private-token")

    async def test_radioreg_can_disable_cover_art(self):
        class Response:
            status_code=200
            is_success=True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self,*args): return False
            async def post(self,url,**kwargs): self.url,self.kwargs=url,kwargs;return Response()
        client=Client()
        with patch("app.outputs.httpx.AsyncClient",return_value=client):
            result=await deliver_output({"output_type":"radioreg_net","transport":"http",
                "radioreg_webhook_url":"https://api.radioreg.net/stream/update/stream-uuid",
                "radioreg_stream_id":"stream-uuid","radioreg_org_token":"private-token","radioreg_send_cover_art":False},
                {"artist":"Test Artist","title":"Test Track","art":"https://cdn.example/current.jpg"})
        self.assertTrue(result["success"],result["message"])
        self.assertNotIn("art",client.kwargs["json"])
        self.assertNotIn("nextArt",client.kwargs["json"])
        self.assertEqual(client.kwargs["headers"]["X-API-KEY"],"private-token")

    async def test_getmeradio_sends_song_update_parameters(self):
        class Response:
            status_code=200
            is_success=True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self,*args): return False
            async def get(self,url,**kwargs): self.url,self.params=url,kwargs["params"];return Response()
        client=Client()
        with patch("app.outputs.httpx.AsyncClient",return_value=client):
            result=await deliver_output({"output_type":"getmeradio","transport":"http",
                "getmeradio_station_id":"12345","getmeradio_token":"private-token"},
                {"artist":"Test Artist","title":"Test Track"})
        self.assertTrue(result["success"],result["message"])
        self.assertEqual(client.url,"https://services.getmeradio.com/api/song_update/")
        self.assertEqual(client.params,{"token":"private-token","station_id":"12345","artist":"Test Artist","title":"Test Track"})

    def test_directory_output_validation(self):
        with self.assertRaisesRegex(ValueError,"broadcast subdomain"):
            OutputCreate(name="Radio.de",output_type="radiode",transport="http",
                radiode_broadcast="bad subdomain",radiode_api_key="key")
        with self.assertRaisesRegex(ValueError,"GetMeRadio station ID"):
            OutputCreate(name="GetMeRadio",output_type="getmeradio",transport="http",
                getmeradio_station_id="12",getmeradio_token="token")


class DiscordWebhookOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_discord_webhook_posts_discord_content_json(self):
        class Response:
            status_code = 204
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                self.body = kwargs["content"]
                self.headers = kwargs["headers"]
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({
                "output_type": "discord_webhook", "transport": "http",
                "method": "POST", "url": "https://discord.com/api/webhooks/123/token",
                "content_type": "application/json",
                "payload_template": '{"content":"Now Playing: {artist} - {title}"}',
            }, {"artist": "Test Artist", "title": "Test Track", "artwork_url": "https://example.invalid/cover.png", "station": "91.3 Ayclt FM", "live": {"streamer_name": "DJ WolfDen"}, "played_at": "2026-12-15T20:00:00Z"})
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(client.url, "https://discord.com/api/webhooks/123/token")
        payload = json.loads(client.body)
        self.assertEqual(payload["content"], "Now playing on 91.3 Ayclt FM:")
        self.assertEqual(payload["allowed_mentions"], {"parse": []})
        embed = payload["embeds"][0]
        self.assertEqual(embed["title"], "Test Track")
        self.assertEqual(embed["description"], "Test Artist")
        self.assertEqual(embed["color"], 0xE2E2E2)
        self.assertEqual(embed["author"]["name"], "DJ WolfDen")
        self.assertEqual(embed["footer"]["text"], "La Marque Texas #1 Hit Music Station")
        self.assertEqual(embed["thumbnail"]["url"], "https://example.invalid/cover.png")
        self.assertTrue(embed["timestamp"].endswith("Z"))
        self.assertNotIn("url", embed)
        self.assertEqual(client.headers["Content-Type"], "application/json")


    async def test_discord_webhook_can_disable_embed_timestamp(self):
        class Response:
            status_code = 204
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.body = kwargs["content"]
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({
                "output_type": "discord_webhook", "transport": "http",
                "method": "POST", "url": "https://discord.com/api/webhooks/123/token",
                "discord_include_timestamp": False,
            }, {"artist": "Test Artist", "title": "Test Track"})
        self.assertTrue(result["success"], result["message"])
        embed = json.loads(client.body)["embeds"][0]
        self.assertNotIn("timestamp", embed)

    async def test_discord_webhook_renders_custom_azuracast_templates(self):
        class Response:
            status_code = 204
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.body = kwargs["content"]
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({
                "output_type": "discord_webhook", "transport": "http",
                "method": "POST", "url": "https://discord.com/api/webhooks/123/token",
                "discord_message_template": "Now playing on {{ station.name }}:",
                "discord_title_template": "{{ now_playing.song.title }}",
                "discord_description_template": "{{ now_playing.song.artist }}",
                "discord_url_template": "https://example.com/song",
                "discord_author_template": "{{ live.streamer_name }}",
                "discord_thumbnail_template": "{{ now_playing.song.art }}",
                "discord_footer_text": "La Marque Texas #1 Hit Music Station",
                "discord_embed_color": "#e2e2e2",
                "discord_include_timestamp": False,
            }, {"artist": "Test Artist", "title": "Test Track",
                "artwork_url": "https://example.invalid/cover.png",
                "station": {"name": "91.3 Ayclt FM"},
                "live": {"streamer_name": "DJ WolfDen"}})
        self.assertTrue(result["success"], result["message"])
        payload = json.loads(client.body)
        self.assertEqual(payload["content"], "Now playing on 91.3 Ayclt FM:")
        embed = payload["embeds"][0]
        self.assertEqual(embed["title"], "Test Track")
        self.assertEqual(embed["description"], "Test Artist")
        self.assertEqual(embed["url"], "https://example.com/song")
        self.assertEqual(embed["author"]["name"], "DJ WolfDen")
        self.assertEqual(embed["thumbnail"]["url"], "https://example.invalid/cover.png")
        self.assertEqual(embed["color"], 0xE2E2E2)
        self.assertNotIn("timestamp", embed)

class GroupMeChatMessageOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_groupme_posts_bot_message_and_accepts_202(self):
        class Response:
            status_code = 202
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                self.body = kwargs["json"]
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({
                "output_type": "groupme_chat_message", "transport": "groupme",
                "groupme_bot_id": "test-groupme-bot-id",
                "groupme_message_template": "Now Playing: {artist} - {title}",
            }, {"artist": "Test Artist", "title": "Test Track"})
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(client.url, "https://api.groupme.com/v3/bots/post")
        self.assertEqual(client.body, {
            "bot_id": "test-groupme-bot-id",
            "text": "Now Playing: Test Artist - Test Track",
        })

    async def test_groupme_rejects_non_202_response_without_echoing_bot_id(self):
        class Response:
            status_code = 400
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs): return Response()
        bot_id = "private-bot-id"
        with patch("app.outputs.httpx.AsyncClient", return_value=Client()):
            result = await deliver_output({
                "output_type": "groupme_chat_message", "transport": "groupme",
                "groupme_bot_id": bot_id,
            }, {"artist": "A", "title": "B"})
        self.assertFalse(result["success"])
        self.assertNotIn(bot_id, result["message"])

    def test_groupme_profile_requires_bot_id(self):
        with self.assertRaisesRegex(ValueError, "requires a GroupMe bot ID"):
            OutputCreate(name="GroupMe", output_type="groupme_chat_message", transport="groupme")
        item = OutputCreate(
            name="GroupMe", output_type="groupme_chat_message", transport="groupme",
            groupme_bot_id="test-groupme-bot-id",
        )
        self.assertEqual(item.groupme_message_template, "Now Playing: {artist} - {title}")


class TelegramChatMessageOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_telegram_posts_message_to_bot_api_and_checks_ok_flag(self):
        class Response:
            status_code = 200
            is_success = True
            def json(self):
                return {"ok": True, "result": {"message_id": 123}}
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                self.body = kwargs["json"]
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({
                "output_type": "telegram_chat_message", "transport": "telegram",
                "telegram_bot_token": "123456:abcdefghijklmnopqrstuvwxyzABCDE",
                "telegram_chat_id": "@station_channel", "telegram_parse_mode": "HTML",
                "telegram_disable_notification": True,
                "telegram_message_template": "Now Playing: {artist} - {title}",
            }, {"artist": "Test Artist", "title": "Test Track"})
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(client.url, "https://api.telegram.org/bot123456:abcdefghijklmnopqrstuvwxyzABCDE/sendMessage")
        self.assertEqual(client.body, {
            "chat_id": "@station_channel", "text": "Now Playing: Test Artist - Test Track",
            "parse_mode": "HTML", "disable_notification": True,
        })

    async def test_telegram_http_200_with_api_ok_false_is_failure(self):
        class Response:
            status_code = 200
            is_success = True
            def json(self): return {"ok": False, "description": "chat not found"}
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs): return Response()
        with patch("app.outputs.httpx.AsyncClient", return_value=Client()):
            result = await deliver_output({
                "output_type": "telegram_chat_message", "transport": "telegram",
                "telegram_bot_token": "123456:abcdefghijklmnopqrstuvwxyzABCDE",
                "telegram_chat_id": "invalid",
            }, {"artist": "A", "title": "B"})
        self.assertFalse(result["success"])
        self.assertIn("chat not found", result["message"])

    def test_telegram_profile_requires_bot_token_and_chat_id(self):
        with self.assertRaisesRegex(ValueError, "bot token and destination chat ID"):
            OutputCreate(name="Telegram", output_type="telegram_chat_message", transport="telegram")
        item = OutputCreate(
            name="Telegram", output_type="telegram_chat_message", transport="telegram",
            telegram_bot_token="123456:abcdefghijklmnopqrstuvwxyzABCDE",
            telegram_chat_id="@station_channel",
        )
        self.assertEqual(item.telegram_parse_mode, "none")


class GenericWebhookOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_generic_webhook_posts_configured_json_payload(self):
        class Response:
            status_code = 202
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                self.body = kwargs["content"]
                self.headers = kwargs["headers"]
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({
                "output_type": "generic_webhook", "transport": "http",
                "method": "POST", "url": "https://hooks.example.invalid/radio",
                "content_type": "application/json",
                "payload_template": '{"artist":"{artist}","title":"{title}"}',
            }, {"artist": "Test Artist", "title": "Test Track"})
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(client.url, "https://hooks.example.invalid/radio")
        self.assertEqual(json.loads(client.body), {"artist": "Test Artist", "title": "Test Track"})
        self.assertEqual(client.headers["Content-Type"], "application/json")

    async def test_generic_webhook_can_use_http_get_query_placeholders(self):
        class Response:
            status_code = 200
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def get(self, url, **kwargs):
                self.url = url
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = await deliver_output({
                "output_type": "generic_webhook", "transport": "http",
                "method": "GET", "url": "https://hooks.example.invalid/track?artist={artist}&title={title}",
                "content_type": "application/json", "payload_template": "{}",
            }, {"artist": "Test Artist", "title": "Test Track"})
        self.assertTrue(result["success"], result["message"])
        self.assertIn("artist=Test%20Artist", client.url)
        self.assertIn("title=Test%20Track", client.url)



class SendEmailOutputTests(unittest.IsolatedAsyncioTestCase):
    async def test_smtp_starttls_sends_rendered_message(self):
        calls = []
        class FakeSMTP:
            def __init__(self, host, port, timeout): calls.append(("connect", host, port))
            def ehlo(self): calls.append(("ehlo",))
            def starttls(self): calls.append(("starttls",))
            def login(self, user, password): calls.append(("login", user, password))
            def send_message(self, message): calls.append(("send", message["To"], message["Subject"], message.get_content()))
            def quit(self): calls.append(("quit",))
            def close(self): calls.append(("close",))
        with patch("app.outputs.smtplib.SMTP", FakeSMTP):
            result = await deliver_output({
                "output_type": "send_email", "transport": "smtp",
                "smtp_host": "smtp.example.invalid", "smtp_port": 587,
                "smtp_security": "starttls", "smtp_username": "radio",
                "smtp_password": "secret", "smtp_from": "radio@example.invalid",
                "smtp_to": "dj@example.invalid, manager@example.invalid",
                "email_subject_template": "Now Playing: {artist} - {title}",
                "email_body_template": "{artist} - {title}\\n{station}",
            }, {"artist": "Beyoncé", "title": "Halo", "station": "Main FM"})
        self.assertTrue(result["success"], result["message"])
        self.assertIn(("starttls",), calls)
        self.assertIn(("login", "radio", "secret"), calls)
        sent = next(call for call in calls if call[0] == "send")
        self.assertEqual(sent[1], "dj@example.invalid, manager@example.invalid")
        self.assertEqual(sent[2], "Now Playing: Beyoncé - Halo")
        self.assertIn("Beyoncé - Halo", sent[3])

    async def test_smtp_ssl_uses_ssl_client(self):
        with patch("app.outputs.smtplib.SMTP_SSL") as ssl_client:
            result = await deliver_output({
                "output_type": "send_email", "transport": "smtp",
                "smtp_host": "smtp.example.invalid", "smtp_port": 465,
                "smtp_security": "ssl", "smtp_from": "radio@example.invalid",
                "smtp_to": "dj@example.invalid",
            }, {"artist": "A", "title": "B"})
        self.assertTrue(result["success"], result["message"])
        ssl_client.assert_called_once()

    async def test_smtp_refuses_auth_without_password_before_connecting(self):
        with patch("app.outputs.smtplib.SMTP") as smtp:
            result = await deliver_output({
                "output_type": "send_email", "transport": "smtp",
                "smtp_host": "smtp.example.invalid", "smtp_port": 587,
                "smtp_security": "starttls", "smtp_username": "radio",
                "smtp_from": "radio@example.invalid", "smtp_to": "dj@example.invalid",
            }, {"artist": "A", "title": "B"})
        smtp.assert_not_called()
        self.assertFalse(result["success"])
        self.assertIn("password is required", result["message"])

class ODRPadEncOutputTests(unittest.TestCase):
    def test_odr_padenc_writes_dls_and_requests_immediate_reread(self):
        with tempfile.TemporaryDirectory() as directory:
            dls_path = Path(directory) / "now-playing.txt"
            result = asyncio.run(deliver_output({
                "output_type": "odr_padenc_itel", "transport": "file",
                "file_path": str(dls_path),
            }, {"artist": "Beyoncé", "title": "Café + Live"}))
            self.assertTrue(result["success"], result["message"])
            self.assertEqual(dls_path.read_text(encoding="utf-8"), "Beyoncé - Café + Live")
            marker = Path(str(dls_path) + ".REQUEST_DLS_REREAD")
            self.assertTrue(marker.is_file())

    def test_odr_padenc_rejects_oversized_dls_without_changing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            dls_path = Path(directory) / "now-playing.txt"
            dls_path.write_text("previous", encoding="utf-8")
            result = asyncio.run(deliver_output({
                "output_type": "odr_padenc_itel", "transport": "file",
                "file_path": str(dls_path),
            }, {"artist": "A" * 100, "title": "B" * 40}))
            self.assertFalse(result["success"])
            self.assertIn("128-byte limit", result["message"])
            self.assertEqual(dls_path.read_text(encoding="utf-8"), "previous")
            self.assertFalse(Path(str(dls_path) + ".REQUEST_DLS_REREAD").exists())

    def test_odr_padenc_does_not_claim_it_el_network_support(self):
        result = asyncio.run(deliver_output({
            "output_type": "odr_padenc_itel", "transport": "http",
        }, {"artist": "Artist", "title": "Title"}))
        self.assertFalse(result["success"])
        self.assertIn("ITEL network protocol is not implemented", result["message"])


class FTPOutputTests(unittest.TestCase):
    def test_explicit_ftps_upload_sends_rendered_payload(self):
        class FakeFTP:
            def __init__(self, timeout): self.calls = []
            def connect(self, host, port, timeout): self.calls.append(("connect", host, port))
            def login(self, username, password): self.calls.append(("login", username, password))
            def prot_p(self): self.calls.append(("prot_p",))
            def set_pasv(self, enabled): self.calls.append(("passive", enabled))
            def storbinary(self, command, stream): self.calls.append(("store", command, stream.read()))
            def quit(self): self.calls.append(("quit",))
            def close(self): pass
        with patch("app.outputs.ftplib.FTP_TLS", FakeFTP):
            result = asyncio.run(deliver_output({
                "transport": "ftp", "ftp_host": "ftp.example.invalid", "ftp_port": 21,
                "ftp_username": "station", "ftp_password": "secret",
                "ftp_remote_path": "/metadata/nowplaying.txt", "ftp_tls": True,
                "ftp_passive": True, "content_type": "text/plain",
                "payload_template": "{artist} - {title}",
            }, {"artist": "Cher", "title": "Believe"}))
        self.assertTrue(result["success"], result["message"])
        self.assertIn("FTPS", result["message"])

    def test_ftp_rejects_missing_credentials_or_remote_path(self):
        result = asyncio.run(deliver_output({"transport": "ftp"}, {"artist": "A", "title": "B"}))
        self.assertFalse(result["success"])
        self.assertIn("FTP requires", result["message"])


class FTPOutputConfigurationTests(unittest.TestCase):
    def test_ftp_requires_host_credentials_and_absolute_remote_path(self):
        item = OutputCreate(name="FTP text", output_type="custom_text_files_ftp", transport="ftp",
            ftp_host="ftp.example.invalid", ftp_username="station", ftp_password="secret",
            ftp_remote_path="/metadata/nowplaying.txt", content_type="text/plain")
        self.assertEqual(item.transport, "ftp")
        with self.assertRaises(ValueError):
            OutputCreate(name="Invalid FTP", transport="ftp", ftp_host="ftp.example.invalid",
                ftp_username="station", ftp_password="secret", ftp_remote_path="relative.txt")

class WordPressPluginOutputTests(unittest.TestCase):
    def test_wordpress_plugin_requires_http_post_station_and_timezone(self):
        item = OutputCreate(
            name="WordPress", output_type="wordpress_plugin", transport="http",
            method="POST", url="https://radio.example/wp-json/radio-metadata/v1/trackinput/",
            wordpress_station="main-fm", wordpress_station_key="station-secret",
            wordpress_timezone="America/Chicago",
        )
        self.assertEqual(item.wordpress_station, "main-fm")
        with self.assertRaises(ValueError):
            OutputCreate(name="WordPress", output_type="wordpress_plugin", transport="http",
                method="GET", url="https://radio.example/wp-json/metaradio/v1/trackinput/",
                wordpress_station="main-fm", wordpress_station_key="key")
        with self.assertRaises(ValueError):
            OutputCreate(name="WordPress", output_type="wordpress_plugin", transport="http",
                method="POST", url="https://radio.example/wp-json/metaradio/v1/trackinput/",
                wordpress_station="bad station", wordpress_station_key="key")

    def test_wordpress_plugin_sends_documented_form_fields_and_site_local_time(self):
        class Response:
            status_code = 200
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                from urllib.parse import parse_qs
                self.url = url
                self.fields = parse_qs(kwargs["content"])
                self.headers = kwargs["headers"]
                return Response()
        client = Client()
        metadata = {
            "artist": "Beyoncé & Friends", "title": "Café + Live",
            "duration": 241.6, "received_at": "2026-12-11T18:30:00+00:00",
        }
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = asyncio.run(deliver_output({
                "output_type": "wordpress_plugin", "transport": "http",
                "url": "https://radio.example/wp-json/metaradio/v1/trackinput/",
                "wordpress_station": "main-fm", "wordpress_station_key": "private-key",
                "wordpress_timezone": "America/Chicago",
            }, metadata))
        self.assertTrue(result["success"])
        self.assertEqual(client.fields["station"], ["main-fm"])
        self.assertEqual(client.fields["stationkey"], ["private-key"])
        self.assertEqual(client.fields["title"], ["Café + Live"])
        self.assertEqual(client.fields["artist"], ["Beyoncé & Friends"])
        self.assertEqual(client.fields["duration"], ["242"])
        self.assertEqual(client.fields["starttime"], ["2026-12-11 12:30:00"])
        self.assertEqual(client.headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertTrue(client.fields["playoutid"][0])

    def test_wordpress_plugin_accepts_site_root_and_builds_plugin_rest_endpoint(self):
        class Response:
            status_code = 200
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = asyncio.run(deliver_output({
                "output_type": "wordpress_plugin", "transport": "http",
                "url": "https://radio.example/",
                "wordpress_station": "main-fm", "wordpress_station_key": "private-key",
                "wordpress_timezone": "UTC",
            }, {"artist": "Artist", "title": "Track", "duration": 180,
                "received_at": "2026-12-11T18:30:00+00:00"}))
        self.assertTrue(result["success"])
        self.assertEqual(client.url, "https://radio.example/wp-json/radio-metadata/v1/trackinput/")

    def test_wordpress_plugin_rejects_missing_duration_or_start_time(self):
        from app.outputs import deliver_wordpress_plugin
        result = asyncio.run(deliver_wordpress_plugin({
            "url": "https://radio.example/wp-json/metaradio/v1/trackinput/",
            "wordpress_station": "main", "wordpress_station_key": "key",
            "wordpress_timezone": "UTC",
        }, {"artist": "A", "title": "B"}))
        self.assertFalse(result["success"])
        self.assertIn("start time and duration", result["message"])


class PathfinderCoreOutputTests(unittest.IsolatedAsyncioTestCase):
    async def _run_server(self, responses, destination, metadata):
        received = []
        async def handler(reader, writer):
            try:
                received.append(await reader.readline())
                writer.write(responses[0])
                await writer.drain()
                if len(responses) > 1:
                    received.append(await reader.readline())
                    writer.write(responses[1])
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()
        server = await asyncio.start_server(handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            result = await deliver_output({**destination, "host":"127.0.0.1", "port":port, "pathfinder_tls":False}, metadata)
        finally:
            server.close()
            await server.wait_closed()
        return result, received

    async def test_sapv2_login_set_existing_slot_and_ack(self):
        result, received = await self._run_server(
            [b"login successful\r\n", b"ACK MemorySlots#0.MemorySlot#NowPlaying $OP=SET\r\n"],
            {"output_type":"pathfinder_core","transport":"tcp","server_username":"metadata","server_password":"secret","pathfinder_slot":"NowPlaying"},
            {"artist":"Beyoncé","title":"Café"},
        )
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(received[0], b"LOGIN metadata secret\r\n")
        self.assertEqual(received[1], 'SET MemorySlots#0.MemorySlot#NowPlaying SlotValue="Beyoncé - Café" $ACK\r\n'.encode())

    async def test_rejects_login_failure_without_sending_set(self):
        result, received = await self._run_server(
            [b"login failed\r\n"],
            {"output_type":"pathfinder_core","transport":"tcp","server_username":"metadata","server_password":"secret","pathfinder_slot":"NowPlaying"},
            {"artist":"Artist","title":"Track"},
        )
        self.assertFalse(result["success"])
        self.assertEqual(len(received), 1)

    async def test_rejects_missing_title_before_connecting(self):
        result = await deliver_output(
            {"output_type":"pathfinder_core","transport":"tcp","host":"127.0.0.1","port":1,
             "server_username":"metadata","server_password":"secret","pathfinder_slot":"NowPlaying","pathfinder_tls":False},
            {"artist":"Artist","title":""})
        self.assertFalse(result["success"])
        self.assertIn("title", result["message"])


class PathfinderCoreConfigurationTests(unittest.TestCase):
    def test_saved_password_can_be_omitted_when_editing_profile(self):
        item = OutputCreate(
            name="Pathfinder Core", output_type="pathfinder_core", transport="tcp",
            host="192.0.2.10", port=9602, server_username="metadata",
            server_password="", pathfinder_slot="NowPlaying", pathfinder_tls=True,
        )
        self.assertEqual(item.pathfinder_slot, "NowPlaying")

    def test_pathfinder_slot_rejects_unsafe_object_path_characters(self):
        with self.assertRaises(ValueError):
            OutputCreate(
                name="Pathfinder Core", output_type="pathfinder_core", transport="tcp",
                host="192.0.2.10", port=9602, server_username="metadata",
                server_password="secret", pathfinder_slot="Now.Playing",
            )


class OutputCredentialUpdatePreservationTests(unittest.TestCase):
    def test_blank_edit_fields_preserve_all_vendor_credentials_and_redact_responses(self):
        cases = [
            {
                "id": "cadence", "field": "cadence_client_secret",
                "flag": "cadence_secret_configured", "secret": "cadence-private",
                "existing": {"cadence_client_id": "cadence-client"},
                "item": OutputCreate(
                    name="Cadence", output_type="npr_composer_playlist", transport="nprcadence",
                    cadence_channel_id="123e4567-e89b-12d3-a456-426614174000",
                    cadence_client_id="cadence-client",
                ),
            },
            {
                "id": "wordpress", "field": "wordpress_station_key",
                "flag": "wordpress_key_configured", "secret": "wordpress-private",
                "existing": {"wordpress_station": "main-fm"},
                "item": OutputCreate(
                    name="WordPress", output_type="wordpress_plugin", transport="http",
                    method="POST", url="https://example.invalid/now-playing", wordpress_station="main-fm",
                ),
            },
            {
                "id": "tunein", "field": "tunein_partner_key",
                "flag": "tunein_partner_key_configured", "secret": "tunein-private",
                "existing": {"tunein_station_id": "s12345", "tunein_partner_id": "partner"},
                "item": OutputCreate(
                    name="TuneIn", output_type="tunein_radio", transport="http",
                    tunein_station_id="s12345", tunein_partner_id="partner",
                ),
            },
            {
                "id": "iono", "field": "iono_password",
                "flag": "iono_password_configured", "secret": "iono-private",
                "existing": {"iono_host": "stream.example.invalid", "iono_stream_id": "123_primary"},
                "item": OutputCreate(
                    name="Iono", output_type="iono_fm", transport="http",
                    iono_host="stream.example.invalid", iono_stream_id="123_primary",
                ),
            },
            {
                "id": "aiir", "field": "aiir_password",
                "flag": "aiir_password_configured", "secret": "aiir-private",
                "existing": {"aiir_station_id": "12345"},
                "item": OutputCreate(
                    name="Aiir", output_type="aiir_cms", transport="http",
                    aiir_station_id="12345",
                ),
            },
            {
                "id": "radioplayer", "field": "radioplayer_password",
                "flag": "radioplayer_password_configured", "secret": "radioplayer-private",
                "existing": {"radioplayer_rpuid": "12345", "radioplayer_username": "ingest"},
                "item": OutputCreate(
                    name="Radioplayer", output_type="radioplayer", transport="http",
                    radioplayer_rpuid="12345", radioplayer_username="ingest",
                ),
            },
            {
                "id": "spinitron", "field": "spinitron_api_key",
                "flag": "spinitron_api_key_configured", "secret": "spinitron-private",
                "existing": {},
                "item": OutputCreate(name="Spinitron", output_type="spinitron", transport="http", method="POST"),
            },
            {
                "id": "mastodon", "field": "mastodon_access_token",
                "flag": "mastodon_access_token_configured", "secret": "mastodon-private",
                "existing": {"mastodon_instance_url": "https://mastodon.social"},
                "item": OutputCreate(name="Mastodon", output_type="mastodon_post", transport="http",
                    mastodon_instance_url="https://mastodon.social"),
            },
            {
                "id": "bluesky", "field": "bluesky_app_password",
                "flag": "bluesky_app_password_configured", "secret": "bluesky-private",
                "existing": {"bluesky_handle": "station.bsky.social", "bluesky_pds_url": "https://bsky.social"},
                "item": OutputCreate(name="Bluesky", output_type="bluesky_post", transport="http",
                    bluesky_handle="station.bsky.social"),
            },
            {
                "id": "pathfinder", "field": "server_password",
                "flag": "pathfinder_password_configured", "secret": "pathfinder-private",
                "existing": {"host": "192.0.2.10", "port": 9602, "server_username": "metadata", "pathfinder_slot": "NowPlaying"},
                "item": OutputCreate(
                    name="Pathfinder", output_type="pathfinder_core", transport="tcp",
                    host="192.0.2.10", port=9602, server_username="metadata",
                    pathfinder_slot="NowPlaying",
                ),
            },
        ]
        for case in cases:
            with self.subTest(profile=case["id"]):
                existing = {
                    "id": case["id"], "name": case["id"], "output_type": case["item"].output_type,
                    "transport": case["item"].transport, **case["existing"],
                    case["field"]: case["secret"],
                }
                with patch("app.main.get_output", return_value=existing), patch(
                    "app.main.save_output", side_effect=lambda payload: dict(payload)
                ) as save:
                    result = asyncio.run(update_output(case["id"], case["item"]))
                self.assertEqual(save.call_args.args[0][case["field"]], case["secret"])
                self.assertNotIn(case["field"], result["output"])
                self.assertTrue(result["output"][case["flag"]])


class OutputTemplateTests(unittest.TestCase):
    def test_default_template_renders_valid_json_and_escapes_quotes(self):
        metadata = {
            "artist": 'Artist "One"',
            "title": "A \n New Track",
            "album": "Album",
            "art": "https://example.invalid/art.jpg",
            "name": "91.3 Ayclt FM",
            "duration": 211,
            "received_at": "2026-12-10T12:00:00+00:00",
        }
        rendered = render_template(DEFAULT_TEMPLATE, metadata, json_mode=True)
        payload = json.loads(rendered)
        self.assertEqual(payload["artist"], metadata["artist"])
        self.assertEqual(payload["title"], metadata["title"])
        self.assertEqual(payload["artwork_url"], metadata["art"])
        self.assertEqual(payload["station"], metadata["name"])
        self.assertEqual(payload["duration"], 211)

    def test_form_placeholders_are_encoded(self):
        rendered = render_template(
            "artist={artist}&title={title}",
            {"artist": "A & B", "title": "Song Name"},
            form_mode=True,
        )
        self.assertEqual(rendered, "artist=A+%26+B&title=Song+Name")

    def test_url_placeholders_are_encoded(self):
        rendered = render_template(
            "https://example.invalid/now-playing?artist={artist}&title={title}",
            {"artist": "A & B", "title": "Song Name"},
            url=True,
        )
        self.assertEqual(
            rendered,
            "https://example.invalid/now-playing?artist=A%20%26%20B&title=Song%20Name",
        )


class Live365FileOutputTests(unittest.TestCase):
    def test_writes_artist_title_text_for_live365_encoder(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nowplaying.txt"
            result = asyncio.run(deliver_output(
                {
                    "transport": "file",
                    "file_path": str(path),
                    "payload_template": "{artist} - {title}",
                },
                {"artist": "Cher", "title": "Believe"},
            ))
            self.assertTrue(result["success"], result["message"])
            self.assertEqual(path.read_text(encoding="utf-8"), "Cher - Believe")

    def test_file_output_rejects_relative_path(self):
        result = asyncio.run(deliver_output(
            {"transport": "file", "file_path": "nowplaying.txt", "payload_template": "{artist} - {title}"},
            {"artist": "Cher", "title": "Believe"},
        ))
        self.assertFalse(result["success"])
        self.assertIn("absolute", result["message"])

    def test_file_output_requires_title(self):
        with tempfile.TemporaryDirectory() as directory:
            result = asyncio.run(deliver_output(
                {"transport": "file", "file_path": str(Path(directory) / "nowplaying.txt"), "payload_template": "{artist} - {title}"},
                {"artist": "Cher", "title": ""},
            ))
            self.assertFalse(result["success"])
            self.assertIn("title", result["message"])


class Live365OutputConfigurationTests(unittest.TestCase):
    def test_file_output_accepts_absolute_path_without_network_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            item = OutputCreate(
                name="Live365 Encoder",
                transport="file",
                file_path=str(Path(directory) / "nowplaying.txt"),
                content_type="text/plain",
                payload_template="{artist} - {title}",
            )
        self.assertEqual(item.transport, "file")

    def test_file_output_rejects_relative_path(self):
        with self.assertRaises(ValueError):
            OutputCreate(name="Live365 Encoder", transport="file", file_path="nowplaying.txt")


class SpinitronOutputTests(unittest.TestCase):
    def test_spinitron_requires_https_post_transport(self):
        item = OutputCreate(
            name="Spinitron", output_type="spinitron", transport="http", method="POST",
            spinitron_api_key="private-api-key",
        )
        self.assertEqual(item.spinitron_api_key, "private-api-key")
        with self.assertRaises(ValueError):
            OutputCreate(name="Spinitron", output_type="spinitron", transport="tcp",
                host="127.0.0.1", port=9000, spinitron_api_key="private-api-key")
        with self.assertRaises(ValueError):
            OutputCreate(name="Spinitron", output_type="spinitron", transport="http", method="GET",
                spinitron_api_key="private-api-key")

    def test_spinitron_posts_spin_using_bearer_auth(self):
        class Response:
            status_code = 201
        class Client:
            def __init__(self, **kwargs): self.options = kwargs
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                self.kwargs = kwargs
                return Response()
        clients = []
        def make_client(**kwargs):
            client = Client(**kwargs)
            clients.append(client)
            return client
        with patch("app.outputs.httpx.AsyncClient", side_effect=make_client):
            result = asyncio.run(deliver_output({
                "output_type": "spinitron", "transport": "http",
                "spinitron_api_key": "private-api-key", "spinitron_live": True,
            }, {
                "artist": "Beyoncé & Friends", "title": "Café + Live",
                "album": "Live & Loud", "genre": "Pop", "duration": 185,
                "played_at": "2026-12-11T12:00:00+00:00",
            }))
        self.assertTrue(result["success"])
        client = clients[0]
        self.assertEqual(client.url, "https://spinitron.com/api/spins")
        self.assertEqual(client.kwargs["headers"]["Authorization"], "Bearer private-api-key")
        self.assertEqual(client.kwargs["json"], {
            "artist": "Beyoncé & Friends", "song": "Café + Live", "live": True,
            "start": "2026-12-11T12:00:00+00:00", "duration": 185,
            "release": "Live & Loud", "genre": "Pop",
        })
        self.assertFalse(client.options["follow_redirects"])

    def test_spinitron_rejects_missing_artist_or_title_without_request(self):
        result = asyncio.run(deliver_output({
            "output_type": "spinitron", "transport": "http",
            "spinitron_api_key": "private-api-key",
        }, {"artist": "", "title": "Track"}))
        self.assertFalse(result["success"])
        self.assertIn("no spin was submitted", result["message"])


class TundraCastOutputTests(unittest.TestCase):
    def test_tundracast_requires_udp_host_port_and_valid_group(self):
        item = OutputCreate(
            name="TundraCast", output_type="tundracast", transport="udp",
            host="127.0.0.1", port=2082, tundracast_group="MUSIC",
        )
        self.assertEqual(item.tundracast_group, "MUSIC")
        with self.assertRaises(ValueError):
            OutputCreate(name="TundraCast", output_type="tundracast", transport="tcp",
                host="127.0.0.1", port=2082, tundracast_group="MUSIC")
        with self.assertRaises(ValueError):
            OutputCreate(name="TundraCast", output_type="tundracast", transport="udp",
                host="127.0.0.1", port=2082, tundracast_group="MUSIC|NEWS")

    def test_tundracast_sends_pipe_delimited_udp_to_local_mcs(self):
        async def run_test():
            class Receiver(asyncio.DatagramProtocol):
                def __init__(self): self.payload = None
                def datagram_received(self, data, addr): self.payload = data
            loop = asyncio.get_running_loop()
            receiver = Receiver()
            transport, _ = await loop.create_datagram_endpoint(
                lambda: receiver, local_addr=("127.0.0.1", 0)
            )
            port = transport.get_extra_info("sockname")[1]
            try:
                result = await deliver_output({
                    "output_type": "tundracast", "transport": "udp",
                    "host": "127.0.0.1", "port": port, "tundracast_group": "ROCK",
                }, {
                    "playout_id": "73194", "title": "Peace on Earth",
                    "artist": "U2", "album": "All That You Can't Leave Behind",
                })
                await asyncio.sleep(0.05)
                return result, receiver.payload
            finally:
                transport.close()
        result, payload = asyncio.run(run_test())
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(payload, b"ROCK|73194|Peace on Earth|U2|All That You Can't Leave Behind")
        self.assertIn("verify receipt in the MCS service", result["message"])

    def test_tundracast_requires_track_cut_id(self):
        result = asyncio.run(deliver_output({
            "output_type": "tundracast", "transport": "udp",
            "host": "127.0.0.1", "port": 2082, "tundracast_group": "MUSIC",
        }, {"title": "Track", "artist": "Artist"}))
        self.assertFalse(result["success"])
        self.assertIn("CUTID", result["message"])

    def test_tundracast_rejects_pipe_delimiter_in_track_fields(self):
        result = asyncio.run(deliver_output({
            "output_type": "tundracast", "transport": "udp",
            "host": "127.0.0.1", "port": 2082, "tundracast_group": "MUSIC",
        }, {"title": "Track|Injected", "artist": "Artist"}))
        self.assertFalse(result["success"])
        self.assertIn("no datagram was sent", result["message"])


class RadioplayerOutputTests(unittest.TestCase):
    def test_radioplayer_requires_rpuid_username_and_https_post(self):
        item = OutputCreate(
            name="Radioplayer", output_type="radioplayer", transport="http", method="POST",
            radioplayer_rpuid="82612345", radioplayer_username="api-user",
            radioplayer_password="private-password",
        )
        self.assertEqual(item.radioplayer_rpuid, "82612345")
        with self.assertRaises(ValueError):
            OutputCreate(name="Radioplayer", output_type="radioplayer", transport="http", method="GET",
                radioplayer_rpuid="82612345", radioplayer_username="api-user",
                radioplayer_password="private-password")
        with self.assertRaises(ValueError):
            OutputCreate(name="Radioplayer", output_type="radioplayer", transport="http", method="POST",
                radioplayer_rpuid="station-one", radioplayer_username="api-user",
                radioplayer_password="private-password")

    def test_radioplayer_posts_v2_now_playing_with_basic_auth(self):
        class Response:
            status_code = 202
        class Client:
            def __init__(self, **kwargs): self.options = kwargs
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                self.kwargs = kwargs
                return Response()
        clients = []
        def make_client(**kwargs):
            client = Client(**kwargs)
            clients.append(client)
            return client
        with patch("app.outputs.httpx.AsyncClient", side_effect=make_client):
            result = asyncio.run(deliver_output({
                "output_type": "radioplayer", "transport": "http",
                "radioplayer_rpuid": "82612345", "radioplayer_username": "api-user",
                "radioplayer_password": "private-password",
            }, {
                "artist": "Beyoncé & Friends", "title": "Café + Live",
                "duration": 185, "played_at": "2026-12-11T12:00:00+00:00",
                "art": "https://example.invalid/cover.png",
            }))
        self.assertTrue(result["success"])
        client = clients[0]
        self.assertEqual(client.url, "https://np-ingest.radioplayer.cloud")
        self.assertEqual(client.kwargs["auth"], ("api-user", "private-password"))
        self.assertEqual(client.kwargs["params"], {
            "rpuid": "82612345", "artist": "Beyoncé & Friends",
            "title": "Café + Live", "startTime": "2026-12-11T12:00:00+00:00",
            "duration": 185, "imageUrl": "https://example.invalid/cover.png",
        })
        self.assertFalse(client.options["follow_redirects"])

    def test_radioplayer_rejects_missing_artist_or_title_without_request(self):
        result = asyncio.run(deliver_output({
            "output_type": "radioplayer", "transport": "http",
            "radioplayer_rpuid": "82612345", "radioplayer_username": "api-user",
            "radioplayer_password": "private-password",
        }, {"artist": "", "title": "Track"}))
        self.assertFalse(result["success"])
        self.assertIn("no request was sent", result["message"])


class AiirCMSOutputTests(unittest.TestCase):
    def test_aiir_requires_numeric_station_id_and_https_post_profile(self):
        item = OutputCreate(
            name="Aiir", output_type="aiir_cms", transport="http", method="POST",
            aiir_station_id="12345", aiir_password="station-password",
        )
        self.assertEqual(item.aiir_station_id, "12345")
        with self.assertRaises(ValueError):
            OutputCreate(name="Aiir", output_type="aiir_cms", transport="http", method="GET",
                aiir_station_id="12345", aiir_password="station-password")
        with self.assertRaises(ValueError):
            OutputCreate(name="Aiir", output_type="aiir_cms", transport="http", method="POST",
                aiir_station_id="call-sign", aiir_password="station-password")

    def test_aiir_posts_documented_fields_with_station_basic_auth(self):
        class Response:
            status_code = 200
        class Client:
            def __init__(self, **kwargs): self.options = kwargs
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                self.kwargs = kwargs
                return Response()
        clients = []
        def make_client(**kwargs):
            client = Client(**kwargs)
            clients.append(client)
            return client
        with patch("app.outputs.httpx.AsyncClient", side_effect=make_client):
            result = asyncio.run(deliver_output({
                "output_type": "aiir_cms", "transport": "http",
                "aiir_station_id": "12345", "aiir_password": "private-password",
            }, {
                "artist": "Beyoncé & Friends", "title": "Café + Live",
                "art": "https://example.invalid/cover.png",
            }))
        self.assertTrue(result["success"])
        client = clients[0]
        self.assertEqual(client.url, "https://api.aiir.net/v1/services/12345/now-playing")
        self.assertEqual(client.kwargs["auth"], ("12345", "private-password"))
        self.assertEqual(client.kwargs["data"], {
            "artist": "Beyoncé & Friends", "title": "Café + Live",
            "artwork_url": "https://example.invalid/cover.png",
        })
        self.assertFalse(client.options["follow_redirects"])

    def test_aiir_sends_misc_type_for_non_music_and_filters_bad_track_values(self):
        class Response:
            status_code = 200
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.kwargs = kwargs
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = asyncio.run(deliver_output({
                "output_type": "aiir_cms", "transport": "http",
                "aiir_station_id": "12345", "aiir_password": "private-password",
            }, {"artist": "Station Voice", "title": "Morning Show", "asset_type": "Program"}))
        self.assertTrue(result["success"])
        self.assertEqual(client.kwargs["data"]["type"], "misc")
        for metadata in ({"artist": "Unknown", "title": "Song"}, {"artist": "Artist", "title": "track.mp3"}):
            result = asyncio.run(deliver_output({
                "output_type": "aiir_cms", "transport": "http",
                "aiir_station_id": "12345", "aiir_password": "private-password",
            }, metadata))
            self.assertFalse(result["success"])
            self.assertIn("no request was sent", result["message"])


class IonoFMOutputTests(unittest.TestCase):
    def test_iono_requires_http_post_host_stream_id_and_password(self):
        item = OutputCreate(
            name="Iono.fm", output_type="iono_fm", transport="http", method="POST",
            iono_host="stream.example.invalid", iono_stream_id="123_primary",
            iono_password="private-password",
        )
        self.assertEqual(item.iono_stream_id, "123_primary")
        with self.assertRaises(ValueError):
            OutputCreate(name="Iono.fm", output_type="iono_fm", transport="http", method="POST",
                iono_host="https://stream.example.invalid", iono_stream_id="123_primary",
                iono_password="private-password")
        with self.assertRaises(ValueError):
            OutputCreate(name="Iono.fm", output_type="iono_fm", transport="http", method="GET",
                iono_host="stream.example.invalid", iono_stream_id="123_primary",
                iono_password="private-password")
        with self.assertRaisesRegex(ValueError, "port 80 only"):
            OutputCreate(name="Iono.fm", output_type="iono_fm", transport="http", method="POST",
                iono_host="stream.example.invalid:8000", iono_stream_id="123_primary",
                iono_password="private-password")

    def test_iono_posts_documented_form_fields_with_basic_auth(self):
        class Response:
            status_code = 200
        class Client:
            def __init__(self, **kwargs): self.options = kwargs
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def post(self, url, **kwargs):
                self.url = url
                self.kwargs = kwargs
                return Response()
        clients = []
        def make_client(**kwargs):
            client = Client(**kwargs)
            clients.append(client)
            return client
        with patch("app.outputs.httpx.AsyncClient", side_effect=make_client):
            result = asyncio.run(deliver_output({
                "output_type": "iono_fm", "transport": "http",
                "iono_host": "192.0.2.10", "iono_stream_id": "123_primary",
                "iono_password": "private-password",
            }, {
                "artist": "Beyoncé & Friends", "title": "Café + Live",
                "album": "Live & Loud", "genre": "Pop", "duration": 185,
                "art": "https://example.invalid/cover.png",
            }))
        self.assertTrue(result["success"])
        client = clients[0]
        self.assertEqual(client.url, "http://192.0.2.10/metadata/capture/123_primary")
        self.assertEqual(client.kwargs["auth"], ("source", "private-password"))
        self.assertEqual(client.kwargs["data"], {
            "event": "song", "artist": "Beyoncé & Friends", "title": "Café + Live",
            "album": "Live & Loud", "genre": "Pop", "duration": 185,
            "artwork": "https://example.invalid/cover.png",
        })
        self.assertFalse(client.options["follow_redirects"])

    def test_iono_does_not_send_missing_artist_or_title(self):
        result = asyncio.run(deliver_output({
            "output_type": "iono_fm", "transport": "http",
            "iono_host": "stream.example.invalid", "iono_stream_id": "123_primary",
            "iono_password": "secret",
        }, {"artist": "", "title": "Track"}))
        self.assertFalse(result["success"])
        self.assertIn("no request was sent", result["message"])


class OutputDatabaseTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "radio-metadata.sqlite3"
        self.path_patch = patch.object(database, "database_path", return_value=self.db_path)
        self.path_patch.start()
        database.initialize_database()

    def tearDown(self):
        self.path_patch.stop()
        self.tempdir.cleanup()

    def test_ftp_password_is_persisted_but_not_exposed_in_output_list(self):
        database.save_output({
            "id": "ftp-target", "name": "FTP Target", "output_type": "json_files_ftp",
            "transport": "ftp", "method": "POST", "url": "", "ftp_host": "ftp.example.invalid",
            "ftp_port": 21, "ftp_username": "station", "ftp_password": "private-secret",
            "ftp_remote_path": "/metadata/nowplaying.json", "ftp_tls": True, "ftp_passive": True,
            "content_type": "application/json", "payload_template": DEFAULT_TEMPLATE, "enabled": True,
        })
        listed = next(x for x in database.list_outputs() if x["id"] == "ftp-target")
        self.assertNotIn("ftp_password", listed)
        self.assertTrue(listed["ftp_password_configured"])
        self.assertEqual(database.get_output("ftp-target")["ftp_password"], "private-secret")
    def test_ftp_password_is_redacted_from_update_response_and_preserved(self):
        existing = {
            "id": "ftp-update", "name": "FTP Target", "output_type": "custom_text_files_ftp",
            "transport": "ftp", "ftp_host": "ftp.example.invalid", "ftp_port": 21,
            "ftp_username": "station", "ftp_password": "existing-private-secret",
            "ftp_remote_path": "/metadata/nowplaying.txt", "ftp_tls": True, "ftp_passive": True,
        }
        item = OutputCreate(
            name="FTP Target Updated", output_type="custom_text_files_ftp", transport="ftp",
            ftp_host="ftp.example.invalid", ftp_username="station",
            ftp_remote_path="/metadata/nowplaying.txt", ftp_tls=True,
        )
        with patch("app.main.get_output", return_value=existing), patch("app.main.save_output", side_effect=lambda payload: dict(payload)) as save:
            result = asyncio.run(update_output("ftp-update", item))
        self.assertEqual(save.call_args.args[0]["ftp_password"], "existing-private-secret")
        self.assertNotIn("ftp_password", result["output"])
        self.assertTrue(result["output"]["ftp_password_configured"])

    def test_wordpress_station_key_is_persisted_but_redacted(self):
        database.save_output({
            "id": "wordpress", "name": "WordPress", "output_type": "wordpress_plugin",
            "transport": "http", "method": "POST",
            "url": "https://radio.example/wp-json/metaradio/v1/trackinput/",
            "wordpress_station": "main-fm", "wordpress_station_key": "private-station-key",
            "wordpress_timezone": "America/Chicago", "content_type": "application/x-www-form-urlencoded",
            "payload_template": "", "enabled": True,
        })
        listed = next(x for x in database.list_outputs() if x["id"] == "wordpress")
        self.assertNotIn("wordpress_station_key", listed)
        self.assertTrue(listed["wordpress_key_configured"])
        self.assertEqual(database.get_output("wordpress")["wordpress_station_key"], "private-station-key")

    def test_directory_api_credentials_are_persisted_but_redacted(self):
        for profile, secret_field, secret_value, fields in (
            ("mastodon_post", "mastodon_access_token", "mastodon-secret", {"mastodon_instance_url": "https://mastodon.social"}),
            ("bluesky_post", "bluesky_app_password", "bluesky-secret", {"bluesky_handle": "station.bsky.social"}),
            ("radiode", "radiode_api_key", "radio-de-secret", {"radiode_broadcast": "station"}),
            ("radioreg_net", "radioreg_org_token", "radioreg-secret", {"radioreg_stream_id": "stream-uuid"}),
            ("getmeradio", "getmeradio_token", "getmeradio-secret", {"getmeradio_station_id": "12345"}),
            ("google_analytics_4", "ga4_api_secret", "ga4-secret", {"ga4_measurement_id": "G-ABC123", "ga4_client_id": "configured-server-client"}),
            ("matomo_analytics", "matomo_token_auth", "matomo-secret", {"matomo_url": "https://analytics.example.invalid", "matomo_site_id": "1", "matomo_visitor_id": "0123456789abcdef"}),
        ):
            item_id = "directory-" + profile
            config = {
                "id": item_id, "name": profile, "output_type": profile,
                "transport": "http", "method": "GET", "url": "",
                "content_type": "application/json", "payload_template": "", "enabled": True,
                secret_field: secret_value, **fields,
            }
            database.save_output(config)
            listed = next(x for x in database.list_outputs() if x["id"] == item_id)
            self.assertNotIn(secret_field, listed)
            self.assertTrue(listed[secret_field + "_configured"])
            self.assertEqual(database.get_output(item_id)[secret_field], secret_value)

    def test_spinitron_api_key_is_persisted_but_redacted(self):
        database.save_output({
            "id": "spinitron", "name": "Spinitron", "output_type": "spinitron",
            "transport": "http", "method": "POST", "url": "",
            "spinitron_api_key": "private-api-key", "spinitron_live": True,
            "content_type": "application/json", "payload_template": "", "enabled": True,
        })
        listed = next(x for x in database.list_outputs() if x["id"] == "spinitron")
        self.assertNotIn("spinitron_api_key", listed)
        self.assertTrue(listed["spinitron_api_key_configured"])
        saved = database.get_output("spinitron")
        self.assertEqual(saved["spinitron_api_key"], "private-api-key")
        self.assertTrue(saved["spinitron_live"])

    def test_radioplayer_password_is_persisted_but_redacted(self):
        database.save_output({
            "id": "radioplayer", "name": "Radioplayer", "output_type": "radioplayer",
            "transport": "http", "method": "POST", "url": "",
            "radioplayer_rpuid": "82612345", "radioplayer_username": "api-user",
            "radioplayer_password": "private-password",
            "content_type": "application/x-www-form-urlencoded",
            "payload_template": "", "enabled": True,
        })
        listed = next(x for x in database.list_outputs() if x["id"] == "radioplayer")
        self.assertNotIn("radioplayer_password", listed)
        self.assertTrue(listed["radioplayer_password_configured"])
        self.assertEqual(database.get_output("radioplayer")["radioplayer_password"], "private-password")

    def test_aiir_password_is_persisted_but_redacted(self):
        database.save_output({
            "id": "aiir", "name": "Aiir CMS", "output_type": "aiir_cms",
            "transport": "http", "method": "POST", "url": "",
            "aiir_station_id": "12345", "aiir_password": "private-password",
            "content_type": "application/x-www-form-urlencoded",
            "payload_template": "", "enabled": True,
        })
        listed = next(x for x in database.list_outputs() if x["id"] == "aiir")
        self.assertNotIn("aiir_password", listed)
        self.assertTrue(listed["aiir_password_configured"])
        self.assertEqual(database.get_output("aiir")["aiir_password"], "private-password")

    def test_iono_password_is_persisted_but_redacted(self):
        database.save_output({
            "id": "iono", "name": "Iono.fm", "output_type": "iono_fm",
            "transport": "http", "method": "POST", "url": "",
            "iono_host": "stream.example.invalid", "iono_stream_id": "123_primary",
            "iono_password": "private-password",
            "content_type": "application/x-www-form-urlencoded",
            "payload_template": "", "enabled": True,
        })
        listed = next(x for x in database.list_outputs() if x["id"] == "iono")
        self.assertNotIn("iono_password", listed)
        self.assertTrue(listed["iono_password_configured"])
        self.assertEqual(database.get_output("iono")["iono_password"], "private-password")

    def test_output_delivery_logs_are_persisted_and_filterable(self):
        destination = {"id": "website", "name": "Website"}
        metadata = {"artist": "Test Artist", "title": "Test Track"}
        database.record_output_log(
            destination, metadata,
            {"success": True, "status_code": 200, "message": "Request delivered"},
            "2026-12-10T12:00:00+00:00",
        )
        database.record_output_log(
            destination, metadata,
            {"success": False, "status_code": 503, "message": "Service unavailable"},
            "2026-12-10T12:01:00+00:00",
        )
        logs = database.get_output_logs(limit=10, output_id="website")
        self.assertEqual(len(logs), 2)
        self.assertFalse(logs[0]["success"])
        self.assertEqual(logs[0]["status_code"], 503)
        self.assertTrue(logs[1]["success"])
        self.assertEqual(logs[1]["title"], "Test Track")

    def test_streaming_server_credentials_are_available_only_to_internal_dispatch(self):
        database.save_output({
            "id": "icecast", "name": "Icecast", "method": "GET",
            "url": "https://radio.example", "transport": "icecast",
            "host": "", "port": None, "append_newline": True,
            "server_username": "admin", "server_password": "private-secret",
            "mount": "/live.mp3", "stream_id": 1,
            "content_type": "application/json", "payload_template": DEFAULT_TEMPLATE,
            "enabled": True,
        })
        public_item = next(x for x in database.list_outputs() if x["id"] == "icecast")
        self.assertNotIn("server_password", public_item)
        self.assertTrue(public_item["password_configured"])
        internal_item = next(x for x in database.list_outputs(include_secrets=True) if x["id"] == "icecast")
        self.assertEqual(internal_item["server_password"], "private-secret")
        self.assertEqual(database.get_output("icecast")["server_password"], "private-secret")

    def test_create_update_list_and_delete_output(self):
        item = {
            "id": "website", "name": "Website Now Playing", "method": "POST",
            "url": "https://example.invalid/now-playing",
            "content_type": "application/json", "payload_template": DEFAULT_TEMPLATE,
            "enabled": True,
        }
        created = database.save_output(item)
        self.assertEqual(created["id"], "website")
        self.assertTrue(created["enabled"])
        self.assertEqual(created["transport"], "http")
        self.assertTrue(created["append_newline"])
        tcp = database.save_output({
            "id": "tcp-output", "name": "TCP Output", "method": "POST", "url": "",
            "transport": "tcp", "host": "127.0.0.1", "port": 5000,
            "append_newline": True, "content_type": "text/plain",
            "payload_template": "{artist} - {title}", "enabled": True,
        })
        self.assertEqual(tcp["transport"], "tcp")
        self.assertEqual(tcp["host"], "127.0.0.1")
        self.assertEqual(tcp["port"], 5000)
        self.assertTrue(tcp["append_newline"])
        updated = database.save_output(dict(item, name="Updated Website", enabled=False))
        self.assertEqual(updated["name"], "Updated Website")
        self.assertFalse(updated["enabled"])
        self.assertIn("website", [value["id"] for value in database.list_outputs()])
        self.assertTrue(database.delete_output("tcp-output"))
        self.assertTrue(database.delete_output("website"))
        self.assertFalse(database.delete_output("website"))
        self.assertEqual(database.list_outputs(), [])



class OutputProfileTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tempdir.name) / "radio-metadata.sqlite3"
        self.path_patch = patch.object(database, "database_path", return_value=self.db_path)
        self.path_patch.start()
        database.initialize_database()

    def tearDown(self):
        self.path_patch.stop()
        self.tempdir.cleanup()

    def test_output_profile_is_saved_and_defaults_for_legacy_outputs(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "nowplaying.txt"
            item = OutputCreate(
                name="Track History", output_type="track_history_xml_html", transport="file",
                file_path=str(path), content_type="application/xml",
            )
            self.assertEqual(item.output_type, "track_history_xml_html")
            payload = {
                "id": "omnia-rds", "name": item.name, "output_type": item.output_type,
                "transport": item.transport, "method": item.method, "url": item.url,
                "file_path": item.file_path, "host": item.host, "port": item.port,
                "append_newline": item.append_newline, "server_username": item.server_username,
                "server_password": item.server_password, "mount": item.mount,
                "stream_id": item.stream_id, "content_type": item.content_type,
                "payload_template": item.payload_template, "enabled": item.enabled,
            }
            saved = database.save_output(payload)
            self.assertEqual(saved["output_type"], "track_history_xml_html")
            self.assertEqual(database.get_output("omnia-rds")["output_type"], "track_history_xml_html")

    def test_non_rds_vendor_output_profile_is_valid(self):
        item = OutputCreate(name="BreakawayOne HD Cores", output_type="breakawayone_hd_cores", transport="http", url="https://example.invalid")
        self.assertEqual(item.output_type, "breakawayone_hd_cores")

    def test_output_profile_rejects_invalid_identifier(self):
        with self.assertRaises(ValueError):
            OutputCreate(name="Bad profile", output_type="Not A Profile", transport="http", url="https://example.invalid")

if __name__ == "__main__":
    unittest.main()


class SongHistoryExportTests(unittest.TestCase):
    def setUp(self):
        self.records = [{
            "station_id": "main", "station_name": "91.3 Ayclt FM",
            "shortcode": "main", "artist": "Artist & One",
            "title": "<Track>", "album": "Album",
            "artwork_url": "https://example.invalid/art.jpg",
            "recorded_at": "2026-12-11T12:00:00+00:00",
        }]

    def test_xml_export_contains_history_records_and_escapes_values(self):
        from app.outputs import render_song_history_export
        xml_text = render_song_history_export(self.records, "xml")
        root = __import__("xml.etree.ElementTree", fromlist=["ElementTree"]).fromstring(xml_text)
        self.assertEqual(root.attrib["count"], "1")
        self.assertEqual(root.findtext("./Play/Artist"), "Artist & One")
        self.assertEqual(root.findtext("./Play/Title"), "<Track>")

    def test_html_export_escapes_untrusted_track_text(self):
        from app.outputs import render_song_history_export
        page = render_song_history_export(self.records, "html")
        self.assertIn("Artist &amp; One", page)
        self.assertIn("&lt;Track&gt;", page)
        self.assertNotIn("<td><Track></td>", page)

    def test_file_destination_writes_xml_history_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.xml"
            with patch("app.outputs.get_song_history", return_value=self.records):
                result = asyncio.run(deliver_output({
                    "output_type": "track_history_xml_html", "transport": "file",
                    "file_path": str(path), "content_type": "application/xml",
                }, {"artist": "", "title": ""}))
            self.assertTrue(result["success"], result["message"])
            self.assertIn("<SongHistory", path.read_text(encoding="utf-8"))
            self.assertIn("<Title>&lt;Track&gt;</Title>", path.read_text(encoding="utf-8"))

    def test_history_export_rejects_unknown_format(self):
        result = asyncio.run(deliver_output({
            "output_type": "track_history_xml_html", "transport": "file",
            "file_path": "/tmp/history.out", "content_type": "application/json",
        }, {"artist": "A", "title": "B"}))
        self.assertFalse(result["success"])
        self.assertIn("XML or HTML", result["message"])


class HistoryOutputConfigurationTests(unittest.TestCase):
    def test_xml_and_html_content_types_are_accepted(self):
        xml_item = OutputCreate(
            name="History XML", output_type="track_history_xml_html",
            transport="file", file_path="/tmp/history.xml", content_type="application/xml",
        )
        html_item = OutputCreate(
            name="History HTML", output_type="track_history_xml_html",
            transport="file", file_path="/tmp/history.html", content_type="text/html",
        )
        self.assertEqual(xml_item.content_type, "application/xml")
        self.assertEqual(html_item.content_type, "text/html")

    def test_history_profile_rejects_json_content_type(self):
        with self.assertRaises(ValueError):
            OutputCreate(
                name="Invalid History", output_type="track_history_xml_html",
                transport="file", file_path="/tmp/history.json", content_type="application/json",
            )


class OutputDestinationCheckTests(unittest.TestCase):
    def test_file_check_creates_and_removes_probe_without_changing_target(self):
        from app.outputs import check_file_destination
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "nowplaying.txt"
            target.write_text("existing metadata", encoding="utf-8")
            result = asyncio.run(check_file_destination({"file_path": str(target)}))
            self.assertTrue(result["success"], result["message"])
            self.assertEqual(target.read_text(encoding="utf-8"), "existing metadata")
            self.assertEqual([p.name for p in Path(directory).iterdir()], ["nowplaying.txt"])

    def test_file_check_rejects_missing_directory(self):
        from app.outputs import check_file_destination
        result = asyncio.run(check_file_destination({"file_path": "/not-a-real-directory/nowplaying.txt"}))
        self.assertFalse(result["success"])
        self.assertIn("directory", result["message"])

    def test_ftp_check_uploads_and_deletes_unique_probe(self):
        from app.outputs import check_ftp_destination
        class FakeFTP:
            instances = []
            def __init__(self, timeout):
                self.calls = []
                self.__class__.instances.append(self)
            def connect(self, host, port, timeout): self.calls.append(("connect", host, port))
            def login(self, username, password): self.calls.append(("login", username, password))
            def set_pasv(self, enabled): self.calls.append(("passive", enabled))
            def storbinary(self, command, stream): self.calls.append(("store", command, stream.read()))
            def delete(self, path): self.calls.append(("delete", path))
            def quit(self): self.calls.append(("quit",))
            def close(self): pass
        with patch("app.outputs.ftplib.FTP", FakeFTP):
            result = asyncio.run(check_ftp_destination({
                "ftp_host": "ftp.example.invalid", "ftp_port": 21,
                "ftp_username": "station", "ftp_password": "secret",
                "ftp_remote_path": "/metadata/nowplaying.txt", "ftp_passive": True,
            }))
        self.assertTrue(result["success"], result["message"])
        calls = FakeFTP.instances[0].calls
        stored = next(call for call in calls if call[0] == "store")
        deleted = next(call for call in calls if call[0] == "delete")
        self.assertEqual(stored[1].replace("STOR ", ""), deleted[1])
        self.assertIn("/metadata/.radio-metadata-check-", deleted[1])


class SupportedOutputProfileRegistryTests(unittest.TestCase):
    def test_npr_composer_profile_requires_npr_cadence_transport(self):
        with self.assertRaisesRegex(ValueError, "requires the NPR Cadence API transport"):
            OutputCreate(name="NPR", output_type="npr_composer_playlist", transport="http",
                url="https://example.invalid/metadata")
        item = OutputCreate(name="NPR", output_type="npr_composer_playlist",
            transport="nprcadence",
            cadence_channel_id="123e4567-e89b-12d3-a456-426614174000",
            cadence_client_id="client-id", cadence_client_secret="client-secret",
            cadence_timezone="America/Chicago")
        self.assertEqual(item.transport, "nprcadence")

    def test_npr_cadence_transport_cannot_be_used_by_other_profiles(self):
        with self.assertRaisesRegex(ValueError, "only be used with the NPR Composer profile"):
            OutputCreate(name="Generic", output_type="custom_http", transport="nprcadence",
                cadence_channel_id="123e4567-e89b-12d3-a456-426614174000",
                cadence_client_id="client-id", cadence_client_secret="client-secret")

    def test_all_master_output_profiles_are_accepted(self):
        from app.main import OUTPUT_PROFILE_TYPES
        self.assertEqual(len(OUTPUT_PROFILE_TYPES), 58)
        for profile in OUTPUT_PROFILE_TYPES:
            with self.subTest(profile=profile):
                if profile == "npr_composer_playlist":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="nprcadence",
                        cadence_channel_id="123e4567-e89b-12d3-a456-426614174000",
                        cadence_client_id="test-client", cadence_client_secret="test-secret",
                        cadence_timezone="America/Chicago",
                    )
                elif profile == "send_email":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="smtp", smtp_host="smtp.example.invalid", smtp_from="radio@example.invalid", smtp_to="dj@example.invalid")
                elif profile == "wordpress_plugin":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="http", method="POST",
                        url="https://example.invalid/wp-json/metaradio/v1/trackinput/",
                        wordpress_station="main-fm", wordpress_station_key="test-key",
                        wordpress_timezone="America/Chicago",
                    )
                elif profile == "spinitron":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="http", method="POST",
                        spinitron_api_key="test-api-key",
                    )
                elif profile == "tundracast":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="udp",
                        host="127.0.0.1", port=2082, tundracast_group="MUSIC",
                    )
                elif profile == "radioplayer":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="http", method="POST",
                        radioplayer_rpuid="82612345", radioplayer_username="api-user",
                        radioplayer_password="test-password",
                    )
                elif profile == "aiir_cms":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="http", method="POST",
                        aiir_station_id="12345", aiir_password="test-password",
                    )
                elif profile == "iono_fm":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="http", method="POST",
                        iono_host="stream.example.invalid", iono_stream_id="123_primary",
                        iono_password="test-password",
                    )
                elif profile == "tunein_radio":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="http",
                        tunein_station_id="s12345", tunein_partner_id="test-partner",
                        tunein_partner_key="test-key",
                    )
                elif profile == "omnia9_streaming":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="http", method="GET",
                        url="http://192.0.2.10:7380/parameter/stream1/strm_new/metadata_strm",
                    )
                elif profile == "pathfinder_core":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="tcp",
                        host="127.0.0.1", port=9602, server_username="metadata",
                        server_password="secret", pathfinder_slot="NowPlaying", pathfinder_tls=True)
                elif profile == "mastodon_post":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="http",
                        mastodon_instance_url="https://mastodon.social", mastodon_access_token="token")
                elif profile == "bluesky_post":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="http",
                        bluesky_handle="station.bsky.social", bluesky_app_password="app-password")
                elif profile == "radiode":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="http",
                        radiode_broadcast="station", radiode_api_key="radio-de-key")
                elif profile == "radioreg_net":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="http",
                        radioreg_stream_id="stream-uuid", radioreg_org_token="rr_org_token")
                elif profile == "getmeradio":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="http",
                        getmeradio_station_id="12345", getmeradio_token="getmeradio-token")
                elif profile == "google_analytics_4":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="http",
                        ga4_measurement_id="G-ABC123", ga4_api_secret="test-secret", ga4_client_id="configured-server-client")
                elif profile == "matomo_analytics":
                    item = OutputCreate(name="Profile test", output_type=profile, transport="http",
                        matomo_url="https://analytics.example.invalid", matomo_site_id="1", matomo_visitor_id="0123456789abcdef")
                elif profile == "groupme_chat_message":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="groupme",
                        groupme_bot_id="test-groupme-bot-id",
                    )
                elif profile == "telegram_chat_message":
                    item = OutputCreate(
                        name="Profile test", output_type=profile, transport="telegram",
                        telegram_bot_token="123456:abcdefghijklmnopqrstuvwxyzABCDE",
                        telegram_chat_id="@station_channel",
                    )
                elif profile == "orban_opticodec":
                    item = OutputCreate(name="Profile test", output_type=profile,
                        transport="tcp", host="127.0.0.1", port=21100)
                else:
                    item = OutputCreate(
                        name="Profile test", output_type=profile,
                        transport="tcp", host="127.0.0.1", port=9000,
                        content_type="application/xml" if profile == "track_history_xml_html" else "application/json",
                    )
                self.assertEqual(item.output_type, profile)

    def test_unknown_output_profile_is_rejected(self):
        with self.assertRaises(ValueError):
            OutputCreate(
                name="Unknown profile", output_type="not_a_real_output",
                transport="tcp", host="127.0.0.1", port=9000,
            )


class RDSProfileSeparationTests(unittest.TestCase):
    def test_rds_profiles_are_not_general_output_profiles(self):
        from app.main import OUTPUT_PROFILE_TYPES, RDS_OUTPUT_PROFILE_TYPES
        self.assertEqual(len(RDS_OUTPUT_PROFILE_TYPES), 21)
        self.assertTrue(RDS_OUTPUT_PROFILE_TYPES.isdisjoint(OUTPUT_PROFILE_TYPES))
        for profile in RDS_OUTPUT_PROFILE_TYPES:
            with self.subTest(profile=profile):
                with self.assertRaisesRegex(ValueError, "belong in RDS Outputs"):
                    OutputCreate(name="RDS encoder", output_type=profile, transport="tcp", host="127.0.0.1", port=9000)


class TuneInRadioOutputTests(unittest.TestCase):
    def test_tunein_requires_station_id_and_credentials(self):
        item = OutputCreate(
            name="TuneIn", output_type="tunein_radio", transport="http",
            tunein_station_id="s12345", tunein_partner_id="partner",
            tunein_partner_key="secret",
        )
        self.assertEqual(item.tunein_station_id, "s12345")
        with self.assertRaises(ValueError):
            OutputCreate(name="TuneIn", output_type="tunein_radio", transport="http",
                tunein_station_id="12345", tunein_partner_id="partner",
                tunein_partner_key="secret")
        edit_item = OutputCreate(name="TuneIn", output_type="tunein_radio", transport="http",
            tunein_station_id="s12345", tunein_partner_id="partner")
        self.assertEqual(edit_item.tunein_partner_key, "")

    def test_tunein_sends_documented_air_parameters(self):
        class Response:
            status_code = 200
            text = "OK"
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def get(self, url, **kwargs):
                self.url = url
                self.params = kwargs["params"]
                self.follow_redirects = kwargs.get("follow_redirects")
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = asyncio.run(deliver_output({
                "output_type": "tunein_radio", "transport": "http",
                "tunein_station_id": "s12345", "tunein_partner_id": "partner-id",
                "tunein_partner_key": "private-key",
            }, {"artist": "Beyoncé & Friends", "title": "Café + Live", "album": "Live & Loud"}))
        self.assertTrue(result["success"])
        self.assertEqual(client.url, "http://air.radiotime.com/Playing.ashx")
        self.assertEqual(client.params, {
            "partnerId": "partner-id", "partnerKey": "private-key", "id": "s12345",
            "title": "Café + Live", "artist": "Beyoncé & Friends", "album": "Live & Loud",
        })
        self.assertFalse(client.follow_redirects)
        self.assertEqual(result["status_code"], 200)
        self.assertIn("does not verify that the track is visible", result["message"])
        self.assertIn("AIR response: OK", result["message"])
        self.assertNotIn("private-key", result["message"])

    def test_tunein_logs_non_200_response_body_without_credentials(self):
        class Response:
            status_code = 401
            text = "Invalid partner credentials"
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def get(self, url, **kwargs): return Response()
        with patch("app.outputs.httpx.AsyncClient", return_value=Client()):
            result = asyncio.run(deliver_output({
                "output_type": "tunein_radio", "transport": "http",
                "tunein_station_id": "s12345", "tunein_partner_id": "partner-id",
                "tunein_partner_key": "private-key",
            }, {"artist": "Artist", "title": "Song"}))
        self.assertFalse(result["success"])
        self.assertEqual(result["status_code"], 401)
        self.assertIn("HTTP 401", result["message"])
        self.assertIn("AIR response: Invalid partner credentials", result["message"])
        self.assertNotIn("private-key", result["message"])

    def test_tunein_rejects_missing_artist_or_title_without_request(self):
        result = asyncio.run(deliver_output({
            "output_type": "tunein_radio", "transport": "http",
            "tunein_station_id": "s12345", "tunein_partner_id": "partner",
            "tunein_partner_key": "secret",
        }, {"artist": "", "title": "Song"}))
        self.assertFalse(result["success"])
        self.assertIn("no request was sent", result["message"])


class Omnia9StreamingOutputTests(unittest.TestCase):
    def test_omnia9_sends_formatted_track_using_set_parameter(self):
        class Response:
            status_code = 200
            is_success = True
        class Client:
            def __init__(self, **kwargs): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *args): return False
            async def get(self, url, **kwargs):
                self.url = url
                self.params = kwargs.get("params")
                self.follow_redirects = kwargs.get("follow_redirects")
                return Response()
        client = Client()
        with patch("app.outputs.httpx.AsyncClient", return_value=client):
            result = asyncio.run(deliver_output({
                "output_type": "omnia9_streaming", "transport": "http",
                "method": "GET", "url": "http://192.0.2.10:7380/parameter/stream2/strm_new/metadata_strm",
            }, {"artist": "Beyoncé & Friends", "title": "Café + Live"}))
        self.assertTrue(result["success"])
        self.assertEqual(client.url, "http://192.0.2.10:7380/parameter/stream2/strm_new/metadata_strm")
        self.assertEqual(client.params, {"set": "Beyoncé & Friends - Café + Live"})
        self.assertFalse(client.follow_redirects)

    def test_omnia9_requires_title_and_valid_parameter_url(self):
        result = asyncio.run(deliver_output({
            "output_type": "omnia9_streaming", "transport": "http",
            "method": "GET", "url": "http://192.0.2.10:7380/parameter/stream1/strm_new/metadata_strm",
        }, {"artist": "Artist", "title": ""}))
        self.assertFalse(result["success"])
        self.assertIn("requires a track title", result["message"])
        result = asyncio.run(deliver_output({
            "output_type": "omnia9_streaming", "transport": "http",
            "method": "GET", "url": "http://192.0.2.10:7380/other/path",
        }, {"artist": "Artist", "title": "Track"}))
        self.assertFalse(result["success"])
        self.assertIn("metadata parameter endpoint", result["message"])

    def test_omnia9_profile_requires_http_get_and_documented_path(self):
        item = OutputCreate(
            name="Omnia.9", output_type="omnia9_streaming", transport="http", method="GET",
            url="http://192.0.2.10:7380/parameter/stream1/strm_new/metadata_strm",
        )
        self.assertEqual(item.output_type, "omnia9_streaming")
        with self.assertRaises(ValueError):
            OutputCreate(name="Omnia.9", output_type="omnia9_streaming", transport="http", method="POST",
                url="http://192.0.2.10:7380/parameter/stream1/strm_new/metadata_strm")
        with self.assertRaises(ValueError):
            OutputCreate(name="Omnia.9", output_type="omnia9_streaming", transport="http", method="GET",
                url="http://192.0.2.10:7380/other/path")


class OrbanOpticodecOutputTests(unittest.TestCase):
    def test_orban_sends_utf8_xml_event_over_tcp_and_closes_document(self):
        async def run_test():
            received = []
            async def handle(reader, writer):
                received.append(await reader.read())
                writer.close()
                await writer.wait_closed()
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                result = await deliver_output({
                    "output_type": "orban_opticodec", "transport": "tcp",
                    "host": "127.0.0.1", "port": port, "append_newline": True,
                }, {"artist": "Beyoncé & Friends", "title": "Café <Live>",
                    "artwork_url": "https://example.invalid/cover.png"})
                await asyncio.sleep(0)
                return result, received
            finally:
                server.close()
                await server.wait_closed()
        result, received = asyncio.run(run_test())
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(len(received), 1)
        self.assertFalse(received[0].endswith(b"\n"))
        root = ET.fromstring(received[0].decode("utf-8"))
        self.assertEqual(root.tag, "event")
        self.assertEqual(root.findtext("artist"), "Beyoncé & Friends")
        self.assertEqual(root.findtext("title"), "Café <Live>")
        self.assertEqual(root.findtext("image"), "https://example.invalid/cover.png")

    def test_orban_requires_artist_title_and_tcp(self):
        result = asyncio.run(deliver_output({
            "output_type": "orban_opticodec", "transport": "udp",
            "host": "127.0.0.1", "port": 21100,
        }, {"artist": "Artist", "title": "Track"}))
        self.assertFalse(result["success"])
        self.assertIn("requires TCP", result["message"])
        result = asyncio.run(deliver_output({
            "output_type": "orban_opticodec", "transport": "tcp",
            "host": "127.0.0.1", "port": 21100,
        }, {"artist": "", "title": "Track"}))
        self.assertFalse(result["success"])
        self.assertIn("both artist and title", result["message"])

    def test_orban_profile_requires_tcp_transport(self):
        item = OutputCreate(name="Orban Opticodec-PC", output_type="orban_opticodec",
            transport="tcp", host="127.0.0.1", port=21100)
        self.assertEqual(item.output_type, "orban_opticodec")
        with self.assertRaisesRegex(ValueError, "requires TCP/IP"):
            OutputCreate(name="Orban Opticodec-PC", output_type="orban_opticodec",
                transport="udp", host="127.0.0.1", port=21100)


class StreamSLiveEncoderOutputTests(unittest.TestCase):
    def test_streams_sends_documented_event_xml_over_tcp(self):
        async def run_test():
            received = []
            async def handle(reader, writer):
                received.append(await reader.read())
                writer.close()
                await writer.wait_closed()
            server = await asyncio.start_server(handle, "127.0.0.1", 0)
            port = server.sockets[0].getsockname()[1]
            try:
                result = await deliver_output({
                    "output_type": "streams", "transport": "tcp",
                    "host": "127.0.0.1", "port": port,
                }, {
                    "artist": "Beyoncé & Friends", "title": "Café <Live>",
                    "artwork_url": "https://example.invalid/cover.png",
                })
                await asyncio.sleep(0)
                return result, received
            finally:
                server.close()
                await server.wait_closed()
        result, received = asyncio.run(run_test())
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(len(received), 1)
        root = ET.fromstring(received[0].decode("utf-8").strip())
        self.assertEqual(root.tag, "Event")
        self.assertEqual(root.findtext("artist"), "Beyoncé & Friends")
        self.assertEqual(root.findtext("title"), "Café <Live>")
        self.assertEqual(root.findtext("image1"), "https://example.invalid/cover.png")

    def test_streams_rejects_non_tcp_and_missing_track_fields(self):
        result = asyncio.run(deliver_output({
            "output_type": "streams", "transport": "udp",
            "host": "127.0.0.1", "port": 9000,
        }, {"artist": "Artist", "title": "Track"}))
        self.assertFalse(result["success"])
        self.assertIn("requires TCP", result["message"])
        result = asyncio.run(deliver_output({
            "output_type": "streams", "transport": "tcp",
            "host": "127.0.0.1", "port": 9000,
        }, {"artist": "", "title": "Track"}))
        self.assertFalse(result["success"])
        self.assertIn("both artist and title", result["message"])


class StreamingServerMetadataDeliveryTests(unittest.IsolatedAsyncioTestCase):
    class FakeResponse:
        def __init__(self, status_code, text):
            self.status_code = status_code
            self.text = text
            self.is_success = 200 <= status_code < 300

    class FakeClient:
        def __init__(self, response, calls):
            self.response = response
            self.calls = calls

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, traceback):
            return False

        async def get(self, url, *, params, auth=None):
            self.calls.append({"url": url, "params": params, "auth": auth})
            return self.response

    async def test_icecast_requires_explicit_metadata_confirmation(self):
        calls = []
        response = self.FakeResponse(
            200,
            "<iceresponse><return>1</return><message>Metadata update successful</message></iceresponse>",
        )
        with patch("app.outputs.httpx.AsyncClient", side_effect=lambda **kwargs: self.FakeClient(response, calls)):
            result = await deliver_output({
                "output_type": "streamguys_icecast", "transport": "icecast",
                "url": "https://stream.example", "mount": "/live.mp3",
                "server_username": "source", "server_password": "secret",
            }, {"artist": "Test Artist", "title": "Test Track"})
        self.assertTrue(result["success"], result["message"])
        self.assertEqual(result["message"], "Icecast confirmed the metadata update.")
        self.assertEqual(calls[0]["url"], "https://stream.example/admin/metadata")
        self.assertEqual(calls[0]["params"]["song"], "Test Artist - Test Track")
        self.assertEqual(calls[0]["auth"], ("source", "secret"))

    async def test_icecast_http_success_without_server_confirmation_is_not_success(self):
        calls = []
        response = self.FakeResponse(200, "<iceresponse><return>0</return><message>Mountpoint not found</message></iceresponse>")
        with patch("app.outputs.httpx.AsyncClient", side_effect=lambda **kwargs: self.FakeClient(response, calls)):
            result = await deliver_output({
                "output_type": "streamguys_icecast", "transport": "icecast",
                "url": "https://stream.example", "mount": "/missing.mp3",
                "server_password": "secret",
            }, {"artist": "Test Artist", "title": "Test Track"})
        self.assertFalse(result["success"])
        self.assertIn("did not confirm", result["message"])

    async def test_shoutcast_http_error_is_reported_as_failure(self):
        calls = []
        response = self.FakeResponse(403, "Access denied")
        with patch("app.outputs.httpx.AsyncClient", side_effect=lambda **kwargs: self.FakeClient(response, calls)):
            result = await deliver_output({
                "output_type": "custom_http", "transport": "shoutcast",
                "url": "https://stream.example", "stream_id": 2,
                "server_password": "wrong",
            }, {"artist": "Test Artist", "title": "Test Track"})
        self.assertFalse(result["success"])
        self.assertEqual(result["status_code"], 403)
        self.assertEqual(calls[0]["url"], "https://stream.example/admin.cgi")
        self.assertEqual(calls[0]["params"]["sid"], "2")
        self.assertEqual(calls[0]["params"]["mode"], "updinfo")
        self.assertEqual(calls[0]["params"]["pass"], "wrong")


class GenericNetworkOutputValidationTests(unittest.IsolatedAsyncioTestCase):
    async def test_tcp_rejects_non_numeric_port_without_connecting(self):
        with patch("app.outputs.asyncio.open_connection") as connect:
            result = await deliver_output({
                "output_type": "custom_tcp_udp", "transport": "tcp",
                "host": "127.0.0.1", "port": "not-a-port",
            }, {"artist": "Test", "title": "Track"})
        connect.assert_not_called()
        self.assertFalse(result["success"])
        self.assertIn("integer between 1 and 65535", result["message"])

    async def test_udp_rejects_non_numeric_port_without_resolving(self):
        with patch("app.outputs.asyncio.get_running_loop") as get_loop:
            result = await deliver_output({
                "output_type": "custom_tcp_udp", "transport": "udp",
                "host": "127.0.0.1", "port": "not-a-port",
            }, {"artist": "Test", "title": "Track"})
        get_loop.assert_not_called()
        self.assertFalse(result["success"])
        self.assertIn("integer between 1 and 65535", result["message"])

    async def test_tcp_rejects_out_of_range_port_without_connecting(self):
        with patch("app.outputs.asyncio.open_connection") as connect:
            result = await deliver_output({
                "output_type": "custom_tcp_udp", "transport": "tcp",
                "host": "127.0.0.1", "port": 70000,
            }, {"artist": "Test", "title": "Track"})
        connect.assert_not_called()
        self.assertFalse(result["success"])
        self.assertIn("host or port is not configured", result["message"])


    async def test_overflowing_ports_fail_before_ftp_udp_or_pathfinder_network_io(self):
        with patch("app.outputs.ftplib.FTP") as ftp:
            ftp_result = await deliver_output({
                "transport": "ftp", "ftp_host": "example.invalid",
                "ftp_username": "user", "ftp_password": "secret",
                "ftp_remote_path": "/metadata.txt", "ftp_port": float("inf"),
            }, {"artist": "Test", "title": "Track"})
        ftp.assert_not_called()
        self.assertFalse(ftp_result["success"])
        self.assertIn("valid port", ftp_result["message"])

        with patch("app.outputs.asyncio.get_running_loop") as get_loop:
            udp_result = await deliver_output({
                "output_type": "tundracast", "transport": "udp",
                "host": "127.0.0.1", "port": float("inf"),
                "tundracast_group": "MUSIC",
            }, {"artist": "Test", "title": "Track", "playout_id": "cut-1"})
        get_loop.assert_not_called()
        self.assertFalse(udp_result["success"])
        self.assertIn("MCS host and UDP metadata port", udp_result["message"])

        with patch("app.outputs.asyncio.open_connection") as connect:
            pathfinder_result = await deliver_output({
                "output_type": "pathfinder_core", "transport": "tcp",
                "host": "127.0.0.1", "port": float("inf"),
                "server_username": "user", "server_password": "secret",
                "pathfinder_slot": "NowPlaying",
            }, {"artist": "Test", "title": "Track"})
        connect.assert_not_called()
        self.assertFalse(pathfinder_result["success"])
        self.assertIn("valid host", pathfinder_result["message"])


class StationSpecificOutputRoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_dispatch_only_queues_outputs_assigned_to_incoming_station(self):
        import app.main as main_module

        main_module.pending_output_metadata.clear()
        destinations = [
            {"id": "main-output", "name": "Main output", "enabled": True, "station_id": "main-input"},
            {"id": "hd2-output", "name": "HD2 output", "enabled": True, "station_id": "hd2-input"},
            {"id": "all-output", "name": "All station output", "enabled": True, "station_id": "*"},
        ]
        with (
            patch.object(main_module, "get_active_live_override", return_value=None),
            patch.object(main_module, "get_active_scheduled_message", return_value=None),
            patch.object(main_module, "apply_artwork", side_effect=lambda metadata, entries: metadata),
            patch.object(main_module, "get_application_settings", return_value={}),
            patch.object(main_module, "get_station_artwork_settings", return_value={}),
            patch.object(main_module, "lookup_artwork", new=AsyncMock(side_effect=lambda metadata, **kwargs: metadata)),
            patch.object(main_module, "apply_data_rules", side_effect=lambda metadata, rules, station_id: (metadata, True, [])),
            patch.object(main_module, "list_artwork_entries", return_value=[]),
            patch.object(main_module, "list_data_rules", return_value=[]),
            patch.object(main_module, "dispatch_rds_metadata", new=AsyncMock()),
            patch.object(main_module, "list_outputs", return_value=destinations),
        ):
            await main_module.dispatch_metadata({
                "id": "main-input", "name": "Main", "artist": "Test Artist",
                "title": "Main Track", "online": True,
            })

        try:
            self.assertEqual(set(main_module.pending_output_metadata), {"main-output", "all-output"})
            self.assertEqual(main_module.pending_output_metadata["main-output"]["title"], "Main Track")
            self.assertEqual(main_module.pending_output_metadata["all-output"]["title"], "Main Track")
        finally:
            main_module.pending_output_metadata.clear()

    def test_output_station_assignment_defaults_to_all_and_validates_ids(self):
        default = OutputCreate(name="Legacy-compatible output", url="https://example.invalid/metadata")
        self.assertEqual(default.station_id, "*")
        selected = OutputCreate(name="Main output", url="https://example.invalid/metadata", station_id="main-input")
        self.assertEqual(selected.station_id, "main-input")
        with self.assertRaises(ValueError):
            OutputCreate(name="Invalid output", url="https://example.invalid/metadata", station_id="Main Station!")
