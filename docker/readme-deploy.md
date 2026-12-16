# Первый запуск на новом сервере: права на data-каталоги

Памятка про то, что ломается при развёртывании стека на «чистой» машине:
`langflow` падает с `PermissionError: '/app/data/.cache'`, потому что
bind-mount каталоги принадлежат root.

Дата составления: 16.12.2026.

---

## Симптом

В `docker logs langflow`:

```
FileNotFoundError: [Errno 2] No such file or directory: '/app/data/.cache/langflow'
...
└ /app/.venv/lib64/python3.14/site-packages/lfx/services/settings/groups/paths.py:79 in set_langflow_dir
  │    78 │   value = Path(cache_dir)
  │    79 │   value.mkdir(parents=True, exist_ok=True)
PermissionError: [Errno 13] Permission denied: '/app/data/.cache'
```

Контейнер падает до старта сервера (или перезапускается по кругу).

---

## Причина

| Что | Значение |
|---|---|
| Образ | `langflow-custom:latest` = `langflowai/langflow:latest` + custom-пакеты |
| Пользователь в контейнере | **uid=1000(user), gid=0(root)** |
| `HOME` | `/app/data` |
| Что создаёт Langflow при старте | `$HOME/.cache/langflow` (`platformdirs.user_cache_dir`, `lfx/services/settings/groups/paths.py`) |
| В образе `/app/data` | `1000:0`, `drwxrwxr-x` — всё стартует |
| В compose | `./langflow/langflow_data:/app/data/` — bind-mount **перекрывает** каталог из образа |

Если `./langflow/langflow_data` на хосте принадлежит `root:root` (его создал
сам Docker при `up`, если каталога не было в репозитории, или репозиторий
разворачивали под root) — у uid 1000 в нём только `r-x`, создать
`.cache/langflow` нельзя → `PermissionError`.

На рабочем сервере права правильные:

```
drwxrwxr-x 6 1000 0  docker/langflow/langflow_data
drwxr-xr-x 5 1000 0  docker/langflow/langflow_data/.cache
```

---

## Диагностика

```bash
cd /opt/enterprise_ai_shop/docker

# 1. куда смонтированы data-каталоги
docker inspect langflow --format '{{range .Mounts}}{{println .Source "->" .Destination}}{{end}}' \
  | grep -E 'data|uploads'

# 2. кому принадлежат каталоги на хосте
ls -ldn langflow/langflow_data langflow/langflow_data/.cache \
         langflow/langflow_uploads langflow/chroma_db \
         langflow/faiss_db langflow/fastembed_cache 2>&1

# 3. может ли контейнерный пользователь писать в /app/data
docker run --rm --entrypoint sh -v "$PWD/langflow/langflow_data:/app/data" \
  langflow-custom:latest -c 'id; touch /app/data/.probe && echo WRITABLE || echo NOT_WRITABLE'
```

Ожидаемо в норме: `uid=1000(user) gid=0(root)` и `WRITABLE`.

---

## Ремонт

### Скрипт (рекомендуется)

```bash
cd /opt/enterprise_ai_shop/docker
./fix-data-perms.sh --dry-run     # посмотреть текущие права, ничего не меняя
sudo ./fix-data-perms.sh          # выставить 1000:0 и u+rwX,g+rwX
```

Скрипт проходит по каталогам, которые compose монтирует в `langflow`:
`langflow_data`, `langflow_uploads`, `chroma_db`, `faiss_db`,
`fastembed_cache` — создаёт недостающие, делает `chown -R 1000:0` и
`chmod -R u+rwX,g+rwX`.

Потом:

```bash
docker compose -f docker-compose.yml up -d --force-recreate langflow
docker logs -f langflow | head -40
```

### Руками (то же самое)

```bash
cd /opt/enterprise_ai_shop/docker
sudo chown -R 1000:0 langflow/langflow_data langflow/langflow_uploads \
                       langflow/chroma_db langflow/faiss_db langflow/fastembed_cache
sudo chmod -R u+rwX,g+rwX langflow/langflow_data langflow/langflow_uploads \
                          langflow/chroma_db langflow/faiss_db langflow/fastembed_cache
docker compose -f docker-compose.yml up -d --force-recreate langflow
```

Если `.cache` остался битым от неудачного старта — его можно просто удалить
(`sudo rm -rf langflow/langflow_data/.cache`) — Langflow пересоздаст.

---

## Проверка

```bash
docker inspect --format '{{.State.Health.Status}}' langflow     # healthy
curl -sf http://localhost:7860/health && echo OK
docker exec langflow sh -c 'touch /app/data/.probe && rm /app/data/.probe && echo WRITABLE'
```

---

## Чего делать не надо

- **Не запускать `langflow` от root** (`user: "0:0"` в compose). Это сработает,
  но создаст файлы `root:root` в `langflow_data`, и следующий запуск/
  манипуляции с каталогом снова дадут сюрпризы.
- Не менять владельца всего репозитория на `1000:0` — достаточно только
  data-каталогов, которые монтируются в контейнер.

---

## Альтернатива: именованный volume

Если данные langflow не нужно держать в `./langflow/langflow_data`:

```yaml
    volumes:
      - langflow_data:/app/data
...
volumes:
  langflow_data:
```

Docker при первом подключении volume копирует содержимое и **владельцев**
из образа (там `1000:0`), и права больше не зависят от того, кто и как
развернул репозиторий. Минус — данные переезжают в docker-volume, а не в
каталог рядом с compose-файлом.

---

## Чек-лист остальных data-каталогов

Официальные образы postgres/redis стартуют от root и сами поправляют
владельца своего `PGDATA`/`/data`; `langflow` — нет (сразу от uid 1000),
поэтому он падает первым. Быстрая ревизия:

```bash
cd /opt/enterprise_ai_shop/docker
ls -ldn redis_data pgvector_data qdrant_storage chroma_data ai_shop_db \
         langflow_db langflow_redis_data langflow/langflow_* 2>&1
```

Если у каких-то из них владелец `root:root` и сервис не стартует —
владелец выставляется по uid процесса из образа
(`docker exec <container> id`), для `langflow` это `1000:0`.

---

## См. также

- [readme-gpu-cdi.md](readme-gpu-cdi.md) — GPU в Docker: nvidia-container-toolkit,
  CDI и типичные грабли
- [readme-inkling.md](readme-inkling.md) — Inkling 2 Mini (llama.cpp)
