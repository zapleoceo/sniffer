#!/usr/bin/env bash
# Код источников, верификатора, воронки и дашборда меняется вместе с docs/.
# Общий для deploy.yml и scripts/preflight.sh. usage: ci_gate_docs.sh BASE HEAD
set -euo pipefail
BASE="${1:?BASE}"; HEAD="${2:?HEAD}"
CHANGED="$(git diff --name-only "$BASE" "$HEAD")"
echo "== изменённые файлы =="
echo "$CHANGED"

# dashboard/ в списке наравне с воронкой: страница владельца — это
# тоже поведение системы, и её модель угроз обязана быть описана.
CODE="$(echo "$CHANGED" | grep -E '^src/sniffer/(sources|search|verifier|pipeline|dashboard)/' || true)"
DOCS="$(echo "$CHANGED" | grep -E '^docs/.*\.md$' || true)"

if [ -n "$CODE" ] && [ -z "$DOCS" ]; then
  echo "::error::поведение системы изменилось, а её описание — нет."
  echo
  echo "Изменены файлы, за которыми docs/ обязан следовать:"
  echo "$CODE" | sed 's/^/  /'
  echo
  echo "В docs/ изменений в этом диффе нет. Правило — CLAUDE.md,"
  echo "Definition of Done, пункт 3: документация обновляется в том же"
  echo "коммите, что и код. Разъехавшаяся документация хуже отсутствующей:"
  echo "ей верят."
  echo
  echo "Что обновить: docs/spec-v2.md (источники, планировщик, verifier),"
  echo "docs/architecture.md (воронка), docs/dashboard.md (интерфейс"
  echo "владельца), docs/deploy.md (если изменился состав сервисов)."
  exit 1
fi

echo "docs-gate пройден"
