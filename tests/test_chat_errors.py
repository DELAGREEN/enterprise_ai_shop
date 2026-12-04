"""Сбой генерации: пользователю — короткое сообщение, администратору — traceback.

Реальный дефект (vllm-generate выключен): Langflow присылает ошибку целым
объектом сообщения, сериализованным в строку, и ``str()`` этого объекта
уходил прямо в пузырь чата — около 11 КБ питоновского repr с путями,
именами внутренних хостов и исходниками. Одновременно кнопка «Повторить»
не работала: она вызывала ``form.requestSubmit()``, а обработчик формы
читает поле ввода — оно к этому моменту пустое, поэтому ничего не
отправлялось и запроса к Langflow не было.

Тесты держат три вещи:

* разбор ошибки Langflow на короткий текст и подробности;
* пользователь видит короткую причину, а traceback сохраняется в журнал
  ``llm_request_log.error`` и показывается в админке;
* «Повторить» действительно повторяет запрос — тот же адрес, пометка
  ``retry`` (журнал: ``action='retry'``) и без дублирования вопроса.
"""

import asyncio
import html as html_mod
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from langflow_client import extract_stream_error
from streaming import (
    USER_ERROR_DEFAULT,
    USER_ERROR_UNAVAILABLE,
    user_error_text,
)
from templating import templates

ROOT = Path(__file__).resolve().parent.parent
CHAT = ROOT / "templates" / "chat.html"
EMBED = ROOT / "templates" / "embed_chat.html"
ADMIN = ROOT / "templates" / "admin_history.html"

# Так выглядит ошибка «vllm-generate недоступен» в потоке Langflow.
SHORT_MESSAGE = (
    "SSRF Protection: DNS resolution failed for vllm-generate: "
    "[Errno -2] Name or service not known"
)
TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/app/.venv/lib64/python3.14/site-packages/lfx/utils/ssrf_protection.py",'
    " line 240, in resolve_hostname\n"
    "    addr_info = socket.getaddrinfo(hostname, None)\n"
    "socket.gaierror: [Errno -2] Name or service not known\n"
    "\n"
    "lfx.utils.ssrf_protection.SSRFProtectionError: DNS resolution failed for"
    " vllm-generate: [Errno -2] Name or service not known\n"
)


def langflow_error_payload() -> str:
    """Ошибка в том виде, в каком Langflow кладёт её в ``data.error``."""
    return repr({
        "text_key": "text",
        "data": {
            "text": SHORT_MESSAGE + "\n",
            "error": False,
            "category": "error",
            "content_blocks": [{
                "title": "Error",
                "contents": [{
                    "type": "error",
                    "component": "Agent",
                    "reason": "**ValueError**\n - **Details: " + SHORT_MESSAGE + "**\n",
                    "traceback": TRACEBACK,
                }],
            }],
        },
        "properties": {"icon": "error", "state": "complete"},
        "category": "error",
    })


def render_chat() -> str:
    ctx = {
        "flow_id": "flow-1",
        "chat": SimpleNamespace(id="chat-1"),
        "files_allowed": [".pdf"],
        "files_detailed_hint": "",
        "files_accept": ".pdf",
        "files_hint": "",
        "chats": [SimpleNamespace(id="chat-1", title="Первый", created_at=None)],
        "name": "Агент",
        "user": {"username": "admin"},
        "messages": [],
        "supports_files": False,
        "show_thinking": False,
    }
    return templates.TemplateResponse("chat.html", ctx).body.decode()


def render_admin(error=None, action="send") -> str:
    row = SimpleNamespace(
        id=7, user_id="ivanov", flow_id="9aa2b58e-b49b", chat_title="Двутавр",
        action=action, created_at=None, original_question=None,
        question="Укажите момент инерции",
        thinking=None,
        answer="",
        replaced_answer=None,
        error=error,
    )
    ctx = {
        "user": {"username": "admin"},
        "active_menu": "history",
        "rows": [row],
        "users": ["ivanov"],
        "flow_ids": ["flow-1"],
        "filters": {"user": "", "from": "", "to": "", "flow": "", "sort": "desc"},
        "page": 1, "per_page": 50, "pages": 1, "total": 1, "cfg_tz": 3,
        "stats": {"min_dt": None, "max_dt": None, "total_all": 1},
        "sizes": {"log": 1, "messages": 1, "chats": 1, "publications": 1, "total": 4},
    }
    return templates.TemplateResponse("admin_history.html", ctx).body.decode()


def find_chromium():
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    return None


