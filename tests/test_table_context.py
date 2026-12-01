"""Табличные чанки: подраздел в breadcrumb, вводная фраза, parent.

Три дефекта, каждый из которых сам по себе приводил к ответу «в документации
этого нет» на вопрос, ответ на который в документе есть.

* **Нет ``parent_id``.** Ретривер ищет parent по значению ``parent_id`` в
  payload, а ``_handle_table`` писал только ``parent_key``. В итоге 55 %
  child-чанков (2953 из 5383) не имели parent вовсе, и ``expand_parents``
  для таблиц не работал — на стр. 369 модель не видела перечень «а) … д)»
  целиком, хотя ответ про срок возврата стоит именно в нём.
* **Нет вводной фразы.** «4.5. Обеспечение заявки на участие в закупке
  возвращается:» стоит отдельным абзацем выше таблицы. В нарезанных кусках
  таблицы его нет, поэтому кусок «д) в течение 5 (пяти) рабочих дней …
  победителю закупки» повисает без указания, к чему относится.
* **Нет подраздела.** «3.3.3. Достаточное количество источников информации -
  3 (три) и более» лежит внутри ячейки, Docling не помечает его
  ``section_header``. В breadcrumb его не было, и в тексте чанка не
  встречалось ни «НМЦ», ни «цены», ни «мелкой закупки» — на вопрос «какое
  достаточное количество источников ценовой информации» поиск уходил в
  Приложение 8 и Приложение 14.

Компонент не импортируется на хосте (нужен ``lfx``), поэтому функции и методы
достаём из исходника через AST.
"""

from __future__ import annotations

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

# Строка Приложения 12, в которой лежит ответ по «источникам информации».
ROW_423 = (
    "в) информация с сайтов в информационно-телекоммуникационной сети "
    "Интернет, счета, прейскурантные, каталожные цены изготовителей "
    "(поставщиков), публикуемые ими в печатном или электронном виде в "
    "собственных или сборных прейскурантах, каталогах, бюллетенях, "
    "специализированных журналах, официальных сайтах, а также других "
    "печатных и интернет-изданиях; г) официальные сайты. 3.3.3. Достаточное "
    "количество источников информации - 3 (три) и более."
)


