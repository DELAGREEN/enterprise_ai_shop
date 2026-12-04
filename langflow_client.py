import ast
import logging
import re
import traceback
import httpx
import config
import time 
import json
from typing import Any
from typing import AsyncIterator
from typing import BinaryIO
from pathlib import Path

logger = logging.getLogger(__name__)


def _demo_flow_list() -> list[dict]:
    """Возвращает список flow для демо-режима без Langflow."""
    if not config.ENABLE_DEMO_MODE:
        return []
    return [{
        "id": config.DEMO_FLOW_ID,
        "name": config.DEMO_FLOW_NAME,
        "description": config.DEMO_FLOW_DESCRIPTION,
        "is_published": True,
    }]


def _demo_flow_response(input_value: str) -> dict:
    """Возвращает mock-ответ, который распознаётся текущим парсером ответов."""
    prompt = (input_value or "").strip() or "тестовый запрос"
    answer = f"[DEMO MODE] Это демо-ответ для: {prompt}. Langflow и vLLM сейчас недоступны, но интерфейс уже работает как надо."
    return {
        "outputs": [{
            "outputs": [{
                "results": {
                    "message": {"text": answer}
                }
            }]
        }]
    }

def find_disconnected_inputs(flow: dict) -> list[str]:
    """ID входных компонентов (Chat Input) без исходящих связей.

    Langflow стартует запуск с входного компонента. Если он никуда не
    подключён, граф «выполняется» за доли секунды и не делает ничего.
    """
    data = (flow or {}).get("data") or {}
    nodes = data.get("nodes") or []
    edges = data.get("edges") or []
    sources = {edge.get("source") for edge in edges if isinstance(edge, dict)}

    disconnected = []
    for node in nodes:
        node_id = node.get("id")
        node_type = (node.get("data") or {}).get("type")
        if node_id and node_type == "ChatInput" and node_id not in sources:
            disconnected.append(node_id)
    return disconnected


def build_file_tweaks(flow: dict, file_paths: list[str]) -> dict:
    """Собирает tweaks, чтобы Read File получил загруженные файлы.

    В Langflow 1.11.2 поле ``files`` из запроса на запуск попадает ТОЛЬКО
    в Chat Input (``lfx/graph/vertex/base.py``:
    ``if self._is_chat_input() ... chat_input.update({"files": files})``).
    Read File читает файлы из своего поля ``path`` (FileInput), поэтому путь
    нужно передавать через tweaks конкретного компонента.
    """
    if not file_paths:
        return {}

    nodes = ((flow or {}).get("data") or {}).get("nodes") or []
    tweaks: dict[str, dict] = {}

    for node in nodes:
        node_id = node.get("id")
        template = ((node.get("data") or {}).get("node") or {}).get("template") or {}
        if not node_id or not isinstance(template, dict):
            continue

        for field_name, field in template.items():
            if not isinstance(field, dict):
                continue
            if field.get("_input_type") != "FileInput":
                continue
            # Chat Input.files Langflow заполняет сам из payload["files"]
            if field.get("name") == "files":
                continue

            tweaks.setdefault(node_id, {})[field_name] = (
                list(file_paths) if field.get("list", True) else file_paths[0]
            )

    return tweaks


def build_media_tweaks(flow: dict, media_url: str, token: str) -> dict:
    """Прокидывает адрес приёмника картинок в компоненты парсера.

    Парсер ГОСТа живёт внутри Langflow и не имеет доступа к базе приложения,
    поэтому найденные в документе схемы он отправляет HTTP-запросом. Адрес и
    токен передаём через tweaks — так же, как прогресс ингеста: иначе их
    пришлось бы держать в самом flow, а правка в интерфейсе Langflow не
    попадает в git и теряется при пересборке кубика.

    Подставляем только в те узлы, где поля реально есть: flow со старой
    версией парсера не сломается.
    """
    if not media_url:
        return {}
    values = {"media_url": media_url, "media_token": token}
    nodes = ((flow or {}).get("data") or {}).get("nodes") or []
    tweaks: dict[str, dict] = {}

    for node in nodes:
        node_id = node.get("id")
        template = ((node.get("data") or {}).get("node") or {}).get("template") or {}
        if not node_id or not isinstance(template, dict):
            continue
        matched = {name: value for name, value in values.items() if name in template}
        if matched:
            tweaks[node_id] = matched

    return tweaks


