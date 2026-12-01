"""Exercise the exact inline CodeQL verdict and pin the trusted workflow's shape."""

import json
import os
import re
import runpy
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "workflows/codeql.yml"
TEXT = SOURCE.read_text()
body = TEXT.split("          python3 -I - <<'PY'\n", 1)[1]
with tempfile.TemporaryDirectory() as tmp:
    script = Path(tmp) / "inline.py"
    script.write_text(textwrap.dedent(body.split("\n          PY\n", 1)[0]))
    driver = runpy.run_path(str(script))

KEY_RULE = "rust/hard-coded-cryptographic-value"
SIGNING = "crates/core/src/realtime_signing.rs"


def result(rule, path, line, text):
    return {
        "ruleId": rule,
        "message": {"text": text},
        "locations": [{"physicalLocation": {"artifactLocation": {"uri": path}, "region": {"startLine": line}}}],
    }


def sarif(*results, extra_rules=()):
    rules = [
        {"id": KEY_RULE, "properties": {"security-severity": "9.8"}, "defaultConfiguration": {"level": "warning"}},
        {"id": "rust/medium", "properties": {"security-severity": "6.9"}},
        {"id": "py/error-quality", "defaultConfiguration": {"level": "error"}},
        {"id": "py/warning-quality", "defaultConfiguration": {"level": "warning"}},
        *extra_rules,
    ]
    return {"runs": [{"tool": {"driver": {"name": "CodeQL", "rules": rules}}, "results": list(results)}]}


def dismissed(rule, path, text, by_type="User", state="dismissed"):
    return {
        "state": state,
        "rule": {"id": rule},
        "dismissed_by": {"login": "someone", "type": by_type},
        "most_recent_instance": {"location": {"path": path}, "message": {"text": text}},
    }


KEY = result(KEY_RULE, SIGNING, 54, "This hard-coded value is used as [a key](1).")
NONCE = result(KEY_RULE, SIGNING, 56, "This hard-coded value is used as [a nonce](1).")
DISMISSED = [
    dismissed(KEY_RULE, SIGNING, "This hard-coded value is used as a key."),
    dismissed(KEY_RULE, SIGNING, "This hard-coded value is used as a nonce."),
]


def blocked(doc, alerts):
    return driver["verdict"](driver["blocking_results"](doc), driver["allowances"](alerts))


class Verdict(unittest.TestCase):
    def test_dismissed_results_pass(self):
        self.assertEqual(blocked(sarif(KEY, NONCE), DISMISSED), [])

    def test_a_dismissal_excuses_only_one_result(self):
        self.assertEqual(len(blocked(sarif(KEY, KEY, NONCE), DISMISSED)), 1)

    def test_new_high_result_elsewhere_blocks(self):
        moved = result(KEY_RULE, "crates/core/src/other.rs", 3, "This hard-coded value is used as [a key](1).")
        self.assertEqual([k[0][1] for k in blocked(sarif(moved), DISMISSED)], ["crates/core/src/other.rs"])

    def test_bot_and_non_dismissed_alerts_do_not_excuse(self):
        alerts = [
            dismissed(KEY_RULE, SIGNING, "This hard-coded value is used as a key.", by_type="Bot"),
            dismissed(KEY_RULE, SIGNING, "This hard-coded value is used as a key.", state="open"),
        ]
        self.assertEqual(len(blocked(sarif(KEY), alerts)), 1)

    def test_thresholds(self):
        doc = sarif(
            result("rust/medium", "a.rs", 1, "medium"),
            result("py/warning-quality", "a.py", 1, "warning"),
            result("py/error-quality", "b.py", 2, "error"),
            {**result("py/warning-quality", "c.py", 3, "raised"), "level": "error"},
        )
        self.assertEqual(sorted(k[0][1] for k in blocked(doc, [])), ["b.py", "c.py"])

    def test_extension_rules_count(self):
        doc = sarif(result("ext/high", "x.ts", 1, "x"))
        doc["runs"][0]["tool"]["extensions"] = [{"rules": [{"id": "ext/high", "properties": {"security-severity": "7.0"}}]}]
        self.assertEqual(len(blocked(doc, [])), 1)

    def test_run_without_results_list_is_rejected(self):
        with self.assertRaises(driver["Rejected"]):
            driver["blocking_results"]({"runs": [{"tool": {"driver": {"rules": []}}}]})


