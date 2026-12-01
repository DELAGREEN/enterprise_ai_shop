"""Эмбеддинги через прямой HTTP: в модель должен уходить текст, а не токены.

``EmbeddingModelComponent`` в Langflow отдаёт langchain-овский
``OpenAIEmbeddings``. У него ``check_embedding_ctx_length=True`` по
умолчанию, то есть в ``/v1/embeddings`` уезжает **список id токенов**
tiktoken (``cl100k_base``), а не текст. vLLM декодирует эти id своим
токенизатором, и модель видит другой текст.

Замер на живом флоу: косинус между вектором запроса из компонента и честным
эмбеддингом того же запроса — **0.36**. Векторы документов при этом считались
по нормальному тексту, поэтому dense-поиск выдавал случайные фрагменты:
«какие способы применимы при закупке ОКР на 5 млн» получал ответ «в
документации этого нет», хотя фрагмент лежал первым в честной выдаче.

Поэтому оба компонента (ингест и ретривер) при заданном ``embed_base_url``
считают эмбеддинги сами. Тест держит главное: в теле запроса строки, а не
числа.
"""

from __future__ import annotations

import ast
import io
import json
import re
import unittest
from pathlib import Path
from unittest import mock

COMPONENTS = (
    Path(__file__).resolve().parent.parent / "langflow_components" / "pipeline"
)
RETRIEVER = COMPONENTS / "eosz_retriever.py"
INGEST = COMPONENTS / "qdrant_hybrid_ingest.py"


def load_methods(path: Path, *names: str) -> dict:
    """Достаёт методы класса, не импортируя компонент (нужен ``lfx``)."""
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    picked = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            node.decorator_list = []
            picked.append(node)
    missing = set(names) - {node.name for node in picked}
    if missing:
        raise AssertionError(f"в {path.name} нет методов: {sorted(missing)}")

    namespace: dict = {"re": re, "json": json}
    module = ast.Module(body=picked, type_ignores=[])
    exec(compile(module, str(path), "exec"), namespace)  # noqa: S102
    return namespace


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
        return False


def fake_urlopen(calls: list):
    def opener(request, timeout=None):
        calls.append(request)
        body = json.loads(request.data.decode())
        data = [{"embedding": [0.1, 0.2, 0.3]} for _ in body["input"]]
        return FakeResponse(json.dumps({"data": data}).encode())

    return opener


class HttpEmbeddingsTests(unittest.TestCase):
    def setUp(self):
        self.holder = mock.Mock()
        self.holder.embed_base_url = "http://vllm-embedding:8080/v1"
        self.holder.embed_model = "Qwen/Qwen3-Embedding-0.6B"

    def methods(self, path: Path, *names: str):
        namespace = load_methods(path, *names)
        for name in names:
            setattr(self.holder, name, namespace[name].__get__(self.holder))

    def test_url_is_built_from_base(self):
        self.methods(RETRIEVER, "_embeddings_url")

        self.assertEqual(
            self.holder._embeddings_url(),
            "http://vllm-embedding:8080/v1/embeddings",
        )

    def test_base_without_v1_gets_it(self):
        self.holder.embed_base_url = "http://vllm-embedding:8080"
        self.methods(RETRIEVER, "_embeddings_url")

        self.assertEqual(
            self.holder._embeddings_url(),
            "http://vllm-embedding:8080/v1/embeddings",
        )

    def test_empty_base_disables_http(self):
        self.holder.embed_base_url = "  "
        self.methods(RETRIEVER, "_embeddings_url")

        self.assertEqual(self.holder._embeddings_url(), "")

    def test_retriever_sends_text_not_token_ids(self):
        self.methods(RETRIEVER, "_embeddings_url", "_http_embeddings")
        calls: list = []

        with mock.patch("urllib.request.urlopen", fake_urlopen(calls)):
            vector = self.holder._http_embeddings(["Что устанавливает пункт 5.2.2?"])

        self.assertEqual(vector, [[0.1, 0.2, 0.3]])
        body = json.loads(calls[0].data.decode())
        self.assertEqual(body["input"], ["Что устанавливает пункт 5.2.2?"])
        self.assertEqual(body["model"], "Qwen/Qwen3-Embedding-0.6B")

    def test_ingest_sends_text_not_token_ids(self):
        self.methods(INGEST, "_embeddings_url", "_http_embeddings")
        calls: list = []

        with mock.patch("urllib.request.urlopen", fake_urlopen(calls)):
            self.holder._http_embeddings(["текст чанка"])

        body = json.loads(calls[0].data.decode())
        self.assertEqual(body["input"], ["текст чанка"])

    def test_query_uses_http_when_base_is_set(self):
        self.methods(RETRIEVER, "_embeddings_url", "_http_embeddings",
                     "_embed_query")
        calls: list = []

        with mock.patch("urllib.request.urlopen", fake_urlopen(calls)):
            vector = self.holder._embed_query("вопрос")

        self.assertEqual(vector, [0.1, 0.2, 0.3])
        self.assertTrue(calls)          # подключённая модель не тронута

    def test_query_falls_back_to_connected_model(self):
        self.holder.embed_base_url = ""
        self.methods(RETRIEVER, "_embeddings_url", "_http_embeddings",
                     "_embed_query")
        self.holder.embedding_model.embed_query.return_value = [0.5]

        self.assertEqual(self.holder._embed_query("вопрос"), [0.5])

    def test_ingest_embed_one_uses_http_when_base_is_set(self):
        self.methods(INGEST, "_embeddings_url", "_http_embeddings",
                     "_embed_one")
        calls: list = []

        with mock.patch("urllib.request.urlopen", fake_urlopen(calls)):
            vector = self.holder._embed_one("текст")

        self.assertEqual(vector, [0.1, 0.2, 0.3])


if __name__ == "__main__":
    unittest.main()