def build_progress_tweaks(
    flow: dict, job_id: str, progress_url: str, token: str
) -> dict:
    """Прокидывает адрес приёмника прогресса в компоненты flow.

    Langflow не отдаёт прогресс выполнения в job API, поэтому компонент
    сам стучится в приложение. Чтобы он знал куда и про какую задачу —
    передаём ``job_id``, ``progress_url`` и ``progress_token`` через tweaks.

    Подставляем только в те узлы, где такие поля реально есть: если flow
    собран со старой версией парсера, лишних tweaks не появится и запуск
    не сломается.
    """
    values = {
        "job_id": job_id,
        "progress_url": progress_url,
        "progress_token": token,
    }
    nodes = ((flow or {}).get("data") or {}).get("nodes") or []
    tweaks: dict[str, dict] = {}

    for node in nodes:
        node_id = node.get("id")
        template = ((node.get("data") or {}).get("node") or {}).get("template") or {}
        if not node_id or not isinstance(template, dict):
            continue

        matched = {name: value for name, value in values.items() if name in template}
        if matched:
            tweaks[node_id] = matched

    return tweaks


def build_history_tweaks(flow: dict, messages: int) -> dict:
    """Tweaks, отключающие память разговора в узлах Agent.

    Langflow-овский ``Agent`` читает историю сессии через
    ``aget_agent_chat_history(..., n_messages=self.n_messages)`` и на нуле
    возвращает пустой список — это штатный способ выключить память. Поле
    ``n_messages`` есть не только у Agent, поэтому ищем по шаблону узла, а не
    по id: id в разных flow разные.

    Настройку передаём на каждый запуск, а не полагаемся на значение,
    сохранённое во flow: во-первых, правка в интерфейсе Langflow не попадает
    в git и теряется при пересборке кубика, во-вторых, так значение задаётся
    одним местом — ``config.CHAT_HISTORY_MESSAGES``.
    """
    nodes = ((flow or {}).get("data") or {}).get("nodes") or []
    tweaks: dict[str, dict] = {}

    for node in nodes:
        node_id = node.get("id")
        template = ((node.get("data") or {}).get("node") or {}).get("template") or {}
        if not node_id or not isinstance(template, dict):
            continue
        if "n_messages" not in template:
            continue
        tweaks[node_id] = {"n_messages": int(messages)}

    return tweaks


# id узлов с памятью кэшируем по flow: определение flow — это лишний запрос на
# каждый вопрос, а меняется оно только при правке графа.
_HISTORY_NODES_CACHE: dict[str, tuple[float, list[str]]] = {}
_HISTORY_NODES_TTL = 300.0  # секунды


def _response_detail(response: httpx.Response) -> Any:
    """Достаёт тело ошибки Langflow для логов и ответа API."""
    try:
        data = response.json()
    except Exception:
        return response.text
    if isinstance(data, dict):
        return data.get("detail", data)
    return data


#-------- Кэш списка flow---------
_FLOW_CACHE: dict[str, Any] = {"data": None, "ts": 0.0}
_FLOW_TTL = 30.0 # секунды

#-------- Regex для "Мышления" --------
_THINK_PAIRED = re.compile(r"<think>(.*?)</think>", re.DOTALL | re.IGNORECASE)
_THINK_CLOSE_ONLY = re.compile(r"^(.*?)</think>", re.DOTALL | re.IGNORECASE)


def invalidate_flow_cache() -> None:
    """Сбросить кэш списка flow (вызвать после publish/edit) в админке."""
    _FLOW_CACHE["data"] = None
    _FLOW_CACHE["ts"] = 0.0
    logger.info("Кэш списка flow сброшен")

