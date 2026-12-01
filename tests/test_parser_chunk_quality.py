"""Качество чанков: обрывы посреди слова и чанки из одной шапки.

Оба дефекта видны только на живой коллекции, но чинятся в парсере:

* ``_hard_split`` резал «портянку» (строку таблицы длиннее лимита) по
  символам, а не по словам. В коллекции ЕОСЗ так появились обрывки
  «осуществляетс», «классификаци», «распоря» — 634 child-чанка из 5003
  (13 %). Такой обрывок не находится поиском и портит цитату.
* Заголовок-хлебная крошка не имел лимита: в Приложении 10 путь из
  названий ГЛАВЫ/РАЗДЕЛА занимал 577 символов, бюджет тела кончался,
  и в индекс уходил чанк из одной шапки (61 штука). По векторам он похож
  на заголовок вопроса, но ответа в нём нет.

Компоненты не импортируются на хосте (нужен ``lfx``), поэтому чистые
функции достаём из исходника через AST и исполняем отдельно.
"""

import ast
import re
import unittest

from pathlib import Path

PARSER = (
    Path(__file__).resolve().parent.parent
    / "langflow_components"
    / "parsers"
    / "eosz"
    / "eosz_structure_parser.py"
)


def load_functions(*names: str) -> dict:
    """Достаёт модульные функции из компонента, не импортируя его.

    Вместе с функциями берутся константы модуля (``RE_*``, ``MONTHS``):
    ``join_cells`` использует ``RE_HYPHEN_BREAK``, и без неё ``exec``
    падает с ``NameError``.
    """
    source = PARSER.read_text(encoding="utf-8")
    tree = ast.parse(source)
    picked = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    missing = set(names) - {node.name for node in picked}
    if missing:
        raise AssertionError(f"в {PARSER.name} нет функций: {sorted(missing)}")

    constants = [
        node
        for node in tree.body
        if isinstance(node, ast.Assign)
        and all(isinstance(t, ast.Name) and t.id.isupper() for t in node.targets)
    ]

    namespace: dict = {"re": re}
    module = ast.Module(body=constants + picked, type_ignores=[])
    exec(compile(module, str(PARSER), "exec"), namespace)  # noqa: S102
    return namespace


