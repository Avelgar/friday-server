"""Environment parsing tests for the role-specific API key pools."""
import importlib
import os
import unittest
from unittest import mock

from app.config import secrets


class ApiKeyEnvironmentTests(unittest.TestCase):
    def _load_with_env(self, env):
        original = os.environ.copy()
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                config = importlib.reload(secrets)
                return (
                    list(config.DIRECT_GEMINI_KEYS),
                    list(config.ROUTER_KEYS),
                    list(config.ANTIGRAVITY_KEYS),
                )
        finally:
            os.environ.clear()
            os.environ.update(original)
            importlib.reload(secrets)

    def test_loads_three_independent_pools(self):
        config = self._load_with_env({
            "GEMINI4_KEY": " direct-key ",
            "ROUTER_KEYS": "router-1, router-2\nrouter-3",
            "ANTIGRAVITY_KEYS": "ag-1,ag-2",
        })

        self.assertEqual(config, (
            ["direct-key"],
            ["router-1", "router-2", "router-3"],
            ["ag-1", "ag-2"],
        ))

    def test_legacy_keys_remain_available_when_new_variables_are_absent(self):
        config = self._load_with_env({"GEMINI_KEYS": "old-1, old-2"})

        self.assertEqual(config, (
            ["old-1"],
            ["old-1", "old-2"],
            ["old-1", "old-2"],
        ))

    def test_explicit_empty_pool_does_not_fall_back_to_legacy(self):
        config = self._load_with_env({"GEMINI_KEYS": "old", "ROUTER_KEYS": ""})

        self.assertEqual(config[1], [])


if __name__ == "__main__":
    unittest.main()
