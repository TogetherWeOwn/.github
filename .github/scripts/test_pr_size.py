"""Tests for the advisory PR-size labeller.

Run with: python3 -m unittest discover -s .github/scripts -p 'test_pr_size.py'
Also wired into the `pr-size selftest` job in .github/workflows/ci.yml.
"""

import contextlib
import http.client
import io
import json
import os
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta
from typing import ClassVar
from unittest import mock

import pr_size


class Exclusions(unittest.TestCase):
    def test_lockfiles_are_excluded_at_any_depth(self):
        for path in [
            "package-lock.json",
            "web/package-lock.json",
            "Cargo.lock",
            "crates/app/Cargo.lock",
            "pnpm-lock.yaml",
            "go.sum",
            "vendor.lock",
        ]:
            self.assertTrue(pr_size.is_excluded(path), path)

    def test_generated_and_fixtures_are_excluded(self):
        for path in [
            "assets/app.min.js",
            "styles.min.css",
            "bundle.js.map",
            "src/__snapshots__/page.snap",
            "test/page.test.ts.snap",
            "fixtures/users.json",
            "src/fixtures/users.json",
            "pkg/testdata/golden.txt",
            "dist/index.js",
            "web/dist/index.js",
            "vendor/lib.rs",
        ]:
            self.assertTrue(pr_size.is_excluded(path), path)

    def test_source_is_counted(self):
        for path in [
            "src/app.ts",
            "src/fixtures.ts",  # a file named fixtures, not a fixtures tree
            "test/app.test.ts",
            "db/migrations/0042_add_table.sql",
            "Cargo.toml",
            "package.json",
        ]:
            self.assertFalse(pr_size.is_excluded(path), path)

    def test_repo_extra_globs(self):
        extra = ["public/islands/**", "public/styles.css", "drizzle/meta/**"]
        self.assertTrue(pr_size.is_excluded("public/islands/going.js", extra))
        self.assertTrue(pr_size.is_excluded("public/styles.css", extra))
        self.assertFalse(pr_size.is_excluded("public/theme.css", extra))
        # Generated drizzle-kit snapshots (~2,000 lines each) must not inflate
        # a migration PR, but the hand-written SQL beside them still counts.
        self.assertTrue(
            pr_size.is_excluded("drizzle/meta/1025_snapshot.json", extra)
        )
        self.assertTrue(pr_size.is_excluded("drizzle/meta/_journal.json", extra))
        self.assertFalse(
            pr_size.is_excluded("drizzle/1026_add_table.sql", extra)
        )


class Sizing(unittest.TestCase):
    def test_label_boundaries(self):
        self.assertEqual(pr_size.size_label(0), "size/S")
        self.assertEqual(pr_size.size_label(100), "size/S")
        self.assertEqual(pr_size.size_label(101), "size/M")
        self.assertEqual(pr_size.size_label(400), "size/M")
        self.assertEqual(pr_size.size_label(401), "size/L")
        self.assertEqual(pr_size.size_label(1000), "size/L")
        self.assertEqual(pr_size.size_label(1001), "size/XL")

    def test_count_files_splits_counted_and_excluded(self):
        files = [
            {"filename": "src/app.ts", "additions": 30, "deletions": 10},
            {"filename": "package-lock.json", "additions": 900, "deletions": 0},
            {"filename": "img/logo.png", "additions": 0, "deletions": 0},
        ]
        counted, excluded, counted_files = pr_size.count_files(files)
        self.assertEqual((counted, excluded, counted_files), (40, 900, 2))

    def test_removal_only_change_drops_whole_file_removals(self):
        files = [
            {"filename": "test/old.test.ts", "status": "removed",
             "additions": 0, "deletions": 700},
            {"filename": "package-lock.json", "status": "modified",
             "additions": 0, "deletions": 40},
        ]
        self.assertEqual(pr_size.count_files(files), (0, 740, 0))
        self.assertEqual(pr_size.removal_note(files), [
            "Deletion-only change: 1 whole-file removals and 0 test deletions are not counted",
            "Removed (not counted): test/old.test.ts"])

    def test_test_deletions_pass_but_added_lines_or_non_test_paths_count(self):
        trims = [
            {"filename": "crates/bot/tests/flows.rs", "status": "modified",
             "additions": 0, "deletions": 300},
            {"filename": "scripts/test_gate.py", "status": "modified",
             "additions": 0, "deletions": 200},
            {"filename": "web/__tests__/app.tsx", "status": "modified",
             "additions": 0, "deletions": 150},
            {"filename": "src/store_tests.rs", "status": "modified",
             "additions": 0, "deletions": 100},
            {"filename": "pkg/api_test.go", "status": "modified",
             "additions": 0, "deletions": 50},
            {"filename": "ui/__tests__/form.ts", "status": "modified",
             "additions": 0, "deletions": 25},
            {"filename": "ui/form.spec.ts", "status": "modified",
             "additions": 0, "deletions": 25},
            {"filename": "test/old.test.ts", "status": "removed",
             "additions": 0, "deletions": 700},
        ]
        self.assertEqual(pr_size.count_files(trims), (0, 1550, 0))
        note = pr_size.removal_note(trims)
        self.assertEqual(note[0], "Deletion-only change: 1 whole-file removals "
                                  "and 7 test deletions are not counted")
        self.assertIn("Test lines deleted (not counted): scripts/test_gate.py", note)
        # One added line anywhere makes every file count.
        added = [dict(trims[0], additions=1)] + trims[1:]
        self.assertEqual(pr_size.count_files(added), (1551, 0, 8))
        # A deletion-only edit outside a test path counts, and so does the rest.
        prod = trims + [{"filename": "src/app.ts", "status": "modified",
                         "additions": 0, "deletions": 10}]
        self.assertEqual(pr_size.count_files(prod), (1560, 0, 9))
        for name in ("src/latest.rs", "src/contest/a.py", "docs/testing.md",
                     "src/tests.rs", "testdata/a.json", "spec/openapi.yaml",
                     "api/openapi.spec.yaml", "src/spec/auth.rs", "app/test/page.tsx",
                     "scripts/test/deploy.sh", "deploy/latest_tests.sh",
                     ".env.test.local", "tests/fixtures/data.json",
                     ".github/workflows/ci_test.yml", ".github/scripts/test_pr_size.py"):
            self.assertFalse(pr_size.is_test_path(name), name)
        # A control character in a path cannot start a new log line.
        hostile = [{"filename": "tests/a\n::error::x.py", "status": "modified",
                    "additions": 0, "deletions": 1}]
        self.assertTrue(all("\n" not in line for line in pr_size.removal_note(hostile)))
        # A rename or a mode change in a test path is not a test deletion.
        for status in ("renamed", "copied", "changed", None):
            entry = dict(trims[0], status=status)
            self.assertFalse(pr_size.is_test_deletion(entry), status)
        # An edit that changes nothing is not a deletion.
        self.assertFalse(pr_size.is_test_deletion(dict(trims[0], deletions=0)))

    def test_mixed_change_counts_removals_partial_deletions_and_renames(self):
        files = [
            {"filename": "test/old.test.ts", "status": "removed",
             "additions": 0, "deletions": 700},
            {"filename": "src/app.ts", "status": "modified",
             "additions": 0, "deletions": 90},
            {"filename": "src/moved.ts", "status": "renamed",
             "additions": 0, "deletions": 5},
        ]
        self.assertEqual(pr_size.count_files(files), (795, 0, 3))
        self.assertEqual(len(pr_size.removal_note(files)), 1)
        self.assertIn("1 whole-file removals and test deletions are counted",
                      pr_size.removal_note(files)[0])
        self.assertEqual(pr_size.removal_note(files[1:]), [])

    def test_deletion_only_cap(self):
        limit = pr_size.DELETION_ONLY_FILE_LIMIT
        files = [{"filename": f"test/t{i}.ts", "status": "removed",
                  "additions": 0, "deletions": 10} for i in range(limit + 1)]
        self.assertEqual(pr_size.count_files(files[:limit]), (0, 10 * limit, 0))
        self.assertEqual(pr_size.count_files(files), (10 * (limit + 1), 0, limit + 1))
        # Excluded removals were never counted, so they do not use up the cap.
        fixtures = [{"filename": f"test/fixtures/f{i}.json", "status": "removed",
                     "additions": 0, "deletions": 10} for i in range(5)]
        self.assertEqual(pr_size.count_files(files[:limit] + fixtures),
                         (0, 10 * (limit + 5), 0))
        self.assertEqual(len(pr_size.removal_note(files[:limit] + fixtures)), limit + 1)
        # Test deletions share the cap with whole-file removals.
        trims = [{"filename": f"tests/t{i}.rs", "status": "modified",
                  "additions": 0, "deletions": 10} for i in range(limit + 1)]
        self.assertEqual(pr_size.count_files(trims[:limit]), (0, 10 * limit, 0))
        self.assertEqual(pr_size.count_files(trims), (10 * (limit + 1), 0, limit + 1))
        self.assertEqual(pr_size.count_files(trims[:limit - 1] + files[:2])[2], limit + 1)

    def test_removed_status_with_additions_is_still_counted(self):
        files = [{"filename": "src/odd.ts", "status": "removed",
                  "additions": 3, "deletions": 4}]
        self.assertEqual(pr_size.count_files(files), (7, 0, 1))