class StreamErrorParsingTests(unittest.TestCase):
    """Ошибка Langflow разбирается на короткий текст и подробности."""

    def setUp(self):
        self.short, self.details = extract_stream_error(langflow_error_payload())

    def test_short_text_is_the_message_not_the_whole_object(self):
        self.assertIn("DNS resolution failed for vllm-generate", self.short)
        self.assertLess(len(self.short), 200, "в пузырь уедет простыня")

    def test_short_text_has_no_internals(self):
        for leak in ("Traceback", "site-packages", "content_blocks", "text_key"):
            self.assertNotIn(leak, self.short)

    def test_details_keep_the_traceback(self):
        self.assertIn("Traceback (most recent call last)", self.details)
        self.assertIn("SSRFProtectionError", self.details)
        self.assertGreater(len(self.details), len(self.short) * 2)

    def test_plain_string_error(self):
        short, details = extract_stream_error("Langflow недоступен")
        self.assertEqual(short, "Langflow недоступен")
        self.assertEqual(details, "Langflow недоступен")

    def test_dict_without_outer_data_layer(self):
        short, details = extract_stream_error({
            "text": "boom",
            "content_blocks": [{"contents": [{"traceback": "TB"}]}],
        })
        self.assertEqual(short, "boom")
        self.assertEqual(details, "TB")

    def test_reason_without_text_is_cleaned_from_markdown(self):
        short, _ = extract_stream_error({
            "content_blocks": [{"contents": [{
                "reason": "**ValueError**\n - **Details: bad**",
            }]}],
        })
        self.assertNotIn("**", short)
        self.assertIn("ValueError", short)


class UserErrorTextTests(unittest.TestCase):
    """Что именно увидит пользователь."""

    def test_server_down_is_named(self):
        self.assertEqual(user_error_text(SHORT_MESSAGE), USER_ERROR_UNAVAILABLE)
        self.assertEqual(user_error_text("Langflow недоступен"), USER_ERROR_UNAVAILABLE)
        self.assertEqual(user_error_text("httpx.ConnectError: connection refused"),
                         USER_ERROR_UNAVAILABLE)
        self.assertEqual(user_error_text("Read timed out"), USER_ERROR_UNAVAILABLE)

    def test_other_failures_are_generic(self):
        self.assertEqual(user_error_text("ValueError: bad field"), USER_ERROR_DEFAULT)
        self.assertEqual(user_error_text(""), USER_ERROR_DEFAULT)
        self.assertEqual(user_error_text(None), USER_ERROR_DEFAULT)

    def test_messages_are_short_and_human(self):
        for text in (USER_ERROR_DEFAULT, USER_ERROR_UNAVAILABLE):
            self.assertLess(len(text), 80)
            self.assertNotIn("Traceback", text)


class StreamFailureSseTests(unittest.TestCase):
    """SSE-ответ при сбое: короткий текст в чат, подробности в журнал."""

    def _run(self, events, action="send", question_already_saved=False):
        from routers import chat as chat_router

        async def fake_iter(*args, **kwargs):
            for item in events:
                yield item

        saved: dict = {}

        async def fake_save(chat_id, flow_id, username, title, question,
                            answer, thinking, **kwargs):
            saved.update(kwargs)
            saved["answer"] = answer
            saved["question"] = question

        response = chat_router._stream_response(
            flow_id="flow-1",
            chat_id="chat-1",
            text_in="вопрос",
            username="ivanov",
            title="Тест",
            action=action,
            question_already_saved=question_already_saved,
        )

        async def collect():
            return "".join([c async for c in response.body_iterator])

        with patch.object(chat_router, "iter_flow_events", fake_iter), \
                patch.object(chat_router, "_save_stream_result", fake_save):
            body = asyncio.run(collect())
        return body, saved

    def test_user_sees_short_reason_and_no_traceback(self):
        body, _ = self._run([
            ("error_detail", TRACEBACK),
            ("error", SHORT_MESSAGE),
        ])

        self.assertIn("event: error", body)
        payload = json.loads(body.split("data: ", 1)[1].split("\n", 1)[0])
        self.assertEqual(payload["error"], USER_ERROR_UNAVAILABLE)
        self.assertTrue(payload["retryable"])

        self.assertNotIn("Traceback", body)
        self.assertNotIn("site-packages", body)
        self.assertNotIn("vllm-generate", body)

    def test_details_go_to_the_journal(self):
        _, saved = self._run([("error_detail", TRACEBACK), ("error", SHORT_MESSAGE)])
        self.assertEqual(saved["error"], TRACEBACK)
        self.assertIsNone(saved["answer"])

    def test_retry_attempt_is_marked_in_the_journal(self):
        _, saved = self._run(
            [("error_detail", TRACEBACK), ("error", SHORT_MESSAGE)],
            action="retry",
            question_already_saved=True,
        )
        self.assertEqual(saved["action"], "retry")
        self.assertTrue(saved["question_already_saved"])

    def test_exception_is_logged_with_traceback(self):
        from routers import chat as chat_router

        async def boom(*args, **kwargs):
            raise RuntimeError("Langflow упал")
            yield  # pragma: no cover

        saved: dict = {}

        async def fake_save(*args, **kwargs):
            saved.update(kwargs)

        response = chat_router._stream_response(
            flow_id="flow-1", chat_id="chat-1", text_in="вопрос",
            username="ivanov", title="Тест",
        )

        async def collect():
            return "".join([c async for c in response.body_iterator])

        with patch.object(chat_router, "iter_flow_events", boom), \
                patch.object(chat_router, "_save_stream_result", fake_save):
            body = asyncio.run(collect())

        self.assertIn("RuntimeError: Langflow упал", saved["error"])
        self.assertIn("Traceback", saved["error"])
        self.assertNotIn("Langflow упал", body)


