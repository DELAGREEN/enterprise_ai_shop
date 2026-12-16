#!/usr/bin/env bash
# Скачивание весов Inkling 2 Mini (GGUF) для офлайн-режима compose-inkling.yml.
#
# По умолчанию compose-inkling.yml тянет веса сам: llama.cpp стартует с -hf
# и кладёт скачанное в LLAMA_CACHE (/opt/.cache/llama.cpp на хосте).
# Этот скрипт нужен, если на сервере нет интернета, либо хочется заранее
# проверить целостность файлов.
#
# Использование:
#   ./fetch-inkling-weights.sh                       # -> /home/user/models/inkling
#   ./fetch-inkling-weights.sh /opt/.cache/inkling   # свой каталог
#
# После скачивания в compose-inkling.yml нужно примонтировать каталог в /models
# и вернуть в command: -m /models/... --mmproj ... --model-draft ...

set -euo pipefail

DEST="${1:-/home/user/models/inkling}"
BASE="https://huggingface.co/unsloth/Inkling-2-Mini-GGUF/resolve/main"

# файл:эталонный размер в байтах (сверено с readme-inkling.md)
FILES=(
  "Inkling-2-Mini-UD-Q4_K_M.gguf:16610544608"   # 15,5 GiB — основная модель
  "mmproj-BF16.gguf:641805760"                  # 0,6 GiB — картинки
  "dspark-Inkling-2-Mini-Q8_0.gguf:503889952"   # 0,5 GiB — драфтер (спек-декодинг)
)

mkdir -p "$DEST"
cd "$DEST"
echo "каталог: $DEST"

total=0
for spec in "${FILES[@]}"; do
    name="${spec%%:*}"
    want="${spec##*:}"
    total=$(( total + want ))

    echo "--- $name ($want байт)"
    if ! curl -fL -C - -O "$BASE/$name"; then
        echo "ОШИБКА: не скачался $name (повторите запуск — -C - продолжит с места обрыва)" >&2
        exit 1
    fi

    got="$(stat -c%s "$name")"
    if [[ "$got" != "$want" ]]; then
        echo "ОШИБКА: $name — $got байт, ожидалось $want. Повторите запуск, чтобы докачать." >&2
        exit 1
    fi
done

echo "ГОТОВО: ${#FILES[@]} файла(ов) на месте, ~$(( total / 1024 / 1024 / 1024 )) ГиБ в $DEST"
