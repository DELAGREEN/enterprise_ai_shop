import logging
import traceback
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

import chat_purge
import config
import uploads
from database import AsyncSessionLocal, get_db
from langflow_client import (
    LangflowClient,
    extract_error_text,
    extract_output_text,
    parse_thinking,
    prefer_full_answer,
)
from models import Chat, ChatMessage, FlowPublication, LLMRequestLog, ProcessingJob
from session import get_current_user
from streaming import iter_flow_events, sse_pack, user_error_text
from templating import templates

logger = logging.getLogger(__name__)
router = APIRouter()


# ---------- helpers ----------

async def _is_published(db: AsyncSession, flow_id: str) -> bool:
    result = await db.execute(
        select(FlowPublication).where(
            FlowPublication.flow_id == flow_id,
            FlowPublication.is_published.is_(True),
        )
    )
    return result.scalar_one_or_none() is not None


async def _flow_name(flow_id: str, db: AsyncSession) -> str:
    # 1. Сначала смотрим override
    res = await db.execute(
        select(FlowPublication).where(FlowPublication.flow_id == flow_id)
    )
    pub = res.scalar_one_or_none()
    if pub and pub.override_name:
        return pub.override_name

    # 2. Иначе — из Langflow
    client = LangflowClient()
    flows = await client.get_all_flows()
    flow = next((f for f in flows if f.get("id") == flow_id), None)
    return (flow.get("name") if flow else None) or flow_id


async def _get_user_chats(db: AsyncSession, flow_id: str, user_id: str):
    result = await db.execute(
        select(Chat)
        .where(
            Chat.flow_id == flow_id,
            Chat.user_id == user_id,
            Chat.deleted_at.is_(None),
        )
        .order_by(Chat.updated_at.desc())
    )
    return list(result.scalars().all())


async def _get_chat_or_404(
    db: AsyncSession, chat_id: str, flow_id: str, user_id: str
) -> Chat:
    result = await db.execute(
        select(Chat).where(
            Chat.id == chat_id,
            Chat.flow_id == flow_id,
            Chat.user_id == user_id,
            Chat.deleted_at.is_(None),
        )
    )
    chat = result.scalar_one_or_none()
    if not chat:
        raise HTTPException(status_code=404, detail="Чат не найден")
    return chat


async def _question_already_saved(db: AsyncSession, chat_id: str, text: str) -> bool:
    """Последнее сообщение чата — уже этот вопрос?

    Нужно для повтора после ошибки. Неудачная попытка сохраняет вопрос в
    историю (``answer=None``), поэтому повтор, добавивший его снова, оставил
    бы в чате два одинаковых вопроса подряд.
    """
    result = await db.execute(
        select(ChatMessage.role, ChatMessage.content)
        .where(ChatMessage.chat_id == chat_id)
        .order_by(ChatMessage.id.desc())
        .limit(1)
    )
    last = result.first()
    return bool(last) and last[0] == "user" and (last[1] or "").strip() == text


# ---------- routes ----------

