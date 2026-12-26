import unittest

from fixbubble.models import Diagnosis
from fixbubble.stale import (
    check_stale,
    error_in_lines,
    find_overlap,
    make_handled,
    snapshot_lines,
)

OLD_LINES = [
    "$ python pipeline.py",
    "[pipeline] loading config ...",
    "Traceback (most recent call last):",
    '  File "demo.py", line 25, in <module>',
    "    importlib.import_module('qrcode')",
    "ModuleNotFoundError: No module named 'qrcode'",
    "$ ",
]


def _diag(error_line="ModuleNotFoundError: No module named 'qrcode'", matched_text="ModuleNotFoundError: No module named 'qrcode'"):
    return Diagnosis(
        matched=True,
        source="rule",
        rule_id="py_module_missing",
        title="缺少 Python 模块 qrcode",
        summary="缺少 Python 模块 qrcode，安装对应的 pip 包即可。",
        command="python -m pip install qrcode",
        risk="safe",
        confidence=0.95,
        error_line=error_line,
        matched_text=matched_text,
    )


class OverlapTests(unittest.TestCase):
    def test_snapshot_lines_drops_blank_and_rstrips(self):
        self.assertEqual(snapshot_lines("a  \r\n\r\n b\t\n\n"), ["a", " b"])

    def test_unsaturated_append(self):
        old = ["A", "B", "P"]
        self.assertEqual(find_overlap(old, old + ["Y1", "Y2"]), 3)

    def test_prompt_line_extended(self):
        # 未满屏：最后一行提示符被追加了命令（P → Pcmd）
        old = ["A", "B", "P"]
        self.assertEqual(find_overlap(old, ["A", "B", "Pcmd", "out"]), 2)

    def test_full_buffer_scrolled(self):
        # 已满 40 行：新屏幕 = 旧屏幕后 32 行 + 8 行新输出
        old = [f"L{i}" for i in range(40)]
        new = old[8:] + [f"N{i}" for i in range(8)]
        self.assertEqual(find_overlap(old, new), 32)

    def test_full_buffer_prompt_extended(self):
        # 满屏且最后一行提示符被追加命令：重叠区少一行
        old = [f"L{i}" for i in range(40)]
        new = old[10:39] + ["PromptCmd", "out"]
        self.assertEqual(find_overlap(old, new), 29)

    def test_cleared_screen(self):
        old = ["A", "B", "PS C:\\>"]
        self.assertEqual(find_overlap(old, ["PS C:\\>"]), 1)

    def test_no_overlap(self):
        self.assertEqual(find_overlap(["A", "B"], ["X", "Y"]), 0)


