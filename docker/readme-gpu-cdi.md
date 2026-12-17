# GPU в Docker: nvidia-container-toolkit, CDI и типичные грабли

Практическая памятка: как заставить `vllm/vllm-openai` (и любой другой
контейнер) видеть GPU на сервере с NVIDIA-картой — и что делать, если он
видит её «наполовину».

Дата составления: 16.12.2026. Все команды и тексты ошибок сняты с реальных
серверов этого проекта (см. таблицу «Проверенная матчасть» в конце).

---

## Содержание

1. [TL;DR](#tldr)
2. [Симптомы и что они значат](#симптомы-и-что-они-значат)
3. [Диагностика](#диагностика)
4. [Лечение по шагам](#лечение-по-шагам)
5. [Правка docker-compose.yml](#правка-docker-composeyml)
6. [После GPU: почему vLLM всё ещё может быть unhealthy](#после-gpu-почему-vllm-всё-ещё-может-быть-unhealthy)
7. [Что не делать](#что-не-делать)
8. [Проверенная матчасть](#проверенная-матчасть)
9. [Ссылки](#ссылки)

---

## TL;DR

Если контейнер падает с `Failed to infer device type` / `Can't initialize NVML`:

1. На хосте `nvidia-smi` должен работать.
2. Проверить доступ к GPU из контейнера **напрямую, без compose**:

   ```bash
   docker run --rm --device nvidia.com/gpu=all \
     --entrypoint nvidia-smi vllm/vllm-openai:latest
   ```

3. В `docker-compose.yml` GPU прописывать так:

   ```yaml
   devices:
     - nvidia.com/gpu=all
   ```

   а не через `deploy.resources.reservations.devices` — этот путь ломается
   в CDI-режиме (см. ниже).

4. Если п.2 не работает, проверить на хосте три вещи:
   - `/etc/nvidia-container-runtime/config.toml`: `no-cgroups` **не** должен
     быть `true`;
   - `nvidia-container-runtime.mode = cdi` — обход бага legacy-режима
     на новых ядрах;
   - `nvidia-ctk cdi list` показывает устройства.

---

## Симптомы и что они значат

| Что видим | Что это значит |
|---|---|
| `RuntimeError: Failed to infer device type...` + `UserWarning: Can't initialize NVML` + `Triton is installed but 0 active driver(s) found (expected 1)` | В контейнере нет GPU: vLLM не может определить платформу и падает ещё при разборе аргументов `vllm serve` (даже `--help` не сработает) |
| `Failed to initialize NVML: Unknown Error` в контейнере, при этом `nvidia-smi` на хосте работает | Устройства либо не проброшены, либо проброшены без прав device-cgroup: ноды есть, но `os.open()` даёт `Operation not permitted` |
| `error running prestart hook #0 ... nvidia-container-cli: mount error: failed to add device rules: unable to generate new device filter program from existing programs: unable to create new device filters program: load program: invalid argument: last insn is not an exit or jmp` | Legacy-режим (`nvidia-container-cli`) добавляет правила device-cgroup через eBPF и падает на новом ядре (у нас 6.12). Известный баг: [#1193](https://github.com/NVIDIA/nvidia-container-toolkit/issues/1193) |
| `Using requested mode 'cdi'` + `invoking the NVIDIA Container Runtime Hook directly (e.g. specifying the docker --gpus flag) is not supported. Please use the NVIDIA Container Runtime (e.g. specify the --runtime=nvidia flag) instead` | Включён CDI-режим, но контейнер запускают через `--gpus all` / `deploy.reservations.devices`: этот путь зовёт hook напрямую, а в CDI он запрещён |
| `failed to create link [libcuda.so.580.95.05 /usr/lib/x86_64-linux-gnu/libcuda.so.1]: failed to create symlink: device or resource busy` | Вручную примонтирован `libcuda.so.1`, а toolkit сам создаёт на его месте симлинк. Ручной монтаж драйверных библиотек не нужен |
| На хосте `nvidia-smi` падает, `lsmod \| grep nvidia` пуст | Драйвер/модули не загружены — проблема на хосте, не в Docker |

Важно: **отсутствие `/dev/nvidia-caps` внутри контейнера — не причина**.
На рабочем сервере его тоже нет, и `nvidia-smi` при этом работает.

---

## Диагностика

### Один блок на хосте

```bash
echo "== 1. карта и драйвер =="; nvidia-smi 2>&1 | head -5
echo "== 2. модули ядра =="; lsmod | grep -E '^nvidia'
echo "== 3. устройства =="; ls -l /dev/nvidia* /dev/nvidia-caps 2>&1 | head -20
echo "== 4. драйвер/ядро =="; cat /proc/driver/nvidia/version 2>&1; uname -r
echo "== 5. dmesg =="; dmesg 2>/dev/null | grep -i -E 'nvidia|nvrm' | tail -20
echo "== 6. docker =="; docker info 2>/dev/null | grep -i -E 'Cgroup|Runc|Runtimes|Default Runtime'
echo "== 7. toolkit =="; nvidia-ctk --version 2>&1
grep -n -E 'no-cgroups|^mode' /etc/nvidia-container-runtime/config.toml
echo "== 8. CDI =="; nvidia-ctk cdi list 2>&1 | head -10
```

Что должно быть в норме:

- `nvidia-smi` печатает таблицу, драйвер и GPU видны;
- `lsmod` показывает `nvidia`, `nvidia_uvm`, `nvidia_modeset`, `nvidia_drm`;
- `docker info` содержит `nvidia` в `Runtimes`;
- `no-cgroups` закомментирован или равен `false`;
- `nvidia-ctk cdi list` печатает `nvidia.com/gpu=0`, `nvidia.com/gpu=GPU-<uuid>`,
  `nvidia.com/gpu=all`.

### Проверка «изнутри» контейнера

Сначала — видит ли контейнер устройства вообще:

```bash
docker run --rm --device nvidia.com/gpu=all \
  --entrypoint nvidia-smi vllm/vllm-openai:latest | head -12
```

Затем — можно ли их **открыть** (это ловит проблему прав device-cgroup,
когда ноды в контейнере есть, а доступа нет):

```bash
docker run --rm --device nvidia.com/gpu=all --entrypoint sh \
  vllm/vllm-openai:latest -c '
python3 - <<EOF
import os
for d in ("/dev/nvidiactl","/dev/nvidia0","/dev/nvidia-uvm","/dev/nvidia-uvm-tools"):
    try:
        os.open(d, os.O_RDWR); print("OK  ", d)
    except OSError as e:
        print("FAIL", d, e)
EOF
cat /proc/driver/nvidia/version 2>&1 | head -1
'
```

- `OK` по всем устройствам + `nvidia-smi` печатает таблицу → GPU в порядке,
  проблема дальше (модель, память, healthcheck);
- `FAIL ... Operation not permitted` → правила device-cgroup не применены
  (см. шаг 2 лечения);
- `nvidia-smi` не найден → образ без CUDA-утилит, использовать
  `--entrypoint sh` и проверки из блока выше.

Быстрая изоляция «это cgroup/AppArmor или драйвер»: запустить с `--privileged`.
Если под ним всё работает — дело в правах (cgroup/AppArmor), а не в vLLM.

```bash
docker run --rm --privileged --device nvidia.com/gpu=all \
  --entrypoint nvidia-smi vllm/vllm-openai:latest 2>&1 | head -5
```

---

## Лечение по шагам

### Шаг 1. Убрать ручные монтирования драйвера

Никаких `-v /usr/lib/x86_64-linux-gnu/libcuda.so.1:/...` — toolkit раскладывает
библиотеки сам и падает, если его целевой файл уже занят bind-mount'ом:

```
failed to create link [libcuda.so.580.95.05 /usr/lib/x86_64-linux-gnu/libcuda.so.1]:
failed to create symlink: device or resource busy
```

### Шаг 2. Проверить toolkit, runtime и `no-cgroups`

```bash
nvidia-ctk --version                       # у нас 1.19.0 и 1.20.3
docker info | grep -i runtimes             # в списке должен быть nvidia
grep -n 'no-cgroups' /etc/nvidia-container-runtime/config.toml
```

Если `no-cgroups = true` (не закомментировано) — это классическая причина
«устройства видны, но NVML `Unknown Error`»: ноды в контейнер кладутся,
а правила device-cgroup не добавляются, и `os.open()` даёт
`Operation not permitted`. Исправить:

```bash
sudo sed -i 's/^no-cgroups = true/no-cgroups = false/' \
  /etc/nvidia-container-runtime/config.toml
grep -n 'no-cgroups' /etc/nvidia-container-runtime/config.toml
```

### Шаг 3. Включить CDI-режим (обход eBPF-бага на новых ядрах)

Если после шага 2 контейнер падает с
`last insn is not an exit or jmp` — это legacy-ветка `nvidia-container-cli`,
которая на ядре 6.12 не может собрать eBPF-программу для device-cgroup.
В логе hook'а это видно первой строкой:

```
Auto-detected mode as 'legacy'
nvidia-container-cli: mount error: failed to add device rules: ...
```

Лечится переключением рантайма на CDI (в v1.18.0 NVIDIA сделала JIT-CDI
поведением по умолчанию, но при `mode = "auto"` рантайм у нас всё равно
выбирал legacy):

```bash
sudo nvidia-ctk config --in-place --set nvidia-container-runtime.mode=cdi
grep -n '^mode' /etc/nvidia-container-runtime/config.toml   # mode = "cdi"
```

В CDI-режиме `nvidia-container-runtime` не вставляет prestart-hook, а сам
инжектит CDI-устройства; `no-cgroups` больше не используется.

### Шаг 4. Убедиться, что CDI-спека есть

С v1.18.0 её генерирует systemd-сервис `nvidia-cdi-refresh`
в `/var/run/cdi/nvidia.yaml`.

```bash
nvidia-ctk cdi list
# ожидаем:
#   Found 3 CDI devices
#   nvidia.com/gpu=0
#   nvidia.com/gpu=GPU-<uuid>
#   nvidia.com/gpu=all
systemctl status nvidia-cdi-refresh.service --no-pager 2>&1 | head -10
```

Если спеки нет (пустой список или нет `nvidia.yaml`) — сгенерировать вручную:

```bash
sudo nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml
nvidia-ctk cdi list
```

### Шаг 5. Перезапустить Docker

```bash
sudo systemctl restart docker
```

⚠️ Docker перезапустит запущенные контейнеры (с `restart: always` они
поднимутся сами). Делать в окно обслуживания.

### Шаг 6. Проверить GPU в контейнере

```bash
# нативный CDI в Docker (рекомендуется)
docker run --rm --device nvidia.com/gpu=all \
  --entrypoint nvidia-smi vllm/vllm-openai:latest | head -12

# альтернатива через nvidia runtime
docker run --rm --runtime=nvidia -e NVIDIA_VISIBLE_DEVICES=all \
  --entrypoint nvidia-smi vllm/vllm-openai:latest | head -12
```

Оба варианта проверены на Docker 28.3.3.astra1 и Compose 2.39.2.

---

## Правка `docker-compose.yml`

В CDI-режиме `--gpus all` и `deploy.resources.reservations.devices`
**не работают**: этот путь зовёт `nvidia-container-runtime-hook` напрямую,
а hook отказывается работать в CDI-режиме. Поэтому у сервисов с GPU:

Было:

```yaml
  vllm-generate:
    image: vllm/vllm-openai:latest
    container_name: vllm-generate
    restart: always
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: all
              capabilities: [gpu]
```

Стало:

```yaml
  vllm-generate:
    image: vllm/vllm-openai:latest
    container_name: vllm-generate
    restart: always
    devices:
      - nvidia.com/gpu=all
```

То же самое нужно сделать для `vllm-embedding` (у нас одна карта, поэтому
`nvidia.com/gpu=all` подходит обоим сервисам; `count: 1` в старой записи
ничего не менял).

### Почему `devices` универсальнее `deploy`

`deploy.resources.reservations.devices` Docker превращает в *device requests*
и вызывает `nvidia-container-runtime` (а в legacy-режиме — hook). В CDI-режиме
hook запрещён, поэтому такой блок падает с
`invoking the NVIDIA Container Runtime Hook directly ... is not supported`.

`devices: - nvidia.com/gpu=all` — это CDI: Docker сам читает спецификацию
`/var/run/cdi/nvidia.yaml` (её генерирует `nvidia-cdi-refresh`), а рантайм
NVIDIA вообще не участвует. Поэтому вариант работает в **обоих** режимах.

Проверено на этом проекте:

| Хост | toolkit `mode` | `devices: [nvidia.com/gpu=all]` | `deploy...reservations.devices` |
|---|---|---|---|
| тестовый (Docker 28.3.3, toolkit 1.19.0) | `auto` → legacy | ✅ GPU видна (`docker compose up` с `nvidia-smi -L`) | ✅ так работал прод до перехода |
| прод (Docker 28.3.3, toolkit 1.20.3) | `cdi` | ✅ | ❌ hook error |

Условия для `devices`-варианта: Docker ≥ 25 и непустой `nvidia-ctk cdi list`.
Проверка на конкретном хосте:

```bash
nvidia-ctk cdi list | head -5
docker run --rm --device nvidia.com/gpu=all \
  --entrypoint nvidia-smi vllm/vllm-openai:latest | head -3
```

Если CDI-спеки нет (старый Docker/toolkit) — остаётся блок `deploy`
(он в примере выше закомментирован) либо `runtime: nvidia`.

Проверка разбора файла:

```bash
cd /opt/enterprise_ai_shop/docker
docker-compose config | grep -n -A2 'devices'
```

Альтернатива, если Compose не умеет CDI-имена в `devices` (очень старые
версии): вместо блока `deploy` —

```yaml
    runtime: nvidia
    environment:
      - NVIDIA_VISIBLE_DEVICES=all
```

---

## После GPU: почему vLLM всё ещё может быть unhealthy

Если GPU уже виден, а `docker compose up -d` пишет
`dependency failed to start: container vllm-generate is unhealthy` — смотрим
логи и healthcheck.

У `vllm-generate` проверка `curl -f http://localhost:8081/health`, при
`interval: 30s`, `retries: 10`, `start_period: 180s` окно ожидания
≈ 180 + 10×30 = **480 с**. На новом сервере без кэша моделей vLLM качает
`Qwen/Qwen3.5-9B` (**19,3 ГБ**) с HF Hub и не укладывается в это окно.
Признак в логе:

```
Warning: You are sending unauthenticated requests to the HF Hub.
```

На рабочем сервере вместо этого видно, что всё берётся с диска:

```
HF_HUB_OFFLINE is True, replace model_id [Qwen/Qwen3.5-9B] to model_path
[/root/.cache/huggingface/hub/models--Qwen--Qwen3.5-9B/snapshots/<sha>]
```

Порядок действий:

1. Предзагрузить модели отдельным контейнером (в образе есть CLI `hf`)
   в примонтированный кэш:

   ```bash
   docker run --rm --entrypoint hf \
     -v /opt/.cache/huggingface:/root/.cache/huggingface \
     -e HF_HUB_DISABLE_XET=1 \
     vllm/vllm-openai:latest download Qwen/Qwen3.5-9B

   docker run --rm --entrypoint hf \
     -v /opt/.cache/huggingface:/root/.cache/huggingface \
     -e HF_HUB_DISABLE_XET=1 \
     vllm/vllm-openai:latest download Qwen/Qwen3-Embedding-0.6B
   ```

   Проверка: `du -sh /opt/.cache/huggingface/hub/models--Qwen--Qwen3.5-9B`
   ≈ 19–27 ГБ.

2. Вернуть в compose `TRANSFORMERS_OFFLINE=1` — после скачивания vLLM
   стартует с диска и не зависит от сети.

3. Подстраховать healthcheck на первый старт (плюс компиляция графов
   `torch.compile`):

   ```yaml
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost:8081/health"]
      interval: 30s
      timeout: 10s
      retries: 20          # было 10
      start_period: 480s   # было 180s
   ```

4. Поднять и проверить:

   ```bash
   docker-compose up -d
   docker inspect --format '{{.State.Health.Status}}' vllm-generate
   docker inspect --format '{{.State.Health.Status}}' vllm-embedding
   ```

`vllm-embedding` стартует автоматически после того, как `vllm-generate`
станет `healthy` (`depends_on: condition: service_healthy`).

### Гонка при пересоздании генератора

Если пересоздать оба сервиса разом (`docker compose up -d --force-recreate`
или `up -d` после правки compose), `vllm-embedding` может упасть с

```
ValueError: Free memory on device cuda:0 (2.39/23.51 GiB) on startup is less
than desired GPU memory utilization (0.11, 2.59 GiB).
```

Генератор во время прогрева/захвата CUDA-графов кратковременно занимает
на ~0.7 ГиБ больше, чем после стабилизации. Лечится порядком:

```bash
# 1) генератор
docker compose -f docker-compose.yml up -d --force-recreate vllm-generate
docker inspect --format '{{.State.Health.Status}}' vllm-generate    # ждём healthy
# 2) и только потом эмбеддинг
docker compose -f docker-compose.yml up -d --force-recreate vllm-embedding
```

Это ровно то, что делает `docker/restart-vllm.sh` (генератор → ожидание
healthy → эмбеддинг). Если эмбеддинг всё же упал — достаточно повторить
`up -d vllm-embedding` после того, как генератор стал `healthy`.

### Профили моделей (с 17.12.2026)

Модели вынесены в отдельные файлы и включаются профилями:

| Профиль | Сервисы | Файл |
|---|---|---|
| `qwen` | `vllm-generate`, `vllm-embedding` | `compose-inference-qwen.yml` |
| `inkling` | `inkling` (llama.cpp) | `compose-inkling.yml` |
| `embedding-ru` | `embedding-ru` (USER-bge-m3) | `compose-embedding-ru.yml` |

```bash
./switch-inference.sh qwen|inkling|embedding-ru|off   # с правильным порядком старта
./switch-inference.sh inkling embedding-ru            # маленький эмбеддер рядом с Inkling
docker compose --profile qwen up -d                   # вручную
docker compose config --services                      # без профиля — только инфраструктура
docker compose ps                                     # видит и запущенные контейнеры моделей
```

`embedding-ru` (0,07 GPU) сочетается с `inkling`, но не с `qwen`:
у Qwen уже есть свой `vllm-embedding` (0,87 + 0,11 + 0,07 > 1,0). Скрипт
такие комбинации отвергает с кодом 2, а не запускает «наполовину».

Отдельно: на первом старте на новом сервере в логах встречаются
`[ERROR] min_frames is part of Qwen3VLVideoProcessorInitKwargs, but not
documented` — это безобидные предупреждения `transformers`, не причина
падения.

---

## Что не делать

- Не монтировать `libcuda.so.1` (и другие драйверные `.so`) руками —
  конфликт с toolkit, `device or resource busy`.
- Не смешивать `--runtime=nvidia` и `--gpus all` в одной команде.
- Не оставлять `no-cgroups = true` при обычном (rootful) Docker.
- Не возвращать `mode = legacy` / `auto` на ядре 6.12 — снова eBPF-крах
  `last insn is not an exit or jmp`.
- Не прописывать `deploy.resources.reservations.devices` в CDI-режиме.
- Не пугаться отсутствия `/dev/nvidia-caps` в контейнере: на рабочем сервере
  его тоже нет, и `nvidia-smi` работает.
- Не рассчитывать, что `TRANSFORMERS_OFFLINE=1` отменит скачивание: если модели
  нет в кэше, vLLM всё равно сходит на HF Hub. Проверять `du -sh` каталога
  `/opt/.cache/huggingface/hub/`.

---

## Проверенная матчасть

| Параметр | Рабочий сервер | Новый сервер |
|---|---|---|
| GPU | RTX 4090, 24 564 MiB | RTX 4090, 24 564 MiB |
| Драйвер | 580.65.06 (CUDA 13.0) | 580.95.05 (CUDA 13.0) |
| Ядро | 6.1.152-1-generic | 6.12.60-1-generic |
| toolkit | 1.19.0 | 1.20.3 |
| Docker | 28.3.3.astra1 | 28.3.3.astra1 |
| Cgroup | v2 / cgroupfs | v2 / cgroupfs |
| `config.toml` | `#no-cgroups = false`, `mode = "auto"` | `no-cgroups = false`, `mode = "cdi"` |
| Режим GPU | legacy (работает) | CDI + `devices: [nvidia.com/gpu=all]` |
| Образ vLLM | `vllm/vllm-openai:latest` = vLLM 0.27.0, CUDA 13.0.2 | тот же |

Образ `vllm/vllm-openai:latest` (0.27.0) собран с
`TORCH_CUDA_ARCH_LIST=7.5 8.0 8.6 8.9 9.0 10.0 12.0`, то есть RTX 4090
(SM 8.9) поддерживается.

---

## Ссылки

- NVIDIA Container Toolkit, CDI support:
  <https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html>
- Issue с eBPF-ошибкой (`last insn is not an exit or jmp`):
  <https://github.com/NVIDIA/nvidia-container-toolkit/issues/1193>
- Release v1.18.0 — переход по умолчанию на JIT-CDI:
  <https://github.com/NVIDIA/nvidia-container-toolkit/releases/tag/v1.18.0>