class LandedIdentity(unittest.TestCase):
    def setUp(self):
        self.before, self.after = "a" * 40, "b" * 40
        self.event = {
            "before": self.before, "after": self.after, "ref": "refs/heads/main",
            "created": False, "deleted": False, "forced": False,
            "repository": {"full_name": "owner/repo", "default_branch": "main"},
        }

    def validate(self, event=None, event_name="push", repo="owner/repo",
                 default="main", ref="refs/heads/main", run=None, checked=None):
        return pr_size.landed_endpoints(
            event_name, self.event if event is None else event, repo, default, ref,
            self.after if run is None else run, self.after if checked is None else checked,
        )

    def test_accepts_bound_push(self):
        self.assertEqual(self.validate(), (self.before, self.after))

    def test_rejects_wrong_event_ref_repository_or_head(self):
        for kwargs in ({"event_name": "pull_request"}, {"repo": "other/repo"},
                       {"default": "other"}, {"ref": "refs/heads/other"},
                       {"run": self.before}, {"checked": self.before}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.validate(**kwargs)

    def test_rejects_invalid_endpoints_and_push_states(self):
        for key, value in (("before", "0" * 40), ("after", "bad"),
                           ("before", self.after), ("created", True),
                           ("deleted", True), ("forced", True), ("forced", None)):
            event = dict(self.event, **{key: value})
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self.validate(event=event)


class LandedNumstat(unittest.TestCase):
    def test_inventory_counts_rename_destination_binary_and_exclusions(self):
        data = (b"3\t1\tsrc/new.py\0" b"2\t4\t\0old.py\0fixtures/new.py\0"
                b"-\t-\timage.bin\0" b"0\t2\tdeleted.py\0")
        files = pr_size.parse_landed_numstat(data)
        self.assertEqual([entry["filename"] for entry in files],
                         ["src/new.py", "fixtures/new.py", "image.bin", "deleted.py"])
        self.assertEqual(pr_size.count_files(files), (6, 6, 3))

    def test_path_bytes_tabs_and_empty_inventory(self):
        files = pr_size.parse_landed_numstat(b"1\t0\tfile\t\xff\0")
        self.assertEqual(files[0]["filename"].encode("utf-8", "surrogateescape"), b"file\t\xff")
        self.assertEqual(pr_size.parse_landed_numstat(b""), [])

    def test_malformed_inventory_is_rejected(self):
        for data in (b"1\t0\tfile", b"1\t0\0", b"1\t0\t\0old\0",
                     b"1\t0\t\0\0new\0", b"-\t1\tfile\0", b"-1\t0\tfile\0",
                     (b"1\t0\tfile\0" b"0\t1\tfile\0")):
            with self.subTest(data=data), self.assertRaises(ValueError):
                pr_size.parse_landed_numstat(data)


def fixture_git_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.invalid",
               GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.invalid")
    return env


class LandedObjects(unittest.TestCase):
    def test_fixtures_ignore_inherited_git_overrides(self):
        with tempfile.TemporaryDirectory() as external:
            index = os.path.join(external, "index")
            objects = os.path.join(external, "objects")
            os.mkdir(objects)
            overrides = {"GIT_INDEX_FILE": index, "GIT_OBJECT_DIRECTORY": objects,
                         "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "core.bare",
                         "GIT_CONFIG_VALUE_0": "true"}
            for name in ("test_addition_deletion_and_excluded_file",
                         "test_hostile_caller_diff_configuration_is_not_executed",
                         "test_reads_range_without_caller_config_and_fails_on_missing_endpoint"):
                with self.subTest(fixture=name), mock.patch.dict(os.environ, overrides):
                    getattr(self, name)()
                self.assertFalse(os.path.exists(index))
                self.assertEqual(os.listdir(objects), [])

    def test_addition_deletion_and_excluded_file(self):
        with tempfile.TemporaryDirectory() as repo:
            env = fixture_git_env()

            def git(*args):
                return subprocess.check_output(["git", "-C", repo, *args], env=env,
                                               stderr=subprocess.DEVNULL).decode().strip()

            git("init", "--quiet")
            old = os.path.join(repo, "old.txt")
            with open(old, "w", encoding="utf-8") as handle:
                handle.write("old one\nold two\n")
            git("add", ".")
            git("commit", "-qm", "before")
            before = git("rev-parse", "HEAD")
            os.remove(old)
            with open(os.path.join(repo, "new.txt"), "w", encoding="utf-8") as handle:
                handle.write("new one\nnew two\nnew three\n")
            with open(os.path.join(repo, "Cargo.lock"), "w", encoding="utf-8") as handle:
                handle.write("excluded\n")
            git("add", "-A")
            git("commit", "-qm", "after")
            files = pr_size.read_landed_files(os.path.join(repo, ".git", "objects"),
                                              before, git("rev-parse", "HEAD"))
            self.assertEqual({entry["filename"]: entry.get("status") for entry in files},
                             {"old.txt": "removed", "new.txt": None, "Cargo.lock": None})
            self.assertEqual(pr_size.count_files(files), (5, 1, 2))

    def test_removal_only_range_rename_and_typechange(self):
        with tempfile.TemporaryDirectory() as repo:
            env = fixture_git_env()

            def git(*args):
                return subprocess.check_output(["git", "-C", repo, *args], env=env,
                                               stderr=subprocess.DEVNULL).decode().strip()

            def write(name, text):
                with open(os.path.join(repo, name), "w", encoding="utf-8") as handle:
                    handle.write(text)

            git("init", "--quiet")
            body = "".join(f"line {i}\n" for i in range(20))
            for name in ("gone.txt", "also-gone.txt", "moved.txt", "linked.txt"):
                write(name, body)
            git("add", ".")
            git("commit", "-qm", "before")
            before = git("rev-parse", "HEAD")
            os.remove(os.path.join(repo, "gone.txt"))
            os.remove(os.path.join(repo, "also-gone.txt"))
            git("add", "-A")
            git("commit", "-qm", "purge")
            purge = git("rev-parse", "HEAD")
            objects = os.path.join(repo, ".git", "objects")
            files = pr_size.read_landed_files(objects, before, purge)
            self.assertEqual(pr_size.count_files(files), (0, 40, 0))
            os.rename(os.path.join(repo, "moved.txt"), os.path.join(repo, "renamed.txt"))
            write("renamed.txt", body + "edit\n")
            os.remove(os.path.join(repo, "linked.txt"))
            os.symlink("renamed.txt", os.path.join(repo, "linked.txt"))
            git("add", "-A")
            git("commit", "-qm", "edits")
            files = pr_size.read_landed_files(objects, purge, git("rev-parse", "HEAD"))
            self.assertEqual({entry["filename"]: entry.get("status") for entry in files},
                             {"renamed.txt": None, "linked.txt": None})
            files = pr_size.read_landed_files(objects, before, git("rev-parse", "HEAD"))
            self.assertEqual(pr_size.count_files(files)[2], 4)
            kept = {"filename": "also-gone.txt", "additions": 0, "deletions": 20}
            added = {"filename": "gone.txt", "additions": 1, "deletions": 20}
            for numstat, error in (([kept, added], "removal has additions"),
                                   ([kept], "inventories disagree")):
                with self.subTest(error=error), self.assertRaisesRegex(ValueError, error), \
                        mock.patch.object(pr_size, "parse_landed_numstat", return_value=numstat):
                    pr_size.read_landed_files(objects, before, purge)
            real_run = subprocess.run

            def names(stdout):
                def run(command, **kwargs):
                    if "--name-status" in command:
                        return subprocess.CompletedProcess(command, 0, stdout, b"")
                    return real_run(command, **kwargs)
                return run
            for stdout, error in ((b"Z\0gone.txt\0", "invalid landed-range file status"),
                                  (b"D\0also-gone.txt\0R100\0x\0", "truncated"),
                                  (b"D\0also-gone.txt\0D\0gone.txt", "truncated")):
                with self.subTest(stdout=stdout), self.assertRaisesRegex(ValueError, error), \
                        mock.patch.object(pr_size.subprocess, "run", names(stdout)):
                    pr_size.read_landed_files(objects, before, purge)

    def test_hostile_caller_diff_configuration_is_not_executed(self):
        with tempfile.TemporaryDirectory() as repo:
            env = fixture_git_env()

            def git(*args):
                return subprocess.check_output(["git", "-C", repo, *args], env=env,
                                               stderr=subprocess.DEVNULL).decode().strip()

            git("init", "--quiet")
            with open(os.path.join(repo, ".gitattributes"), "w", encoding="utf-8") as f:
                f.write("*.txt diff=hostile\n")
            with open(os.path.join(repo, "source.txt"), "w", encoding="utf-8") as f:
                f.write("old\n")
            git("add", ".")
            git("commit", "-qm", "before")
            before = git("rev-parse", "HEAD")
            with open(os.path.join(repo, "source.txt"), "w", encoding="utf-8") as f:
                f.write("new\n")
            git("add", ".")
            git("commit", "-qm", "after")
            after = git("rev-parse", "HEAD")
            marker = os.path.join(repo, "executed")
            git("config", "diff.external", f"touch {marker}")
            git("config", "diff.hostile.textconv", f"touch {marker}")
            with mock.patch.dict(os.environ, {"GIT_EXTERNAL_DIFF": f"touch {marker}"}):
                files = pr_size.read_landed_files(os.path.join(repo, ".git", "objects"),
                                                  before, after)
            self.assertEqual(pr_size.count_files(files), (2, 0, 1))
            self.assertFalse(os.path.exists(marker))

    def test_reads_range_without_caller_config_and_fails_on_missing_endpoint(self):
        with tempfile.TemporaryDirectory() as repo:
            env = fixture_git_env()

            def git(*args):
                return subprocess.check_output(["git", "-C", repo, *args], env=env,
                                               stderr=subprocess.DEVNULL).decode().strip()

            git("init", "--quiet")
            with open(os.path.join(repo, "old.txt"), "w", encoding="utf-8") as f:
                f.write("one\ntwo\n")
            git("add", ".")
            git("commit", "-qm", "before")
            before = git("rev-parse", "HEAD")
            os.rename(os.path.join(repo, "old.txt"), os.path.join(repo, "new.txt"))
            with open(os.path.join(repo, "binary"), "wb") as f:
                f.write(b"\0binary")
            git("add", "-A")
            git("commit", "-qm", "after")
            after = git("rev-parse", "HEAD")
            git("config", "diff.external", "/nonexistent/should-not-run")
            files = pr_size.read_landed_files(os.path.join(repo, ".git", "objects"), before, after)
            self.assertEqual({entry["filename"] for entry in files}, {"new.txt", "binary"})
            self.assertEqual(pr_size.count_files(files), (0, 0, 2))
            event = {"before": before, "after": after, "ref": "refs/heads/main",
                     "created": False, "deleted": False, "forced": False,
                     "repository": {"full_name": "owner/repo", "default_branch": "main"}}
            event_path = os.path.join(repo, "event.json")
            with open(event_path, "w", encoding="utf-8") as f:
                json.dump(event, f)
            variables = {"REPO": "owner/repo", "GITHUB_EVENT_NAME": "push",
                         "GITHUB_EVENT_PATH": event_path, "GITHUB_REF": "refs/heads/main",
                         "GITHUB_SHA": after, "PR_SIZE_CHECKED_SHA": after,
                         "PR_SIZE_OBJECTS_DIR": os.path.join(repo, ".git", "objects")}
            with mock.patch.dict(os.environ, variables, clear=True), \
                    mock.patch.object(pr_size.GitHubApi, "request", return_value={
                        "full_name": "owner/repo", "default_branch": "main"}), \
                    contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(pr_size.main(["pr_size.py", "landed"]), 0)
            self.assertIn("0 counted lines (2 files)", output.getvalue())
            for left, right in ((before, "f" * 40), (after, before), (before, before)):
                with self.subTest(left=left, right=right), self.assertRaises(ValueError):
                    pr_size.read_landed_files(os.path.join(repo, ".git", "objects"), left, right)
            blob = git("rev-parse", f"{after}:new.txt")
            object_path = os.path.join(repo, ".git", "objects", blob[:2], blob[2:])
            os.remove(object_path)
            with self.assertRaises(ValueError):
                pr_size.read_landed_files(os.path.join(repo, ".git", "objects"), before, after)
            with mock.patch.dict(os.environ, variables, clear=True), \
                    mock.patch.object(pr_size.GitHubApi, "request", return_value={
                        "full_name": "owner/repo", "default_branch": "main"}), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(pr_size.main(["pr_size.py", "landed"]), 1)

    def test_landed_test_deletions_are_not_counted(self):
        with tempfile.TemporaryDirectory() as repo:
            env = fixture_git_env()

            def git(*args):
                return subprocess.check_output(["git", "-C", repo, *args], env=env,
                                               stderr=subprocess.DEVNULL).decode().strip()

            def write(name, text):
                os.makedirs(os.path.dirname(os.path.join(repo, name)), exist_ok=True)
                with open(os.path.join(repo, name), "w", encoding="utf-8") as handle:
                    handle.write(text)

            git("init", "--quiet")
            body = "".join(f"line {i}\n" for i in range(20))
            for name in ("tests/flow.rs", "src/app.rs"):
                write(name, body)
            git("add", ".")
            git("commit", "-qm", "before")
            before = git("rev-parse", "HEAD")
            write("tests/flow.rs", body[: body.index("line 15")])
            git("commit", "-qam", "trim")
            trim = git("rev-parse", "HEAD")
            objects = os.path.join(repo, ".git", "objects")
            files = pr_size.read_landed_files(objects, before, trim)
            self.assertEqual(files[0].get("status"), "modified")
            self.assertEqual(pr_size.count_files(files), (0, 5, 0))
            write("src/app.rs", body[: body.index("line 19")])
            git("commit", "-qam", "trim source")
            files = pr_size.read_landed_files(objects, before, git("rev-parse", "HEAD"))
            self.assertEqual(pr_size.count_files(files), (6, 0, 2))


class LandedGate(unittest.TestCase):
    def test_boundaries_never_use_pr_exception(self):
        for lines, expected, warning in ((199, True, False), (200, True, True),
                                          (400, True, True), (401, False, False),
                                          (999, False, False), (1000, False, False)):
            logs = []
            files = [{"filename": "src.py", "additions": lines, "deletions": 0}]
            with self.subTest(lines=lines):
                self.assertEqual(pr_size.gate_landed(files, (), log=logs.append), expected)
                self.assertEqual(any(s.startswith("::warning::") for s in logs), warning)
        for count in (20, 21):
            files = [{"filename": f"src/{i}", "additions": 0, "deletions": 0}
                     for i in range(count)]
            self.assertEqual(pr_size.gate_landed(files, (), log=lambda _: None), count == 20)
        # Landed ranges count added lines the same way as pull requests.
        quiet = {"log": lambda _: None}
        self.assertTrue(pr_size.gate_landed(
            [{"filename": "src/a.rs", "status": "modified", "additions": 0, "deletions": 3000}],
            (), **quiet))
        self.assertTrue(pr_size.gate_landed(
            [{"filename": "src/a.rs", "status": "modified", "additions": 390, "deletions": 0},
             {"filename": "src/b.rs", "status": "removed", "additions": 0, "deletions": 2000}],
            (), **quiet))
        self.assertFalse(pr_size.gate_landed(
            [{"filename": "src/a.rs", "status": "added", "additions": 401, "deletions": 0}],
            (), **quiet))

    def test_main_binds_metadata_and_propagates_verdict_and_errors(self):
        before, after = "a" * 40, "b" * 40
        event = {"before": before, "after": after, "ref": "refs/heads/main",
                 "created": False, "deleted": False, "forced": False,
                 "repository": {"full_name": "owner/repo", "default_branch": "main"}}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "event.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(event, handle)
            env = {"REPO": "owner/repo", "GITHUB_EVENT_NAME": "push",
                   "GITHUB_EVENT_PATH": path, "GITHUB_REF": "refs/heads/main",
                   "GITHUB_SHA": after, "PR_SIZE_CHECKED_SHA": after,
                   "PR_SIZE_OBJECTS_DIR": "/objects"}
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(pr_size.GitHubApi, "request", return_value={
                        "full_name": "owner/repo", "default_branch": "main"}), \
                    mock.patch.object(pr_size, "read_landed_files") as reader, \
                    contextlib.redirect_stdout(io.StringIO()):
                reader.return_value = [{"filename": "file", "additions": 401, "deletions": 0}]
                self.assertEqual(pr_size.main(["pr_size.py", "landed"]), 1)
                reader.return_value = [{"filename": "file", "additions": 1, "deletions": 0}]
                self.assertEqual(pr_size.main(["pr_size.py", "landed"]), 0)
                reader.side_effect = ValueError("missing object")
                self.assertEqual(pr_size.main(["pr_size.py", "landed"]), 1)
                reader.reset_mock(side_effect=True)
                os.environ["GITHUB_EVENT_NAME"] = "workflow_dispatch"
                self.assertEqual(pr_size.main(["pr_size.py", "landed"]), 1)
                reader.assert_not_called()


class FakeApi:
    """Records the calls pr_size makes; serves canned PR state."""

    def __init__(self, files, labels=(), marker_comment=None, author="author",
                 reviews=(), head_sha="head-sha", permissions=None):
        self._files = files
        self.labels = list(labels)
        self.marker_comment = marker_comment
        self.author = author
        self.reviews = list(reviews)
        self.head_sha = head_sha
        self.permissions = dict(permissions or {})
        self.calls = []

    def pr_files(self, number):
        return self._files

    def pr_labels(self, number):
        return list(self.labels)

    def pr_author(self, number):
        return self.author

    def pr_head_sha(self, number):
        return self.head_sha

    def pr_reviews(self, number):
        return list(self.reviews)

    def permission_level(self, username):
        return self.permissions.get(username, "write")

    def ensure_label(self, name):
        self.calls.append(("ensure", name))

    def ensure_named_label(self, name, colour, description):
        self.calls.append(("ensure-named", name))

    def add_label(self, number, name):
        self.calls.append(("add", name))
        self.labels.append(name)

    def remove_label(self, number, name):
        self.calls.append(("remove", name))
        self.labels.remove(name)

    def find_marker_comment(self, number, marker=pr_size.MARKER):
        if marker in (self.marker_comment or {}).get("body", ""):
            return self.marker_comment
        return None

    def upsert_comment(self, number, body, marker=pr_size.MARKER):
        self.calls.append(("comment", body))


def big_files():
    return [{"filename": "src/big.ts", "additions": 500, "deletions": 0}]


class InventoryValidation(unittest.TestCase):
    def api(self, count, files, after=None):
        api = pr_size.GitHubApi("token", "owner/name")
        metadata = {"changed_files": count, "head": {"sha": "head"},
                    "base": {"sha": "base"}}
        snapshots = iter([metadata, after if after is not None else metadata])

        def request(method, path, body=None):
            if "/files?" in path:
                page = int(path.rsplit("page=", 1)[1])
                return files[(page - 1) * 100:page * 100]
            if path.endswith("/pulls/7"):
                return next(snapshots)
            if "/comments?" in path:
                return []
            self.fail(f"unexpected request: {method} {path}")

        api.request = request
        return api

    def run_gate(self, api):
        with mock.patch.object(pr_size, "GitHubApi", return_value=api), \
                mock.patch.dict(os.environ, {"REPO": "owner/name", "PR_NUMBER": "7"}), \
                contextlib.redirect_stdout(io.StringIO()):
            return pr_size.main(["pr_size.py", "gate"])

    def test_successful_capped_inventory_fails_before_exclusions(self):
        files = [{"filename": f"fixtures/{i}.json", "additions": 1, "deletions": 0}
                 for i in range(3000)]
        self.assertEqual(self.run_gate(self.api(3001, files)), 1)

    def test_complete_excluded_inventory_passes(self):
        files = [{"filename": f"fixtures/{i}.json", "additions": 1000, "deletions": 0}
                 for i in range(100)]
        self.assertEqual(self.run_gate(self.api(100, files)), 0)

    def test_missing_inconsistent_or_invalid_evidence_fails(self):
        file = {"filename": "src/a.py", "additions": 1, "deletions": 0}
        for count, files, after in [
            (None, [file], None),
            (1, [file], {"changed_files": 1, "head": {"sha": "new"},
                         "base": {"sha": "base"}}),
            (2, [file, file], None),
            (1, [{"filename": "src/a.py", "additions": None, "deletions": 0}], None),
        ]:
            with self.subTest(count=count, files=files, after=after):
                self.assertEqual(self.run_gate(self.api(count, files, after)), 1)


class LabelFlow(unittest.TestCase):
    def test_over_threshold_labels_and_comments_once(self):
        api = FakeApi(big_files(), labels=["size/S"])
        label, counted = pr_size.label_pr(api, 7, 400, (), log=lambda *_: None)
        self.assertEqual((label, counted), ("size/L", 500))
        self.assertEqual(api.labels, ["size/L"])
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn(pr_size.MARKER, comments[0])
        self.assertIn("500 counted lines", comments[0])

    def test_under_threshold_no_comment_without_marker(self):
        api = FakeApi([{"filename": "a.ts", "additions": 5, "deletions": 0}])
        pr_size.label_pr(api, 7, 400, (), log=lambda *_: None)
        self.assertEqual(api.labels, ["size/S"])
        self.assertEqual([c for c in api.calls if c[0] == "comment"], [])

    def test_shrinking_back_updates_existing_comment(self):
        api = FakeApi(
            [{"filename": "a.ts", "additions": 5, "deletions": 0}],
            labels=["size/L"],
            marker_comment={"id": 1, "body": pr_size.MARKER},
        )
        pr_size.label_pr(api, 7, 400, (), log=lambda *_: None)
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn("back under", comments[0])

    def test_same_label_is_not_readded(self):
        api = FakeApi(big_files(), labels=["size/L"])
        pr_size.label_pr(api, 7, 400, (), log=lambda *_: None)
        self.assertNotIn(("add", "size/L"), api.calls)
        self.assertEqual([c for c in api.calls if c[0] == "remove"], [])


class CommentOwnership(unittest.TestCase):
    def test_foreign_or_missing_author_is_never_updated(self):
        for marker in (pr_size.MARKER, pr_size.GATE_MARKER):
            for user in (None, {}, {"login": "contributor", "type": "User"},
                         {"login": "other[bot]", "type": "Bot"},
                         {"login": "github-actions[bot]", "type": "User"}):
                with self.subTest(marker=marker, user=user):
                    api = pr_size.GitHubApi("test-token", "owner/name")
                    foreign = {"id": 1, "body": marker, "user": user}
                    api.request = mock.Mock(side_effect=[[foreign], {}])
                    self.assertEqual(api.upsert_comment(7, marker + " new", marker), "created")
                    self.assertEqual(api.request.call_args_list, [
                        mock.call("GET", "/repos/owner/name/issues/7/comments?per_page=100&page=1"),
                        mock.call("POST", "/repos/owner/name/issues/7/comments",
                                  {"body": marker + " new"}),
                    ])

    def test_bot_comment_after_foreign_markers_on_later_page_is_updated(self):
        for marker in (pr_size.MARKER, pr_size.GATE_MARKER):
            with self.subTest(marker=marker):
                api = pr_size.GitHubApi("test-token", "owner/name")
                foreign = {"id": 1, "body": marker,
                           "user": {"login": "contributor", "type": "User"}}
                owned = {"id": 101, "body": marker,
                         "user": {"login": "github-actions[bot]", "type": "Bot"}}
                api.request = mock.Mock(side_effect=[[foreign] * 100, [owned], {}])
                self.assertEqual(api.upsert_comment(7, marker + " new", marker), "updated")
                self.assertEqual(api.request.call_args_list, [
                    mock.call("GET", "/repos/owner/name/issues/7/comments?per_page=100&page=1"),
                    mock.call("GET", "/repos/owner/name/issues/7/comments?per_page=100&page=2"),
                    mock.call("PATCH", "/repos/owner/name/issues/comments/101",
                              {"body": marker + " new"}),
                ])

    def test_unchanged_bot_comment_is_not_written(self):
        api = pr_size.GitHubApi("test-token", "owner/name")
        owned = {"id": 1, "body": pr_size.GATE_MARKER,
                 "user": {"login": "github-actions[bot]", "type": "Bot"}}
        api.request = mock.Mock(return_value=[owned])
        self.assertEqual(api.upsert_comment(7, pr_size.GATE_MARKER, pr_size.GATE_MARKER), "updated")
        self.assertEqual(api.request.call_count, 1)


class Gate(unittest.TestCase):
    """The REQUIRED size gate: fails over the 400-line / 20-file budget,
    warns from 200 lines, no exception at or above the 1000-line hard
    stop, exception via label + a non-author APPROVED review below it,
    fails closed on API errors."""

    GATE = 400
    GATE_FILES = 20
    HARD_STOP = 1000
    WARN = 200

    def _call(self, api):
        return pr_size.gate_pr(
            api, 7, self.GATE, (), self.GATE_FILES, self.HARD_STOP, self.WARN,
            log=lambda *_: None,
        )

    def _over(self, lines=401):
        return [{"filename": "src/big.ts", "additions": lines, "deletions": 0}]

    def _files(self, count, each=5):
        return [
            {"filename": f"src/f{i}.ts", "additions": each, "deletions": 0}
            for i in range(count)
        ]

    def test_deletion_only_passes_at_any_size(self):
        removals = [{"filename": f"test/t{i}.test.ts", "status": "removed",
                     "additions": 0, "deletions": 900} for i in range(40)]
        api = FakeApi(removals)
        logs = []
        self.assertTrue(pr_size.gate_pr(api, 7, self.GATE, (), self.GATE_FILES,
                                        self.HARD_STOP, self.WARN, log=logs.append))
        self.assertEqual(api.calls, [])
        self.assertIn("Gate counts added lines: 40 deletion-only files are not counted", logs)
        # Partial deletions at any path, past the label cap, pass too.
        partial = [dict(entry, status="modified", filename=f"src/s{i}.rs")
                   for i, entry in enumerate(removals)]
        self.assertTrue(self._call(FakeApi(partial)))
        many = [dict(partial[0], filename=f"src/m{i}.rs", deletions=1)
                for i in range(pr_size.DELETION_ONLY_FILE_LIMIT + 1)]
        self.assertTrue(self._call(FakeApi(many)))
        self.assertEqual(pr_size.gate_count(partial + removals), (0, 72000, 0))

    def test_gate_counts_added_lines_and_non_deletion_files(self):
        def edit(name, additions, deletions, status="modified"):
            return {"filename": name, "status": status,
                    "additions": additions, "deletions": deletions}
        self.assertEqual(pr_size.gate_note([edit("src/a.rs", 0, 3)]),
                         ["Gate counts added lines: 1 deletion-only file is not counted"])
        self.assertEqual(pr_size.gate_note([edit("package-lock.json", 0, 3)]), [])
        # Pure deletion of 3,000 lines passes.
        self.assertTrue(self._call(FakeApi([edit("src/a.rs", 0, 3000)])))
        # 401 added lines fail.
        self.assertFalse(self._call(FakeApi([edit("src/a.rs", 401, 0, "added")])))
        # 390 added + 2,000 deleted lines pass, counted as 390 in 2 files.
        mixed = [edit("src/a.rs", 390, 0), edit("src/b.rs", 0, 2000)]
        self.assertTrue(self._call(FakeApi(mixed)))
        self.assertEqual(pr_size.gate_count(mixed), (390, 2000, 1))
        # Lines changed in place count by what they add.
        self.assertEqual(pr_size.gate_count([edit("src/a.rs", 300, 300)]), (300, 300, 1))
        # Zero-line renames, mode changes and binary edits still use the file budget.
        for status in ("renamed", "changed", "modified", "added", "removed"):
            entry = edit("img/a.png", 0, 0, status)
            self.assertEqual(pr_size.gate_count([entry])[2],
                             0 if status == "removed" else 1, status)
        self.assertEqual(pr_size.gate_count([edit("src/m.ts", 0, 5, "renamed")])[2], 1)
        # A removed entry that reports additions is not a pure deletion.
        self.assertEqual(pr_size.gate_count([edit("src/x.ts", 3, 4, "removed")]), (3, 4, 1))
        # 21 files with additions fail; 21 deletion-only files plus 20 edits pass.
        self.assertFalse(self._call(FakeApi([edit(f"src/{i}.ts", 1, 0) for i in range(21)])))
        self.assertTrue(self._call(FakeApi(
            [edit(f"src/{i}.ts", 1, 0) for i in range(20)]
            + [edit(f"src/d{i}.ts", 0, 9) for i in range(21)])))
        # The hard stop applies to added lines, with or without deletions.
        api = FakeApi([edit("src/a.rs", 1000, 5000)], labels=[pr_size.EXCEPTION_LABEL],
                      reviews=[self._approved()])
        self.assertFalse(self._call(api))
        # Excluded paths stay out of the added count.
        self.assertEqual(pr_size.gate_count([edit("package-lock.json", 900, 10)]), (0, 910, 0))

    def test_under_threshold_passes_silently(self):
        api = FakeApi([{"filename": "a.ts", "additions": 5, "deletions": 0}])
        self.assertTrue(self._call(api))
        self.assertEqual(api.calls, [])

    def test_under_threshold_updates_old_gate_comment(self):
        api = FakeApi(
            [{"filename": "a.ts", "additions": 5, "deletions": 0}],
            marker_comment={"id": 1, "body": pr_size.GATE_MARKER},
        )
        self.assertTrue(self._call(api))
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn("back under", comments[0])

    def test_over_warn_threshold_passes_with_warning_comment(self):
        api = FakeApi(self._over(250))
        self.assertTrue(self._call(api))
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn(pr_size.GATE_MARKER, comments[0])
        self.assertIn("250 counted lines", comments[0])
        self.assertIn("adds **250 counted lines**", comments[0])
        self.assertIn("deleted lines and lines in lockfiles", comments[0])
        self.assertIn(f"{self.WARN}-line", comments[0])
        self.assertIn(f"{self.GATE_FILES}-file gate", comments[0])

    def test_warning_comment_uses_the_configured_file_threshold(self):
        # The warning comment must state the configured file limit, not the
        # module default, when a caller sets another threshold.
        api = FakeApi(self._over(250))
        pr_size.gate_pr(
            api, 7, self.GATE, (), 99, self.HARD_STOP, self.WARN,
            log=lambda *_: None,
        )
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn("99-file gate", comments[0])

    def test_within_gate_fork_pr_passes_when_the_comment_cannot_be_written(self):
        # A fork PR's read-only token cannot post the warning comment;
        # that must not fail a gate that measured the diff as within limits.

        class ReadOnlyToken(FakeApi):
            def upsert_comment(self, number, body, marker=pr_size.MARKER):
                raise pr_size.ApiError("POST /issues/7/comments -> HTTP 403")

        api = ReadOnlyToken(self._over(250))
        logs = []
        self.assertTrue(
            pr_size.gate_pr(
                api, 7, self.GATE, (), self.GATE_FILES, self.HARD_STOP, self.WARN,
                log=logs.append,
            )
        )
        self.assertTrue(any("could not post comment" in line for line in logs))

    def test_comment_lookup_failure_cannot_fail_measured_passing_gate(self):
        for lines in (5, 250):
            with self.subTest(lines=lines):
                api = pr_size.GitHubApi("test-token", "owner/name")
                api.pr_files = mock.Mock(return_value=self._over(lines))
                api.request = mock.Mock(side_effect=pr_size.ApiError("comments -> HTTP 403"))
                with mock.patch.dict(os.environ, self.ENV, clear=True), \
                        mock.patch.object(pr_size, "GitHubApi", return_value=api), \
                        contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(pr_size.main(["pr_size.py", "gate"]), 0)
                api.pr_files.assert_called_once_with(7)
                self.assertIn("gate still passes", out.getvalue())
                self.assertEqual(api.request.call_count, 1)

    def test_passing_comment_patch_failure_is_best_effort(self):
        for lines in (5, 250):
            with self.subTest(lines=lines):
                api = pr_size.GitHubApi("test-token", "owner/name")
                api.pr_files = mock.Mock(return_value=self._over(lines))
                owned = {"id": 1, "body": pr_size.GATE_MARKER,
                         "user": {"login": "github-actions[bot]", "type": "Bot"}}

                def request(method, path, body=None, owned=owned):
                    if method == "GET":
                        return [owned]
                    raise pr_size.ApiError("PATCH comments/1 -> HTTP 403")

                api.request = mock.Mock(side_effect=request)
                self.assertTrue(self._call(api))
                self.assertEqual(api.request.call_args.args[:2],
                                 ("PATCH", "/repos/owner/name/issues/comments/1"))

    def test_read_only_api_exception_and_negative_controls(self):
        for scenario in ("valid", "old_head", "read_permission", "no_label",
                         "label_read_error", "permission_error", "hard_stop"):
            with self.subTest(scenario=scenario):
                calls = []

                def urlopen(request, timeout, scenario=scenario, calls=calls):
                    method, path = request.get_method(), request.full_url.split("api.github.com", 1)[1]
                    calls.append((method, path))
                    if method != "GET":
                        raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
                    if path.startswith("/repos/owner/name/pulls/7/files?"):
                        data = self._over(1000 if scenario == "hard_stop" else 401)
                    elif path == "/repos/owner/name/pulls/7":
                        if scenario == "label_read_error" and calls.count((method, path)) == 3:
                            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
                        data = {"labels": [] if scenario == "no_label" else
                                [{"name": pr_size.EXCEPTION_LABEL}],
                                "user": {"login": "author"}, "head": {"sha": "head-sha"},
                                "base": {"sha": "base-sha"}, "changed_files": 1}
                    elif path.startswith("/repos/owner/name/pulls/7/reviews?"):
                        data = [self._approved(commit_id="old" if scenario == "old_head" else "head-sha")]
                    elif path == "/repos/owner/name/collaborators/reviewer/permission":
                        if scenario == "permission_error":
                            raise urllib.error.HTTPError(request.full_url, 403, "Forbidden", {}, None)
                        data = {"permission": "read" if scenario == "read_permission" else "write"}
                    elif path.startswith("/repos/owner/name/issues/7/comments?"):
                        data = []
                    else:
                        self.fail(f"unexpected request: {method} {path}")
                    response = mock.MagicMock()
                    response.__enter__.return_value.read.return_value = json.dumps(data).encode()
                    return response

                with mock.patch("urllib.request.urlopen", side_effect=urlopen), \
                        mock.patch.dict(os.environ, self.ENV, clear=True), \
                        contextlib.redirect_stdout(io.StringIO()):
                    result = pr_size.main(["pr_size.py", "gate"])
                self.assertEqual(result, 0 if scenario == "valid" else 1)
                if scenario == "valid":
                    self.assertNotIn(("POST", "/repos/owner/name/labels"), calls)
                    self.assertIn(("GET", "/repos/owner/name/collaborators/reviewer/permission"), calls)
                if scenario == "no_label":
                    self.assertIn(("POST", "/repos/owner/name/labels"), calls)
                if scenario == "label_read_error":
                    self.assertEqual(calls.count(("GET", "/repos/owner/name/pulls/7")), 3)
                    self.assertNotIn(("POST", "/repos/owner/name/labels"), calls)

    def test_valid_exception_comment_failure_is_best_effort(self):
        api = FakeApi(self._over(), labels=[pr_size.EXCEPTION_LABEL],
                      reviews=[self._approved()])
        api.upsert_comment = mock.Mock(side_effect=pr_size.ApiError("comments -> HTTP 403"))
        self.assertTrue(self._call(api))
        api.upsert_comment.assert_called_once()

    def test_over_limit_comment_failure_still_exits_one(self):
        for lines in (401, 1000):
            with self.subTest(lines=lines):
                api = FakeApi(self._over(lines))
                api.upsert_comment = mock.Mock(side_effect=pr_size.ApiError("comments -> HTTP 403"))
                with mock.patch.dict(os.environ, self.ENV, clear=True), \
                        mock.patch.object(pr_size, "GitHubApi", return_value=api), \
                        contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(pr_size.main(["pr_size.py", "gate"]), 1)

    def test_malformed_list_response_fails_closed(self):
        # An empty 200 body collapses to {}; paged must not read that as a
        # valid empty page and pass the gate on an unmeasured diff.
        api = pr_size.GitHubApi("test-token", "owner/name")
        api.request = lambda method, path, body=None: {}
        with self.assertRaises(pr_size.ApiError):
            api.paged("/repos/owner/name/pulls/7/files")

    def test_over_threshold_without_exception_fails_with_procedure(self):
        api = FakeApi(self._over(), labels=["size/XL"])
        self.assertFalse(self._call(api))
        self.assertIn(("ensure-named", pr_size.EXCEPTION_LABEL), api.calls)
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn(pr_size.GATE_MARKER, comments[0])
        self.assertIn(pr_size.SPLIT_PROCEDURE_URL, comments[0])
        self.assertIn("401 counted lines", comments[0])
        self.assertIn(pr_size.EXCEPTION_LABEL, comments[0])

    def test_failure_comment_reports_raw_and_reviewable_totals(self):
        api = FakeApi([
            {"filename": "src/big.ts", "additions": 401, "deletions": 0},
            {"filename": "package-lock.json", "additions": 900, "deletions": 0},
        ])
        self.assertFalse(self._call(api))
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn("401 counted lines", comments[0])
        self.assertIn("raw diff 1301 lines", comments[0])
        self.assertIn("900 deleted lines and lines in lockfiles", comments[0])

    def test_over_file_threshold_fails_even_with_few_lines(self):
        api = FakeApi(self._files(21))
        self.assertFalse(self._call(api))
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn("21 files", comments[0])

    def test_at_file_threshold_passes(self):
        api = FakeApi(self._files(20))
        self.assertTrue(self._call(api))
        self.assertEqual(api.calls, [])

    def _approved(self, login="reviewer", **overrides):
        review = {"state": "APPROVED", "user": {"login": login},
                  "commit_id": "head-sha", "author_association": "MEMBER"}
        review.update(overrides)
        return review

    def test_just_under_hard_stop_exception_still_applies(self):
        api = FakeApi(
            self._over(999),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[self._approved()],
        )
        self.assertTrue(self._call(api))

    def test_hard_stop_fails_even_with_exception_label_and_approval(self):
        api = FakeApi(
            self._over(1500),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[self._approved()],
        )
        self.assertFalse(self._call(api))
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn("1500 counted lines", comments[0])
        self.assertIn(f"{self.HARD_STOP}-line hard stop", comments[0])

    def test_exception_label_without_approval_still_fails(self):
        api = FakeApi(self._over(), labels=[pr_size.EXCEPTION_LABEL])
        self.assertFalse(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_approval_by_author_alone_still_fails(self):
        api = FakeApi(
            self._over(),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[self._approved(login="author")],
        )
        self.assertFalse(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_dismissed_approval_still_fails(self):
        api = FakeApi(
            self._over(),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[
                self._approved(),
                self._approved(state="DISMISSED"),
            ],
        )
        self.assertFalse(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_label_and_non_author_approval_passes_with_slices_note(self):
        api = FakeApi(
            self._over(),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[self._approved()],
        )
        self.assertTrue(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))
        comments = [body for kind, body in api.calls if kind == "comment"]
        self.assertEqual(len(comments), 1)
        self.assertIn("review slices", comments[0])

    def test_approved_by_non_author_uses_latest_state_per_user(self):
        api = FakeApi(
            self._over(),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[
                self._approved(state="CHANGES_REQUESTED"),
                self._approved(),
            ],
        )
        self.assertTrue(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_comment_review_after_approval_keeps_the_approval(self):
        # A COMMENTED review must not withdraw an earlier approval:
        # GitHub still counts that reviewer as approving.
        api = FakeApi(
            self._over(),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[
                self._approved(),
                {"state": "COMMENTED", "user": {"login": "reviewer"},
                 "commit_id": "head-sha", "author_association": "MEMBER"},
            ],
        )
        self.assertTrue(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_approval_of_an_older_head_does_not_unlock_a_new_diff(self):
        # The approval must be bound to the current head: a reviewer can
        # approve 300 lines, then the author pushes 999 more lines.
        api = FakeApi(
            self._over(999),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[self._approved(commit_id="older-head")],
        )
        self.assertFalse(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_unprivileged_approver_cannot_unlock_the_exception(self):
        # An approver without write access has no merge weight; their
        # review must not satisfy the exception.
        api = FakeApi(
            self._over(),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[self._approved(author_association="CONTRIBUTOR")],
        )
        self.assertFalse(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_read_only_member_cannot_unlock_the_exception(self):
        # author_association is MEMBER for an organization member with
        # only read access to this repository: association is not
        # authorization, so their approval must not satisfy the exception.
        api = FakeApi(
            self._over(),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[self._approved()],
            permissions={"reviewer": "read"},
        )
        self.assertFalse(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_maintainer_can_unlock_the_exception(self):
        # GitHub reports the maintain role as 'maintain', not 'write':
        # a maintainer can write to this repository, so their approval
        # satisfies the exception.
        api = FakeApi(
            self._over(),
            labels=[pr_size.EXCEPTION_LABEL],
            author="author",
            reviews=[self._approved()],
            permissions={"reviewer": "maintain"},
        )
        self.assertTrue(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_gate_excludes_lockfiles_and_generated(self):
        # A huge diff that is all lockfile/generated counts as nothing.
        api = FakeApi([{"filename": "package-lock.json",
                        "additions": 50000, "deletions": 0}])
        self.assertTrue(pr_size.gate_pr(api, 7, self.GATE, (), log=lambda *_: None))

    def test_gate_mode_exit_codes(self):
        env = dict(self.ENV)
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(pr_size, "gate_pr", return_value=False) as gate, \
                mock.patch.object(pr_size, "GitHubApi"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pr_size.main(["pr_size.py", "gate"]), 1)
        gate.assert_called_once()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(pr_size, "gate_pr", return_value=True), \
                mock.patch.object(pr_size, "GitHubApi"), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(pr_size.main(["pr_size.py", "gate"]), 0)

    def test_gate_fails_closed_on_api_error(self):
        dropped = mock.Mock(
            side_effect=http.client.RemoteDisconnected("closed without response")
        )
        with mock.patch("urllib.request.urlopen", dropped), \
                mock.patch.dict(os.environ, self.ENV, clear=True), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            code = pr_size.main(["pr_size.py", "gate"])
        self.assertEqual(code, 1)
        self.assertIn("::error::pr_size gate could not verify size:", out.getvalue())

    ENV: ClassVar[dict[str, str]] = {"REPO": "owner/name", "GH_TOKEN": "test-token", "PR_NUMBER": "7",
           "PR_SIZE_GATE_THRESHOLD": "400", "PR_SIZE_GATE_FILES": "20",
           "PR_SIZE_HARD_STOP": "1000", "PR_SIZE_WARN_THRESHOLD": "200"}


class Weekly(unittest.TestCase):
    def test_tally_counts_each_label_once(self):
        items = [
            {"labels": [{"name": "size/S"}]},
            {"labels": [{"name": "size/L"}, {"name": "bug"}]},
            {"labels": [{"name": "size/XL"}]},
            {"labels": []},
        ]
        counts = pr_size.tally(items)
        self.assertEqual(counts["size/S"], 1)
        self.assertEqual(counts["size/L"], 1)
        self.assertEqual(counts["size/XL"], 1)
        self.assertEqual(counts["size/M"], 0)
        self.assertEqual(counts["unlabelled"], 1)

    def test_weekly_window_is_a_true_seven_days(self):
        # A date-only `merged:>=YYYY-MM-DD` from a Monday 07:17 run covers
        # 7 days + 7 hours, double-counting early-Monday merges in the next
        # tally. The window must carry the full UTC timestamp.
        now = datetime(2026, 10, 14, 7, 17, 30, tzinfo=pr_size.UTC)
        self.assertEqual(pr_size.weekly_since(now), "2026-10-07T07:17:30Z")

    def test_weekly_clock_remains_aware_utc_on_python_310(self):
        self.assertEqual(pr_size.UTC.utcoffset(None), timedelta(0))
        api = mock.Mock()
        api.merged_since.return_value = []
        now = datetime(2026, 10, 14, 7, 17, 30, tzinfo=pr_size.UTC)
        with mock.patch.object(pr_size, "datetime") as clock, \
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": ""}):
            clock.now.return_value = now
            pr_size.weekly(api, log=lambda *_: None)
        clock.now.assert_called_once_with(pr_size.UTC)
        api.merged_since.assert_called_once_with("2026-10-07T07:17:30Z")

    def test_report_names_the_total_and_over_threshold(self):
        report = pr_size.weekly_report(
            {"size/S": 2, "size/M": 1, "size/L": 1, "size/XL": 1, "unlabelled": 0},
            "2026-10-07",
        )
        self.assertIn("**5**", report)
        self.assertIn("(2 over the advisory threshold)", report)


class TruncatedResponse:
    """A response whose body is shorter than its Content-Length."""

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def read(self):
        raise http.client.IncompleteRead(b"partial", 100)


class TransportErrors(unittest.TestCase):
    """The exit-0 advisory contract covers raw transport failures too.

    urllib does not wrap a dropped connection (RemoteDisconnected, raised
    out of getresponse()) or a truncated body (IncompleteRead, raised out
    of resp.read()) in URLError, so request() must catch them itself -
    otherwise one dropped connection turns an advisory run red.
    """

    ENV: ClassVar[dict[str, str]] = {"REPO": "owner/name", "GH_TOKEN": "test-token", "PR_NUMBER": "7"}

    def _run_main(self, mode, urlopen):
        out = io.StringIO()
        with mock.patch.dict(os.environ, self.ENV), \
             mock.patch("urllib.request.urlopen", urlopen), \
             contextlib.redirect_stdout(out):
            code = pr_size.main(["pr_size.py", mode])
        return code, out.getvalue()

    def test_request_wraps_remote_disconnected_as_api_error(self):
        api = pr_size.GitHubApi("test-token", "owner/name")
        dropped = mock.Mock(
            side_effect=http.client.RemoteDisconnected("closed without response")
        )
        with mock.patch("urllib.request.urlopen", dropped), self.assertRaises(pr_size.ApiError):
            api.request("GET", "/repos/owner/name/pulls/7")

    def test_label_mode_exits_0_on_remote_disconnected(self):
        dropped = mock.Mock(
            side_effect=http.client.RemoteDisconnected("closed without response")
        )
        code, out = self._run_main("label", dropped)
        self.assertEqual(code, 0)
        self.assertIn("::warning::pr_size advisory skipped:", out)

    def test_label_mode_exits_0_on_incomplete_read(self):
        code, out = self._run_main("label", mock.Mock(return_value=TruncatedResponse()))
        self.assertEqual(code, 0)
        self.assertIn("::warning::pr_size advisory skipped:", out)

    def test_weekly_mode_exits_0_on_remote_disconnected(self):
        dropped = mock.Mock(
            side_effect=http.client.RemoteDisconnected("closed without response")
        )
        code, out = self._run_main("weekly", dropped)
        self.assertEqual(code, 0)
        self.assertIn("::warning::pr_size advisory skipped:", out)


if __name__ == "__main__":
    unittest.main()
