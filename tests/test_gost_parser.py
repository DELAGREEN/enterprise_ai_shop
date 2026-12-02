"""ГОСТ-парсер: шапка таблицы терялась целиком.

Таблица сортамента ГОСТ 8239-89 в коллекции выглядела так::

    Таблица 1

    | 10 | 100 | 55 | 4,5 | 7,2 | 7,0 | 2,5 | 12,0 | 9,46 | ...

Ни одного названия столбца. Причина — ``df.to_markdown(index=False,
headers=[])``: пустой список в pandas означает «шапку не печатать», а
Docling кладёт шапку именно в ``df.columns``. Вопрос «какая масса 1 м у
двутавра 30» по такому чанку не решается: 30, 39,0 — это номер, высота,
ширина или масса?

Вторая ошибка того же места::

    if not header_end:
        header_end = 1

``header_end = 0`` — законное значение («шапки внутри данных нет»), но
ложное в булевом смысле, поэтому первая строка данных объявлялась шапкой
и повторялась заголовком в каждом куске таблицы.

pandas на хосте нет, поэтому чистые функции достаём из исходника через
AST, а для зависящих от pandas мест держим проверку исходника.
"""

import ast
import re
import unittest
from pathlib import Path

PARSER = (
    Path(__file__).resolve().parent.parent
    / "langflow_components"
    / "parsers"
    / "gost"
    / "universal_gost_parser.py"
)