class LangflowClient:
    def __init__(self, base_url: str | None = None, api_key: str | None = None):
        self.base_url = (base_url or config.LANGFLOW_URL).rstrip("/")
        self.api_key = api_key or config.LANGFLOW_API_KEY

    @property
    def headers(self) -> dict:
        h = {"Content-Type": "application/json"}
        if self.api_key:
            h["x-api-key"] = self.api_key
        return h

    @property
    def _api_root(self) -> str:
        """Корневой URL Langflow без /api/v1 (если он был)."""
        root = self.base_url.rstrip("/")
        if root.endswith("/api/v1"):
            root = root[:-7]  # отрезаем /api/v1
        return root

    async def get_all_flows(self) -> list:
        if config.ENABLE_DEMO_MODE:
            flows = _demo_flow_list()
            _FLOW_CACHE["data"] = flows
            _FLOW_CACHE["ts"] = time.monotonic()
            return flows

        now = time.monotonic()

        # Свежий кэш - отдаём сразу
        if _FLOW_CACHE["data"] is not None and (now - _FLOW_CACHE["ts"]) <_FLOW_TTL:
            return _FLOW_CACHE["data"]
        # Идём в Langflow
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.get(f"{self.base_url}/flows/", headers=self.headers)
                r.raise_for_status()
                data = r.json()
                if isinstance(data, list):
                    flows = data
                # некоторые версии Langflow заворачивают в {"flows": [...]}
                elif isinstance(data, dict) and "flows" in data:
                    flows = data["flows"]
                else:
                    flows = []

                _FLOW_CACHE["data"] = flows
                _FLOW_CACHE["ts"] = now
                return flows
        except Exception:
            # Устаревший кэш лечше, чем пустой список
            stale = _FLOW_CACHE["data"]
            if stale is not None:
                logger.warning("Отдаём устаревший кэш %d записей", len(stale))
                return stale
            return []

    async def _history_tweaks(self, flow_id: str, messages: int) -> dict:
        """Tweaks с ``n_messages`` для flow (с кэшем id узлов).

        Сбой получения flow не должен ломать чат: без tweaks ответ придёт, но
        с историей, поэтому пишем предупреждение — иначе «история почему-то
        работает» будет выглядеть как загадка.
        """
        now = time.monotonic()
        cached = _HISTORY_NODES_CACHE.get(flow_id)
        if cached and now - cached[0] < _HISTORY_NODES_TTL:
            node_ids = cached[1]
        else:
            try:
                flow = await self.get_flow(flow_id)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    "Не удалось получить flow %s для отключения истории: %s", flow_id, e
                )
                return {}
            node_ids = list(build_history_tweaks(flow, messages))
            _HISTORY_NODES_CACHE[flow_id] = (now, node_ids)
            logger.info(
                "История чата для flow %s: n_messages=%s (узлы: %s)",
                flow_id,
                messages,
                ", ".join(node_ids) or "нет",
            )

        if not node_ids:
            logger.warning(
                "Во flow %s нет поля n_messages — история разговора останется "
                "включённой",
                flow_id,
            )
            return {}
        return {node_id: {"n_messages": int(messages)} for node_id in node_ids}

    async def run_flow(
        self,
        flow_id: str,
        input_value: str,
        session_id: str | None = None,
        history_messages: int | None = None,
    ) -> dict:
        """Запуск flow.

        ``history_messages`` — сколько прошлых сообщений сессии подмешать в
        промпт. ``None`` — не трогать настройку flow. ``0`` — Q&A без истории
        (см. ``config.CHAT_HISTORY_MESSAGES``).
        """
        if config.ENABLE_DEMO_MODE:
            return _demo_flow_response(input_value)

        payload = {
            "input_value": input_value,
            "output_type": "chat",
            "input_type": "chat",
        }
        if session_id:
            payload["session_id"] = session_id
        if history_messages is not None:
            tweaks = await self._history_tweaks(flow_id, history_messages)
            if tweaks:
                payload["tweaks"] = tweaks

        try:
            async with httpx.AsyncClient(timeout=180.0) as client:
                r = await client.post(
                    f"{self.base_url}/run/{flow_id}",
                    json=payload,
                    headers=self.headers,
                )
                r.raise_for_status()
                return r.json()
        except Exception as e:
            logger.exception("Ошибка запуска flow %s: %s", flow_id, e)
            return {"error": str(e)}

    async def stream_flow(
        self,
        flow_id: str,
        input_value: str,
        session_id: str | None = None,
        history_messages: int | None = None,
    ) -> AsyncIterator[tuple[str, str]]:
        """Потоковый запуск flow.

        Отдаёт пары ``("token", кусок)`` по мере генерации, ``("final", текст)``
        по событию ``output`` (финальный текст flow) и ``("error", msg)``
        при сбое. Langflow стримит SSE, где тип события лежит в поле ``event``
        JSON-а: ``token`` — кусок текста, ``output`` — итог, ``end`` — конец,
        ``error`` — ошибка.

        ``history_messages`` — как в :meth:`run_flow`: ``0`` отключает память
        разговора, ``None`` оставляет настройку flow.
        """
        if config.ENABLE_DEMO_MODE:
            demo = _demo_flow_response(input_value)
            text = demo["outputs"][0]["outputs"][0]["results"]["message"]["text"]
            yield ("token", text)
            return

        payload = {
            "flow_id": flow_id,
            "input_value": input_value,
            "mode": "stream",
        }
        if session_id:
            payload["session_id"] = session_id
        if history_messages is not None:
            tweaks = await self._history_tweaks(flow_id, history_messages)
            if tweaks:
                payload["tweaks"] = tweaks

        try:
            async with httpx.AsyncClient(timeout=300.0) as client:
                async with client.stream(
                    "POST",
                    f"{self._api_root}/api/v2/workflows",
                    json=payload,
                    headers=self.headers,
                ) as r:
                    if r.status_code >= 400:
                        body = await r.aread()
                        logger.error(
                            "Langflow stream вернул %s: %s",
                            r.status_code,
                            body[:500],
                        )
                        # Тело ответа — администратору: там может быть
                        # причина отказа, а пользователю хватит кода.
                        yield ("error_detail", f"HTTP {r.status_code}: {body[:4000]!r}")
                        yield ("error", f"Langflow вернул ошибку {r.status_code}")
                        return

                    async for line in r.aiter_lines():
                        if not line or not line.startswith("data:"):
                            continue
                        try:
                            evt = json.loads(line[5:].strip())
                        except ValueError:
                            continue

                        name = evt.get("event")
                        data = evt.get("data") or {}

                        if name == "token":
                            chunk = data.get("chunk")
                            if chunk:
                                yield ("token", chunk)
                        elif name == "output":
                            text = _stream_output_text(data)
                            if text:
                                yield ("final", text)
                        elif name == "error":
                            message, details = extract_stream_error(data)
                            # Подробности — до короткого текста: поток
                            # читается до конца только после события error,
                            # поэтому traceback обязан уйти раньше.
                            if details and details != message:
                                yield ("error_detail", details)
                            yield ("error", message)
                        elif name == "end":
                            return
        except httpx.HTTPError as e:
            logger.exception("Ошибка потока Langflow %s: %s", flow_id, e)
            yield ("error_detail", traceback.format_exc())
            yield ("error", "Langflow недоступен")

    async def delete_session(self, session_id: str) -> None:
        """Удаляет память разговора (все сообщения сессии) в Langflow.

        ``session_id`` — это ``chats.id``. Langflow отвечает 204 и в том
        случае, когда сессии нет, поэтому результат надо проверять отдельно
        через :meth:`session_message_count`.
        """
        if config.ENABLE_DEMO_MODE:
            return
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.delete(
                f"{self._api_root}/api/v1/monitor/messages/session/{session_id}",
                headers=self.headers,
            )
            if r.status_code not in (200, 204, 404):
                r.raise_for_status()

    async def session_message_count(self, session_id: str) -> int:
        """Сколько сообщений осталось у сессии в Langflow."""
        if config.ENABLE_DEMO_MODE:
            return 0
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(
                f"{self._api_root}/api/v1/monitor/messages",
                params={"session_id": session_id},
                headers=self.headers,
            )
            r.raise_for_status()
            data = r.json()
        return len(data) if isinstance(data, list) else 0

    async def delete_sessions(self, session_ids: list[str]) -> int:
        """Массовое удаление сессий (Langflow принимает до 500 за раз)."""
        if config.ENABLE_DEMO_MODE or not session_ids:
            return 0

        deleted = 0
        async with httpx.AsyncClient(timeout=60.0) as client:
            for i in range(0, len(session_ids), 500):
                batch = session_ids[i : i + 500]
                r = await client.delete(
                    f"{self._api_root}/api/v1/monitor/messages/sessions",
                    json=batch,
                    headers=self.headers,
                )
                r.raise_for_status()
                try:
                    deleted += int((r.json() or {}).get("deleted_count") or 0)
                except (ValueError, TypeError):
                    pass
        return deleted

    async def get_flow(self, flow_id: str) -> dict:
        """Полное определение flow (нужно для tweaks файловых компонентов)."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(
                f"{self.base_url}/flows/{flow_id}",
                headers=self.headers,
            )
            r.raise_for_status()
            return r.json()

    async def list_user_files(self) -> list:
        """Файлы текущего пользователя API-ключа (v2, user-scoped)."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(
                f"{self._api_root}/api/v2/files",
                headers=self.headers,
            )
            r.raise_for_status()
            data = r.json()
        return data if isinstance(data, list) else []

    async def delete_user_file(self, file_id: str) -> None:
        """Удаляет файл из хранилища пользователя по id."""
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.delete(
                f"{self._api_root}/api/v2/files/{file_id}",
                headers=self.headers,
            )
            if r.status_code not in (200, 204, 404):
                r.raise_for_status()

    async def upload_file(self, file: BinaryIO, filename: str, flow_id: str) -> dict:
        """Загружает файл, сохраняя его оригинальное имя.

        Flow-scoped ``/api/v1/files/upload/{flow_id}`` добавляет к имени
        timestamp (``2026-11-19_13-09-24_gost.docx``), и этот префикс потом
        попадает в payload Qdrant. Поэтому используем ``/api/v2/files``:
        он хранит файл как ``{user_id}/{filename}`` без переименования.

        Перед загрузкой удаляем прежнюю версию с тем же именем — иначе
        Langflow добавит суффикс ``" (1)"`` и имя снова «поедет».
        """
        name = Path(filename).name

        try:
            for existing in await self.list_user_files():
                if Path(str(existing.get("path") or "")).name == name:
                    await self.delete_user_file(existing["id"])
                    logger.info("Удалён прежний файл %s (%s)", name, existing["id"])
        except httpx.HTTPError as e:
            # Не блокируем загрузку из-за неудачной очистки
            logger.warning("Не удалось очистить прежнюю версию %s: %s", name, e)

        async with httpx.AsyncClient(timeout=120.0) as client:
            r = await client.post(
                f"{self._api_root}/api/v2/files",
                files={"file": (name, file)},
                headers={"x-api-key": self.api_key} if self.api_key else {},
            )
            r.raise_for_status()
            data = r.json()

        logger.info("Langflow upload %r → flow %s: %s", filename, flow_id, data)

        # Нормализуем ответ: jobs.py ожидает path/file_path.
        if isinstance(data, dict):
            if not data.get("path"):
                data["path"] = data.get("file_path")
            if not data.get("file_path"):
                data["file_path"] = data.get("path")
        return data

    async def run_flow_background(
        self,
        flow_id: str,
        inputs: dict,
        session_id: str | None = None,
        progress: dict | None = None,
        media: dict | None = None,
    ) -> dict:
        """Ставит flow в очередь Langflow (``mode=background``).

        ВАЖНО: ``/api/v2/workflows`` принимает ``WorkflowRunRequest`` с
        ``additionalProperties=false``. ``output_type``/``input_type`` —
        параметры старого ``/api/v1/run``; в v2 они запрещены (HTTP 422).

        ``progress`` — ``{"job_id", "url", "token"}``: адрес приёмника
        прогресса. Прокидывается в компоненты через tweaks, чтобы парсер
        мог отчитываться о разборе страниц.
        """
        file_paths = [p for p in inputs.get("file_paths", []) if p]
        if not file_paths and inputs.get("file_path"):
            file_paths = [inputs["file_path"]]
        input_value = inputs.get("input_value") or "Проанализируй файл"

        payload = {
            "flow_id": flow_id,
            "input_value": input_value,
            "mode": "background",
        }

        # Определение flow нужно и для файловых tweaks, и для прогресса,
        # поэтому запрашиваем один раз.
        flow: dict | None = None
        tweaks: dict = {}
        if file_paths or progress or media:
            try:
                flow = await self.get_flow(flow_id)
            except httpx.HTTPError as e:
                logger.warning("Не удалось получить flow %s для tweaks: %s", flow_id, e)

        if file_paths:
            # ``files`` Langflow кладёт в Chat Input (если он есть во flow).
            payload["files"] = file_paths
            # Read File берёт файлы из своего поля ``path`` → нужны tweaks.
            file_tweaks = build_file_tweaks(flow, file_paths) if flow else {}
            if file_tweaks:
                tweaks.update(file_tweaks)
            else:
                logger.warning(
                    "Во flow %s не найден файловый компонент (FileInput) — "
                    "файлы уйдут только в Chat Input",
                    flow_id,
                )

        if progress and flow:
            progress_tweaks = build_progress_tweaks(
                flow, progress["job_id"], progress["url"], progress["token"]
            )
            if progress_tweaks:
                for node_id, values in progress_tweaks.items():
                    tweaks.setdefault(node_id, {}).update(values)
                logger.info(
                    "Прогресс будет отправляться на %s (%d компонент(ов))",
                    progress["url"],
                    len(progress_tweaks),
                )
            else:
                logger.warning(
                    "Во flow %s нет полей job_id/progress_url — прогресс "
                    "не будет отправляться. Обновите компонент парсера.",
                    flow_id,
                )

        if media and flow:
            media_tweaks = build_media_tweaks(flow, media["url"], media["token"])
            if media_tweaks:
                for node_id, values in media_tweaks.items():
                    tweaks.setdefault(node_id, {}).update(values)
                logger.info(
                    "Картинки из документов будут сохраняться через %s (%d компонент(ов))",
                    media["url"],
                    len(media_tweaks),
                )
            else:
                logger.info(
                    "Во flow %s нет полей media_url/media_token — картинки "
                    "из документов сохраняться не будут",
                    flow_id,
                )

        if file_paths:
            disconnected = find_disconnected_inputs(flow) if flow else []
            if disconnected:
                logger.warning(
                    "Во flow %s входной компонент %s не подключён к графу: "
                    "Langflow стартует с него и завершит запуск без результата",
                    flow_id,
                    ", ".join(disconnected),
                )

        if tweaks:
            payload["tweaks"] = tweaks
            logger.info("Tweaks: %s", json.dumps(tweaks, default=str))

        if session_id:
            payload["session_id"] = session_id

        logger.info("Calling Langflow API: %s/api/v2/workflows", self._api_root)
        logger.info("Payload: %s", json.dumps(payload, default=str))

        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                r = await client.post(
                    f"{self._api_root}/api/v2/workflows",
                    json=payload,
                    headers=self.headers,
                )
                logger.info("Response status: %s", r.status_code)
                logger.info("Response body: %s", r.text)

                if r.status_code >= 400:
                    detail = _response_detail(r)
                    logger.error("Langflow API вернул %s: %s", r.status_code, detail)
                    return {
                        "error": True,
                        "status_code": r.status_code,
                        "detail": detail,
                        "message": (
                            "Ошибка валидации запроса к Langflow"
                            if r.status_code == 422
                            else "Ошибка запуска flow в Langflow"
                        ),
                    }
                return r.json()
        except httpx.HTTPError as e:
            logger.exception("Ошибка соединения с Langflow: %s", e)
            return {
                "error": True,
                "status_code": 502,
                "detail": str(e),
                "message": "Langflow недоступен",
            }

    async def get_job_status(self, langflow_job_id: str) -> dict:
        """Возвращает статус background-job.

        Langflow отдаёт HTTP 500 с ``detail.code == "JOB_FAILED"``, когда
        job завершился ошибкой. Это штатный статус, а не сетевая ошибка,
        поэтому превращаем его в ``{"status": "failed"/"timeout", ...}``.
        """
        async with httpx.AsyncClient(timeout=30.0) as client:
            r = await client.get(
                f"{self._api_root}/api/v2/workflows",
                params={"job_id": langflow_job_id},
                headers=self.headers,
            )

            try:
                data = r.json()
            except Exception:
                data = None

            detail = data.get("detail") if isinstance(data, dict) else None
            if isinstance(detail, dict) and detail.get("code") == "JOB_FAILED":
                error_detail = detail.get("error_detail") or detail
                status = (
                    "timeout"
                    if "timed out" in str(error_detail).lower()
                    else "failed"
                )
                return {
                    "job_id": langflow_job_id,
                    "status": status,
                    "errors": [error_detail],
                }

            r.raise_for_status()
            return data or {}


    async def stop_job(self, langflow_job_id: str) -> dict:
        """Останавливает фоновый запуск в Langflow.

        Нужно перед удалением задачи из БД: если просто убрать строку, воркер
        Langflow продолжит считать документ, а прогресс будет стучаться в
        404. Несколько таких «призраков» занимают все воркеры.

        Возвращает ``{"stopped": bool, "reason": str}``. Уже завершившийся
        job (404 / ``JOB_NOT_FOUND``) — не ошибка: останавливать нечего.
        """
        if not langflow_job_id:
            return {"stopped": False, "reason": "no_langflow_job_id"}

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    f"{self._api_root}/api/v2/workflows/stop",
                    json={"job_id": langflow_job_id},
                    headers=self.headers,
                )
        except httpx.HTTPError as e:
            logger.warning("Не удалось остановить job %s: %s", langflow_job_id, e)
            return {"stopped": False, "reason": str(e)}

        if r.status_code == 200:
            return {"stopped": True, "reason": "stopped"}

        detail = _response_detail(r)
        code = ""
        if isinstance(detail, dict):
            code = str(detail.get("code") or "")
        # Задача уже закончилась — это нормальный исход, а не сбой.
        if r.status_code == 404 or code == "JOB_NOT_FOUND":
            return {"stopped": False, "reason": "already_finished"}

        logger.warning(
            "Langflow не остановил job %s: HTTP %s %s",
            langflow_job_id, r.status_code, detail,
        )
        return {"stopped": False, "reason": str(detail)}


