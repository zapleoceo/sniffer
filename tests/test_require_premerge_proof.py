"""Deployment trusts the green full run on the head of the merged pull request."""

from __future__ import annotations

import subprocess
import sys
from email.message import Message
from urllib.error import HTTPError

import pytest

from scripts import require_premerge_proof as proof

REPO = "zapleoceo/sniffer"
API = f"/repos/{REPO}"
BASE, HEAD, TREE, TARGET, NEXT = (digit * 40 for digit in "abcde")
REPOSITORY = {"full_name": REPO}


def _verify(target: str, base: str, head: str, parents: list[str], **changed: object) -> int | None:
    names = changed.pop("jobs", sorted(proof.REQUIRED))
    assert isinstance(names, list)
    run: proof.Row = {
        "id": 100,
        "path": proof.WORKFLOW,
        "event": "pull_request",
        "head_sha": head,
        "head_repository": REPOSITORY,
        "repository": REPOSITORY,
        "status": "completed",
        "conclusion": "success",
        **changed,
    }
    pull = {
        "head": {"sha": head, "repo": REPOSITORY},
        "base": {"ref": "master", "repo": REPOSITORY},
        "merge_commit_sha": target,
        "state": "closed",
        "merged_at": "2026-12-29T11:05:00Z",
    }
    runs = f"{API}/actions/workflows/quality.yml/runs"
    responses: dict[str, object] = {
        f"{API}/commits/{target}/pulls?per_page=100": [pull],
        f"{runs}?event=pull_request&head_sha={head}&per_page=100": {"workflow_runs": [run]},
        f"{API}/actions/runs/100/jobs?per_page=100": {
            "jobs": [{"name": name, "conclusion": "success"} for name in names]
        },
    }
    return proof.verified_premerge(responses.__getitem__, REPO, target, base, parents)


def test_two_pull_requests_with_their_own_green_runs_land_one_after_another() -> None:
    assert _verify(TARGET, BASE, HEAD, [BASE, HEAD]) == 100
    # второй прогон сделан на BASE, до первого слияния
    assert _verify(NEXT, TARGET, TREE, [TARGET, TREE]) == 100
    assert _verify(NEXT, TARGET, TREE, [TARGET]) == 100  # squash


@pytest.mark.parametrize(
    "changed",
    [
        {"conclusion": "failure"},
        {"path": ".github/workflows/other.yml"},
        {"head_repository": {"full_name": "fork/sniffer"}},
        {"jobs": ["секретов в диффе нет"]},
    ],
    ids=["red", "other-workflow", "fork", "draft-run"],
)
def test_a_merge_without_a_green_full_run_is_not_deployed(changed: dict[str, object]) -> None:
    assert _verify(TARGET, BASE, HEAD, [BASE, HEAD], **changed) is None


def test_a_push_of_several_commits_is_not_deployed() -> None:
    assert _verify(TARGET, BASE, HEAD, [TREE, HEAD]) is None


@pytest.mark.parametrize(("case", "expected"), [("gap", BASE), ("retry", HEAD), ("none", None)])
def test_production_baseline_uses_successful_job_attempt(case: str, expected: str | None) -> None:
    repository = {"full_name": REPO}
    seen: list[str] = []

    def run(number: int, sha: str, stamp: str, **extra: object) -> proof.Row:
        return {
            "id": number,
            "head_sha": sha,
            "head_branch": "master",
            "event": "push",
            "path": proof.DEPLOY_WORKFLOW,
            "repository": repository,
            "head_repository": repository,
            "run_attempt": 1,
            "updated_at": stamp,
            **extra,
        }

    def job(number: int, attempt: int, sha: str, stamp: str, status: str) -> proof.Row:
        return {
            "name": proof.DEPLOY_JOB,
            "head_sha": sha,
            "run_id": number,
            "run_attempt": attempt,
            "status": "completed",
            "conclusion": status,
            "completed_at": stamp,
        }

    base_at, failed_at, retry_at, recent = (
        f"2026-12-27T11:{minutes}:00Z" for minutes in ("01", "05", "20", "30")
    )
    runs = [
        run(104, TARGET, recent),
        run(103, TREE, recent, event="workflow_dispatch", head_branch="dev"),
        run(102, HEAD, retry_at, run_attempt=2),
        run(101, TREE, failed_at),
        run(100, BASE, base_at, run_attempt=2),
    ]
    if case == "none":
        runs.pop()
    if case == "retry":
        runs.append(run(99, HEAD, recent, run_attempt=2))
    jobs = {
        (102, 2): job(102, 2, HEAD, retry_at, "failure"),
        (102, 1): job(102, 1, HEAD, failed_at, "failure"),
        (101, 1): job(101, 1, TREE, failed_at, "skipped"),
        (100, 2): job(100, 2, BASE, base_at, "failure"),
        (100, 1): job(100, 1, BASE, base_at, "success"),
        (99, 2): job(99, 2, HEAD, recent, "success"),
    }
    responses = {
        f"{API}/actions/workflows/deploy.yml/runs?branch=master&per_page=100&page=1": {
            "total_count": len(runs),
            "workflow_runs": runs,
        },
    } | {
        f"{API}/actions/runs/{number}/attempts/{attempt}/jobs?per_page=100": {
            "total_count": 1,
            "jobs": [evidence],
        }
        for (number, attempt), evidence in jobs.items()
    }

    def fetch(path: str) -> proof.Row:
        seen.append(path)
        return responses[path]

    assert proof.deployed_base(fetch, REPO, current_run=104) == expected
    assert not any("/runs/104/" in path or "/runs/103/" in path for path in seen)


