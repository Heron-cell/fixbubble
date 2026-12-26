import json
import os
import tempfile
import unittest
from pathlib import Path

from fixbubble.config import load_config, write_default_config
from fixbubble.winutil import parse_hotkey


class HotkeyTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(parse_hotkey("alt+e"), (0x0001, 0x45))
        self.assertEqual(parse_hotkey("Ctrl+Alt+Q"), (0x0003, 0x51))
        self.assertEqual(parse_hotkey("f9"), (0, 0x78))
        self.assertEqual(parse_hotkey(" win + shift + s "), (0x0008 | 0x0004, 0x53))

    def test_invalid(self):
        for bad in ("", "alt+", "hyper+e", "alt+nokey"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                parse_hotkey(bad)


class ConfigTests(unittest.TestCase):
    def test_load_from_file_and_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "hotkey": "ctrl+alt+f",
                        "capture_lines": 25,
                        "ai": {"enabled": True, "api_key": "file-key", "model": "m"},
                    }
                ),
                encoding="utf-8",
            )
            old = dict(os.environ)
            try:
                os.environ["FIXBUBBLE_API_KEY"] = "env-key"
                os.environ["FIXBUBBLE_AI_MODEL"] = "env-model"
                cfg = load_config(path)
                self.assertEqual(cfg.hotkey, "ctrl+alt+f")
                self.assertEqual(cfg.capture_lines, 25)
                self.assertEqual(cfg.ai.api_key, "env-key")
                self.assertEqual(cfg.ai.model, "env-model")
                self.assertTrue(cfg.ai_ready())
            finally:
                os.environ.clear()
                os.environ.update(old)

    def test_bad_file_uses_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            cfg = load_config(path)
            self.assertEqual(cfg.hotkey, "alt+e")
            self.assertEqual(cfg.capture_lines, 20)
            self.assertFalse(cfg.ai_ready())

    def test_string_false_does_not_enable_ai(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps({"ai": {"enabled": "false", "api_key": "k", "base_url": "http://x", "model": "m"}}),
                encoding="utf-8",
            )
            cfg = load_config(path)
            self.assertFalse(cfg.ai.enabled)
            self.assertFalse(cfg.ai_ready())

    def test_write_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "config.json"
            write_default_config(path)
            self.assertTrue(path.exists())
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["hotkey"], "alt+e")
            self.assertEqual(data["ai"]["enabled"], False)


if __name__ == "__main__":
    unittest.main()
