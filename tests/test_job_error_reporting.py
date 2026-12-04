"""Сбой обработки файла: журнал для администратора, короткий текст пользователю.

Реальный дефект: после смены модели эмбеддингов загрузка файла падала с
``Token id 53429 is out of vocabulary``. Пользователь видел технический
текст в чате, а в «Истории чатов» не было ничего: ``save_job_history``
писал ``LLMRequestLog`` без поля ``error``. Разобрать инцидент было не по
чему — только «ответа нет».

Тесты держат: полный текст ошибки уходит в журнал, в чат — короткое
объяснение, ``/api/jobs/{id}`` отдаёт оба варианта, внешний API логирует
сбой и отвечает 502.
"""

import asyncio
import unittest
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from database import get_db
from models import Chat, ChatMessage, LLMRequestLog
from routers.jobs import (
    _ERROR_HINTS,
    _friendly_error,
    job_user_error,
    router as jobs_router,
    save_job_history,
)
from session import get_current_user

ROOT = Path(__file__).resolve().parent.parent
CHAT_TEMPLATE = ROOT / "templates" / "chat.html"

# Так выглядит ошибка, на которой всё сломалось.
VOCAB_ERROR = "Token id 53429 is out of vocabulary"

USER_ERROR_FILE = (
    "Не удалось обработать файл. Попробуйте ещё раз или обратитесь "
    "к администратору."
)
USER_ERROR_SERVICE = "Сервис обработки файлов недоступен. Попробуйте позже."


class FakeJob:
    def __init__(self, status="failed", error=None):
        self.id = "job-1"
        self.flow_id = "flow-1"
        self.user_id = "testuser"
        self.chat_id = "chat-1"
        self.status = status
        self.result = None
        self.error = error
        self.input_text = "Проанализируй файлы"
        self.input_files = None
        self.history_saved = False
        self.langflow_job_id = None
        self.progress_stage = "embedding"
        self.progress_done = 0
        self.progress_total = 6589
        self.progress_message = None
        self.progress_eta_seconds = None
        self.progress_updated_at = datetime(2026, 12, 4, 11, 59, 40)
        self.created_at = datetime(2026, 12, 4, 11, 59, 40)
        self.finished_at = datetime(2026, 12, 4, 12, 9, 49)


class FakeClaimResult:
    def __init__(self, rowcount):
        self.rowcount = rowcount

    def scalar_one_or_none(self):
        # Один и тот же ответ годится и для проверки публикации агента
        # (важно лишь «не None»), и для поиска чата в API.
        return Chat(id="chat-1", flow_id="flow-1", user_id="testuser",
                    title="API-чат")

    def all(self):
        return []


class FakeDb:
    def __init__(self, job=None):
        self.job = job
        self.added = []

    async def get(self, model, key):
        if model is Chat:
            return Chat(id="chat-1", flow_id="flow-1", user_id="u", title="Тест")
        return self.job

    async def execute(self, stmt):
        return FakeClaimResult(1)

    def add(self, obj):
        self.added.append(obj)

    async def commit(self):
        return None

    async def refresh(self, obj):
        # В API-пути после commit вызывается refresh, чтобы вернуть id.
        if getattr(obj, "id", None) is None:
            obj.id = 1
        if getattr(obj, "created_at", None) is None:
            obj.created_at = datetime(2026, 12, 4, 12, 0, 0)


class JobUserErrorTests(unittest.TestCase):
    """Что именно увидит пользователь."""

    def test_technical_error_becomes_short_text(self):
        text = job_user_error(FakeJob(error=VOCAB_ERROR))
        self.assertEqual(text, USER_ERROR_FILE)
        self.assertNotIn("Token id", text)

    def test_unavailable_service_is_named(self):
        for detail in (
            "Таймаут при обращении к внешнему сервису",
            "Не удалось подключиться к Langflow — сервис недоступен.",
            "httpx.ConnectError: connection refused",
        ):
            self.assertEqual(
                job_user_error(FakeJob(error=detail)), USER_ERROR_SERVICE
            )

    def test_message_is_short(self):
        for detail in (VOCAB_ERROR, "", "Таймаут"):
            self.assertLess(len(job_user_error(FakeJob(error=detail))), 120)


class JobErrorHintTests(unittest.TestCase):
    """Подсказка администратору по конкретному сбою."""

    def test_vocabulary_error_is_explained(self):
        text = _friendly_error(VOCAB_ERROR)
        self.assertIn("словар", text.lower())
        self.assertIn("tiktoken", text)
        # Совет должен быть выполнимым, а не «что-то пошло не так».
        self.assertIn("Qdrant", text)

    def test_hint_keeps_original_text(self):
        self.assertIn(VOCAB_ERROR, _friendly_error(VOCAB_ERROR))

    def test_unknown_error_is_passed_through(self):
        self.assertEqual(_friendly_error("совсем неведомая ошибка"),
                         "совсем неведомая ошибка")

    def test_every_hint_is_a_pair(self):
        for needle, hint in _ERROR_HINTS:
            self.assertTrue(needle)
            self.assertGreater(len(hint), 20)


