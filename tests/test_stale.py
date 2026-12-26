import os
import tempfile
import unittest
from pathlib import Path

from fixbubble.models import Diagnosis
from fixbubble.rules import is_prompt_line
from fixbubble.stale import (
    HandledStore,
    check_stale,
    diagnosis_from_record,
    error_in_lines,
    find_overlap,
    handled_store_path,
    is_echo_line,
    make_handled,
    snapshot_lines,
    strip_noise_lines,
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


class NoiseLineTests(unittest.TestCase):
    def test_is_prompt_line(self):
        self.assertTrue(is_prompt_line("PS C:\\Users\\Lenovo\\proj>"))
        self.assertTrue(is_prompt_line("C:\\Users\\Lenovo\\proj>"))
        self.assertTrue(is_prompt_line("user@host:~$"))
        self.assertFalse(is_prompt_line("PS C:\\proj> python -m pip install qrcode"))
        self.assertFalse(is_prompt_line("ModuleNotFoundError: No module named 'qrcode'"))

    def test_echo_line_matching(self):
        cmd = "python -m pip install qrcode"
        self.assertTrue(is_echo_line("PS C:\\proj> python -m pip install qrcode", cmd))
        self.assertTrue(is_echo_line(cmd, cmd))
        self.assertFalse(is_echo_line("PS C:\\proj> echo other", cmd))
        self.assertFalse(is_echo_line("Successfully installed qrcode-8.3.1", cmd))
        self.assertFalse(is_echo_line("anything", ""))

    def test_strip_noise_lines(self):
        appended = "\n".join(
            [
                "PS C:\\error_project> python -m pip install qrcode",
                "Collecting qrcode",
                "Successfully installed qrcode-8.3.1",
                "PS C:\\error_project>",
            ]
        )
        cleaned = strip_noise_lines(appended, "python -m pip install qrcode")
        self.assertEqual(cleaned, "Collecting qrcode\nSuccessfully installed qrcode-8.3.1")
        self.assertNotIn("error_project", cleaned)

    def test_strip_noise_keeps_real_error(self):
        appended = "\n".join(
            [
                "PS C:\\proj> python -m pip install nope-nope",
                "ERROR: Could not find a version that satisfies the requirement nope-nope",
                "PS C:\\proj>",
            ]
        )
        cleaned = strip_noise_lines(appended, "python -m pip install nope-nope")
        self.assertEqual(cleaned, "ERROR: Could not find a version that satisfies the requirement nope-nope")
        from fixbubble.rules import looks_like_error

        self.assertTrue(looks_like_error(cleaned))
        # 噪声里带 error 字样但清理后没有真正输出时，不应被当成新报错
        noisy_only = "PS C:\\error_logs> python -m pip install qrcode\nPS C:\\error_logs>"
        self.assertEqual(strip_noise_lines(noisy_only, "python -m pip install qrcode"), "")


class RetryDiagnosisTests(unittest.TestCase):
    def test_safe_rule_record_restored_as_safe(self):
        record = make_handled(100, "\n".join(OLD_LINES), "python -m pip install qrcode", _diag())
        diag = diagnosis_from_record(record)
        self.assertTrue(diag.matched)
        self.assertEqual(diag.command, "python -m pip install qrcode")
        self.assertEqual(diag.risk, "safe")
        self.assertEqual(diag.source, "rule")
        self.assertEqual(diag.rule_id, "py_module_missing")
        self.assertEqual(diag.title, "缺少 Python 模块 qrcode")
        self.assertEqual(diag.summary, _diag().summary)

    def test_confirm_risk_is_preserved(self):
        record = make_handled(100, "\n".join(OLD_LINES), "python -m pip install qrcode --force-reinstall", _diag())
        record.risk = "confirm"
        self.assertEqual(diagnosis_from_record(record).risk, "confirm")

    def test_ai_record_never_restored_as_safe(self):
        diag = Diagnosis(matched=True, source="ai", title="AI 建议", summary="s", command="echo fixbubble_ai_ok", risk="safe", error_line="RuntimeError: x")
        record = make_handled(100, "A\nB\nRuntimeError: x\nPS C:\\>", "echo fixbubble_ai_ok", diag)
        restored = diagnosis_from_record(record)
        self.assertEqual(restored.source, "ai")
        self.assertEqual(restored.risk, "confirm")

    def test_dangerous_command_still_blocked_or_confirm(self):
        diag = _diag()
        record = make_handled(100, "A\nB\nPS C:\\>", "Remove-Item -Recurse -Force C:\\", diag)
        record.risk = "safe"
        self.assertIn(diagnosis_from_record(record).risk, ("confirm", "blocked"))


class HandledStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sub" / "handled.json"

    def tearDown(self):
        self.tmp.cleanup()

    def _rec(self, hwnd=100, command="cmd-a", line="ModuleNotFoundError: No module named 'a'", ts=1.0, risk="safe", source="rule"):
        diag = Diagnosis(
            matched=True,
            source=source,
            rule_id="py_module_missing",
            title="缺少模块 a",
            summary="summary",
            command=command,
            risk=risk,
            confidence=0.9,
            error_line=line,
            matched_text=line,
        )
        return make_handled(hwnd, f"Trace\n{line}\nPS C:\\>", command, diag, ts=ts)

    def test_add_order_and_dedup(self):
        store = HandledStore(self.path)
        a = self._rec(ts=1.0)
        b = self._rec(command="cmd-b", line="ModuleNotFoundError: No module named 'b'", ts=2.0)
        store.add(a)
        store.add(a)  # 相同命令+相同快照不重复
        store.add(b)
        recs = store.for_hwnd(100)
        self.assertEqual(len(recs), 2)
        self.assertEqual(recs[0].command, "cmd-b")
        self.assertEqual(recs[1].command, "cmd-a")
        self.assertEqual(len(store), 2)

    def test_per_hwnd_limit_keeps_newest(self):
        store = HandledStore(self.path, per_hwnd=3)
        for i in range(5):
            store.add(self._rec(command=f"cmd-{i}", line=f"ModuleNotFoundError: No module named 'm{i}'", ts=float(i)))
        recs = store.for_hwnd(100)
        self.assertEqual([r.command for r in recs], ["cmd-4", "cmd-3", "cmd-2"])

    def test_max_windows_drops_oldest_window(self):
        store = HandledStore(self.path, max_windows=2)
        store.add(self._rec(hwnd=1, ts=1.0))
        store.add(self._rec(hwnd=2, ts=2.0))
        store.add(self._rec(hwnd=3, ts=3.0))
        self.assertEqual(store.for_hwnd(1), [])
        self.assertEqual(len(store.for_hwnd(2)), 1)
        self.assertEqual(len(store.for_hwnd(3)), 1)

    def test_save_and_load_roundtrip(self):
        store = HandledStore(self.path)
        rec = self._rec(ts=123.5, risk="confirm")
        store.add(rec)
        self.assertTrue(store.save())
        self.assertTrue(self.path.exists())
        other = HandledStore(self.path)
        self.assertEqual(other.load(), 1)
        got = other.for_hwnd(100)[0]
        self.assertEqual(got.command, rec.command)
        self.assertEqual(got.lines, rec.lines)
        self.assertEqual(got.risk, "confirm")
        self.assertEqual(got.title, rec.title)
        self.assertEqual(got.summary, rec.summary)
        self.assertEqual(got.ts, 123.5)
        new_text = "Trace\nModuleNotFoundError: No module named 'a'\nPS C:\\>\npython -m pip install a\nPS C:\\>"
        self.assertTrue(check_stale(got, new_text).is_stale)

    def test_load_missing_or_corrupt_returns_zero(self):
        store = HandledStore(self.path)
        self.assertEqual(store.load(), 0)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("{not json", encoding="utf-8")
        self.assertEqual(store.load(), 0)
        self.path.write_text('{"version": 999, "records": []}', encoding="utf-8")
        self.assertEqual(store.load(), 0)

    def test_load_skips_invalid_records(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        import json

        payload = {
            "version": 1,
            "records": [
                {"hwnd": 0, "lines": ["x"], "command": "c"},
                {"hwnd": 10, "lines": [], "command": "c"},
                {"hwnd": "bad", "lines": ["x"], "command": "c"},
                "garbage",
                {"hwnd": 11, "lines": ["Trace", "Err"], "command": "echo ok", "error_line": "Err", "ts": 5},
            ],
        }
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        store = HandledStore(self.path)
        self.assertEqual(store.load(), 1)
        self.assertEqual(store.for_hwnd(11)[0].command, "echo ok")

    def test_remove(self):
        store = HandledStore(self.path)
        a = self._rec(ts=1.0)
        b = self._rec(command="cmd-b", line="ModuleNotFoundError: No module named 'b'", ts=2.0)
        store.add(a)
        store.add(b)
        store.remove(a)
        self.assertEqual([r.command for r in store.for_hwnd(100)], ["cmd-b"])
        store.remove(b)
        self.assertEqual(store.for_hwnd(100), [])
        self.assertEqual(len(store), 0)

    def test_handled_store_path_env_override(self):
        old = os.environ.get("FIXBUBBLE_HANDLED_FILE")
        try:
            os.environ["FIXBUBBLE_HANDLED_FILE"] = str(self.path)
            self.assertEqual(handled_store_path(), self.path)
        finally:
            if old is None:
                os.environ.pop("FIXBUBBLE_HANDLED_FILE", None)
            else:
                os.environ["FIXBUBBLE_HANDLED_FILE"] = old


if __name__ == "__main__":
    unittest.main()
