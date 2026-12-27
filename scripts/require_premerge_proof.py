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
from urllib.parse import urlencode
from urllib.request import Request, urlopen

Row = dict[str, Any]
Fetch = Callable[[str], Any]
SHA = re.compile("[0-9a-f]{40}")
WORKFLOW = ".github/workflows/quality.yml"
REQUIRED = {"ruff · mypy · pytest", "секретов в диффе нет"}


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
            tree = _git("rev-parse", "HEAD^{tree}")
            repo, base = os.environ["GITHUB_REPOSITORY"], os.environ["PUSH_BASE"]
            result = verified_premerge(_fetch, repo, target, base, parents, tree)
            if result:
                run, attempt = result
                print(f"Premerge CI {run}, attempt {attempt}, tree {tree}.")
                return 0
    except (OSError, ValueError, TypeError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Unable to verify premerge CI ({type(error).__name__}).", file=sys.stderr)
    print(
        "No exact successful premerge proof. Deployment stopped. "
        "Use manual Deploy on master for authorized full recovery.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
