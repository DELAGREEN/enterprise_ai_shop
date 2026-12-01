"""Правка вопроса и перегенерация: журнал попыток и защита от чужих правок.

Корпоративная безопасность требует, чтобы в журнале оставалась **каждая**
попытка генерации, а не только последняя формулировка. Поэтому:

* обычная отправка пишет строку с ``action='send'``;
* перегенерация — отдельную строку с ``action='regenerate'``, исходной
  формулировкой (``original_question``) и заменённым ответом
  (``replaced_answer``);
* журнал append-only: правка в чате не перезаписывает прежнюю запись.

Плюс проверяем, что править можно только свой вопрос в своём чате —
иначе через id сообщения можно было бы переписать чужую переписку.
"""

from __future__ import annotations

import asyncio
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from models import ChatMessage, LLMRequestLog
from routers import chat as chat_router


class FakeSession:
    """Сессия, которой достаточно для _save_stream_result."""

    def __init__(self, chat):
        self.chat = chat
        self.added: list = []
        self.committed = 0

    async def get(self, model, key):
        return self.chat

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        self.committed += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeChat:
    def __init__(self):
        self.id = "chat-1"
        self.title = "Тест"
        self.updated_at = None


def run_save(session, **kwargs):
    """Вызывает _save_stream_result с подменённой фабрикой сессий."""

    def factory():
        return session

    with patch.object(chat_router, "AsyncSessionLocal", factory):
        asyncio.run(
            chat_router._save_stream_result(
                chat_id="chat-1",
                flow_id="flow-1",
                username="ivanov",
                title="Тест",
                question=kwargs.pop("question", "вопрос"),
                answer=kwargs.pop("answer", "ответ"),
                thinking=kwargs.pop("thinking", ""),
                **kwargs,
            )
        )


class SaveStreamResultTests(unittest.TestCase):
    def test_normal_send_writes_user_message_and_log(self):
        session = FakeSession(FakeChat())

        run_save(session)

        roles = [type(o).__name__ for o in session.added]
        self.assertEqual(roles.count("ChatMessage"), 2)      # вопрос + ответ
        log = next(o for o in session.added if isinstance(o, LLMRequestLog))
        self.assertEqual(log.action, "send")
        self.assertIsNone(log.original_question)
        self.assertEqual(session.committed, 1)

    def test_regenerate_does_not_duplicate_the_question(self):
        session = FakeSession(FakeChat())

        run_save(
            session,
            question="новая формулировка",
            action="regenerate",
            original_question="старая формулировка",
            replaced_answer="прежний ответ модели",
            question_already_saved=True,
        )

        messages = [o for o in session.added if isinstance(o, ChatMessage)]
        self.assertEqual(len(messages), 1)                   # только ответ
        self.assertEqual(messages[0].role, "assistant")

        log = next(o for o in session.added if isinstance(o, LLMRequestLog))
        self.assertEqual(log.action, "regenerate")
        self.assertEqual(log.original_question, "старая формулировка")
        self.assertEqual(log.replaced_answer, "прежний ответ модели")
        self.assertEqual(log.question, "новая формулировка")

    def test_failed_generation_is_logged_too(self):
        # Поток упал: ответа нет, но попытка генерации — уже событие аудита.
        session = FakeSession(FakeChat())

        run_save(session, answer=None, action="regenerate",
                 question_already_saved=True)

        log = next(o for o in session.added if isinstance(o, LLMRequestLog))
        self.assertEqual(log.action, "regenerate")
        self.assertEqual(log.answer, "")
        messages = [o for o in session.added if isinstance(o, ChatMessage)]
        self.assertEqual(messages, [])                       # ни вопроса, ни ответа



class FakeDb:
    def __init__(self, message=None, after=()):
        self.message = message
        self.after = list(after)
        self.deleted = 0
        self.committed = 0
        self.chat = FakeChat()

    async def get(self, model, key):
        return self.message

    async def execute(self, stmt):
        # Первый вызов — выборка «что было после», второй — delete.
        if getattr(stmt, "is_delete", False):
            self.deleted += 1
            return None

        class Result:
            def __init__(self, rows):
                self._rows = rows

            def scalars(self):
                return self

            def all(self):
                return self._rows

        return Result(self.after)

    async def commit(self):
        self.committed += 1


class RegenerateEndpointTests(unittest.TestCase):
    def _payload(self, message_id=5, message="новый вопрос"):
        return chat_router.RegeneratePayload(message_id=message_id, message=message)

    def _call(self, db, payload, published=True):
        async def fake_published(_db, _flow):
            return published

        async def fake_chat(_db, _chat_id, _flow_id, _username):
            return db.chat

        def fake_current_user(_request):
            return {"username": "ivanov"}

        captured = {}

        def fake_stream_response(**kwargs):
            captured.update(kwargs)
            return "stream"

        with patch.object(chat_router, "_is_published", fake_published), \
                patch.object(chat_router, "_get_chat_or_404", fake_chat), \
                patch.object(chat_router, "get_current_user", fake_current_user), \
                patch.object(chat_router, "_stream_response", fake_stream_response):
            result = asyncio.run(
                chat_router.chat_regenerate_stream(
                    "flow-1", "chat-1", payload, object(), db
                )
            )
        return result, captured

    def test_regenerate_marks_the_action_and_keeps_old_question(self):
        message = ChatMessage(id=5, chat_id="chat-1", role="user",
                              content="старый вопрос")
        old_answer = ChatMessage(id=6, chat_id="chat-1", role="assistant",
                                 content="старый ответ")
        db = FakeDb(message=message, after=[old_answer])

        result, captured = self._call(db, self._payload())

        self.assertEqual(result, "stream")
        self.assertEqual(captured["action"], "regenerate")
        self.assertEqual(captured["original_question"], "старый вопрос")
        self.assertEqual(captured["replaced_answer"], "старый ответ")
        self.assertTrue(captured["question_already_saved"])
        self.assertEqual(message.content, "новый вопрос")
        self.assertEqual(db.deleted, 1)          # старый ответ убран из чата

    def test_cannot_edit_foreign_message(self):
        # Сообщение из другого чата: id пришёл, но chat_id не совпал.
        message = ChatMessage(id=5, chat_id="other-chat", role="user",
                              content="чужое")
        db = FakeDb(message=message)

        with self.assertRaises(HTTPException) as ctx:
            self._call(db, self._payload())

        self.assertEqual(ctx.exception.status_code, 404)

    def test_cannot_edit_assistant_answer(self):
        message = ChatMessage(id=5, chat_id="chat-1", role="assistant",
                              content="ответ модели")
        db = FakeDb(message=message)

        with self.assertRaises(HTTPException) as ctx:
            self._call(db, self._payload())

        self.assertEqual(ctx.exception.status_code, 400)

    def test_empty_message_is_rejected(self):
        message = ChatMessage(id=5, chat_id="chat-1", role="user", content="x")
        db = FakeDb(message=message)

        with self.assertRaises(HTTPException) as ctx:
            self._call(db, self._payload(message="   "))

        self.assertEqual(ctx.exception.status_code, 400)

    def test_unpublished_flow_is_forbidden(self):
        db = FakeDb(message=ChatMessage(id=5, chat_id="chat-1", role="user",
                                        content="x"))

        with self.assertRaises(HTTPException) as ctx:
            self._call(db, self._payload(), published=False)

        self.assertEqual(ctx.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
    def test_missing_chat_does_not_crash(self):
        session = FakeSession(None)

        run_save(session)

        self.assertEqual(session.added, [])