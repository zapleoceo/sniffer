"""Require the Sniffer quality receipt for the exact tree being deployed."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

Row = dict[str, Any]
Fetch = Callable[[str], Any]
SHA = re.compile("[0-9a-f]{40}")
WORKFLOW = ".github/workflows/quality.yml"
DEPLOY_WORKFLOW = ".github/workflows/deploy.yml"
DEPLOY_JOB = "deploy на Hetzner"
REQUIRED = {"ruff · mypy · pytest", "секретов в диффе нет"}


class DeployHistoryUnavailable(RuntimeError):
    """The retained API records do not establish the latest successful deployment."""


def _git(*args: str) -> str:
    return subprocess.check_output(["git", *args], text=True).strip()  # noqa: S603, S607


def _fetch(path: str) -> Any:
    request = Request(
        "https://api.github.com" + path,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {os.environ['GH_TOKEN']}",
        },
    )
    with urlopen(request, timeout=10) as response:  # noqa: S310
        return json.load(response)


def _merged_pull(fetch: Fetch, api: str, repo: str, target: str, parents: list[str]) -> Row | None:
    pulls = fetch(f"{api}/commits/{target}/pulls?per_page=100")
    matches = [
        pull
        for pull in pulls
        if pull["merge_commit_sha"] == target
        and pull["state"] == "closed"
        and pull["merged_at"]
        and pull["base"]["ref"] == "master"
        and pull["base"]["repo"]["full_name"] == repo
        and (pull["head"].get("repo") or {}).get("full_name") == repo
        and SHA.fullmatch(pull["head"]["sha"])
        and (len(parents) == 1 or parents[1] == pull["head"]["sha"])
    ]
    return matches[0] if len(pulls) < 100 and len(matches) == 1 else None


def _own_run(run: Row, repo: str, head: str) -> bool:
    return (
        run["path"] == WORKFLOW
        and run["event"] == "pull_request"
        and run["head_sha"] == head
        and (run.get("head_repository") or {}).get("full_name") == repo
        and run["repository"]["full_name"] == repo
        and run["status"] == "completed"
        and run["conclusion"] == "success"
    )


def _checked_merge(artifacts: Row, attempt: int, base: str, head: str, tree: str) -> str:
    rows = artifacts["artifacts"]
    prefix = f"qa-checkout-{attempt}-"
    receipts = [row for row in rows if row["name"].startswith(prefix)]
    if artifacts["total_count"] != len(rows) or len(receipts) != 1:
        return ""
    name, expired = receipts[0]["name"], receipts[0]["expired"]
    match = re.fullmatch(rf"{prefix}([0-9a-f]{{40}})-{base}-{head}-{tree}", name)
    return match[1] if match and expired is False else ""


def _checked_jobs(listing: Row, merged_at: datetime) -> bool:
    jobs = listing["jobs"]
    by_name = {job["name"]: job for job in jobs}
    return (
        listing["total_count"] == len(jobs) == len(by_name)
        and REQUIRED <= by_name.keys()
        and all(
            by_name[name]["status"] == "completed"
            and by_name[name]["conclusion"] == "success"
            and datetime.fromisoformat(by_name[name]["completed_at"]) < merged_at
            for name in REQUIRED
        )
    )


def _deploy_runs(fetch: Fetch, repo: str, current_run: int) -> list[Row]:
    path = f"/repos/{repo}/actions/workflows/deploy.yml/runs"
    runs: dict[int, Row] = {}
    # The API caps filtered searches at 1,000 results. Reject a partial history.
    total = None
    for page in range(1, 11):
        query = urlencode({"branch": "master", "per_page": 100, "page": page})
        listing = fetch(f"{path}?{query}")
        batch = listing["workflow_runs"]
        count = listing["total_count"]
        if (total is not None and total != count) or any(run["id"] in runs for run in batch):
            raise ValueError("Deployment history changed while reading")
        total = count
        runs.update((run["id"], run) for run in batch)
        if len(runs) == total:
            return sorted(
                (
                    run
                    for run in runs.values()
                    if run["id"] != current_run
                    and run["path"] == DEPLOY_WORKFLOW
                    and run["event"] in ("push", "workflow_dispatch")
                    and run["head_branch"] == "master"
                    and run["repository"]["full_name"] == repo
                    and (run.get("head_repository") or {}).get("full_name") == repo
                    and SHA.fullmatch(run["head_sha"])
                ),
                key=lambda run: datetime.fromisoformat(run["updated_at"]),
                reverse=True,
            )
    raise DeployHistoryUnavailable("Incomplete deployment history")


def _deploy_completion(fetch: Fetch, repo: str, run: Row) -> datetime | None:
    for attempt in range(run["run_attempt"], 0, -1):
        path = f"/repos/{repo}/actions/runs/{run['id']}/attempts/{attempt}/jobs?per_page=100"
        listing = fetch(path)
        jobs = listing["jobs"]
        matches = [job for job in jobs if job["name"] == DEPLOY_JOB]
        if listing["total_count"] != len(jobs) or len(matches) > 1:
            raise ValueError("Ambiguous deploy job")
        if not matches or matches[0]["conclusion"] != "success":
            continue
        job = matches[0]
        if (
            job["status"] != "completed"
            or job["head_sha"] != run["head_sha"]
            or job["run_id"] != run["id"]
            or job["run_attempt"] != attempt
        ):
            raise ValueError("Deploy job did not match its workflow attempt")
        return datetime.fromisoformat(job["completed_at"])
    return None


def deployed_base(fetch: Fetch, repo: str, current_run: int) -> str | None:
    latest: datetime | None = None
    base = None
    for run in _deploy_runs(fetch, repo, current_run):
        updated = datetime.fromisoformat(run["updated_at"])
        if latest and updated < latest:
            break
        completed = _deploy_completion(fetch, repo, run)
        if completed is None:
            continue
        if completed > updated:
            raise ValueError("Deploy job is newer than its workflow run")
        if completed == latest and base != run["head_sha"]:
            raise ValueError("Successful deployments share a timestamp")
        if latest is None or completed > latest:
            latest, base = completed, run["head_sha"]
    return base


def select_baseline(
    fetch: Fetch, repo: str, current_run: int, *, recovery: bool, requested: str
) -> str | None:
    if requested and (not recovery or not SHA.fullmatch(requested)):
        raise ValueError("recovery_base requires a full SHA and a manual master recovery")
    try:
        known = deployed_base(fetch, repo, current_run)
    except DeployHistoryUnavailable:
        known = None
    except HTTPError as error:
        if error.code not in (404, 410):
            raise
        known = None
    if known:
        if requested and requested != known:
            raise ValueError("recovery_base conflicts with the last successful deploy")
        return known
    if requested:
        print("Using the operator-verified production SHA for manual recovery.", file=sys.stderr)
        return requested
    return None


def verified_premerge(
    fetch: Fetch, repo: str, target: str, base: str, parents: list[str], tree: str
) -> tuple[int, int] | None:
    if (
        len(parents) not in (1, 2)
        or parents[0] != base
        or not all(SHA.fullmatch(value) for value in (target, tree, *parents))
    ):
        return None

    api = f"/repos/{repo}"
    pull = _merged_pull(fetch, api, repo, target, parents)
    if pull is None:
        return None
    head = pull["head"]["sha"]
    merged_at = datetime.fromisoformat(pull["merged_at"])
    query = urlencode({"event": "pull_request", "head_sha": head, "per_page": 100})
    result = fetch(f"{api}/actions/workflows/quality.yml/runs?{query}")
    runs = result["workflow_runs"]
    if result["total_count"] != len(runs):
        return None

    for run in runs:
        number, attempt = run["id"], run["run_attempt"]
        if not _own_run(run, repo, head) or not all(
            type(value) is int and value > 0 for value in (number, attempt)
        ):
            continue
        path = f"{api}/actions/runs/{number}"
        merge = _checked_merge(fetch(f"{path}/artifacts?per_page=100"), attempt, base, head, tree)
        if not merge or not _checked_jobs(
            fetch(f"{path}/attempts/{attempt}/jobs?per_page=100"), merged_at
        ):
            continue
        commit = fetch(f"{api}/git/commits/{merge}")
        if [parent["sha"] for parent in commit["parents"]] != [base, head]:
            continue
        if commit["tree"]["sha"] != tree:
            continue
        current = fetch(path)
        if (
            current["id"] == number
            and current["run_attempt"] == attempt
            and _own_run(current, repo, head)
            and fetch(f"{api}/git/ref/heads/master")["object"]["sha"] == target
        ):
            return number, attempt
    return None


def main() -> int:
    try:
        target, *parents = _git("rev-list", "--parents", "-1", "HEAD").split()
        if target == os.environ["GITHUB_SHA"] and os.environ["GITHUB_REF"] == "refs/heads/master":
            repo = os.environ["GITHUB_REPOSITORY"]
            if sys.argv[1:] == ["baseline"]:
                base = select_baseline(
                    _fetch,
                    repo,
                    int(os.environ["GITHUB_RUN_ID"]),
                    recovery=os.environ["GITHUB_EVENT_NAME"] == "workflow_dispatch",
                    requested=os.environ.get("RECOVERY_BASE", "").strip(),
                )
                if base:
                    _git("merge-base", "--is-ancestor", base, target)
                    print(base)
                    return 0
            elif not sys.argv[1:] and os.environ["DEPLOYED_BASE"] == os.environ["PUSH_BASE"]:
                tree = _git("rev-parse", "HEAD^{tree}")
                result = verified_premerge(
                    _fetch, repo, target, os.environ["DEPLOYED_BASE"], parents, tree
                )
                if result:
                    run, attempt = result
                    print(f"Premerge CI {run}, attempt {attempt}, tree {tree}.")
                    return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Unable to verify deploy evidence ({type(error).__name__}).", file=sys.stderr)
    if sys.argv[1:] == ["baseline"]:
        print(
            "No verified deployed baseline (or it is not an ancestor). "
            "If deployment history is unavailable, use verified recovery_base on manual master.",
            file=sys.stderr,
        )
    else:
        print(
            "Push does not have exact premerge CI from the last successful deployment. "
            "Use manual Deploy on master for authorized full recovery.",
            file=sys.stderr,
        )
    return 1


if __name__ == "__main__":
    sys.exit(main())
