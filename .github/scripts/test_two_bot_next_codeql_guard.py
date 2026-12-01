"""Exercise the exact inline CodeQL guard against disposable Git repositories."""

import os
import re
import runpy
import subprocess
import tempfile
import textwrap
import unittest
import unittest.mock
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "workflows/two-bot-next-codeql-guard.yml"
TEXT = SOURCE.read_text()
body = TEXT.split("<<'PY'\n", 1)[1].split("\n          PY\n", 1)[0]
with tempfile.TemporaryDirectory() as tmp:
    script = Path(tmp) / "inline.py"
    script.write_text(textwrap.dedent(body))
    guard = runpy.run_path(str(script))

SCANNER = "name: CodeQL\non: push\n"
CLEAN = "on: push\npermissions: {}\njobs:\n  a:\n    # needs no security-events write\n    runs-on: x\n"


class Guard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.email", "t@example.com")
        self.git("config", "user.name", "t")
        self.allowed = self.blob(SCANNER)
        self.write(".github/workflows/check.yml", CLEAN)

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args, data=None):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True,
                              input=data).stdout.decode().strip()

    def blob(self, text):
        return self.git("hash-object", "--stdin", data=text.encode())

    def write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def problems(self):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", "c")
        cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with unittest.mock.patch.dict(guard["main"].__globals__, {"ALLOWED": {self.allowed}}):
                return guard["check"]("HEAD")
        finally:
            os.chdir(cwd)

    def test_reviewed_scanner_or_none_passes(self):
        self.assertEqual(self.problems(), [])
        self.write(".github/workflows/codeql.yml", SCANNER)
        self.assertEqual(self.problems(), [])

    def test_edited_scanner_fails(self):
        self.write(".github/workflows/codeql.yml", SCANNER + "# narrowed\n")
        self.assertRegex(" ".join(self.problems()), r"codeql\.yml: blob [0-9a-f]{40} is not a reviewed scanner")

    def test_upload_or_dismiss_rights_elsewhere_fail(self):
        cases = {
            "block": "jobs:\n  a:\n    permissions:\n      security-events: write\n",
            "flow": "permissions: {security-events: write}\n",
            "quoted": 'permissions: {"Security-Events": write}\n',
            "escaped": 'permissions: {"security\\x2Devents": write}\n',
            "all": "permissions: write-all\n",
            "action": "jobs:\n  a:\n    steps:\n      - uses: github/codeql-action/upload-sarif@v4\n",
            "api": "jobs:\n  a:\n    steps:\n      - run: gh api repos/o/r/code-scanning/alerts/1 -X PATCH\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.write(".github/workflows/other.yaml", text)
                self.assertIn("may upload or dismiss", " ".join(self.problems()))

    def test_a_second_codeql_file_is_scanned(self):
        self.write(".github/workflows/codeql.yaml", "permissions: {security-events: write}\n")
        self.assertIn("codeql.yaml: may upload", " ".join(self.problems()))

    def test_codeql_config_symlinks_and_bad_yaml_fail(self):
        self.write(".github/codeql/codeql-config.yml", "paths-ignore: ['**']\n")
        (self.repo / ".github/workflows/link.yml").symlink_to("check.yml")
        self.write(".github/workflows/bad.yml", "on: [push\n")
        joined = " ".join(self.problems())
        self.assertIn(".github/codeql/codeql-config.yml: CodeQL configuration is not allowed", joined)
        self.assertIn("link.yml: workflow must be a regular file", joined)
        self.assertIn("bad.yml: not readable YAML", joined)

    def test_nested_files_and_other_dirs_are_ignored(self):
        self.write(".github/workflows/sub/x.yml", "permissions: write-all\n")
        self.write(".github/actions/a/action.yml", "runs: {using: composite, steps: []}\n")
        self.assertEqual(self.problems(), [])

    def test_main_reports_and_fails(self):
        self.write(".github/workflows/codeql.yml", "changed\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "c")
        cwd = os.getcwd()
        os.chdir(self.repo)
        try:
            with self.assertRaises(SystemExit) as stop, unittest.mock.patch("builtins.print") as printed:
                guard["main"]()
        finally:
            os.chdir(cwd)
        self.assertIn("rejected 1 path", str(stop.exception.code))
        self.assertTrue(printed.call_args_list[0].args[0].startswith("::error::"))


class Shape(unittest.TestCase):
    def test_triggers_permissions_and_pins(self):
        self.assertIn("on:\n  pull_request:\n  merge_group:\n    types: [checks_requested]\n\n", TEXT)
        self.assertIn("if: github.repository_id != '1403503756'", TEXT)
        self.assertEqual(re.findall(r"(?m)^ {6}[a-z-]+: (?:read|write)", TEXT), ["      contents: read"])
        self.assertNotIn("codeql-action", TEXT.split("<<'PY'", 1)[0].replace("CodeQL action", ""))
        for ref in re.findall(r"uses: (\S+)", TEXT):
            self.assertRegex(ref, r"@[0-9a-f]{40}$")
        self.assertIn("--require-hashes", TEXT)

    def test_allowed_blobs_are_full_object_ids(self):
        allowed = guard["ALLOWED"]
        self.assertTrue(allowed)
        for oid in allowed:
            self.assertRegex(oid, r"^[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