def load_methods(*names: str) -> dict:
    """Достаёт методы компонента, не импортируя его (нужен lfx)."""
    source = PARSER.read_text(encoding="utf-8")
    tree = ast.parse(source)
    picked = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in names:
            # staticmethod-обёртка не нужна: методы вызываем как функции.
            node.decorator_list = []
            picked.append(node)
    missing = set(names) - {node.name for node in picked}
    if missing:
        raise AssertionError(f"в {PARSER.name} нет методов: {sorted(missing)}")

    namespace: dict = {"re": re}
    module = ast.Module(body=picked, type_ignores=[])
    exec(compile(module, str(PARSER), "exec"), namespace)  # noqa: S102
    return namespace


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class ColumnNameTests(unittest.TestCase):
    def setUp(self):
        self.clean = load_methods("_clean_column_name")["_clean_column_name"]

    def test_docling_dots_become_spaces(self):
        # Docling заменяет перенос строки в шапке точкой.
        self.assertEqual(self.clean("Размеры.h..мм"), "Размеры h мм")

    def test_trailing_junk_is_stripped(self):
        self.assertEqual(self.clean("Масса 1 м,."), "Масса 1 м,")

    def test_plain_name_untouched(self):
        self.assertEqual(self.clean("Номер двутавра"), "Номер двутавра")

    def test_none_is_empty(self):
        self.assertEqual(self.clean(None), "")

    def test_caption_prefix_is_stripped(self):
        # В таблицах с многоуровневой шапкой Docling склеивает подпись с
        # названием колонки; подпись уже стоит в начале чанка.
        self.assertEqual(
            self.clean("Таблица 2 мм показатель качества"), "мм показатель качества"
        )


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class RowFactsTests(unittest.TestCase):
    """Факты по строкам: замер без них давал hit@1 2/6 на вопросах про значения.

    pandas на хосте нет, поэтому проверяем устройство: что вход объявлен,
    что метод вызывается из _make_table_chunks и что строка-подпись не
    становится ключом.
    """

    def setUp(self):
        self.source = PARSER.read_text(encoding="utf-8")

    def method_source(self, name: str) -> str:
        tree = ast.parse(self.source)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(self.source, node) or ""
        raise AssertionError(f"в {PARSER.name} нет метода {name}")

    def test_input_is_declared(self):
        self.assertIn('name="row_facts"', self.source)

    def test_facts_are_appended_to_table_chunks(self):
        body = self.method_source("_make_table_chunks")
        self.assertIn("_table_parts", body)
        self.assertIn("_facts_for_table", body)

    def test_caption_rows_are_not_used_as_keys(self):
        body = self.method_source("_row_facts")
        self.assertIn('startswith(("таблица", "продолжение", "примечан"))', body)

    def test_caption_is_not_repeated(self):
        body = self.method_source("_row_facts")
        self.assertIn("if caption and caption.lower() not in head.lower():", body)

    def test_long_first_cell_is_not_a_key(self):
        body = self.method_source("_row_facts")
        self.assertIn("len(ident) > 30", body)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class DimensionHintTests(unittest.TestCase):
    """«Размеры h мм = 400» модель не считала высотой.

    На вопрос «какая высота у двутавра 40» она отвечала «нет данных»,
    хотя строка с ответом стояла на первом месте поиска. После пояснения
    в названии («Размеры h мм (высота) = 400») ответ стал верным.
    """

    def setUp(self):
        source = PARSER.read_text(encoding="utf-8")
        tree = ast.parse(source)
        hints = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if getattr(target, "id", "") == "DIMENSION_HINTS":
                        hints = ast.literal_eval(node.value)
        self.assertTrue(hints, "в парсере нет DIMENSION_HINTS")

        namespace: dict = {"re": re}
        picked = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_fact_name"
        ]
        for node in picked:
            node.decorator_list = []
        exec(  # noqa: S102
            compile(ast.Module(body=picked, type_ignores=[]), str(PARSER), "exec"),
            namespace,
        )
        self.fake = type("T", (), {"DIMENSION_HINTS": hints})()
        self.name = namespace["_fact_name"]

    def test_height_letter_is_explained(self):
        self.assertEqual(self.name(self.fake, "Размеры h мм"), "Размеры h мм (высота)")

    def test_cyrillic_b_from_docling_is_explained(self):
        # Docling читает латинскую b как кириллическую Ь.
        self.assertEqual(
            self.name(self.fake, "Размеры Ь мм"), "Размеры Ь мм (ширина полки)"
        )

    def test_explained_name_is_not_explained_twice(self):
        self.assertEqual(self.name(self.fake, "Высота h, мм"), "Высота h, мм")

    def test_long_name_is_left_alone(self):
        long_name = "Справочные значения для осей X--X W fr x> СМ 4"
        self.assertEqual(self.name(self.fake, long_name), long_name)

    def test_name_without_letters_is_untouched(self):
        self.assertEqual(self.name(self.fake, "Масса 1 м,"), "Масса 1 м,")


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class CompactColumnsTests(unittest.TestCase):
    def setUp(self):
        self.compact = load_methods("_compact_columns")["_compact_columns"]

    def test_short_names_survive(self):
        names = ["h", "b", "s"]
        self.assertEqual(self.compact(names, 16), names)

    def test_long_names_are_cut(self):
        out = self.compact(["Справочные значения для осей X--X 4 см 3"], 16)
        self.assertEqual(len(out[0]), 17)
        self.assertTrue(out[0].endswith("…"))

    def test_identical_after_cut_are_numbered(self):
        # В шапке ГОСТа четыре столбца «Справочные значения для осей…»:
        # без номеров модель не отличит ось X от оси Y.
        names = [
            "Справочные значения для осей X--X 4 см 3",
            "Справочные значения для осей X--X W fr",
            "Справочные значения для осей Y-Y 4 см 3",
        ]
        out = self.compact(names, 16)
        self.assertEqual(len(set(out)), 3, out)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class MarkdownHeaderRegressionTests(unittest.TestCase):
    """Места, где нужен pandas, проверяем по исходнику."""

    def setUp(self):
        self.source = PARSER.read_text(encoding="utf-8")

    def test_markdown_is_not_rendered_without_header(self):
        # Ищем именно вызов to_markdown(headers=[]): в docstring метода
        # прежняя ошибка описана словами, и проверка по тексту файла
        # срабатывала бы на описание, а не на код.
        tree = ast.parse(self.method_source("_df_to_markdown"))
        calls = [
            node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and getattr(node.func, "attr", "") == "to_markdown"
        ]
        self.assertTrue(calls, "в _df_to_markdown нет вызова to_markdown")
        for call in calls:
            for kw in call.keywords:
                if kw.arg != "headers":
                    continue
                empty = isinstance(kw.value, ast.List) and not kw.value.elts
                self.assertFalse(empty, "headers=[] печатает таблицу без шапки")

    def method_source(self, name: str) -> str:
        source = self.source
        tree = ast.parse(source)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(source, node) or ""
        raise AssertionError(f"в {PARSER.name} нет метода {name}")

    def test_column_names_are_passed_to_markdown(self):
        self.assertIn("to_markdown(index=False, headers=list(columns))", self.source)

    def test_zero_header_end_is_not_treated_as_missing(self):
        self.assertIn("if header_end is None:", self.source)
        self.assertNotIn("if not header_end:", self.source)

    def test_columns_from_docling_are_used(self):
        self.assertIn("_clean_column_name", self.source)
        self.assertIn("columns = [self._clean_column_name(c) for c in df.columns]",
                      self.source)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class PageMetadataTests(unittest.TestCase):
    def setUp(self):
        self.source = PARSER.read_text(encoding="utf-8")

    def test_text_chunks_carry_pages(self):
        self.assertIn('"page_from": page_from, "page_to": page_to', self.source)

    def test_table_chunks_carry_page(self):
        self.assertIn('"page_from": page, "page_to": page', self.source)

    def test_paragraphs_keep_page(self):
        self.assertIn("paragraphs.append((item.text.strip(), self._page_of(item)))",
                      self.source)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class ChunkIndexTests(unittest.TestCase):
    """Без chunk_index точки схлопывались по point id.

    Ингест строит id как ``uuid5(filename::chunk_index::text[:300])``.
    Табличные чанки и ``row_fact`` номера не получали вовсе, а текстовые
    считали его локально — после каждой таблицы счёт начинался заново.
    У таблиц с длинной шапкой первые 300 символов у всех частей совпадают,
    поэтому id тоже: 161 чанк превращался в 156 точек, 5 терялись молча.
    """

    def setUp(self):
        self.source = PARSER.read_text(encoding="utf-8")

    def method_source(self, name: str) -> str:
        tree = ast.parse(self.source)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == name:
                return ast.get_source_segment(self.source, node) or ""
        raise AssertionError(f"в {PARSER.name} нет метода {name}")

    def test_counter_is_shared_and_reset_per_file(self):
        self.assertIn("def _next_index", self.source)
        body = self.method_source("_parse_single")
        self.assertIn("self._seq = 0", body)

    def test_text_chunks_use_the_shared_counter(self):
        body = self.method_source("_make_text_chunks")
        self.assertIn("self._next_index()", body)
        self.assertNotIn("chunk_idx += 1", body)

    def test_table_chunks_get_index(self):
        body = self.method_source("_make_table_chunks")
        self.assertIn('item.data["chunk_index"] = self._next_index()', body)

    def test_next_index_is_unique(self):
        namespace: dict = {}
        picked = [
            node for node in ast.walk(ast.parse(self.source))
            if isinstance(node, ast.FunctionDef) and node.name == "_next_index"
        ]
        for node in picked:
            node.decorator_list = []
        exec(  # noqa: S102
            compile(ast.Module(body=picked, type_ignores=[]), str(PARSER), "exec"),
            namespace,
        )
        obj = type("T", (), {"_seq": 0})()
        values = [namespace["_next_index"](obj) for _ in range(5)]
        self.assertEqual(values, [0, 1, 2, 3, 4])


