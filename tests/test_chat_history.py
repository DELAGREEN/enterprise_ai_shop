"""Q&A без истории чата: настройка доезжает до узла Agent через tweaks.

Для нормативных вопросов история вредна не «вообще», а по трём конкретным
причинам:

* промпт растёт и упирается в ``max_model_len``: в базе осталось сообщение на
  21 951 символ («Thinking Process:»), и при ``n_messages=100`` флоу падал с
  «maximum context length is 12288 tokens»;
* ответ перестаёт быть воспроизводимым: один и тот же вопрос даёт разный
  промпт в зависимости от предыдущих;
* вопросы самостоятельные — «продолжить разговор» здесь не нужно.

Значение задаётся в ``config.CHAT_HISTORY_MESSAGES`` (по умолчанию 0) и
подставляется в ``n_messages`` на каждом запуске. Полагаться на значение,
сохранённое в flow, нельзя: правка в интерфейсе Langflow не попадает в git и
теряется при пересборке кубика.

Переписка при этом сохраняется — и в ``chat_messages``, и в Langflow под
``session_id = chats.id``, поэтому очистка чата и аудит продолжают работать.
"""

from __future__ import annotations

import asyncio
import json
import unittest
from unittest.mock import patch

import config
import langflow_client
from langflow_client import LangflowClient, build_history_tweaks

AGENT_FLOW = {
    "data": {
        "nodes": [
            {
                "id": "Agent-sKG7Q",
                "data": {
                    "node": {
                        "display_name": "Agent",
                        "template": {
                            "n_messages": {"_input_type": "IntInput", "value": 100},
                            "system_prompt": {"_input_type": "MultilineInput"},
                        },
                    }
                },
            },
            {
                "id": "ChatOutput-AzNGu",
                "data": {
                    "node": {
                        "display_name": "Chat Output",
                        "template": {"should_store_message": {"value": True}},
                    }
                },
            },
        ]
    }
}


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            raise httpx.HTTPStatusError(
                f"HTTP {self.status_code}",
                request=httpx.Request("GET", "http://langflow"),
                response=self,
            )


class FakeAsyncClient:
    calls: list = []
    responses: list = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, params=None, headers=None, **kwargs):
        type(self).calls.append(("GET", url, params))
        return type(self).responses.pop(0)

    async def post(self, url, json=None, files=None, headers=None, **kwargs):
        type(self).calls.append(("POST", url, json))
        return type(self).responses.pop(0)


class BuildHistoryTweaksTests(unittest.TestCase):
    def test_targets_node_with_n_messages(self):
        self.assertEqual(
            build_history_tweaks(AGENT_FLOW, 0), {"Agent-sKG7Q": {"n_messages": 0}}
        )

    def test_positive_value_is_passed_through(self):
        self.assertEqual(
            build_history_tweaks(AGENT_FLOW, 4), {"Agent-sKG7Q": {"n_messages": 4}}
        )

    def test_flow_without_memory_gives_nothing(self):
        flow = {"data": {"nodes": [{"id": "X", "data": {"node": {"template": {}}}}]}}

        self.assertEqual(build_history_tweaks(flow, 0), {})

    def test_empty_flow_is_safe(self):
        self.assertEqual(build_history_tweaks({}, 0), {})
        self.assertEqual(build_history_tweaks(None, 0), {})


