import unittest

from fixbubble.rules import diagnose, is_prompt_line, last_meaningful_line, looks_like_error
from fixbubble.samples import run_samples, selftest_summary


class SampleTests(unittest.TestCase):
    def test_all_samples_match(self):
        results = run_samples()
        failed = [f"{r.name}: {r.detail}" for r in results if not r.passed]
        self.assertEqual(failed, [], "\n" + "\n".join(failed))

    def test_latency_is_millisecond_level(self):
        summary = selftest_summary()
        self.assertLess(summary["p50_ms"], 5.0)
        self.assertLess(summary["avg_ms"], 10.0)


class RuleEdgeCases(unittest.TestCase):
    def test_ansi_and_trailing_spaces(self):
        raw = "\x1b[31mModuleNotFoundError: No module named 'requests'\x1b[0m      \r\n"
        diag = diagnose(raw)
        self.assertEqual(diag.rule_id, "py_module_missing")
        self.assertEqual(diag.command, "python -m pip install requests")

    def test_keeps_last_lines_only(self):
        old = "ModuleNotFoundError: No module named 'requests'\n" + "\n".join(f"line {i}" for i in range(60))
        diag = diagnose(old, max_lines=20)
        self.assertFalse(diag.matched)

    def test_injection_module_name_is_rejected(self):
        diag = diagnose("ModuleNotFoundError: No module named 'foo; calc'")
        self.assertFalse(diag.matched)
        self.assertIsNone(diag.command)

    def test_dotted_package_install(self):
        diag = diagnose("ModuleNotFoundError: No module named 'PIL.Image'")
        self.assertEqual(diag.rule_id, "py_module_missing")
        self.assertEqual(diag.command, "python -m pip install pillow")

    def test_unknown_error(self):
        diag = diagnose("Something totally unexpected happened: xyz")
        self.assertFalse(diag.matched)
        self.assertGreaterEqual(diag.latency_ms, 0)

    def test_empty_text(self):
        self.assertFalse(diagnose("").matched)

    def test_port_variants(self):
        cases = {
            "Error: listen EADDRINUSE: address already in use 127.0.0.1:5173": "5173",
            "OSError: [Errno 98] Address already in use\n * Running on http://127.0.0.1:5000": "5000",
            "Port 3000 is already in use": "3000",
            "Error: listen EADDRINUSE: address already in use :::8081": "8081",
        }
        for text, port in cases.items():
            diag = diagnose(text)
            self.assertEqual(diag.rule_id, "port_in_use", text)
            self.assertIn(port, diag.command or "", text)

    def test_cannot_import_local_module_no_pip(self):
        diag = diagnose("ImportError: cannot import name 'foo' from 'utils'")
        self.assertEqual(diag.rule_id, "py_import_name")
        self.assertIsNone(diag.command)

    def test_last_meaningful_line_skips_prompt(self):
        text = "ModuleNotFoundError: No module named 'x'\nPS C:\\Users\\me>"
        self.assertEqual(last_meaningful_line(text), "ModuleNotFoundError: No module named 'x'")

    def test_looks_like_error(self):
        self.assertTrue(looks_like_error("Traceback (most recent call last):"))
        self.assertTrue(looks_like_error("bash: git: command not found"))
        self.assertFalse(looks_like_error("hello world this is normal output"))

    def test_venv_and_conda_prompts_are_recognized(self):
        for prompt in ("(.venv) PS C:\\proj>", "(base) PS C:\\Users\\Lenovo>", "PS C:\\proj>", "PS>"):
            self.assertTrue(is_prompt_line(prompt), prompt)
        text = "ModuleNotFoundError: No module named 'x'\n(.venv) PS C:\\proj>"
        self.assertEqual(last_meaningful_line(text), "ModuleNotFoundError: No module named 'x'")

    def test_stdlib_module_is_not_pip_installed(self):
        for module in ("email", "_ctypes", "json"):
            diag = diagnose(f"ModuleNotFoundError: No module named '{module}'")
            self.assertEqual(diag.rule_id, "py_module_missing", module)
            self.assertIsNone(diag.command, module)

    def test_pkg_resources_maps_to_setuptools(self):
        diag = diagnose("ModuleNotFoundError: No module named 'pkg_resources'")
        self.assertEqual(diag.command, "python -m pip install setuptools")

    def test_npm_enoent_without_package_json_does_not_init(self):
        diag = diagnose("npm ERR! code ENOENT\nnpm ERR! syscall open\nnpm ERR! path C:\\tmp\\foo.txt")
        self.assertNotEqual(diag.command, "npm init -y")

    def test_unrelated_connect_error_is_not_docker(self):
        diag = diagnose("error during connect: Get https://example.com: dial tcp")
        self.assertNotEqual(diag.rule_id, "docker_daemon_down")

    def test_git_init_requires_confirm(self):
        diag = diagnose("fatal: not a git repository (or any of the parent directories): .git")
        self.assertEqual(diag.command, "git init")
        self.assertEqual(diag.risk, "confirm")


if __name__ == "__main__":
    unittest.main()
