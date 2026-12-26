import tempfile
import unittest
from pathlib import Path

from fixbubble.context import (
    adapt_diagnosis,
    extract_failed_command,
    parse_shell_context,
    rerun_diagnosis,
)
from fixbubble.privacy import redact_secrets
from fixbubble.rules import diagnose


class ShellContextTests(unittest.TestCase):
    def test_parse_powershell_venv_and_cwd(self):
        ctx = parse_shell_context("ModuleNotFoundError: No module named 'requests'\n(.venv) PS C:\\proj>")
        self.assertEqual(ctx.shell, "powershell")
        self.assertEqual(ctx.venv, ".venv")
        self.assertEqual(ctx.cwd, "C:\\proj")

    def test_parse_cmd_and_bash(self):
        cmd = parse_shell_context("C:\\proj> python app.py\nboom\nC:\\proj>")
        self.assertEqual(cmd.shell, "cmd")
        self.assertEqual(cmd.cwd, "C:\\proj")
        bash = parse_shell_context("user@host:~/proj$ python app.py\nboom\nuser@host:~/proj$")
        self.assertEqual(bash.shell, "bash")

    def test_adapt_uses_local_venv_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            scripts = Path(tmp) / ".venv" / "Scripts"
            scripts.mkdir(parents=True)
            python = scripts / "python.exe"
            python.write_bytes(b"")
            text = f"ModuleNotFoundError: No module named 'requests'\nPS {tmp}>"
            diag = adapt_diagnosis(diagnose("ModuleNotFoundError: No module named 'requests'"), text)
            self.assertIsNotNone(diag.command)
            self.assertIn(str(python), diag.command or "")
            self.assertNotEqual(diag.command, "python -m pip install requests")

    def test_active_venv_keeps_python_command(self):
        text = "ModuleNotFoundError: No module named 'requests'\n(.venv) PS C:\\proj>"
        diag = adapt_diagnosis(diagnose("ModuleNotFoundError: No module named 'requests'"), text)
        self.assertEqual(diag.command, "python -m pip install requests")

    def test_extract_and_rerun(self):
        text = "PS C:\\proj> python app.py\nModuleNotFoundError: No module named 'requests'\nPS C:\\proj>"
        self.assertEqual(extract_failed_command(text), "python app.py")
        rerun = rerun_diagnosis("python app.py", "python -m pip install requests")
        self.assertIsNotNone(rerun)
        self.assertEqual(rerun.command, "python app.py")
        self.assertEqual(rerun.risk, "confirm")
        self.assertIsNone(rerun_diagnosis("rm -rf /", "echo ok"))


class PrivacyTests(unittest.TestCase):
    def test_redact_common_secrets(self):
        raw = "Authorization: Bearer abcdefghijk token=super-secret sk-abcdefghijk"
        cleaned = redact_secrets(raw)
        self.assertNotIn("abcdefghijk", cleaned)
        self.assertNotIn("super-secret", cleaned)
        self.assertIn("***", cleaned)


if __name__ == "__main__":
    unittest.main()
