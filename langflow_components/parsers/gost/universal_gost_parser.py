"""Парсер ГОСТов: Docling (TableFormer ACCURATE) -> плоские чанки.

Компонент жил только внутри Langflow: правки делались в браузере, в
репозитории его не было, и любое пересоздание кубика их теряло. Теперь
исходник здесь и синхронизируется ``tools/sync_flows.py``.

Что было сломано и что исправлено:

* **Шапка таблицы выбрасывалась.** ``_df_to_markdown`` вызывался как
  ``df.to_markdown(index=False, headers=[])``, а пустой список в pandas
  означает «шапку не печатать». В чанк уходило::

      | 10 | 100 | 55 | 4,5 | 7,2 | 7,0 | ...

  Для ГОСТа на сортамент это уничтожает смысл: 10 — номер двутавра,
  100 — высота h, 55 — ширина полки b. Docling кладёт названия колонок в
  ``df.columns`` (``Размеры.h..мм``), теперь они чистятся и печатаются.
* **Первая строка данных становилась шапкой.** ``if not header_end``
  считал законный ``0`` («шапки внутри данных нет») ложью и подставлял
  ``1``. Эта строка повторялась в каждом куске таблицы как заголовок.
* **Не было страниц.** Payload содержал только ``file_path``/``filename``,
  поэтому ответ не мог сослаться на «стр. 2». Теперь пишется
  ``page_from``/``page_to`` из ``item.prov[0].page_no``.

Чего здесь по-прежнему нет по сравнению с ``parsers/eosz``: breadcrumbs
с названием документа, номеров пунктов, parent-чанков и склейки сносок с
таблицей. Для ГОСТов, где ответ почти всегда «значение из таблицы»,
этого хватает; для нормативки с пунктами берите парсер ЕОСЗ.
"""

from lfx.custom.custom_component.component import Component
from lfx.io import BoolInput, HandleInput, IntInput, Output, StrInput
from langflow.schema import Data
import pandas as pd
import io
import os
import re

