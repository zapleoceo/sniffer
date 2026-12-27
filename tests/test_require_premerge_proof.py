"""Deployment trusts the current full attempt on the exact merge tree."""

from __future__ import annotations

import subprocess
import sys
from email.message import Message
from urllib.error import HTTPError

import pytest

from scripts import require_premerge_proof as proof

REPO = "zapleoceo/sniffer"
API = f"/repos/{REPO}"
BASE, HEAD, TREE, MERGE, TARGET = (digit * 40 for digit in "abcde")
RUN = f"{API}/actions/runs/100"
RUNS = f"{API}/actions/workflows/quality.yml/runs?event=pull_request&head_sha={HEAD}&per_page=100"
JOBS = f"{RUN}/attempts/2/jobs?per_page=100"
ARTIFACTS = f"{RUN}/artifacts?per_page=100"
PULLS = f"{API}/commits/{TARGET}/pulls?per_page=100"
CHECKOUT = f"{API}/git/commits/{MERGE}"
MASTER = f"{API}/git/ref/heads/master"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("merge", (100, 2)),
        ("squash", (100, 2)),
        ("advanced_base", None),
        ("advanced_master", None),
        ("different_tree", None),
        ("checkout_parents", None),
        ("missing_receipt", None),
        ("wrong_attempt", None),
        ("duplicate_receipt", None),
        ("expired_receipt", None),
        ("partial_quality", None),
        ("late_quality", None),
        ("wrong_workflow", None),
        ("fork", None),
        ("rerun", None),
    ],
)
def test_verify_exact_premerge(case: str, expected: tuple[int, int] | None) -> None:
    repository = {"full_name": REPO}
    run = {
        "id": 100,
        "run_attempt": 2,
        "path": proof.WORKFLOW,
        "event": "pull_request",
        "head_sha": HEAD,
        "head_repository": repository,
        "repository": repository,
        "status": "completed",
        "conclusion": "success",
    }
    jobs = [
        {
            "name": name,
            "status": "completed",
            "conclusion": "success",
            "completed_at": "2026-12-27T11:00:00Z",
        }
        for name in ("ruff · mypy · pytest", "секретов в диффе нет")
    ]
    receipt: proof.Row = {
        "name": f"qa-checkout-2-{MERGE}-{BASE}-{HEAD}-{TREE}",
        "expired": False,
    }
    pull = {
        "head": {"sha": HEAD, "repo": repository},
        "base": {"ref": "master", "repo": repository},
        "merge_commit_sha": TARGET,
        "state": "closed",
        "merged_at": "2026-12-27T11:05:00Z",
    }
    checkout: proof.Row = {"parents": [{"sha": BASE}, {"sha": HEAD}], "tree": {"sha": TREE}}
    current = dict(run)
    master = {"object": {"sha": TARGET}}
    parents = [BASE, HEAD] if case != "squash" else [BASE]
    base, tree = BASE, TREE
    artifacts = [receipt]
    if case == "advanced_base":
        base = "f" * 40
    if case == "advanced_master":
        master["object"]["sha"] = "f" * 40
    if case == "different_tree":
        tree = "f" * 40
    if case == "checkout_parents":
        checkout["parents"] = [{"sha": HEAD}, {"sha": BASE}]
    if case == "missing_receipt":
        artifacts.clear()
    if case == "wrong_attempt":
        receipt["name"] = receipt["name"].replace("checkout-2", "checkout-1")
    if case == "duplicate_receipt":
        artifacts.append(dict(receipt))
    if case == "expired_receipt":
        receipt["expired"] = True
    if case == "partial_quality":
        jobs.pop()
    if case == "late_quality":
        jobs[0]["completed_at"] = "2026-12-27T11:06:00Z"
    if case == "wrong_workflow":
        run["path"] = ".github/workflows/other.yml"
    if case == "fork":
        run["head_repository"] = {"full_name": "fork/sniffer"}
    if case == "rerun":
        current["run_attempt"] = 3

    responses = {
        PULLS: [pull],
        RUNS: {"total_count": 1, "workflow_runs": [run]},
        ARTIFACTS: {"total_count": len(artifacts), "artifacts": artifacts},
        JOBS: {"total_count": len(jobs), "jobs": jobs},
        CHECKOUT: checkout,
        RUN: current,
        MASTER: master,
    }
    result = proof.verified_premerge(responses.__getitem__, REPO, TARGET, base, parents, tree)
    assert result == expected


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


@pytest.mark.parametrize("manual", [False, True])
def test_failed_release_before_target_requires_manual_roll_forward(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], manual: bool
) -> None:
    monkeypatch.setattr(
        sys, "argv", ["require_premerge_proof.py", *(["baseline"] if manual else [])]
    )
    for name, value in {
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_SHA": TARGET,
        "GITHUB_REF": "refs/heads/master",
        "GITHUB_RUN_ID": "104",
        "GITHUB_EVENT_NAME": "workflow_dispatch" if manual else "push",
        "PUSH_BASE": HEAD,
        "DEPLOYED_BASE": BASE,
    }.items():
        monkeypatch.setenv(name, value)
    git = {
        ("rev-list", "--parents", "-1", "HEAD"): f"{TARGET} {HEAD}",
        ("merge-base", "--is-ancestor", BASE, TARGET): "",
    }
    monkeypatch.setattr(proof, "_git", lambda *args: git[args])
    monkeypatch.setattr(proof, "deployed_base", lambda *_: BASE)
    assert proof.main() == (0 if manual else 1)
    assert capsys.readouterr().out.strip() == (BASE if manual else "")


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