def _stream_output_text(data: dict) -> str:
    """Достаёт финальный текст из события ``output`` SSE-потока Langflow."""
    content = data.get("content")
    if isinstance(content, str) and content.strip():
        return content
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
            else:
                parts.append(str(item))
        joined = "".join(parts)
        if joined.strip():
            return joined

    message = (data.get("results") or {}).get("message") or {}
    text = message.get("text") or (message.get("data") or {}).get("text")
    return text or ""


class ThinkingSplitter:
    """Делит поток токенов на «мышление» и ответ по тегу ``</think>``.

    Модель без открывающего тега сначала генерирует рассуждение, затем
    ``</think>``, затем сам ответ. Маркер может прийти разбитым между
    чанками, поэтому последние ``len("</think>") - 1`` символов
    придерживаются до следующего куска.
    """

    _CLOSE = "</think>"
    _OPEN = "<think>"
    _TAIL = len("</think>") - 1

    def __init__(self) -> None:
        self._pending = ""
        self._in_answer = False
        self.marker_found = False

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        if not chunk:
            return []

        if self._in_answer:
            return [("answer", chunk)]

        self._pending += chunk
        idx = self._pending.lower().find(self._CLOSE)
        if idx == -1:
            # Держим хвост: маркер может быть разрезан между чанками
            if len(self._pending) <= self._TAIL:
                return []
            head = self._pending[: -self._TAIL]
            self._pending = self._pending[-self._TAIL :]
            return [("thinking", head)]

        thinking = self._pending[:idx]
        answer = self._pending[idx + len(self._CLOSE) :]
        self._pending = ""
        self._in_answer = True
        self.marker_found = True

        open_idx = thinking.lower().find(self._OPEN)
        if open_idx != -1:
            thinking = thinking[open_idx + len(self._OPEN) :]

        out: list[tuple[str, str]] = []
        if thinking:
            out.append(("thinking", thinking))
        if answer:
            out.append(("answer", answer))
        return out

    def finish(self) -> list[tuple[str, str]]:
        if not self._pending:
            return []
        pending, self._pending = self._pending, ""
        return [("answer", pending)]


