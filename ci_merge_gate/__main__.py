"""Check one GitHub PR, and optionally squash it after verification."""
import argparse
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

SHA = re.compile(r"[0-9a-f]{40}")
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
BRANCH = re.compile(r"[A-Za-z0-9_-]+(?:[./][A-Za-z0-9_-]+)*")
CONTROL_PREFIXES = (".github/", ".gitlab/", ".ci/", ".circleci/", "scripts/")
CONTROL_FILES = {"Dockerfile", "Makefile", "Jenkinsfile", ".gitmodules", ".npmrc",
                 "package.json", "package-lock.json", "pnpm-lock.yaml", "pyproject.toml",
                 "go.mod", "go.sum", "Cargo.toml", "Cargo.lock", "requirements.txt"}


class Blocked(Exception):
    """Evidence is missing, untrusted, or inconsistent."""


def require(condition, message):
    if not condition:
        raise Blocked(message)


def positive(value):
    return type(value) is int and value > 0


def valid_branch(value):
    return (isinstance(value, str) and BRANCH.fullmatch(value)
            and ".." not in value and not any(p.endswith(".lock") for p in value.split("/")))


def load_policy(raw):
    require(isinstance(raw, dict) and set(raw) == {
        "repository", "target_branch", "required_checks", "allowed_paths", "execute_enabled"
    }, "Unexpected policy fields")
    repo, branch = raw["repository"], raw["target_branch"]
    require(isinstance(repo, str) and REPO.fullmatch(repo)
            and all(p not in (".", "..") for p in repo.split("/")), "Invalid repository")
    require(valid_branch(branch), "Invalid target branch")
    require(type(raw["execute_enabled"]) is bool, "Invalid execution policy")
    checks = raw["required_checks"]
    require(isinstance(checks, list) and 0 < len(checks) <= 30, "Set 1 to 30 required checks")
    for check in checks:
        require(isinstance(check, dict) and set(check) == {"name", "app_id"}
                and isinstance(check["name"], str) and check["name"].strip()
                and positive(check["app_id"]), "Invalid required check")
    require(len({c["name"] for c in checks}) == len(checks), "Duplicate required checks")
    paths = raw["allowed_paths"]
    require(isinstance(paths, list) and bool(paths), "Set explicit allowed paths")
    for path in paths:
        require(valid_path(path.rstrip("/")) if isinstance(path, str) else False,
                "Invalid allowed path")
    return raw


def valid_path(path):
    return (isinstance(path, str) and bool(path) and not path.startswith("/")
            and not any(part in ("", ".", "..") for part in path.split("/"))
            and not any(ord(c) < 32 for c in path) and "\\" not in path)


def path_allowed(path, policy):
    return (valid_path(path) and not path.startswith(CONTROL_PREFIXES)
            and path.split("/")[-1] not in CONTROL_FILES
            and not path.split("/")[-1].startswith(("Dockerfile.", "requirements-"))
            and any(path.startswith(rule) if rule.endswith("/") else path == rule
                    for rule in policy["allowed_paths"]))


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class GitHub:
    def __init__(self, repository, token):
        self.prefix = "https://api.github.com/repos/" + repository + "/"
        self.token = token
        self.opener = build_opener(NoRedirect())

    def request(self, path, *, method="GET", payload=None, **query):
        url = self.prefix + path + ("?" + urlencode(query) if query else "")
        headers = {"Accept": "application/vnd.github+json",
                   "Authorization": "Bearer " + self.token,
                   "X-GitHub-Api-Version": "2022-11-28",
                   "User-Agent": "ci-merge-gate/0.1"}
        if payload is not None:
            headers["Content-Type"] = "application/json"
        req = Request(url, data=None if payload is None else json.dumps(payload).encode(),
                      headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=20) as response:
                content = response.read(8_000_001)
            require(len(content) <= 8_000_000, "GitHub response exceeded size limit")
            return json.loads(content)
        except HTTPError as exc:
            raise Blocked(f"GitHub API returned HTTP {exc.code}") from None


def snapshot(api, policy, number):
    pr = api.request(f"pulls/{number}")
    repo, branch = policy["repository"], policy["target_branch"]
    require(pr["number"] == number and pr["state"] == "open" and pr["draft"] is False
            and pr["merged"] is False and pr["mergeable"] is True
            and pr.get("stack") is None, "PR is not an independent mergeable open PR")
    head, base = pr["head"], pr["base"]
    require(base["ref"] == branch and base["repo"]["full_name"] == repo
            and head["repo"]["full_name"] == repo
            and valid_branch(head["ref"]) and head["ref"] != branch, "PR repository or branch mismatch")
    require(all(isinstance(s, str) and SHA.fullmatch(s)
                for s in (head["sha"], base["sha"], pr["merge_commit_sha"])),
            "Invalid commit identity")
    ref = api.request("git/ref/heads/" + quote(branch, safe="/"))["object"]["sha"]
    require(ref == base["sha"], "The PR base is not the current target tip")
    candidate = api.request("git/ref/pull/" + str(number) + "/merge")["object"]["sha"]
    require(candidate == pr["merge_commit_sha"], "GitHub’s proposed merge ref changed")
    commit = api.request("git/commits/" + candidate)
    require(commit["sha"] == candidate and [p["sha"] for p in commit["parents"]] ==
            [ref, head["sha"]] and SHA.fullmatch(commit["tree"]["sha"]),
            "Proposed merge does not match this base and head")
    return {"base": ref, "head": head["sha"], "candidate": candidate,
            "tree": commit["tree"]["sha"], "head_ref": head["ref"], "count": pr["changed_files"]}