class JobStatusResponseTests(unittest.TestCase):
    """/api/jobs/{id} отдаёт и полный текст, и короткий."""

    def _client(self, job):
        app = FastAPI()
        app.include_router(jobs_router)

        async def override_db():
            yield FakeDb(job)

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[get_current_user] = lambda: {
            "username": "testuser", "is_admin": False,
        }
        return TestClient(app)

    def test_failed_job_has_user_error(self):
        job = FakeJob(error=VOCAB_ERROR)
        data = self._client(job).get("/api/jobs/job-1").json()

        self.assertEqual(data["status"], "failed")
        self.assertEqual(data["error"], VOCAB_ERROR)
        self.assertIn("Не удалось обработать файл", data["user_error"])
        self.assertNotIn("Token id", data["user_error"])

    def test_successful_job_has_no_user_error(self):
        job = FakeJob(status="completed", error=None)
        job.result = "Готово"
        data = self._client(job).get("/api/jobs/job-1").json()

        self.assertIsNone(data["error"])
        self.assertIsNone(data["user_error"])


class SaveJobHistoryLogTests(unittest.TestCase):
    """Журнал: полный текст ошибки, а не пустое поле."""

    def test_error_reaches_the_log(self):
        db = FakeDb()
        job = FakeJob(
            error=f"{VOCAB_ERROR}\n\nОбработка прервана на стадии «embedding»"
        )

        asyncio.run(save_job_history(db, job))

        message, log = db.added
        self.assertIsInstance(log, LLMRequestLog)
        self.assertIn(VOCAB_ERROR, log.error)
        self.assertIsNone(log.answer)
        self.assertIsInstance(message, ChatMessage)
        self.assertNotIn("Token id", message.content)

    def test_log_without_error_text_still_records_status(self):
        db = FakeDb()
        job = FakeJob(error=None)

        asyncio.run(save_job_history(db, job))

        _, log = db.added
        self.assertEqual(log.error, "Статус задачи: failed")


class ApiChatErrorTests(unittest.TestCase):
    """Внешний API: сбой логируется, клиент получает короткую причину."""

    def _client(self, run_result):
        from unittest.mock import patch

        from routers import api as api_router

        app = FastAPI()
        app.include_router(api_router.router)

        db = FakeDb()

        async def override_db():
            yield db

        app.dependency_overrides[get_db] = override_db
        app.dependency_overrides[api_router.current_api_user] = lambda: {
            "username": "testuser", "auth_method": "api_key", "is_admin": True,
        }

        async def fake_run(self, *args, **kwargs):
            return run_result

        patcher = patch.object(
            api_router.LangflowClient, "run_flow", fake_run
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.db = db
        return TestClient(app)

    def test_error_is_logged_and_reported_as_502(self):
        client = self._client({"error": VOCAB_ERROR})
        response = client.post(
            "/api/v1/chat/flow-1/send", json={"message": "вопрос"}
        )

        self.assertEqual(response.status_code, 502)
        # Наружу — человеческий текст, без внутренностей.
        detail = response.json()["detail"]
        self.assertIn("Не удалось получить ответ от агента", detail)
        self.assertNotIn("Token id", detail)

        logs = [o for o in self.db.added if isinstance(o, LLMRequestLog)]
        self.assertEqual(len(logs), 1, "сбой не попал в журнал")
        self.assertIn(VOCAB_ERROR, logs[0].error)

    def test_successful_answer_is_not_marked_as_error(self):
        client = self._client({
            "outputs": [{"outputs": [{"results": {"message": {"text": "Ответ"}}}]}]
        })
        response = client.post(
            "/api/v1/chat/flow-1/send", json={"message": "вопрос"}
        )

        self.assertEqual(response.status_code, 200)
        logs = [o for o in self.db.added if isinstance(o, LLMRequestLog)]
        self.assertIsNone(logs[0].error)


class ChatTemplateErrorTests(unittest.TestCase):
    """Интерфейс не показывает пользователю технический текст задачи."""

    def setUp(self):
        self.html = CHAT_TEMPLATE.read_text(encoding="utf-8")

    def test_watch_job_prefers_user_error(self):
        body = self.html.split("function watchJob", 1)[1].split("}, 3000);", 1)[0]
        self.assertIn("job.user_error", body)
        self.assertNotIn("'Ошибка обработки: ' + job.error", body)

    def test_upload_failure_is_not_concatenated(self):
        # Было: 'Ошибка загрузки файлов: ' + err.message — сырой текст
        # исключения прямо в пузырь.
        self.assertNotIn("'Ошибка загрузки файлов: ' + err.message", self.html)
