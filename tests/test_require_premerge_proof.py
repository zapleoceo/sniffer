"""Deployment trusts the current full attempt on the exact merge tree."""

from __future__ import annotations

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
