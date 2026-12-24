#!/usr/bin/env bash
# Быстрая проверка HEAD против origin/master: те же гейты, что в CI, затем связанные тесты.
# Запускает git-хук scripts/hooks/pre-push, вручную: bash scripts/preflight.sh
# Код: 1 — есть ошибка, 0 — ошибок нет, непроверенное перечислено. Итог даёт CI.
set -uo pipefail
cd "$(git rev-parse --show-toplevel)" || exit 2
timeout 30 git fetch -q origin master || echo "WARN: origin/master не обновлён, база может быть старой"
HEAD="$(git rev-parse HEAD)"
BASE="$(git merge-base origin/master HEAD)" || exit 2

# uv и окружение по uv.lock живут в кэше пользователя: первый раз около минуты, потом секунда.
CACHE="${XDG_CACHE_HOME:-$HOME/.cache}/sniffer-ci"
PY=python; "$PY" -c '' 2>/dev/null || PY=python3
if ! command -v uv >/dev/null; then
  [ -d "$CACHE/uv" ] || timeout 150 "$PY" -m pip install -q --disable-pip-version-check --target "$CACHE/uv" uv \
    || rm -rf "$CACHE/uv"
  PATH="$CACHE/uv/bin:$PATH"
fi
export UV_PROJECT_ENVIRONMENT="$CACHE/env-$(git rev-parse HEAD:uv.lock | cut -c1-12)"
READY=0
# Сначала из кэша, без сети. Не вышло — скачать, но не дольше предела.
TOOLS='uv sync -q --frozen --extra dev --no-install-project'
if UV_OFFLINE=1 bash -c "$TOOLS" >/dev/null 2>&1 || timeout 150 bash -c "$TOOLS" >/dev/null; then
  READY=1
  export UV_OFFLINE=1
  touch "$UV_PROJECT_ENVIRONMENT"
  find "$CACHE" -maxdepth 1 -name 'env-*' -mtime +30 -exec rm -rf {} +
  PATH="$UV_PROJECT_ENVIRONMENT/bin:$UV_PROJECT_ENVIRONMENT/Scripts:$PATH"
fi
export PYTHONPATH=src PYTHONIOENCODING=utf-8

# Гейты независимы, поэтому идут одновременно, а печатаются по порядку.
LOGS="$(mktemp -d)"; trap 'rm -rf "$LOGS"' EXIT
declare -a GATES=() PIDS=()
gate() { "${@:2}" > "$LOGS/${#GATES[@]}" 2>&1 & PIDS+=($!); GATES+=("$1"); }
gate "документация" bash scripts/ci_gate_docs.sh "$BASE" "$HEAD"
gate "секреты" bash scripts/ci_gate_secrets.sh "$BASE" "$HEAD"
if [ "$READY" -eq 1 ]; then
  gate "ruff check" ruff check .
  gate "ruff format" ruff format --check .
  export MYPY_CACHE_DIR="$CACHE/mypy"
  gate "mypy" timeout 60 python -m mypy src tests
fi
FAILED=0
for i in "${!GATES[@]}"; do
  wait "${PIDS[$i]}"; code=$?
  case $code in
    0) echo "ok    ${GATES[$i]}" ;;
    124) echo "НЕ ПРОВЕРЕНО: ${GATES[$i]}, не хватило времени" ;;
    *) echo "ОШИБКА ${GATES[$i]}"; cat "$LOGS/$i"; FAILED=1 ;;
  esac
done
[ "$FAILED" -eq 0 ] || exit 1
[ "$READY" -eq 1 ] || { echo "НЕ ПРОВЕРЕНО: оформление, типы и тесты: окружение uv не установилось"; exit 0; }

LIMIT="${PREFLIGHT_TEST_LIMIT:-50}"
# Второй, жёсткий предел — на случай зависшего теста. В нём есть запас на сверку падений с BASE.
timeout -k 5 $((LIMIT + 60)) python scripts/affected_tests.py "$BASE" "$HEAD" --limit "$LIMIT"
case $? in
  0|3) exit 0 ;;
  1) exit 1 ;;
  *) echo "НЕ ПРОВЕРЕНО: тесты зависли или не запустились"; exit 0 ;;
esac
