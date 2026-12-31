"""Public catalogue rollout is an explicit, reviewable compose contract."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

COMPOSE = Path(__file__).parents[1] / "docker-compose.yml"
DEPLOY = Path(__file__).parents[1] / "infra" / "deploy.sh"
WORKFLOW = Path(__file__).parents[1] / ".github" / "workflows" / "deploy.yml"


def _service_block(name: str) -> str:
    lines = COMPOSE.read_text(encoding="utf-8").splitlines()
    start = lines.index(f"  {name}:")
    end = next(
        (
            index
            for index in range(start + 1, len(lines))
            if lines[index].startswith("  ")
            and not lines[index].startswith("    ")
            and lines[index].strip()
            and not lines[index].lstrip().startswith("#")
        ),
        len(lines),
    )
    return "\n".join(lines[start:end])


def test_public_bot_answers_from_the_listings_catalogue() -> None:
    """Владелец 12.09.2026: ответ — из своей базы, без живого обхода групп."""
    bot = _service_block("bot")

    assert "CATALOG_MODE: ${CATALOG_MODE:-listings}" in bot
    assert 'AGENT_COLLECTOR_ENABLED: "true"' in bot


def test_hourly_collector_is_enabled_in_its_profile() -> None:
    collector = _service_block("agent-collector")

    assert 'profiles: ["agent-catalog"]' in collector
    assert 'AGENT_COLLECTOR_ENABLED: "true"' in collector


def test_join_preview_and_priority_are_enabled_with_a_reversible_compose_default() -> None:
    collector = _service_block("collector")
    dashboard = _service_block("dashboard")

    for service in (collector, dashboard):
        assert 'JOIN_PRIORITY_ENABLED: "${JOIN_PRIORITY_ENABLED:-true}"' in service
        assert 'JOIN_PREVIEW_SCAN_ENABLED: "${JOIN_PREVIEW_SCAN_ENABLED:-true}"' in service


@pytest.mark.skipif(shutil.which("docker") is None, reason="нужен Docker Compose")
@pytest.mark.parametrize("override, expected", [(None, "true"), ("false", "false")])
def test_join_rollout_renders_the_default_and_explicit_rollback(
    tmp_path: Path, override: str | None, expected: str
) -> None:
    """Проверяем итог Compose, а не только текст YAML и наследование якорей."""
    docker = shutil.which("docker")
    assert docker is not None
    compose = tmp_path / "docker-compose.yml"
    shutil.copyfile(COMPOSE, compose)
    # `env_file: .env` относится к каталогу compose-файла. Изолированная копия
    # не зависит от секретного или отсутствующего `.env` рабочего checkout.
    blank_env = tmp_path / ".env"
    blank_env.write_text("", encoding="utf-8")
    env = os.environ.copy()
    for key in ("JOIN_PRIORITY_ENABLED", "JOIN_PREVIEW_SCAN_ENABLED"):
        if override is None:
            env.pop(key, None)
        else:
            env[key] = override
    done = subprocess.run(  # noqa: S603
        [
            docker,
            "compose",
            "--env-file",
            str(blank_env),
            "-f",
            str(compose),
            "config",
            "--format",
            "json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env=env,
        timeout=60,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    services = json.loads(done.stdout)["services"]
    for service_name in ("collector", "dashboard"):
        rendered = services[service_name]["environment"]
        assert rendered["JOIN_PRIORITY_ENABLED"] == expected
        assert rendered["JOIN_PREVIEW_SCAN_ENABLED"] == expected


def test_deploy_includes_profile_and_rejects_idle_public_collector() -> None:
    deploy = DEPLOY.read_text(encoding="utf-8")

    assert 'COMPOSE_PROFILE_ARGS="--profile agent-catalog"' in deploy
    restart = "docker compose $COMPOSE_PROFILE_ARGS up -d --remove-orphans --no-build --pull never"
    assert restart in deploy
    assert 's.catalog_mode in ("catalog", "listings", "listings_pilot")' in deploy
    assert "s.agent_collector_enabled" in deploy
    assert "s.broker_project_key.strip()" in deploy


# ── вывод деплоя уходит в журнал ПУБЛИЧНОГО репозитория ──────────────────────
#
# Деплой печатал `docker compose logs --tail 50` на каждом запуске: 76 прогонов
# выложили id чатов, названия групп и параметры SQL. Читать журнал может любой
# залогиненный пользователь GitHub. Секретов там не нашли, но канал был открыт, и
# любая ошибка с параметрами уходила наружу автоматически.

FAKE_DOCKER = r"""
docker() {
  if [ "$*" = "compose ps --services" ]; then printf 'bot\nworker\n'; return 0; fi
  case "$*" in
    "compose logs"*) cat <<'LOG'
{"event": "history_synced", "level": "info", "chat": "-100SECRETCHAT", "title": "SECRETTITLE"}
{"event": "history_synced", "level": "info", "chat": "-100SECRETCHAT2"}
{"event": "join.failed", "level": "error", "detail": "SECRETDETAIL"}
{"event": "SECRETFREETEXT joined the chat", "level": "info"}
[parameters: ('SECRETSQLPARAM',)]
Traceback (most recent call last):
ERROR: relation "x" does not exist SECRETPG
LOG
    ;;
    *) echo "неожиданный вызов docker: $*" >&2; return 1 ;;
  esac
}
export -f docker
"""


def test_deploy_workflow_never_prints_container_logs() -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")

    assert "compose logs" not in workflow
    assert "docker logs" not in workflow
    assert "infra/deploy.sh --summary" in workflow


def test_deploy_script_reads_container_logs_only_to_count_them() -> None:
    """Единственный `docker compose logs` стоит в сводке, и его вывод уходит в переменную."""
    script = DEPLOY.read_text(encoding="utf-8")
    start = script.index("log_summary() {")
    end = script.index("\n}\n", start)
    calls = list(re.finditer(r"^(?!\s*info ).*(?:docker compose|docker) logs.*$", script, re.M))

    assert calls, "проверка не смотрит на то, что должна: вызова logs нет вовсе"
    for call in calls:
        assert start < call.start() < end, f"сырые логи вне сводки: {call.group(0).strip()}"
        assert re.match(r'\s*\w+="\$\(docker compose logs', call.group(0)), (
            f"вывод логов не уходит в переменную: {call.group(0).strip()}"
        )


@pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")
def test_the_log_summary_prints_counts_and_never_a_log_line(tmp_path: Path) -> None:
    """Подставной docker с «секретами» в логах: наружу выходят только числа и идентификаторы."""
    fake = tmp_path / "fake_docker.sh"
    fake.write_text(FAKE_DOCKER, encoding="utf-8", newline="\n")
    command = (
        f'source "{fake.as_posix()}" && '
        f'exec bash "{DEPLOY.as_posix()}" --summary "{tmp_path.as_posix()}"'
    )

    bash = shutil.which("bash")
    assert bash is not None
    done = subprocess.run(  # noqa: S603
        [bash, "-c", command], capture_output=True, text=True, encoding="utf-8", timeout=60
    )

    assert done.returncode == 0, done.stderr
    assert "SECRET" not in done.stdout + done.stderr, "в вывод попала строка лога"
    assert "Traceback" not in done.stdout
    assert "relation" not in done.stdout
    assert "history_synced=2" in done.stdout
    assert "join.failed=1" in done.stdout
    assert "ошибок 3" in done.stdout
    assert "joined" not in done.stdout, "название события, не похожее на идентификатор"


@pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")
@pytest.mark.parametrize("known_hosts", ["", "other.test ssh-ed25519 AAAA"])
def test_deploy_requires_a_pinned_host_before_writing_the_ssh_key(
    tmp_path: Path, known_hosts: str
) -> None:
    workflow = WORKFLOW.read_text(encoding="utf-8")
    assert "ssh-keyscan" not in workflow
    block = workflow.split("- name: Ключ и known_hosts\n", 1)[1]
    block = block.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
    script = "".join(line[10:] + "\n" for line in block.splitlines())
    bash = shutil.which("bash")
    assert bash is not None
    done = subprocess.run(  # noqa: S603
        [bash, "-ec", script],
        cwd=tmp_path,
        env=os.environ
        | {
            "SSH_HOST": "example.test",
            "SSH_PORT": "9617",
            "SSH_KNOWN_HOSTS": known_hosts,
            "SSH_PRIVATE_KEY": "synthetic",
            "RUNNER_TEMP": ".",
        },
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 1
    assert b"SSH_KNOWN_HOSTS" in done.stdout
    assert not (tmp_path / "sniffer_deploy_key").exists()


@pytest.mark.skipif(shutil.which("bash") is None, reason="нужен bash")
@pytest.mark.parametrize(
    ("code", "outside"),
    [
        ("10", True),
        ("15", True),
        ("20", True),
        ("21", True),
        ("41", True),
        ("255", True),
        ("", True),
        ("1", False),
        ("40", False),
    ],
)
def test_only_a_broken_change_is_named_for_revert(tmp_path: Path, code: str, outside: bool) -> None:
    text = WORKFLOW.read_text(encoding="utf-8").split("- name: Назвать правку для отката\n", 1)[1]
    block = text.split("        run: |\n", 1)[1].split("\n      - name:", 1)[0]
    script = "".join(line[10:] + "\n" for line in block.splitlines())
    bash = shutil.which("bash")
    assert bash is not None
    env = os.environ | {
        "CODE": code,
        "GITHUB_SHA": "a" * 40,
        "GITHUB_OUTPUT": "output",
        "GITHUB_STEP_SUMMARY": "summary",
        "RUNNER_TEMP": ".",
    }
    subprocess.run([bash, "-ec", script], cwd=tmp_path, env=env, check=True, timeout=30)  # noqa: S603
    assert ("git revert" not in (tmp_path / "summary").read_text(encoding="utf-8")) is outside
    assert (tmp_path / "output").exists() is outside


def test_deploy_runs_after_the_image_even_when_quality_is_skipped() -> None:
    """При push в master `quality` пропускается; выкладка из-за этого пропускаться не должна."""
    text = WORKFLOW.read_text(encoding="utf-8")
    deploy = text[text.index("\n  deploy:") :]
    head = deploy[: deploy.index("runs-on:")]
    assert "needs: image" in head
    assert "if: ${{ !cancelled() && needs.image.result == 'success' }}" in head
