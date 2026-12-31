"""Упавшая выкладка возвращает прежнюю версию: настоящий git, подставные docker и curl."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.deploy_support import DEPLOY, script
from tests.shell_support import needs_bash
from tests.sql_chain_support import ROOT

RETURN_TAG = "docker tag sniffer:previous sniffer:local"
RELEASE_IMAGE = "ghcr.io/zapleoceo/sniffer@sha256:" + "a" * 64

FAKE_DOCKER = r"""docker() {
echo "docker $*" >> "$CALLS"
case "$*" in
  "image inspect -f {{.Id}} sniffer:manual-previous") echo "${SAVED_IMAGE_ID:-sha256:old}" ;;
  "image inspect -f {{.Id}} sniffer:previous") echo sha256:old ;;
  "image inspect -f"*) echo "${IMAGE_REVISION:-$TARGET_SHA}" ;;
  "image inspect ghcr.io"*) return 1 ;;
  "pull ghcr.io"*) [ -z "${PULL_FAILS:-}" ] || return 1 ;;
  "tag sniffer:previous"*) [ -z "${RETURN_FAILS:-}" ] || return 1 ;;
  "compose exec"*"-At"*) echo pass ;;
  "exec"*) echo 99 ;;
  "compose ps -q"*) echo cid ;;
  "compose"*"config --services") echo bot ;;
  "inspect -f {{.Image}}"*) echo sha256:old ;;
  "inspect"*RestartCount*) echo "running 0" ;;
  "inspect"*) echo healthy ;;