class CheckStaleTests(unittest.TestCase):
    def setUp(self):
        self.record = make_handled(
            hwnd=100,
            snapshot_text="\n".join(OLD_LINES),
            command="python -m pip install qrcode",
            diag=_diag(),
            ts=1.0,
        )

    def test_make_handled_fields(self):
        self.assertEqual(self.record.hwnd, 100)
        self.assertEqual(len(self.record.lines), 7)
        self.assertEqual(self.record.rule_id, "py_module_missing")
        self.assertEqual(self.record.error_line, "ModuleNotFoundError: No module named 'qrcode'")
        self.assertEqual(self.record.command, "python -m pip install qrcode")

    def test_stale_after_pip_success(self):
        new_text = "\n".join(
            OLD_LINES[:-1]
            + [
                "$ python -m pip install qrcode",
                "Collecting qrcode",
                "Successfully installed qrcode-8.3.1",
                "$ ",
            ]
        )
        check = check_stale(self.record, new_text)
        self.assertFalse(check.record_gone)
        self.assertTrue(check.is_stale)
        self.assertEqual(check.overlap, 6)
        self.assertIn("Successfully installed", check.appended_text)
        self.assertNotIn("Traceback", check.appended_text)

    def test_stale_when_nothing_changed(self):
        check = check_stale(self.record, "\n".join(OLD_LINES))
        self.assertTrue(check.is_stale)
        self.assertEqual(check.appended_text, "")

    def test_stale_after_scroll(self):
        old_full = [f"L{i}" for i in range(40)]
        old_full[30] = "ModuleNotFoundError: No module named 'qrcode'"
        record = make_handled(200, "\n".join(old_full), "python -m pip install qrcode", _diag())
        new_text = "\n".join(old_full[5:39] + ["$ pip output", "Successfully installed qrcode-8.3.1", "$ "])
        check = check_stale(record, new_text)
        self.assertTrue(check.is_stale)
        self.assertEqual(check.overlap, 34)
        self.assertIn("Successfully installed", check.appended_text)

    def test_record_gone_when_screen_cleared(self):
        check = check_stale(self.record, "PS C:\\Users\\Lenovo>")
        self.assertTrue(check.record_gone)
        self.assertFalse(check.is_stale)

    def test_record_gone_when_old_error_scrolled_away(self):
        # 新屏幕仍与旧快照有重叠（traceback 前几行还在），但报错行本身已经滚出屏幕
        new_text = "\n".join(OLD_LINES[2:5] + ["new output 1", "new output 2"])
        check = check_stale(self.record, new_text)
        self.assertFalse(check.is_stale)
        self.assertTrue(check.record_gone)
        self.assertIn("new output 1", check.appended_text)

    def test_fresh_error_appended_is_not_stale(self):
        # 修复后又跑了一次程序，新增输出里出现新的 traceback
        new_text = "\n".join(
            OLD_LINES[:-1]
            + [
                "$ python -m pip install qrcode",
                "Successfully installed qrcode-8.3.1",
                "$ python pipeline.py",
                "Traceback (most recent call last):",
                "ModuleNotFoundError: No module named 'tabulate'",
                "$ ",
            ]
        )
        check = check_stale(self.record, new_text)
        self.assertFalse(check.record_gone)
        self.assertTrue(check.is_stale)  # 旧报错仍在重叠区
        self.assertIn("No module named 'tabulate'", check.appended_text)
        self.assertTrue(error_in_lines(self.record, snapshot_lines(new_text)[:6]))
        self.assertFalse(error_in_lines(self.record, snapshot_lines(new_text)[6:]))

    def test_ai_record_uses_error_line(self):
        diag = Diagnosis(
            matched=True,
            source="ai",
            title="AI 建议：未知运行时错误",
            command="echo fixbubble_ai_ok",
            risk="confirm",
            error_line="RuntimeError: flux capacitor out of sync (code FIX-42)",
            matched_text="",
        )
        snapshot = "\n".join(
            [
                "Loading flux capacitor driver ...",
                "Traceback (most recent call last):",
                "RuntimeError: flux capacitor out of sync (code FIX-42)",
                "PS C:\\proj>",
            ]
        )
        record = make_handled(300, snapshot, "echo fixbubble_ai_ok", diag)
        new_text = "\n".join(
            [
                "Loading flux capacitor driver ...",
                "Traceback (most recent call last):",
                "RuntimeError: flux capacitor out of sync (code FIX-42)",
                "PS C:\\proj> echo fixbubble_ai_ok",
                "fixbubble_ai_ok",
                "PS C:\\proj>",
            ]
        )
        check = check_stale(record, new_text)
        self.assertTrue(check.is_stale)
        self.assertEqual(check.overlap, 3)
        self.assertIn("fixbubble_ai_ok", check.appended_text)
        self.assertNotIn("RuntimeError", check.appended_text)

    def test_matched_text_fallback(self):
        record = make_handled(400, "A\nB\nC", "cmd", _diag(error_line="", matched_text="No module named 'qrcode'"))
        record.error_line = ""
        self.assertTrue(error_in_lines(record, ["A", "B", "ModuleNotFoundError: No module named 'qrcode'"]))
        self.assertFalse(error_in_lines(record, ["A", "B", "C"]))


if __name__ == "__main__":
    unittest.main()
