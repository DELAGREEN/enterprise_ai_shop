"""Широкие таблицы: значение столбца должно стоять рядом с названием столбца.

Стр. 29 ЕОСЗ — таблица «Вид продукции | до 10 | свыше 10 до 20 | свыше 20».
Строка «2. Закупка работ (услуг): …» содержит страницу перечня работ и
короткую ячейку «запрос предложений/ конкурс». После склейки строки в текст
связь «значение → столбец» пропадает: рядом со способом закупки нет ни
одного «млн». На вопрос «какие способы применимы при закупке ОКР на 5 млн и
более» модель отвечала «в документации этого нет», хотя ответ в чанке был.

``row_facts`` перечисляет короткие ячейки вместе с их столбцами. Тест держит
два свойства: пары строятся по шапке, а длинные ячейки (описание предмета
закупки) в пары не попадают — иначе строка раздувается на всю страницу.

Компонент не импортируется на хосте (нужен ``lfx``), поэтому функцию достаём
из исходника через AST.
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

HEADER = [
    "Вид продукции",
    "Плановая стоимость закупки, млн руб. с НДС / до 10 включительно",
    "свыше 10 до 20 включительно",
    "свыше 20",
]
WORKS = (
    "2. Закупка работ (услуг): - научно-исследовательских, "
    "проектно-изыскательские , опытно-конструкторских или технологических; "
    "- по проведению опытов и экспериментов; - образовательных, "
    "информационных, консультационных, аудиторских, юридических и "
    "транспортно-экспедиторских; - услуги по авторскому надзору."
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


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class RowFactsTests(unittest.TestCase):
    def setUp(self):
        self.row_facts = load_functions("row_facts")["row_facts"]

    def test_short_cells_are_labelled_with_their_column(self):
        row = [WORKS, "запрос предложений/ конкурс", "", "конкурс"]

        facts = self.row_facts(row, HEADER)

        self.assertIn("до 10 включительно: запрос предложений/ конкурс", facts)
        self.assertIn("свыше 20: конкурс", facts)

    def test_long_description_is_not_a_fact(self):
        row = [WORKS, "запрос предложений/ конкурс"]

        facts = self.row_facts(row, HEADER)

        # Перечень работ — это привязка (row_identity), а не значение.
        self.assertNotIn("научно-исследовательских", facts)
        self.assertNotIn("Вид продукции", facts)

    def test_merged_cell_repeats_under_every_column_it_covers(self):
        # Объединённая ячейка раскрыта сеткой: одно значение на три столбца.
        row = [WORKS, "запрос предложений/ конкурс",
               "запрос предложений/ конкурс", "запрос предложений/ конкурс"]

        facts = self.row_facts(row, HEADER)

        self.assertIn("свыше 20: запрос предложений/ конкурс", facts)
        self.assertEqual(facts.count("запрос предложений/ конкурс"), 3)

    def test_value_equal_to_its_header_is_skipped(self):
        # Docling повторяет название столбца в ячейке — это не значение.
        self.assertEqual(self.row_facts(["конкурс"], ["конкурс"]), "")

    def test_placeholder_values_are_not_facts(self):
        # Бланк Приложения 12: «№ | 2», «Действия при недостижении
        # результата | __» — это не значения, а заполнитель.
        row = [WORKS, "2", "__", "Ценовой анализ"]

        self.assertEqual(self.row_facts(row, HEADER[:4]).count("№"), 0)

    def test_narrow_row_without_description_gives_nothing(self):
        # Короткая строка: шапка и так стоит над ней, пары не нужны.
        self.assertEqual(
            self.row_facts(["конкурс", "запрос котировок"], ["до 10", "свыше 20"]),
            "",
        )

    def test_row_without_header_gives_nothing(self):
        self.assertEqual(self.row_facts([WORKS, "конкурс"], []), "")

    def test_empty_and_padded_cells_are_ignored(self):
        row = [WORKS, "", "  ", "конкурс"]

        facts = self.row_facts(row, ["", "до 10", "свыше 10 до 20", "свыше 20"])

        self.assertEqual(facts, "свыше 20: конкурс")


if __name__ == "__main__":
    unittest.main()