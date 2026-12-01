"""Выдача ретривера: склейка пунктов-тёзок и порядок точных попаданий.

Оба дефекта нашлись на живом flow и оба приводили к ответу «в документации
этого нет»:

* Номер пункта не уникален внутри документа. «п. 5.2.2» есть и в главе 5, и
  в Приложении 5. Дедупликация шла по ``clause_key`` без приложения, поэтому
  из двух попаданий оставалось одно — то, что оказалось ближе по вектору.
  На вопрос «что устанавливает пункт 5.2.2?» модель получала Приложение 5
  и отвечала, что такого пункта нет.
* Редакция документа определялась через ``client.facet(..., filter=...)``, а
  установленный qdrant-client знает только ``facet_filter``. Клиент бросает
  ``AssertionError: Unknown arguments: ['filter']``, код ждал ``TypeError`` и
  молча возвращал пустую редакцию — фильтр по редакции отключался целиком.

Компонент не импортируется на хосте (нужен ``lfx``), поэтому методы достаём
из исходника через AST.
"""

from __future__ import annotations

import ast
import re
import sys
import types
import unittest
from pathlib import Path

RETRIEVER = (
    Path(__file__).resolve().parent.parent
    / "langflow_components"
    / "pipeline"
    / "eosz_retriever.py"
)


def load_methods(*names: str) -> dict:
    """Достаёт методы класса, не импортируя компонент (нужен ``lfx``)."""
    source = RETRIEVER.read_text(encoding="utf-8")
    tree = ast.parse(source)
    picked = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            node.decorator_list = []          # staticmethod не нужен
            picked.append(node)
    missing = set(names) - {node.name for node in picked}
    if missing:
        raise AssertionError(f"в {RETRIEVER.name} нет методов: {sorted(missing)}")

    namespace: dict = {"re": re}
    module = ast.Module(body=picked, type_ignores=[])
    exec(compile(module, str(RETRIEVER), "exec"), namespace)  # noqa: S102
    return namespace


def install_qdrant_stub() -> None:
    """Подменяет ``qdrant_client.models``: на хосте пакета нет.

    ``_resolve_version`` берёт оттуда только конструкторы фильтров, поэтому
    хватает пустых классов — важно лишь, чтобы вызов не падал.
    """
    if "qdrant_client" in sys.modules:
        return
    module = types.ModuleType("qdrant_client")

    class _Filter:
        def __init__(self, must=None):
            self.must = must

    class _FieldCondition:
        def __init__(self, key=None, match=None):
            self.key = key
            self.match = match

    class _MatchValue:
        def __init__(self, value=None):
            self.value = value

    module.models = types.SimpleNamespace(
        Filter=_Filter, FieldCondition=_FieldCondition, MatchValue=_MatchValue
    )
    sys.modules["qdrant_client"] = module


def hit(payload: dict, score: float = 0.5, source: str = "exact") -> dict:
    """Попадание в том виде, в каком его получает _assemble."""
    return {
        "point_id": payload.get("point_id", "p"),
        "score": score,
        "source": source,
        "payload": payload,
    }


@unittest.skipUnless(RETRIEVER.is_file(), "компонент недоступен")
class DedupeKeyTests(unittest.TestCase):
    def setUp(self):
        self.key = load_methods("_dedupe_key")["_dedupe_key"]

    def test_same_clause_in_appendix_and_body_are_different(self):
        body = hit({"clause_key": "clause:5.2.2", "appendix_no": None})
        appendix = hit({"clause_key": "clause:5.2.2", "appendix_no": "5"})

        self.assertNotEqual(self.key(body), self.key(appendix))

    def test_same_clause_in_same_appendix_is_a_duplicate(self):
        first = hit({"clause_key": "clause:5.2.2", "appendix_no": "5",
                     "page_from": 133})
        second = hit({"clause_key": "clause:5.2.2", "appendix_no": "5",
                      "page_from": 134})

        self.assertEqual(self.key(first), self.key(second))

    def test_table_rows_of_different_appendices_are_different(self):
        first = hit({"table_caption": "Таблица", "row_range": "0-3",
                     "appendix_no": "9"})
        second = hit({"table_caption": "Таблица", "row_range": "0-3",
                      "appendix_no": "10"})

        self.assertNotEqual(self.key(first), self.key(second))

    def test_plain_text_hits_stay_distinct(self):
        first = hit({"text": "первый фрагмент"}, source="hybrid")
        second = hit({"text": "второй фрагмент"}, source="hybrid")

        self.assertNotEqual(self.key(first), self.key(second))