@router.get("/chat/{flow_id}")
async def chat_root(
    flow_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """Открывает последний чат пользователя с агентом или создаёт новый."""
    if not await _is_published(db, flow_id):
        raise HTTPException(status_code=404, detail="Агент не найден или не опубликован")

    user = get_current_user(request)
    chats = await _get_user_chats(db, flow_id, user["username"])

    if chats:
        return RedirectResponse(f"/chat/{flow_id}/{chats[0].id}", status_code=302)

    chat = Chat(
        id=uuid.uuid4().hex,
        flow_id=flow_id,
        user_id=user["username"],
        title="Новый чат",
    )
    db.add(chat)
    await db.commit()
    return RedirectResponse(f"/chat/{flow_id}/{chat.id}", status_code=302)


@router.post("/chat/{flow_id}/new")
async def chat_new(
    flow_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    """Создать новый чат с агентом."""
    if not await _is_published(db, flow_id):
        raise HTTPException(status_code=404, detail="Агент не найден")

    user = get_current_user(request)
    chat = Chat(
        id=uuid.uuid4().hex,
        flow_id=flow_id,
        user_id=user["username"],
        title="Новый чат",
    )
    db.add(chat)
    await db.commit()
    return RedirectResponse(f"/chat/{flow_id}/{chat.id}", status_code=302)


@router.get("/chat/{flow_id}/{chat_id}", response_class=HTMLResponse)
async def chat_page(
    flow_id: str,
    chat_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    if not await _is_published(db, flow_id):
        raise HTTPException(status_code=404, detail="Агент не найден или не опубликован")

    user = get_current_user(request)
    chat = await _get_chat_or_404(db, chat_id, flow_id, user["username"])
    chats = await _get_user_chats(db, flow_id, user["username"])

    msgs_res = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.chat_id == chat.id)
        .order_by(ChatMessage.id.asc())
    )
    messages = list(msgs_res.scalars().all())

    pub_res = await db.execute(
    select(FlowPublication).where(FlowPublication.flow_id == flow_id)
    )
    pub = pub_res.scalar_one_or_none()
    supports_files = bool(pub and pub.supports_files)

    return templates.TemplateResponse(
        "chat.html",
        {
            "request": request,
            "flow_id": flow_id,
            "name": await _flow_name(flow_id, db),
            "user": user,
            "chat": chat,
            "chats": chats,
            "messages": messages,
            "supports_files": supports_files,
            "files_accept": uploads.ACCEPT_ATTR,
            "files_hint": uploads.HINT,
            "files_detailed_hint": uploads.DETAILED_HINT,
            "files_allowed": list(uploads.ALLOWED_EXTENSIONS),
            "show_thinking": bool(chat.show_thinking),
        },
    )


class MessagePayload(BaseModel):
    message: str
    # Повтор после ошибки. Отличается от обычной отправки только журналом
    # (action='retry') и тем, что вопрос не дублируется в истории чата:
    # неудачная попытка уже сохранила его.
    retry: bool = False


@router.post("/chat/{flow_id}/{chat_id}/send")
async def chat_send(
    flow_id: str,
    chat_id: str,
    payload: MessagePayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    if not await _is_published(db, flow_id):
        raise HTTPException(status_code=403, detail="Агент не опубликован")

    user = get_current_user(request)
    chat = await _get_chat_or_404(db, chat_id, flow_id, user["username"])

    text_in = payload.message.strip()
    if not text_in:
        raise HTTPException(status_code=400, detail="Пустое сообщение")

    # Авто-название чата по первому сообщению
    if chat.title == "Новый чат":
        first_line = text_in.split("\n")[0].strip()
        chat.title = (first_line[:60] or "Новый чат")

    # Сохраняем сообщение пользователя. При повторе после ошибки оно уже
    # лежит в истории — второй раз не добавляем.
    retry = payload.retry and await _question_already_saved(db, chat.id, text_in)
    if not retry:
        db.add(ChatMessage(chat_id=chat.id, role="user", content=text_in))
    chat.updated_at = datetime.utcnow()

    # Вызываем Langflow. session_id = chat.id → переписка хранится в Langflow
    # под этим id (нужно для очистки и аудита), но в промпт она не попадает:
    # history_messages=0 делает каждый вопрос независимым (Q&A без истории).
    client = LangflowClient()
    data = await client.run_flow(
        flow_id,
        text_in,
        session_id=chat.id,
        history_messages=config.CHAT_HISTORY_MESSAGES,
    )

    if not data or isinstance(data, dict) and "error" in data:
        logger.warning("Langflow failed for chat %s/%s: %s", flow_id, chat_id, data)
        detail = extract_error_text(data) or str(data or "")
        db.add(
            LLMRequestLog(
                user_id=user["username"],
                flow_id=flow_id,
                chat_id=chat.id,
                chat_title=chat.title,
                question=text_in,
                answer="",
                action="retry" if payload.retry else "send",
                error=detail,
            )
        )
        await db.commit()
        return {
            "status": "error",
            "error": user_error_text(detail),
            "retryable": True,
            "title": chat.title,
        }

    raw_text = extract_output_text(data)
    if not raw_text or str(raw_text).lower().startswith("ошибка langflow:"):
        logger.warning("Langflow returned no usable text for chat %s/%s", flow_id, chat_id)
        db.add(
            LLMRequestLog(
                user_id=user["username"],
                flow_id=flow_id,
                chat_id=chat.id,
                chat_title=chat.title,
                question=text_in,
                answer="",
                action="retry" if payload.retry else "send",
                error=str(raw_text or data or ""),
            )
        )
        await db.commit()
        return {
            "status": "error",
            "error": user_error_text(str(raw_text or "")),
            "retryable": True,
            "title": chat.title,
        }

    answer, thinking = parse_thinking(raw_text)

    # Сохраняем ответ
    db.add(
        ChatMessage(
            chat_id=chat.id,
            role="assistant",
            content=answer or "",
            thinking=thinking or None,
        )
    )
    chat.updated_at = datetime.utcnow()

    # персистентный журнал — не удаляется вместе с чатом
    db.add(
        LLMRequestLog(
            user_id=user["username"],
            flow_id=flow_id,
            chat_id=chat.id,
            chat_title=chat.title,
            question=text_in,
            answer=answer or "",
            thinking=thinking or None,
        )
    )

    await db.commit()

    return {"status": "ok", "text": answer, "thinking": thinking, "title": chat.title}


async def _save_stream_result(
    chat_id: str,
    flow_id: str,
    username: str,
    title: str,
    question: str,
    answer: str | None,
    thinking: str,
    *,
    action: str = "send",
    original_question: str | None = None,
    replaced_answer: str | None = None,
    error: str | None = None,
    question_already_saved: bool = False,
) -> None:
    """Сохраняет вопрос и ответ после завершения потока.

    Открываем собственную сессию: к моменту работы генератора сессия из
    зависимости ``get_db`` уже может быть закрыта.

    ``answer is None`` — поток не дал ответа: сохраняем только вопрос,
    чтобы он не потерялся из истории.

    ``question_already_saved`` — режим перегенерации: вопрос уже лежит в
    чате (его отредактировали), поэтому второй раз его не добавляем.

    ``action`` попадает в журнал ``llm_request_log``: обычная отправка,
    перегенерация после правки или повтор после ошибки. Журнал append-only,
    поэтому каждая попытка генерации остаётся в нём навсегда — это и есть
    требование корпоративной безопасности «писать любые попытки».

    ``error`` — полное описание сбоя для администратора (traceback Langflow
    или текст исключения). В чат оно не попадает: пользователь видит
    короткое сообщение, а разбирается по журналу администратор.
    """
    async with AsyncSessionLocal() as session:
        chat = await session.get(Chat, chat_id)
        if chat is None:
            logger.warning("Чат %s исчез до сохранения ответа", chat_id)
            return

        chat.title = title
        chat.updated_at = datetime.utcnow()

        if not question_already_saved:
            session.add(ChatMessage(chat_id=chat_id, role="user", content=question))

        if answer is not None:
            session.add(
                ChatMessage(
                    chat_id=chat_id,
                    role="assistant",
                    content=answer,
                    thinking=thinking or None,
                )
            )
        # Журнал пишем и при неудаче: сама попытка генерации — уже событие,
        # которое должно быть зафиксировано (answer останется пустым).
        session.add(
            LLMRequestLog(
                user_id=username,
                flow_id=flow_id,
                chat_id=chat_id,
                chat_title=title,
                question=question,
                answer=answer or "",
                thinking=thinking or None,
                action=action,
                original_question=original_question,
                replaced_answer=replaced_answer,
                error=error,
            )
        )

        await session.commit()


def _stream_response(
    *,
    flow_id: str,
    chat_id: str,
    text_in: str,
    username: str,
    title: str,
    action: str = "send",
    original_question: str | None = None,
    replaced_answer: str | None = None,
    question_already_saved: bool = False,
):
    """SSE-ответ с генерацией — общий путь для отправки и перегенерации.

    Отправка и перегенерация отличаются только тем, что делать с вопросом:
    при перегенерации он уже отредактирован и лежит в чате. Всё остальное
    (стрим токенов, выбор «мышления», дозапись журнала) совпадает, поэтому
    логика живёт здесь, а не дублируется в двух эндпоинтах.
    """

    async def event_stream():
        client = LangflowClient()
        thinking_parts: list[str] = []
        answer_parts: list[str] = []
        final_text = ""
        failed = ""
        failed_detail = ""

        try:
            async for kind, chunk in iter_flow_events(
                client,
                flow_id,
                text_in,
                chat_id,
                config.CHAT_HISTORY_MESSAGES,
            ):
                if kind == "thinking":
                    thinking_parts.append(chunk)
                elif kind == "answer":
                    answer_parts.append(chunk)
                elif kind == "reset":
                    # Маркер не пришёл: это был не «мышление», а ответ
                    thinking_parts.clear()
                    answer_parts = [chunk]
                elif kind == "final":
                    final_text = chunk
                    continue
                elif kind == "error":
                    failed = chunk
                    continue
                elif kind == "error_detail":
                    # Полное описание сбоя — только в журнал администратору.
                    failed_detail = chunk
                    continue

                yield sse_pack(kind, {"text": chunk})
        except Exception as exc:  # noqa: BLE001
            logger.exception("Ошибка стрима чата %s/%s: %s", flow_id, chat_id, exc)
            failed_detail = failed_detail or traceback.format_exc()
            failed = failed or f"{type(exc).__name__}: {exc}"

        answer = "".join(answer_parts).strip()
        thinking = "".join(thinking_parts).strip()

        # Событие output — то же, что вернул бы обычный /run. Берём его как
        # источник истины: поток токенов может оборваться на вызове инструмента
        # и не содержать финального ответа.
        if final_text:
            final_answer, final_thinking = parse_thinking(final_text)
            # Langflow отдаёт результат сериализованным с лимитом 6000
            # символов: длинный ответ приходит обрубком. Поток токенов
            # полный, поэтому берём то, что длиннее.
            answer = prefer_full_answer(answer, final_answer)
            if final_thinking and not thinking:
                thinking = final_thinking.strip()

        save_kwargs = dict(
            action=action,
            original_question=original_question,
            replaced_answer=replaced_answer,
            question_already_saved=question_already_saved,
        )

        if not answer:
            logger.warning(
                "Стрим чата %s/%s не дал ответа: %s", flow_id, chat_id, failed
            )
            try:
                await _save_stream_result(
                    chat_id,
                    flow_id,
                    username,
                    title,
                    text_in,
                    None,
                    "",
                    error=failed_detail or failed or None,
                    **save_kwargs,
                )
            except Exception:  # noqa: BLE001
                logger.exception("Не удалось сохранить вопрос чата %s", chat_id)
            # Пользователю — короткая причина, без traceback и внутренних
            # имён: подробности лежат в журнале администратора.
            yield sse_pack(
                "error",
                {
                    "error": user_error_text(failed_detail or failed),
                    "retryable": True,
                },
            )
            return

        try:
            await _save_stream_result(
                chat_id, flow_id, username, title, text_in, answer, thinking, **save_kwargs
            )
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось сохранить ответ чата %s", chat_id)

        yield sse_pack(
            "done", {"text": answer, "thinking": thinking, "title": title}
        )

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post("/chat/{flow_id}/{chat_id}/send-stream")
async def chat_send_stream(
    flow_id: str,
    chat_id: str,
    payload: MessagePayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Потоковый ответ: отдаёт токены по мере генерации (SSE)."""
    if not await _is_published(db, flow_id):
        raise HTTPException(status_code=403, detail="Агент не опубликован")

    user = get_current_user(request)
    chat = await _get_chat_or_404(db, chat_id, flow_id, user["username"])

    text_in = payload.message.strip()
    if not text_in:
        raise HTTPException(status_code=400, detail="Пустое сообщение")

    title = chat.title
    if title == "Новый чат":
        title = text_in.split("\n")[0].strip()[:60] or "Новый чат"

    # Повтор после ошибки: вопрос уже сохранён неудачной попыткой, поэтому
    # в истории чата он не дублируется, а в журнале помечается action='retry'.
    retry = payload.retry and await _question_already_saved(db, chat_id, text_in)

    return _stream_response(
        flow_id=flow_id,
        chat_id=chat_id,
        text_in=text_in,
        username=user["username"],
        title=title,
        action="retry" if payload.retry else "send",
        question_already_saved=retry,
    )


class RegeneratePayload(BaseModel):
    """Правка вопроса и повторная генерация."""

    message_id: int          # ChatMessage.id того вопроса, который правим
    message: str             # новая формулировка


@router.post("/chat/{flow_id}/{chat_id}/regenerate-stream")
async def chat_regenerate_stream(
    flow_id: str,
    chat_id: str,
    payload: RegeneratePayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Меняет формулировку вопроса и генерирует ответ заново (SSE).

    Правка вопроса — это новый запрос к модели, поэтому для корпоративной
    безопасности она обязана попасть в журнал. Пишем в ``llm_request_log``
    отдельную строку с ``action='regenerate'``, исходной формулировкой и
    заменённым ответом: журнал append-only, так что все попытки видны
    администратору, даже если сам чат потом удалят.

    В самом чате ответ заменяется, а не дублируется: иначе после двух-трёх
    правок переписка превращается в свалку.
    """
    if not await _is_published(db, flow_id):
        raise HTTPException(status_code=403, detail="Агент не опубликован")

    user = get_current_user(request)
    chat = await _get_chat_or_404(db, chat_id, flow_id, user["username"])

    text_in = payload.message.strip()
    if not text_in:
        raise HTTPException(status_code=400, detail="Пустое сообщение")

    message = await db.get(ChatMessage, payload.message_id)
    if message is None or message.chat_id != chat_id:
        raise HTTPException(status_code=404, detail="Сообщение не найдено")
    if message.role != "user":
        raise HTTPException(
            status_code=400, detail="Править можно только свой вопрос"
        )

    # Что было до правки — в журнал, чтобы разбор инцидента был возможен.
    original_question = message.content or ""

    # Ответ (и всё, что после) удаляем из чата: он относился к старой
    # формулировке. В журнале он остаётся как replaced_answer.
    after = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.chat_id == chat_id, ChatMessage.id > message.id)
        .order_by(ChatMessage.id.asc())
    )
    replaced = after.scalars().all()
    replaced_answer = next(
        (m.content for m in replaced if m.role == "assistant"), None
    )

    await db.execute(
        delete(ChatMessage).where(
            ChatMessage.chat_id == chat_id, ChatMessage.id > message.id
        )
    )
    message.content = text_in
    chat.updated_at = datetime.utcnow()

    title = chat.title
    if title == "Новый чат":
        title = text_in.split("\n")[0].strip()[:60] or "Новый чат"
        chat.title = title

    await db.commit()

    logger.info(
        "Перегенерация чата %s/%s пользователем %s (сообщение %s)",
        flow_id,
        chat_id,
        user["username"],
        message.id,
    )

    return _stream_response(
        flow_id=flow_id,
        chat_id=chat_id,
        text_in=text_in,
        username=user["username"],
        title=title,
        action="regenerate",
        original_question=original_question,
        replaced_answer=replaced_answer,
        question_already_saved=True,
    )


class ThinkingPayload(BaseModel):
    enabled: bool


@router.post("/chat/{flow_id}/{chat_id}/thinking")
async def chat_thinking(
    flow_id: str,
    chat_id: str,
    payload: ThinkingPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Сохраняет, показывать ли мышление модели в этом чате."""
    user = get_current_user(request)
    chat = await _get_chat_or_404(db, chat_id, flow_id, user["username"])

    chat.show_thinking = bool(payload.enabled)
    await db.commit()
    return {"status": "ok", "show_thinking": chat.show_thinking}


class RenamePayload(BaseModel):
    title: str


class DeleteSelectedPayload(BaseModel):
    chat_ids: list[str] = []


@router.post("/chat/{flow_id}/{chat_id}/rename")
async def chat_rename(
    flow_id: str,
    chat_id: str,
    payload: RenamePayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = get_current_user(request)
    chat = await _get_chat_or_404(db, chat_id, flow_id, user["username"])

    title = payload.title.strip()
    if not title:
        raise HTTPException(status_code=400, detail="Пустое название")

    chat.title = title[:120]
    chat.updated_at = datetime.utcnow()
    await db.commit()
    return {"status": "ok", "title": chat.title}


@router.post("/chat/{flow_id}/delete-selected")
async def chat_delete_selected(
    flow_id: str,
    payload: DeleteSelectedPayload,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Мягко удаляет несколько чатов одного пользователя.

    Отдельный эндпоинт, а не N вызовов одиночного: иначе пачка из двадцати
    чатов — это двадцать запросов, двадцать коммитов и двадцать попыток
    вычистить память в Langflow, каждая со своим таймаутом.

    Чужие и уже удалённые id молча пропускаются: список приходит из UI, где
    показываются только свои чаты, а гонка (чат удалили в другой вкладке)
    не должна превращаться в 404 на всю пачку.
    """
    user = get_current_user(request)
    wanted = [cid for cid in dict.fromkeys(payload.chat_ids or []) if cid]
    if not wanted:
        raise HTTPException(status_code=400, detail="Не выбрано ни одного чата")

    result = await db.execute(
        select(Chat).where(
            Chat.id.in_(wanted),
            Chat.flow_id == flow_id,
            Chat.user_id == user["username"],
            Chat.deleted_at.is_(None),
        )
    )
    chats = list(result.scalars().all())
    if not chats:
        return {"deleted": 0, "skipped": len(wanted), "purged": 0}

    now = datetime.utcnow()
    ids = [chat.id for chat in chats]
    for chat in chats:
        chat.deleted_at = now
        chat.deleted_by = user["username"]

    # Задачи в полёте иначе допишут ответ и создадут сессию заново.
    await db.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.chat_id.in_(ids),
            ProcessingJob.status.in_(["queued", "running"]),
        )
        .values(history_saved=True)
    )
    await db.commit()

    purged = 0
    for chat in chats:
        try:
            if await chat_purge.purge_deleted_chat(db, chat):
                purged += 1
            await db.commit()
        except Exception:  # noqa: BLE001
            await db.rollback()
            logger.exception("Не удалось вычистить память чата %s", chat.id)

    logger.info(
        "Пользователь %s удалил %s чат(ов) во флоу %s (память вычищена у %s)",
        user["username"], len(chats), flow_id, purged,
    )
    return {
        "deleted": len(chats),
        "skipped": len(wanted) - len(chats),
        "purged": purged,
    }


@router.post("/chat/{flow_id}/{chat_id}/delete")
async def chat_delete(
    flow_id: str,
    chat_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    user = get_current_user(request)
    chat = await _get_chat_or_404(db, chat_id, flow_id, user["username"])

    # Мягкое удаление: из UI и API чат исчезает, но переписка остаётся
    # в БД для аудита. Память разговора в Langflow вычищаем следом —
    # если он недоступен, доберёт поллер.
    chat.deleted_at = datetime.utcnow()
    chat.deleted_by = user["username"]

    # Задачи в полёте иначе допишут ответ и создадут сессию заново
    await db.execute(
        update(ProcessingJob)
        .where(
            ProcessingJob.chat_id == chat.id,
            ProcessingJob.status.in_(["queued", "running"]),
        )
        .values(history_saved=True)
    )
    await db.commit()

    try:
        purged = await chat_purge.purge_deleted_chat(db, chat)
        await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Не удалось вычистить память чата %s", chat.id)
        purged = False

    logger.info(
        "Пользователь %s удалил чат %s (память в Langflow: %s)",
        user["username"],
        chat.id,
        "вычищена" if purged else "в очереди",
    )
    return {"status": "ok", "langflow_purged": purged}