def prefer_full_answer(streamed: str, final: str) -> str:
    """Выбирает между потоковым и финальным ответом, отдавая более полный.

    Langflow сериализует результат flow с ограничением
    ``MAX_TEXT_LENGTH = 6000`` символов: всё, что длиннее, приходит
    обрезанным посреди слова с «...» в конце
    (``lfx/utils/util_strings.py: truncate_long_strings``). Поток токенов
    этим не страдает. Поэтому приоритет у длинного текста: иначе готовый
    ответ подменялся обрубком на 6003 символа.

    Длины равны — берём финальный: он прошёл через parse_thinking и не
    содержит служебных тегов.
    """
    streamed = (streamed or "").strip()
    final = (final or "").strip()

    if not final:
        return streamed
    if not streamed:
        return final
    return final if len(final) >= len(streamed) else streamed


def parse_thinking(text: str) -> tuple[str, str]:
    """Возвращает (clean_text, thinking). Поддерживает <think>...</think> и ...</think>."""
    if not text:
        return "", ""

    paired = _THINK_PAIRED.findall(text)
    if paired:
        thinking = "\n\n".join(p.strip() for p in paired if p.strip())
        clean = _THINK_PAIRED.sub("", text).strip()
        return clean, thinking

    if "</think>" in text.lower():
        m = _THINK_CLOSE_ONLY.match(text)
        if m:
            thinking = m.group(1).strip()
            clean = text[m.end():].strip()
            return clean, thinking

    return text.strip(), ""