esac
return 0
}
"""

FAKE_CURL = rf"""curl() {{
if [ -n "${{BROKEN:-}}" ] && ! grep -qx "{RETURN_TAG}" "$CALLS"; then return 22; fi
echo '{{"missing":[]}}'
}}
"""


class Server:
    """Каталог сервера на коммите `old`; в origin/master уже есть `new` и `next`."""

    def __init__(self, tmp: Path) -> None:
        self.origin, self.checkout = tmp / "origin", tmp / "server"
        self.calls = tmp / "calls.txt"
        self.calls.touch()
        self.root = tmp / "fs"
        for folder in (self.origin / "infra" / "sql", self.origin / "src", self.root):
            folder.mkdir(parents=True)
        # Functions take precedence over real curl.exe on Git Bash for Windows.
        self.shell_mocks = tmp / "shell-mocks.sh"
        shell_mocks = FAKE_DOCKER + FAKE_CURL + "sleep() { :; }\nflock() { :; }\n"
        self.shell_mocks.write_bytes(shell_mocks.encode())
        (self.origin / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
        (self.origin / "infra" / "sql" / "001_init.sql").write_text("select 1;\n", encoding="utf-8")
        (self.origin / ".gitignore").write_text(".env\n", encoding="utf-8")
        self.git(self.origin, "init", "-q", "-b", "master")
        self.old = self.commit("old")
        self.git(tmp, "clone", "-q", str(self.origin), str(self.checkout))
        (self.checkout / ".env").touch()
        self.new, self.next = self.commit("new"), self.commit("next")

    @staticmethod
    def git(cwd: Path, *args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@example.test")
        return subprocess.run(  # noqa: S603
            ["git", *identity, "-c", "commit.gpgsign=false", *args],  # noqa: S607
            cwd=cwd,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, text: str) -> str:
        (self.origin / "src" / "app.py").write_text(f"# {text}\n", encoding="utf-8")
        self.git(self.origin, "add", "-A")
        self.git(self.origin, "commit", "-q", "-m", text)
        return self.git(self.origin, "rev-parse", "HEAD")

    def head(self) -> str:
        return self.git(self.checkout, "rev-parse", "HEAD")

    def deploy(
        self, sha: str, *, image: str = RELEASE_IMAGE, **extra: str
    ) -> subprocess.CompletedProcess[str]:
        bash = shutil.which("bash")
        assert bash is not None
        env = os.environ | {
            "BASH_ENV": self.shell_mocks.as_posix(),
            "CALLS": self.calls.as_posix(),
            "FS_ROOT": self.root.as_posix(),
            "TARGET_SHA": sha,
            "DISK_LIMIT_PCT": "101",
            "DISK_WARN_PCT": "101",
            "SETTLE_S": "0",
            **extra,
        }
        image_args = ["--image", image] if image else []
        return subprocess.run(  # noqa: S603
            [bash, DEPLOY.as_posix(), *image_args, self.checkout.as_posix(), sha],
            env=env,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )


def test_the_returned_image_is_the_one_compose_runs() -> None:
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "image: sniffer:local" in compose
    assert "\nAPP_IMAGE=sniffer:local\n" in script()


@needs_bash
def test_a_failed_deploy_returns_the_previous_version(tmp_path: Path) -> None:
    server = Server(tmp_path)
    done = server.deploy(server.new, BROKEN="1")
    assert done.returncode == 40, done.stdout + done.stderr
    assert server.head() == server.old
    assert f"returned-sha: {server.old}" in done.stdout.splitlines()
    calls = server.calls.read_text(encoding="utf-8").splitlines()
    assert calls.index("docker tag sha256:old sniffer:previous") < calls.index(
        f"docker tag {RELEASE_IMAGE} sniffer:local"
    )
    after = calls[calls.index(RETURN_TAG) :]
    restart = (
        "docker compose --profile agent-catalog up -d --remove-orphans --no-build --pull never"
    )
    assert restart in after

    done = server.deploy(server.next)
    assert done.returncode == 0, done.stdout + done.stderr
    assert server.head() == server.next
    assert "returned-sha:" not in done.stdout
    assert f"deployed-image: {RELEASE_IMAGE}" in done.stdout.splitlines()


@needs_bash
@pytest.mark.parametrize("fault", [{"PULL_FAILS": "1"}, {"IMAGE_REVISION": "unexpected"}])
def test_unconfirmed_image_leaves_current_release_running(
    tmp_path: Path, fault: dict[str, str]
) -> None:
    server = Server(tmp_path)
    done = server.deploy(server.new, **fault)
    assert done.returncode == 21, done.stdout + done.stderr
    assert server.head() == server.old
    calls = server.calls.read_text(encoding="utf-8").splitlines()
    assert f"docker pull {RELEASE_IMAGE}" in calls
    assert not any(
        call.startswith("docker tag ") or " up -d" in call or "compose build" in call
        for call in calls
    )


@needs_bash
def test_manual_return_after_success_uses_the_saved_exact_image(tmp_path: Path) -> None:
    server = Server(tmp_path)
    done = server.deploy(server.new)
    assert done.returncode == 0, done.stdout + done.stderr
    receipt = server.checkout / ".git" / "sniffer-manual-rollback"
    assert receipt.read_text(encoding="utf-8").strip() == f"{server.old} sha256:old"

    rejected = server.deploy(
        server.old, image="", IMAGE_REVISION=server.new, SAVED_IMAGE_ID="sha256:other"
    )
    assert rejected.returncode == 21, rejected.stdout + rejected.stderr
    assert server.head() == server.new

    server.calls.write_text("", encoding="utf-8")
    done = server.deploy(server.old, image="", IMAGE_REVISION=server.new)
    assert done.returncode == 0, done.stdout + done.stderr
    assert server.head() == server.old
    calls = server.calls.read_text(encoding="utf-8").splitlines()
    assert "docker tag sha256:old sniffer:local" in calls
    assert not any(call.startswith("docker pull ") for call in calls)


@needs_bash
def test_a_failed_return_is_said_aloud(tmp_path: Path) -> None:
    server = Server(tmp_path)
    done = server.deploy(server.new, BROKEN="1", RETURN_FAILS="1")
    assert done.returncode == 40, done.stdout + done.stderr
    assert "НЕ УДАЛСЯ" in done.stderr
    assert "returned-sha:" not in done.stdout


@needs_bash
@pytest.mark.parametrize("warn", ["0", "101"])
def test_the_shared_cache_cleanup_runs_before_the_pull_and_after_the_deploy(
    tmp_path: Path, warn: str
) -> None:
    server = Server(tmp_path)
    cleanup = tmp_path / "cleanup.sh"
    cleanup.write_bytes(b'echo "cleanup $MIN_FREE_GB $BROKER_LOCK_WAIT_S" >> "$CALLS"\nexit 1\n')
    done = server.deploy(server.new, DISK_WARN_PCT=warn, SHARED_CLEANUP=cleanup.as_posix())
    assert done.returncode == 0, done.stdout + done.stderr
    calls = server.calls.read_text(encoding="utf-8").splitlines()
    pull = calls.index(f"docker pull {RELEASE_IMAGE}")
    assert calls[:pull].count("cleanup 12 180") == (warn == "0")
    assert calls[pull:].count("cleanup 12 180") == 1
    assert not any("compose build" in call for call in calls)
    assert not [call for call in calls if "builder prune" in call]
