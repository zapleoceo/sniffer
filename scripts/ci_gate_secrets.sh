#!/usr/bin/env bash
# Секреты в добавленных строках. Общий для quality.yml и scripts/preflight.sh.
# usage: ci_gate_secrets.sh BASE HEAD
set -euo pipefail
BASE="${1:?BASE}"; HEAD="${2:?HEAD}"
FILES="$(git diff --name-only --diff-filter=ACMR "$BASE" "$HEAD" || true)"
[ -n "$FILES" ] || { echo "дифф пуст"; exit 0; }

fail=0

BAD_NAMES="$(echo "$FILES" | grep -E '(^|/)\.env$|(^|/)\.env\.(local|prod|production)$|\.session$|\.session-journal$|(^|/)id_(rsa|ed25519)$' || true)"
if [ -n "$BAD_NAMES" ]; then
  echo "::error::в дифф попали файлы, которых в репозитории быть не должно:"
  echo "$BAD_NAMES"
  fail=1
fi

# Шаблоны намеренно конкретные: заголовок приватного ключа, ключ
# Google, токен бота Telegram, ключ OpenAI-подобного вида.
PATTERNS='BEGIN (RSA|OPENSSH|EC|DSA|PGP) PRIVATE KEY|AIza[0-9A-Za-z_-]{35}|[0-9]{8,10}:AA[0-9A-Za-z_-]{33}|sk-[A-Za-z0-9]{32,}'

while IFS= read -r f; do
  [ -n "$f" ] || continue
  [ -f "$f" ] || continue
  case "$f" in .github/workflows/*) continue;; esac
  # не grep -q: ранний выход роняет git diff по SIGPIPE, и с pipefail секрет не виден
  if git diff -U0 "$BASE" "$HEAD" -- "$f" | grep -E "^\+" | grep -E "$PATTERNS" >/dev/null; then
    echo "::error file=$f::похоже на секрет в добавленных строках"
    fail=1
  fi
done <<< "$FILES"

if [ "$fail" -ne 0 ]; then
  echo "Секрет из истории не удаляется через git rm — его надо ротировать."
  exit 1
fi
echo "секретов не нашёл"