class FakeSession:
    def __init__(self, last):
        self.last = last
        self.queries = 0

    async def execute(self, *args, **kwargs):
        self.queries += 1
        return self

    def first(self):
        return self.last


class RetryQuestionDedupeTests(unittest.TestCase):
    """Повтор не должен добавлять вопрос в историю второй раз."""

    def _check(self, last, text):
        from routers import chat as chat_router

        session = FakeSession(last)
        return asyncio.run(chat_router._question_already_saved(session, "chat-1", text))

    def test_same_question_is_already_saved(self):
        self.assertTrue(self._check(("user", "вопрос"), "вопрос"))
        self.assertTrue(self._check(("user", " вопрос \n"), "вопрос"))

    def test_other_last_message_is_not(self):
        self.assertFalse(self._check(None, "вопрос"))
        self.assertFalse(self._check(("assistant", "ответ"), "вопрос"))
        self.assertFalse(self._check(("user", "другой"), "вопрос"))


class ChatErrorTemplateTests(unittest.TestCase):
    """Клиент: короткий текст и работающая кнопка «Повторить»."""

    def setUp(self):
        self.html = render_chat()

    def body(self, marker: str, until: str = "\n}") -> str:
        start = self.html.find(marker)
        self.assertGreater(start, 0, f"нет {marker}")
        return self.html[start:self.html.find(until, start)]

    def test_retry_no_longer_submits_the_empty_form(self):
        # Старый баг: обработчик формы читает поле ввода, а оно пустое.
        self.assertNotIn("requestSubmit", self.body("function renderBotError"))

    def test_retry_runs_the_given_request(self):
        self.assertIn("onRetry()", self.body("function renderBotError"))

    def test_retry_repeats_the_same_request(self):
        generate = self.body("async function generateInto")
        self.assertIn("{retry: true}", generate)

    def test_long_error_is_replaced_with_a_short_text(self):
        helper = self.body("function humanErrorText")
        self.assertIn("ERROR_TEXT_LIMIT", helper)
        self.assertIn("ERROR_FALLBACK_TEXT", helper)
        self.assertIn("Упс, что-то пошло не так", self.html)

    def test_error_text_is_set_as_text_not_html(self):
        handler = self.body("function renderBotError")
        self.assertIn("textContent = humanErrorText", handler)
        self.assertNotIn("escapeHtml(message)", handler)


class EmbedErrorTemplateTests(unittest.TestCase):
    """Виджет не должен показывать сырой текст ошибки."""

    def setUp(self):
        self.html = templates.TemplateResponse("embed_chat.html", {
            "flow_id": "flow-1",
            "chat_id": "chat-1",
            "agent_name": "Агент",
            "messages": [],
            "full_url": "/embed/sso/flow-1/chat-1",
            "embed_user": "ivanov",
            "show_thinking": False,
        }).body.decode()

    def test_raw_error_is_not_concatenated(self):
        self.assertNotIn("Ошибка: ' + (d.error", self.html)
        self.assertNotIn("Ошибка: ' + err.message", self.html)

    def test_error_goes_through_the_shortener(self):
        self.assertIn("errText(d.error)", self.html)
        self.assertIn("errText(err.message)", self.html)
        self.assertIn("ERROR_FALLBACK_TEXT", self.html)


class AdminTracebackTests(unittest.TestCase):
    """Администратор видит полное описание сбоя."""

    def test_traceback_is_shown_and_collapsed(self):
        page = render_admin(error=TRACEBACK)
        self.assertIn("Ошибка генерации", page)
        self.assertIn("<details>", page)
        match = re.search(r"<pre>(.*?)</pre>", page, re.S)
        self.assertIsNotNone(match, "traceback не выведен")
        self.assertIn("SSRFProtectionError", html_mod.unescape(match.group(1)))

    def test_answer_is_marked_as_missing(self):
        page = render_admin(error=TRACEBACK)
        self.assertIn("ответа нет, попытка с ошибкой", page)

    def test_no_error_block_without_error(self):
        page = render_admin(error=None)
        self.assertNotIn('<div class="log-err">', page)
        self.assertNotIn("<details>", page)

    def test_retry_action_is_named(self):
        page = render_admin(error=TRACEBACK, action="retry")
        self.assertIn("повтор после ошибки", page)


