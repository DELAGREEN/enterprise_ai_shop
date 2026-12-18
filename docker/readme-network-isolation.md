# Изоляция стека от интернета (egress-контроль)

Дата составления: 18.12.2026.

Цель: Langflow (кастомные компоненты — это Python-код), LLM-контейнеры
(vLLM, llama.cpp) и БД не должны иметь выхода в интернет. Модели и Langflow
работают только с локальными файлами и внутренними сервисами стека.

---

## Как устроено

### Сети

| Сеть | internal | Кто подключён |
|---|---|---|
| `langflow-network` | **да** | langflow, langflow-db, langflow-redis, redis, qdrant, pgvector, chroma, enterprise-ai-shop, все LLM-контейнеры, nginx, debug-tools, hostbridge |
| `ai_shop` | **да** | ai_shop_db, enterprise-ai-shop, nginx, debug-tools, hostbridge |
| `edge` | нет | **только** nginx и hostbridge |

- `internal: true` убирает у сети default gateway и NAT: контейнеры видят друг
  друга по именам, но наружу не выходят (внешние DNS-имена не резолвятся,
  запросы по IP не проходят).
- `edge` — единственная сеть без `internal`. Она нужна потому, что Docker
  **не публикует порты** контейнеров, у которых нет ни одной сети без internal
  (проверено: на этой версии Docker published-порты у internal-сети пустые).
  Через `edge` наружу смотрят только nginx (80/443) и relay `hostbridge`.
  Сам nginx — простой прокси, исходящих запросов не делает.

### Публикация портов и relay `hostbridge`

Порты `langflow` (7860) и `ai_shop_db` (5432) больше не публикуются напрямую:
они в internal-сети. Чтобы привычные `localhost`-порты продолжали работать
(отладка/psql/pgAdmin с хоста), добавлен сервис `hostbridge` на `alpine/socat`:

```
127.0.0.1:7860 -> langflow:7860   (UI/API, только loopback хоста)
127.0.0.1:5432 -> ai_shop_db:5432 (PostgreSQL, только loopback хоста)
```

Слушает **только 127.0.0.1** — из локальной сети эти порты недоступны.

### Офлайн-флаги и телеметрия

| Сервис | Настройки |
|---|---|
| `vllm-generate`, `vllm-embedding`, `embedding-ru` | `TRANSFORMERS_OFFLINE=1`, `HF_HUB_OFFLINE=1`, `VLLM_NO_USAGE_STATS=1`, `DO_NOT_TRACK=1` |
| `inkling` (llama.cpp) | `LLAMA_ARG_OFFLINE=true` (то же, что `--offline`: только кэш, без сети) |
| `langflow` | `DO_NOT_TRACK=true` (отключает телеметрию Langflow), `LANGFLOW_SSRF_ALLOWED_HOSTS` — только внутренние имена (вместо `0.0.0.0/0`) |
| `qdrant` | `QDRANT__TELEMETRY_DISABLED=true` |
| `chroma` | `ANONYMIZED_TELEMETRY=False` |

`DO_NOT_TRACK=true` Langflow читает в `langflow/services/telemetry/service.py`
и `lfx/services/telemetry/service.py` — телеметрия не отправляется.

---

## Проверка изоляции

```bash
# 1. Наружу из контейнеров нельзя (rc != 0; 6 = DNS не резолвится, 7 = connect)
docker exec langflow sh -c 'curl -m 5 -sS -o /dev/null https://example.com; echo rc=$?'
docker exec langflow sh -c 'curl -m 5 -sS -o /dev/null http://1.1.1.1; echo rc=$?'
docker exec inkling  sh -c 'curl -m 5 -sS -o /dev/null https://example.com; echo rc=$?'
docker exec embedding-ru sh -c 'curl -m 5 -sS -o /dev/null https://example.com; echo rc=$?'
docker exec debug-tools  sh -c 'curl -m 5 -sS -o /dev/null https://example.com; echo rc=$?'

# 2. Внутри стека всё работает
docker exec langflow curl -s http://qdrant:6333/healthz                # healthz check passed
docker exec langflow curl -s http://embedding-ru:8080/v1/models | head -c 80
docker exec langflow curl -s http://inkling:8080/health                # {"status":"ok"}
docker exec langflow curl -s http://enterprise-ai-shop:5001/health     # {"status":"ok",...}

# 3. С хоста: loopback-порты и nginx
curl -s http://127.0.0.1:7860/health                                   # {"status":"ok"}
ss -lnt | grep -E ':(5432|7860)\b'                                     # только 127.0.0.1
curl -s -o /dev/null -w '%{http_code}\n' -H 'Host: langflow.localhost' http://127.0.0.1/
```

