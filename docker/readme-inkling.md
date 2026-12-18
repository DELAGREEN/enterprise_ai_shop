# Inkling 2 Mini — справочник по локальному развёртыванию

Справка по запуску модели **Thinking Machines Inkling 2 Mini** на RTX 4090
через `llama.cpp` в отдельном compose-стеке, с интеграцией в Langflow.

Дата составления: 04.12.2026. Все цифры — замеры на этом железе, не из документации.

Обновление 16.12.2026: веса по умолчанию тянет сам llama.cpp (`-hf`) в
`/opt/.cache/llama.cpp` (`LLAMA_CACHE`); офлайн-вариант с `/models` остался
как альтернатива.

---

## Содержание

1. [Кратко](#кратко)
2. [Что за модель](#что-за-модель)
3. [Метаданные GGUF](#метаданные-gguf)
4. [Контекст и KV-кэш](#контекст-и-kv-кэш)
5. [Производительность](#производительность)
6. [Файлы и образы](#файлы-и-образы)
7. [Эксплуатация](#эксплуатация)
8. [Интеграция с Langflow](#интеграция-с-langflow)
9. [Параметр reasoning_effort](#параметр-reasoning_effort)
10. [Почему не vLLM](#почему-не-vllm)
11. [Troubleshooting](#troubleshooting)
12. [Ссылки](#ссылки)

---

## Кратко

| Параметр | Значение |
|---|---|
| Модель | Inkling 2 Mini (`thinkingmachines/Inkling-2-Mini`) |
| Архитектура | `inkling2_loop` — looped transformer + MoE |
| Параметры | 26,4 млрд всего / **3,4 млрд активных** |
| Лицензия | Apache 2.0 |
| Нативный контекст | **1 048 576** токенов (1M) |
| Настроенный контекст | **65 536** токенов |
| Квант | `UD-Q4_K_M` (15,5 GiB) |
| Движок | llama.cpp `1.1.0-dev` build 12949 |
| Эндпоинт | `http://inkling:8080/v1` (в сети langflow)<br>`http://127.0.0.1:8090/v1` (с хоста) |
| Слотов | 4, непрерывный батчинг, общий KV-пул |
| Скорость декода | 84–139 tok/s (один пользователь) |
| Скорость префилла | ~3 000 tok/s |
| VRAM | 20 414 MiB из 24 564 |

---

## Что за модель

Младшая модель семейства Inkling от Thinking Machines Lab (стартап Миры
Мурати, экс-CTO OpenAI). Выпущена 20.11.2026, веса открыты.

**Ключевая особенность — зацикленный (looped) трансформер.** Слои 6–18
прокручиваются `loop.count = 3` раза, то есть модель «перечитывает»
собственные слои вместо наращивания глубины. Это даёт качество уровня
плотных моделей 27B при весе 26B и скорости MoE на 3,4B активных.

**Структура:**

- 24 блока, из них 13 прокручиваются 3 раза
- MoE: 128 экспертов, 8 активных на токен
- **Гибридное внимание: 20 слоёв со скользящим окном 1024, 4 слоя — полный контекст**
- Относительное внимание вместо RoPE (`rope.dimension_count = 0`)
- Мультимодальность: текст + изображения (нужен `mmproj`)

Гибридное внимание — то, что делает 1M контекста реальным: 5 из 6 слоёв
не хранят KV для всей истории, только окно 1024 токена.

---

## Метаданные GGUF

Извлечено напрямую из файла `Inkling-2-Mini-UD-Q4_K_M.gguf`
(59 ключей метаданных, 744 тензора):

```
inkling2_loop.block_count                = 24
inkling2_loop.context_length             = 1048576
inkling2_loop.embedding_length           = 2304
inkling2_loop.feed_forward_length        = 1152
inkling2_loop.expert_feed_forward_length = 1152
inkling2_loop.expert_count               = 128
inkling2_loop.expert_used_count          = 8
inkling2_loop.expert_weights_scale       = 8.0
inkling2_loop.attention.head_count       = 24 (все слои)
inkling2_loop.attention.head_count_kv    = 8  (все слои)
inkling2_loop.attention.key_length       = 128
inkling2_loop.attention.value_length     = 128
inkling2_loop.attention.sliding_window   = 1024
inkling2_loop.attention.sliding_window_pattern = [T,T,T,T,T,F] x 4
inkling2_loop.attention.relative_length  = 16
inkling2_loop.attention.relative_extent  = 1024
inkling2_loop.attention.qk_clip          = 22.627
inkling2_loop.attention.relative_clip    = 8.0
inkling2_loop.attention.log_scale_floor  = 8192
inkling2_loop.attention.log_scale_alpha  = 0.1
inkling2_loop.rope.dimension_count       = 0     <-- RoPE отсутствует
inkling2_loop.loop.count                 = 3
inkling2_loop.loop.start                 = 6
inkling2_loop.loop.end                   = 18
inkling2_loop.loop.gate_rank             = 64
inkling2_loop.loop.varying               = false
inkling2_loop.shortconv.l_cache          = 4
inkling2_loop.attn_res.block_size        = 6
inkling2_loop.vocab_size                 = 201024
inkling2_loop.final_logit_softcapping    = 30.0
inkling2_loop.activation.situ_beta       = 4.0
inkling2_loop.activation.situ_linear_beta = 25.0
```

Подсчёт по `sliding_window_pattern`: **20 слоёв SWA + 4 слоя полного внимания**.

---

## Контекст и KV-кэш

### Нативный максимум: 1M токенов

`context_length = 1048576`. Без RoPE-scaling — модель обучена на эту длину
изначально, растягивать ничего не нужно.

### Проверено практически

Тест «иголка в стоге сена», 15 367 токенов, факт спрятан в середине текста:

```
prompt_tokens: 15367 | finish: stop
content: 'КРАСНЫЙ-ЗЕБРА-4711'   <- найдено верно
prefill: 3 004 tok/s | decode: 83.8 tok/s
```

### Расчёт KV-кэша

Формула с учётом гибридного внимания:

```
KV = ctx x (4 полных слоя) x 8 kv_heads x (128 + 128) x bytes_per_elem
   + (20 SWA слоёв) x 1024 x 8 x 256 x bytes_per_elem   <- фиксировано
```

| Контекст | KV при `q8_0` (текущая настройка) | KV при `f16` |
|---|---|---|
| 32K | 0,29 GiB | 0,58 GiB |
| **64K (сейчас)** | **0,54 GiB** | 1,08 GiB |
| 128K | 1,04 GiB | 2,08 GiB |
| 256K | 2,04 GiB | 4,08 GiB |
| 512K | 4,04 GiB | 8,08 GiB |
| 1M | 8,04 GiB | 16,08 GiB |

Постоянная часть SWA-окон: 40 MiB при `q8_0`, 80 MiB при `f16`.

### Что влезает в 24 ГБ

Веса Q4_K_M занимают 15,5 GiB, плюс драфтер 0,47 и mmproj 0,6 GiB.
Фактическое потребление: **20 414 MiB**, свободно ~4 GiB.

| Контекст | Влезет? | Комментарий |
|---|---|---|
| 32 768 | да | большой запас |
| **65 536 (сейчас)** | да | KV 0,54 GiB, запас ~3,5 GiB |
| 131 072 | да | KV 1,04 GiB, запас ~3 GiB |
| 262 144 | впритык | KV 2,04 GiB, может не хватить на пики префилла |
| 524 288 | нет | нужно ещё ~3,5 GiB |
| 1 048 576 | нет | нужно 8 GiB — только 48 ГБ+ |

**Реалистичный максимум для RTX 4090: 128K–192K.**

### Настоящее узкое место — не память, а префилл

Скорость чтения промпта ~3 000 tok/s:

| Контекст | Время только на префилл |
|---|---|
| 16K | ~5 с |
| 64K | ~22 с |
| 128K | ~44 с |
| 1M | ~5,5 минуты |

Плюс декод деградирует с ростом контекста: 89 tok/s при 9K -> 84 tok/s при 15K.

**Важно:** заявленные в статье «1M токенов» относятся к весам модели,
а не к реально доступному KV-кэшу на потребительской карте.

---

## Производительность

### Замеры на RTX 4090 (24 ГБ), Q4_K_M, 4 слота

| Сценарий | Результат |
|---|---|
| 1 запрос, короткий ответ | **139 tok/s** |
| 1 запрос, 200 токенов | **104 tok/s** |
| 1 запрос, длинная генерация (5K токенов) | **~89 tok/s** |
| 4 параллельных, по 200 токенов | 44–46 tok/s каждому, **агрегат 181 tok/s** |
| Префилл (чтение промпта) | **~3 000–3 200 tok/s** |

Батчинг даёт x1,74 к агрегату. Модель memory-bound (3,4B активных из 26,4B),
поэтому потолок упирается в пропускную способность памяти, а не в число слотов.

### Спекулятивное декодирование (dspark)

Включено через `--model-draft`, тип определяется автоматически: `draft-dflash`.

| Сценарий | Draft acceptance |
|---|---|
| Короткие ответы | ~57% (19 из 33) |
| Длинные ответы | 36–42% |

Средняя длина принятого блока ~2,1–2,7 токена.

### Для сравнения

| Железо | Движок | Скорость |
|---|---|---|
| RTX 4090 (эта машина) | llama.cpp | 84–139 tok/s |
| 2x RTX 3090, TP=2 | патченный vLLM | 99–115 tok/s (с DSpark до 178) |
| RTX 5080 16 ГБ | llama.cpp + offload | до 231 tok/s |
| RTX PRO 6000 | vLLM | 190 tok/s |
| RTX 5090 | vLLM | до 565 tok/s |

---

## Файлы и образы

### Откуда берутся веса (по умолчанию: `-hf` + `LLAMA_CACHE`)

`compose-inkling.yml` запускает llama.cpp с `-hf`, и он сам скачивает модель
и `mmproj` с Hugging Face в свой кэш:

| | |
|---|---|
| Кэш на хосте | `/opt/.cache/llama.cpp` → монтируется в `/root/.cache/llama.cpp` |
| Переменная | `LLAMA_CACHE=/root/.cache/llama.cpp` |
| Первый старт | ~15,5 GiB модель + ~0,6 GiB `mmproj` (картинки, качается сам) |
| Повторный старт | с диска, сеть не нужна |

Что уже скачано:

```bash
ls -la /opt/.cache/llama.cpp/models--unsloth--Inkling-2-Mini-GGUF/snapshots/*/
docker exec inkling /app/llama-server -cl
```

Почему `/opt/.cache/llama.cpp`, а не `/opt/.cache/huggingface`: в
`huggingface/` живёт HF-кэш vLLM (`blobs/refs/snapshots`, у vLLM
`TRANSFORMERS_OFFLINE=1`) — два разных инструмента в одном каталоге лучше
не сводить. `/opt` — корневой диск: на 16.12.2026 свободно 73,5 ГБ, HF-кэш
vLLM занимает 96 ГБ; после загрузки Inkling останется ~55 ГБ. Если понадобится
больше места — оба кэша стоит перенести на `/home` (там 420 ГБ).

### Офлайн-вариант: файлы на диске + `-m /models/...`

Если на сервере нет интернета или хочется заранее проверить размеры:

```bash
./fetch-inkling-weights.sh /home/user/models/inkling   # каталог по умолчанию — он же
```

| Файл | Размер (байт) | Назначение |
|---|---|---|
| `Inkling-2-Mini-UD-Q4_K_M.gguf` | 16 610 544 608 | основная модель |
| `mmproj-BF16.gguf` | 641 805 760 | проектор для картинок |
| `dspark-Inkling-2-Mini-Q8_0.gguf` | 503 889 952 | драфтер для спек-декодинга |

Источник: `https://huggingface.co/unsloth/Inkling-2-Mini-GGUF/resolve/main/`

И переключить compose обратно на локальные файлы:

```yaml
    volumes:
      - /home/user/models/inkling:/models:ro
    command: >
      -m /models/Inkling-2-Mini-UD-Q4_K_M.gguf
      --mmproj /models/mmproj-BF16.gguf
      --model-draft /models/dspark-Inkling-2-Mini-Q8_0.gguf
```

Проверка целостности (скрипт делает её сам):

```bash
cd /home/user/models/inkling && \
test "$(stat -c%s Inkling-2-Mini-UD-Q4_K_M.gguf)" = 16610544608 && \
test "$(stat -c%s mmproj-BF16.gguf)" = 641805760 && \
test "$(stat -c%s dspark-Inkling-2-Mini-Q8_0.gguf)" = 503889952 && \
echo "ГОТОВО — можно запускать"
```

### Драфтер (спек-декодинг) в режиме `-hf`

Драфтер — отдельный файл, а `-hfd` матчит только по кванту, и в репозитории
есть похожий `dspark-Inkling-2-Mini-Q8_0_Old.gguf`. Поэтому: сначала запуск
**без** драфтера, затем посмотреть, что легло в кэш (`-cl`), и включить одним
из способов:

- `-hfd unsloth/Inkling-2-Mini-GGUF:dspark-Inkling-2-Mini-Q8_0` — и проверить
  в логах, какой именно файл выбран;
- или точечно `--spec-draft-model <путь в кэше>/dspark-Inkling-2-Mini-Q8_0.gguf`.

### Образ

```
ghcr.io/ggml-org/llama.cpp:server-cuda
```

Версия внутри: `1.1.0-dev (build 12949, commit ee4671584)`, размер 4,41 ГБ.
Поддержка архитектуры подтверждена: в `libllama.so` строка `inkling2_loop`
встречается 48 раз.

Если появится ошибка `unknown model architecture: inkling2_loop` — образ
устарел, взять `ghcr.io/ggml-org/llama.cpp:server-cuda-nightly`.

---

## Эксплуатация

### Переключение между Inkling и Qwen

GPU на 24 ГБ не вмещает обе большие модели: Qwen3.5-9B с активациями
занимает 19,88 ГиБ (замер из комментария в `docker-compose.yml`),
Inkling — 20,4 ГиБ. Поэтому `qwen` и `inkling` взаимоисключающие.
А вот маленький русский эмбеддер (`embedding-ru`, 0,07 GPU) влезает рядом
с любой из них — кроме Qwen, у которого уже есть свой `vllm-embedding`
(0,87 + 0,11 + 0,07 > 1,0).

**Запустить Inkling (Qwen выключить):**

```bash
cd /home/user/rep/enterprise_ai_shop/docker
./switch-inference.sh inkling              # остановит vllm-*, поднимет inkling
./switch-inference.sh inkling embedding-ru # Inkling + USER-bge-m3 одновременно
docker logs -f inkling
```

**Вернуть прод (Qwen):**

```bash
cd /home/user/rep/enterprise_ai_shop/docker
./switch-inference.sh qwen         # остановит inkling, поднимет генератор → эмбеддинг
```

Скрипт сам соблюдает порядок «генератор → healthy → эмбеддинг» (см.
`restart-vllm.sh`) и **ждёт готовности**: по умолчанию до 1800 с
(переопределяется `WAIT_SECONDS=3600 ./switch-inference.sh inkling`),
потому что на первом старте llama.cpp качает ~17 ГБ весов (по замерам —
около 1 ГБ за 4–5 минут, то есть 60–75 минут на канале 30–40 Мбит/с).
Быстрее — скачать веса заранее: `./fetch-inkling-weights.sh`. Признак
загрузки — `curl localhost:8090/health` отдаёт 503 `Loading model`,
контейнер при этом в статусе `starting`. В compose задан
`start_period: 1800s`, чтобы Docker не считал долгую загрузку падением.
Недопустимые комбинации (`qwen inkling`, `qwen embedding-ru`, `off qwen`)
скрипт отвергает с кодом 2, неизвестный аргумент — тоже.

Вручную то же самое:

```bash
docker compose stop inkling
docker compose --profile qwen up -d
```

Восстанавливать Qwen **только** через `docker compose up -d`, не через `docker run` —
иначе compose потеряет контейнер.

### Важно про vllm-embedding

`vllm-embedding` (Qwen3-Embedding-0.6B) занимает 2,5 ГБ VRAM. Если оставить
его включённым, Inkling стартует и работает, но запас памяти падает до ~1,7 ГБ.
Если RAG-эмбеддинги нужны — оставляйте; если нужен максимум контекста — гасите.

### Полезные команды

```bash
# статус
docker compose --profile inkling ps
docker logs --tail 50 inkling

# проверка здоровья
curl -s localhost:8090/health

# список моделей
curl -s localhost:8090/v1/models

# свойства сервера (n_ctx, слоты)
curl -s localhost:8090/props | python3 -m json.tool

# перезапуск после правки compose
docker compose --profile inkling up -d

# погасить модель, не трогая инфраструктуру
./switch-inference.sh off

# что уже скачано в кэш моделей (режим -hf)
docker exec inkling /app/llama-server -cl
ls -la /opt/.cache/llama.cpp/models--unsloth--Inkling-2-Mini-GGUF/snapshots/*/
```

### Изменение параметров

Правятся в `compose-inkling.yml`, секция `command:`:

| Параметр | Смысл |
|---|---|
| `-c 65536` | общий пул контекста |
| `-np 4` | число параллельных слотов |
| `-kvu` | общий KV-пул на все слоты (динамическое деление) |
| `-ctk q8_0` / `-ctv q8_0` | квантование KV-кэша (вдвое меньше памяти) |
| `-fa on` | flash attention |
| `-ngl 99` | все слои на GPU |
| `-ncmoe N` | вынести эксперты первых N слоёв в RAM (при нехватке VRAM) |
| `--jinja` | шаблон чата из GGUF, включает tool-calls и reasoning_effort |

**Типовые конфигурации:**

| Сценарий | Настройки |
|---|---|
| Много коротких диалогов | `-np 4 -c 65536 -kvu` (текущая) |
| Один длинный документ | `-np 1 -c 131072` |
| Пакетная обработка | `-np 8 -c 65536` |
| Не хватает VRAM | добавить `-ncmoe 24` (эксперты в 62 ГБ RAM) |

После правки: `docker compose --profile inkling up -d` — контейнер пересоздастся.

---

## Интеграция с Langflow

Langflow 1.11.2, контейнер `langflow`, сеть `docker_langflow-network`.
Inkling подключён в ту же сеть (внешняя сеть в compose), поэтому доступен
по имени контейнера.

### Настройка провайдера

1. **Settings** (шестерёнка) -> **Model Providers** -> **OpenAI Compatible**
2. **Base URL:** `http://inkling:8080/v1`
3. **API Key:** оставить пустым (провайдер объявлен как `api_key_required: false`)
4. Сохранить — модель появится в выпадающем списке компонента **Language Model**

Имя модели после автодискавери: `/models/Inkling-2-Mini-UD-Q4_K_M.gguf`.
Это нормально — так llama.cpp отдаёт `/v1/models`. Сервер игнорирует поле
`model` в запросе, поэтому можно вписать любое имя.

### Альтернативные провайдеры

| Провайдер | Base URL | Особенности |
|---|---|---|
| **OpenAI Compatible** | `http://inkling:8080/v1` | автодискавери, API Key не нужен |
| **vLLM** | `http://inkling:8080/v1` | тоже работает, тот же `ChatOpenAI` внутри |
| **OpenAI** (компонент) | `http://inkling:8080/v1` | нужен непустой API Key; есть поле **Model Kwargs** для `reasoning_effort` |

### Проверено

| Проверка | Результат |
|---|---|
| `getent hosts inkling` из langflow | `172.22.0.x inkling` |
| `/v1/models` из langflow | 200, найдена 1 модель |
| SSRF-валидация Langflow | `http://inkling:8080/v1` — OK (allowlist `0.0.0.0/0`) |
| Вызов через `ChatOpenAI` | `CONTENT: 'Hi'` |

### Внимание

Пока Qwen остановлен, флоу, обращающиеся к `http://vllm-generate:8081/v1`,
будут падать с ошибкой DNS (`vllm-generate` отсутствует в сети).
Эмбеддинги не затронуты — `vllm-embedding` работает отдельно.

---

## Параметр reasoning_effort

У модели регулируемый «бюджет размышлений» от 0.0 до 0.99, по умолчанию **0.9**.
Это критично: при малом `max_tokens` модель тратит весь бюджет на рассуждения
и возвращает **пустой `content`** с `finish_reason: length`.

Проверено: `max_tokens=32` -> `content: ""`, а с `reasoning_effort=0.2` -> `content: "Hi"`.

### Шкала

| Значение | Алиас | Применение |
|---|---|---|
| 0.0 | `none` | без рассуждений |
| 0.1 | `minimal` | |
| 0.2 | `low` | чат, простые задачи |
| 0.7 | `medium` | |
| 0.9 | `high` (по умолчанию) | код, агенты |
| 0.99 | `max` / `xhigh` | максимум |

### Как передать

**Через HTTP API:**

```json
{
  "model": "inkling",
  "messages": [{"role": "user", "content": "Привет"}],
  "max_tokens": 512,
  "chat_template_kwargs": {"reasoning_effort": 0.2}
}
```

**Через компонент OpenAI в Langflow** (поле **Model Kwargs**, advanced):

```json
{"extra_body": {"chat_template_kwargs": {"reasoning_effort": 0.2}}}
```

Логируется warning `Parameters {'extra_body'} should be specified explicitly` —
это не ошибка, запрос проходит.

**Через провайдер OpenAI Compatible:** доступа к `model_kwargs` нет.
Единственный вариант — поднять **Max Tokens** до 2048+.

### Практическое правило

Ставьте `max_tokens` не меньше **1024–2048** независимо от режима:
модель сначала думает, потом отвечает, и на рассуждения уходит
200–800 токенов даже при низком `reasoning_effort`.

---

## Почему не vLLM

Проверено на этом железе — vLLM на RTX 4090 (SM89, Ada) модель **не запустит**.

| Факт | Детали |
|---|---|
| Официальный образ | `vllm/vllm-openai:inkling-2-mini` (11,29 ГБ, 20.11.2026) |
| Гейт на старте | `The quantization method inkling2 is not supported for the current GPU. Minimum capability: 90. Current capability: 89` |
| Причина | Нативные ядра `csrc/inkling2` собираются под `9.0a;10.0f;10.3f`; PDL и TMA требуют SM90+ |
| Попытки на Ada | L20 (SM89) с патчем PR #69165 — падение в Humming expert GEMM: `no kernel image is available for execution on the device` |
| Успех на Ampere | Только 2x RTX 3090 (SM86) со сторонним патчем `agent2x0r/inkling2-sm86-kernels` |
| Ваш локальный vLLM | версия 0.27.0 (образ от 10.08.2026) — архитектуры `inkling2_loop` нет вообще |

Открытые issue: [#69156](https://github.com/vllm-project/vllm/issues/69156) (Ampere/Ada),
[#69281](https://github.com/vllm-project/vllm/issues/69281) (NVFP4/FP8 Marlin для SM8x).

**Вывод:** на 4090 рабочий путь только через llama.cpp. vLLM имеет смысл
на Hopper/Blackwell (H100/H200/B200) или в облаке.

### Про конкурентность llama.cpp

Распространённое заблуждение, что llama.cpp не умеет много запросов.
Умеет: `-np N` (слоты), `-cb` (непрерывный батчинг, включён по умолчанию),
`-kvu` (общий KV-пул), `/metrics` для мониторинга.

Разница с vLLM не в наличии, а в классе: у vLLM PagedAttention, автоматический
префикс-кэш, приоритеты и зрелый TP/EP. llama.cpp комфортно держит
**8–16 одновременных сессий**; на 50+ RPS нужен vLLM/SGLang.

---

## Troubleshooting

### `tensor 'token_embd.weight' data is not within the file bounds`

Файл модели не докачан. Проверить размер по таблице в разделе
[Файлы и образы](#файлы-и-образы) и докачать:

```bash
cd /home/user/models/inkling
curl -L -C - -O https://huggingface.co/unsloth/Inkling-2-Mini-GGUF/resolve/main/Inkling-2-Mini-UD-Q4_K_M.gguf
```

`-C -` продолжает с места обрыва.

### `failed to open GGUF file '/models/...' (No such file or directory)`

В режиме `-m /models/...` файлов нет на месте. Классика — каталог
`/home/user/models/inkling` на новом сервере отсутствует: Docker для
bind-mount создаёт **пустой** каталог и монтирует его (даже `:ro`), а
llama.cpp сам ничего не скачивает — получаем `No such file or directory`
сразу на модели, `mmproj` и драфтере.

Два выхода:

1. **Дать качать самому** (режим по умолчанию в `compose-inkling.yml`):
   `-hf unsloth/Inkling-2-Mini-GGUF:UD-Q4_K_M`, кэш — `/opt/.cache/llama.cpp`
   (см. [Файлы и образы](#файлы-и-образы)).
2. **Скачать файлы вручную** и переключить compose на `-m /models/...`:
   `./fetch-inkling-weights.sh /home/user/models/inkling`.

Отдельно: `failed to open GGUF file '/models/mmproj-BF16.gguf'` — не скачан
проектор для картинок. Либо докачать (`mmproj-BF16.gguf`), либо убрать
`--mmproj` из compose (модель будет работать только с текстом).

### `unknown model architecture: inkling2_loop`

Образ llama.cpp устарел. Заменить в compose:

```yaml
image: ghcr.io/ggml-org/llama.cpp:server-cuda-nightly
```

### `cudaMalloc failed: out of memory` / OOM при старте

Не хватает VRAM. По порядку:

1. Убедиться, что Qwen выключен: `docker ps | grep vllm`
2. Погасить эмбеддер, если не нужен: `docker stop vllm-embedding` (+2,5 ГБ)
3. Уменьшить контекст: `-c 32768`
4. Вынести эксперты в RAM: `-ncmoe 24` (есть 62 ГБ RAM)
5. Перейти на квант поменьше: `UD-Q3_K_XL` (12,7 ГБ) или `UD-Q2_K_XL` (8,5 ГБ)

### Контейнер циклически перезапускается

При `restart: unless-stopped` и битом файле модели контейнер будет
падать и стартовать бесконечно. Остановить:

```bash
docker compose --profile inkling stop inkling
docker logs inkling | tail -30
```

### Модель отвечает пустым content

`reasoning_effort` съел весь бюджет. Поднять `max_tokens` до 1024+ или
снизить `reasoning_effort` до 0.2. См. [раздел про reasoning_effort](#параметр-reasoning_effort).

### Медленный первый ответ

Префилл идёт ~3 000 tok/s. Промпт на 10K токенов = ~3 секунды ожидания
перед первым токеном. Для RAG-цепочек с большим контекстом это нормально.

### Модель «забывает» середину длинного контекста

Проверено на 15K — находит. Но при контексте, близком к лимиту `-c`,
качество падает. Держите рабочий контекст в 2–4 раза меньше лимита.

---

## Ссылки

| Ресурс | URL |
|---|---|
| Модель (официальная) | https://huggingface.co/thinkingmachines/Inkling-2-Mini |
| GGUF (unsloth) | https://huggingface.co/unsloth/Inkling-2-Mini-GGUF |
| GGUF (ggml-org) | https://huggingface.co/ggml-org/Inkling-2-Mini-GGUF |
| Образ llama.cpp | https://ghcr.io/ggml-org/llama.cpp |
| llama.cpp репозиторий | https://github.com/ggml-org/llama.cpp |
| vLLM issue: Ampere/Ada | https://github.com/vllm-project/vllm/issues/69156 |
| Статья на Habr | https://habr.com/ru/companies/gptunnel/articles/1113662/ |

---

## Связанные файлы

| Файл | Назначение |
|---|---|
| `/home/user/rep/enterprise_ai_shop/docker/compose-inkling.yml` | compose-стек Inkling |
| `/home/user/rep/enterprise_ai_shop/docker/docker-compose.yml` | прод-стек (Qwen, Langflow, БД) |
| `/home/user/models/inkling/` | веса GGUF |

---

## Русскоязычный эмбеддер (USER-bge-m3)

Отдельный стек `compose-embedding-ru.yml`, чтобы не мешал прод-эмбеддеру.

### Зачем

Штатный `vllm-embedding` использует `Qwen/Qwen3-Embedding-0.6B` — универсальная
модель без специальной подготовки под русский. Для RAG на русских документах
лучше подходит специализированная модель.

### Выбор: `deepvk/USER-bge-m3`

| Параметр | Значение |
|---|---|
| Автор | DeepVK / SberDevices |
| Архитектура | `XLMRobertaModel` (поддерживается vLLM из коробки) |
| Размерность | **1024**, CLS-pooling, L2-нормализация |
| Параметры | 359M (в источнике F32, 1,4 ГБ; в FP16 — 0,72 ГБ) |
| `max_position_embeddings` | 8194 |
| Префиксы | **не нужны** (в отличие от FRIDA с её `search_query:`) |
| Лицензия | Apache 2.0 |
| Обучение | 2,24 млн русских пар: ru-HNP, ru-WANLI, gazeta, mlsum и др. |

**Метрики на MTEB-ru** (из карточки модели):

| Задача | USER-bge-m3 | BAAI/bge-m3 |
|---|---|---|
| Среднее (30 датасетов) | **0,706** | 0,689 |
| Classification | **0,594** | 0,571 |
| STS | **0,753** | 0,735 |
| PairClassification | **0,833** | 0,784 |
| Retrieval | 0,934 | **0,945** |
| Reranking | 0,688 | **0,698** |

Выигрывает по большинству задач, немного уступает в retrieval. Для RAG с
акцентом на поиск документов стоит прогнать оба варианта на своих данных.

### Запуск

```bash
docker compose -f compose-embedding-ru.yml up -d
docker compose -f compose-embedding-ru.yml logs -f
```

Эндпоинты:

| Откуда | Адрес |
|---|---|
| С хоста | `http://127.0.0.1:8082/v1` |
| Из сети langflow | `http://embedding-ru:8080/v1` |

**Перед запуском погасить старый эмбеддер**, иначе не хватит VRAM:

```bash
docker compose -p docker -f docker-compose.yml stop vllm-embedding
```

### Откат на прод-эмбеддер

```bash
docker compose -f compose-embedding-ru.yml down
docker compose -p docker -f docker-compose.yml up -d vllm-embedding
```

### Проверено на этом железе

| Проверка | Результат |
|---|---|
| Архитектура | `Resolved architecture: XLMRobertaModel` |
| Pooling | `pooling_type=CLS(source=sentence_transformers)` |
| Размерность вектора | **1024**, норма **1.0** |
| health | 200 |
| Резолв из langflow | `172.22.0.x embedding-ru` |
| `/v1/embeddings` из langflow | 200 OK |
| VRAM | **1294 MiB** (при `--gpu-memory-utilization 0.07`) |

**Качество на контрольных примерах:**

```
Запрос: «Сколько программистов нужно, чтобы вкрутить лампочку?»
  0.7780  Чтобы вкрутить лампочку, требуется три программиста...   <- верно
  0.2787  Рецепт борща включает свёклу, капусту...
  0.1975  Нефтепоисковые работы в Удмуртии начались в 1945 году...
  0.1352  Первый миноносец «Спокойный» был зачислен...

Парафраз    : 0.9109  (высокое сходство)
Не связанные: 0.2988  (низкое сходство)
```

**Скорость** (батчи через `/v1/embeddings`):

| Батч | Время | Пропускная способность |
|---|---|---|
| 1 текст | 7 мс | 149 текст/с |
| 16 текстов | 23 мс | 695 текст/с |
| 64 текста | 61 мс | **1046 текст/с** |

Для индексации корпуса в 100 тыс. чанков: ~1,6 минуты.

### Подключение в Langflow

**Settings** -> **Model Providers** -> **OpenAI Compatible**:

- **Base URL:** `http://embedding-ru:8080/v1`
- **API Key:** пустой
- Модель появится в списке после автодискавери

### Ограничения

- Модель обучена **только на русском**. Английский не оценивался — качество
  непредсказуемо. Если в базе есть англоязычные документы, `BAAI/bge-m3`
  универсальнее.
- Контекст 8192 токена, но для RAG чанки делают по 300–800 токенов:
  длиннее — падает точность поиска, независимо от модели.
- `--dtype float16` выбран ради экономии VRAM. Для максимальной точности
  (модель изначально F32) — `--dtype auto` и `--gpu-memory-utilization 0.12`.

### Про более тяжёлые альтернативы

| Модель | Параметры | VRAM | Итог |
|---|---|---|---|
| `ai-forever/FRIDA-Embeddings-V2-2B` | 2,2B | ~6 ГБ (FP8 ~3,7) | Лучший русский (0,674 dense mean, обгоняет 8B-модели), но нужен плагин `frida_embeddings_v2` и архитектура `Qwen35JointEmbedding`, которой нет в vLLM 0.27.0. Не влезает рядом с Inkling |
| `Qwen/Qwen3-Embedding-4B` | 4B | ~9,5 ГБ | Сильный, но не влезает рядом с Inkling |
| `ai-forever/FRIDA` (v1) | 823M | ~2,7 ГБ | T5-энкодер, отсутствует в pooling-registry vLLM |

**Итог:** в бюджет ~4 ГБ рядом с Inkling из коробки влезают только
USER-bge-m3 (~1,3 ГБ), BAAI/bge-m3 (~2,6 ГБ) и embeddinggemma-300m (~2,1 ГБ).
