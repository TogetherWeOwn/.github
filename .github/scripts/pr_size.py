#!/usr/bin/env python3
"""Pull-request size: advisory labels and a required size gate.

Two contracts share this one file:

* label / weekly are advisory only. Their workflows are never required
  checks; any API failure is a warning and an exit code of 0. They exist as
  a visible nudge plus a countable record (the labels) for a weekly tally.
* gate is a REQUIRED check. It fails (exit 1) when the reviewable diff
  exceeds the reviewability budget - more than 400 counted lines or more
  than 20 counted files - so an over-limit pull request fails here instead
  of wasting a review cycle on a refusal (or a superficial review) later.
  It fails closed: if the size cannot be measured, it errors rather than
  passing silently. Pull requests at or above the 1,000-line hard stop
  have no exception: they must be split. Between the gate and the hard
  stop, the only way past it for a genuinely atomic change is the
  `size-exception` label plus an APPROVED review from someone other than
  the author - and even then Devin must still be satisfied via review
  slices (see the STANDARD.md "PR size gate" section). The gate warns
  (posts a warning comment, still passes) from 200 counted lines.

  Why these numbers, not the automated reviewer's ceiling: Devin's limit
  is not documented, and measurements only bracket it (35,226 raw lines
  reviewed vs 47,982 refused), so the gate sits at the evidence-based
  reviewability budget, far below any reviewer ceiling (see the gate
  reusable's threshold comment for the sources).

Size is additions + deletions over the files the pull-request API reports,
excluding lockfiles, generated files and fixtures (see EXCLUDED below; a repo
adds its own generated paths with PR_SIZE_EXCLUDE_EXTRA). A renamed file is
judged by its new path. Binary files report 0 additions/deletions in the API,
so images and other binaries never inflate the count. The gate and its
comments report raw and reviewable (counted) totals separately: the raw
total is every reported line, the reviewable total is after exclusions,
and only the reviewable total is gated. Hiding files in GitHub's display
is not exclusion - the exclusions above are the script's, applied per
repository config, never the viewer's.

Modes (first argument):
  label   Label one pull request and keep one advisory comment when the
          counted size is over the threshold (default: this mode).
  landed Audit an immutable default-branch push range; no PR exception applies.
  weekly  Count pull requests merged in the last 7 days by size label and
          print the tally (also appended to $GITHUB_STEP_SUMMARY when set).
  gate    Required check: exit 1 when the counted size exceeds
          PR_SIZE_GATE_THRESHOLD lines or PR_SIZE_GATE_FILES files
          without a valid `size-exception` (never at or above
          PR_SIZE_HARD_STOP), and keep a failure comment with the split
          procedure. Passing-but-large diffs (at or above
          PR_SIZE_WARN_THRESHOLD lines) keep a warning comment.

Environment contract (every value is a plain string):
  GH_TOKEN               token for the GitHub API (the workflow's GITHUB_TOKEN)
  REPO                   "owner/name"
  PR_NUMBER              label and gate modes: the pull request number
  PR_SIZE_THRESHOLD      label mode: counted lines above which the advisory
                         comment posts (default 400)
  PR_SIZE_GATE_THRESHOLD gate mode: counted lines the gate allows (default 400)
  PR_SIZE_GATE_FILES     gate mode: counted files the gate allows (default 20)
  PR_SIZE_HARD_STOP      gate mode: counted lines where the exception no
                         longer applies (default 1000)
  PR_SIZE_WARN_THRESHOLD gate mode: counted lines from which the passing
                         gate warns (default 200)
  PR_SIZE_EXCLUDE_EXTRA  comma-separated extra exclusion globs for this repo
  GITHUB_EVENT_NAME, GITHUB_EVENT_PATH, GITHUB_REF, GITHUB_SHA
                         landed mode: original push identity
  PR_SIZE_OBJECTS_DIR     landed mode: absolute caller Git object directory
  PR_SIZE_CHECKED_SHA     landed mode: independently resolved checked commit
  GITHUB_API_URL         API base (default https://api.github.com)
  GITHUB_STEP_SUMMARY    optional path the weekly tally is appended to

Stdlib only. This file lives once, here in the org `.github` repository, and
runs unchanged for every adopting repository through the reusable workflows
`.github/workflows/pr-size.yml`, `.github/workflows/pr-size-weekly.yml` and
`.github/workflows/pr-size-gate.yml`: adopters add only the thin caller from
`workflow-templates/pr-size.yml` and never copy this script. Thresholds are
fixed here (SIZES below): size/S <= 100, size/M <= 400, size/L <= 1000
counted lines, size/XL above that.
"""
import fnmatch
import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# Caller-selected runners may still provide Python 3.10, before datetime.UTC.
UTC = timezone(timedelta(0))
MARKER = "<!-- pr-size-advisory -->"
GATE_MARKER = "<!-- pr-size-gate -->"
DEFAULT_THRESHOLD = 400
DEFAULT_GATE_THRESHOLD = 400
DEFAULT_GATE_FILE_THRESHOLD = 20
DEFAULT_HARD_STOP_THRESHOLD = 1000
DEFAULT_WARN_THRESHOLD = 200
EXCEPTION_LABEL = "size-exception"
EXCEPTION_LABEL_COLOR = "5319E7"
# The split procedure for over-gate pull requests, published once in the
# org standard so every repository's gate posts the same procedure.
SPLIT_PROCEDURE_URL = (
    "https://github.com/TogetherWeOwn/.github/blob/main/STANDARD.md#pr-size-gate"
)

