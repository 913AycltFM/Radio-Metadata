import asyncio
import unittest

from app.output_adapters import FunctionOutputAdapter, OutputAdapterRegistry


class OutputAdapterRegistryTests(unittest.TestCase):
    def test_register_and_lookup_adapter(self):
        async def handler(destination, metadata):
            return {"success": True, "message": metadata["title"]}

        registry = OutputAdapterRegistry()
        adapter = FunctionOutputAdapter("example_output", handler)
        registry.register(adapter)

        self.assertIs(registry.get("example_output"), adapter)
        self.assertEqual(registry.profile_ids(), frozenset({"example_output"}))
        result = asyncio.run(registry.get("example_output").deliver({}, {"title": "Test"}))
        self.assertEqual(result, {"success": True, "message": "Test"})

    def test_duplicate_registration_is_rejected(self):
        async def handler(destination, metadata):
            return {"success": True}

        registry = OutputAdapterRegistry()
        registry.register(FunctionOutputAdapter("example_output", handler))
        with self.assertRaises(ValueError):
            registry.register(FunctionOutputAdapter("example_output", handler))

    def test_missing_adapter_returns_none(self):
        self.assertIsNone(OutputAdapterRegistry().get("not_registered"))


if __name__ == "__main__":
    unittest.main()
