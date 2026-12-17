#!/usr/bin/env bash
# Переключение инференса между профилями compose:
#
#   ./switch-inference.sh qwen          # vLLM: Qwen3.5-9B + Qwen3-Embedding
#   ./switch-inference.sh inkling       # llama.cpp: Inkling 2 Mini
#   ./switch-inference.sh embedding-ru  # vLLM: deepvk/USER-bge-m3 (рядом с qwen/inkling)
#   ./switch-inference.sh off           # погасить все модели, инфраструктуру не трогаем
#
# Почему скрипт, а не просто `up --profile`: на одной карте (24 ГБ) модели
# не сосуществуют, а у Qwen важен порядок — генератор, ожидание healthy,
# потом эмбеддинг (иначе эмбеддингу не хватает памяти при прогреве генератора,
# см. restart-vllm.sh и readme-gpu-cdi.md).

set -euo pipefail

COMPOSE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WAIT_SECONDS="${WAIT_SECONDS:-300}"

compose() {
    docker compose -f "$COMPOSE_DIR/docker-compose.yml" --profile qwen --profile inkling --profile embedding-ru "$@"
}

wait_healthy() {
    local name="$1" deadline=$(( SECONDS + WAIT_SECONDS ))
    while (( SECONDS < deadline )); do
        local status
        status="$(docker inspect --format='{{.State.Health.Status}}' "$name" 2>/dev/null || echo missing)"
        if [[ "$status" == "healthy" ]]; then
            echo "  $name: healthy"
            return 0
        fi
        if [[ "$status" == "exited" ]]; then
            echo "  $name: exited — см. docker logs $name" >&2
            docker logs --tail 20 "$name" >&2 || true
            return 1
        fi
        sleep 5
    done
    echo "  $name: не стал healthy за ${WAIT_SECONDS}s" >&2
    return 1
}

stop_models() {
    compose stop "$@" >/dev/null 2>&1 || true
}

case "${1:-}" in
    qwen)
        echo "1/3 освобождаю GPU (inkling, embedding-ru)"
        stop_models inkling embedding-ru
        echo "2/3 поднимаю vllm-generate"
        compose up -d vllm-generate >/dev/null
        wait_healthy vllm-generate
        echo "3/3 поднимаю vllm-embedding"
        compose up -d vllm-embedding >/dev/null
        wait_healthy vllm-embedding
        ;;
    inkling)
        echo "1/2 освобождаю GPU (vllm-generate, vllm-embedding, embedding-ru)"
        stop_models vllm-generate vllm-embedding embedding-ru
        echo "2/2 поднимаю inkling"
        compose up -d inkling >/dev/null
        ;;
    embedding-ru)
        echo "останавливаю inkling (llama.cpp), поднимаю embedding-ru"
        stop_models inkling
        compose up -d embedding-ru >/dev/null
        wait_healthy embedding-ru
        ;;
    off)
        echo "останавливаю все модели"
        stop_models inkling vllm-generate vllm-embedding embedding-ru
        ;;
    *)
        echo "usage: $0 qwen|inkling|embedding-ru|off" >&2
        exit 2
        ;;
esac

echo "готово: $(case "${1:-}" in qwen) echo 'qwen';; inkling) echo 'inkling';; embedding-ru) echo 'embedding-ru';; off) echo 'модели остановлены';; esac)"