# (label suffix, largest counted size with that label, label colour)
SIZES = [
    ("S", 100, "0E8A16"),
    ("M", 400, "FBCA04"),
    ("L", 1000, "D93F0B"),
    ("XL", None, "B60205"),
]
SIZE_LABELS = [f"size/{suffix}" for suffix, _cap, _colour in SIZES]

LOCKFILE_BASENAMES = {
    "package-lock.json",
    "npm-shrinkwrap.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "Cargo.lock",
    "uv.lock",
    "poetry.lock",
    "Pipfile.lock",
    "Gemfile.lock",
    "composer.lock",
    "flake.lock",
    "go.sum",
}

# Globs are matched against the whole path and, for patterns without a slash,
# the basename. `**/` also matches zero directories (see is_excluded).
EXCLUDED_GLOBS = [
    # any remaining lockfile shape not named above
    "*.lock",
    # generated: minified bundles and sourcemaps
    "*.min.js",
    "*.min.css",
    "*.map",
    # generated: test snapshots
    "**/__snapshots__/**",
    "*.snap",
    # generated / vendored trees committed in some repositories
    "**/dist/**",
    "**/vendor/**",
    "**/node_modules/**",
    # fixtures and recorded test data
    "**/fixtures/**",
    "**/__fixtures__/**",
    "**/testdata/**",
    "**/test-data/**",
]


def _glob_variants(pattern):
    """fnmatch has no `**`; expand it to the two shapes it must cover."""
    variants = [pattern]
    if pattern.startswith("**/"):
        variants.append(pattern[3:])
    return variants


def is_excluded(path, extra_globs=()):
    basename = path.rsplit("/", 1)[-1]
    if basename in LOCKFILE_BASENAMES:
        return True
    for pattern in [*EXCLUDED_GLOBS, *extra_globs]:
        for variant in _glob_variants(pattern):
            if fnmatch.fnmatchcase(path, variant):
                return True
            if "/" not in variant and fnmatch.fnmatchcase(basename, variant):
                return True
    return False


def size_label(counted):
    for suffix, cap, _colour in SIZES:
        if cap is None or counted <= cap:
            return f"size/{suffix}"
    raise AssertionError("unreachable: XL has no cap")


def count_files(files, extra_globs=()):
    """files: API file objects. Returns (counted, excluded, counted_files)."""
    counted = 0
    excluded = 0
    counted_files = 0
    for entry in files:
        lines = int(entry.get("additions", 0)) + int(entry.get("deletions", 0))
        if is_excluded(entry.get("filename", ""), extra_globs):
            excluded += lines
        else:
            counted += lines
            counted_files += 1
    return counted, excluded, counted_files


def landed_endpoints(event_name, event, repository, default_branch, ref, run_sha, checked_sha):
    """Validate push identity before reading any caller-owned Git objects.

    The repository and default branch must come from an independent repository
    metadata lookup; checked_sha must be resolved from the checked repository.
    """
    if event_name != "push" or not isinstance(event, dict):
        raise ValueError("landed range requires a push event")
    repo = event.get("repository")
    if (not isinstance(repo, dict) or not isinstance(repository, str)
            or not repository or repo.get("full_name") != repository
            or not isinstance(default_branch, str) or not default_branch
            or repo.get("default_branch") != default_branch
            or ref != f"refs/heads/{default_branch}" or event.get("ref") != ref
            or event.get("deleted") is not False or event.get("created") is not False
            or event.get("forced") is not False):
        raise ValueError("push repository, default ref or event state mismatch")
    before, after = event.get("before"), event.get("after")
    for sha in (before, after, run_sha, checked_sha):
        if (not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha)
                or sha == "0" * 40):
            raise ValueError("invalid landed-range SHA")
    if before == after or after != run_sha or after != checked_sha:
        raise ValueError("landed-range endpoints or head mismatch")
    return before, after


def parse_landed_numstat(data):
    """Parse a complete NUL-delimited Git numstat inventory, including renames."""
    if not isinstance(data, bytes) or (data and not data.endswith(b"\0")):
        raise ValueError("truncated landed-range inventory")
    fields = iter(data.split(b"\0")[:-1])
    files = []
    names = set()
    for record in fields:
        parts = record.split(b"\t", 2)
        if len(parts) != 3:
            raise ValueError("malformed landed-range inventory")
        additions, deletions, name = parts
        if not name:
            try:
                old_name, name = next(fields), next(fields)
            except StopIteration as exc:
                raise ValueError("truncated landed-range rename") from exc
            if not old_name or not name:
                raise ValueError("invalid landed-range rename")
        if additions == b"-" and deletions == b"-":
            added, deleted = 0, 0
        elif re.fullmatch(rb"[0-9]+", additions) and re.fullmatch(rb"[0-9]+", deletions):
            added, deleted = int(additions), int(deletions)
        else:
            raise ValueError("invalid landed-range line counts")
        filename = name.decode("utf-8", "surrogateescape")
        if filename in names:
            raise ValueError("duplicate landed-range filename")
        names.add(filename)
        files.append({"filename": filename, "additions": added, "deletions": deleted})
    return files


