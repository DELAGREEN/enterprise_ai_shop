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

Поэтому все три кубика (ингест и два ретривера) при заданном
``embed_base_url`` считают эмбеддинги сами. Тест держит главное: в теле
запроса строки, а не числа.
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
GOST_RETRIEVER = COMPONENTS / "qdrant_hybrid_retriever.py"
INGEST = COMPONENTS / "qdrant_hybrid_ingest.py"

# Действующий сервис эмбеддингов. Один и тот же адрес и имя модели обязаны
# стоять во всех кубиках: иначе индекс собран одними векторами, а запрос
# считается другими (или сервис отвечает 404 «model does not exist»).
EMBED_BASE_URL = "http://embedding-ru:8080/v1"
EMBED_MODEL = "deepvk/USER-bge-m3"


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
        self.holder.embed_base_url = EMBED_BASE_URL
        self.holder.embed_model = EMBED_MODEL

    def methods(self, path: Path, *names: str):
        namespace = load_methods(path, *names)
        for name in names:
            setattr(self.holder, name, namespace[name].__get__(self.holder))

    def test_url_is_built_from_base(self):
        self.methods(RETRIEVER, "_embeddings_url")

        self.assertEqual(
            self.holder._embeddings_url(),
            "http://embedding-ru:8080/v1/embeddings",
        )

    def test_base_without_v1_gets_it(self):
        self.holder.embed_base_url = "http://embedding-ru:8080"
        self.methods(RETRIEVER, "_embeddings_url")

        self.assertEqual(
            self.holder._embeddings_url(),
            "http://embedding-ru:8080/v1/embeddings",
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
        self.assertEqual(body["model"], EMBED_MODEL)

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


class ComponentDefaultsTests(unittest.TestCase):
    """Дефолты кубиков не должны отставать от живого сервиса эмбеддингов.

    После переезда на ``deepvk/USER-bge-m3`` в кубиках остались адрес
    ``http://vllm-embedding:8080/v1`` (контейнера с таким именем нет) и имя
    модели ``Qwen/Qwen3-Embedding-0.6B`` (сервис отвечает 404). Langflow
    берёт значения из шаблона кубика, поэтому расхождение не видно ни в
    git, ни в UI — только в упавшей загрузке файла: «Обработка прервана».

    Тест читает настоящие файлы компонентов: дефолт в коде — единственное
    место, откуда Langflow берёт значение, если поля нет в шаблоне.
    """

    def defaults(self, path: Path) -> dict:
        from langflow_components.tools.sync_flows import declared_defaults

        return declared_defaults(path.read_text(encoding="utf-8"))

    def test_all_components_point_to_live_service(self):
        for path in (RETRIEVER, GOST_RETRIEVER, INGEST):
            with self.subTest(component=path.name):
                defaults = self.defaults(path)
                self.assertEqual(defaults["embed_base_url"], EMBED_BASE_URL)
                self.assertEqual(defaults["embed_model"], EMBED_MODEL)

    def test_no_stale_embedder_in_components(self):
        for path in (RETRIEVER, GOST_RETRIEVER, INGEST):
            source = path.read_text(encoding="utf-8")
            with self.subTest(component=path.name):
                self.assertNotIn("vllm-embedding", source)
                self.assertNotIn("Qwen/Qwen3-Embedding", source)

    def test_eval_measures_the_same_embedder(self):
        source = (COMPONENTS.parent / "tools" / "eval_retrieval.py").read_text(
            encoding="utf-8"
        )
        self.assertIn(EMBED_BASE_URL, source)
        self.assertIn(EMBED_MODEL, source)


if __name__ == "__main__":
    unittest.main()