@pytest.mark.parametrize("event", ["push", "workflow_dispatch"])
def test_the_baseline_is_the_last_successful_deploy(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], event: str
) -> None:
    monkeypatch.setattr(sys, "argv", ["require_premerge_proof.py", "baseline"])
    for name, value in {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_SHA": TARGET,
        "GITHUB_REF": "refs/heads/master",
        "GITHUB_RUN_ID": "104",
        "GITHUB_EVENT_NAME": event,
    }.items():
        monkeypatch.setenv(name, value)
    git = {
        ("rev-list", "--parents", "-1", "HEAD"): f"{TARGET} {HEAD}",
        ("merge-base", "--is-ancestor", BASE, TARGET): "",
    }
    monkeypatch.setattr(proof, "_git", lambda *args: git[args])
    monkeypatch.setattr(proof, "deployed_base", lambda *_: BASE)
    assert proof.main() == 0
    assert capsys.readouterr().out.strip() == BASE


@pytest.mark.parametrize(
    ("known", "recovery", "requested", "expected"),
    [
        (BASE, True, "", BASE),
        (BASE, True, BASE, BASE),
        (BASE, True, HEAD, ValueError),
        (None, True, HEAD, HEAD),
        (None, True, "", None),
        (None, False, HEAD, ValueError),
        (None, True, HEAD[:10], ValueError),
        (proof.DeployHistoryUnavailable("history capped"), True, HEAD, HEAD),
        (HTTPError("https://api.github.com", 404, "gone", Message(), None), True, HEAD, HEAD),
        (
            HTTPError("https://api.github.com", 403, "denied", Message(), None),
            True,
            HEAD,
            HTTPError,
        ),
        (ValueError("inconsistent response"), True, HEAD, ValueError),
    ],
)
def test_recovery_base_cannot_override_a_known_deployment(
    monkeypatch: pytest.MonkeyPatch,
    known: str | BaseException | None,
    recovery: bool,
    requested: str,
    expected: str | type[Exception] | None,
) -> None:
    def history(*_args: object) -> str | None:
        if isinstance(known, BaseException):
            raise known
        return known

    monkeypatch.setattr(proof, "deployed_base", history)
    responses: dict[str, proof.Row] = {}
    fetch = responses.__getitem__
    if isinstance(expected, type):
        with pytest.raises(expected):
            proof.select_baseline(fetch, REPO, 104, recovery=recovery, requested=requested)
    else:
        assert (
            proof.select_baseline(fetch, REPO, 104, recovery=recovery, requested=requested)
            == expected
        )


def test_manual_fallback_rejects_a_sha_outside_target_history(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["require_premerge_proof.py", "baseline"])
    for name, value in {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_SHA": TARGET,
        "GITHUB_REF": "refs/heads/master",
        "GITHUB_RUN_ID": "104",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "RECOVERY_BASE": BASE,
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(proof, "deployed_base", lambda *_: None)

    def git(*args: str) -> str:
        if args == ("rev-list", "--parents", "-1", "HEAD"):
            return f"{TARGET} {HEAD}"
        assert args == ("merge-base", "--is-ancestor", BASE, TARGET)
        raise subprocess.CalledProcessError(1, "git merge-base")

    monkeypatch.setattr(proof, "_git", git)
    assert proof.main() == 1
    assert capsys.readouterr().out == ""
