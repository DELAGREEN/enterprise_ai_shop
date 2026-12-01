"""Структурный парсер нормативных документов для Langflow (варианты B + C).

Компонент принимает файл из «Read File», разбирает PDF через Docling
(layout + TableFormer, без OCR) и отдаёт список ``Data``, который без
доработок принимает «Qdrant Hybrid Ingest».

Прогресс. Пока идёт разбор, компонент отправляет его в enterprise_ai_shop
(``progress_url`` из tweaks). Источник данных — ``progress_callback`` самого
Docling: событие ``PageCompletedProgress`` содержит ``completed_pages`` и
``total_pages``, поэтому видно «страница 240 из 673», а не просто «running».
Отправка троттлится и никогда не роняет разбор.

Почему не «нарезать по 500 токенов» — проверено на Едином отраслевом
стандарте закупок (673 стр., 84 % объёма — приложения):

* номера пунктов лежат в ``item.orig``; в ``item.text`` Docling их выбрасывает
  («1.1. не применяются…» -> «не применяются…»), а без номера невозможна
  цитата «п. 2.1»;
* иерархия восстанавливается по ``section_header``: ГЛАВА / Статья /
  Приложение / Раздел / подзаголовок;
* таблицы собираются из ``table_cells`` с раскрытием ``row_span`` /
  ``col_span`` (в Приложении 9 ячейка «Оборудование компьютерное…»
  растянута на 12 строк — без раскрытия коды ОКПД2 остаются без названия);
* сноски под таблицей приходят отдельными ``footnote`` на той же странице и
  содержат условие применения («запрос котировок, если НМЦ ≤ 10 млн руб.»),
  поэтому они приклеиваются к таблице и повторяются в каждом её чанке;
* каждый чанк несёт breadcrumbs, номер пункта и печатную страницу, чтобы
  ответ мог цитировать «Приложение 12, п. 2.1, стр. 366».

Child-чанк — 250–400 токенов (то, что эмбеддится), parent-чанк — статья или
группа пунктов до 1800 токенов (то, что уходит в LLM при expand-to-parent).
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid

from lfx.custom.custom_component.component import Component
from lfx.io import BoolInput, HandleInput, IntInput, Output, StrInput
from langflow.schema import Data

# ---------------------------------------------------------------- разметка ---

RE_PAGE_NUMBER = re.compile(r"^\s*\d{1,3}\s*$")
RE_CHAPTER = re.compile(r"^\s*ГЛАВА\s+(\d+)\s*[.:]?\s*(.*)$", re.IGNORECASE)
RE_ARTICLE = re.compile(r"^\s*Статья\s+(\d+(?:\.\d+)*)\s*[.:]?\s*(.*)$", re.IGNORECASE)
RE_RAZDEL = re.compile(r"^\s*Раздел\s+(\d+)\s*[.:]?\s*(.*)$", re.IGNORECASE)

# «Приложение 9 к Единому отраслевому стандарту…» — колонтитул, повторяется
# на каждой странице приложения.
RE_APPENDIX_STD = re.compile(
    r"^\s*Приложение\s+(?:№\s*)?(\d+)\s+к\s+Единому\s+отраслевому", re.IGNORECASE
)
# «Приложение № 1 к Методике» — вложенное приложение внутри Приложения 8.
RE_APPENDIX_INNER = re.compile(
    r"^\s*Приложение\s+(?:№\s*)?(\d+)\s+к\s+Методике", re.IGNORECASE
)
RE_APPENDIX_BARE = re.compile(r"^\s*Приложение\s+(?:№\s*)?(\d+)\s*$", re.IGNORECASE)

# Нумерация пунктов внутри статьи/приложения.
RE_NUM_ITEM = re.compile(r"^\s*(\d+(?:\.\d+)*)\.?\s+(?=\S)")
RE_LET_ITEM = re.compile(r"^\s*([а-яё])\)\s+(?=\S)")
RE_DASH_ITEM = re.compile(r"^\s*[-\u2013\u2014]\s+(?=\S)")

RE_DATE = re.compile(r"от\s+(\d{1,2})\s+([а-яё]+)\s+(\d{4})", re.IGNORECASE)
RE_TOKEN_JOIN = re.compile(r"\s+")

MONTHS = {
    "января": 1, "февраля": 2, "марта": 3, "апреля": 4, "мая": 5, "июня": 6,
    "июля": 7, "августа": 8, "сентября": 9, "октября": 10, "ноября": 11,
    "декабря": 12,
}

# Перекрёстные ссылки: «п. 4.2.2», «статьей 2.3», «ст. 7.12», «приложении № 9».
REF_PATTERNS = (
    (re.compile(r"(?<![\w.])пп?\.\s*(\d+(?:\.\d+)*)"), "clause"),
    (re.compile(r"стать[яиеюёй]+\s+(\d+(?:\.\d+)*)", re.IGNORECASE), "article"),
    (re.compile(r"(?<![\w.])ст\.\s*(\d+(?:\.\d+)*)"), "article"),
    (re.compile(r"подраздел[а-яё]*\s+(\d+(?:\.\d+)*)"), "subsection"),
    (re.compile(r"приложени[а-яё]*\s+(?:№\s*)?(\d+)", re.IGNORECASE), "appendix"),
    (re.compile(r"глав[аеуы]\s+(\d+)", re.IGNORECASE), "chapter"),
)

LABEL_PAGE_FURNITURE = {"page_header", "page_footer", "document_index"}

# Перенос слова внутри ячейки таблицы: Docling отдаёт «опытно-
# конструкторских», «проектно- изыскательские». Для поиска это два разных
# токена: вопрос «при закупке опытно-конструкторских работ» такой чанк не
# находит — ответ лежал на 24-м месте из 37. Склеиваем только дефис с
# пробелом между буквами: «- по разработке», «закупки - победителю» и
# перечисления «а) … б)» остаются как есть.
RE_HYPHEN_BREAK = re.compile(r"(\w)-[ \u00a0]+(\w)")


def join_cells(row: list[str]) -> str:
    """Склеивает ячейки строки таблицы и убирает переносы внутри слов."""
    return " | ".join(RE_HYPHEN_BREAK.sub(r"\1-\2", cell) for cell in row)


# Начало подпункта внутри ячейки: «а) », «б) ». До него стоит вводная фраза
# пункта («Обеспечение заявки на участие в закупке возвращается:»), после —
# сам перечень.
RE_INLINE_SUBITEM = re.compile(r"(?<=\s)(?=[а-яё]\)\s)")

# Вводная фраза подпункта внутри длинной ячейки: «4.5. Обеспечение заявки на
# участие в закупке возвращается:». В Приложении 12 такая фраза стоит не в
# начале ячейки, а после предыдущего абзаца, поэтому просто «первые 120
# символов» её теряют.
RE_INLINE_INTRO = re.compile(
    r"(?<![\d.])(\d{1,2}(?:\.\d{1,3}){1,3})\.\s+([А-ЯЁ][^.;:\n]{5,200}:)"
)


def inline_intro(text: str, before: int) -> str:
    """Последняя вводная фраза подпункта в ``text[:before]``.

    На стр. 369 ячейка выглядит так::

        Документы, подтверждающие факт предоставления обеспечения заявки на
        участие в закупке, предоставляются … не позднее окончания срока
        подачи заявок. 4.5. Обеспечение заявки на участие в закупке
        возвращается: а) в течение 5 (пяти) рабочих дней - участнику; …

    Привязка к строке бралась как первые 120 символов — то есть про
    документы, а не про возврат. Кусок с пунктом «д) … победителю закупки»
    повисал без указания, к чему он относится, и модель отвечала «без
    чёткого указания» (стр. 369, вопрос про срок возврата обеспечения).

    Берём последнюю такую фразу: она ближе всего к перечню и потому
    описывает именно его. Пустая строка — вводной фразы нет.
    """
    found = ""
    for match in RE_INLINE_INTRO.finditer(text[:before]):
        found = match.group(0).strip()
    return found


def row_identity(cells: list[str], limit: int = 120) -> str:
    """Короткая привязка к строке таблицы: номер пункта и вводная фраза.

    В Приложении 12 строка — «4. | Обеспечение заявки на участие в закупке
    возвращается: а) … д) …». Первая ячейка здесь только номер, а
    содержание длиной в страницу, поэтому привязка выходила «4.» — кусок с
    пунктом «д) … победителю закупки» не находился по вопросу о сроке
    возврата обеспечения (25-е место из 26). У длинной ячейки берётся
    начало — до первого подпункта.

    На стр. 29 наоборот: длинная ячейка — перечень работ, а способ закупки
    стоит отдельной короткой ячейкой. Короткие ячейки входят в привязку
    целиком, поэтому «запрос предложений/ конкурс» остаётся на месте.
    """
    pieces: list[str] = []
    for cell in cells:
        text = (cell or "").strip()
        if not text:
            continue
        if len(text) > limit:
            cut = RE_INLINE_SUBITEM.search(text)
            # Вводную фразу ищем по всей ячейке, а не до первого «х)»:
            # в Приложении 12 ячейка начинается с «г) независимая гарантия…»,
            # то есть с подпункта ПРЕДЫДУЩЕГО пункта, и поиск до него
            # обрывался раньше, чем доходил до «4.5. … возвращается:».
            intro = inline_intro(text, len(text))
            if intro:
                text = intro
            elif cut and 20 <= cut.start() <= limit:
                # До первого подпункта — вводная фраза пункта целиком,
                # вместе с двоеточием: она и служит привязкой.
                text = text[: cut.start()].rstrip()
            else:
                text = text[:limit].rstrip(" ,;:-—")
        if text:
            pieces.append(text)
    return RE_HYPHEN_BREAK.sub(r"\1-\2", " | ".join(pieces))


# Ячейка-значение в широкой таблице короткая: «запрос предложений/ конкурс»,
# «конкурс», «свыше 20». Всё, что длиннее, — описание предмета закупки, а не
# значение столбца.
ROW_FACT_CHARS = 60


def row_facts(row: list[str], header: list[str], limit: int = ROW_FACT_CHARS) -> str:
    """Пары «столбец — значение» для коротких ячеек строки.

    На стр. 29 ЕОСЗ строка таблицы выглядит так::

        Вид продукции                | до 10 | свыше 10 до 20 | свыше 20
        2. Закупка работ (услуг):    | запрос предложений/ конкурс

    Длинная ячейка — перечень работ (страница текста), короткие — способ
    закупки. После склейки в строку «…технологических; - по проведению
    опытов… | запрос предложений/ конкурс | …» связь «это значение
    относится к этим столбцам» теряется: в тексте нет ни одного «млн», рядом
    с которым стоял бы способ закупки. На вопрос «какие способы применимы
    при закупке ОКР на 5 млн и более» модель отвечала «в документации нет»,
    хотя ответ в чанке есть.

    Поэтому для строк, которые не влезают в чанк, перечисляем короткие
    ячейки вместе с их столбцами: «до 10 включительно: запрос предложений/
    конкурс; свыше 10 до 20 включительно: запрос предложений/ конкурс».
    Значение объединённой ячейки повторяется под каждым столбцом, который
    она накрывает, — это и есть ответ на вопрос про диапазон.
    """
    facts: list[str] = []
    has_description = False
    for column, cell in enumerate(row):
        value = (cell or "").strip()
        if not value:
            continue
        if len(value) > limit:
            has_description = True
            continue
        title = (header[column] if column < len(header) else "").strip()
        if not title or title == value:
            continue
        # «__», «—», «2» — не значение, а заполнитель бланка: в парах они
        # только добавляют шум («№: 2; Действия при недостижении
        # результата: __»), и табличные чанки начинают походить друг на
        # друга сильнее, чем на свой вопрос.
        if not re.search(r"[а-яёa-z]", value, re.IGNORECASE):
            continue
        fact = f"{title}: {value}"
        if fact not in facts:
            facts.append(fact)

    # Пары нужны только там, где рядом с коротким значением стоит длинное
    # описание: в обычной таблице шапка и так над строками.
    if not has_description:
        return ""
    return "; ".join(facts)


# Заголовок подраздела внутри текста таблицы: «3.3.3. Достаточное количество
# источников информации», «4.5. Обеспечение заявки … возвращается:».
RE_TABLE_HEADING = re.compile(
    r"(?:^|(?<=[.;:]\s))(\d{1,2}(?:\.\d{1,3}){1,3})\.?\s+([А-ЯЁ][^.;:\n]{10,120})",
    re.MULTILINE,
)


def table_heading(text: str, limit: int = 120) -> str:
    """Заголовок подраздела, найденный внутри текста таблицы.

    В Приложении 12 таблицы — это «портянки»: подраздел «3.3.3. Достаточное
    количество источников информации - 3 (три) и более» стоит внутри
    ячейки, а не отдельным заголовком. Docling не помечает его
    ``section_header``, поэтому в breadcrumb он не попадал, и в тексте
    чанка не было ни «НМЦ», ни «цены», ни «мелкой закупки». На вопрос
    «какое достаточное количество источников ценовой информации» такой
    чанк не находился, хотя ответ в нём (стр. 423).

    Возвращает «3.3.3. Достаточное количество источников информации» или
    пустую строку.

    Коды ОКПД2 («26.40.3 Аппаратура для записи…», Приложение 9) — не
    подразделы, поэтому первая группа номера ограничена 20: у разделов
    ЕОСЗ она не больше 14, у кодов ОКПД начинается с 25.
    """
    for match in RE_TABLE_HEADING.finditer(text):
        number, title = match.group(1), match.group(2)
        if int(number.split(".")[0]) > 20:
            continue
        # «…источников информации - 3 (три) и более»: в breadcrumb нужен
        # заголовок подраздела, а не вся норма — она остаётся в теле чанка.
        title = re.split(r"\s[-–—]\s", title)[0]
        title = title.strip(" ,;:-—")
        if len(title) < 10:
            continue
        return f"{number}. {title}"[:limit].rstrip(" ,;:-—")
    return ""


def split_words(text: str, step_chars: int) -> list[str]:
    """Режет текст на куски ~``step_chars``, не разрывая слов.

    Для «портянок» — строк таблиц, которые сами длиннее лимита чанка.
    Резать по символам нельзя: в коллекции ЕОСЗ так появлялись обрывки
    «осуществляетс», «классификаци», «распоря» (634 чанка из 5003, 13 %).
    Такой обрывок не находится поиском и делает цитату в ответе неверной.

    Если пробела в куске нет (одно слово длиннее лимита), режем по
    символам — иначе шаг станет нулевым и цикл не закончится.
    """
    step = max(1, int(step_chars))
    length = len(text)
    parts: list[str] = []
    pos = 0

    while pos < length:
        end = min(pos + step, length)
        # Середина слова: отступаем к последнему пробелу перед границей.
        # Ищем по всему окну, а не только во второй половине: иначе на
        # тексте без пробелов у границы («слово15») кусок всё равно рвётся
        # посреди слова, а «)» уезжает в отдельный чанк.
        if end < length and not text[end - 1].isspace() and not text[end].isspace():
            cut = text.rfind(" ", pos, end)
            if cut > pos:
                end = cut

        piece = text[pos:end].strip()
        if piece:
            parts.append(piece)

        pos = end
        while pos < length and text[pos].isspace():
            pos += 1

    return parts or [text]


def fit_breadcrumb(
    bits: list[str], limit_tokens: int, count_tokens, segment_chars: int = 40
) -> str:
    """Собирает заголовок-хлебную крошку, укладываясь в лимит токенов.

    Заголовок входит в тот же бюджет, что и тело чанка. В Приложении 10
    путь «ГЛАВА 1 › РАЗДЕЛ 1 › подраздел» занимал 577 символов при лимите
    350 токенов: на тело не оставалось места, ``_trim_body_to_limit``
    возвращал пустую строку, и в индекс уходил чанк из одной шапки без
    содержания (61 такой чанк). Найти в нём ответ нельзя, но по векторам
    он похож на заголовок вопроса — то есть вытесняет полезные фрагменты.

    Режем аккуратно, сначала самое дешёвое:

    1. укорачиваем длинные названия до ``segment_chars`` — номер
       («Приложение 10», «п. 1.6») стоит в начале сегмента и уцелевает,
       теряется только хвост названия;
    2. если всё равно не влезло — выбрасываем середину пути (ГЛАВА,
       РАЗДЕЛ): они самые длинные и самые бесполезные для цитаты;
    3. в крайнем случае — по символам.
    """
    items = [bit.strip() for bit in bits if bit and bit.strip()]
    if not items:
        return ""

    def build(parts: list[str]) -> str:
        return " › ".join(parts)

    # Быстрый путь: символов меньше, чем токенов в лимите, — точно влезает
    # (в русском тексте токен всегда короче символа).
    if len(build(items)) <= limit_tokens:
        return build(items)

    result = [
        item[:segment_chars].rstrip(" .,;:") + "…" if len(item) > segment_chars else item
        for item in items
    ]

    # Середина пути: всё между «документом» и последними двумя сегментами.
    if len(result) > 3 and count_tokens(build(result)) > limit_tokens:
        middle = result[1:-2]
        while middle and count_tokens(build(result[:1] + middle + result[-2:])) > limit_tokens:
            # Выбрасываем с конца: последние сегменты точнее, а «ГЛАВА 1.
            # ОСОБЫЕ ЗАКУПОЧНЫЕ СИТУАЦИИ» для цитаты бесполезнее, чем
            # «Приложение 10».
            middle.pop()
        candidate = result[:1] + middle + result[-2:]
        if count_tokens(build(candidate)) <= limit_tokens:
            result = candidate

    text = build(result)
    # Последняя мера — по символам. Срабатывает только на патологии.
    while len(text) > 40 and count_tokens(text) > limit_tokens:
        text = text[: int(len(text) * 0.85)].rstrip()

    return text


class EoszStructureParser(Component):
    display_name = "EOSZ Structure Parser (B+C)"
    description = (
        "Структурный парсер нормативных документов: пункты, статьи, приложения, "
        "таблицы со сносками. Отдаёт child- и parent-чанки для Qdrant."
    )
    icon = "file-text"

    _converter = None
    _enc = None

    inputs = [
        HandleInput(
            name="file_input",
            display_name="File from Read File",
            input_types=["Message", "DataFrame"],
            info="Подключите выход File Path или Files компонента Read File.",
        ),
        StrInput(
            name="job_id",
            display_name="Job ID (прогресс)",
            value="",
            info=(
                "Заполняется автоматически приложением через tweaks. "
                "Пусто — прогресс никуда не отправляется, компонент работает "
                "как обычно."
            ),
        ),
        StrInput(
            name="progress_url",
            display_name="Progress URL",
            value="",
            info=(
                "Полный адрес приёмника прогресса, например "
                "http://host.docker.internal:5001/api/jobs/<id>/progress. "
                "Подставляется приложением через tweaks — вручную заполнять "
                "не нужно. host.docker.internal работает только при наличии "
                "extra_hosts: host.docker.internal:host-gateway у сервиса "
                "langflow в compose."
            ),
        ),
        StrInput(
            name="progress_token",
            display_name="Progress token",
            value="",
            info="Общий секрет для приёмника прогресса. Подставляется через tweaks.",
        ),
        IntInput(
            name="progress_interval",
            display_name="Progress interval (s)",
            value=3,
            info=(
                "Как часто отправлять прогресс. 0 — отключить. Слишком частое "
                "обновление (на каждую страницу) создаёт лишние запросы: на "
                "673 страницах это 673 POST."
            ),
        ),
        StrInput(
            name="doc_id",
            display_name="Document ID",
            value="eosz",
            info=(
                "Стабильный идентификатор документа. По нему ретривер "
                "фильтрует коллекцию, а Qdrant Doc Admin удаляет старые "
                "редакции. Для другого НПА задайте своё значение."
            ),
        ),
        StrInput(
            name="doc_title",
            display_name="Document title",
            value="Единый отраслевой стандарт закупок",
            info="Полное название — попадает в payload и в начало каждого чанка.",
        ),
        StrInput(
            name="doc_short",
            display_name="Short title",
            value="ЕОСЗ",
            info="Короткое название для breadcrumbs в тексте чанка.",
        ),
        StrInput(
            name="doc_version",
            display_name="Document version",
            value="",
            info=(
                "Версия/редакция. Пусто — определяется автоматически по дате "
                "последнего изменения на титуле (например 2020-07-17). Версия "
                "входит в chunk_index, поэтому новая редакция получает новые "
                "point id, а повторный ингест той же редакции — те же самые."
            ),
        ),
        IntInput(
            name="max_child_tokens",
            display_name="Max child tokens",
            value=350,
            info=(
                "Размер child-чанка (то, что эмбеддится и ищется). Для "
                "нормативки 250–400 — рабочий диапазон: пункт целиком, но без "
                "склейки соседних статей. Лимит считается по готовому тексту, "
                "вместе с breadcrumb."
            ),
        ),
        IntInput(
            name="max_parent_tokens",
            display_name="Max parent tokens",
            value=2000,
            info=(
                "Размер parent-чанка в токенах tiktoken. Parent не ищется "
                "вектором, но ингест его всё равно эмбеддит, поэтому реальный "
                "потолок задаёт max_parent_chars."
            ),
        ),
        IntInput(
            name="max_parent_chars",
            display_name="Max parent chars",
            value=3000,
            info=(
                "Жёсткий лимит parent в символах. Считается от двух вещей. "
                "Модель эмбеддингов: у Qwen3-Embedding-0.6B теперь "
                "max_model_len=4096 токенов, а русский юридический текст даёт "
                "~2.1 символа на токен даже на плотных таблицах — 3000 "
                "символов это ~1400 токенов, запас больше двух раз. "
                "Контекст генерации: vLLM-generate стоит на 12288 токенов, "
                "ретривер тянет 4 parent + 4 child, и при 3000 символах "
                "промпт занимает ~10k — ещё помещается. Если поднимете "
                "max_model_len у vLLM-generate, можно поднимать и это."
            ),
        ),
        IntInput(
            name="page_from",
            display_name="Page from (PDF)",
            value=0,
            info=(
                "Первая страница PDF для пакетного прогона (0 — с начала). "
                "Документ на 673 страницы не проходит в один job: запускайте "
                "пакетами по 40–60 страниц."
            ),
        ),
        IntInput(
            name="page_to",
            display_name="Page to (PDF)",
            value=0,
            info="Последняя страница пакета включительно (0 — до конца).",
        ),
        BoolInput(
            name="attach_footnotes",
            display_name="Attach footnotes",
            value=True,
            info=(
                "Приклеивать сноски страницы к таблице. Отключать только для "
                "отладки: именно в сносках лежат условия применения норм."
            ),
        ),
        BoolInput(
            name="emit_parents",
            display_name="Emit parent chunks",
            value=True,
            info=(
                "Отдавать parent-чанки (chunk_type=parent). Их не ищут "
                "вектором, их подтягивает ретривер по parent_id."
            ),
        ),
        BoolInput(
            name="extract_refs",
            display_name="Extract cross-references",
            value=True,
            info=(
                "Извлекать перекрёстные ссылки (п. 4.2.2, ст. 7.12, "
                "приложение № 9) в payload refs_raw / ref_keys — основа для "
                "1-hop расширения в ретривере."
            ),
        ),
        BoolInput(
            name="emit_tables_as_rows",
            display_name="Table chunks by rows",
            value=True,
            info=(
                "Дробить большие таблицы по строкам с повтором шапки. Если "
                "выключить, таблица сверх лимита режется как обычный текст."
            ),
        ),
    ]

    outputs = [
        Output(name="chunks", display_name="Parsed Chunks", method="parse"),
    ]

    # ------------------------------------------------------------ прогресс ---

    def _progress_enabled(self) -> bool:
        return bool(
            (getattr(self, "progress_url", "") or "").strip()
            and getattr(self, "progress_interval", 3)
            and int(getattr(self, "progress_interval", 3) or 0) > 0
        )

    def _send_progress(
        self, stage: str, done=None, total=None, message=None, force=False
    ) -> None:
        """Отправляет прогресс в enterprise_ai_shop. Никогда не бросает.

        Прогресс — вспомогательная вещь: если приложение недоступно или
        ответило ошибкой, разбор обязан продолжиться. Поэтому здесь нет
        ни одного ``raise``, только лог.

        Троттлинг: Docling зовёт колбэк на каждую страницу, а на 673
        страницах это 673 HTTP-запроса. Отправляем не чаще, чем раз в
        ``progress_interval`` секунд, плюс всегда — финальные стадии.
        """
        if not self._progress_enabled():
            return

        url = str(getattr(self, "progress_url", "")).strip()
        interval = int(getattr(self, "progress_interval", 3) or 0)

        now = time.monotonic()
        last = getattr(self, "_progress_last_sent", 0.0)
        if not force and (now - last) < interval:
            return
        self._progress_last_sent = now

        payload = {"stage": stage}
        if done is not None:
            payload["done"] = int(done)
        if total is not None:
            payload["total"] = int(total)
        if message:
            payload["message"] = str(message)[:500]

        eta = self._estimate_eta(stage, done, total, now)
        if eta is not None:
            payload["eta_seconds"] = eta

        token = str(getattr(self, "progress_token", "") or "").strip()
        headers = {"X-Progress-Token": token} if token else {}

        try:
            import httpx

            httpx.post(
                url,
                json=payload,
                headers=headers,
                timeout=httpx.Timeout(2.0, connect=1.0),
            )
        except Exception as exc:  # noqa: BLE001 - прогресс не должен ломать разбор
            self.log(f"Прогресс не отправлен ({stage}): {exc}")

    def _estimate_eta(self, stage, done, total, now: float):
        """Сколько осталось по средней скорости с начала этапа.

        Средняя, а не мгновенная: на таблицах Docling замедляется, на
        текстовых страницах ускоряется, и «осталось 12 секунд / 40 минут»
        вперемешку выглядят как баг.

        Возвращает None, если оценивать нечего: нет ``total``, сделано 0
        или прошло слишком мало времени.
        """
        if not done or not total or done >= total:
            return 0 if done and total and done >= total else None

        start = getattr(self, "_progress_stage_start", None)
        if start is None or getattr(self, "_progress_stage_name", None) != stage:
            self._progress_stage_start = now
            self._progress_stage_name = stage
            return None

        elapsed = now - start
        if elapsed < 3:
            return None

        rate = done / elapsed
        if rate <= 0:
            return None

        return max(0, min(int((total - done) / rate), 24 * 3600))

    def _make_progress_callback(self):
        """Колбэк Docling: страницы и фазы разбора.

        ``PageCompletedProgress`` даёт ``completed_pages`` и ``total_pages`` —
        ровно то, что нужно для «240 из 673».
        """
        if not self._progress_enabled():
            return None

        def callback(event) -> None:
            try:
                kind = getattr(event, "kind", None)
                if kind == "page_completed":
                    self._send_progress(
                        "parsing",
                        getattr(event, "completed_pages", None),
                        getattr(event, "total_pages", None),
                        f"разбор страниц: {getattr(event, 'page_no', '?')}",
                    )
                elif kind == "phase_started":
                    phase = str(getattr(event, "phase", "") or "")
                    if phase:
                        self._send_progress("parsing", message=f"этап: {phase}")
            except Exception:  # noqa: BLE001
                pass

        return callback


    @classmethod
    def _get_converter(cls):
        """Конвертер Docling: layout + TableFormer, OCR выключен.

        В этом документе есть текстовый слой (проверено: 1 картинка на
        673 страницы), поэтому OCR только замедляет разбор на порядок.
        """
        if cls._converter is None:
            from docling.datamodel.base_models import InputFormat
            from docling.datamodel.pipeline_options import (
                PdfPipelineOptions,
                TableFormerMode,
            )
            from docling.document_converter import DocumentConverter, PdfFormatOption

            opts = PdfPipelineOptions()
            opts.do_ocr = False
            opts.do_table_structure = True
            opts.table_structure_options.mode = TableFormerMode.ACCURATE
            opts.document_timeout = 7200

            cls._converter = DocumentConverter(
                format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)}
            )
        return cls._converter

    # -------------------------------------------------------------- токены ---

    @classmethod
    def _get_encoder(cls):
        if cls._enc is None:
            try:
                import tiktoken

                cls._enc = tiktoken.get_encoding("cl100k_base")
            except Exception:
                cls._enc = False
        return cls._enc

    @classmethod
    def count_tokens(cls, text: str) -> int:
        if not text:
            return 0
        enc = cls._get_encoder()
        if enc:
            try:
                return len(enc.encode(text))
            except Exception:
                pass
        return max(1, int(len(text) / 2.5))

    @staticmethod
    def _norm(text) -> str:
        """Схлопывает переносы строк и повторные пробелы."""
        if text is None:
            return ""
        value = str(text).replace("\u00ad", "")
        return RE_TOKEN_JOIN.sub(" ", value).strip()

    # --------------------------------------------------------------- state ---

    def _reset_state(self, meta: dict) -> None:
        self._meta = meta
        self._chunks: list[Data] = []
        self._idx = 0
        self._ctx = {
            "chapter": None,
            "chapter_no": None,
            "article": None,
            "article_no": None,
            "razdel": None,
            "appendix_no": None,
            "appendix_title": None,
            "inner_appendix_no": None,
            "subsection": None,
        }
        self._clause: dict | None = None
        self._loose: list[str] = []
        self._pending_table: dict | None = None
        self._pending_caption: str | None = None
        self._last_header: str | None = None
        self._active_parent: str | None = None
        self._table_carry: dict | None = None
        self._parents: dict[str, dict] = {}

    # ------------------------------------------------------------ разметка ---

    def _section_path(self) -> list[str]:
        """Иерархия текущего места в документе (breadcrumbs и payload)."""
        ctx = self._ctx
        path: list[str] = []
        if ctx["appendix_no"]:
            if ctx["appendix_title"]:
                path.append(f"Приложение {ctx['appendix_no']}. {ctx['appendix_title']}")
            else:
                path.append(f"Приложение {ctx['appendix_no']}")
            if ctx["inner_appendix_no"]:
                path.append(f"Приложение {ctx['inner_appendix_no']} к Методике")
        if ctx["chapter"]:
            path.append(ctx["chapter"])
        if ctx["razdel"]:
            path.append(ctx["razdel"])
        if ctx["article"]:
            path.append(ctx["article"])
        if ctx["subsection"]:
            path.append(ctx["subsection"])
        return path

    def _scope_meta(self) -> dict:
        """Метаданные места в документе — общая часть для всех чанков."""
        ctx = self._ctx
        return {
            "doc_id": self._meta["doc_id"],
            "doc_title": self._meta["doc_title"],
            "doc_version": self._meta["doc_version"],
            "doc_hash": self._meta["doc_hash"],
            "filename": self._meta["filename"],
            "file_path": self._meta["file_path"],
            "section_path": self._section_path(),
            "chapter": ctx["chapter"],
            "chapter_no": ctx["chapter_no"],
            "article": ctx["article"],
            "article_no": ctx["article_no"],
            "razdel": ctx["razdel"],
            "appendix_no": ctx["appendix_no"],
            "appendix_inner_no": ctx["inner_appendix_no"],
        }

    def _breadcrumb(self, meta: dict, page_from, page_to) -> str:
        bits = [f"{self._meta['doc_short']} (ред. {self._meta['doc_version']})"]
        bits.extend(meta.get("section_path") or [])
        clause = meta.get("clause_number")
        if clause:
            bits.append(f"п. {clause}")
        if page_from:
            if page_to and page_to != page_from:
                bits.append(f"стр. {page_from}–{page_to}")
            else:
                bits.append(f"стр. {page_from}")
        return fit_breadcrumb(bits, self._breadcrumb_limit(), self.count_tokens)

    def _breadcrumb_limit(self) -> int:
        """Сколько токенов можно отдать заголовку.

        Четверть детского лимита: заголовок нужен для цитаты, а не для
        поиска. При ``max_child_tokens`` = 350 это 87 токенов — хватает на
        «документ › приложение › пункт › страница», но не на весь путь из
        Приложения 10, где одни названия разделов занимают 500+ символов
        и съедали весь бюджет тела.
        """
        return max(40, int(self.max_child_tokens) // 4)

    # ------------------------------------------------------------ emission ---

    def _emit(self, body: str, meta: dict, chunk_type: str, page_from, page_to) -> None:
        body = body.strip()
        if not body:
            return

        head = self._breadcrumb(meta, page_from, page_to)

        # Последняя линия обороны: чанк не должен превышать лимит вместе с
        # breadcrumb. Нарезка в _chunk_parts резервирует место под заголовок,
        # но есть пути (таблицы, повтор вводной фразы, склейка предложений
        # в _hard_split), где бюджет считается иначе. Договариваться с
        # каждым из них хрупко — проще проверить здесь, в единственной точке,
        # где текст окончательно собирается.
        if chunk_type == "child":
            limit = self.max_child_tokens
            probe = f"{head}\n\n{body}"
            if self.count_tokens(probe) > limit:
                body = self._trim_body_to_limit(head, body, limit)
                probe = f"{head}\n\n{body}"
                # Токены не аддитивны: на стыке «заголовок + разделитель +
                # тело» BPE может дать на токен больше, чем сумма частей.
                # Поэтому добиваем по фактическому замеру собранной строки.
                guard = 0
                while self.count_tokens(probe) > limit and body and guard < 8:
                    over = self.count_tokens(probe) - limit
                    ratio = len(body) / max(1, self.count_tokens(body))
                    body = body[: -max(1, int(over * ratio) + 1)].rstrip()
                    probe = f"{head}\n\n{body}"
                    guard += 1

                # Тело вырезано целиком: в индекс ушла бы одна шапка. Такой
                # чанк не содержит ответа, но по вектору похож на заголовок
                # вопроса и вытесняет полезные фрагменты. Причина — заголовок
                # длиннее бюджета; её снимает _breadcrumb_limit, а этот
                # предохранитель не даёт мусору попасть в коллекцию, если
                # лимит снова разъедется.
                if not body.strip():
                    self.log(
                        "пропущен чанк без тела (заголовок съел бюджет): "
                        f"{head[:120]}"
                    )
                    return

        # Таблица, у которой остались только подпись и «Колонки:», ответа не
        # содержит: строки данных ушли в соседний чанк. Такой чанк находится
        # по названию столбцов, но цитировать из него нечего.
        #
        # Проверка стоит здесь, а не только в ветке обрезки: кусок
        # «…ТРЕБОВАНИЯМ\nКолонки:» приходит уже нарезанным из _hard_split,
        # который тоже считает двоеточие концом предложения. Заголовок
        # раздела капсом занимает 200 токенов, поэтому «Колонки:» отделяется
        # от названий столбцов. Строки таблицы при этом лежат в следующем
        # куске (part_N_1), так что пропуск ничего не теряет.
        if (
            chunk_type == "child"
            and meta.get("block_type") == "table"
            and not self._table_has_rows(body, meta.get("table_columns"))
        ):
            self.log(f"пропущен табличный чанк без строк данных: {head[:120]}")
            return

        text = f"{head}\n\n{body}"

        data = dict(meta)
        data["chunk_type"] = chunk_type
        data["chunk_index"] = f"{self._meta['doc_version']}:{self._idx}"
        data["token_count"] = self.count_tokens(text)
        data["page_from"] = page_from
        data["page_to"] = page_to
        data["breadcrumb"] = head

        self._chunks.append(Data(text=text, data=data))
        self._idx += 1

        if chunk_type == "child" and self.emit_parents:
            self._accumulate_parent(body, meta, page_from, page_to)

    @staticmethod
    def _new_parent_acc(meta: dict) -> dict:
        cleaned = {
            k: v
            for k, v in meta.items()
            if k not in ("clause_number", "part", "row_range", "row_index")
        }
        return {"texts": [], "tokens": 0, "chars": 0, "meta": cleaned, "pages": []}

    @staticmethod
    def _table_has_rows(body: str, columns=None) -> bool:
        """Есть ли в теле таблицы хоть одна строка данных.

        Тело табличного чанка — подпись, строка «Колонки: …» и строки
        данных. Если после «Колонки:» ничего нет, чанк бесполезен: он
        находится по названиям столбцов, но ответа в нём нет.

        «Колонки:» может оказаться не в начале строки: ``_hard_split``
        склеивает предложения пробелом, и кусок выглядит как
        «2. Условия выбора способа закупки: Колонки: Вид продукции | …».
        Поэтому ищем маркер в любом месте, а остаток сверяем с настоящими
        названиями столбцов из payload.
        """
        pos = body.find("Колонки:")
        if pos < 0:
            return True

        rest = body[pos + len("Колонки:"):]
        if columns:
            joined = " | ".join(str(c).strip() for c in columns if str(c).strip())
            if joined:
                # Шапка могла быть обрезана при сборке («…»), поэтому
                # сравниваем нормализованные строки: остаток — это начало
                # настоящей шапки, а не данные.
                norm = lambda s: re.sub(r"[\s|]+", " ", s).strip()  # noqa: E731
                head = norm(rest).rstrip("…").strip()
                if head and norm(joined).startswith(head):
                    return False
                for probe in (joined, joined[:60]):
                    if probe and probe in rest:
                        rest = rest.replace(probe, "", 1)
                        break
        return bool(rest.strip(" |\n\t"))

    def _trim_body_to_limit(self, head: str, body: str, limit: int) -> str:
        """Укорачивает тело чанка так, чтобы ``head + body`` влезло в лимит.

        Режем по границам предложений, а не «как получится»: обрубок
        посреди слова портит и эмбеддинг, и цитату в ответе. Если уложиться
        не удалось (слишком длинное предложение), падаем в ``_hard_split``.
        """
        budget = limit - self.count_tokens(head) - 2   # 2 — разделитель "\\n\\n"
        if budget <= 0:
            # Заголовок сам не влезает в лимит — тела не останется вовсе.
            # Возвращаем пустую строку, чтобы _emit не отправил в индекс
            # чанк из одной шапки.
            return ""

        kept: list[str] = []
        used = 0
        for sentence in re.split(r"(?<=[.!?;:])\s+", body):
            n = self.count_tokens(sentence)
            if used + n > budget:
                break
            kept.append(sentence)
            used += n

        if kept:
            return " ".join(kept).strip()

        # Ни одно предложение не влезло — режем по токенам.
        parts = self._hard_split(body, budget)
        piece = parts[0] if parts else body

        # `_hard_split` считает длину куска через среднее «символов на
        # токен», поэтому может промахнуться на пару токенов. Добиваем
        # точно, по фактическому замеру.
        while piece and self.count_tokens(piece) > budget:
            ratio = len(piece) / max(1, self.count_tokens(piece))
            piece = piece[: max(1, int(len(piece) - budget * ratio * 0.1))]
        return piece

    def _accumulate_parent(self, body: str, meta: dict, page_from, page_to) -> None:
        """Копит текст child-чанков в parent до лимита токенов или символов.

        parent_key — статья для текста и таблица для таблицы. Когда лимит
        исчерпан, parent закрывается и открывается следующий сегмент:
        иначе Приложение 12 склеилось бы в один чанк на 200 тысяч токенов.

        Лимит в символах (``max_parent_chars``) нужен отдельно: parent не
        ищется вектором, но ингест его всё равно эмбеддит, а модель
        эмбеддингов режет запрос по max_model_len.
        """
        key = meta.get("parent_key") or "root"

        # Смена статьи/приложения/таблицы закрывает предыдущий parent,
        # чтобы порядок parent-чанков совпадал с порядком документа.
        if self._active_parent and self._active_parent != key:
            self._flush_parent(self._active_parent)
        self._active_parent = key

        acc = self._parents.get(key)
        if acc is None:
            acc = self._new_parent_acc(meta)
            self._parents[key] = acc

        extra = self.count_tokens(body)
        extra_chars = len(body)
        over_tokens = acc["tokens"] + extra > self.max_parent_tokens
        char_limit = self._parent_char_limit
        over_chars = char_limit > 0 and acc["chars"] + extra_chars > char_limit
        if acc["texts"] and (over_tokens or over_chars):
            self._flush_parent(key)
            acc = self._new_parent_acc(meta)
            self._parents[key] = acc

        acc["texts"].append(body)
        acc["tokens"] += extra
        acc["chars"] += extra_chars
        acc["pages"].extend([p for p in (page_from, page_to) if p])

    @property
    def _parent_char_limit(self) -> int:
        """Лимит parent в символах (0 — без ограничения)."""
        return int(getattr(self, "max_parent_chars", 0) or 0)

    def _split_for_embedding(self, text: str, reserve: int = 0) -> list[str]:
        """Делит parent так, чтобы он проходил в модель эмбеддингов.

        Один child может быть крупнее лимита (таблица со сносками, длинный
        пункт), поэтому одной проверки при накоплении мало. Режем по
        абзацам, а внутри абзаца — по предложениям.

        ``reserve`` — место под breadcrumbs, которые ``_emit`` добавит к
        тексту: лимит модели считается по итоговой строке, а не по body.
        """
        limit = self._parent_char_limit
        if limit > 0:
            limit = max(400, limit - reserve)
        if limit <= 0 or len(text) <= limit:
            return [text]

        parts: list[str] = []
        buf: list[str] = []
        cur = 0

        for paragraph in text.split("\n\n"):
            if len(paragraph) > limit:
                if buf:
                    parts.append("\n\n".join(buf))
                    buf, cur = [], 0
                for sub in self._hard_split(paragraph, max(120, limit // 3)):
                    while len(sub) > limit:
                        parts.append(sub[:limit])
                        sub = sub[limit:]
                    if sub:
                        parts.append(sub)
                continue

            if cur + len(paragraph) + 2 > limit and buf:
                parts.append("\n\n".join(buf))
                buf, cur = [], 0
            buf.append(paragraph)
            cur += len(paragraph) + 2

        if buf:
            parts.append("\n\n".join(buf))
        return [p for p in parts if p.strip()]

    def _flush_parent(self, key: str) -> None:
        acc = self._parents.pop(key, None)
        if not acc or not acc["texts"]:
            return
        # Один child уже содержит весь parent — дублировать нечего.
        if len(acc["texts"]) < 2:
            return

        pages = [p for p in acc["pages"] if p]
        meta = dict(acc["meta"])
        meta["parent_key"] = key
        meta["parent_id"] = str(
            uuid.uuid5(
                uuid.NAMESPACE_DNS,
                f"{self._meta['doc_id']}::{self._meta['doc_version']}::{key}",
            )
        )

        segments = self._split_for_embedding(
            "\n\n".join(acc["texts"]),
            reserve=len(self._breadcrumb(meta, min(pages) if pages else None,
                                         max(pages) if pages else None)) + 2,
        )
        for index, segment in enumerate(segments):
            segment_meta = dict(meta)
            if len(segments) > 1:
                # Первый сегмент сохраняет исходный parent_id: на него
                # ссылаются child-чанки, и expand-to-parent должен находить
                # начало статьи. Остальные сегменты получают свой id.
                segment_meta["parent_part"] = index
                if index > 0:
                    segment_meta["parent_id"] = str(
                        uuid.uuid5(
                            uuid.NAMESPACE_DNS,
                            f"{self._meta['doc_id']}::{self._meta['doc_version']}"
                            f"::{key}#{index}",
                        )
                    )
            self._emit(
                segment,
                segment_meta,
                chunk_type="parent",
                page_from=min(pages) if pages else None,
                page_to=max(pages) if pages else None,
            )

    # ------------------------------------------------------- ссылки и текст ---

    @staticmethod
    def _extract_refs(text: str):
        """Достаёт перекрёстные ссылки: ``п. 4.2.2``, ``ст. 7.12``, ``прил. 9``.

        Возвращает (refs_raw, ref_keys). ref_keys нормализованы до
        ``clause:4.2.2`` / ``article:7.12`` / ``appendix:9`` — по ним
        ретривер делает 1-hop расширение.
        """
        raw: list[str] = []
        keys: list[str] = []
        for pattern, kind in REF_PATTERNS:
            for match in pattern.finditer(text):
                token = f"{kind}:{match.group(1)}"
                if token in keys:
                    continue
                keys.append(token)
                raw.append(match.group(0).strip())
        return raw[:25], keys[:25]

    def _hard_split(self, text: str, max_tokens: int) -> list[str]:
        """Режет абзац, который сам по себе больше лимита."""
        if self.count_tokens(text) <= max_tokens:
            return [text]

        sentences = re.split(r"(?<=[.!?;:])\s+", text)
        parts: list[str] = []
        for sentence in sentences:
            if self.count_tokens(sentence) <= max_tokens:
                parts.append(sentence)
                continue
            chars_per_token = max(1, len(sentence) // max(1, self.count_tokens(sentence)))
            step = max(1, max_tokens * chars_per_token)
            # Режем по границам слов: обрывок посреди слова («классификаци»,
            # «распоря») не находится поиском и портит цитату.
            parts.extend(split_words(sentence, step))

        chunks: list[str] = []
        buf: list[str] = []
        cur = 0
        for part in parts:
            tokens = self.count_tokens(part)
            if cur + tokens > max_tokens and buf:
                chunks.append(" ".join(buf).strip())
                buf, cur = [], 0
            buf.append(part)
            cur += tokens
        if buf:
            chunks.append(" ".join(buf).strip())
        return [c for c in chunks if c]

    def _balanced_split(self, text: str, max_tokens: int) -> list[str]:
        """Режет текст на части, примерно равные по размеру.

        ``_hard_split`` набивает каждый кусок жадно под лимит, поэтому
        последнему остаётся огрызок. Для «портянки» из таблицы это плохо:
        в огрызке оказывается последний подпункт («д) в течение 5 (пяти)
        рабочих дней … - победителю закупки»), а привязка к пункту уже
        израсходована на предыдущих кусках. Ровная нарезка оставляет
        хвост строки с предыдущим куском и даёт место под привязку.

        Если текст влезает целиком — возвращается один кусок: тогда
        привязка к пункту добавляется к нему без риска разорвать перечень.
        """
        total = self.count_tokens(text)
        if total <= max_tokens:
            return [text]

        greedy = self._hard_split(text, max_tokens)
        if len(greedy) <= 1:
            return greedy

        # Целевой размер части — ровно столько, чтобы частей осталось
        # столько же, сколько при жадной нарезке. Нижней границы нет:
        # она поднимала цель выше лимита и часть вылезала за бюджет.
        target = max(1, -(-total // len(greedy)))
        balanced = self._hard_split(text, target)
        # Целевой размер мог оказаться слишком мелким для длинного
        # предложения — тогда частей станет больше. Оставляем жадную
        # нарезку: лишние чанки хуже, чем неровный хвост.
        return balanced if len(balanced) <= len(greedy) else greedy

    def _chunk_parts(self, parts: list[str], lead: str, reserve: int = 0) -> list[str]:
        """Группирует абзацы пункта в чанки, повторяя вводную фразу.

        Подпункты «а)–е)» без вводной фразы («Стандарт не применяется
        заказчиками…») теряют смысл, поэтому lead повторяется в каждом
        чанке, кроме первого.

        ``reserve`` — сколько токенов займёт breadcrumb в готовом чанке.
        Раньше лимит считался по «голому» тексту, а заголовок добавлялся в
        ``_emit`` уже после нарезки: в итоге 51% чанков выходили длиннее
        ``max_child_tokens`` (p50 355 при лимите 350, максимум 1781).
        """
        max_tokens = max(80, self.max_child_tokens - reserve)
        chunks: list[str] = []
        buf: list[str] = []
        cur = 0
        lead_tokens = self.count_tokens(lead) if lead else 0

        for part in parts:
            tokens = self.count_tokens(part)
            if tokens > max_tokens:
                if buf:
                    chunks.append("\n".join(buf))
                    buf, cur = [], 0
                for sub in self._hard_split(part, max_tokens):
                    chunks.append(sub)
                continue

            if cur + tokens > max_tokens and buf:
                chunks.append("\n".join(buf))
                buf = [lead] if lead else []
                cur = lead_tokens

            buf.append(part)
            cur += tokens

        if buf:
            chunks.append("\n".join(buf))
        return [c.strip() for c in chunks if c and c.strip()]

    # -------------------------------------------------------------- пункты ---

    def _parent_key(self) -> str:
        ctx = self._ctx
        if ctx["article_no"]:
            return f"article:{ctx['article_no']}"
        if ctx["appendix_no"]:
            suffix = f"/{ctx['inner_appendix_no']}" if ctx["inner_appendix_no"] else ""
            return f"appendix:{ctx['appendix_no']}{suffix}"
        if ctx["chapter_no"]:
            return f"chapter:{ctx['chapter_no']}"
        return "doc"

    def _clause_key(self, number: str) -> str:
        ctx = self._ctx
        if ctx["article_no"]:
            return f"{ctx['article_no']}.{number}"
        if ctx["appendix_no"]:
            return f"{ctx['appendix_no']}.{number}"
        return number

    def _parent_id(self, parent_key: str) -> str:
        return str(
            uuid.uuid5(
                uuid.NAMESPACE_DNS,
                f"{self._meta['doc_id']}::{self._meta['doc_version']}::{parent_key}",
            )
        )

    def _start_clause(self, number: str, depth: int, text: str, page) -> None:
        self._flush_clause()
        self._clause = {
            "number": number,
            "depth": depth,
            "key": self._clause_key(number),
            "parent_key": self._parent_key(),
            "parts": [text],
            "page_from": page,
            "page_to": page,
        }

    def _append_to_clause(self, text: str, page) -> None:
        if self._clause is None:
            self._loose.append(text)
            return
        self._clause["parts"].append(text)
        if page:
            self._clause["page_to"] = page

    def _flush_clause(self) -> None:
        clause = self._clause
        if not clause:
            return
        self._clause = None

        parts = [p for p in clause["parts"] if p and p.strip()]
        if not parts:
            return

        meta = self._scope_meta()
        meta["clause_number"] = clause["key"]
        meta["clause_key"] = f"clause:{clause['key']}"
        meta["clause_depth"] = clause["depth"]
        meta["parent_key"] = clause["parent_key"]
        meta["parent_id"] = self._parent_id(clause["parent_key"])
        meta["block_type"] = "text"

        body = "\n".join(parts)
        if self.extract_refs:
            refs_raw, ref_keys = self._extract_refs(body)
            meta["refs_raw"] = refs_raw
            meta["ref_keys"] = ref_keys

        # Вводная фраза пункта повторяется в каждом чанке с подпунктами.
        lead = parts[0][:250].strip() if len(parts) > 1 else ""

        # Breadcrumb дописывается в _emit уже после нарезки, поэтому его
        # место надо зарезервировать здесь — иначе готовый чанк вылезет
        # за max_child_tokens.
        reserve = self.count_tokens(
            self._breadcrumb(meta, clause["page_from"], clause["page_to"])
        ) + 2

        for part in self._chunk_parts(parts, lead, reserve=reserve):
            self._emit(
                part,
                meta,
                chunk_type="child",
                page_from=clause["page_from"],
                page_to=clause["page_to"],
            )

    def _flush_loose(self) -> None:
        """Текст вне нумерованных пунктов: вводки, примечания к разделу."""
        if not self._loose:
            return
        body = "\n".join(self._loose).strip()
        self._loose = []
        if not body:
            return

        parent_key = self._parent_key()
        meta = self._scope_meta()
        meta["clause_number"] = None
        meta["parent_key"] = parent_key
        meta["parent_id"] = self._parent_id(parent_key)
        meta["block_type"] = "text"
        if self.extract_refs:
            refs_raw, ref_keys = self._extract_refs(body)
            meta["refs_raw"] = refs_raw
            meta["ref_keys"] = ref_keys

        reserve = self.count_tokens(self._breadcrumb(meta, None, None)) + 2
        for part in self._chunk_parts([body], "", reserve=reserve):
            self._emit(part, meta, chunk_type="child", page_from=None, page_to=None)

    # ------------------------------------------------------------- таблицы ---

    @staticmethod
    def _is_graph_numbering(row: list[str]) -> bool:
        """Строка «1 | 2 | 3 | 4» — нумерация графов, а не данные."""
        values = [v.strip() for v in row if v and v.strip()]
        if len(values) < 2 or not all(v.isdigit() for v in values):
            return False
        return [int(v) for v in values] == list(range(1, len(values) + 1))

    # Ячейка шапки — короткая подпись столбца. Всё, что длиннее, — данные:
    # в нормативных таблицах заголовки это «Вид продукции», «до 10
    # включительно», а содержимое — предложения на 60+ символов.
    HEADER_CELL_CHARS = 60
    # Ячейка шапки длиннее этого — уже не подпись столбца, а содержимое
    # («Электротехническое оборудование, системы и энергоустановки, а
    # именно: …»). Порог выше HEADER_CELL_CHARS намеренно: настоящие
    # названия столбцов бывают длинными («Плановая стоимость закупки,
    # млн руб. с НДС / до 10 включи тельно» — 62 символа), и обрезать их
    # нельзя.
    HEADER_CONTENT_CHARS = 120
    # Длина, до которой укорачивается «колонка», оказавшаяся содержимым.
    HEADER_LABEL_CHARS = 60

    def _row_looks_like_data(self, grid_row: list[str]) -> bool:
        """Строка похожа на данные, а не на шапку.

        Docling помечает ``column_header=True`` не только настоящую шапку:
        на стр. 29 ЕОСЗ он пометил и первую строку данных
        («1. Закупка продукции, влияющей на безопасность…»). Если ей
        поверить, эта строка уходит в «Колонки:» и пропадает из данных —
        модель видит «до 10 включительно» рядом с «запрос котировок» и
        отвечает, что котировки возможны до 10 млн. На самом деле «до 10»
        относится к запросу предложений и конкурсу.

        Признак данных — хотя бы одна ячейка строки: длиннее
        ``HEADER_CELL_CHARS`` или начинается с номера пункта / буквы со
        скобкой. Достаточно одной: в такой таблице вся строка содержательная.
        """
        for cell in grid_row:
            value = (cell or "").strip()
            if not value:
                continue
            if len(value) > self.HEADER_CELL_CHARS:
                return True
            if RE_NUM_ITEM.match(value) or RE_LET_ITEM.match(value):
                return True
        return False

    def _table_grid(self, table_item, carry: dict | None = None):
        """Разворачивает ``table_cells`` в сетку, раскрывая row_span/col_span.

        В Приложении 9 ячейка «Оборудование компьютерное…» занимает 12 строк:
        без раскрытия коды ОКПД2 остаются без наименования продукции.
        ``carry`` переносит «№ | Наименование» с предыдущей страницы, когда
        таблица продолжается и объединённая ячейка не повторяется.
        """
        data = table_item.data
        n_rows = int(data.num_rows or 0)
        n_cols = int(data.num_cols or 0)
        if not n_rows or not n_cols:
            return [], []

        grid = [["" for _ in range(n_cols)] for _ in range(n_rows)]
        header_rows: set[int] = set()

        for cell in data.table_cells:
            r0 = max(0, int(cell.start_row_offset_idx))
            c0 = max(0, int(cell.start_col_offset_idx))
            r1 = min(n_rows, max(r0 + 1, int(cell.end_row_offset_idx)))
            c1 = min(n_cols, max(c0 + 1, int(cell.end_col_offset_idx)))
            text = self._norm(cell.text)
            for r in range(r0, r1):
                for c in range(c0, c1):
                    if not grid[r][c]:
                        grid[r][c] = text
            if getattr(cell, "column_header", False):
                header_rows.update(range(r0, r1))

        if not header_rows:
            header_rows = {0}

        # Docling помечает как шапку и строки данных. Возвращаем их в rows:
        # иначе содержимое пропадает из таблицы, а его обрывки попадают в
        # «Колонки:» и путают модель.
        misplaced = {
            r for r in header_rows
            if r < n_rows and self._row_looks_like_data(grid[r])
        }
        remaining = header_rows - misplaced
        if remaining:
            header_rows = remaining
        # Если все помеченные строки выглядят как данные, доверяем Docling:
        # без шапки таблица теряет названия столбцов, а это хуже.

        header: list[str] = []
        # Если ячейка шапки длиннее HEADER_CELL_CHARS, это не название
        # столбца, а содержимое: Docling иногда объявляет шапкой строку
        # данных, и «Колонки:» получают 783 токена (стр. 466: «1.86 |
        # Электротехническое оборудование, системы и энергоустановки, а
        # именно: - комплектные распределительные устройства…»). Бюджет
        # строк после этого схлопывался до 60 токенов, чанк не влезал, а
        # _emit выбрасывал его целиком — страница исчезала из коллекции.
        #
        # Поэтому длинные «колонки» укорачиваются до читаемой подписи, а
        # исходная строка возвращается в данные: содержимое не теряется,
        # даже если шапка ужалась.
        oversized: set[int] = set()
        for c in range(n_cols):
            parts: list[str] = []
            for r in sorted(header_rows):
                value = grid[r][c]
                if value and value not in parts:
                    parts.append(value)
            cell = " / ".join(parts)
            if len(cell) > self.HEADER_CONTENT_CHARS:
                oversized.update(header_rows)
                cell = cell[: self.HEADER_LABEL_CHARS].rstrip() + "…"
            header.append(cell)

        skip = set(header_rows) - oversized
        for r in range(n_rows):
            if r not in skip and self._is_graph_numbering(grid[r]):
                skip.add(r)

        rows: list[list[str]] = []
        for r in range(n_rows):
            if r in skip:
                continue
            row = [grid[r][c] for c in range(n_cols)]
            # Перенос применяем только к строкам, где «№» и «Наименование»
            # пусты: это признак продолжения таблицы с прошлой страницы.
            if carry and not row[0] and (len(row) < 2 or not row[1]):
                for column, value in carry.items():
                    if column < len(row) and not row[column] and value:
                        row[column] = value
            while row and not row[-1]:
                row.pop()
            if any(cell for cell in row):
                rows.append(row)

        return header, rows

    def _table_lead(self, limit: int = 160) -> str:
        """Вводная фраза перед таблицей — её «шапка» в документе.

        На стр. 369 таблица — это перечень «а) … д)», а вводная фраза
        «4.5. Обеспечение заявки на участие в закупке возвращается:» стоит
        отдельным абзацем выше. В нарезанных кусках таблицы её нет, поэтому
        модель на вопрос о сроке возврата обеспечения отвечала «без чёткого
        указания, к чему относится», хотя цитата «д) в течение 5 (пяти)
        рабочих дней … победителю закупки» у неё была.

        Возвращает только вводную часть: до первого подпункта «а) » и не
        длиннее ``limit``. Длинный абзац в шапке съел бы бюджет строк.
        """
        text = ""
        if self._clause and self._clause.get("parts"):
            text = self._clause["parts"][0]
        elif self._loose:
            text = self._loose[-1]
        text = (text or "").strip()
        if len(text) < 20:
            return ""

        cut = RE_INLINE_SUBITEM.search(text)
        if cut and cut.start() >= 20:
            text = text[: cut.start()]
        text = text.strip()
        if len(text) < 20:
            return ""
        # Двоеточие не срезаем: «…возвращается:» — вводная фраза к перечню,
        # без двоеточия она читается как обрубок.
        return text[:limit].rstrip(" ,;-—")

    def _handle_table(self, table_item, page) -> None:
        # Вводную фразу берём ДО flush: она лежит в текущем пункте или в
        # свободном тексте, а flush их закрывает.
        lead = self._table_lead()

        self._flush_table()
        self._flush_clause()
        self._flush_loose()

        caption = self._pending_caption or self._last_header
        self._pending_caption = None
        if not caption:
            # Таблица-продолжение на следующей странице: реальная подпись
            # осталась на первой странице, поэтому берём название приложения.
            if self._ctx["appendix_title"]:
                caption = f"{self._ctx['appendix_title']} (таблица, стр. {page})"
            elif self._ctx["appendix_no"]:
                caption = f"Приложение {self._ctx['appendix_no']}, таблица на стр. {page}"
            else:
                caption = f"Таблица на стр. {page}" if page else "Таблица"

        # Перенос «№ | Наименование» действует только внутри одной таблицы:
        # сменился заголовок или приложение — начинаем заново.
        scope = (self._ctx["appendix_no"], self._ctx["article_no"])
        carry = None
        if (
            self._table_carry
            and self._table_carry.get("scope") == scope
            and self._table_carry.get("header") == self._last_header
        ):
            carry = self._table_carry["values"]

        header, rows = self._table_grid(table_item, carry)
        if not rows:
            return

        # «№ | Наименование» берём из последней строки, где заполнены обе
        # ячейки: они относятся к одной объединённой ячейке и меняются вместе.
        values = {}
        for row in reversed(rows):
            if len(row) >= 2 and row[0] and row[1]:
                values = {0: row[0], 1: row[1]}
                break
        if not values:
            for row in reversed(rows):
                if len(row) >= 2:
                    if 0 not in values and row[0]:
                        values[0] = row[0]
                    if 1 not in values and row[1]:
                        values[1] = row[1]
                if len(values) == 2:
                    break
        if values:
            self._table_carry = {
                "scope": scope,
                "header": self._last_header,
                "values": values,
            }

        meta = self._scope_meta()
        meta["block_type"] = "table"
        meta["table_caption"] = caption
        meta["table_columns"] = header
        meta["table_row_count"] = len(rows)
        parent_key = f"table:{page}:{self._idx}"
        meta["parent_key"] = parent_key
        # Без parent_id у child-чанков таблицы expand-to-parent не работал:
        # ретривер ищет parent по значению parent_id в payload, а таблицы
        # его не писали. В итоге у 55 % child-чанков (2953 из 5383) parent
        # не находился — и на стр. 369 модель не видела перечень «а) … д)»
        # целиком, хотя именно в нём стоит ответ про срок возврата.
        meta["parent_id"] = self._parent_id(parent_key)

        # Подраздел внутри «портянки»: Docling не помечает «3.3.3.
        # Достаточное количество источников информации» заголовком, и в
        # breadcrumb его не было. Без него в тексте чанка нет слов вопроса,
        # и поиск уходил в соседние разделы.
        heading = table_heading("\n".join(join_cells(row) for row in rows))
        if heading and heading not in (meta.get("section_path") or []):
            meta["section_path"] = list(meta.get("section_path") or []) + [heading]
            meta["table_subsection"] = heading

        self._pending_table = {
            "caption": caption,
            "header": header,
            "rows": rows,
            "notes": [],
            "meta": meta,
            "page": page,
            "lead": lead,
        }

    def _handle_footnote(self, text: str, page) -> None:
        """Сноска под таблицей — часть нормы, а не мусор.

        «(1) …если плановая стоимость закупки (лота) не превышает 10 млн
        рублей с НДС»: без неё ответ про способ закупки будет неверным.
        """
        if not self.attach_footnotes:
            return
        if self._pending_table and (
            page is None or self._pending_table["page"] == page
        ):
            self._pending_table["notes"].append(text)
            return
        self._append_to_clause(f"Сноска: {text}", page)

    def _flush_table(self) -> None:
        table = self._pending_table
        if not table:
            return
        self._pending_table = None

        header = table["header"]
        rows = table["rows"]
        notes = table["notes"]
        caption = table["caption"]
        meta = table["meta"]
        page = table["page"]
        lead = (table.get("lead") or "").strip()

        # Вводная фраза («4.5. Обеспечение заявки на участие в закупке
        # возвращается:») идёт первой строкой шапки: в нарезанных кусках
        # таблицы её иначе нет, и кусок «д) … победителю закупки» повисает
        # без указания, к чему он относится.
        #
        # Если Docling уже пометил эту фразу подписью таблицы, второй раз её
        # не добавляем — иначе шапка задваивается и зря съедает бюджет.
        def same_text(a: str, b: str) -> bool:
            return a[:40].strip() == b[:40].strip() if a and b else False

        head_lines = []
        if lead and not same_text(lead, caption) and lead not in caption:
            head_lines.append(lead)
        head_lines.append(caption)
        if any(header):
            head_lines.append("Колонки: " + " | ".join(header))
        head = "\n".join(head_lines)

        # Страховка: шапка не должна занимать больше половины чанка, иначе
        # строкам остаётся 60 токенов и таблица рассыпается на обрывки.
        if self.count_tokens(head) > self.max_child_tokens // 2:
            short_caption = (caption or "")[: self.HEADER_CELL_CHARS]
            short_header = [
                cell if len(cell) <= self.HEADER_LABEL_CHARS
                else cell[: self.HEADER_LABEL_CHARS].rstrip() + "…"
                for cell in header
            ]
            head_lines = []
            if lead and not same_text(lead, caption) and lead not in caption:
                head_lines.append(lead[: self.HEADER_LABEL_CHARS])
            head_lines.append(short_caption)
            if any(short_header):
                head_lines.append("Колонки: " + " | ".join(short_header))
            head = "\n".join(head_lines)

        note_block = ""
        if notes:
            note_block = "\n\nУсловия применения (сноски):\n" + "\n".join(
                f"— {note}" for note in notes
            )

        # Ссылки в таблицах: в Приложении 10/12 ячейки «Содержание» полны
        # ссылок («ст. 7.12.3», «п. 2.1»). Без них 1-hop по таблицам не
        # работал бы вовсе.
        if self.extract_refs:
            table_text = head + "\n" + "\n".join(
                join_cells(row) for row in rows
            ) + note_block
            refs_raw, ref_keys = self._extract_refs(table_text)
            if ref_keys:
                meta["refs_raw"] = refs_raw
                meta["ref_keys"] = ref_keys

        # Глоссарий «термин | определение»: одна строка = один чанк.
        if len(header) == 2 and re.search(r"термин|определен", caption, re.IGNORECASE):
            for index, row in enumerate(rows):
                term = row[0] if row else ""
                definition = row[1] if len(row) > 1 else ""
                if not term and not definition:
                    continue
                body = f"{caption}\nТермин: {term}\nОпределение: {definition}"
                chunk_meta = dict(meta)
                chunk_meta["block_type"] = "glossary"
                chunk_meta["row_index"] = index
                self._emit(body, chunk_meta, "child", page, page)
            return

        def render(rows_slice: list[list[str]]) -> str:
            lines = [head]
            lines.extend(join_cells(row) for row in rows_slice)
            return "\n".join(lines) + note_block

        full = render(rows)
        if (
            self.count_tokens(full) <= self.max_child_tokens
            or not self.emit_tables_as_rows
        ):
            chunk_meta = dict(meta)
            chunk_meta["part"] = "full"
            chunk_meta["row_range"] = f"0-{len(rows) - 1}"
            self._emit(full, chunk_meta, "child", page, page)
            return

        # Сноски повторяются в каждом чанке намеренно — в них условие
        # применения нормы. Поэтому в бюджет они не входят: иначе таблица
        # из 10 строк рассыпалась бы на 19 чанков по одной строке.
        #
        # Breadcrumb резервируется отдельно: его добавляет _emit, а раньше
        # здесь он не учитывался. Собранный чанк выходил за max_child_tokens,
        # _emit обрезал тело через _trim_body_to_limit, а тот режет по
        # «концам предложений» и считает двоеточие концом — то есть
        # останавливается ровно на «Колонки:». В коллекции так появились
        # 163 чанка из одной шапки без строк данных (80 из них — дубликаты
        # друг друга): они не отвечают ни на один вопрос, но по вектору
        # похожи на заголовок таблицы и вытесняют полезные фрагменты.
        reserve = self.count_tokens(self._breadcrumb(meta, page, page)) + 2
        budget = max(60, self.max_child_tokens - self.count_tokens(head) - reserve - 10)

        buf: list[list[str]] = []
        cur = 0
        start = 0
        for index, row in enumerate(rows):
            line = join_cells(row)
            tokens = self.count_tokens(line)

            if tokens > budget:
                # Строка «портянка» (Приложение 12: один пункт = страница
                # текста). Сначала сбрасываем накопленное, потом режем строку,
                # возвращая в каждый кусок «№ | Раздел»: иначе «− для
                # заказчиков первой группы…» повисает без привязки к пункту.
                if buf:
                    chunk_meta = dict(meta)
                    chunk_meta["part"] = f"part_{start}"
                    chunk_meta["row_range"] = f"{start}-{index - 1}"
                    self._emit(render(buf), chunk_meta, "child", page, page)
                    buf, cur = [], 0

                # Привязка, которая повторяется в каждом куске «портянки».
                # Обрезать её целиком нельзя: на стр. 29 длинная строка —
                # это перечень работ, а способ закупки стоит в последней
                # ячейке («запрос предложений/ конкурс»). При обрезке до 160
                # символов способ отрезался, и модель видела список работ
                # без ответа — на вопрос про ОКР отвечала «ответа нет».
                identity = row_identity(row)
                # Короткие ячейки строки вместе с их столбцами: без этого
                # «запрос предложений/ конкурс» стоит в тексте сам по себе,
                # без единого «млн» рядом, и модель считает, что про
                # стоимость ничего не сказано (см. row_facts).
                facts = row_facts(row, header)
                prefix_lines = [line for line in (identity,) if line]
                if facts:
                    prefix_lines.append(f"Значения по колонкам: {facts}")
                prefix = "\n".join(prefix_lines) + "\n" if prefix_lines else ""
                # prefix добавляется к каждому куску после нарезки, поэтому
                # его токены вычитаем из бюджета — иначе «портянка» вылезает
                # за max_child_tokens ровно на длину привязки к пункту.
                prefix_tokens = self.count_tokens(prefix) if prefix else 0
                body = head + "\n" + line + note_block
                # Хлебная крошка добавляется в _emit уже после нарезки, но
                # входит в тот же лимит: если её не вычесть, _emit обрежет
                # тело через _trim_body_to_limit — а тот считает концом
                # предложения «;» и «:», то есть срежет ровно хвост строки
                # («д) … победителю закупки»).
                part_reserve = (
                    self.count_tokens(self._breadcrumb(meta, page, page)) + 2
                )
                part_budget = max(
                    80, self.max_child_tokens - prefix_tokens - part_reserve
                )
                for part_index, sub in enumerate(
                    self._balanced_split(body, part_budget)
                ):
                    chunk_meta = dict(meta)
                    chunk_meta["part"] = f"part_{index}_{part_index}"
                    chunk_meta["row_range"] = f"{index}-{index}"
                    # Привязка нужна всем кускам, включая первый. На стр. 369
                    # («Обеспечение заявки на участие в закупке») первый
                    # кусок — единственный, и без привязки он терял слова
                    # «обеспечение заявки»: ответ про срок возврата
                    # обеспечения падал с 1-го места на 23-е.
                    if prefix:
                        sub = prefix + sub
                    self._emit(sub, chunk_meta, "child", page, page)
                start = index + 1
                continue

            if cur + tokens > budget and buf:
                chunk_meta = dict(meta)
                chunk_meta["part"] = f"part_{start}"
                chunk_meta["row_range"] = f"{start}-{index - 1}"
                self._emit(render(buf), chunk_meta, "child", page, page)
                buf, cur = [], 0
                start = index
            buf.append(row)
            cur += tokens

        if buf:
            chunk_meta = dict(meta)
            chunk_meta["part"] = f"part_{start}"
            chunk_meta["row_range"] = f"{start}-{len(rows) - 1}"
            self._emit(render(buf), chunk_meta, "child", page, page)

    # ------------------------------------------------------------- разбор ---

    def _handle_item(self, item, level: int) -> None:
        label = getattr(item, "label", None)
        label = getattr(label, "value", label)

        prov = None
        if getattr(item, "prov", None):
            prov = item.prov[0]
        page = getattr(prov, "page_no", None)

        if label == "table":
            self._handle_table(item, page)
            return
        if label in LABEL_PAGE_FURNITURE:
            return

        raw = getattr(item, "orig", None) or getattr(item, "text", "") or ""
        text = self._norm(raw)
        if not text:
            return

        if label == "footnote":
            self._handle_footnote(text, page)
            return
        if label == "caption":
            self._pending_caption = text
            return
        if RE_PAGE_NUMBER.match(text):
            return

        # --- колонтитулы приложений -------------------------------------
        match = RE_APPENDIX_STD.match(text)
        if match:
            number = match.group(1)
            if number != self._ctx["appendix_no"]:
                self._reset_section(appendix_no=number)
            return

        match = RE_APPENDIX_INNER.match(text)
        if match:
            number = match.group(1)
            if number != self._ctx["inner_appendix_no"]:
                self._flush_clause()
                self._flush_loose()
                self._ctx["inner_appendix_no"] = number
                self._ctx["razdel"] = None
                self._ctx["subsection"] = None
            return

        match = RE_APPENDIX_BARE.match(text)
        if match:
            number = match.group(1)
            if number != self._ctx["appendix_no"]:
                self._reset_section(appendix_no=number)
            return

        # --- главы, статьи, разделы -------------------------------------
        match = RE_CHAPTER.match(text)
        if match:
            self._reset_section(
                chapter=text, chapter_no=match.group(1), keep_appendix=True
            )
            return

        match = RE_ARTICLE.match(text)
        if match:
            self._flush_table()
            self._flush_clause()
            self._flush_loose()
            self._ctx.update(
                {
                    "article": text,
                    "article_no": match.group(1),
                    "razdel": None,
                    "subsection": None,
                }
            )
            self._last_header = text
            return

        match = RE_RAZDEL.match(text)
        if match:
            self._flush_table()
            self._flush_clause()
            self._flush_loose()
            self._ctx["razdel"] = text[:160]
            self._ctx["subsection"] = None
            self._last_header = text
            return

        # --- заголовки ---------------------------------------------------
        if label in ("section_header", "title"):
            self._flush_table()
            self._flush_clause()
            self._flush_loose()
            self._last_header = text
            if self._ctx["appendix_no"] and not self._ctx["appendix_title"]:
                self._ctx["appendix_title"] = text[:200]
            elif label == "section_header":
                self._ctx["subsection"] = text[:200]
            return

        # --- нумерованные пункты -----------------------------------------
        match = RE_NUM_ITEM.match(text)
        if match and self._looks_like_clause(text, label):
            self._flush_loose()
            number = match.group(1)
            self._start_clause(number, number.count(".") + 1, text, page)
            return

        # --- подпункты и продолжение -------------------------------------
        if RE_LET_ITEM.match(text) or RE_DASH_ITEM.match(text):
            self._append_to_clause(text, page)
            return

        self._append_to_clause(text, page)

    @staticmethod
    def _looks_like_clause(text: str, label) -> bool:
        """Отличает «10 млн руб.» от пункта «10. Заказчики вправе…».

        Docling помечает настоящие пункты как ``list_item``; для ``text``
        требуем заглавную букву после номера, иначе строка «10 млн рублей»
        создала бы фиктивный пункт 10.
        """
        match = RE_NUM_ITEM.match(text)
        if not match:
            return False
        if label == "list_item":
            return True
        rest = text[match.end() :]
        return bool(rest) and (rest[0].isupper() or rest[0] in "«\"(")

    def _reset_section(self, **kwargs) -> None:
        """Сбрасывает контекст при переходе в новую главу или приложение."""
        self._flush_table()
        self._flush_clause()
        self._flush_loose()

        keep_appendix = kwargs.pop("keep_appendix", False)
        if not keep_appendix:
            self._ctx.update(
                {
                    "appendix_no": None,
                    "appendix_title": None,
                    "inner_appendix_no": None,
                }
            )
        self._ctx.update(
            {
                "chapter": None,
                "chapter_no": None,
                "article": None,
                "article_no": None,
                "razdel": None,
                "subsection": None,
            }
        )
        self._ctx.update({k: v for k, v in kwargs.items() if v is not None})
        self._last_header = None
        self._table_carry = None

    # -------------------------------------------------------------- запуск ---

    def _detect_version(self, doc, fallback: str) -> str:
        """Берёт самую позднюю дату изменения с титульного листа.

        На титуле перечислены все редакции 2012–2020; действующей является
        последняя, поэтому максимум по (год, месяц, день).
        """
        try:
            texts = [
                item.text
                for item in doc.texts[:600]
                if item.prov and item.prov[0].page_no <= 2
            ]
        except Exception:
            texts = []

        best = None
        for day, month, year in RE_DATE.findall(" ".join(texts)):
            month_no = MONTHS.get(month.lower())
            if not month_no:
                continue
            key = (int(year), month_no, int(day))
            if best is None or key > best:
                best = key

        if best:
            return f"{best[0]:04d}-{best[1]:02d}-{best[2]:02d}"
        return fallback

    def _flush_all_parents(self) -> None:
        active = getattr(self, "_active_parent", None)
        if active:
            self._flush_parent(active)
            self._active_parent = None
        for key in list(self._parents):
            self._flush_parent(key)

    def _parse_single(self, path: str) -> list[Data]:
        filename = os.path.basename(path)

        digest = hashlib.sha1()
        with open(path, "rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        doc_hash = digest.hexdigest()[:16]

        converter = self._get_converter()
        start = int(self.page_from or 0)
        end = int(self.page_to or 0)

        kwargs = {}
        if start and end and end >= start:
            kwargs["page_range"] = (start, end)
        elif start:
            kwargs["page_range"] = (start, 2_147_483_647)

        self.log(f"Docling: разбираю {filename} (page_range={kwargs.get('page_range')})")

        page_range = kwargs.get("page_range")
        planned_total = (
            page_range[1] - page_range[0] + 1
            if page_range and page_range[1] < 2_000_000
            else None
        )
        self._send_progress(
            "parsing", done=0, total=planned_total, message="старт разбора", force=True
        )

        progress_callback = self._make_progress_callback()
        if progress_callback is not None:
            kwargs["progress_callback"] = progress_callback

        try:
            result = converter.convert(path, **kwargs)
        except TypeError:
            # Старая версия Docling без progress_callback — разбор без прогресса
            # важнее, чем отсутствие прогресса.
            kwargs.pop("progress_callback", None)
            result = converter.convert(path, **kwargs)

        doc = result.document

        self._send_progress(
            "chunking", message="разбор структуры и нарезка", force=True
        )

        version = (self.doc_version or "").strip() or self._detect_version(doc, doc_hash)

        meta = {
            "doc_id": (self.doc_id or "document").strip(),
            "doc_title": (self.doc_title or filename).strip(),
            "doc_short": (self.doc_short or self.doc_id or "Документ").strip(),
            "doc_version": version,
            "doc_hash": doc_hash,
            "filename": filename,
            "file_path": path,
            "page_range": f"{start}-{end}" if start else "",
        }
        self._reset_state(meta)

        for item, level in doc.iterate_items():
            self._handle_item(item, level)

        self._flush_table()
        self._flush_clause()
        self._flush_loose()
        self._flush_all_parents()

        self.log(
            f"{filename}: {len(self._chunks)} чанков, редакция {version}"
        )
        self._send_progress(
            "done",
            done=len(self._chunks),
            total=len(self._chunks),
            message=f"готово: {len(self._chunks)} чанков",
            force=True,
        )
        return self._chunks

    def _resolve_paths(self, input_data) -> list[str]:
        """Достаёт пути из Message / DataFrame / Data, как это делает Read File."""
        paths: list[str] = []

        try:
            import pandas as pd

            if isinstance(input_data, pd.DataFrame):
                column = next(
                    (
                        name
                        for name in ("file_path", "files", "path")
                        if name in input_data.columns
                    ),
                    None,
                )
                if column:
                    for value in input_data[column].tolist():
                        candidate = str(value).strip().strip('"').strip("'")
                        if candidate and candidate.lower() != "nan":
                            paths.append(candidate)
                return paths
        except Exception:
            pass

        if isinstance(input_data, (list, tuple)):
            for element in input_data:
                paths.extend(self._resolve_paths(element))
            return paths

        if input_data is None:
            return paths

        payload = getattr(input_data, "data", None)
        if isinstance(payload, dict):
            for key in ("file_path", "path", "files"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    paths.append(value.strip().strip('"').strip("'"))
                    return paths

        candidate = getattr(input_data, "file_path", None) or getattr(
            input_data, "text", None
        )
        if candidate:
            paths.append(str(candidate).strip().strip('"').strip("'"))
        return paths

    def parse(self) -> list[Data]:
        paths = [p for p in self._resolve_paths(self.file_input) if p]

        if not paths:
            self.log("Не найден путь к файлу: подключите выход Read File.")
            return []

        chunks: list[Data] = []
        for path in paths:
            if not os.path.exists(path):
                self.log(f"Файл не найден: {path}")
                continue
            try:
                chunks.extend(self._parse_single(path))
            except Exception as exc:  # noqa: BLE001 - показываем причину в UI
                self.log(f"Ошибка разбора {os.path.basename(path)}: {exc}")

        return chunks









