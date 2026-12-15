#!/usr/bin/env python3
"""Prepare releases, publish verified merges, and separately open a bot backmerge PR."""
import argparse
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
VERSION = re.compile(r"(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
MIXING_MARKER = "<!-- conflux-mixing-accepted -->"
PREVIEW_MARKER = "<!-- conflux-0.1.0-prerelease-accepted -->"
M2_MARKER = "<!-- conflux-m2-complete -->"
M3_MARKER = "<!-- conflux-m3-complete -->"
WORKFLOW = ".github/workflows/release.yml"
MAINTAINER = "kyau"
RELEASE_BOT = "kyaulabs-bot"
APPROVAL = "✔️ Approved by: @kyau"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def run(*args, env=None, input=None, strip=True):
    stdout = subprocess.run(args, cwd=ROOT, env=env, input=input, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True).stdout
    return stdout.strip() if strip else stdout


def git(*args):
    return run("git", *args)


def version(value):
    require(type(value) is str and VERSION.fullmatch(value), "Expected numeric X.Y.Z version")
    return tuple(map(int, value.split(".")))


def is_prerelease(target):
    return version(target)[0] == 0


def repo():
    value = os.environ.get("GITHUB_REPOSITORY", "")
    require(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", value), "GITHUB_REPOSITORY is required")
    return value


def auth(token):
    require(os.environ.get(token), token + " is required")
    return {**os.environ, "GH_TOKEN": os.environ[token]}


def api(path, *, method="GET", token="GITHUB_TOKEN", optional=False, **fields):
    args = ["gh", "api", "--method", method, f"repos/{repo()}/{path}"]
    if fields:
        args += ["--input", "-"]
    try:
        value = run(*args, env=auth(token), input=json.dumps(fields) if fields else None)
    except subprocess.CalledProcessError as error:
        if optional and "HTTP 404" in (error.stderr or ""):
            return None
        raise
    return json.loads(value or "null")


def pages(path, *, token="GITHUB_TOKEN", key=None):
    rows = []
    for page in range(1, 101):
        batch = api(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}", token=token)
        batch = batch.get(key) if key and type(batch) is dict else batch
        require(type(batch) is list, "Malformed paginated GitHub response")
        rows.extend(batch)
        if len(batch) < 100:
            return rows
    raise ValueError("Incomplete GitHub pagination")


def numeric_tags():
    return [tag[1:] for tag in git("tag", "--list", "v*").splitlines() if VERSION.fullmatch(tag[1:])]


def cliff(sha, previous=None, *options):
    require(SHA.fullmatch(sha), "Invalid changelog commit")
    require(run("git-cliff", "--version") == "git-cliff 2.14.2", "git-cliff 2.14.2 is required")
    span = f"v{previous}..{sha}" if previous else sha
    # Use the committed configuration for the requested tree, not an unrelated
    # checkout. Merge subjects must not become duplicate release entries/bumps.
    with tempfile.NamedTemporaryFile(mode="w", suffix=".toml") as config:
        config.write(git("show", f"{sha}:cliff.toml")); config.flush()
        args = ["git-cliff", "--offline", "--no-exec", "--use-branch-tags", "--config", config.name,
                "--tag-pattern", r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$"]
        for merge in git("rev-list", "--merges", span).splitlines():
            args += ["--skip-commit", merge]
        return run(*args, *options, span)


def recommend(sha, previous=None):
    if previous:
        git("merge-base", "--is-ancestor", "v" + previous, sha)
    value = cliff(sha, previous, "--unreleased", "--bumped-version").removeprefix("v")
    if not value:
        return None
    version(value)
    return None if previous and version(value) <= version(previous) else value


def floor(target, base, *, existing_sha=None):
    version(target)
    tags = numeric_tags()
    require(not tags or version(target) >= max(map(version, tags)), "A higher numeric release already exists")
    if target in tags:
        require(existing_sha is not None and git("rev-parse", f"v{target}^{{commit}}") == existing_sha,
                "Release tag already exists at another commit")
    previous = max((x for x in tags if version(x) < version(target)), key=version, default=None)
    required = recommend(base, previous)
    require(required is not None and version(target) >= version(required),
            "Version is below git-cliff recommendation or there are no releasable changes")
    require(previous is not None or target == "0.1.0", "The first release must be 0.1.0")
    if previous and is_prerelease(previous) and not is_prerelease(target):
        require(target == "1.0.0", "The first stable release must be 1.0.0")
    return previous


def unfenced_lines(text):
    fence = ""
    for line in text.split("\n"):
        match = re.fullmatch(r" {0,3}(`{3,}|~{3,})(.*)", line)
        if match:
            delimiter, info = match.groups()
            if fence:
                if delimiter[0] == fence[0] and len(delimiter) >= len(fence) and not info.strip(" \t"):
                    fence = ""
                continue
            if delimiter[0] == "~" or "`" not in info:
                fence = delimiter
                continue
        if not fence:
            yield line


def evidence(tree, path, target):
    require(type(path) is str and path.endswith(".md") and not path.startswith("/")
            and str(PurePosixPath(path)) == path and ".." not in PurePosixPath(path).parts,
            "Mixing evidence must be a relative tracked Markdown file")
    entry = git("ls-tree", tree, "--", path).split()
    require(len(entry) == 4 and entry[0] in ("100644", "100755") and entry[1] == "blob"
            and entry[3] == path, "Mixing evidence must be a tracked regular file")
    lines = list(unfenced_lines(run("git", "show", f"{tree}:{path}", strip=False)))
    require(MIXING_MARKER in lines, "Actual mixing acceptance must be recorded before release")
    if target == "0.1.0":
        require(PREVIEW_MARKER in lines, "0.1.0 requires recorded prerelease scope acceptance")
    if not is_prerelease(target):
        require(M2_MARKER in lines, "Stable release requires recorded M2 completion")
        require(M3_MARKER in lines, "Stable release requires recorded M3 completion")
    markers = (MIXING_MARKER, PREVIEW_MARKER, M2_MARKER, M3_MARKER)
    require(any(line.strip() for line in lines if line not in markers), "Acceptance evidence requires nonempty prose")
    return git("rev-parse", f"{tree}:{path}")


def project_version(text):
    matches = re.findall(r"(?m)^project\(CONFLUX VERSION ([0-9]+\.[0-9]+\.[0-9]+) LANGUAGES CXX\)$", text)
    require(len(matches) == 1, "Expected one CONFLUX CMake project version")
    return matches[0]


def preparation_files(base, target, mixing_evidence):
    cmake = run("git", "show", f"{base}:CMakeLists.txt", strip=False)
    old_project = f"project(CONFLUX VERSION {project_version(cmake)} LANGUAGES CXX)"
    new_project = f"project(CONFLUX VERSION {target} LANGUAGES CXX)"
    changelog = cliff(base, None, "--tag", "v" + target)
    require(re.search(r"(?m)^##\s+.*(?<![0-9.])v?" + re.escape(target) + r"(?=[\]\s(])", changelog),
            "Release version is absent from generated changelog heading")
    return {
        "CMakeLists.txt": re.sub(r"(?m)^" + re.escape(old_project) + "$", new_project, cmake, count=1),
        "CHANGELOG.md": changelog + "\n",
        ".github/release.json": json.dumps({"version": target, "develop_sha": base,
            "mixing_evidence": mixing_evidence}, indent=2) + "\n",
    }


def validate_tree(head, target, *, existing_sha=None):
    require(SHA.fullmatch(head), "Invalid release head")
    provenance = json.loads(git("show", f"{head}:.github/release.json"))
    require(set(provenance) == {"version", "develop_sha", "mixing_evidence"}
            and provenance["version"] == target and SHA.fullmatch(provenance["develop_sha"]),
            "Release provenance is missing or invalid")
    base = provenance["develop_sha"]
    git("merge-base", "--is-ancestor", base, "origin/develop")
    git("merge-base", "--is-ancestor", base, head)
    require(evidence(head, provenance["mixing_evidence"], target) == evidence(base, provenance["mixing_evidence"], target),
            "Mixing evidence differs from recorded develop source")
    previous = floor(target, base, existing_sha=existing_sha)
    files = preparation_files(base, target, provenance["mixing_evidence"])
    paths = set(git("diff", "--no-renames", "--name-only", base, head).splitlines())
    require(paths <= files.keys(), "Release branch must contain only preparation changes after recorded develop")
    for path, content in files.items():
        # Compare the actual blob and mode. Text reads can normalize line endings.
        expected = run("git", "hash-object", "--stdin", input=content)
        entry = git("ls-tree", head, "--", path).split()
        require(entry == ["100644", "blob", expected, path], "Generated release artifact differs: " + path)
    return previous, provenance


def verify_preparation_signatures(base, head, *, token):
    commits = git("rev-list", f"{base}..{head}").splitlines()
    require(head in commits, "Release head has no preparation commit")
    for sha in commits:
        commit = api(f"commits/{sha}", token=token)
        proof = commit["commit"]["verification"]
        require(commit.get("sha") == sha
                and (commit.get("author") or {}).get("login") == MAINTAINER
                and (commit.get("committer") or {}).get("login") == MAINTAINER
                and proof.get("verified") is True
                and (proof.get("signature") or "").startswith("-----BEGIN PGP SIGNATURE-----"),
                f"Release preparation commit must be authored and GPG-signed by {MAINTAINER}: {sha}")


def verify_release_approval(pr, head, *, token):
    merged_at = pr.get("merged_at")
    require(isinstance(merged_at, str) and merged_at.endswith("Z"), "Release merge time is required")
    reviews = pages(f"pulls/{pr['number']}/reviews", token=token)
    # GitHub lists reviews in chronological order. Comments and reviews
    # submitted after the merge cannot replace the decision made before it.
    decision = next((
        review for review in reversed(reviews)
        if (review.get("user") or {}).get("login") == MAINTAINER
        and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
        and isinstance(review.get("submitted_at"), str)
        and review["submitted_at"].endswith("Z") and review["submitted_at"] <= merged_at
    ), {})
    require(decision.get("state") == "APPROVED" and decision.get("commit_id") == head
            and (decision.get("body") or "").strip() == APPROVAL,
            f"{MAINTAINER} must approve the exact release head before merge with the required approval wording")


def resolve(number, *, token="GITHUB_TOKEN"):
    require(str(number).isdigit() and int(number) > 0, "Release PR number is required")
    pr = api(f"pulls/{int(number)}", token=token)
    require(pr.get("number") == int(number) and pr.get("merged") is True and pr.get("draft") is False
            and pr["base"]["ref"] == "main" and pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"] == repo(),
            "Expected a merged same-repository release PR into main")
    require((pr.get("user") or {}).get("login") == RELEASE_BOT
            and (pr.get("merged_by") or {}).get("login") == RELEASE_BOT,
            f"Release PR must be opened and merged by {RELEASE_BOT}")
    branch = pr["head"]["ref"]
    require(branch.startswith("release/"), "Only release/X.Y.Z may publish")
    target = branch.removeprefix("release/"); version(target)
    sha, head = pr["merge_commit_sha"], pr["head"]["sha"]
    require(SHA.fullmatch(sha) and SHA.fullmatch(head), "Invalid release commit identity")
    git("fetch", "origin", "main", "develop", "--tags")
    git("merge-base", "--is-ancestor", sha, "origin/main")
    parents = git("rev-list", "--parents", "-n", "1", sha).split()
    require(len(parents) == 3 and parents[0] == sha and parents[2] == head,
            "Release must be a two-parent merge with the exact PR head")
    commit = api(f"commits/{sha}", token=token)
    require(commit.get("sha") == sha and commit["commit"]["verification"].get("verified") is True,
            "Release merge is not verified")
    previous, provenance = validate_tree(head, target, existing_sha=sha)
    require(git("rev-parse", f"{sha}^{{tree}}") == git("rev-parse", f"{head}^{{tree}}"),
            "Merged release tree differs from prepared release head")
    verify_preparation_signatures(provenance["develop_sha"], head, token=token)
    verify_release_approval(pr, head, token=token)
    return {"version": target, "sha": sha, "head_sha": head, "pr": int(number),
            "previous": previous, "provenance": provenance}


def prepare(target, mixing_evidence):
    version(target)
    require(not git("status", "--porcelain"), "Commit existing changes before release preparation")
    git("fetch", "origin", "main", "develop", "--tags")
    base = git("rev-parse", "origin/develop")
    floor(target, base)
    evidence(base, mixing_evidence, target)
    files = preparation_files(base, target, mixing_evidence)
    git("switch", "-c", "release/" + target, base)
    for path, content in files.items():
        (ROOT / path).write_text(content)
    print(f"Prepared release/{target}; review, sign and commit the three preparation files. No commit or push performed.")


def render(template, values):
    for key, value in values.items():
        template = template.replace("{{" + key + "}}", value)
    require(not re.search(r"\{\{[^{}]+\}\}", template), "Unresolved release template placeholder")
    return template


def notes(release):
    target, previous, sha = release["version"], release["previous"], release["sha"]
    tag = "v" + target
    compare = f"https://github.com/{repo()}/compare/v{previous}...{tag}" if previous else f"https://github.com/{repo()}/commits/{tag}"
    label = "Compare with v" + previous if previous else "Commit history"
    return render(git("show", f"{sha}:.github/RELEASE.md"), {
        "REPOSITORY": repo(), "TAG": tag, "VERSION": target, "CHANNEL": "prerelease" if is_prerelease(target) else "release",
        "CHANGES": cliff(sha, previous, "--tag", tag, "--strip", "all"),
        "COMPARE": f"[{label}]({compare})",
        "VERIFICATION": "Verified release merge, CMake version, changelog, semantic-version floor and "
                        + "[recorded mixing acceptance](https://github.com/" + repo() + "/blob/" + tag + "/"
                        + quote(release["provenance"]["mixing_evidence"], safe="/")
                        + "). See the [release checks](https://github.com/" + repo() + "/actions/workflows/release.yml)."})


def remote_tag(tag, *, token):
    row = api("git/ref/tags/" + tag, token=token, optional=True)
    if row is None:
        return None
    obj = row["object"]
    for _ in range(4):
        if obj["type"] == "commit":
            require(SHA.fullmatch(obj["sha"]), "Invalid remote tag commit")
            return obj["sha"]
        require(obj["type"] == "tag" and SHA.fullmatch(obj["sha"]), "Unsupported remote tag object")
        obj = api("git/tags/" + obj["sha"], token=token)["object"]
    raise ValueError("Nested tag bound exceeded")


def verify_publication(release, *, token, expected_body=None):
    tag = "v" + release["version"]
    require(remote_tag(tag, token=token) == release["sha"], "Published tag differs from verified merge")
    published = api("releases/tags/" + tag, token=token, optional=True)
    require(published is not None and published.get("tag_name") == tag and published.get("draft") is False
            and published.get("prerelease") is is_prerelease(release["version"]),
            "Published release is missing or has the wrong prerelease status")
    expected_body = notes(release) if expected_body is None else expected_body
    normalize = lambda text: text.replace("\r\n", "\n").rstrip("\n")
    require(published.get("name") == "CONFLUX " + tag and type(published.get("body")) is str
            and normalize(published["body"]) == normalize(expected_body), "Existing release title/notes differ; no overwrite")
    return published


def publish(release):
    auth("GITHUB_TOKEN")
    tag, sha = "v" + release["version"], release["sha"]
    body = notes(release)  # Fail template/rendering checks before external writes.
    current = remote_tag(tag, token="GITHUB_TOKEN")
    require(current in (None, sha), "Refusing to move an existing tag")
    if current is None:
        try:
            api("git/refs", method="POST", ref="refs/tags/" + tag, sha=sha)
        except subprocess.CalledProcessError:
            require(remote_tag(tag, token="GITHUB_TOKEN") == sha, "Tag creation failed or raced another commit")
    existing = api("releases/tags/" + tag, optional=True)
    if existing is None:
        flags = ("--prerelease", "--latest=false") if is_prerelease(release["version"]) else ()
        with tempfile.NamedTemporaryFile(mode="w", suffix=".md") as out:
            out.write(body); out.flush()
            try:
                run("gh", "release", "create", tag, "--repo", repo(), "--verify-tag", "--target", sha,
                    "--title", "CONFLUX " + tag, "--notes-file", out.name, *flags, env=auth("GITHUB_TOKEN"))
            except subprocess.CalledProcessError:
                verify_publication(release, token="GITHUB_TOKEN", expected_body=body)
    verify_publication(release, token="GITHUB_TOKEN", expected_body=body)


def release_from_run(run_id):
    require(str(run_id).isdigit() and int(run_id) > 0, "Release workflow run ID is required")
    workflow = api(f"actions/runs/{int(run_id)}", token="GH_TOKEN")
    require(workflow.get("id") == int(run_id) and workflow.get("path") == WORKFLOW
            and workflow.get("status") == "completed" and workflow.get("conclusion") == "success"
            and workflow.get("event") in ("pull_request", "workflow_dispatch")
            and workflow["repository"]["full_name"] == repo()
            and workflow["head_repository"]["full_name"] == repo(), "Wrong/unsuccessful release workflow run")
    head = workflow.get("head_sha", ""); require(SHA.fullmatch(head), "Missing upstream workflow SHA")
    require(workflow["event"] != "workflow_dispatch" or workflow.get("head_branch") == "main",
            "Manual release retry must originate from main, never a tag")
    jobs = pages(f"actions/runs/{int(run_id)}/jobs?filter=latest", token="GH_TOKEN", key="jobs")
    # Closing a PR can skip the entire release while the run reports success.
    if (workflow["event"] == "pull_request"
            and sum(job.get("name") == "validate" for job in jobs) == 1
            and all(job.get("status") == "completed" and job.get("conclusion") == "skipped" for job in jobs)):
        return None
    for name in ("validate", "publish", "verify / linux", "verify / coverage", "verify / release-tools"):
        selected = [job for job in jobs if job.get("name") == name]
        require(len(selected) == 1 and selected[0].get("status") == "completed"
                and selected[0].get("conclusion") == "success", "Required release job did not succeed: " + name)
    links = workflow.get("pull_requests", [])
    require(type(links) is list, "Invalid upstream pull request links")
    candidates = links or pages(f"commits/{head}/pulls", token="GH_TOKEN")
    matches = []
    for candidate in candidates:
        pr = api(f"pulls/{int(candidate['number'])}", token="GH_TOKEN")
        if pr.get("merged") is True and pr.get("merge_commit_sha") == head:
            matches.append(pr["number"])
        elif (workflow["event"] == "pull_request" and pr.get("merged") is True
              and pr["head"]["sha"] == head and workflow.get("head_branch") == pr["head"]["ref"]):
            matches.append(pr["number"])
    require(len(set(matches)) == 1, "Run lacks one exact merged release PR; no latest-main fallback")
    release = resolve(matches[0], token="GH_TOKEN")
    require((workflow["event"] == "pull_request"
             and workflow.get("head_branch") == "release/" + release["version"]
             and head in (release["sha"], release["head_sha"]))
            or (workflow["event"] == "workflow_dispatch" and head == release["sha"]),
            "Upstream run must identify the exact release head/branch or main merge, never latest main")
    return release


def backmerge_body(release, run_id):
    tag, sha = "v" + release["version"], release["sha"]
    marker = f"<!-- conflux-backmerge:{tag} sha={sha} -->"
    text = re.sub(r"<!--.*?-->", "", git("show", f"{sha}:.github/PULL_REQUEST_TEMPLATE.md"), flags=re.S).strip()
    sections = {
        "## 📋 Summary": f"Bring released {tag} from main into develop.\n\n{marker}",
        "## 📦 Changes by Phase": "- Preserve the released version and merge ancestry; no new authored commits.",
        "## 📜 ADRs": "None.",
        "## ✅ Verification": f"Release workflow {run_id} completed successfully for {sha}. Backmerge CI remains required.",
        "## 🏗️ Architect Conditions (if applicable)": "Not applicable.",
        "## 📝 Commits (<# total>)": "No new commits. Head is the verified published release merge.",
        "## 🧪 Test Plan": "- [x] Release workflow completed successfully.\n- [x] Published tag, provenance and current main SHA verified.\n- [ ] Backmerge PR CI passed against develop.",
    }
    for heading, content in sections.items():
        require(heading in text, "Required PR template section missing: " + heading)
        text = text.replace(heading, heading + "\n\n" + content)
    return text.replace("## 📝 Commits (<# total>)", "## 📝 Commits") + "\n", marker


def backmerge(run_id):
    who = json.loads(run("gh", "api", "user", env=auth("GH_TOKEN")))
    require(who.get("login") == "kyaulabs-bot", "Backmerge GH_TOKEN must belong to kyaulabs-bot")
    release = release_from_run(run_id)
    if release is None:
        return None
    verify_publication(release, token="GH_TOKEN")
    require(git("rev-parse", "origin/main") == release["sha"], "Main moved beyond this release; refusing stale backmerge")
    body, marker = backmerge_body(release, run_id)
    candidates = pages(f"pulls?state=all&base=develop&head={repo().split('/')[0]}:main", token="GH_TOKEN")
    matching = [p for p in candidates if marker in (p.get("body") or "") or p.get("state") == "open"]
    require(len(matching) <= 1, "Ambiguous/existing main-to-develop pull requests")
    if matching:
        pr = matching[0]
    else:
        pr = api("pulls", method="POST", token="GH_TOKEN", title=f"chore(release): backmerge v{release['version']} into develop",
                 head="main", base="develop", body=body)
    require(pr["user"]["login"] == "kyaulabs-bot" and pr["head"]["ref"] == "main"
            and pr["base"]["ref"] == "develop" and pr["head"]["sha"] == release["sha"]
            and pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"] == repo()
            and marker in (pr.get("body") or "")
            and (pr.get("state") == "open" or (matching and pr.get("merged_at"))),
            "Backmerge response provenance differs; leave any created PR for review")
    return pr["number"]


def check_pr():
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
    pr = event["pull_request"]
    if pr["base"]["ref"] != "main":
        return
    require(pr["head"]["repo"]["full_name"] == pr["base"]["repo"]["full_name"] == repo()
            and pr["head"]["ref"].startswith("release/"), "Only same-repository release/X.Y.Z PRs may target main")
    require((pr.get("user") or {}).get("login") == RELEASE_BOT,
            f"Release PR must be opened by {RELEASE_BOT}")
    target = pr["head"]["ref"].removeprefix("release/"); version(target)
    head = pr["head"]["sha"]
    require(git("rev-parse", "HEAD") == head, "Check the actual PR head source, not synthetic merge source")
    git("fetch", "origin", "main", "develop", "--tags")
    _, provenance = validate_tree(head, target)
    verify_preparation_signatures(provenance["develop_sha"], head, token="GITHUB_TOKEN")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("recommend", "prepare", "check-pr", "validate", "publish", "backmerge"))
    parser.add_argument("value", nargs="?")
    parser.add_argument("--mixing-evidence")
    args = parser.parse_args()
    if args.action == "prepare":
        return prepare(args.value, args.mixing_evidence)
    if args.action == "check-pr":
        return check_pr()
    if args.action == "recommend":
        tags = numeric_tags(); previous = max(tags, key=version, default=None)
        print(recommend(git("rev-parse", args.value or "origin/develop"), previous) or "")
        return
    if args.action == "backmerge":
        result = {"backmerge": backmerge(args.value or os.environ.get("WORKFLOW_RUN_ID", ""))}
    else:
        result = resolve(args.value or os.environ.get("RELEASE_PR", ""))
        if args.action == "publish":
            publish(result)
        result = {key: result[key] for key in ("sha", "version")}
    if os.environ.get("GITHUB_OUTPUT"):
        with Path(os.environ["GITHUB_OUTPUT"]).open("a") as out:
            for key, value in result.items():
                out.write(f"{key}={value}\n")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