def extract_output_text(data) -> str:
    """Достаём текст из ответа Langflow (структура зависит от версии)."""
    if not data:
        return ""
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        if "error" in data:
            return f"Ошибка Langflow: {data['error']}"

        # v2 (/api/v2/workflows): {"output": {"reason": ..., "text": ...}}
        output = data.get("output")
        if isinstance(output, dict):
            if output.get("text") is not None:
                return str(output["text"])
        elif isinstance(output, str):
            return output

        outputs = data.get("outputs")

        # v1: outputs — список вложенных структур
        if isinstance(outputs, list):
            for out in outputs:
                for inner in out.get("outputs", []) or []:
                    results = inner.get("results") or {}
                    msg = results.get("message")
                    if isinstance(msg, dict) and msg.get("text"):
                        return msg["text"]
                    if isinstance(msg, str):
                        return msg
                    for o in inner.get("outputs", []) or []:
                        if isinstance(o, dict) and o.get("text"):
                            return o["text"]

        # v2: outputs — словарь component_id -> ComponentOutput
        if isinstance(outputs, dict):
            for item in outputs.values():
                if not isinstance(item, dict):
                    continue
                content = item.get("content")
                if isinstance(content, dict):
                    if content.get("text"):
                        return str(content["text"])
                    message = content.get("message")
                    if isinstance(message, str) and message:
                        return message
                    if isinstance(message, dict) and message.get("text"):
                        return str(message["text"])
                if isinstance(content, str) and content:
                    return content

        # v2-ответ явно сообщает, что текста нет (reason: none/multiple/...)
        if isinstance(output, dict) and "reason" in output:
            return ""

        for key in ("result", "text"):
            if key in data:
                return str(data[key])
        return str(data)
    return str(data)


