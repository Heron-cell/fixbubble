import json
import os
import tempfile
import unittest
from pathlib import Path

from fixbubble.injector import EXIT_PROBE_MARKER, parse_exit_probe, prompted_by_powershell, wrap_with_exit_probe
from fixbubble.models import Diagnosis
from fixbubble.rules import is_prompt_line, looks_like_fresh_error
from fixbubble.stale import (
    HandledStore,
    check_stale,
    classify_outcome,
    diagnosis_from_record,
    error_in_hashes,
    find_overlap,
    handled_store_path,
    hash_line,
    is_echo_line,
    make_handled,
    snapshot_hashes,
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

    def test_snapshot_hashes_match_hash_line(self):
        self.assertEqual(snapshot_hashes("A\nB\n"), [hash_line("A"), hash_line("B")])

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
        self.assertEqual(len(self.record.line_hashes), 7)
        self.assertEqual(self.record.rule_id, "py_module_missing")
        self.assertEqual(self.record.error_hash, hash_line("ModuleNotFoundError: No module named 'qrcode'"))
        self.assertEqual(self.record.command, "python -m pip install qrcode")
        self.assertTrue(self.record.completed)
        self.assertFalse(self.record.had_error)

    def test_make_handled_flags(self):
        record = make_handled(
            100, "\n".join(OLD_LINES), "cmd", _diag(), window_title="PowerShell", completed=False, had_error=True
        )
        self.assertEqual(record.window_title, "PowerShell")
        self.assertFalse(record.completed)
        self.assertTrue(record.had_error)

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
        new_hashes = snapshot_hashes(new_text)
        self.assertTrue(error_in_hashes(self.record, new_hashes[:6]))
        self.assertFalse(error_in_hashes(self.record, new_hashes[6:]))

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

    def test_error_hash_fallback_to_last_meaningful_line(self):
        # diag 没给 error_line 时退回快照最后一条有意义行（"C"）作为特征行
        record = make_handled(400, "A\nB\nC", "cmd", _diag(error_line="", matched_text=""))
        self.assertEqual(record.error_hash, hash_line("C"))
        self.assertTrue(error_in_hashes(record, [hash_line("A"), hash_line("C")]))
        self.assertFalse(error_in_hashes(record, [hash_line("A"), hash_line("B")]))

    def test_error_hash_ignores_surrounding_whitespace(self):
        record = make_handled(400, "A\n  ModuleNotFoundError: x  \nPS C:\\>", "cmd", _diag(error_line="ModuleNotFoundError: x"))
        self.assertTrue(error_in_hashes(record, snapshot_hashes("A\nModuleNotFoundError: x\nPS C:\\>")))

    def test_completed_and_had_error_persisted(self):
        record = make_handled(100, "\n".join(OLD_LINES), "cmd", _diag(), completed=False, had_error=True)
        self.assertFalse(record.to_dict()["completed"])
        self.assertTrue(record.to_dict()["had_error"])
        restored = type(record).from_dict(record.to_dict())
        self.assertIsNotNone(restored)
        self.assertFalse(restored.completed)
        self.assertTrue(restored.had_error)

    def test_outcome_and_exit_code_persisted(self):
        record = make_handled(100, "\n".join(OLD_LINES), "cmd", _diag(), exit_code=3, outcome="failed")
        restored = type(record).from_dict(record.to_dict())
        self.assertIsNotNone(restored)
        self.assertEqual(restored.exit_code, 3)
        self.assertEqual(restored.outcome, "failed")
        # 缺省 outcome 时按旧字段推导
        legacy = record.to_dict()
        legacy.pop("outcome")
        derived = type(record).from_dict(legacy)
        self.assertEqual(derived.outcome, "failed")


class OutcomeAndProbeTests(unittest.TestCase):
    def test_classify_outcome(self):
        self.assertEqual(classify_outcome("cmd", "", False, False, None), "timeout")
        self.assertEqual(classify_outcome("cmd", "", True, False, 0), "success")
        self.assertEqual(classify_outcome("cmd", "", True, False, 3), "failed")
        self.assertEqual(classify_outcome("cmd", "ERROR: boom", True, True, None), "failed")
        self.assertEqual(classify_outcome("cmd", "ERROR: boom", True, True, 0), "failed")
        self.assertEqual(
            classify_outcome("python -m pip install x", "Successfully installed x-1.0", True, False, None), "success"
        )
        self.assertEqual(classify_outcome("cmd", "normal output", True, False, None), "completed")

    def test_wrap_with_exit_probe_only_for_powershell(self):
        ps_baseline = "PS C:\\proj> python pipeline.py\nTraceback (most recent call last):\nError: x\nPS C:\\proj>"
        wrapped, did = wrap_with_exit_probe("python -m pip install wq", ps_baseline)
        self.assertTrue(did)
        self.assertTrue(wrapped.startswith("python -m pip install wq; "))
        self.assertIn(EXIT_PROBE_MARKER, wrapped)
        self.assertTrue(prompted_by_powershell(ps_baseline))
        venv_baseline = "(.venv) PS C:\\proj> python pipeline.py\nError: x\n(.venv) PS C:\\proj>"
        self.assertTrue(prompted_by_powershell(venv_baseline))
        cmd_baseline = "C:\\proj> python pipeline.py\nError: x\nC:\\proj>"
        self.assertFalse(prompted_by_powershell(cmd_baseline))
        wrapped_cmd, did2 = wrap_with_exit_probe("python -m pip install wq", cmd_baseline)
        self.assertTrue(did2)
        self.assertIn(EXIT_PROBE_MARKER, wrapped_cmd)
        bash_baseline = "user@host:~/proj$ python pipeline.py\nError: x\nuser@host:~/proj$"
        wrapped_bash, did3 = wrap_with_exit_probe("python -m pip install wq", bash_baseline)
        self.assertTrue(did3)
        self.assertIn("__FIXBUBBLE_RC__=$?/$?", wrapped_bash)

    def test_parse_exit_probe(self):
        self.assertEqual(parse_exit_probe("no probe here"), (None, None))
        self.assertEqual(parse_exit_probe("output\n__FIXBUBBLE_RC__=0/0\nPS C:\\>"), (True, 0))
        self.assertEqual(parse_exit_probe("ERROR: no matching\n__FIXBUBBLE_RC__=1/1\nPS C:\\>"), (False, 1))
        self.assertEqual(parse_exit_probe("__FIXBUBBLE_RC__=1/3\nPS C:\\>"), (False, 3))
        self.assertEqual(parse_exit_probe("__FIXBUBBLE_RC__=1/\nPS C:\\>"), (False, 1))
        # 多条探针时取最后一条
        self.assertEqual(parse_exit_probe("__FIXBUBBLE_RC__=1/2\n__FIXBUBBLE_RC__=0/0\n"), (True, 0))

    def test_wrapped_echo_and_probe_are_stripped(self):
        cmd = "python -c \"raise ValueError('x')\""
        wrapped, _ = wrap_with_exit_probe(cmd, "PS C:\\proj>")
        appended = "\n".join(
            [
                f"PS C:\\proj> {wrapped}",
                "ValueError: x",
                "__FIXBUBBLE_RC__=1/1",
                "PS C:\\proj>",
            ]
        )
        self.assertTrue(is_echo_line(f"PS C:\\proj> {wrapped}", cmd))
        cleaned = strip_noise_lines(appended, cmd)
        self.assertEqual(cleaned, "ValueError: x")
        self.assertNotIn(EXIT_PROBE_MARKER, cleaned)


class FreshErrorDetectionTests(unittest.TestCase):
    def test_real_error_signals_detected(self):
        cases = [
            "Traceback (most recent call last):\n  File \"x.py\"\nValueError: bad",
            "ERROR: Could not find a version that satisfies the requirement nope",
            "error: invalid syntax",
            "ModuleNotFoundError: No module named 'tabulate'",
            "Error: something went wrong",
            "'ls' is not recognized as an internal or external command",
            "bash: foo: command not found",
            "npm ERR! code ENOENT",
            "FAILED tests/test_x.py::test_y",
            "E   AssertionError: boom",
            "thread 'main' panicked at 'index out of bounds'",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertTrue(looks_like_fresh_error(text))

    def test_plain_text_with_error_word_not_flagged(self):
        cases = [
            "This script handles error gracefully",
            "0 errors, 0 failed tests",
            "all checks passed without any error",
            "downloading error_handler.py ...",
            "INFO: user error rate is normal",
            "",
            "   \n  ",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.assertFalse(looks_like_fresh_error(text))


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
        self.assertTrue(looks_like_fresh_error(cleaned))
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

    def _rec(self, hwnd=100, command="cmd-a", line="ModuleNotFoundError: No module named 'a'", ts=1.0, risk="safe", source="rule", title=""):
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
        return make_handled(hwnd, f"Trace\n{line}\nPS C:\\>", command, diag, ts=ts, window_title=title)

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

    def test_default_limits_raised(self):
        store = HandledStore(self.path)
        self.assertGreaterEqual(store.per_hwnd, 10)
        self.assertGreaterEqual(store.max_windows, 32)
        for i in range(15):
            store.add(self._rec(command=f"cmd-{i}", line=f"ModuleNotFoundError: No module named 'm{i}'", ts=float(i)))
        self.assertEqual(len(store.for_hwnd(100)), store.per_hwnd)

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
        rec = self._rec(ts=123.5, risk="confirm", title="Windows PowerShell")
        store.add(rec)
        self.assertTrue(store.save())
        self.assertTrue(self.path.exists())
        other = HandledStore(self.path)
        self.assertEqual(other.load(), 1)
        got = other.for_hwnd(100)[0]
        self.assertEqual(got.command, rec.command)
        self.assertEqual(got.line_hashes, rec.line_hashes)
        self.assertEqual(got.error_hash, rec.error_hash)
        self.assertEqual(got.window_title, "Windows PowerShell")
        self.assertEqual(got.risk, "confirm")
        self.assertEqual(got.title, rec.title)
        self.assertEqual(got.summary, rec.summary)
        self.assertEqual(got.ts, 123.5)
        new_text = "Trace\nModuleNotFoundError: No module named 'a'\nPS C:\\>\npython -m pip install a\nPS C:\\>"
        self.assertTrue(check_stale(got, new_text).is_stale)

    def test_saved_json_is_dpapi_encrypted_without_plaintext(self):
        store = HandledStore(self.path)
        store.add(self._rec(command="python -m pip install a", line="ModuleNotFoundError: No module named 'secret_project'"))
        self.assertTrue(store.save())
        raw = self.path.read_text(encoding="utf-8")
        envelope = json.loads(raw)
        self.assertEqual(envelope.get("version"), 3)
        self.assertEqual(envelope.get("protected"), "dpapi")
        self.assertIn("blob", envelope)
        for secret in ("secret_project", "ModuleNotFoundError", "PS C:", "python -m pip install a", "缺少模块", "cmd-a"):
            self.assertNotIn(secret, raw)
        self.assertNotIn(hash_line("ModuleNotFoundError: No module named 'secret_project'"), raw)
        # 同一用户仍能正确读回
        other = HandledStore(self.path)
        self.assertEqual(other.load(), 1)
        got = other.for_hwnd(100)[0]
        self.assertEqual(got.command, "python -m pip install a")
        self.assertEqual(got.title, "缺少模块 a")

    def test_tampered_or_wrong_blob_returns_zero(self):
        store = HandledStore(self.path)
        store.add(self._rec())
        self.assertTrue(store.save())
        envelope = json.loads(self.path.read_text(encoding="utf-8"))
        blob = envelope["blob"]
        envelope["blob"] = blob[:-8] + ("A" * 8 if not blob.endswith("AAAAAAAA") else "B" * 8)
        self.path.write_text(json.dumps(envelope), encoding="utf-8")
        self.assertEqual(HandledStore(self.path).load(), 0)

    def test_load_skips_invalid_records(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 3,
            "protected": "none",
            "payload": {
                "records": [
                    {"hwnd": 0, "line_hashes": ["x"], "command": "c"},
                    {"hwnd": 10, "line_hashes": [], "command": "c"},
                    {"hwnd": "bad", "line_hashes": ["x"], "command": "c"},
                    {"hwnd": 10, "line_hashes": ["x"], "command": ""},
                    "garbage",
                    {"hwnd": 11, "line_hashes": ["h1", "h2"], "command": "echo ok", "error_hash": "h2", "ts": 5},
                ]
            },
        }
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        store = HandledStore(self.path)
        self.assertEqual(store.load(), 1)
        self.assertEqual(store.for_hwnd(11)[0].command, "echo ok")
        self.assertTrue(store.for_hwnd(11)[0].completed)

    def test_old_versions_return_zero(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for text in (
            '{"version": 1, "records": [{"hwnd": 1, "lines": ["x"], "command": "c"}]}',
            '{"version": 2, "records": [{"hwnd": 1, "line_hashes": ["x"], "command": "c"}]}',
            '{"version": 3, "protected": "dpapi", "blob": "not-base64!!!"}',
            '{"version": 3, "protected": "none", "payload": {"records": "bad"}}',
        ):
            self.path.write_text(text, encoding="utf-8")
            self.assertEqual(HandledStore(self.path).load(), 0)

    def test_find_content_match_across_windows_and_titles(self):
        store = HandledStore(self.path)
        rec = self._rec(hwnd=100, ts=1.0, title="旧标题")
        store.add(rec)
        new_text = "Trace\nModuleNotFoundError: No module named 'a'\nPS C:\\>\npython -m pip install a\nPS C:\\>"
        found = store.find_content_match(new_text)
        self.assertIsNotNone(found)
        self.assertEqual(found[0].hwnd, 100)
        self.assertTrue(found[1].is_stale)
        # 重叠不足（只保留了 3 行以上但新屏幕很短/不匹配）时不应命中
        self.assertIsNone(store.find_content_match("PS C:\\>\nother output\nPS C:\\>"))

    def test_for_window_title_and_rebind(self):
        store = HandledStore(self.path)
        rec = self._rec(hwnd=100, ts=1.0, title="Windows PowerShell")
        store.add(rec)
        store.add(self._rec(hwnd=200, ts=2.0, title="Other"))
        self.assertEqual([r.hwnd for r in store.for_window_title("Windows PowerShell")], [100])
        self.assertEqual(store.for_window_title(""), [])
        rebound = store.rebind(rec, 555)
        self.assertEqual(rebound.hwnd, 555)
        self.assertEqual(store.for_hwnd(100), [])
        self.assertEqual([r.command for r in store.for_hwnd(555)], ["cmd-a"])
        self.assertEqual([r.hwnd for r in store.for_window_title("Windows PowerShell")], [555])
        self.assertEqual(len(store), 2)

    def test_rebind_does_not_create_duplicates(self):
        store = HandledStore(self.path)
        rec = self._rec(hwnd=100, ts=1.0, title="Windows PowerShell")
        same = self._rec(hwnd=555, ts=1.0, title="Windows PowerShell")
        store.add(rec)
        store.add(same)
        store.rebind(rec, 555)
        self.assertEqual(len(store.for_hwnd(555)), 1)
        self.assertEqual(len(store), 1)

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