def load_constants(*names: str) -> dict:
    """Достаёт константы класса (регулярки, пороги), не импортируя модуль."""
    source = PARSER.read_text(encoding="utf-8")
    tree = ast.parse(source)
    found: dict = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name) and target.id in names:
                found[target.id] = eval(  # noqa: S307
                    compile(ast.Expression(node.value), str(PARSER), "eval"),
                    {"re": re},
                )
    missing = set(names) - set(found)
    if missing:
        raise AssertionError(f"в {PARSER.name} нет констант: {sorted(missing)}")
    return found


class _BBox:
    def __init__(self, l, t, r, b):
        self.l, self.t, self.r, self.b = l, t, r, b


class _Prov:
    def __init__(self, page_no, bbox):
        self.page_no = page_no
        self.bbox = bbox


class _Item:
    def __init__(self, prov):
        self.prov = prov


class _Page:
    def __init__(self, width, height):
        self.size = type("S", (), {"width": width, "height": height})()


class _Doc:
    def __init__(self, pages):
        self.pages = pages


class _Chunk:
    """Минимальный Data: у настоящего есть text и data."""

    def __init__(self, text, page):
        self.text = text
        self.data = {"page_from": page}


class _Stub:
    """Подставной компонент: нужны log, регулярка и приёмник картинок."""

    def __init__(self, regex):
        self.RE_TITLE_PAGE = regex
        self.logged: list[str] = []
        self.uploads = 0

    def log(self, message, *args):
        self.logged.append(message)

    def _upload_image(self, data, mime, caption, filename, page, width, height):
        # Настоящий метод ходит по HTTP в приложение; здесь фиксируем факт
        # вызова, чтобы тест мог проверить, что отсеянная картинка не ушла.
        self.uploads += 1
        return {"url": "/media/abc", "sha": "abc", "stored": True}


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class PageAreaRatioTests(unittest.TestCase):
    """Скан страницы целиком отличается от схемы по площади провенанса.

    Замер по ГОСТам 8239-89 и 5781-82: настоящие схемы занимают 1–23 %
    страницы. Скан титула занимает её всю, и его картинка весит сотни
    килобайт, не добавляя ничего к текстовому слою.
    """

    def setUp(self):
        self.ratio = load_methods("_page_area_ratio")["_page_area_ratio"]
        self.doc = _Doc({1: _Page(595.0, 842.0)})

    def test_full_page_scan_is_about_one(self):
        item = _Item([_Prov(1, _BBox(0, 842, 595, 0))])
        self.assertAlmostEqual(self.ratio(item, self.doc), 1.0, places=2)

    def test_scheme_is_small(self):
        # Реальная схема из ГОСТ 8239-89: 139×184 на странице A4.
        item = _Item([_Prov(1, _BBox(10, 700, 149, 516))])
        self.assertAlmostEqual(self.ratio(item, self.doc), 0.051, places=2)

    def test_negative_height_still_positive(self):
        # В этой версии Docling b < t: модуль обязателен, иначе выйдет минус
        # и любая картинка пройдёт как «маленькая».
        item = _Item([_Prov(1, _BBox(10, 184, 149, 0))])
        self.assertGreater(self.ratio(item, self.doc), 0.0)

    def test_without_provenance_is_zero(self):
        self.assertEqual(self.ratio(_Item([]), self.doc), 0.0)

    def test_unknown_page_is_zero(self):
        item = _Item([_Prov(99, _BBox(0, 842, 595, 0))])
        self.assertEqual(self.ratio(item, self.doc), 0.0)