def load_functions(*names: str) -> dict:
    """Достаёт модульные функции и константы, не импортируя компонент."""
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
            node.decorator_list = []
            picked.append(node)
    missing = set(names) - {node.name for node in picked}
    if missing:
        raise AssertionError(f"в {PARSER.name} нет методов: {sorted(missing)}")

    # Метод может использовать константы модуля (``RE_INLINE_SUBITEM``),
    # поэтому берём их вместе с методами.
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


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class TableHeadingTests(unittest.TestCase):
    def setUp(self):
        self.heading = load_functions("table_heading")["table_heading"]

    def test_finds_numbered_heading_inside_cell(self):
        self.assertEqual(
            self.heading(ROW_423),
            "3.3.3. Достаточное количество источников информации",
        )

    def test_finds_heading_at_the_start(self):
        text = "4.5. Обеспечение заявки на участие в закупке возвращается:"

        self.assertEqual(
            self.heading(text),
            "4.5. Обеспечение заявки на участие в закупке возвращается",
        )

    def test_okpd_codes_are_not_headings(self):
        # Приложение 9: «26.40.3 | Аппаратура для записи…» — это код ОКПД2.
        text = ("9) | Оборудование компьютерное | 26.40.3 | Аппаратура для "
                "записи и воспроизведения звука")

        self.assertEqual(self.heading(text), "")

    def test_short_title_is_rejected(self):
        self.assertEqual(self.heading("3.3.3. Да."), "")

    def test_text_without_numbered_heading(self):
        self.assertEqual(self.heading("Вид продукции | до 10 | свыше 20"), "")

    def test_empty_text(self):
        self.assertEqual(self.heading(""), "")


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class TableLeadTests(unittest.TestCase):
    def setUp(self):
        self.method = load_methods("_table_lead")["_table_lead"]

    def _lead(self, clause=None, loose=None):
        holder = type("H", (), {})()
        holder._clause = clause
        holder._loose = loose or []
        return self.method(holder)

    def test_takes_intro_from_current_clause(self):
        clause = {
            "parts": ["4.5. Обеспечение заявки на участие в закупке возвращается:"]
        }

        self.assertEqual(
            self._lead(clause=clause),
            "4.5. Обеспечение заявки на участие в закупке возвращается:",
        )

    def test_cuts_before_first_subitem(self):
        clause = {
            "parts": [
                "4. Обеспечение заявки на участие в закупке возвращается: "
                "а) в течение 5 дней - участнику; б) в течение 10 дней - всем."
            ]
        }

        self.assertEqual(
            self._lead(clause=clause),
            "4. Обеспечение заявки на участие в закупке возвращается:",
        )

    def test_falls_back_to_loose_text(self):
        self.assertEqual(
            self._lead(loose=["Условия применения таблицы описаны ниже:"]),
            "Условия применения таблицы описаны ниже:",
        )

    def test_too_short_text_is_skipped(self):
        # «См. ниже» — не вводная фраза, а огрызок.
        self.assertEqual(self._lead(clause={"parts": ["См. ниже"]}), "")

    def test_nothing_before_table(self):
        self.assertEqual(self._lead(), "")

    def test_limit_is_respected(self):
        clause = {"parts": ["Очень длинная вводная фраза " * 20]}

        self.assertLessEqual(len(self._lead(clause=clause)), 160)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class RowIdentityIntroTests(unittest.TestCase):
    """Привязка строки должна нести вводную фразу, а не предыдущий абзац."""

    # Реальная строка стр. 369 (Приложение 12): ответ про срок возврата
    # обеспечения стоит в перечне «а) … д)», а вводная фраза — в середине
    # длинной ячейки, дальше первых 120 символов.
    ROW = [
        "4.",
        "Обеспечение заявки на участие в закупке",
        "г) независимая гарантия должна быть выдана гарантом, отвечающим "
        "требованиям, указанным в извещении о проведении закупки.",
        "Документы, подтверждающие факт предоставления обеспечения заявки на "
        "участие в закупке, предоставляются в составе заявки не позднее "
        "окончания срока подачи заявок на участие в закупке. 4.5. "
        "Обеспечение заявки на участие в закупке возвращается: а) в течение "
        "5 (пяти) рабочих дней - участнику; д) в течение 5 (пяти) рабочих "
        "дней со дня заключения договора с победителем закупки - победителю "
        "закупки;",
    ]

    def setUp(self):
        namespace = load_functions("row_identity", "inline_intro")
        self.row_identity = namespace["row_identity"]
        self.inline_intro = namespace["inline_intro"]

    def test_identity_keeps_the_intro_phrase(self):
        identity = self.row_identity(self.ROW)

        self.assertIn("возвращается", identity)

    def test_identity_does_not_start_from_previous_paragraph(self):
        # «Документы, подтверждающие факт предоставления…» — предыдущий
        # абзац той же ячейки; привязкой он быть не должен.
        identity = self.row_identity(self.ROW)

        self.assertNotIn("Документы, подтверждающие", identity)

    def test_identity_stays_short(self):
        # Привязка повторяется в каждом куске строки — она не должна
        # занимать весь бюджет чанка.
        self.assertLessEqual(len(self.row_identity(self.ROW)), 320)

    def test_intro_returns_empty_without_numbered_phrase(self):
        text = "просто текст без номера подпункта и двоеточия"

        self.assertEqual(self.inline_intro(text, len(text)), "")

    def test_intro_takes_the_last_phrase_before_the_list(self):
        text = (
            "1.1. Первый подраздел: текст. "
            "4.5. Обеспечение заявки на участие в закупке возвращается: а) раз;"
        )
        before = text.index(" а) ")

        self.assertEqual(
            self.inline_intro(text, before),
            "4.5. Обеспечение заявки на участие в закупке возвращается:",
        )


if __name__ == "__main__":
    unittest.main()