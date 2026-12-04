"""Общая логика потоковой отдачи ответа чата (Server-Sent Events).

Используется и в полной версии чата, и в embed-чате, чтобы поведение
(разделение «мышления» и ответа, формат событий) не расходилось.
"""

import json
from typing import AsyncIterator

from langflow_client import LangflowClient, ThinkingSplitter


def sse_pack(event: str, data: dict) -> str:
    """Одно SSE-событие. Разделитель — пустая строка после data."""
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


# Что видит пользователь, когда генерация сорвалась. Подробности (traceback)
# в чат не попадают: там внутренние пути, имена хостов и структура
# установки. Их место — журнал для администратора.
USER_ERROR_DEFAULT = "Упс, что-то пошло не так. Попробуйте ещё раз."
USER_ERROR_UNAVAILABLE = "Сервер генерации недоступен. Попробуйте через минуту."

# Признаки того, что упал не запрос, а сам сервер генерации: сеть, DNS,
# таймаут, отказ соединения. Такому пользователю бессмысленно «пробовать
# ещё раз» сию секунду — честнее сказать, что сервер недоступен.
_UNAVAILABLE_MARKERS = (
    "недоступен",
    "не удалось подключиться",
    "connection refused",
    "connection reset",
    "connection error",
    "connect timeout",
    "read timeout",
    "name or service not known",
    "dns resolution failed",
    "nodename nor servname",
    "timed out",
    "timeout",
    "таймаут",
    "502",
    "503",
    "504",
)


def user_error_text(
    detail: str,
    *,
    unavailable: str = USER_ERROR_UNAVAILABLE,
    default: str = USER_ERROR_DEFAULT,
) -> str:
    """Короткое объяснение сбоя для пользователя по тексту ошибки.

    Пользователю не показываем ни traceback, ни текст исключения: только
    понятную причину. Администратор видит полные подробности в журнале.

    ``unavailable``/``default`` — что сказать в двух случаях: сервис не
    отвечает или упало что-то другое. Загрузка файлов подставляет свои
    формулировки: там падает не генерация, а обработка документа.
    """
    low = (detail or "").lower()
    if any(marker in low for marker in _UNAVAILABLE_MARKERS):
        return unavailable
    return default


async def iter_flow_events(
    client: LangflowClient,
    flow_id: str,
    input_value: str,
    session_id: str | None,
    history_messages: int | None = None,
) -> AsyncIterator[tuple[str, str]]:
    """Поток токенов, разделённый на «мышление» и ответ.

    ``history_messages`` пробрасывается в Langflow: ``0`` — Q&A без истории
    (значение по умолчанию в ``config.CHAT_HISTORY_MESSAGES``), ``None`` —
    оставить настройку flow.

    Отдаёт:
      * ``("thinking", текст)`` — кусок рассуждения модели;
      * ``("answer", текст)`` — кусок ответа;
      * ``("final", текст)`` — финальный текст flow (событие ``output``),
        авторитетный источник для сохранения в БД;
      * ``("error", сообщение)`` — сбой, короткий текст;
      * ``("error_detail", текст)`` — полное описание сбоя (traceback) для
        журнала администратора; приходит перед ``error``;
      * ``("reset", полный текст)`` — маркер ``</think>`` не пришёл,
        значит всё, что успели отдать как «мышление», на самом деле ответ.
    """
    splitter = ThinkingSplitter()
    collected: list[str] = []

    async for kind, payload in client.stream_flow(
        flow_id, input_value, session_id, history_messages
    ):
        if kind == "error_detail":
            yield (kind, payload)
            continue
        if kind in ("error", "final"):
            yield (kind, payload)
            if kind == "error":
                return
            continue

        collected.append(payload)
        for out_kind, text in splitter.feed(payload):
            yield (out_kind, text)

    for out_kind, text in splitter.finish():
        yield (out_kind, text)

    if not splitter.marker_found:
        yield ("reset", "".join(collected))