def read_landed_files(objects_dir, before, after):
    """Measure immutable objects without loading the caller's repository config."""
    for sha in (before, after):
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == "0" * 40:
            raise ValueError("invalid landed-range SHA")
    if before == after or not os.path.isabs(objects_dir):
        raise ValueError("invalid landed range or object directory")
    with tempfile.TemporaryDirectory(prefix="pr-size-git-") as isolated:
        env = {"PATH": os.defpath, "HOME": isolated, "LC_ALL": "C",
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
               "GIT_ATTR_NOSYSTEM": "1", "GIT_NO_REPLACE_OBJECTS": "1",
               "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}

        def git(*args, object_dir=True):
            command_env = dict(env)
            if object_dir:
                command_env["GIT_OBJECT_DIRECTORY"] = objects_dir
            try:
                result = subprocess.run(
                    ["git", "--git-dir", isolated, *args], env=command_env,
                    capture_output=True, timeout=120,
                    check=True,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise ValueError("unable to verify landed-range Git objects") from exc
            return result.stdout

        git("init", "--bare", "--quiet", isolated, object_dir=False)
        for sha in (before, after):
            if git("cat-file", "-t", sha) != b"commit\n":
                raise ValueError("landed endpoint is not a commit")
        git("merge-base", "--is-ancestor", before, after)
        # Validate reachable object contents, not just the changed-file listing:
        # a missing unchanged blob or parent must not produce a green audit.
        git("fsck", "--full", "--no-reflogs", "--no-dangling", before, after)
        options = ("--no-ext-diff", "--no-textconv", "--no-color", "--find-renames", "-z")
        files = parse_landed_numstat(git("diff", *options, "--numstat", before, after, "--"))
        raw_names = git("diff", *options, "--name-only", before, after, "--")
        if raw_names and not raw_names.endswith(b"\0"):
            raise ValueError("truncated landed-range name inventory")
        names = [name.decode("utf-8", "surrogateescape") for name in raw_names.split(b"\0")[:-1]]
        if names != [entry["filename"] for entry in files]:
            raise ValueError("landed-range inventories disagree")
        return files


def comment_body(counted, excluded, counted_files, threshold):
    files_word = "file" if counted_files == 1 else "files"
    lines = [
        MARKER,
        "## Pull request size (advisory)",
        "",
        (f"This pull request changes **{counted} counted lines** across "
         f"{counted_files} {files_word}, over the {threshold}-line advisory threshold "
         f"({excluded} further lines in lockfiles, generated files and "
         "fixtures are not counted)."),
        "",
        ("Smaller pull requests get faster, more careful review. If this change "
         "can be split into independently mergeable pieces, please consider "
         "splitting it; if it cannot, no action is needed."),
        "",
        "_Advisory only: this comment and the `size/*` label never block a merge._",
    ]
    return "\n".join(lines) + "\n"


def under_body(counted, threshold):
    lines = [
        MARKER,
        "## Pull request size (advisory)",
        "",
        (f"This pull request is back under the {threshold}-line advisory "
         f"threshold ({counted} counted lines). Thank you."),
        "",
        "_Advisory only: this comment and the `size/*` label never block a merge._",
    ]
    return "\n".join(lines) + "\n"


def gate_failure_body(counted, excluded, counted_files,
                      threshold=DEFAULT_GATE_THRESHOLD,
                      file_threshold=DEFAULT_GATE_FILE_THRESHOLD,
                      hard_stop=DEFAULT_HARD_STOP_THRESHOLD):
    files_word = "file" if counted_files == 1 else "files"
    raw = counted + excluded
    lines = [
        GATE_MARKER,
        "## Pull request too large to review (required gate)",
        "",
        (f"This pull request changes **{counted} counted lines** across "
         f"{counted_files} {files_word} (raw diff {raw} lines including "
         f"{excluded} in lockfiles, generated files and fixtures, which "
         f"are not counted), over the {threshold}-line / {file_threshold}-file "
         "gate. Reviewers - automated and human alike - cannot review "
         "diffs this large carefully, so this check fails now instead of "
         "wasting a review cycle on a refusal or a superficial review later."),
        "",
        (f"**Split it.** Follow the split procedure: {SPLIT_PROCEDURE_URL} - "
         "stacked pull requests, refactor-then-change, feature flags for "
         "incomplete features, generated code in its own pull request, or "
         "review-only slices alongside one mergeable pull request (each "
         "slice its own small pull request)."),
        "",
        (f"**Genuinely atomic?** Add the `{EXCEPTION_LABEL}` label and get an "
         "APPROVED review **from someone other than the author**; this gate "
         f"then passes - but only below the {hard_stop}-line hard stop. At "
         "or above the hard stop there is no exception: split it (review "
         "slices count as separate small pull requests). Devin must still "
         "be satisfied via review slices for the over-limit diff even with "
         "the exception."),
    ]
    return "\n".join(lines) + "\n"


def gate_exception_body(counted, threshold):
    lines = [
        GATE_MARKER,
        "## Pull request size gate: exception approved",
        "",
        (f"This pull request changes {counted} counted lines, over the "
         f"{threshold}-line gate, but carries the `{EXCEPTION_LABEL}` label "
         "and an APPROVED review from someone other than the author, so the "
         "gate passes."),
        "",
        ("Devin must still be satisfied via review slices for the "
         "over-limit diff - open the slices before merging."),
    ]
    return "\n".join(lines) + "\n"


def gate_under_body(counted, excluded, threshold, file_threshold):
    lines = [
        GATE_MARKER,
        "## Pull request size gate",
        "",
        (f"This pull request is back under the {threshold}-line / "
         f"{file_threshold}-file gate ({counted} counted lines, raw diff "
         f"{counted + excluded} lines). Thank you."),
    ]
    return "\n".join(lines) + "\n"


def gate_warn_body(counted, excluded, counted_files,
                   threshold=DEFAULT_GATE_THRESHOLD,
                   warn=DEFAULT_WARN_THRESHOLD,
                   file_threshold=DEFAULT_GATE_FILE_THRESHOLD):
    files_word = "file" if counted_files == 1 else "files"
    lines = [
        GATE_MARKER,
        "## Pull request size gate: large but passing (warning)",
        "",
        (f"This pull request changes **{counted} counted lines** across "
         f"{counted_files} {files_word} (raw diff {counted + excluded} "
         f"lines including {excluded} in lockfiles, generated files and "
         f"fixtures, which are not counted) - over the {warn}-line review "
         f"target but under the {threshold}-line / "
         f"{file_threshold}-file gate, so this check passes. "
         "The target is 100-200 lines and 10 files or fewer; smaller pull "
         "requests get faster, more careful review."),
    ]
    return "\n".join(lines) + "\n"


def tally(items):
    """Count search-result items (merged PRs) by their size label."""
    counts = {label: 0 for label in SIZE_LABELS}
    counts["unlabelled"] = 0
    for item in items:
        names = [label.get("name", "") for label in item.get("labels", [])]
        found = [name for name in names if name in counts and name != "unlabelled"]
        if found:
            counts[found[0]] += 1
        else:
            counts["unlabelled"] += 1
    return counts


def weekly_report(counts, since):
    total = sum(counts.values())
    over = counts["size/L"] + counts["size/XL"]
    rows = [
        "## Weekly pull-request size tally",
        "",
        (f"Pull requests merged since {since}: **{total}** "
         f"({over} over the advisory threshold)."),
        "",
        "| Label | Merged |",
        "|---|---|",
    ]
    rows += [f"| `{label}` | {counts[label]} |" for label in SIZE_LABELS]
    rows.append(f"| (no size label) | {counts['unlabelled']} |")
    return "\n".join(rows) + "\n"


class ApiError(Exception):
    pass


class GitHubApi:
    def __init__(self, token, repo, base="https://api.github.com", graphql_url=None):
        self.token = token
        self.repo = repo
        self.base = base.rstrip("/")
        if graphql_url:
            self.graphql_url = graphql_url.rstrip("/")
        elif self.base.endswith("/api/v3"):
            self.graphql_url = f"{self.base[:-3]}/graphql"
        else:
            self.graphql_url = f"{self.base}/graphql"

    def _open_json(self, method, url, label, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Accept", "application/vnd.github+json")
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        if self.token:
            req.add_header("Authorization", f"Bearer {self.token}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raise ApiError(f"{method} {label} -> HTTP {exc.code}") from exc
        # Transport failures are NOT all wrapped in URLError: a dropped
        # connection raises http.client.RemoteDisconnected (an OSError) out
        # of getresponse(), and a truncated body raises
        # http.client.IncompleteRead (an HTTPException) out of resp.read().
        # Catch the full transport family so main() can keep the exit-0
        # advisory contract. OSError also covers URLError and TimeoutError.
        except (http.client.HTTPException, OSError, json.JSONDecodeError) as exc:
            raise ApiError(f"{method} {label} -> {exc}") from exc

    def request(self, method, path, body=None):
        return self._open_json(method, f"{self.base}{path}", path, body=body)

    def graphql(self, query, variables=None):
        payload = self._open_json(
            "POST",
            self.graphql_url,
            "/graphql",
            body={"query": query, "variables": variables or {}},
        )
        if not isinstance(payload, dict):
            raise ApiError("POST /graphql -> malformed GraphQL response")
        errors = payload.get("errors")
        if errors:
            if isinstance(errors, list):
                msgs = [
                    str(err.get("message") or err) if isinstance(err, dict) else str(err)
                    for err in errors
                ]
            else:
                msgs = [str(errors)]
            raise ApiError(f"POST /graphql -> GraphQL error: {'; '.join(msgs)}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise ApiError("POST /graphql -> missing GraphQL data")
        return data

    def paged(self, path):
        items = []
        page = 1
        while True:
            sep = "&" if "?" in path else "?"
            batch = self.request("GET", f"{path}{sep}per_page=100&page={page}")
            if isinstance(batch, dict):  # search API shape
                if "items" not in batch:
                    # A dict without `items` is not a list response at all
                    # (an empty 200 body collapses to `{}` in `request`).
                    # Treat it as an unmeasurable diff, never an empty page:
                    # otherwise the gate would pass on nothing.
                    raise ApiError(f"{path} -> malformed list response")
                batch = batch["items"]
            items.extend(batch)
            if len(batch) < 100:
                return items
            page += 1

    def pr_files(self, number):
        path = f"/repos/{self.repo}/pulls/{number}"

        def snapshot():
            pr = self.request("GET", path)
            if not isinstance(pr, dict):
                raise ApiError("pull request metadata unavailable")
            count = pr.get("changed_files")
            head_info = pr.get("head")
            base_info = pr.get("base")
            if not isinstance(head_info, dict) or not isinstance(base_info, dict):
                raise ApiError("pull request metadata incomplete")
            head = head_info.get("sha")
            base = base_info.get("sha")
            if (type(count) is not int or count < 0
                    or not isinstance(head, str) or not head
                    or not isinstance(base, str) or not base):
                raise ApiError("pull request metadata incomplete")
            return count, head, base

        before = snapshot()
        files = self.paged(f"{path}/files")
        after = snapshot()
        if before != after or len(files) != before[0]:
            raise ApiError("pull request file inventory incomplete or changed during measurement")
        names = set()
        for entry in files:
            if not isinstance(entry, dict):
                raise ApiError("malformed pull request file entry")
            name = entry.get("filename")
            if not isinstance(name, str) or not name or name in names:
                raise ApiError("missing or duplicate pull request filename")
            names.add(name)
            for field in ("additions", "deletions"):
                value = entry.get(field)
                if type(value) is not int or value < 0:
                    raise ApiError(f"invalid pull request file {field}")
        return files

    def pr_labels(self, number):
        pr = self.request("GET", f"/repos/{self.repo}/pulls/{number}")
        return [label.get("name", "") for label in pr.get("labels", [])]

    def pr_author(self, number):
        pr = self.request("GET", f"/repos/{self.repo}/pulls/{number}")
        return (pr.get("user") or {}).get("login", "")

    def pr_head_sha(self, number):
        pr = self.request("GET", f"/repos/{self.repo}/pulls/{number}")
        return (pr.get("head") or {}).get("sha", "")

    def pr_reviews(self, number):
        return self.paged(f"/repos/{self.repo}/pulls/{number}/reviews")

    def pr_review_push_access(self, number):
        """Return PR reviews with GraphQL authorCanPushToRepository metadata."""
        parts = self.repo.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ApiError(f"invalid repository identity {self.repo!r}")
        owner, name = parts
        query = """
        query($owner: String!, $name: String!, $number: Int!, $after: String) {
          repository(owner: $owner, name: $name) {
            pullRequest(number: $number) {
              reviews(first: 100, after: $after) {
                pageInfo {
                  hasNextPage
                  endCursor
                }
                nodes {
                  databaseId
                  author { login }
                  state
                  commit { oid }
                  authorAssociation
                  authorCanPushToRepository
                }
              }
            }
          }
        }
        """
        reviews = []
        after = None
        seen_cursors = set()
        while True:
            data = self.graphql(
                query,
                {"owner": owner, "name": name, "number": int(number), "after": after},
            )
            repo_obj = data.get("repository")
            pr_obj = repo_obj.get("pullRequest") if isinstance(repo_obj, dict) else None
            reviews_obj = pr_obj.get("reviews") if isinstance(pr_obj, dict) else None
            if not isinstance(reviews_obj, dict):
                raise ApiError("POST /graphql -> malformed pull request review data")
            nodes = reviews_obj.get("nodes")
            page_info = reviews_obj.get("pageInfo")
            if not isinstance(nodes, list) or not isinstance(page_info, dict):
                raise ApiError("POST /graphql -> malformed pull request review page")
            for node in nodes:
                if not isinstance(node, dict):
                    raise ApiError("POST /graphql -> malformed review node")
                author = node.get("author")
                commit = node.get("commit")
                reviews.append({
                    "id": node.get("databaseId"),
                    "login": author.get("login") or "" if isinstance(author, dict) else "",
                    "state": node.get("state") or "",
                    "commit_id": commit.get("oid") or "" if isinstance(commit, dict) else "",
                    "author_association": node.get("authorAssociation") or "",
                    "author_can_push": node.get("authorCanPushToRepository") is True,
                })
            has_next = page_info.get("hasNextPage")
            if not isinstance(has_next, bool):
                raise ApiError("POST /graphql -> malformed pageInfo")
            if not has_next:
                return reviews
            end_cursor = page_info.get("endCursor")
            if (not isinstance(end_cursor, str) or not end_cursor
                    or end_cursor in seen_cursors):
                raise ApiError("POST /graphql -> invalid or repeated GraphQL cursor")
            seen_cursors.add(end_cursor)
            after = end_cursor

    def permission_level(self, username):
        """The user's permission on this repository ('admin', 'write', ...).

        Association alone is not authorization - an organization MEMBER can
        hold only read access to this repository. Only a reviewer who can
        write, maintain or administer the repository may grant the size
        exception.
        """
        data = self.request(
            "GET", f"/repos/{self.repo}/collaborators/{username}/permission"
        )
        return (data.get("permission") or "none") if isinstance(data, dict) else "none"

    def ensure_named_label(self, name, colour, description):
        try:
            self.request(
                "POST",
                f"/repos/{self.repo}/labels",
                {"name": name, "color": colour, "description": description},
            )
        except ApiError as exc:
            if "HTTP 422" not in str(exc):  # 422: label already exists
                raise

    def ensure_label(self, name):
        suffix, _cap, colour = next(
            row for row in SIZES if f"size/{row[0]}" == name
        )
        description = f"Pull request size: {suffix} (advisory, counted lines)"
        self.ensure_named_label(name, colour, description)

    def add_label(self, number, name):
        self.request(
            "POST", f"/repos/{self.repo}/issues/{number}/labels", {"labels": [name]}
        )

    def remove_label(self, number, name):
        quoted = urllib.parse.quote(name, safe="")
        self.request("DELETE", f"/repos/{self.repo}/issues/{number}/labels/{quoted}")

    def find_marker_comment(self, number, marker=MARKER):
        for comment in self.paged(f"/repos/{self.repo}/issues/{number}/comments"):
            user = comment.get("user") or {}
            if (user.get("login") == "github-actions[bot]"
                    and user.get("type") == "Bot"
                    and marker in (comment.get("body") or "")):
                return comment
        return None

    def upsert_comment(self, number, body, marker=MARKER):
        existing = self.find_marker_comment(number, marker)
        if existing is not None:
            if (existing.get("body") or "") != body:
                self.request(
                    "PATCH",
                    f"/repos/{self.repo}/issues/comments/{existing['id']}",
                    {"body": body},
                )
            return "updated"
        self.request(
            "POST", f"/repos/{self.repo}/issues/{number}/comments", {"body": body}
        )
        return "created"

    def merged_since(self, since):
        query = urllib.parse.quote(f"repo:{self.repo} is:pr is:merged merged:>={since}")
        return self.paged(f"/search/issues?q={query}")


def label_pr(api, number, threshold, extra_globs, log=print):
    files = api.pr_files(number)
    counted, excluded, counted_files = count_files(files, extra_globs)
    label = size_label(counted)
    log(
        f"PR #{number}: {counted} counted lines ({counted_files} files), "
        f"{excluded} excluded lines -> {label}"
    )
    api.ensure_label(label)
    current = api.pr_labels(number)
    for stale in SIZE_LABELS:
        if stale != label and stale in current:
            api.remove_label(number, stale)
    if label not in current:
        api.add_label(number, label)
    if counted > threshold:
        api.upsert_comment(
            number, comment_body(counted, excluded, counted_files, threshold)
        )
    elif api.find_marker_comment(number) is not None:
        api.upsert_comment(number, under_body(counted, threshold))
    return label, counted


def weekly_since(now):
    """Start of the weekly window: a true 7 days before `now` (UTC).

    A date-only value would be searched as `merged:>=YYYY-MM-DD` (midnight),
    so a Monday 07:17 run would cover 7 days + 7 hours and the next run
    would recount that morning's merges. Keep the full timestamp.
    """
    return (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")


def weekly(api, log=print):
    since = weekly_since(datetime.now(UTC))
    report = weekly_report(tally(api.merged_since(since)), since)
    log(report)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write(report)
    return report


def approved_by_non_author(reviews, author, head_sha, permission_of,
                           fallback_push_access=None, log=None):
    """Whether some non-author approves the pull request at `head_sha`.

    Reviews arrive chronologically. COMMENTED and PENDING reviews do not
    change a reviewer's standing (GitHub still counts an approver who
    later comments as approving); APPROVED, CHANGES_REQUESTED and
    DISMISSED do, so only the latest such state per user counts. The
    standing approval must also be on the current head - an approval of
    an older head never unlocks a newly pushed diff - and from a
    reviewer with approve weight (OWNER, MEMBER or COLLABORATOR) who can
    write, maintain or administer this repository: association is not
    authorization, since a read-only organization member reports MEMBER
    but cannot grant the exception. `permission_of` maps a login to its
    repository permission; when collaborator lookup fails with HTTP 403
    (as with default workflow GITHUB_TOKEN), `fallback_push_access` can
    verify GraphQL `authorCanPushToRepository` on that exact review.
    Other lookup failures fail closed with a warning. An approval by the
    pull request's own author never qualifies.
    """
    latest = {}
    for review in reviews:
        login = (review.get("user") or {}).get("login", "")
        state = review.get("state", "")
        if login and state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            latest[login] = review

    gql_state = {"loaded": False, "latest": {}, "error": None}

    def graphql_latest():
        if not gql_state["loaded"]:
            gql_state["loaded"] = True
            try:
                raw_reviews = fallback_push_access()
            except ApiError as exc:
                gql_state["error"] = exc
            else:
                latest_gql = {}
                for grev in raw_reviews:
                    g_login = grev.get("login") or ""
                    g_state = grev.get("state") or ""
                    if g_login and g_state in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                        latest_gql[g_login.casefold()] = grev
                gql_state["latest"] = latest_gql
        if gql_state["error"] is not None:
            raise gql_state["error"]
        return gql_state["latest"]

    def authorized(login, review):
        try:
            return permission_of(login) in ("admin", "maintain", "write")
        except ApiError as exc:
            if "HTTP 403" in str(exc) and fallback_push_access is not None:
                try:
                    gql_reviews = graphql_latest()
                except ApiError as gql_exc:
                    if log is not None:
                        log(
                            f"::warning::pr_size gate: could not verify repository "
                            f"permission for reviewer {login!r} "
                            f"(REST: {exc}; GraphQL: {gql_exc})"
                        )
                    return False
                g_rev = gql_reviews.get(login.casefold())
                if g_rev is None:
                    return False
                rev_id = review.get("id")
                if type(rev_id) is int and g_rev.get("id") != rev_id:
                    return False
                if (g_rev.get("state") == "APPROVED"
                        and g_rev.get("commit_id") == head_sha
                        and g_rev.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")
                        and g_rev.get("author_can_push") is True):
                    if log is not None:
                        log(
                            f"pr_size gate: collaborator permission lookup returned "
                            f"HTTP 403; verified push access for reviewer {login!r} via GraphQL"
                        )
                    return True
                return False
            if log is not None:
                log(
                    f"::warning::pr_size gate: could not verify repository "
                    f"permission for reviewer {login!r}: {exc}"
                )
            return False

    return any(
        review.get("state") == "APPROVED"
        and review.get("commit_id") == head_sha
        and review.get("author_association") in ("OWNER", "MEMBER", "COLLABORATOR")
        and authorized(login, review)
        for login, review in latest.items()
        if login != author
    )


def _comment_best_effort(api, number, body, log, existing_only=False):
    """Post a passing-path comment; lookup/write failures must not fail the gate.

    The gate has already measured the diff, so the run passes either way:
    a fork PR's read-only token cannot write the warning comment, and that
    must not turn a within-limits fork PR red. Measurement failures stay
    fatal; only the advisory comment is best-effort.
    """
    try:
        if existing_only and api.find_marker_comment(number, GATE_MARKER) is None:
            return
        api.upsert_comment(number, body, GATE_MARKER)
    except ApiError as exc:
        log(f"::warning::pr_size gate: could not post comment ({exc}); gate still passes")


def gate_pr(api, number, threshold, extra_globs,
            file_threshold=DEFAULT_GATE_FILE_THRESHOLD,
            hard_stop=DEFAULT_HARD_STOP_THRESHOLD,
            warn=DEFAULT_WARN_THRESHOLD, log=print):
    """Required size gate for one pull request. True when it may merge.

    Passes when the counted size is within the line and file thresholds
    (with a warning comment at or above the warn line count), or over them
    with a valid `size-exception` below the hard stop. At or above the
    hard stop no exception applies. Otherwise posts the split-procedure
    comment and returns False; the caller exits 1. ApiError propagates:
    the gate fails closed.
    """
    files = api.pr_files(number)
    counted, excluded, counted_files = count_files(files, extra_globs)
    log(
        f"PR #{number}: {counted} counted lines ({counted_files} files), "
        f"raw diff {counted + excluded} lines ({excluded} excluded), gate "
        f"{threshold} lines / {file_threshold} files, hard stop {hard_stop}, "
        f"warn from {warn}"
    )
    if counted <= threshold and counted_files <= file_threshold:
        if counted >= warn:
            log(
                f"::warning::pr_size gate: {counted} counted lines is over "
                f"the {warn}-line review target (gate {threshold} lines / "
                f"{file_threshold} files); passing with a warning."
            )
            _comment_best_effort(
                api,
                number,
                gate_warn_body(
                    counted, excluded, counted_files, threshold, warn, file_threshold
                ),
                log,
            )
        else:
            _comment_best_effort(
                api,
                number,
                gate_under_body(counted, excluded, threshold, file_threshold),
                log,
                existing_only=True,
            )
        return True
    fail_body = gate_failure_body(
        counted, excluded, counted_files, threshold, file_threshold, hard_stop
    )
    if counted >= hard_stop:
        log(
            f"PR #{number}: {counted} counted lines at or above the "
            f"{hard_stop}-line hard stop; {EXCEPTION_LABEL} does not apply"
        )
        api.upsert_comment(number, fail_body, GATE_MARKER)
        return False
    labels = api.pr_labels(number)
    if EXCEPTION_LABEL not in labels:
        api.ensure_named_label(
            EXCEPTION_LABEL,
            EXCEPTION_LABEL_COLOR,
            "Exception to the required PR size gate: needs an APPROVED review "
            "from someone other than the author",
        )
    fallback = getattr(api, "pr_review_push_access", None)
    exception = EXCEPTION_LABEL in labels and approved_by_non_author(
        api.pr_reviews(number),
        api.pr_author(number),
        api.pr_head_sha(number),
        api.permission_level,
        fallback_push_access=(lambda: fallback(number)) if callable(fallback) else None,
        log=log,
    )
    if exception:
        log(f"PR #{number}: {EXCEPTION_LABEL} approved by a non-author; gate passes")
        _comment_best_effort(api, number, gate_exception_body(counted, threshold), log)
        return True
    api.upsert_comment(number, fail_body, GATE_MARKER)
    return False


def gate_landed(files, extra_globs, threshold=DEFAULT_GATE_THRESHOLD,
                file_threshold=DEFAULT_GATE_FILE_THRESHOLD,
                hard_stop=DEFAULT_HARD_STOP_THRESHOLD,
                warn=DEFAULT_WARN_THRESHOLD, log=print):
    """Audit a landed range without inheriting any pull-request exception."""
    counted, excluded, counted_files = count_files(files, extra_globs)
    log(f"Landed range: {counted} counted lines ({counted_files} files), "
        f"raw diff {counted + excluded} lines ({excluded} excluded)")
    for entry in files:
        if is_excluded(entry["filename"], extra_globs):
            log(f"Excluded: {entry['filename']!r}")
    if counted > threshold or counted_files > file_threshold or counted >= hard_stop:
        log("::error::pr_size landed range exceeds the budget; no PR exception applies")
        return False
    if counted >= warn:
        log(f"::warning::pr_size landed range reaches the {warn}-line review target")
    return True


def _extra_globs():
    return [
        glob.strip()
        for glob in os.environ.get("PR_SIZE_EXCLUDE_EXTRA", "").split(",")
        if glob.strip()
    ]


def main(argv):
    mode = argv[1] if len(argv) > 1 else "label"
    repo = os.environ.get("REPO", "")
    api = GitHubApi(
        os.environ.get("GH_TOKEN", ""),
        repo,
        os.environ.get("GITHUB_API_URL", "https://api.github.com"),
        os.environ.get("GITHUB_GRAPHQL_URL") or None,
    )
    if mode == "landed":
        try:
            if not repo or not re.fullmatch(r"[^/\s]+/[^/\s]+", repo):
                raise ValueError("invalid repository identity")
            metadata = api.request("GET", f"/repos/{repo}")
            if not isinstance(metadata, dict) or metadata.get("full_name") != repo:
                raise ValueError("repository metadata mismatch")
            with open(os.environ["GITHUB_EVENT_PATH"], encoding="utf-8") as handle:
                event = json.load(handle)
            before, after = landed_endpoints(
                os.environ["GITHUB_EVENT_NAME"], event, repo,
                metadata.get("default_branch"), os.environ["GITHUB_REF"],
                os.environ["GITHUB_SHA"], os.environ["PR_SIZE_CHECKED_SHA"],
            )
            files = read_landed_files(os.environ["PR_SIZE_OBJECTS_DIR"], before, after)
            print(f"Landed range: {before} -> {after}")
            ok = gate_landed(
                files, _extra_globs(),
                int(os.environ.get("PR_SIZE_GATE_THRESHOLD", DEFAULT_GATE_THRESHOLD)),
                int(os.environ.get("PR_SIZE_GATE_FILES", DEFAULT_GATE_FILE_THRESHOLD)),
                int(os.environ.get("PR_SIZE_HARD_STOP", DEFAULT_HARD_STOP_THRESHOLD)),
                int(os.environ.get("PR_SIZE_WARN_THRESHOLD", DEFAULT_WARN_THRESHOLD)),
            )
            return 0 if ok else 1
        except (ApiError, KeyError, ValueError, OSError) as exc:
            print(f"::error::pr_size landed range could not be verified: {exc}")
            return 1
    if mode == "gate":
        # The gate is a required check and fails CLOSED: an unmeasurable
        # size or a failed API call is an error, never a silent pass.
        try:
            threshold = int(os.environ.get("PR_SIZE_GATE_THRESHOLD", DEFAULT_GATE_THRESHOLD))
            file_threshold = int(os.environ.get("PR_SIZE_GATE_FILES", DEFAULT_GATE_FILE_THRESHOLD))
            hard_stop = int(os.environ.get("PR_SIZE_HARD_STOP", DEFAULT_HARD_STOP_THRESHOLD))
            warn = int(os.environ.get("PR_SIZE_WARN_THRESHOLD", DEFAULT_WARN_THRESHOLD))
            ok = gate_pr(
                api, int(os.environ["PR_NUMBER"]), threshold, _extra_globs(),
                file_threshold, hard_stop, warn,
            )
        except (ApiError, KeyError, ValueError) as exc:
            print(f"::error::pr_size gate could not verify size: {exc}")
            return 1
        if not ok:
            print(f"::error::pr_size gate: diff over {threshold} counted lines / "
                  f"{file_threshold} files without a {EXCEPTION_LABEL} exception, "
                  "or at/above the hard stop; see above.")
            return 1
        return 0
    try:
        if mode == "weekly":
            weekly(api)
        elif mode == "label":
            threshold = int(os.environ.get("PR_SIZE_THRESHOLD", DEFAULT_THRESHOLD))
            label_pr(api, int(os.environ["PR_NUMBER"]), threshold, _extra_globs())
        else:
            print(f"::warning::pr_size: unknown mode {mode!r}; nothing done.")
    except (ApiError, KeyError, ValueError) as exc:
        # Advisory only: a labelling failure must never turn a run red.
        print(f"::warning::pr_size advisory skipped: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