---

## Обслуживание без интернета у контейнеров

Интернет остаётся у хоста и у демона Docker, поэтому:

- `docker compose build` / `docker pull` работают как обычно (демон качает образы
  сам; сами контейнеры при этом в интернет не ходят);
- **HF-кэш vLLM**: `/opt/.cache/huggingface` (Qwen3.5-9B, Qwen3-Embedding-0.6B,
  deepvk/USER-bge-m3). Обновить модель — скачать на хосте, например:
  `HF_HOME=/opt/.cache/huggingface huggingface-cli download <repo>` (или разовый
  `docker run --rm --network bridge ...`);
- **веса Inkling**: `/opt/.cache/llama.cpp` (~17 ГБ, HF-раскладка llama.cpp).
  Перенос на новый сервер — `rsync -a /opt/.cache/llama.cpp/ server:/opt/.cache/llama.cpp/`.
  Альтернатива: `./fetch-inkling-weights.sh` на хосте (плоские файлы) + вариант
  `-m /models/...` из шапки `compose-inkling.yml`. Без весов `inkling` с
  `LLAMA_ARG_OFFLINE=true` не стартует (в логах — ошибка поиска модели в кэше);
- **fastembed cache** (bm25): `./langflow/fastembed_cache` — уже примонтирован;
- **зависимости компонентов Langflow**: должны быть установлены при сборке
  образа `langflow-custom` (`Dockerfile.custom-langflow` / `docker build`).
  В рантайме `pip`/`uv` из интернета недоступен: если компонент попросит новую
  зависимость при запуске — установка не пройдёт;
- **разово дать контейнеру интернет** (доустановить что-то, скачать веса):
  запустить отдельный контейнер вне стека с обычной сетью —
  `docker run --rm --network bridge -v /opt/.cache/huggingface:/root/.cache/huggingface ...`
  — или временно добавить сервису сеть `bridge` и убрать её после (не оставлять).

---

## Что учитывать

- `extra_hosts: host.docker.internal:host-gateway` продолжает работать (это
  адрес шлюза той же internal-сети): контейнеры могут достучаться до сервисов,
  слушающих порт на самом хосте. Если это лишнее — убрать `extra_hosts`.
- Модели, Langflow и кастомные компоненты **не могут** обращаться к внешним
  API (OpenAI, веб-поиск, любые сайты). Если понадобится — это осознанное
  изменение: подключить нужный контейнер к `edge` (или к сети `bridge`) на время.
- `hostbridge` удалять нельзя, если нужны `127.0.0.1:7860` / `127.0.0.1:5432`.
  На проде с `docker-compose.prod.yml` nginx слушает 443, и Langflow доступен
  как `https://langflow.main.local`.
- Сам nginx и `hostbridge` подключены к `edge`, т.е. технически имеют маршрут
  наружу. Nginx наружу не запрашивает (только проксирование входящих), socat
  умеет только пересылку на `langflow:7860` / `ai_shop_db:5432`.

---

## См. также

- [readme-deploy.md](readme-deploy.md) — деплой, nginx (стенд/прод), права data-каталогов
- [readme-gpu-cdi.md](readme-gpu-cdi.md) — GPU в Docker (CDI/toolkit), профили моделей
- [readme-inkling.md](readme-inkling.md) — Inkling 2 Mini (llama.cpp), веса и кэш