class RunFlowHistoryTests(unittest.TestCase):
    def setUp(self):
        self._demo = config.ENABLE_DEMO_MODE
        config.ENABLE_DEMO_MODE = False
        langflow_client._HISTORY_NODES_CACHE.clear()
        FakeAsyncClient.calls = []
        FakeAsyncClient.responses = []

    def tearDown(self):
        config.ENABLE_DEMO_MODE = self._demo
        langflow_client._HISTORY_NODES_CACHE.clear()

    def _client(self):
        return LangflowClient(
            base_url="http://langflow:7860/api/v1", api_key="test-key"
        )

    def _run(self, coro):
        with patch("langflow_client.httpx.AsyncClient", FakeAsyncClient):
            return asyncio.run(coro)

    def test_zero_history_goes_into_tweaks(self):
        FakeAsyncClient.responses = [
            FakeResponse(200, AGENT_FLOW),                 # GET /flows/{id}
            FakeResponse(200, {"outputs": []}),            # POST /run/{id}
        ]

        self._run(self._client().run_flow(
            "flow-1", "вопрос", session_id="chat-1", history_messages=0
        ))

        payload = FakeAsyncClient.calls[1][2]
        self.assertEqual(payload["tweaks"], {"Agent-sKG7Q": {"n_messages": 0}})
        # session_id остаётся: переписка хранится в Langflow и её можно вычистить
        self.assertEqual(payload["session_id"], "chat-1")

    def test_without_setting_flow_is_not_fetched(self):
        FakeAsyncClient.responses = [FakeResponse(200, {"outputs": []})]

        self._run(self._client().run_flow("flow-1", "вопрос", session_id="chat-1"))

        self.assertEqual(len(FakeAsyncClient.calls), 1)     # только POST
        self.assertNotIn("tweaks", FakeAsyncClient.calls[0][2])

    def test_node_ids_are_cached_between_requests(self):
        FakeAsyncClient.responses = [
            FakeResponse(200, AGENT_FLOW),
            FakeResponse(200, {"outputs": []}),
            FakeResponse(200, {"outputs": []}),
        ]
        client = self._client()

        self._run(client.run_flow("flow-1", "q1", history_messages=0))
        self._run(client.run_flow("flow-1", "q2", history_messages=0))

        methods = [call[0] for call in FakeAsyncClient.calls]
        self.assertEqual(methods, ["GET", "POST", "POST"])   # GET один раз

    def test_flow_fetch_failure_still_answers_without_tweaks(self):
        # GET определения flow упал — ответ всё равно должен уйти, просто
        # без tweaks (то есть с историей), и об этом надо предупредить в логе.
        FakeAsyncClient.responses = [
            FakeResponse(500, {"detail": "boom"}),
            FakeResponse(200, {"outputs": []}),
        ]

        with patch.object(langflow_client.logger, "warning") as warned:
            result = self._run(self._client().run_flow(
                "flow-1", "вопрос", history_messages=0
            ))

        self.assertTrue(warned.called)
        self.assertNotIn("error", result)
        post_payload = FakeAsyncClient.calls[1][2]
        self.assertNotIn("tweaks", post_payload)


class StreamHistoryTests(unittest.TestCase):
    """Потоковый путь (его использует UI) тоже должен отключать историю."""

    def setUp(self):
        self._demo = config.ENABLE_DEMO_MODE
        config.ENABLE_DEMO_MODE = False
        langflow_client._HISTORY_NODES_CACHE.clear()

    def tearDown(self):
        config.ENABLE_DEMO_MODE = self._demo
        langflow_client._HISTORY_NODES_CACHE.clear()

    def test_stream_flow_puts_history_into_tweaks(self):
        calls: list = []

        class FakeStreaming:
            def __init__(self, *args, **kwargs):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            def stream(self, method, url, json=None, headers=None, **kwargs):
                calls.append((method, url, json))

                class Ctx:
                    async def __aenter__(self):
                        return Response()

                    async def __aexit__(self, *args):
                        return False

                class Response:
                    status_code = 200

                    async def aiter_lines(self):
                        yield 'data: {"event": "end"}'

                return Ctx()

        client = LangflowClient(
            base_url="http://langflow:7860/api/v1", api_key="test-key"
        )
        # get_flow идёт через httpx.AsyncClient, а стрим — через тот же модуль
        with patch("langflow_client.httpx.AsyncClient", FakeAsyncClient), \
                patch.object(client, "get_flow", return_value=AGENT_FLOW):
            async def consume():
                return [e async for e in client.stream_flow(
                    "flow-1", "вопрос", "chat-1", 0
                )]

            with patch("langflow_client.httpx.AsyncClient", FakeStreaming):
                asyncio.run(consume())

        payload = calls[0][2]
        self.assertEqual(payload["tweaks"], {"Agent-sKG7Q": {"n_messages": 0}})
        self.assertEqual(payload["session_id"], "chat-1")

    def test_iter_flow_events_forwards_the_value(self):
        seen: list = []

        class FakeClient:
            async def stream_flow(self, flow_id, input_value, session_id,
                                  history_messages=None):
                seen.append(history_messages)
                yield ("token", "ответ")

        async def run():
            from streaming import iter_flow_events

            return [e async for e in iter_flow_events(
                FakeClient(), "f", "q", "s", 0
            )]

        asyncio.run(run())
        self.assertEqual(seen, [0])


if __name__ == "__main__":
    unittest.main()