@unittest.skipUnless(RETRIEVER.is_file(), "компонент недоступен")
class SortKeyTests(unittest.TestCase):
    def setUp(self):
        self.sort_key = load_methods("_result_sort_key")["_result_sort_key"]

    def test_body_clause_goes_before_appendix_clause(self):
        body = hit({"clause_key": "clause:5.2.2", "page_from": 38},
                   score=0.17)
        appendix = hit({"clause_key": "clause:5.2.2", "appendix_no": "5",
                        "page_from": 133}, score=0.23)

        ordered = sorted([appendix, body],
                         key=lambda h: self.sort_key(h, prefer_main=True))

        self.assertIs(ordered[0], body)

    def test_appendix_clause_first_when_question_names_appendix(self):
        body = hit({"clause_key": "clause:5.2.2", "page_from": 38},
                   score=0.17)
        appendix = hit({"clause_key": "clause:5.2.2", "appendix_no": "5",
                        "page_from": 133}, score=0.23)

        ordered = sorted([body, appendix],
                         key=lambda h: self.sort_key(h, prefer_main=False))

        self.assertIs(ordered[0], appendix)

    def test_exact_goes_before_hybrid(self):
        exact = hit({"clause_key": "clause:5.2.2", "page_from": 38},
                    score=0.01)
        hybrid = hit({"page_from": 18}, score=0.9, source="hybrid")

        ordered = sorted([hybrid, exact],
                         key=lambda h: self.sort_key(h, prefer_main=True))

        self.assertIs(ordered[0], exact)


class FakeFacetClient:
    """Копия поведения qdrant-client: незнакомый аргумент — AssertionError."""

    def __init__(self, versions=("2020-07-17",), facet_raises: bool = False):
        self.versions = list(versions)
        self.facet_raises = facet_raises
        self.facet_kwargs: list[dict] = []
        self.scroll_called = False

    def facet(self, collection_name, key, limit=10, facet_filter=None, **kwargs):
        self.facet_kwargs.append(dict(kwargs))
        if kwargs:
            # Ровно это сообщение отдаёт установленный qdrant-client.
            raise AssertionError(f"Unknown arguments: {list(kwargs)}")
        if self.facet_raises:
            raise RuntimeError("facet недоступен")
        return types.SimpleNamespace(
            hits=[types.SimpleNamespace(value=v) for v in self.versions]
        )

    def scroll(self, **kwargs):
        self.scroll_called = True
        points = [
            types.SimpleNamespace(payload={"doc_version": v})
            for v in self.versions
        ]
        return points, None


@unittest.skipUnless(RETRIEVER.is_file(), "компонент недоступен")
class ResolveVersionTests(unittest.TestCase):
    def setUp(self):
        install_qdrant_stub()
        method = load_methods("_resolve_version")["_resolve_version"]
        self.logs: list[str] = []
        self.holder = types.SimpleNamespace(
            collection_name="ЕОСЗ",
            doc_id="eosz",
            doc_version="",
            log=lambda message, *a, **k: self.logs.append(message),
        )
        self.resolve = types.MethodType(method, self.holder)

    def test_returns_latest_version(self):
        client = FakeFacetClient(["2020-07-17", "2018-01-01"])

        self.assertEqual(self.resolve(client), "2020-07-17")

    def test_unknown_argument_name_is_not_fatal(self):
        # Настоящий клиент не знает ``filter`` и бросает AssertionError.
        client = FakeFacetClient(["2020-07-17"])

        self.assertEqual(self.resolve(client), "2020-07-17")
        self.assertFalse(client.scroll_called)

    def test_explicit_setting_wins(self):
        self.holder.doc_version = "2019-03-04"
        client = FakeFacetClient(["2020-07-17"])

        self.assertEqual(self.resolve(client), "2019-03-04")
        self.assertEqual(client.facet_kwargs, [])

    def test_falls_back_to_scroll_when_facet_is_unavailable(self):
        client = FakeFacetClient(["2020-07-17"], facet_raises=True)

        self.assertEqual(self.resolve(client), "2020-07-17")
        self.assertTrue(client.scroll_called)

    def test_warns_when_version_cannot_be_detected(self):
        client = FakeFacetClient([], facet_raises=True)

        self.assertEqual(self.resolve(client), "")
        self.assertTrue(any("редакци" in message for message in self.logs))


if __name__ == "__main__":
    unittest.main()