class Main(unittest.TestCase):
    def run_main(self, files, alerts=(), fail_api=False):
        with tempfile.TemporaryDirectory() as tmp:
            for name, doc in files.items():
                (Path(tmp) / name).write_text(doc if isinstance(doc, str) else json.dumps(doc))
            stdout = "\n".join(json.dumps(a) for a in alerts)

            def fake_run(cmd, **kwargs):
                self.assertIn("state=dismissed", cmd[3])
                if fail_api:
                    raise subprocess.CalledProcessError(1, cmd)
                return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

            env = {"SARIF_DIR": tmp, "GITHUB_REPOSITORY": "example/fixture"}
            with patch.dict(os.environ, env), patch.object(driver["subprocess"], "run", fake_run), \
                    patch("builtins.print") as printed:
                try:
                    driver["main"]()
                except SystemExit as stop:
                    return stop.code, printed
                return None, printed

    def test_pass(self):
        code, _ = self.run_main({"rust.sarif": sarif(KEY, NONCE)}, DISMISSED)
        self.assertIsNone(code)

    def test_block_escapes_pr_controlled_paths(self):
        evil = result(KEY_RULE, "a\n::warning::x,y:z%.rs", 4, "k")
        code, printed = self.run_main({"rust.sarif": sarif(evil)})
        self.assertIn("1 new", code)
        line = printed.call_args_list[0].args[0]
        self.assertEqual(line.count("\n"), 0)
        self.assertIn("file=a%0A%3A%3Awarning%3A%3Ax%2Cy%3Az%25.rs,line=4::", line)

    def test_fail_closed(self):
        for files, fail_api in (({}, False), ({"rust.sarif": "{"}, False), ({"rust.sarif": {"runs": []}}, False),
                                ({"rust.sarif": sarif(KEY)}, True)):
            code, _ = self.run_main(files, fail_api=fail_api)
            self.assertIsInstance(code, str, files)
            self.assertTrue(code.startswith("CodeQL verdict failed"), code)

    def test_no_blocking_results_skip_the_api(self):
        code, _ = self.run_main({"rust.sarif": sarif(result("py/warning-quality", "a.py", 1, "w"))}, fail_api=True)
        self.assertIsNone(code)


class Shape(unittest.TestCase):
    def test_configuration_key_matches_two_bot_next(self):
        self.assertIn("\n  analyze:\n", TEXT)
        self.assertIn("language: [actions, javascript-typescript, python, rust]", TEXT)
        self.assertEqual(TEXT.count("category: /language:${{ matrix.language }}"), 2)
        self.assertEqual(SOURCE.name, "codeql.yml")

    def test_triggers_are_what_ruleset_dispatch_honours(self):
        self.assertIn("on:\n  pull_request:\n  merge_group:\n    types: [checks_requested]\n\n", TEXT)

    def test_source_repo_skips_and_others_scan(self):
        self.assertIn("if: github.repository_id != '1403503756'", TEXT)

    def test_verdict_owns_the_result(self):
        self.assertIn("upload: never", TEXT)
        upload = TEXT.split("- name: Upload results", 1)[1].split("- name:", 1)[0]
        self.assertIn("continue-on-error: true", upload)
        self.assertEqual(TEXT.count("continue-on-error"), 1)
        self.assertLess(TEXT.index("- name: Upload results"), TEXT.index("- name: Block new high-severity results"))

    def test_draft_hold_never_passes(self):
        hold = TEXT.split("- name: Hold draft pull requests", 1)[1].split("- name:", 1)[0]
        self.assertIn('/pulls/$PR" --jq .draft', hold)
        self.assertNotIn("github.event.pull_request.draft", TEXT)
        self.assertRegex(hold, r'if \[ "\$draft" = false \]; then\n +exit 0\n')
        self.assertTrue(hold.rstrip().endswith("exit 1"))

    def test_actions_are_pinned(self):
        uses = re.findall(r"uses: (\S+)", TEXT)
        self.assertEqual(len(uses), 4)
        for ref in uses:
            self.assertRegex(ref, r"@[0-9a-f]{40}$")


if __name__ == "__main__":
    unittest.main()
