import unittest

from app.main import read_station


class InputDispatchSafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_connector_fails_closed_instead_of_using_azuracast(self):
        source = {
            "id": "stale-input",
            "name": "Stale connector",
            "input_type": "connector_removed_from_registry",
            "base_url": "https://example.invalid",
            "station_shortcode": "main",
        }

        result = await read_station(None, source, record_history=False)

        self.assertFalse(result["online"])
        self.assertEqual(result["input_type"], "connector_removed_from_registry")
        self.assertIn("No input handler is registered", result["error"])


if __name__ == "__main__":
    unittest.main()