class UniversalGostParser(Component):
    display_name = "Universal GOST Parser (Docling ACCURATE)"
    description = "Извлекает текст и таблицы с помощью ML-модели Docling (Accurate)"
    icon = "file-text"

    _converter = None
    _enc = None

    inputs = [
        HandleInput(
            name="file_input",
            display_name="File from Read File",
            input_types=["Message", "DataFrame"],
            info="Подключите выход File Path или Files",
        ),
        IntInput(
            name="max_tokens",
            display_name="Max Tokens per Chunk",
            value=1000,
            info=(
                "Размер чанка. 500 — слишком мало для таблиц сортамента: "
                "шапка на 16 колонок занимает 280 токенов, и таблица "
                "разваливается на куски по две строки. 1000 даёт три "
                "куска на всю таблицу."
            ),
        ),
        BoolInput(
            name="row_facts",
            display_name="Row facts (по строке таблицы)",
            value=True,
            info=(
                "Дополнительно к markdown-таблице выдавать по одному чанку "
                "на строку в виде «Номер двутавра 30: Размеры h мм = 300; …; "
                "Масса 1 м = 46,5». Без этого вопрос «какая масса у двутавра "
                "30» не находится: в таблице числа стоят рядом, но ничем не "
                "связаны, и поиск не понимает, что 46,5 относится к 30."
            ),
        ),
        StrInput(
            name="media_url",
            display_name="Media upload URL",
            value="",
            info=(
                "Куда сохранять картинки из документа (схемы, чертежи, "
                "графики). Приложение передаёт сюда адрес своего приёмника "
                "через tweaks. Пусто — картинки пропускаются."
            ),
        ),
        StrInput(
            name="media_token",
            display_name="Media upload token",
            value="",
            info="Токен для приёмника картинок (тот же, что у прогресса ингеста).",
        ),
        IntInput(
            name="max_image_px",
            display_name="Max image side (px)",
            value=1400,
            info=(
                "До какого размера уменьшать картинку перед сохранением. "
                "Схема ГОСТа на 1400 px занимает десятки килобайт вместо "
                "мегабайтов скана, а для чтения с экрана этого хватает."
            ),
        ),
    ]

    outputs = [
        Output(name="chunks", display_name="Parsed Chunks", method="parse"),
    ]

    @classmethod
    def _get_converter(cls):
        if cls._converter is None:
            from docling.document_converter import DocumentConverter, PdfFormatOption
            from docling.datamodel.pipeline_options import PdfPipelineOptions, TableFormerMode
            from docling.datamodel.base_models import InputFormat
            
            # ВКЛЮЧАЕМ РЕЖИМ ВЫСОКОЙ ТОЧНОСТИ ДЛЯ ТАБЛИЦ
            pipeline_options = PdfPipelineOptions()
            pipeline_options.document_timeout = 6000
            pipeline_options.table_structure_options.mode = TableFormerMode.ACCURATE
            # Без этого флага Docling находит PictureItem, но не растрирует
            # его: item.get_image(doc) возвращает None, и схемы ГОСТов
            # теряются (проверено на gost_5781-82: 2 картинки, обе None).
            pipeline_options.generate_picture_images = True
            # Масштаб растеризации. 2.0 — примерно 144 dpi: на чертеже
            # сортамента читаются размеры, а вес остаётся разумным (парсер
            # всё равно уменьшает картинку до max_image_px).
            try:
                pipeline_options.images_scale = 2.0
            except AttributeError:
                pass
            
            cls._converter = DocumentConverter(
                format_options={
                    InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
                }
            )
        return cls._converter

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
        enc = cls._get_encoder()
        if enc:
            try:
                return len(enc.encode(text))
            except Exception:
                pass
        return max(1, int(len(text) / 2.5))

    @staticmethod
    def _normalize_cell(s) -> str:
        s = "" if s is None else str(s)
        s = re.sub(r"-\s*\n\s*", "", s)
        s = re.sub(r"\s+", " ", s)
        return s.strip()

    @staticmethod
    def _clean_column_name(name) -> str:
        """Имя колонки из Docling -> читаемая строка.

        Docling отдаёт шапку таблицы как ``df.columns`` и заменяет в ней
        переносы строк точками: ``Размеры.h..мм``, ``Масса 1 м,.``. Если
        оставить точки, шапка читается как «Размеры.h..мм» и модель
        принимает её за обрывок текста.
        """
        s = "" if name is None else str(name)
        s = re.sub(r"[.\u2026]+", " ", s)
        s = re.sub(r"\s+", " ", s)
        # В таблицах с многоуровневой шапкой Docling склеивает подпись с
        # названием колонки: «Таблица 2 мм показатель качества». Подпись
        # уже стоит в начале чанка, второй раз она не нужна.
        s = re.sub(r"^\s*Таблица\s+\d+[.,:]?\s*", "", s, flags=re.IGNORECASE)
        return s.strip()

    @staticmethod
    def _df_to_markdown(df: pd.DataFrame, columns=None) -> str:
        """Markdown-таблица с названиями колонок.

        Было ``headers=[]`` — pandas понимает это как «шапку не печатать»,
        и в чанк уходили только числа::

            | 10 | 100 | 55 | 4,5 | 7,2 | ...

        Для ГОСТа на сортамент это уничтожает смысл таблицы: 10 — это номер
        двутавра, 100 — высота h, 55 — ширина полки b. Без шапки модель
        не может ни ответить, ни сослаться на столбец.
        """
        try:
            if columns:
                return df.to_markdown(index=False, headers=list(columns))
            return df.to_markdown(index=False)
        except Exception:
            head = "| " + " | ".join(columns) + " |\n" if columns else ""
            return head + df.to_csv(index=False, header=False)

    @staticmethod
    def _is_section(text: str) -> bool:
        return bool(re.match(
            r"^\s*(?:Таблица\s+\d+|\d+(?:\.\d+)*\.?\s+\S|Приложение\s+\d+)",
            text,
            re.IGNORECASE,
        ))

    # ---------- Текст ----------
    def _hard_split(self, text, max_tokens):
        if self.count_tokens(text) <= max_tokens:
            return [text]
        lines = text.split("\n")
        chunks, buf, cur = [], [], 0
        for line in lines:
            lt = self.count_tokens(line)
            if lt > max_tokens:
                if buf:
                    chunks.append("\n".join(buf))
                    buf, cur = [], 0
                chars_per_token = max(1, len(line) // max(lt, 1))
                step = max_tokens * chars_per_token
                for i in range(0, len(line), step):
                    chunks.append(line[i:i + step])
                continue
            if cur + lt > max_tokens and buf:
                chunks.append("\n".join(buf))
                buf, cur = [], 0
            buf.append(line)
            cur += lt
        if buf:
            chunks.append("\n".join(buf))
        return chunks

    def _split_long_text(self, text, max_tokens, overlap_tokens=100):
        sentences = re.split(r"(?<=[.!?])\s+", text)
        expanded = []
        for s in sentences:
            st = self.count_tokens(s)
            if st > max_tokens:
                chars_per_token = max(1, len(s) // st)
                step = max_tokens * chars_per_token
                for i in range(0, len(s), step):
                    expanded.append(s[i:i + step])
            else:
                expanded.append(s)
        sentences = expanded

        chunks, buf, tokens = [], [], 0
        for s in sentences:
            st = self.count_tokens(s)
            if tokens + st > max_tokens and buf:
                chunks.append(" ".join(buf).strip())
                tail, tail_tokens = [], 0
                for prev in reversed(buf):
                    pt = self.count_tokens(prev)
                    if tail_tokens + pt > overlap_tokens:
                        break
                    tail.insert(0, prev)
                    tail_tokens += pt
                buf, tokens = tail, tail_tokens
            buf.append(s)
            tokens += st
        if buf:
            chunks.append(" ".join(buf).strip())
        return chunks

    def _make_text_chunks(self, paragraphs, filename, path):
        """Текстовые чанки из абзацев ``[(текст, страница), …]``.

        Страница нужна в payload: без неё ответ не может сослаться на
        «ГОСТ 8239-89, табл. 1, стр. 2», а пользователь не может проверить
        цитату. Docling отдаёт страницу в ``item.prov[0].page_no``, терять
        её незачем.
        """
        results = []
        buf, buf_tokens = [], 0
        buf_pages: list[int] = []
        last_seen_section = ""
        chunk_section = ""

        def span(pages):
            pages = [p for p in pages if p]
            return (min(pages), max(pages)) if pages else (None, None)

        def emit(sub, section, pages):
            page_from, page_to = span(pages)
            results.append(Data(
                text=sub,
                data={
                    "file_path": path, "filename": filename,
                    "chunk_index": self._next_index(), "block_type": "text",
                    "section": section,
                    "page_from": page_from, "page_to": page_to,
                    "token_count": self.count_tokens(sub),
                },
            ))

        def flush():
            nonlocal buf, buf_tokens, chunk_section, buf_pages
            if not buf:
                return
            text = "\n".join(buf).strip()
            if not text:
                buf, buf_tokens, chunk_section, buf_pages = [], 0, "", []
                return
            for sub in self._hard_split(text, self.max_tokens):
                emit(sub, chunk_section, buf_pages)
            buf, buf_tokens, chunk_section, buf_pages = [], 0, "", []

        for p, page in paragraphs:
            p_tokens = self.count_tokens(p)
            is_sec = self._is_section(p)

            if p_tokens > self.max_tokens:
                flush()
                sub_section = p[:120] if is_sec else last_seen_section
                if is_sec:
                    last_seen_section = p[:120]
                for sub in self._split_long_text(p, self.max_tokens):
                    emit(sub, sub_section, [page])
                continue

            if buf_tokens + p_tokens > self.max_tokens:
                flush()

            if not buf:
                chunk_section = p[:120] if is_sec else last_seen_section
            if is_sec:
                last_seen_section = p[:120]

            buf.append(p)
            buf_pages.append(page)
            buf_tokens += p_tokens

        flush()
        return results

    # ---------- Таблицы ----------
    def _compact_header(self, header: pd.DataFrame) -> pd.DataFrame:
        if header.empty:
            return header
        cols = []
        for c in range(header.shape[1]):
            parts = []
            for r in range(header.shape[0]):
                v = str(header.iloc[r, c]).strip()
                if v and v.lower() != "nan" and not parts.count(v):
                    parts.append(v)
            cols.append(" / ".join(parts))
        return pd.DataFrame([cols], columns=header.columns)

    def _split_header(self, df):
        start = 0
        while start < len(df):
            row_vals = df.iloc[start].astype(str).str.strip().tolist()
            if any(v for v in row_vals):
                break
            start += 1
        df = df.iloc[start:].reset_index(drop=True)
        if df.empty:
            return df, df

        first_col = df.iloc[:, 0].replace("", pd.NA).ffill().fillna("")
        df.iloc[:, 0] = first_col

        data_re = re.compile(r"\d+\s*[-–]\s*\d+")
        header_end = None
        for i in range(len(df)):
            row_str = " | ".join(str(c) for c in df.iloc[i].tolist())
            if len(data_re.findall(row_str)) >= 2:
                header_end = i
                break
        # ``is None``, а не ``not header_end``: 0 — законное значение
        # («шапки внутри данных нет»), но ложное в булевом смысле, поэтому
        # первая строка данных молча становилась шапкой и повторялась в
        # каждом куске таблицы.
        if header_end is None:
            header_end = 0

        return df.iloc[:header_end].reset_index(drop=True), df.iloc[header_end:].reset_index(drop=True)
        
    def _split_row_to_cells(self, header, row, caption_prefix, columns=None):
        """Дробит одну широкую строку на «атомарные» фразы с identity-префиксом."""
        if columns:
            header_vals = list(columns)
        elif not header.empty:
            header_vals = [str(h) for h in header.iloc[0].tolist()]
        else:
            header_vals = []
        row_vals = [str(c) for c in row.tolist()]

        # identity — первые до 2 непустых нечисловых ячеек (Период года, Категория)
        identity_idx = 0
        for i, v in enumerate(row_vals[:2]):
            if v and v.lower() != "nan":
                identity_idx = i + 1
        identity = " | ".join(v for v in row_vals[:identity_idx] if v and v.lower() != "nan")

        facts = []
        for i in range(identity_idx, len(row_vals)):
            h = header_vals[i] if i < len(header_vals) else f"col{i}"
            v = row_vals[i]
            if not v or v.lower() == "nan":
                continue
            facts.append(f"{h}: {v}" if h else v)

        prefix_tokens = self.count_tokens(caption_prefix + identity)
        budget = max(50, self.max_tokens - prefix_tokens - 20)

        chunks, buf, cur = [], [], 0
        for frag in facts:
            ft = self.count_tokens(frag)
            if cur + ft > budget and buf:
                chunks.append(f"{caption_prefix}{identity}\n" + "\n".join(buf))
                buf, cur = [], 0
            buf.append(frag)
            cur += ft
        if buf:
            chunks.append(f"{caption_prefix}{identity}\n" + "\n".join(buf))
        return chunks

    @staticmethod
    def _compact_columns(names, limit: int = 32):
        """Укорачивает названия колонок, чтобы шапка не съедала чанк.

        У таблиц ГОСТа шапка бывает шире данных: 16 колонок по «Справочные
        значения для осей X--X …» — это ~340 токенов из 500, и на строки
        остаётся меньше трети бюджета. Таблица сортамента разваливалась на
        12 кусков по две строки.

        Одинаковые после обрезки названия нумеруются, иначе в шапке
        окажется четыре столбца «Справочные знач…» и модель не поймёт,
        какой из них какой.
        """
        out, seen = [], {}
        for name in names:
            name = str(name)
            short = name if len(name) <= limit else name[:limit].rstrip() + "…"
            if short in seen:
                seen[short] += 1
                short = f"{short.rstrip('…')} ({seen[short]})"
            else:
                seen[short] = 1
            out.append(short)
        return out

    # Однобуквенные обозначения размеров в ГОСТах на сортамент. В шапке
    # Docling пишет «Размеры h мм», и модель не связывает это с вопросом
    # «какая высота у двутавра 40», хотя ответ в строке есть. Пояснение
    # добавляется к названию, а не заменяет его: если буква в этом
    # стандарте значит другое, исходное название остаётся на месте.
    DIMENSION_HINTS = {
        "h": "высота",
        "b": "ширина полки",
        # Docling читает латинскую «b» как кириллическую «Ь» — в шапке
        # ГОСТ 8239-89 стоит именно «Размеры Ь мм».
        "Ь": "ширина полки",
        "s": "толщина стенки",
        "t": "толщина полки",
        "d": "диаметр",
        "R": "радиус закругления",
        "r": "радиус",
    }

    @classmethod
    def _fact_name(cls, name: str) -> str:
        """«Размеры h мм» -> «Размеры h мм (высота)»."""
        if len(name) > 40:
            return name
        for letter, word in cls.DIMENSION_HINTS.items():
            if word in name.lower():
                return name
            if re.search(rf"(?<![А-Яа-яA-Za-z]){letter}(?![А-Яа-яA-Za-z])", name):
                return f"{name} ({word})"
        return name

    def _row_facts(self, df, columns, caption, meta):
        """По одному чанку на строку таблицы — «значение относится к ключу».

        Замер на ГОСТ 8239-89 без этого: вопрос «какая масса 1 метра у
        двутавра 30» не попадал в таблицу вообще (hit@1 2/6 на шести
        вопросах про значения). В markdown-таблице строка выглядит как
        ``| 30 | 300 | 145 | 6 | 9 | 13 | 5 | 40,2 | 46,5 | …`` — числа
        стоят рядом, но ничем не связаны: ни dense-вектор, ни BM25 не
        понимают, что 46,5 относится к 30.

        Здесь та же строка превращается в предложение, где ключ и значения
        названы словами:

            Таблица 1. Номер двутавра 30: Размеры h мм = 300;
            Размеры b мм = 145; Масса 1 м = 46,5

        Первая колонка считается ключом строки. Если она длинная (это не
        номер, а описание), факты не строятся: ключом такую ячейку назвать
        нельзя, и чанк вышел бы бессмысленным.
        """
        results = []
        if df.empty or not columns or len(df) > 300:
            return results

        id_col = columns[0]
        for idx, (_, row) in enumerate(df.iterrows()):
            vals = [str(c).strip() for c in row.tolist()]
            if not any(vals):
                continue
            ident = vals[0]
            if not ident or ident.lower() == "nan" or len(ident) > 30:
                continue
            # В таблицах с многоуровневой шапкой Docling оставляет в теле
            # строку-подпись («Таблица 2 …»). Ключом строки она не является,
            # и без отсева чанк начинался бы с «Таблица 2. Таблица 2 …».
            if ident.lower().startswith(("таблица", "продолжение", "примечан")):
                continue

            facts = [
                f"{self._fact_name(name)} = {value}"
                for name, value in zip(columns[1:], vals[1:])
                if value and value.lower() != "nan"
            ]
            if not facts:
                continue

            head = f"{id_col} {ident}"
            if caption and caption.lower() not in head.lower():
                head = f"{caption}. {head}"
            prefix = head + ": "

            buf, cur = [], 0
            budget = max(60, self.max_tokens - self.count_tokens(prefix))
            for fact in facts:
                ft = self.count_tokens(fact) + 2
                if buf and cur + ft > budget:
                    text = prefix + "; ".join(buf)
                    results.append(self._fact_chunk(text, meta, caption, idx))
                    buf, cur = [], 0
                buf.append(fact)
                cur += ft
            if buf:
                text = prefix + "; ".join(buf)
                results.append(self._fact_chunk(text, meta, caption, idx))
        return results

    def _fact_chunk(self, text, meta, caption, row_index):
        return Data(
            text=text,
            data={
                **meta, "block_type": "row_fact",
                "table_caption": caption, "row_index": row_index,
                "token_count": self.count_tokens(text),
            },
        )

    def _next_index(self) -> int:
        """Сквозной номер чанка внутри файла.

        Раньше номер был локальным счётчиком `_make_text_chunks`, поэтому
        после каждой таблицы он начинался заново, а табличные чанки и
        `row_fact` не получали номера вовсе. Ингест строит point id как
        ``uuid5(filename::chunk_index::text[:300])`` — при ``chunk_index=None``
        id зависит только от начала текста, и у таблиц с длинной шапкой
        все части совпадали: 161 чанк превращался в 156 точек, 5 терялись
        молча.
        """
        self._seq = getattr(self, "_seq", 0) + 1
        return self._seq - 1

    def _make_table_chunks(self, df, caption, meta):
        """Таблица в двух видах: markdown-куски + факты по строкам.

        Markdown нужен, чтобы модель видела таблицу целиком (сравнить
        строки, найти минимум). Факты по строкам нужны, чтобы находился
        сам вопрос «какая масса у двутавра 30».
        """
        results = self._table_parts(df, caption, meta)
        if getattr(self, "row_facts", True):
            results.extend(self._facts_for_table(df, caption, meta))
        # Номер ставится здесь, а не в каждом месте создания: точки без
        # chunk_index схлопываются по point id (см. _next_index).
        for item in results:
            item.data["chunk_index"] = self._next_index()
        return results

    def _facts_for_table(self, df, caption, meta):
        columns = None
        if not df.empty and not all(str(c).strip().isdigit() for c in df.columns):
            columns = [self._clean_column_name(c) for c in df.columns]
        if not columns:
            return []
        try:
            clean = df.map(self._normalize_cell)
        except AttributeError:
            clean = df.applymap(self._normalize_cell)
        return self._row_facts(clean, columns, caption, meta)

    def _table_parts(self, df, caption, meta):
        results = []
        if df.empty:
            return results

        # Шапку Docling отдаёт в ``df.columns``: «Номер двутавра»,
        # «Размеры h мм», «Масса 1 м». Если колонки безымянные (0, 1, 2…),
        # значит шапку он не распознал и она лежит первой строкой данных —
        # тогда её ищем через _split_header.
        columns = None
        if not all(str(c).strip().isdigit() for c in df.columns):
            columns = [self._clean_column_name(c) for c in df.columns]

        try:
            df = df.map(self._normalize_cell)
        except AttributeError:
            df = df.applymap(self._normalize_cell)

        if columns:
            header = df.iloc[:0]
            data = df
        else:
            header, data = self._split_header(df)

        caption_prefix = f"{caption}\n\n" if caption else ""

        def render(hdf):
            return self._df_to_markdown(hdf) if not hdf.empty else ""

        header_md = (
            self._df_to_markdown(df.iloc[:0], columns) if columns else render(header)
        )
        header_tokens = self.count_tokens(caption_prefix + header_md)

        if header_tokens > self.max_tokens * 0.6:
            if columns:
                # Шапка шире трети чанка — режем названия, пока не влезет.
                for limit in (32, 24, 16):
                    compact_cols = self._compact_columns(columns, limit)
                    compact_md = self._df_to_markdown(df.iloc[:0], compact_cols)
                    ct = self.count_tokens(caption_prefix + compact_md)
                    if ct < header_tokens:
                        columns, header_md, header_tokens = compact_cols, compact_md, ct
                    if header_tokens <= self.max_tokens * 0.4:
                        break
            elif not header.empty:
                compact = self._compact_header(header)
                compact_md = render(compact)
                ct = self.count_tokens(caption_prefix + compact_md)
                if ct < header_tokens:
                    header, header_md, header_tokens = compact, compact_md, ct

        full_md = caption_prefix + self._df_to_markdown(df, columns)
        if self.count_tokens(full_md) <= self.max_tokens:
            results.append(Data(
                text=full_md,
                data={**meta, "block_type": "table", "part": "full",
                      "table_caption": caption,
                      "token_count": self.count_tokens(full_md)},
            ))
            return results

        budget = self.max_tokens - header_tokens - 20

        current_rows, current_tokens = [], 0
        part_idx, row_start = 0, 0

        def flush_part():
            nonlocal current_rows, current_tokens, part_idx, row_start
            if not current_rows:
                return
            body_md = "\n".join(current_rows)
            text = f"{caption_prefix}{header_md}\n{body_md}" if header_md else f"{caption_prefix}{body_md}"
            
            # ФИКС: Если чанк влезает — отдаем как есть, без жесткого дробления
            if self.count_tokens(text) <= self.max_tokens:
                results.append(Data(
                    text=text,
                    data={**meta, "block_type": "table", "part": f"part_{part_idx}",
                          "table_caption": caption,
                          "row_range": f"{row_start}-{row_start + len(current_rows) - 1}",
                          "token_count": self.count_tokens(text)},
                ))
                part_idx += 1
            else:
                # Если вдруг всё равно превысил (из-за огромной шапки)
                for sub in self._hard_split(text, self.max_tokens):
                    results.append(Data(
                        text=sub,
                        data={**meta, "block_type": "table", "part": f"part_{part_idx}",
                              "table_caption": caption,
                              "row_range": f"{row_start}-{row_start + len(current_rows) - 1}",
                              "token_count": self.count_tokens(sub)},
                    ))
                    part_idx += 1
            row_start += len(current_rows)
            current_rows, current_tokens = [], 0

        for _, row in data.iterrows():
            row_str = " | ".join(str(c) for c in row.tolist())
            
            # ФИКС: Если строка похожа на примечание (много текста, слова "Примечан", "скобках")
            # Мы не пытаемся её атомарно дробить, а просто режем как обычный текст.
            if "Примечан" in row_str or "скобках" in row_str or len(row_str) > 600:
                flush_part()
                text = f"{caption_prefix}{row_str}"
                for sub in self._hard_split(text, self.max_tokens):
                    results.append(Data(
                        text=sub,
                        data={**meta, "block_type": "table", "part": f"part_{part_idx}_note",
                              "table_caption": caption,
                              "token_count": self.count_tokens(sub)},
                    ))
                    part_idx += 1
                continue

            row_md = "| " + " | ".join(str(c) for c in row.tolist()) + " |"
            rt = self.count_tokens(row_md)

            if rt > budget:
                flush_part()
                for sub in self._split_row_to_cells(header, row, caption_prefix, columns):
                    results.append(Data(
                        text=sub,
                        data={**meta, "block_type": "table", "part": f"part_{part_idx}_row",
                              "table_caption": caption,
                              "token_count": self.count_tokens(sub)},
                    ))
                    part_idx += 1
                continue

            if current_tokens + rt > budget:
                flush_part()
            current_rows.append(row_md)
            current_tokens += rt
        flush_part()
        return results

    # ---------- Парсинг ----------
    @staticmethod
    def _page_of(item):
        """Номер печатной страницы элемента (1-based, как в PDF)."""
        prov = getattr(item, "prov", None) or []
        for p in prov:
            page = getattr(p, "page_no", None)
            if page:
                return page
        return None

    # ---------- Картинки ----------
    #
    # Схемы, чертежи профилей и графики Docling отдаёт как PictureItem: текст
    # в них не читается, поэтому без картинки чанк «Схема сортамента»
    # бесполезен. Хранить байты в Qdrant нельзя (payload сериализуется и
    # индексируется), поэтому отправляем их в приложение, а в чанк кладём
    # ссылку /media/<sha256>. Дедупликацию делает приложение по хэшу: при
    # переингесте та же схема не сохраняется второй раз.

    # Подпись к рисунку в ГОСТах: «Рисунок 1 — …», «Рис. 2», «Схема …».
    RE_PICTURE_CAPTION = re.compile(
        r"^\s*(Рис(?:унок|\.)?\s*\d*|Схема|Чертёж|Эскиз|График)\b",
        re.IGNORECASE,
    )

    # Признаки титульного листа. Скан титула Docling тоже отдаёт как
    # PictureItem, но текста в нём нет — он уже есть в текстовом слое, а
    # картинка весит сотни килобайт и в ответе бесполезна.
    RE_TITLE_PAGE = re.compile(
        r"УДК|ГОСУДАРСТВЕННЫЙ\s+СТАНДАРТ|Издание\s+официальное",
        re.IGNORECASE,
    )

    # Доля площади страницы, выше которой PictureItem — это скан всей
    # страницы, а не схема. Замер по ГОСТам 8239-89 и 5781-82: настоящие
    # схемы занимают 1–23 % страницы, поэтому 50 % — порог с запасом.
    FULL_PAGE_RATIO = 0.5

    # Картинки мельче этого по длинной стороне — декоративные линейки и
    # эмблемы: информации в них нет, а место в чанке они занимают.
    MIN_IMAGE_SIDE = 80

    @staticmethod
    def _page_area_ratio(item, doc) -> float:
        """Какую долю страницы занимает картинка. 0.0 — посчитать нельзя.

        Нужен, чтобы отличить схему от скана целой страницы: у скана
        провенанс покрывает страницу целиком.
        """
        prov = (getattr(item, "prov", None) or [None])[0]
        if prov is None or getattr(prov, "bbox", None) is None:
            return 0.0
        page = getattr(doc, "pages", {}).get(getattr(prov, "page_no", None))
        if page is None or getattr(page, "size", None) is None:
            return 0.0
        b = prov.bbox
        # Ось Y в Docling направлена вверх, поэтому b < t: берём модуль,
        # чтобы не зависеть от направления оси в конкретной версии.
        bw = abs(b.r - b.l)
        bh = abs(b.b - b.t)
        pw, ph = page.size.width, page.size.height
        if not pw or not ph:
            return 0.0
        return (bw * bh) / float(pw * ph)

    def _image_limit(self) -> int:
        try:
            return max(200, int(getattr(self, "max_image_px", 1400) or 1400))
        except (TypeError, ValueError):
            return 1400

    def _prepare_image(self, item, doc):
        """PictureItem → (bytes, mime, width, height) или None.

        Уменьшаем до ``max_image_px`` по длинной стороне: скан на 300 dpi
        весит мегабайты, а для чтения схемы с экрана хватает 1400 px. Это
        ещё и защита приёмника — у него лимит на размер файла.
        """
        try:
            from PIL import Image
        except ImportError:
            return None

        try:
            image = item.get_image(doc)
        except Exception as e:  # noqa: BLE001
            self.log(f"Не удалось извлечь картинку: {e}")
            return None
        if image is None:
            return None

        width, height = image.size

        # Декоративные линейки и эмблемы: текста нет, место занимают.
        if max(width, height) < self.MIN_IMAGE_SIDE:
            self.log(
                f"Картинка пропущена: {width}×{height} px — мельче "
                f"{self.MIN_IMAGE_SIDE}, это декоративный элемент"
            )
            return None

        # Скан целой страницы (титул): текст из неё уже разобран как текст,
        # а картинка весит сотни килобайт и ничего не добавляет к ответу.
        ratio = self._page_area_ratio(item, doc)
        if ratio >= self.FULL_PAGE_RATIO:
            self.log(
                f"Картинка пропущена: занимает {ratio * 100:.0f}% страницы — "
                f"это скан целой страницы"
            )
            return None

        limit = self._image_limit()
        if max(width, height) > limit:
            scale = limit / float(max(width, height))
            new_size = (max(1, int(width * scale)), max(1, int(height * scale)))
            image = image.resize(new_size, Image.LANCZOS)
            width, height = image.size

        # PNG без потерь: на чертежах важны тонкие линии, JPEG их размывает.
        # Но RGBA/палитровые картинки переводим в PNG, остальные — в JPEG.
        buffer = io.BytesIO()
        if image.mode in ("RGBA", "LA", "P"):
            image = image.convert("RGBA")
            image.save(buffer, format="PNG", optimize=True)
            mime = "image/png"
        else:
            image = image.convert("RGB")
            image.save(buffer, format="JPEG", quality=88, optimize=True)
            mime = "image/jpeg"

        return buffer.getvalue(), mime, width, height

    def _upload_image(self, data: bytes, mime: str, caption: str,
                      filename: str, page, width: int, height: int):
        """Отправляет картинку в приложение. None — не приняли.

        Сбой загрузки не должен ронять разбор документа: без картинки чанк
        останется текстовым, а это лучше, чем потерять весь ГОСТ.
        """
        url = (getattr(self, "media_url", "") or "").strip()
        if not url or not data:
            return None

        import base64
        import json
        import urllib.request

        body = json.dumps({
            "data": base64.b64encode(data).decode("ascii"),
            "mime": mime,
            "caption": caption,
            "filename": filename,
            "page": page,
            "width": width,
            "height": height,
        }).encode("utf-8")

        request = urllib.request.Request(
            url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-Progress-Token": (getattr(self, "media_token", "") or ""),
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                payload = json.load(response)
        except Exception as e:  # noqa: BLE001
            self.log(f"Картинка не сохранена ({filename}, стр. {page}): {e}")
            return None

        if not payload.get("stored"):
            return None
        return payload

    @staticmethod
    def _picture_caption(paragraphs) -> str:
        """Подпись рисунка из последнего абзаца перед ним.

        В ГОСТах подпись стоит перед схемой («Рисунок 1 — Сортамент…»).
        Если последний абзац не похож на подпись, оставляем пустую строку:
        придумывать подпись нельзя, она попадёт в цитату.
        """
        if not paragraphs:
            return ""
        last = (paragraphs[-1][0] or "").strip()
        if UniversalGostParser.RE_PICTURE_CAPTION.match(last) and len(last) < 300:
            return last
        return ""

    def _attach_images(self, results, pictures, filename=""):
        """Прикрепляет картинки к чанкам и дописывает markdown-ссылки.

        Картинка относится к ближайшему следующему чанку: Docling отдаёт
        элементы в порядке документа, поэтому схема обычно стоит перед
        таблицей сортамента, которую поясняет. Если подходящего чанка нет
        (картинка в конце файла), ссылка уходит в последний чанк — лучше
        показать её там, чем потерять.

        Загрузка в приложение происходит здесь, а не при разборе: скан
        титульного листа отсеивается только на этом шаге, и грузить его в
        базу, чтобы потом не сослаться, незачем.
        """
        if not pictures or not results:
            return results

        for picture in pictures:
            page = picture.get("page") or 0
            target = None
            for data in results:
                chunk_page = (data.data or {}).get("page_from") or 0
                if chunk_page >= page:
                    target = data
                    break
            if target is None:
                target = results[-1]

            # Титул из DOCX приходит без номера страницы, а текстовый слой
            # рядом — «УДК … ГОСУДАРСТВЕННЫЙ СТАНДАРТ». Такой скан в ответе
            # бесполезен: всё, что на нём есть, уже в тексте чанка.
            if not page:
                head = (target.text or "")[:300]
                if self.RE_TITLE_PAGE.search(head):
                    self.log(
                        "Картинка пропущена: похожа на скан титульного листа "
                        f"({picture.get('width')}×{picture.get('height')})"
                    )
                    continue

            raw = picture.get("raw") or b""
            stored = self._upload_image(
                raw,
                picture.get("mime") or "image/jpeg",
                picture.get("caption") or "",
                filename,
                page,
                picture.get("width"),
                picture.get("height"),
            )
            if not stored:
                continue
            self.log(
                f"Картинка сохранена: стр. {page}, "
                f"{picture.get('width')}×{picture.get('height')}, "
                f"{len(raw) // 1024} КБ"
            )

            caption = picture.get("caption") or "Изображение из документа"
            markdown = f"![{caption}]({stored['url']})"
            target.text = f"{markdown}\n\n{target.text}"
            data = dict(target.data or {})
            data["image_url"] = stored["url"]
            data["image_sha"] = stored["sha"]
            data["image_caption"] = caption
            if picture.get("width"):
                data["image_width"] = picture["width"]
            if picture.get("height"):
                data["image_height"] = picture["height"]
            target.data = data

        return results

    def _parse_single(self, path: str):
        filename = os.path.basename(path)
        converter = self._get_converter()

        # Номера чанков сквозные по файлу: локальные счётчики в разных
        # методах давали совпадающие chunk_index, а от него зависит point id.
        self._seq = 0

        try:
            result = converter.convert(path)
        except Exception as e:
            self.log(f"Ошибка Docling: {e}")
            return []

        doc = result.document
        results = []

        paragraphs = []
        table_counter = 0
        pictures: list[dict] = []

        for item, level in doc.iterate_items():
            from docling_core.types.doc import PictureItem, TableItem, TextItem

            if isinstance(item, TextItem):
                if item.text.strip():
                    paragraphs.append((item.text.strip(), self._page_of(item)))

            elif isinstance(item, PictureItem):
                # Схема или чертёж: текст из неё не извлекается, поэтому
                # сохраняем картинку и прикрепим её к ближайшему чанку.
                page = self._page_of(item)
                caption = self._picture_caption(paragraphs)
                prepared = self._prepare_image(item, doc)
                if prepared is None:
                    continue
                raw, mime, width, height = prepared
                # В приложение не отправляем сразу: скан титула отсеивается
                # только когда видно, в какой чанк он попал бы. Иначе в базе
                # остаются картинки, на которые никто не ссылается.
                pictures.append({
                    "raw": raw, "mime": mime, "page": page,
                    "caption": caption, "width": width, "height": height,
                })

            elif isinstance(item, TableItem):
                # 1. Сохраняем накопленный текст
                if paragraphs:
                    results.extend(self._make_text_chunks(paragraphs, filename, path))

                page = self._page_of(item)
                try:
                    df = item.export_to_dataframe(doc=doc)
                except Exception as e:
                    self.log(f"Ошибка извлечения таблицы: {e}")
                    table_counter += 1
                    paragraphs = []
                    continue

                if df.empty or df.shape[1] < 2:
                    table_counter += 1
                    paragraphs = []
                    continue

                # 2. Ищем подпись (ищем "Таблица N" в последних 5 абзацах)
                caption = f"Таблица {table_counter + 1}"
                for p, _page in reversed(paragraphs[-5:]):
                    if re.search(r'Табл(?:ица)?\s+\d+', p, re.IGNORECASE):
                        caption = p
                        break

                results.extend(self._make_table_chunks(
                    df, caption,
                    {
                        "file_path": path, "filename": filename,
                        "table_id": table_counter,
                        "page_from": page, "page_to": page,
                    },
                ))

                # 3. Очищаем буфер, так как таблица завершена
                paragraphs = []
                table_counter += 1

        if paragraphs:
            results.extend(self._make_text_chunks(paragraphs, filename, path))

        # Картинки прикрепляем в конце: чанки уже собраны, и видно, какой из
        # них стоит на той же странице, что и схема.
        if pictures:
            self.log(f"Найдено картинок: {len(pictures)}")
            results = self._attach_images(results, pictures, filename)

        return results

    def parse(self) -> list[Data]:
        input_data = self.file_input
        import pandas as pd

        if isinstance(input_data, pd.DataFrame):
            all_results = []
            path_col = next((c for c in ("file_path", "files", "path") if c in input_data.columns), None)
            if path_col:
                for _, row in input_data.iterrows():
                    path = str(row[path_col]).strip().strip('"').strip("'")
                    if path: all_results.extend(self._parse_single(path))
            return all_results

        msg = input_data
        if isinstance(msg, (list, tuple)): msg = msg[0] if msg else None
        if msg is None: return []
        
        file_path = getattr(msg, "file_path", None) or getattr(msg, "text", None)
        if not file_path:
            return []
            
        path = str(file_path).strip().strip('"').strip("'")
        return self._parse_single(path)