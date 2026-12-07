"""Разбор компонентов для синхронизации кубиков Langflow.

``sync_flows.py`` решает проблему, которую не видно в git: кубик в
Langflow — это копия файла, и правка в репозитории на работающий flow не
влияет. В этой сессии так и вышло — в кубике парсера лежал код без
исправления лимита child, а в кубике ингеста значения ``max_embed_chars``
1800 и ``max_parent_chars`` 2000 при дефолтах 3600 и 3000. Код обновили,
значения забыли.

Тесты проверяют три вещи: что дефолты из кода читаются верно, что
сравниваются только общие для всех документов значения (лимиты и пара
эмбеддера), и что настройки конкретного документа не считаются дрейфом.
"""

import unittest

from langflow_components.tools.sync_flows import (
    WATCHED_VALUES,
    declared_defaults,
    iter_component_nodes,
)

CODE = '''
class Demo(Component):
    inputs = [
        IntInput(
            name="max_child_tokens",
            display_name="Max child tokens",
            value=350,
        ),
        IntInput(
            name="max_parent_chars",
            display_name="Max parent chars",
            value=3000,
        ),
        StrInput(
            name="collection_name",
            display_name="Collection",
            value="gost_chunks",
        ),
        BoolInput(
            name="recreate_collection",
            display_name="Recreate",
            value=False,
        ),
    ]
'''


def flow_with(code: str, node_id: str = "node-1") -> dict:
    return {
        "data": {
            "nodes": [
                {
                    "id": node_id,
                    "data": {"node": {"template": {"code": {"value": code}}}},
                }
            ]
        }
    }


class DeclaredDefaultsTests(unittest.TestCase):
    def test_reads_int_values(self):
        defaults = declared_defaults(CODE)

        self.assertEqual(defaults["max_child_tokens"], 350)
        self.assertEqual(defaults["max_parent_chars"], 3000)

    def test_reads_str_and_bool(self):
        defaults = declared_defaults(CODE)

        self.assertEqual(defaults["collection_name"], "gost_chunks")
        self.assertIs(defaults["recreate_collection"], False)

    def test_missing_inputs_do_not_break(self):
        self.assertEqual(declared_defaults("class X: pass"), {})


class WatchedValuesTests(unittest.TestCase):
    def test_only_model_limits_are_watched(self):
        # collection_name у каждого документа свой — сравнивать его с
        # дефолтом значит показывать ложное расхождение.
        self.assertIn("max_parent_chars", WATCHED_VALUES)
        self.assertIn("max_embed_chars", WATCHED_VALUES)
        self.assertNotIn("collection_name", WATCHED_VALUES)
        self.assertNotIn("top_k", WATCHED_VALUES)

    def test_embedder_address_and_model_are_watched(self):
        # Пара «адрес + имя модели» — не настройка документа, а общая для
        # ингеста и поиска. Разъехавшись, она даёт либо 404 от сервиса,
        # либо вектор запроса из другого пространства, чем у коллекции.
        self.assertIn("embed_base_url", WATCHED_VALUES)
        self.assertIn("embed_model", WATCHED_VALUES)


class IterComponentNodesTests(unittest.TestCase):
    def test_finds_known_component(self):
        code = "class EoszStructureParser(Component):\n    pass\n"
        nodes = list(iter_component_nodes(flow_with(code)))

        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0][2], "EoszStructureParser")

    def test_ignores_foreign_component(self):
        code = "class SomethingElse(Component):\n    pass\n"
        self.assertEqual(list(iter_component_nodes(flow_with(code))), [])

    def test_ignores_node_without_code(self):
        flow = {"data": {"nodes": [{"id": "x", "data": {"node": {"template": {}}}}]}}
        self.assertEqual(list(iter_component_nodes(flow)), [])


