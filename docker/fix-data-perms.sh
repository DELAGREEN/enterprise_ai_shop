#!/usr/bin/env bash
# Починка прав на data-каталоги langflow после развёртывания на новом сервере.
#
# Симптом в логах langflow:
#   FileNotFoundError: ... '/app/data/.cache/langflow'
#   PermissionError: [Errno 13] Permission denied: '/app/data/.cache'
#
# Причина: образ langflow-custom (langflowai/langflow:latest) работает от
# uid=1000(user), gid=0(root), HOME=/app/data и при старте создаёт
# $HOME/.cache/langflow. Каталоги ./langflow/* в compose — bind-mount'ы;
# если их создал Docker или развернули под root (root:root, 755), uid 1000
# писать в них не может.
#
# Использование:
#   sudo ./fix-data-perms.sh            # выставить 1000:0 и u+rwX,g+rwX
#   ./fix-data-perms.sh --dry-run       # только показать текущие права
#   sudo ./fix-data-perms.sh --owner 1000:0
#
# Подробности — docker/readme-deploy.md.

set -euo pipefail

OWNER="1000:0"
DRY_RUN=0
BASE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DIRS=(
  "langflow/langflow_data"
  "langflow/langflow_uploads"
  "langflow/chroma_db"
  "langflow/faiss_db"
  "langflow/fastembed_cache"
)

usage() {
  sed -n '2,24p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --owner)   OWNER="${2:?--owner требует uid:gid}"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "неизвестный аргумент: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ "$DRY_RUN" -eq 0 && "$EUID" -ne 0 ]]; then
  echo "нужен root (chown):  sudo $0 $*" >&2
  exit 1
fi

echo "каталог compose: $BASE"
echo "владелец:        $OWNER"

for rel in "${DIRS[@]}"; do
  dir="$BASE/$rel"
  if [[ "$DRY_RUN" -eq 1 ]]; then
    if [[ -d "$dir" ]]; then
      printf '  сейчас: %s\n' "$(stat -c '%A %u:%g' "$dir") $rel"
    else
      echo "  нет:    $rel (будет создан)"
    fi
    continue
  fi
  mkdir -p "$dir"
  chown -R "$OWNER" "$dir"
  chmod -R u+rwX,g+rwX "$dir"
  echo "  OK:     $rel"
done

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "(dry-run: ничего не менялось)"
  exit 0
fi

echo
echo "Готово. Пересоздайте контейнер langflow и проверьте логи:"
echo "  docker compose -f $BASE/docker-compose.yml up -d --force-recreate langflow"
echo "  docker logs -f langflow | head -40"
