import unittest

from fixbubble.ocr import clamp_region, collapse_ocr_text, ocr_looks_like_terminal, ocr_text_actionable, repair_ocr_errors
from fixbubble.rules import diagnose
from fixbubble.winutil import get_window_info


class OcrTextTests(unittest.TestCase):
    def test_collapse_cjk_spaces(self):
        raw = "不 是 内 部 或 外 部 命 令 ， 也 不 是 可 运 行 的 程 序"
        self.assertEqual(collapse_ocr_text(raw), "不是内部或外部命令，也不是可运行的程序")

    def test_actionable_terminal_error(self):
        self.assertTrue(ocr_text_actionable("ModuleNotFoundError: No module named 'qrcode'"))
        self.assertTrue(ocr_text_actionable("不 是 内 部 或 外 部 命 令"))

    def test_repair_common_ocr_confusions(self):
        raw = "Modu1eNotFoundError: NO module named ' requests '"
        fixed = repair_ocr_errors(raw)
        self.assertIn("ModuleNotFoundError", fixed)
        self.assertIn("No module named 'requests'", fixed)
        diag = diagnose(collapse_ocr_text(raw))
        self.assertTrue(diag.matched)
        self.assertEqual(diag.command, "python -m pip install requests")

        spaced = repair_ocr_errors("Fi1eNotFoundError: [Errno 2 ] NO s u c h file 0 r directory: 'a.txt'")
        self.assertIn("FileNotFoundError: [Errno 2]", spaced)
        self.assertTrue(diagnose(spaced).matched)

        bash = repair_ocr_errors("ba s h：gc c：command not found")
        self.assertEqual(bash, "bash: gcc: command not found")
        self.assertTrue(diagnose(bash).matched)

    def test_terminal_surface_requires_prompt_or_chrome(self):
        self.assertTrue(ocr_looks_like_terminal("PS C:\\proj>\nModuleNotFoundError: No module named 'x'"))
        self.assertTrue(ocr_looks_like_terminal("TERMINAL\nPROBLEMS\nOUTPUT"))
        self.assertFalse(ocr_looks_like_terminal("按下全局快捷键后，工具截取当前活动窗口的报错区域。"))

    def test_rejects_chat_prose(self):
        prose = (
            "场景一：代码报错/终端红字一键就地诊断与修复\n"
            "按下全局快捷键后，工具截取当前活动窗口的报错区域。\n"
            "本地规则库匹配常见环境错误，未知错误再请求轻量 API。"
        )
        self.assertFalse(ocr_text_actionable(prose))

    def test_clamp_region_stays_inside_window(self):
        box = clamp_region(800, 600, 10, 10, 400, 300)
        self.assertEqual(box, (0, 0, 400, 300))
        box = clamp_region(800, 600, 790, 590, 400, 300)
        self.assertEqual(box, (400, 300, 800, 600))


class IdeWindowInfoTests(unittest.TestCase):
    def test_unknown_hwnd_is_not_ide(self):
        info = get_window_info(0)
        self.assertFalse(info.is_ide)
        self.assertFalse(info.is_terminal)


if __name__ == "__main__":
    unittest.main()