@unittest.skipUnless(PARSER.is_file(), "компонент недоступен")
class ImageFilterTests(unittest.TestCase):
    """Титул из DOCX приходит без номера страницы — ловим по тексту рядом."""

    def setUp(self):
        self.attach = load_methods("_attach_images")["_attach_images"]
        self.consts = load_constants("RE_TITLE_PAGE")
        self.stub = _Stub(self.consts["RE_TITLE_PAGE"])

    def _picture(self, page):
        return {"raw": b"x" * 10, "mime": "image/jpeg", "page": page,
                "caption": "", "width": 1196, "height": 1392}

    def test_title_scan_without_page_is_skipped(self):
        chunk = _Chunk(
            "УДК 621.822.5-213\tГруппа ПО\nГОСУДАРСТВЕННЫЙ СТАНДАРТ СОЮЗА ССР",
            page=None,
        )
        out = self.attach(self.stub, [chunk], [self._picture(None)])
        self.assertNotIn("image_url", out[0].data)
        self.assertNotIn("/media/abc", out[0].text)
        # Главное: отсеянная картинка не должна уходить в приложение —
        # иначе в media_objects остаются записи без ссылок.
        self.assertEqual(self.stub.uploads, 0)

    def test_real_scheme_without_page_is_kept(self):
        chunk = _Chunk("1 Настоящий стандарт распространяется на корпуса", page=None)
        out = self.attach(self.stub, [chunk], [self._picture(None)])
        self.assertIn("/media/abc", out[0].text)
        self.assertEqual(out[0].data["image_url"], "/media/abc")
        self.assertEqual(self.stub.uploads, 1)

    def test_page_picture_is_not_filtered_by_text(self):
        # У картинок с номером страницы отсечку делает _prepare_image,
        # поэтому текстовый фильтр к ним не применяется.
        chunk = _Chunk("УДК 621.822.5-213", page=4)
        out = self.attach(self.stub, [chunk], [self._picture(4)])
        self.assertIn("/media/abc", out[0].text)
        self.assertEqual(self.stub.uploads, 1)

    def test_prepare_image_has_both_guards(self):
        body = load_methods("_prepare_image")["_prepare_image"]
        self.assertIn("MIN_IMAGE_SIDE", body.__code__.co_names)
        self.assertIn("FULL_PAGE_RATIO", body.__code__.co_names)
        self.assertIn("_page_area_ratio", body.__code__.co_names)


if __name__ == "__main__":
    unittest.main()
