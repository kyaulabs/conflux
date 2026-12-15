"""Release orchestration checks: local synthetic Git history and mocked GitHub."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("conflux_release", REPO / ".github/scripts/release.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
MERGE, HEAD, BASE = "a" * 40, "b" * 40, "c" * 40
REPOSITORY = "kyaulabs/conflux"


def release_record():
    return {"version": "0.1.0", "sha": MERGE, "head_sha": HEAD, "previous": None, "pr": 7,
            "provenance": {"version": "0.1.0", "develop_sha": BASE, "mixing_evidence": "docs/mixing.md"}}


def pull_request():
    return {"number": 7, "merged": True, "draft": False, "merge_commit_sha": MERGE,
        "user": {"login": "kyaulabs-bot"}, "merged_by": {"login": "kyaulabs-bot"},
        "merged_at": "2026-01-02T12:05:00Z",
        "head": {"ref": "release/0.1.0", "sha": HEAD, "repo": {"full_name": REPOSITORY}},
        # Deliberately mutable/current base SHA, not the immutable first parent.
        "base": {"ref": "main", "sha": MERGE, "repo": {"full_name": REPOSITORY}}}


def approval(head=HEAD):
    return {"user": {"login": "kyau"}, "state": "APPROVED", "commit_id": head,
            "submitted_at": "2026-01-02T12:04:00Z", "body": "✔️ Approved by: @kyau"}


def merged_release_api(pr, reviews=None, unsigned=None, non_pgp=None, wrong_author=None, wrong_committer=None):
    def api(path, **_):
        if path == "pulls/7":
            return pr
        if path == "pulls/7/reviews?per_page=100&page=1":
            return [approval(pr["head"]["sha"])] if reviews is None else reviews
        sha = path.removeprefix("commits/")
        assert path.startswith("commits/")
        author = {"login": "other" if sha == wrong_author else "kyau"}
        committer = {"login": "other" if sha == wrong_committer else "kyau"}
        signature = "-----BEGIN SSH SIGNATURE-----" if sha == non_pgp else "-----BEGIN PGP SIGNATURE-----"
        return {"sha": sha, "author": author, "committer": committer,
                "commit": {"verification": {"verified": sha != unsigned, "signature": signature}}}
    return api


def successful_run():
    return {"id": 42, "path": release.WORKFLOW, "status": "completed", "conclusion": "success",
        "event": "pull_request", "head_sha": MERGE, "head_branch": "release/0.1.0",
        "repository": {"full_name": REPOSITORY}, "head_repository": {"full_name": REPOSITORY},
        "pull_requests": [{"number": 7}]}


def jobs():
    return [{"name": name, "status": "completed", "conclusion": "success"} for name in
            ("validate", "publish", "verify / linux", "verify / coverage", "verify / release-tools")]


class ReleaseUnitTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": REPOSITORY, "GITHUB_TOKEN": "fixture-default",
                                    "GH_TOKEN": "fixture-bot"}).start()
        for name in ("run", "git", "api"):
            mock.patch.object(release, name, side_effect=AssertionError("Unexpected external " + name)).start()

    def test_numeric_versions_and_global_highest_tag_guard(self):
        self.assertEqual(release.version("0.1.0"), (0, 1, 0))
        for value in (None, "v0.1.0", "01.0.0", "1.2.3-rc1", "1.2", "release/1.2.3"):
            with self.subTest(value=value), self.assertRaises(ValueError): release.version(value)
        with mock.patch.object(release, "numeric_tags", return_value=["0.1.0", "2.0.0"]), \
             mock.patch.object(release, "recommend") as recommendation:
            with self.assertRaisesRegex(ValueError, "higher numeric"): release.floor("1.0.0", HEAD)
            recommendation.assert_not_called()
        with mock.patch.object(release, "numeric_tags", return_value=["0.1.0"]), \
             mock.patch.object(release, "git", return_value=HEAD):
            with self.assertRaisesRegex(ValueError, "another commit"):
                release.floor("0.1.0", BASE, existing_sha=MERGE)

    def test_first_stable_version_is_one_zero_zero(self):
        with mock.patch.object(release, "numeric_tags", return_value=["0.1.0"]), \
             mock.patch.object(release, "recommend", return_value="0.2.0"):
            self.assertEqual(release.floor("1.0.0", HEAD), "0.1.0")
            with self.assertRaisesRegex(ValueError, "first stable"):
                release.floor("1.1.0", HEAD)

    def test_resolve_exact_verified_merge_head_without_mutable_base_sha_assumption(self):
        def git(*args):
            if args[:3] == ("rev-list", "--parents", "-n"): return f"{MERGE} {BASE} {HEAD}"
            if args[0] == "rev-list": return HEAD
            if args[0] == "rev-parse": return "d" * 40
            return ""
        api = merged_release_api(pull_request())
        with mock.patch.object(release, "api", side_effect=api), mock.patch.object(release, "git", side_effect=git), \
             mock.patch.object(release, "validate_tree", return_value=(None, release_record()["provenance"])):
            self.assertEqual(release.resolve(7), release_record())
        for parent_line in (f"{MERGE} {HEAD}", f"{MERGE} {BASE} {'e' * 40}", f"{MERGE} {BASE} {HEAD} {'f' * 40}"):
            with self.subTest(parents=parent_line), mock.patch.object(release, "api", side_effect=api), \
                 mock.patch.object(release, "git", side_effect=lambda *a: parent_line if a[0] == "rev-list" else ""):
                with self.assertRaisesRegex(ValueError, "two-parent"): release.resolve(7)

    def test_resolve_rejects_fork_nonrelease_and_unverified_merge(self):
        for change in ("fork", "branch", "unmerged", "unverified"):
            with self.subTest(change=change):
                pr = pull_request()
                if change == "fork": pr["head"]["repo"]["full_name"] = "outside/conflux"
                elif change == "branch": pr["head"]["ref"] = "feat/feature"
                elif change == "unmerged": pr["merged"] = False
                def api(path, **_):
                    return pr if path == "pulls/7" else {"sha": MERGE, "commit": {"verification": {"verified": False}}}
                with mock.patch.object(release, "api", side_effect=api), \
                     mock.patch.object(release, "git", side_effect=lambda *a: f"{MERGE} {BASE} {HEAD}" if a[0] == "rev-list" else ""):
                    with self.assertRaises(ValueError): release.resolve(7)

    def test_release_requires_bot_signed_preparation_and_exact_premerge_approval(self):
        setup_commit = "f" * 40

        def git(*args):
            if args[:3] == ("rev-list", "--parents", "-n"):
                return f"{MERGE} {BASE} {HEAD}"
            if args[0] == "rev-list":
                self.assertEqual(args[1:], (f"{BASE}..{HEAD}",))
                return f"{HEAD}\n{setup_commit}"
            if args[0] == "rev-parse":
                return "d" * 40
            return ""

        tests = [
            ("foreign opener", {"user": {"login": "another-account"}}, {}, "opened and merged"),
            ("foreign merger", {"merged_by": {"login": "another-account"}}, {}, "opened and merged"),
            ("unsigned intermediate commit", {}, {"unsigned": setup_commit}, "signed by kyau"),
            ("wrong head author", {}, {"wrong_author": HEAD}, "signed by kyau"),
            ("wrong head committer", {}, {"wrong_committer": HEAD}, "signed by kyau"),
            ("non-GPG signature", {}, {"non_pgp": HEAD}, "signed by kyau"),
            ("missing review", {}, {"reviews": []}, "exact release head"),
            ("stale reviewed commit", {}, {"reviews": [approval(BASE)]}, "exact release head"),
            ("foreign reviewer", {}, {"reviews": [{**approval(), "user": {"login": "not-kyau"}}]}, "exact release head"),
            ("missing approval wording", {}, {"reviews": [{**approval(), "body": "Looks good"}]}, "exact release head"),
            ("approval after merge", {}, {"reviews": [{**approval(), "submitted_at": "2026-01-02T12:06:00Z"}]},
             "exact release head"),
            ("review dismissed", {}, {"reviews": [{**approval(), "state": "DISMISSED"}]}, "exact release head"),
            ("later request for changes", {}, {"reviews": [approval(),
                {**approval(), "state": "CHANGES_REQUESTED", "submitted_at": "2026-01-02T12:04:30Z"}]}, "exact release head"),
        ]
        with mock.patch.object(release, "git", side_effect=git), \
             mock.patch.object(release, "validate_tree", return_value=(None, release_record()["provenance"])):
            for name, fields, controls, error in tests:
                pr = {**pull_request(), **fields}
                with self.subTest(name=name), mock.patch.object(release, "api", side_effect=merged_release_api(pr, **controls)):
                    with self.assertRaisesRegex(ValueError, error):
                        release.resolve(7)
            approved = approval()
            comments = [{**approved, "state": "COMMENTED", "submitted_at": "2026-01-02T12:04:45Z"},
                        {**approved, "state": "CHANGES_REQUESTED", "submitted_at": "2026-01-02T12:06:00Z"}]
            with mock.patch.object(release, "api", side_effect=merged_release_api(pull_request(), [approved, *comments])) as api:
                self.assertEqual(release.resolve(7, token="GH_TOKEN"), release_record())
                self.assertTrue(all(item.kwargs["token"] == "GH_TOKEN" for item in api.call_args_list))

    def test_release_pr_build_checks_signed_preparation_before_review(self):
        def git(*args):
            if args == ("rev-parse", "HEAD"):
                return HEAD
            if args == ("rev-list", f"{BASE}..{HEAD}"):
                return HEAD
            self.assertEqual(args, ("fetch", "origin", "main", "develop", "--tags"))
            return ""

        event = {"pull_request": pull_request()}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "event.json"
            path.write_text(json.dumps(event))
            with mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(path)}), \
                 mock.patch.object(release, "git", side_effect=git), \
                 mock.patch.object(release, "validate_tree", return_value=(None, release_record()["provenance"])):
                with mock.patch.object(release, "api", side_effect=merged_release_api(event["pull_request"], reviews=[])) as api:
                    self.assertIsNone(release.check_pr())
                    api.assert_called_once_with(f"commits/{HEAD}", token="GITHUB_TOKEN")
                with mock.patch.object(release, "api", side_effect=merged_release_api(event["pull_request"], unsigned=HEAD)):
                    with self.assertRaisesRegex(ValueError, "signed by kyau"):
                        release.check_pr()
                event["pull_request"]["user"] = {"login": "other"}
                path.write_text(json.dumps(event))
                with self.assertRaisesRegex(ValueError, "opened by kyaulabs-bot"):
                    release.check_pr()

    def test_publish_missing_token_moving_tag_and_foreign_notes_fail_without_writes(self):
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": ""}):
            with self.assertRaisesRegex(ValueError, "GITHUB_TOKEN"): release.publish(release_record())
        with mock.patch.object(release, "notes", return_value="approved notes"), \
             mock.patch.object(release, "remote_tag", return_value=HEAD):
            with self.assertRaisesRegex(ValueError, "move"): release.publish(release_record())
        bad = {"tag_name": "v0.1.0", "draft": False, "prerelease": True, "name": "CONFLUX v0.1.0", "body": "foreign notes"}
        with mock.patch.object(release, "notes", return_value="approved notes"), \
             mock.patch.object(release, "remote_tag", return_value=MERGE), \
             mock.patch.object(release, "api", return_value=bad) as api:
            with self.assertRaisesRegex(ValueError, "notes differ"): release.publish(release_record())
            self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in api.call_args_list))

    def test_publish_is_idempotent_and_only_creates_tag_and_release(self):
        published = {"tag_name": "v0.1.0", "draft": False, "prerelease": True,
                     "name": "CONFLUX v0.1.0", "body": "approved notes\r\n"}
        exists = {"tag": False, "release": False}
        def api(path, **kwargs):
            if path == "git/refs":
                self.assertEqual(kwargs, {"method": "POST", "ref": "refs/tags/v0.1.0", "sha": MERGE})
                exists["tag"] = True; return {}
            self.assertEqual(path, "releases/tags/v0.1.0")
            return published if exists["release"] else None
        def command(*args, **kwargs):
            self.assertEqual(args[:4], ("gh", "release", "create", "v0.1.0"))
            self.assertIn("--prerelease", args)
            self.assertIn("--latest=false", args)
            self.assertEqual(kwargs["env"]["GH_TOKEN"], "fixture-default")
            exists["release"] = True
            return ""
        with mock.patch.object(release, "notes", return_value="approved notes"), \
             mock.patch.object(release, "remote_tag", side_effect=lambda *_a, **_k: MERGE if exists["tag"] else None), \
             mock.patch.object(release, "api", side_effect=api) as calls, \
             mock.patch.object(release, "run", side_effect=command) as commands:
            release.publish(release_record()); release.publish(release_record())
            self.assertEqual(commands.call_count, 1)
            self.assertEqual(sum(c.args == ("git/refs",) for c in calls.call_args_list), 1)

    def test_publication_and_retries_check_the_numeric_release_channel(self):
        for target, preview in (("0.2.0", True), ("1.0.0", False)):
            record = dict(release_record(), version=target)
            published = {"tag_name": "v" + target, "name": "CONFLUX v" + target,
                         "draft": False, "prerelease": preview, "body": "notes"}
            with self.subTest(version=target), mock.patch.object(release, "notes", return_value="notes"), \
                 mock.patch.object(release, "remote_tag", return_value=MERGE), \
                 mock.patch.object(release, "api", side_effect=[None, published, dict(published, prerelease=not preview)]), \
                 mock.patch.object(release, "run") as command:
                release.publish(record)
                self.assertEqual("--prerelease" in command.call_args.args, preview)
                self.assertEqual("--latest=false" in command.call_args.args, preview)
                with self.assertRaisesRegex(ValueError, "prerelease status"):
                    release.verify_publication(record, token="GH_TOKEN", expected_body="notes")
                command.assert_called_once()

    def test_failed_api_write_cannot_claim_publication(self):
        with mock.patch.object(release, "notes", return_value="approved notes"), \
             mock.patch.object(release, "remote_tag", return_value=None), \
             mock.patch.object(release, "api", side_effect=subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 403")):
            with self.assertRaisesRegex(ValueError, "Tag creation failed"): release.publish(release_record())

    def run_api(self, workflow, job_rows=None, fallback=None):
        def api(path, **kwargs):
            self.assertEqual(kwargs.get("token"), "GH_TOKEN")
            if path == "actions/runs/42": return workflow
            if path.startswith("actions/runs/42/jobs?"): return {"jobs": jobs() if job_rows is None else job_rows}
            if path.startswith("commits/"): return fallback or []
            if path == "pulls/7": return pull_request()
            raise AssertionError(path)
        return api

    def test_release_run_requires_exact_workflow_repo_event_and_successful_jobs(self):
        with mock.patch.object(release, "api", side_effect=self.run_api(successful_run())), \
             mock.patch.object(release, "resolve", return_value=release_record()) as resolve:
            self.assertEqual(release.release_from_run(42), release_record())
            resolve.assert_called_once_with(7, token="GH_TOKEN")
        for key, bad in (("path", ".github/workflows/build.yml"), ("event", "push"), ("conclusion", "failure")):
            row = successful_run(); row[key] = bad
            with self.subTest(key=key), mock.patch.object(release, "api", side_effect=self.run_api(row)):
                with self.assertRaises(ValueError): release.release_from_run(42)
        for change in ("fork", "tag_dispatch", "skipped_publish", "missing_coverage"):
            row = successful_run(); job_rows = jobs()
            if change == "fork": row["head_repository"]["full_name"] = "outside/conflux"
            elif change == "tag_dispatch": row.update(event="workflow_dispatch", head_branch="v0.1.0")
            elif change == "skipped_publish": job_rows[1]["conclusion"] = "skipped"
            else: job_rows = [j for j in job_rows if j["name"] != "verify / coverage"]
            with self.subTest(change=change), mock.patch.object(release, "api", side_effect=self.run_api(row, job_rows)):
                with self.assertRaises(ValueError): release.release_from_run(42)

    def test_backmerge_ignores_pr_close_when_all_release_jobs_were_skipped(self):
        workflow = successful_run()
        workflow["head_branch"] = "feat/closed-without-release"
        skipped = [{**job, "conclusion": "skipped"} for job in jobs()]
        for job_rows in (skipped, skipped[:1]):
            with self.subTest(job_rows=len(job_rows)), \
                 mock.patch.object(release, "api", side_effect=self.run_api(workflow, job_rows)) as api, \
                 mock.patch.object(release, "run", return_value='{"login":"kyaulabs-bot"}'), \
                 mock.patch.object(release, "verify_publication") as publication:
                self.assertIsNone(release.backmerge(42))
                self.assertEqual(api.call_count, 2)
                self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in api.call_args_list))
                publication.assert_not_called()

    def test_run_fallback_accepts_actual_head_sha_shape_but_not_other_branch_or_latest_main(self):
        row = successful_run(); row["pull_requests"] = []
        with mock.patch.object(release, "api", side_effect=self.run_api(row, fallback=[{"number": 7}])), \
             mock.patch.object(release, "resolve", return_value=release_record()):
            self.assertEqual(release.release_from_run(42)["sha"], MERGE)
        # Real GitHub closed-PR runs can have no pull_requests links and retain
        # the source head SHA rather than merge SHA. Association plus exact
        # release branch/head and strict resolve remain mandatory.
        row["head_sha"] = HEAD
        with mock.patch.object(release, "api", side_effect=self.run_api(row, fallback=[{"number": 7}])), \
             mock.patch.object(release, "resolve", return_value=release_record()):
            self.assertEqual(release.release_from_run(42)["sha"], MERGE)
        row["head_branch"] = "unrelated"
        with mock.patch.object(release, "api", side_effect=self.run_api(row, fallback=[{"number": 7}])):
            with self.assertRaisesRegex(ValueError, "exact merged"): release.release_from_run(42)

    def test_backmerge_bot_current_main_and_one_matching_pr_no_commits(self):
        record = release_record(); marker = f"<!-- conflux-backmerge:v0.1.0 sha={MERGE} -->"
        pr = {"number": 12, "state": "open", "body": marker, "user": {"login": "kyaulabs-bot"},
              "head": {"ref": "main", "sha": MERGE, "repo": {"full_name": REPOSITORY}},
              "base": {"ref": "develop", "repo": {"full_name": REPOSITORY}}}
        with mock.patch.object(release, "run", return_value='{"login":"kyaulabs-bot"}'), \
             mock.patch.object(release, "release_from_run", return_value=record), \
             mock.patch.object(release, "verify_publication"), mock.patch.object(release, "git", return_value=MERGE) as git, \
             mock.patch.object(release, "backmerge_body", return_value=("body " + marker, marker)), \
             mock.patch.object(release, "pages", return_value=[pr]):
            self.assertEqual(release.backmerge(42), 12)
            git.assert_called_once_with("rev-parse", "origin/main")
        for change in ("wrong_bot", "moved_main", "foreign_pr", "duplicate"):
            current = copy.deepcopy(pr)
            if change == "foreign_pr": current["user"]["login"] = "other"
            with self.subTest(change=change), \
                 mock.patch.object(release, "run", return_value=json.dumps({"login": "kyau" if change == "wrong_bot" else "kyaulabs-bot"})), \
                 mock.patch.object(release, "release_from_run", return_value=record), \
                 mock.patch.object(release, "verify_publication"), \
                 mock.patch.object(release, "git", return_value=HEAD if change == "moved_main" else MERGE), \
                 mock.patch.object(release, "backmerge_body", return_value=("body", marker)), \
                 mock.patch.object(release, "pages", return_value=[current, current] if change == "duplicate" else [current]):
                with self.assertRaises(ValueError): release.backmerge(42)
        with mock.patch.dict(os.environ, {"GH_TOKEN": ""}):
            with self.assertRaisesRegex(ValueError, "GH_TOKEN"): release.backmerge(42)

    def test_backmerge_create_uses_main_develop_only_and_leaves_ci_incomplete(self):
        for moved in (False, True):
            response = {"number": 12, "state": "open", "body": "marker\n- [ ] Backmerge CI",
                "user": {"login": "kyaulabs-bot"},
                "head": {"ref": "main", "sha": HEAD if moved else MERGE, "repo": {"full_name": REPOSITORY}},
                "base": {"ref": "develop", "repo": {"full_name": REPOSITORY}}}
            with self.subTest(main_advanced_after_check=moved), \
                 mock.patch.object(release, "run", return_value='{"login":"kyaulabs-bot"}'), \
                 mock.patch.object(release, "release_from_run", return_value=release_record()), \
                 mock.patch.object(release, "verify_publication"), mock.patch.object(release, "git", return_value=MERGE), \
                 mock.patch.object(release, "backmerge_body", return_value=("marker\n- [ ] Backmerge CI", "marker")), \
                 mock.patch.object(release, "pages", return_value=[]), \
                 mock.patch.object(release, "api", return_value=response) as api:
                if moved:
                    with self.assertRaisesRegex(ValueError, "leave any created PR"): release.backmerge(42)
                else:
                    self.assertEqual(release.backmerge(42), 12)
                api.assert_called_once()  # no automatic close, retry or second PR
                self.assertEqual(api.call_args.args, ("pulls",))
                self.assertEqual(api.call_args.kwargs["head"], "main")
                self.assertEqual(api.call_args.kwargs["base"], "develop")
                self.assertIn("- [ ]", api.call_args.kwargs["body"])

    def test_template_unknown_placeholder_and_nonrelease_main_pr_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unresolved"): release.render("{{UNKNOWN}}", {"VERSION": "0.1.0"})
        event = {"pull_request": pull_request()}; event["pull_request"]["head"]["ref"] = "feat/normal"
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "event.json"; path.write_text(json.dumps(event))
            with mock.patch.dict(os.environ, {"GITHUB_EVENT_PATH": str(path)}):
                with self.assertRaisesRegex(ValueError, "release/X.Y.Z"): release.check_pr()


@unittest.skipUnless(shutil.which("git") and shutil.which("git-cliff"), "git/git-cliff not installed")
class ReleaseGitCliffTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(); self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name)
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(release, "ROOT", self.path).start()
        mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2026-01-02T12:00:00+00:00", "GIT_COMMITTER_DATE": "2026-01-02T12:00:00+00:00",
            "GITHUB_REPOSITORY": REPOSITORY}).start()
        self.g("init", "-b", "develop")
        self.g("config", "user.name", "Synthetic release fixture")
        self.g("config", "user.email", "fixture@example.invalid")
        (self.path / ".github").mkdir(); (self.path / "docs").mkdir()
        (self.path / "cliff.toml").write_bytes((REPO / "cliff.toml").read_bytes())
        (self.path / "CMakeLists.txt").write_text(
            "# Example: project(CONFLUX VERSION 0.0.0 LANGUAGES CXX)\n"
            "project(CONFLUX VERSION 0.0.0 LANGUAGES CXX)\n")
        (self.path / "CHANGELOG.md").write_text("# Changelog\n")
        self.acceptance = "\n".join((release.MIXING_MARKER, release.PREVIEW_MARKER,
                                     "Synthetic manual mixing trial and prerelease scope.\n"))
        (self.path / "docs/mixing.md").write_text(self.acceptance)
        shutil.copyfile(REPO / ".github/RELEASE.md", self.path / ".github/RELEASE.md")
        self.commit("feat: initial fixture")
        self.base = self.g("rev-parse", "HEAD")
        self.g("branch", "main"); self.g("remote", "add", "origin", str(self.path))
        self.g("fetch", "origin", "main", "develop", "--tags")

    def g(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.path, text=True, stderr=subprocess.PIPE).strip()

    def commit(self, message):
        self.g("add", "."); self.g("commit", "-m", message)

    def test_real_initial_prepare_then_tagged_merge_rerun_keeps_floor(self):
        self.assertEqual(release.recommend(self.base), "0.1.0")
        release.prepare("0.1.0", "docs/mixing.md")
        self.assertEqual(self.g("branch", "--show-current"), "release/0.1.0")
        self.assertEqual(self.g("rev-parse", "HEAD"), self.base)  # no automatic commit
        cmake = (self.path / "CMakeLists.txt").read_text()
        self.assertEqual(release.project_version(cmake), "0.1.0")
        self.assertTrue(cmake.startswith("# Example: project(CONFLUX VERSION 0.0.0 LANGUAGES CXX)\n"))
        self.assertEqual(json.loads((self.path / ".github/release.json").read_text())["develop_sha"], self.base)
        self.commit("chore(release): prepare 0.1.0")
        head = self.g("rev-parse", "HEAD")
        self.g("switch", "main"); self.g("merge", "--no-ff", "release/0.1.0", "-m", "chore(release): merge 0.1.0")
        merge = self.g("rev-parse", "HEAD")
        record = release_record(); record.update(sha=merge, head_sha=head)
        before_tag = release.notes(record)
        self.assertIn("0.1.0 prerelease", before_tag)
        self.assertIn("Experimental", before_tag)
        self.assertIn("/v0.1.0/CHANGELOG.md", before_tag)
        self.assertNotIn("{{", before_tag)
        self.g("tag", "v0.1.0")
        self.assertEqual(release.notes(record), before_tag)
        pr = pull_request(); pr["head"]["sha"] = head; pr["merge_commit_sha"] = merge; pr["base"]["sha"] = merge
        with mock.patch.object(release, "api", side_effect=merged_release_api(pr)):
            for _ in range(2):
                self.assertEqual(release.resolve(7)["sha"], merge)

    def test_release_rejects_edits_to_generated_artifacts(self):
        release.prepare("0.1.0", "docs/mixing.md")
        self.commit("chore(release): prepare synthetic release")
        prepared = self.g("rev-parse", "HEAD")
        release.validate_tree(prepared, "0.1.0")
        for filename, change in (
            ("CMakeLists.txt", "extra-build-instruction"),
            ("CHANGELOG.md", "manual-release-notes"),
            ("CHANGELOG.md", "executable-mode"),
            ("CHANGELOG.md", "different-bytes"),
        ):
            with self.subTest(change=change):
                self.g("reset", "--hard", prepared)
                artifact = self.path / filename
                if change == "extra-build-instruction":
                    artifact.write_text(artifact.read_text() + "add_custom_target(extra ALL)\n")
                elif change == "manual-release-notes":
                    artifact.write_text("# Changelog\n\n## [v0.1.0]\n\nUnrelated notes.\n")
                elif change == "executable-mode":
                    artifact.chmod(0o755)
                else:
                    artifact.write_bytes(artifact.read_bytes().replace(b"\n", b"\r\n"))
                self.commit("chore(release): alter generated artifact fixture")
                with self.assertRaisesRegex(ValueError, "Generated release artifact differs: " + filename):
                    release.validate_tree(self.g("rev-parse", "HEAD"), "0.1.0")

    def test_resolve_rejects_source_change_only_in_merge_result(self):
        source = self.path / "source.cpp"
        source.write_text("accepted source\n"); self.commit("feat: synthetic accepted source")
        release.prepare("0.1.0", "docs/mixing.md")
        self.commit("chore(release): prepare synthetic release")
        head = self.g("rev-parse", "HEAD")
        self.g("switch", "main")
        self.g("merge", "--no-ff", "--no-commit", "release/0.1.0")
        source.write_text("merge-only source change\n")
        self.commit("chore(release): merge synthetic release")
        merge = self.g("rev-parse", "HEAD")
        self.assertEqual(self.g("diff", "--name-only", head, merge), "source.cpp")
        pr = pull_request(); pr["head"]["sha"] = head; pr["merge_commit_sha"] = merge
        with mock.patch.object(release, "api", side_effect=merged_release_api(pr)):
            with self.assertRaisesRegex(ValueError, "Merged release tree differs"):
                release.resolve(7)

    def test_real_cliff_feature_patch_breaking_and_nonincrement_types(self):
        self.g("tag", "v0.1.0")
        cases = [(kind + ": fixture", None) for kind in ("docs", "ci", "test", "style", "chore", "refactor", "ignore")]
        cases += [(kind + ": fixture", "0.1.1") for kind in ("fix", "patch", "perf", "revert")]
        cases += [("feat: next feature", "0.2.0"), ("ignore!: incompatible interface", "1.0.0"),
                  ("docs!: incompatible interface", "1.0.0"), ("docs: update\n\nBREAKING CHANGE: incompatible format", "1.0.0")]
        for index, (message, expected) in enumerate(cases):
            with self.subTest(message=message):
                self.g("switch", "-c", "case-" + str(index), self.base)
                (self.path / "change.txt").write_text(str(index)); self.commit(message)
                self.assertEqual(release.recommend(self.g("rev-parse", "HEAD"), "0.1.0"), expected)

    def test_release_notes_include_patch_and_exclude_ignored_changes(self):
        self.g("tag", "v0.1.0")
        (self.path / "notes.txt").write_text("ignored")
        self.commit("ignore: scratch notes for the release")
        (self.path / "notes.txt").write_text("fixed")
        self.commit("patch: correct deck tempo reset")
        notes = release.cliff(self.g("rev-parse", "HEAD"), "0.1.0", "--unreleased")
        self.assertIn("### Fixes", notes)
        self.assertIn("Correct deck tempo reset", notes)
        self.assertNotIn("Scratch notes for the release", notes)

    def test_initial_prepare_requires_mixing_prerelease_scope_and_real_prose(self):
        markers = (release.MIXING_MARKER, release.PREVIEW_MARKER)
        cases = [("mixing-only", release.MIXING_MARKER + "\nSynthetic acceptance.\n", "prerelease scope")]
        for marker, label in zip(markers, ("mixing", "prerelease scope")):
            error = "Actual mixing acceptance" if marker == release.MIXING_MARKER else label
            cases.append(("missing-" + label, self.acceptance.replace(marker + "\n", ""), error))
            for kind, replacement in (("inline", "Completion syntax: " + marker),
                                      ("quoted", "`" + marker + "`"), ("blockquote", "> " + marker)):
                cases.append((kind + "-" + label, self.acceptance.replace(marker, replacement), error))
        for fence in ("```", "~~~"):
            for marker, label in zip(markers, ("mixing", "prerelease scope")):
                example = f"  {fence}markdown\n{marker}\n{fence}\n"
                error = "Actual mixing acceptance" if label == "mixing" else label
                cases.append((f"fenced-{label}", self.acceptance.replace(marker + "\n", example), error))
            examples_only = "\n".join(markers) + f"\n\n{fence}\nExample text.\n{fence}\n"
            cases.append(("markers-and-example-only", examples_only, "nonempty prose"))
        cases.append(("indented-first-marker", "    " + self.acceptance, "Actual mixing acceptance"))
        cases.append(("markers-only", "\n".join(markers) + "\n", "nonempty prose"))
        for label, text, error in cases:
            with self.subTest(evidence=label):
                (self.path / "docs/mixing.md").write_text(text)
                self.commit("docs: synthetic rejected " + label)
                before = self.g("rev-parse", "HEAD")
                with self.assertRaisesRegex(ValueError, error):
                    release.prepare("0.1.0", "docs/mixing.md")
                self.assertEqual(self.g("branch", "--show-current"), "develop")
                self.assertEqual(self.g("rev-parse", "HEAD"), before)
                self.assertFalse((self.path / ".github/release.json").exists())
        # Later 0.x previews still require a real mixing trial.
        (self.path / "docs/mixing.md").write_text(release.MIXING_MARKER + "\nSynthetic later acceptance.\n")
        self.commit("docs: synthetic later release evidence")
        head = self.g("rev-parse", "HEAD")
        self.assertEqual(release.evidence(head, "docs/mixing.md", "0.1.1"),
                         self.g("rev-parse", head + ":docs/mixing.md"))

    def test_stable_evidence_still_requires_both_milestones(self):
        path = "docs/mixing.md"
        for marker, name in ((release.M2_MARKER, "M2"), (release.M3_MARKER, "M3")):
            with self.assertRaisesRegex(ValueError, name):
                release.evidence("HEAD", path, "1.0.0")
            with (self.path / path).open("a") as record:
                record.write(marker + "\n")
            self.commit("docs: synthetic completion of " + name)
        self.assertEqual(release.evidence("HEAD", path, "1.0.0"), self.g("rev-parse", "HEAD:" + path))

    def test_release_evidence_accepts_declarations_after_an_example(self):
        fence = "````"
        example = f"{fence}markdown\n{fence[:-1]}\n{fence}\n"
        (self.path / "docs/mixing.md").write_text(example + "\n" + self.acceptance)
        self.commit("docs: declare acceptance after a fenced example")
        head = self.g("rev-parse", "HEAD")
        self.assertEqual(release.evidence(head, "docs/mixing.md", "0.1.0"),
                         self.g("rev-parse", head + ":docs/mixing.md"))

    def test_initial_validation_rechecks_scope_and_exact_evidence_blob(self):
        release.prepare("0.1.0", "docs/mixing.md")
        self.commit("chore(release): synthetic complete initial release")
        head = self.g("rev-parse", "HEAD")
        self.assertEqual(release.validate_tree(head, "0.1.0")[1]["develop_sha"], self.base)
        (self.path / "docs/mixing.md").write_text(self.acceptance.replace(release.PREVIEW_MARKER + "\n", ""))
        self.commit("docs: synthetic missing prerelease declaration")
        with self.assertRaisesRegex(ValueError, "prerelease scope"):
            release.validate_tree(self.g("rev-parse", "HEAD"), "0.1.0")
        (self.path / "docs/mixing.md").write_text(self.acceptance + "Different evidence bytes.\n")
        self.commit("docs: synthetic changed completion record")
        with self.assertRaisesRegex(ValueError, "evidence differs"):
            release.validate_tree(self.g("rev-parse", "HEAD"), "0.1.0")

    def test_real_merge_subjects_are_skipped_and_evidence_is_not_a_filename_claim(self):
        self.g("tag", "v0.1.0")
        for index in range(2):
            self.g("switch", "-c", "doc-" + str(index), "develop")
            (self.path / ("doc-" + str(index))).write_text("fixture"); self.commit("docs: explanation")
            self.g("switch", "develop"); self.g("merge", "--no-ff", "doc-" + str(index), "-m", "feat: misleading merge title")
        self.assertIsNone(release.recommend(self.g("rev-parse", "HEAD"), "0.1.0"))
        for path in ("../docs/mixing.md", "/docs/mixing.md", "CMakeLists.txt", "docs/missing.md"):
            with self.subTest(path=path), self.assertRaises((ValueError, subprocess.CalledProcessError)):
                release.evidence(self.base, path, "0.1.0")
        (self.path / "docs/mixing.md").write_text("No actual acceptance marker.\n"); self.commit("docs: remove fixture marker")
        with self.assertRaisesRegex(ValueError, "Actual mixing acceptance"):
            release.evidence(self.g("rev-parse", "HEAD"), "docs/mixing.md", "0.1.0")
        (self.path / "docs/mixing.md").write_text("Use `" + release.MIXING_MARKER + "` only after acceptance.\n")
        self.commit("docs: explain marker syntax")
        with self.assertRaisesRegex(ValueError, "Actual mixing acceptance"):
            release.evidence(self.g("rev-parse", "HEAD"), "docs/mixing.md", "0.1.0")


if __name__ == "__main__":
    unittest.main()