_SHORT_ERROR_LIMIT = 200


def _short_error(text: str) -> str:
    """Однострочное сообщение об ошибке разумной длины."""
    line = " ".join(str(text or "").split())
    if len(line) > _SHORT_ERROR_LIMIT:
        line = line[: _SHORT_ERROR_LIMIT - 1].rstrip() + "…"
    return line


def _error_contents(payload: dict) -> list[dict]:
    """Блоки ``content_blocks[*].contents`` из сообщения об ошибке Langflow."""
    contents: list[dict] = []
    for block in payload.get("content_blocks") or []:
        if not isinstance(block, dict):
            continue
        for item in block.get("contents") or []:
            if isinstance(item, dict):
                contents.append(item)
    return contents


def extract_stream_error(data) -> tuple[str, str]:
    """Разбирает ошибку потока Langflow на ``(короткий текст, подробности)``.

    Langflow присылает ошибку целым объектом сообщения, сериализованным в
    строку: короткий текст в ``data.text``, а полный traceback — в
    ``data.content_blocks[].contents[].traceback``. Раньше в чат уходил
    ``str()`` всего объекта: около 11 КБ питоновского repr с путями,
    именами внутренних хостов и структурой установки. Пользователю это
    читать бессмысленно, а показывать — тем более.

    Короткий текст уходит пользователю (после перевода в человеческий вид),
    подробности — администратору в журнал ``llm_request_log``.
    """
    payload = data
    if isinstance(payload, str):
        try:
            parsed = ast.literal_eval(payload.strip())
        except (ValueError, SyntaxError, MemoryError):
            parsed = None
        if isinstance(parsed, dict):
            payload = parsed

    if not isinstance(payload, dict):
        text = str(data or "").strip()
        return _short_error(text), text

    # Внешний слой — объект события, сообщение лежит в его ``data``.
    inner = payload.get("data")
    if not isinstance(inner, dict):
        inner = payload

    contents = _error_contents(inner) or _error_contents(payload)

    details_parts: list[str] = []
    for item in contents:
        trace = item.get("traceback")
        if trace:
            details_parts.append(str(trace).rstrip())

    short = ""
    for source in (inner, payload):
        for key in ("text", "error", "message", "reason"):
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                short = value
                break
        if short:
            break
    if not short:
        for item in contents:
            reason = item.get("reason")
            if reason:
                short = str(reason)
                break

    # ``reason`` приходит в markdown: ``**ValueError** - **Details: …**``.
    short = _short_error(short.replace("**", ""))
    details = "\n\n".join(details_parts) or short
    return short, details


def extract_error_text(data) -> str:
    """Человекочитаемое описание ошибок job/flow."""
    if not data:
        return ""
    if isinstance(data, str):
        return data
    if isinstance(data, dict):
        errors = data.get("errors")
        if errors:
            return extract_error_text(errors)
        for key in ("error", "message", "detail"):
            value = data.get(key)
            if value:
                return extract_error_text(value)
        return ""
    if isinstance(data, list):
        parts = []
        for item in data:
            if isinstance(item, dict):
                value = (
                    item.get("error")
                    or item.get("message")
                    or (item.get("data") or {}).get("text")
                )
                if value:
                    parts.append(str(value))
            else:
                parts.append(str(item))
        return "; ".join(p for p in parts if p)
    return str(data)