def check_candidate(api, policy, number):
    first = snapshot(api, policy, number)
    siblings = api.request("pulls", state="open",
                           head=policy["repository"].split("/")[0] + ":" + first["head_ref"],
                           per_page=100)
    children = api.request("pulls", state="open", base=first["head_ref"], per_page=1)
    require([p["number"] for p in siblings] == [number] and not children,
            "PR is dependent or shares an ambiguous head")
    files = api.request(f"pulls/{number}/files", per_page=100)
    require(type(first["count"]) is int and 0 < len(files) == first["count"] <= 100,
            "Incomplete changed-file evidence")
    for file in files:
        require(file["status"] in ("added", "modified", "removed", "renamed")
                and path_allowed(file["filename"], policy)
                and (file["status"] != "renamed" or path_allowed(file["previous_filename"], policy)),
                "A changed path is outside the trusted allowlist")
    result = api.request(f'commits/{first["candidate"]}/check-runs',
                         filter="all", per_page=100)
    checks = result["check_runs"]
    require(result["total_count"] == len(checks) <= 100, "Incomplete check evidence")
    for required in policy["required_checks"]:
        matches = [c for c in checks if c["name"] == required["name"]
                   and c.get("head_sha") == first["candidate"]
                   and (c.get("app") or {}).get("id") == required["app_id"]]
        require(matches and all(positive(c.get("id")) for c in matches)
                and len({c["id"] for c in matches}) == len(matches),
                "Required exact-commit check missing or ambiguous: " + required["name"])
        latest = max(matches, key=lambda c: c["id"])
        require(latest.get("status") == "completed" and latest.get("conclusion") == "success",
                "Required check is not successful: " + required["name"])
    require(snapshot(api, policy, number) == first, "PR moved while evidence was collected")
    return first


def require_native_protection(api, policy):
    branch = quote(policy["target_branch"], safe="")
    protection = api.request("branches/" + branch + "/protection")
    required = protection.get("required_status_checks") or {}
    pairs = {(c.get("context"), c.get("app_id")) for c in required.get("checks", [])}
    require(required.get("strict") is True
            and (protection.get("enforce_admins") or {}).get("enabled") is True
            and {(c["name"], c["app_id"]) for c in policy["required_checks"]} <= pairs,
            "Execute requires strict native branch checks pinned to the same apps, including admins")


@contextmanager
def lock(state):
    require(state.is_dir() and not state.is_symlink() and state.stat().st_uid == os.geteuid()
            and state.stat().st_mode & 0o077 == 0, "Execution state directory must be private and owned by the runner")
    fd = os.open(state / "lock", os.O_CREAT | os.O_NOFOLLOW | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def execute(api, policy, number, state):
    require(policy["execute_enabled"] is True, "Execution was not enabled in trusted policy")
    with lock(state):
        marker = state / "needs-review.json"
        require(not marker.exists(), "Previous merge needs operator review")
        require_native_protection(api, policy)
        details = check_candidate(api, policy, number)
        with marker.open("x", encoding="utf-8") as f:
            json.dump({"repository": policy["repository"], "number": number, **details}, f)
            f.flush()
            os.fsync(f.fileno())
        dfd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
        result = api.request(f"pulls/{number}/merge", method="PUT",
                             payload={"sha": details["head"], "merge_method": "squash"})
        sha = result.get("sha")
        require(result.get("merged") is True and isinstance(sha, str) and SHA.fullmatch(sha),
                "Merge response uncertain; retain the review marker")
        commit = api.request("git/commits/" + sha)
        confirmed = api.request(f"pulls/{number}")
        ref = api.request("git/ref/heads/" + quote(policy["target_branch"], safe="/"))
        require(confirmed["merged"] is True and confirmed["merge_commit_sha"] == sha
                and confirmed["base"]["ref"] == policy["target_branch"]
                and commit["tree"]["sha"] == details["tree"]
                and [p["sha"] for p in commit["parents"]] == [details["base"]]
                and ref["object"]["sha"] == sha, "Post-merge mismatch; retain the review marker")
        marker.unlink()
        return sha


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", required=True, type=Path)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--state-dir", type=Path)
    args = parser.parse_args()
    try:
        require(positive(args.pr), "Invalid PR number")
        if args.execute:
            meta = args.policy.stat(follow_symlinks=False)
            require(args.state_dir is not None and args.policy.is_file()
                    and not args.policy.is_symlink() and meta.st_uid in (0, os.geteuid())
                    and meta.st_mode & 0o022 == 0, "Execution needs a protected policy and private state directory")
        with args.policy.open(encoding="utf-8") as f:
            policy = load_policy(json.load(f))
        token = os.environ.get("GH_TOKEN")
        require(bool(token), "Supply a scoped GitHub token through GH_TOKEN")
        api = GitHub(policy["repository"], token)
        if args.execute:
            result = {"decision": "squashed", "commit": execute(api, policy, args.pr, args.state_dir)}
        else:
            result = {"decision": "would-merge", **check_candidate(api, policy, args.pr)}
        print(json.dumps(result))
        return 0
    except (Blocked, KeyError, TypeError, AttributeError, OSError, ValueError) as exc:
        reason = str(exc) if isinstance(exc, Blocked) else "GitHub evidence, policy, or local state unavailable"
        print(json.dumps({"decision": "blocked", "reason": reason}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
