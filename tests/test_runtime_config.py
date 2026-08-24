import json
import os
import unittest

from main import get_runtime_config, parse_discord_channels, normalize_category, is_safe_category_path


class RuntimeConfigTest(unittest.TestCase):
    def test_category_aliases_are_normalized_for_origin_paths(self):
        self.assertEqual(normalize_category("dxo"), "dxo")
        self.assertEqual(normalize_category("origin"), "origin")
        self.assertTrue(is_safe_category_path("dxo", "ROC1150718/DSC/1.1"))
        self.assertTrue(is_safe_category_path("origin", "ROC1150718/DSC/1.1"))

    def test_env_overrides_defaults(self):
        os.environ["ACCESS_KEY"] = "demo-access-key"
        os.environ["DXO_PATH"] = r"C:\Tools\PureRAW.exe"
        os.environ["DISCORD_PASSWORD"] = "demo-discord-password"
        os.environ["DISCORD_CHANNELS_JSON"] = json.dumps({"general": "https://example.test/webhook"})

        config = get_runtime_config()

        self.assertEqual(config["ACCESS_KEY"], "demo-access-key")
        self.assertEqual(config["DXO_PATH"], r"C:\Tools\PureRAW.exe")
        self.assertEqual(config["DISCORD_PASSWORD"], "demo-discord-password")
        self.assertEqual(config["DISCORD_CHANNELS"], {"general": "https://example.test/webhook"})
        self.assertEqual(parse_discord_channels("{" + '"general": "https://example.test/webhook"' + "}"), {"general": "https://example.test/webhook"})


if __name__ == "__main__":
    unittest.main()