def load_methods(*names: str) -> dict:
    """Достаёт методы класса, не импортируя компонент (нужен ``lfx``)."""
    source = PARSER.read_text(encoding="utf-8")
    tree = ast.parse(source)
    picked = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            node.decorator_list = []          # staticmethod не нужен
            picked.append(node)
    missing = set(names) - {node.name for node in picked}
    if missing:
        raise AssertionError(f"в {PARSER.name} нет методов: {sorted(missing)}")

    namespace: dict = {"re": re}
    module = ast.Module(body=picked, type_ignores=[])
    exec(compile(module, str(PARSER), "exec"), namespace)  # noqa: S102
    return namespace


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class SplitWordsTests(unittest.TestCase):
    def setUp(self):
        self.split_words = load_functions("split_words")["split_words"]

    def test_does_not_break_words(self):
        text = (
            "по типу оборудования ИКиП (классификация) либо по конкретному "
            "наименованию оборудования, являющегося предметом закупки"
        )
        parts = self.split_words(text, 40)

        self.assertGreater(len(parts), 1)
        # Ни одно слово исходника не разрезано.
        self.assertEqual(" ".join(parts).split(), text.split())

    def test_covers_whole_text(self):
        text = " ".join(f"слово{i}" for i in range(50))
        parts = self.split_words(text, 60)

        self.assertEqual(" ".join(parts).split(), text.split())

    def test_long_word_without_spaces_is_cut(self):
        # Одно слово длиннее лимита: иначе шаг нулевой и цикл не кончится.
        parts = self.split_words("а" * 100, 30)

        self.assertGreater(len(parts), 1)
        self.assertEqual("".join(parts), "а" * 100)

    def test_short_text_is_single_part(self):
        self.assertEqual(self.split_words("короткий текст", 200), ["короткий текст"])

    def test_hard_split_uses_split_words(self):
        source = PARSER.read_text(encoding="utf-8")
        hard_split = source[source.index("def _hard_split"):]
        hard_split = hard_split[: hard_split.index("def ", 10)]

        self.assertIn("split_words", hard_split)
        self.assertNotIn("sentence[i : i + step]", hard_split)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class BreadcrumbTests(unittest.TestCase):
    def setUp(self):
        self.fit = load_functions("fit_breadcrumb")["fit_breadcrumb"]
        # Замена tiktoken: один «токен» на 3 символа.
        self.count = lambda text: max(1, len(text) // 3)

    def test_short_path_is_kept_verbatim(self):
        bits = ["ЕОСЗ (ред. 0)", "Приложение 9", "п. 2.1", "стр. 237"]
        self.assertEqual(self.fit(bits, 120, self.count), " › ".join(bits))

    def test_long_path_fits_the_limit(self):
        bits = [
            "ЕОСЗ (ред. 0)",
            "Приложение 10. Назначение и область применения",
            "ГЛАВА 1. ПОРЯДОК УСТАНОВЛЕНИЯ ТРЕБОВАНИЙ, КРИТЕРИЕВ ОЦЕНКИ И "
            "МЕТОДИКИ ОЦЕНКИ ЗАЯВОК ПРИ ФОРМИРОВАНИИ ДОКУМЕНТАЦИИ",
            "РАЗДЕЛ 1. ДОПУСТИМЫЕ К УСТАНОВЛЕНИЮ В ДОКУМЕНТАЦИИ О ЗАКУПКЕ "
            "ТРЕБОВАНИЯ К УЧАСТНИКАМ ЗАКУПКИ, СУБПОДРЯДЧИКАМ",
            "1.6. Требования при закупках до 200 млн руб.",
            "стр. 276",
        ]
        result = self.fit(bits, 87, self.count)

        self.assertLessEqual(self.count(result), 87)
        # Хвост важнее середины: пункт и страница должны остаться.
        self.assertIn("стр. 276", result)
        self.assertTrue(result.startswith("ЕОСЗ (ред. 0)"))

    def test_drops_middle_not_tail(self):
        bits = ["ЕОСЗ (ред. 0)", "А" * 200, "п. 1.6", "стр. 276"]
        result = self.fit(bits, 60, self.count)

        self.assertIn("п. 1.6", result)
        self.assertIn("стр. 276", result)
        self.assertNotIn("А" * 200, result)

    def test_single_long_segment_is_truncated(self):
        result = self.fit(["ЕОСЗ (ред. 0)", "Б" * 400], 30, self.count)

        self.assertLessEqual(self.count(result), 30)
        self.assertIn("…", result)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class EmptyChunkGuardTests(unittest.TestCase):
    def test_emit_skips_chunk_without_body(self):
        source = PARSER.read_text(encoding="utf-8")
        emit = source[source.index("def _emit"):]
        emit = emit[: emit.index("def _new_parent_acc")]

        self.assertIn("if not body.strip():", emit)

    def test_trim_returns_empty_when_head_exceeds_limit(self):
        source = PARSER.read_text(encoding="utf-8")
        trim = source[source.index("def _trim_body_to_limit"):]
        trim = trim[: trim.index("def _accumulate_parent")]

        # Раньше возвращалось тело целиком, и _emit вырезал его до нуля,
        # оставляя чанк из одной шапки.
        self.assertNotIn("return body\n", trim)

    def test_breadcrumb_has_token_limit(self):
        source = PARSER.read_text(encoding="utf-8")

        self.assertIn("def _breadcrumb_limit", source)
        self.assertIn("fit_breadcrumb(bits, self._breadcrumb_limit()", source)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class HeaderOnlyTableTests(unittest.TestCase):
    """Чанк таблицы без строк данных: 163 штуки в коллекции, 80 — дубликаты.

    Бюджет строк в ``_flush_table`` не вычитал breadcrumb, который добавляет
    ``_emit``. Собранный чанк выходил за ``max_child_tokens``, ``_emit``
    обрезал тело, а ``_trim_body_to_limit`` режет по концам предложений и
    считает двоеточие концом — то есть останавливается ровно на «Колонки:».
    В индекс уходило::

        ЕОСЗ (ред. 0) › Приложение 13 … › стр. 475

        Обоснование предлагаемых изменений
        Колонки:

    Ни строк, ни названий столбцов. Такой чанк находится по заголовку
    таблицы, но ответа не содержит и вытесняет полезные фрагменты.
    """

    def setUp(self):
        self.source = PARSER.read_text(encoding="utf-8")
        self.has_rows = load_methods("_table_has_rows")["_table_has_rows"]

    def test_detects_header_without_rows(self):
        body = "Обоснование предлагаемых изменений\nКолонки:"
        self.assertFalse(self.has_rows(body))

    def test_detects_header_with_empty_lines_after(self):
        body = "Таблица на стр. 475\nКолонки:\n   \n"
        self.assertFalse(self.has_rows(body))

    def test_rows_make_it_a_real_chunk(self):
        body = "Таблица 1\nКолонки: № | Наименование\n1 | Двутавр"
        self.assertTrue(self.has_rows(body))

    def test_body_without_columns_line_is_not_a_table_header(self):
        self.assertTrue(self.has_rows("1. Общие положения\n1.1. Настоящий документ"))

    def test_inline_columns_line_without_rows(self):
        # _hard_split склеивает предложения пробелом, поэтому «Колонки:»
        # оказывается в середине строки, а не в начале.
        body = ("2. Условия выбора способа закупки: Колонки: Вид продукции | "
                "Плановая стоимость закупки, млн руб. с НДС")
        columns = ["Вид продукции", "Плановая стоимость закупки, млн руб. с НДС"]
        self.assertFalse(self.has_rows(body, columns))

    def test_inline_columns_line_with_row_after(self):
        body = ("2. Условия: Колонки: Вид продукции | Стоимость\n"
                "1. Закупка продукции | запрос предложений")
        columns = ["Вид продукции", "Стоимость"]
        self.assertTrue(self.has_rows(body, columns))

    def test_emit_skips_header_only_table(self):
        emit = self.source[self.source.index("def _emit"):]
        emit = emit[: emit.index("def _new_parent_acc")]
        self.assertIn("_table_has_rows", emit)

    def test_row_budget_reserves_breadcrumb(self):
        # Иначе собранный чанк выходит за лимит и обрезается по «Колонки:».
        flush = self.source[self.source.index("def _flush_table"):]
        flush = flush[: flush.index("def _handle_item")]
        self.assertIn("_breadcrumb(meta, page, page)", flush)
        self.assertIn("reserve", flush)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class LongRowPrefixTests(unittest.TestCase):
    """У «портянки» способ закупки отрезался от описания.

    На стр. 29 строка 2 — это длинный перечень работ (НИР, ОКР, услуги…),
    а способ закупки стоит в последней ячейке («запрос предложений/
    конкурс»). Привязка к строке обрезалась до 160 символов, поэтому
    способ в неё не попадал: поиск отдавал кусок со списком работ, а
    ответа в нём не было. На вопрос «какие способы применимы при закупке
    ОКР на 5 млн» модель отвечала «ответа нет», хотя ответ в документе
    есть.
    """

    def setUp(self):
        self.source = PARSER.read_text(encoding="utf-8")
        flush = self.source[self.source.index("def _flush_table"):]
        self.flush = flush[: flush.index("def _handle_item")]
        self.row_identity = load_functions("row_identity", "inline_intro")["row_identity"]

    def test_tail_cells_go_into_the_prefix(self):
        # Способ закупки стоит в последней ячейке — без него кусок со
        # списком работ не отвечает на вопрос.
        self.assertIn("row_identity(row)", self.flush)

    def test_prefix_is_not_cut_to_160_chars(self):
        self.assertNotIn('if cell).strip()[:160]', self.flush)

    def test_identity_is_not_just_the_item_number(self):
        # «4.» ничего не говорит о пункте: у длинной ячейки берётся
        # вводная фраза до первого подпункта.
        identity = self.row_identity(
            ["4.", "Обеспечение заявки на участие в закупке возвращается: "
                   "а) в течение 5 (пяти) рабочих дней - всем участникам; "
                   "д) в течение 5 (пяти) рабочих дней - победителю закупки;"]
        )
        self.assertEqual(
            identity, "4. | Обеспечение заявки на участие в закупке возвращается:"
        )

    def test_short_cell_with_the_answer_is_kept(self):
        # Стр. 29: способ закупки — отдельная короткая ячейка.
        identity = self.row_identity([
            "2. Закупка работ (услуг): - научно-исследовательских, "
            "проектно-изыскательские, опытно-конструкторских или технологических;",
            "запрос предложений/ конкурс",
        ])
        self.assertIn("запрос предложений/ конкурс", identity)
        self.assertTrue(identity.startswith("2. Закупка работ (услуг):"))

    def test_long_cell_without_subitems_is_cut_by_limit(self):
        identity = self.row_identity(["1.", "слово " * 100])
        self.assertLessEqual(len(identity), 130)

    def test_every_part_gets_the_prefix(self):
        # Привязка нужна и первому куску: на стр. 369 он единственный, и
        # без неё из чанка пропадали слова «обеспечение заявки» — ответ про
        # срок возврата обеспечения падал с 1-го места на 23-е.
        self.assertIn("if prefix:", self.flush)
        self.assertNotIn("if part_index and prefix:", self.flush)

    def test_long_row_is_split_evenly(self):
        # Жадная нарезка оставляла последнему куску огрызок
        # («д) … победителю закупки»); ровная оставляет хвост с перечнем.
        self.assertIn("_balanced_split", self.flush)

    def test_breadcrumb_is_reserved_for_long_rows_too(self):
        # Иначе _emit обрежет тело и срежет хвост строки вместе с ответом.
        self.assertIn("self._breadcrumb(meta, page, page)", self.flush)

    def test_long_row_budget_does_not_shadow_table_budget(self):
        # `budget` ниже по коду — бюджет строк таблицы. Если ветка
        # «портянки» перезапишет его своим (меньшим) значением, все
        # следующие строки таблицы поедут в отдельные чанки.
        self.assertIn("part_budget", self.flush)
        self.assertNotIn("budget = max(80, self.max_child_tokens", self.flush)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class BalancedSplitTests(unittest.TestCase):
    """Ровная нарезка «портянки»: последний кусок не должен быть огрызком."""

    def setUp(self):
        namespace = load_methods("_hard_split", "_balanced_split")
        namespace["split_words"] = load_functions("split_words")["split_words"]

        class Stub:
            count_tokens = staticmethod(lambda text: max(1, len(text) // 4))
            _hard_split = namespace["_hard_split"]
            _balanced_split = namespace["_balanced_split"]

        self.stub = Stub()

    def test_short_text_is_a_single_part(self):
        self.assertEqual(
            self.stub._balanced_split("короткая строка таблицы", 100),
            ["короткая строка таблицы"],
        )

    def test_parts_fit_the_limit(self):
        text = " ".join(f"Подпункт {i} описывает условие закупки;" for i in range(12))
        parts = self.stub._balanced_split(text, 40)

        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(self.stub.count_tokens(part), 40)

    def test_tail_is_not_orphaned(self):
        text = " ".join(f"Подпункт {i} описывает условие закупки;" for i in range(12))
        parts = self.stub._balanced_split(text, 40)

        # Огрызок в конце — это ровно случай «д) … победителю закупки»:
        # он уезжал в отдельный чанк без привязки к пункту.
        self.assertGreaterEqual(self.stub.count_tokens(parts[-1]), 20)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class CellJoinTests(unittest.TestCase):
    """Перенос слова внутри ячейки ломал поиск по составным терминам."""

    def setUp(self):
        self.join = load_functions("join_cells")["join_cells"]

    def test_cells_are_joined_with_separator(self):
        self.assertEqual(self.join(["1.", "Двутавр"]), "1. | Двутавр")

    def test_hyphen_break_is_glued(self):
        # Docling переносит часть слова: «опытно- конструкторских». Вопрос
        # «при закупке опытно-конструкторских работ» такой чанк не находил.
        self.assertEqual(
            self.join(["опытно- конструкторских или технологических"]),
            "опытно-конструкторских или технологических",
        )

    def test_list_dashes_are_kept(self):
        row = ["2. Закупка работ (услуг):", "- по разработке дизайна"]
        self.assertEqual(self.join(row), "2. Закупка работ (услуг): | - по разработке дизайна")

    def test_dash_between_words_with_spaces_is_kept(self):
        # «закупки - победителю»: дефис отделён пробелами, это не перенос.
        self.assertEqual(self.join(["закупки - победителю"]), "закупки - победителю")


if __name__ == "__main__":
    unittest.main()
