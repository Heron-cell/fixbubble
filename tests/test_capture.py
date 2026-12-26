import unittest

from fixbubble.capture import SOURCE_LABELS, capture_from_window, capture_terminal
from fixbubble.rules import normalize_text, strip_ansi


class CleanTextTests(unittest.TestCase):
    def test_strip_ansi(self):
        self.assertEqual(strip_ansi("\x1b[31mred\x1b[0m"), "red")

    def test_normalize(self):
        raw = "a   \r\nb\t\n\n\n"
        self.assertEqual(normalize_text(raw), "a\nb")

    def test_max_lines(self):
        raw = "\n".join(str(i) for i in range(50))
        out = normalize_text(raw, max_lines=10)
        self.assertEqual(out.splitlines(), [str(i) for i in range(40, 50)])


class CaptureFallbackTests(unittest.TestCase):
    def test_invalid_hwnd(self):
        res = capture_from_window(0)
        self.assertFalse(res.ok)
        self.assertIn("已关闭", res.note)

    def test_non_terminal_no_clipboard(self):
        res = capture_terminal(0, max_lines=10, allow_clipboard=False)
        self.assertFalse(res.ok)

    def test_source_labels(self):
        self.assertEqual(SOURCE_LABELS["windows-terminal"], "Windows Terminal")
        self.assertEqual(SOURCE_LABELS["conhost"], "控制台窗口")
        self.assertEqual(SOURCE_LABELS["clipboard"], "剪贴板")
        self.assertEqual(SOURCE_LABELS["screen-ocr"], "窗口报错区域")
        self.assertEqual(SOURCE_LABELS["ide-uia"], "IDE 集成终端")


if __name__ == "__main__":
    unittest.main()