RETRY_PROBE = """<pre id="out"></pre>
<script>
/* Ошибка в том виде, в каком её присылал Langflow: длинный repr. */
const BIG_ERROR = 'x'.repeat(11000);
window.__errs = [];
window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });

document.addEventListener('DOMContentLoaded', function () {
    setTimeout(function () {
        // markdown-math.js в file:// не загружается — подменяем разметку.
        window.mdToHtml = function (s) { return String(s == null ? '' : s); };

        var out = {calls: [], errs: window.__errs};

        function sseResponse(text) {
            var bytes = new TextEncoder().encode(text);
            var stream = new ReadableStream({
                start: function (c) { c.enqueue(bytes); c.close(); }
            });
            return Promise.resolve(new Response(stream, {status: 200}));
        }

        window.fetch = function (url, opts) {
            out.calls.push({url: String(url), body: opts && opts.body});
            var message = out.calls.length === 1
                ? BIG_ERROR
                : 'Сервер генерации недоступен. Попробуйте через минуту.';
            return sseResponse(
                'event: error\\ndata: ' + JSON.stringify({error: message, retryable: true}) + '\\n\\n'
            );
        };

        var input = document.getElementById('msgInput');
        input.value = 'вопрос';
        input.dispatchEvent(new Event('input'));
        document.getElementById('chatForm').requestSubmit();

        setTimeout(function () {
            var bubble = document.querySelector('.msg.bot .chat-error');
            out.firstText = bubble ? bubble.querySelector('span').textContent : null;
            var btn = bubble ? bubble.querySelector('.retry-btn') : null;
            out.hasButton = Boolean(btn);
            if (btn) btn.click();

            setTimeout(function () {
                var second = document.querySelector('.msg.bot .chat-error');
                out.secondText = second ? second.querySelector('span').textContent : null;
                out.callsCount = out.calls.length;
                out.secondUrl = out.calls.length > 1 ? out.calls[1].url : null;
                out.secondBody = out.calls.length > 1 ? out.calls[1].body : null;
                out.errs = window.__errs;
                document.getElementById('out').textContent = JSON.stringify(out);
            }, 500);
        }, 500);
    }, 700);
});
</script>
"""


def retry_state() -> dict:
    page = render_chat()
    head, sep, tail = page.rpartition("</body>")
    assert sep, "в chat.html нет </body>"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "chat.html"
        path.write_text(head + RETRY_PROBE + sep + tail, encoding="utf-8")
        proc = subprocess.run(
            [
                find_chromium(),
                "--headless=new",
                "--no-sandbox",
                "--allow-file-access-from-files",
                "--window-size=1400,900",
                "--virtual-time-budget=6000",
                "--dump-dom",
                path.as_uri(),
            ],
            capture_output=True,
            text=True,
            timeout=120,
        )
    match = re.search(r'<pre id="out">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        raise AssertionError(
            f"проба ошибки не отдала состояние:\n{proc.stdout[:800]}\n{proc.stderr[:800]}"
        )
    return json.loads(html_mod.unescape(match.group(1)))


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
@unittest.skipUnless(find_chromium(), "нет headless-браузера")
class RetryButtonBehaviourTests(unittest.TestCase):
    """Настоящий браузер: ошибка -> «Повторить» -> второй запрос."""

    @classmethod
    def setUpClass(cls):
        cls.state = retry_state()

    def test_long_error_does_not_reach_the_user(self):
        self.assertLess(len(self.state["firstText"] or ""), 100)
        self.assertIn("Упс, что-то пошло не так", self.state["firstText"])

    def test_button_is_there(self):
        self.assertTrue(self.state["hasButton"])

    def test_click_sends_a_second_request(self):
        self.assertEqual(self.state["callsCount"], 2, "повторного запроса не было")
        self.assertTrue(self.state["secondUrl"].endswith("/send-stream"))

    def test_second_request_is_marked_as_retry(self):
        body = json.loads(self.state["secondBody"])
        self.assertTrue(body["retry"])
        self.assertEqual(body["message"], "вопрос")

    def test_short_server_message_is_shown_verbatim(self):
        self.assertEqual(
            self.state["secondText"],
            "Сервер генерации недоступен. Попробуйте через минуту.",
        )

    def test_no_js_errors(self):
        self.assertEqual(self.state["errs"], [])


if __name__ == "__main__":
    unittest.main()
