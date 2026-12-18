#!/usr/bin/env bash
# Переключение инференса между профилями compose.
#
#   ./switch-inference.sh qwen                 # vLLM: Qwen3.5-9B + Qwen3-Embedding
#   ./switch-inference.sh inkling              # llama.cpp: Inkling 2 Mini
#   ./switch-inference.sh embedding-ru         # vLLM: deepvk/USER-bge-m3 (отдельно)
#   ./switch-inference.sh inkling embedding-ru # Inkling + русский эмбеддер (влезают вместе)
#   ./switch-inference.sh off                  # погасить все модели, инфраструктуру не трогаем
#
# Что нельзя: qwen вместе с inkling (две большие модели в 24 ГБ не влезают),
# qwen вместе с embedding-ru (0.87 + 0.11 + 0.07 > 1.0 по gpu-memory-utilization).
#
# Почему скрипт, а не просто `up --profile`: у Qwen важен порядок — генератор,
# ожидание healthy, потом эмбеддинг (иначе эмбеддингу не хватает памяти при
# прогреве генератора, см. restart-vllm.sh и readme-gpu-cdi.md).

set -euo pipefail

COMPOSE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WAIT_SECONDS="${WAIT_SECONDS:-1800}"

compose() {
    docker compose -f "$COMPOSE_DIR/docker-compose.yml" \
        --profile qwen --profile inkling --profile embedding-ru "$@"
}

usage() {
    cat >&2 <<'USAGE'
usage: switch-inference.sh <qwen|inkling|embedding-ru|off> [embedding-ru]

  qwen                  vLLM: vllm-generate + vllm-embedding
  inkling               llama.cpp: inkling
  embedding-ru          vLLM: deepvk/USER-bge-m3 (можно вместе с inkling)
  inkling embedding-ru  Inkling + русский эмбеддер одновременно
  off                   остановить все модели, инфраструктуру не трогать

Замечания:
  - qwen и inkling вместе нельзя (VRAM 24 ГБ);
  - qwen + embedding-ru тоже не влезает (0.87 + 0.11 + 0.07 > 1.0);
  - порядок старта для qwen: генератор -> healthy -> эмбеддинг.
USAGE
}

has_healthcheck() {
    [[ "$(docker inspect --format '{{if .State.Health}}yes{{else}}no{{end}}' "$1" 2>/dev/null || echo no)" == "yes" ]]
}

wait_healthy() {
    local name="$1"
    if ! has_healthcheck "$name"; then
        echo "  $name: запущен (healthcheck не задан)"
        return 0
    fi
    echo "  $name: ждём healthy (до ${WAIT_SECONDS}s; первый старт может качать веса)"
    local deadline=$(( SECONDS + WAIT_SECONDS )) next_note=30 warned_unhealthy=0
    while (( SECONDS < deadline )); do
        local status state
        status="$(docker inspect --format='{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2>/dev/null || echo missing)"
        state="$(docker inspect --format='{{.State.Status}}' "$name" 2>/dev/null || echo missing)"
        case "$status" in
            healthy) echo "  $name: healthy"; return 0 ;;
            missing|none) echo "  $name: контейнер не найден — запустите его через compose" >&2; return 1 ;;
        esac
        case "$state" in
            exited|dead|restarting)
                echo "  $name: $state — см. docker logs $name" >&2
                docker logs --tail 20 "$name" >&2 || true
                return 1
                ;;
        esac
        # unhealthy при загрузке модели — нормально (health отдаёт 503),
        # поэтому не выходим, а ждём дальше до таймаута
        if [[ "$status" == "unhealthy" ]] && (( ! warned_unhealthy )); then
            echo "  $name: сейчас unhealthy — если это первая загрузка, это ожидаемо"
            warned_unhealthy=1
        fi
        if (( SECONDS >= next_note )); then
            echo "  $name: $status…"
            next_note=$(( SECONDS + 60 ))
        fi
        sleep 5
    done
    echo "  $name: не стал healthy за ${WAIT_SECONDS}s (см. docker logs $name)" >&2
    return 1
}

stop_models() {
    (($#)) || return 0
    compose stop "$@" >/dev/null 2>&1 || true
}

# ─── разбор аргументов ────────────────────────────────────────────────
(($#)) || { usage; exit 2; }

want_qwen=0 want_inkling=0 want_embedding_ru=0 want_off=0

for arg in "$@"; do
    case "$arg" in
        qwen)         want_qwen=1 ;;
        inkling)      want_inkling=1 ;;
        embedding-ru) want_embedding_ru=1 ;;
        off)          want_off=1 ;;
        -h|--help)    usage; exit 0 ;;
        *) echo "неизвестный аргумент: $arg" >&2; usage; exit 2 ;;
    esac
done

if (( want_off )); then
    if (( want_qwen || want_inkling || want_embedding_ru )); then
        echo "off нельзя сочетать с моделями" >&2
        exit 2
    fi
    echo "останавливаю все модели"
    stop_models inkling vllm-generate vllm-embedding embedding-ru
    echo "готово: модели остановлены (инфраструктура работает)"
    exit 0
fi

if (( want_qwen && want_inkling )); then
    echo "qwen и inkling вместе не влезают в 24 ГБ — выберите одну модель" >&2
    exit 2
fi

if (( want_qwen && want_embedding_ru )); then
    echo "qwen + embedding-ru не влезают: 0.87 + 0.11 + 0.07 > 1.0 GPU" >&2
    echo "либо qwen (со своим эмбеддингом), либо inkling + embedding-ru" >&2
    exit 2
fi

# ─── остановка лишнего ────────────────────────────────────────────────
to_stop=()
(( want_inkling ))      || to_stop+=(inkling)
(( want_qwen ))         || to_stop+=(vllm-generate vllm-embedding)
(( want_embedding_ru )) || to_stop+=(embedding-ru)

if ((${#to_stop[@]})); then
    echo "освобождаю GPU: ${to_stop[*]}"
    stop_models "${to_stop[@]}"
fi

# ─── запуск запрошенного ──────────────────────────────────────────────
# У Qwen строгий порядок: генератор должен прогреться до старта эмбеддинга.
if (( want_qwen )); then
    echo "1/2 поднимаю vllm-generate"
    compose up -d vllm-generate >/dev/null
    wait_healthy vllm-generate
    echo "2/2 поднимаю vllm-embedding"
    compose up -d vllm-embedding >/dev/null
    wait_healthy vllm-embedding
fi

# Inkling и embedding-ru друг другу не мешают: поднимаем оба сразу,
# ожидание — параллельно по списку.
started=()
if (( want_inkling )); then
    echo "поднимаю inkling"
    compose up -d inkling >/dev/null
    started+=(inkling)
fi

if (( want_embedding_ru )); then
    echo "поднимаю embedding-ru"
    compose up -d embedding-ru >/dev/null
    started+=(embedding-ru)
fi

for svc in "${started[@]}"; do
    wait_healthy "$svc"
done

echo "готово: $(docker ps --format '{{.Names}}' | grep -E '^(vllm-|inkling$|embedding-ru$)' | sort | tr '\n' ' ')"