class ComponentPathsTests(unittest.TestCase):
    """Кубики разложены по подпапкам — пути в COMPONENTS должны совпадать.

    Перенос файла без правки карты ломает синхронизацию молча: скрипт
    падает на чтении файла только в момент запуска, а до тех пор правки
    в репозитории просто не доезжают до Langflow.
    """

    def test_every_component_file_exists(self):
        from langflow_components.tools.sync_flows import COMPONENTS, COMPONENTS_DIR

        for cls, relative in COMPONENTS.items():
            path = COMPONENTS_DIR / relative
            self.assertTrue(path.is_file(), f"{cls}: нет файла {path}")

    def test_every_component_file_declares_its_class(self):
        from langflow_components.tools.sync_flows import COMPONENTS, COMPONENTS_DIR

        for cls, relative in COMPONENTS.items():
            source = (COMPONENTS_DIR / relative).read_text(encoding="utf-8")
            self.assertIn(f"class {cls}", source, f"{relative} не объявляет {cls}")

    def test_parsers_live_in_their_own_subfolders(self):
        from langflow_components.tools.sync_flows import COMPONENTS

        parsers = {
            cls: path for cls, path in COMPONENTS.items()
            if path.startswith("parsers/")
        }
        self.assertIn("EoszStructureParser", parsers)
        self.assertIn("UniversalGostParser", parsers)
        self.assertTrue(parsers["EoszStructureParser"].startswith("parsers/eosz/"))
        self.assertTrue(parsers["UniversalGostParser"].startswith("parsers/gost/"))


class SetFlowInputTests(unittest.TestCase):
    """Поиск кубика по типу — на нём держится правка collection_name.

    ГОСТ-флоу был подключён к несуществующим коллекциям: ингест писал в
    ``TESTSssss``, чат читал из ``Testtttttt``. Ошибки при этом не было
    нигде — просто пустой ответ. Скрипт ищет кубик по типу, потому что id
    кубика в разных flow разные.
    """

    NODE = {
        "id": "CustomComponent-kCkDE",
        "data": {
            "type": "QdrantHybridIngest",
            "node": {"display_name": "Qdrant Hybrid Ingest (Dense + BM25)"},
        },
    }

    def test_matches_by_type(self):
        from langflow_components.tools.set_flow_input import node_matches

        self.assertTrue(node_matches(self.NODE, "QdrantHybridIngest", None))

    def test_matches_by_node_id(self):
        from langflow_components.tools.set_flow_input import node_matches

        self.assertTrue(
            node_matches(self.NODE, "SomethingElse", "CustomComponent-kCkDE")
        )

    def test_node_id_wins_over_type(self):
        from langflow_components.tools.set_flow_input import node_matches

        self.assertFalse(
            node_matches(self.NODE, "QdrantHybridIngest", "CustomComponent-xxxx")
        )

    def test_foreign_type_does_not_match(self):
        from langflow_components.tools.set_flow_input import node_matches

        self.assertFalse(node_matches(self.NODE, "EoszRetriever", None))

    def test_matches_by_display_name(self):
        from langflow_components.tools.set_flow_input import node_matches

        self.assertTrue(
            node_matches(self.NODE, "Qdrant Hybrid Ingest (Dense + BM25)", None)
        )


class CoerceTests(unittest.TestCase):
    """``--value`` приходит строкой, а входы бывают числовые.

    ``--value 10`` в ``IntInput`` записывал строку ``"10"``: Langflow её
    сохраняет, и flow падает уже на выполнении (сравнение и ``int()`` с
    строкой). Тип берём у текущего значения входа.
    """

    def test_int_stays_int(self):
        from langflow_components.tools.set_flow_input import coerce

        self.assertEqual(coerce("10", 100), 10)
        self.assertIsInstance(coerce("10", 100), int)

    def test_float_stays_float(self):
        from langflow_components.tools.set_flow_input import coerce

        self.assertAlmostEqual(coerce("0.87", 0.5), 0.87)

    def test_bool_accepts_russian_yes(self):
        from langflow_components.tools.set_flow_input import coerce

        self.assertIs(coerce("да", False), True)
        self.assertIs(coerce("false", True), False)

    def test_string_is_kept_as_is(self):
        from langflow_components.tools.set_flow_input import coerce

        self.assertEqual(coerce("ЕОСЗ_NEW", "ЕОСЗ"), "ЕОСЗ_NEW")


if __name__ == "__main__":
    unittest.main()
