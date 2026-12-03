"""Широкая таблица в ответе модели не должна разъезжать вёрстку чата.

Модель отвечает таблицами из ГОСТ, где у двутавров 15+ колонок. В пузыре
шириной 75% такая таблица не ужималась: колонки имеют минимальную ширину,
поэтому таблица вылезала за фон сообщения и растягивала всю переписку по
горизонтали — появлялась полоса прокрутки у всего чата, а текст уезжал
вправо вместе с ней.

Лечится не запретом широких таблиц, а переносом прокрутки внутрь таблицы:
``display:block`` + ``width:max-content`` + ``max-width:100%`` +
``overflow-x:auto``. Сообщению с таблицей дополнительно отдаётся вся ширина
пузыря (``:has(table)``), иначе в 75% видно девять столбцов из пятнадцати.

Здесь зафиксировано и то, и другое: правила есть в обоих шаблонах, а
настоящий браузер подтверждает, что переписка не переполняется по ширине,
таблица прокручивается внутри себя и не растягивает пузырь.
"""

import html as html_mod
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from templating import templates

ROOT = Path(__file__).resolve().parent.parent
CHAT = ROOT / "templates" / "chat.html"
EMBED = ROOT / "templates" / "embed_chat.html"
ADMIN = ROOT / "templates" / "admin_history.html"

WIDE_COLUMNS = 15


def find_chromium():
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    return None


def rendered_css(template: str, ctx: dict) -> str:
    """CSS страницы после Jinja — проверяем то, что реально уедет в браузер."""
    page = templates.TemplateResponse(template, ctx).body.decode()
    return "\n".join(re.findall(r"<style>(.*?)</style>", page, re.S))


def chat_css() -> str:
    return rendered_css("chat.html", {
        "flow_id": "flow-1",
        "chat": SimpleNamespace(id="chat-1"),
        "files_allowed": [],
        "files_detailed_hint": "",
        "files_accept": "",
        "files_hint": "",
        "chats": [],
        "name": "Агент",
        "user": {"username": "admin"},
        "messages": [],
        "supports_files": False,
        "show_thinking": False,
    })


def embed_css() -> str:
    return rendered_css("embed_chat.html", {
        "flow_id": "flow-1",
        "chat_id": "chat-1",
        "agent_name": "Агент",
        "messages": [],
        "full_url": "/embed/sso/flow-1/chat-1",
        "embed_user": "ivanov",
        "show_thinking": False,
    })


def admin_page(rows=None) -> str:
    """Полная страница журнала — с настоящими стилями и разметкой записи."""
    rows = rows if rows is not None else [
        SimpleNamespace(
            id=1, user_id="ivanov", flow_id="9aa2b58e-b49b", chat_title="Двутавр",
            action="send", created_at=None, original_question=None,
            question="Укажите $I_x$",
            thinking=None,
            answer="Момент инерции: 1840 см$^4$",
            replaced_answer=None,
        )
    ]
    ctx = {
        "user": {"username": "admin"},
        "active_menu": "history",
        "rows": rows,
        "users": ["ivanov"],
        "flow_ids": ["flow-1"],
        "filters": {"user": "", "from": "", "to": "", "flow": "", "sort": "desc"},
        "page": 1, "per_page": 50, "pages": 1, "total": len(rows), "cfg_tz": 3,
        "stats": {"min_dt": None, "max_dt": None, "total_all": len(rows)},
        "sizes": {"log": 1, "messages": 1, "chats": 1, "publications": 1, "total": 4},
    }
    return templates.TemplateResponse("admin_history.html", ctx).body.decode()


def admin_css() -> str:
    return "\n".join(re.findall(r"<style>(.*?)</style>", admin_page(), re.S))



def wide_table(columns: int = WIDE_COLUMNS) -> str:
    head = "".join(f"<th>Колонка {i} с длинным заголовком</th>" for i in range(columns))
    rows = "".join(
        "<tr>" + "".join(f"<td>{r}{c}</td>" for c in range(columns)) + "</tr>"
        for r in range(3)
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{rows}</tbody></table>"


NARROW_TABLE = (
    "<table><thead><tr><th>Номер</th><th>h, мм</th></tr></thead>"
    "<tbody><tr><td>20</td><td>200</td></tr></tbody></table>"
)

PROBE_TEMPLATE = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<style>{css}</style></head><body>
<div class="messages" id="msgs">
  <div class="msg bot" id="wide"><div class="content">{wide}</div></div>
  <div class="msg bot" id="narrow"><div class="content">{narrow}</div></div>
  <div class="msg bot" id="plain"><div class="content"><p>просто текст</p></div></div>
</div>
<pre id="out"></pre>
<script>
function box(el) {{
    var r = el.getBoundingClientRect();
    return {{w: Math.round(r.width), right: Math.round(r.right), left: Math.round(r.left)}};
}}
var msgs = document.getElementById('msgs');
var wideMsg = document.getElementById('wide');
var wideTable = wideMsg.querySelector('table');
var narrowTable = document.getElementById('narrow').querySelector('table');
document.getElementById('out').textContent = JSON.stringify({{
    msgs: {{client: msgs.clientWidth, scroll: msgs.scrollWidth}},
    wideMsg: box(wideMsg),
    wideTable: box(wideTable),
    wideTableScroll: wideTable.scrollWidth,
    narrowTable: box(narrowTable),
    plainMsg: box(document.getElementById('plain')),
    docScroll: document.documentElement.scrollWidth
}});
</script></body></html>
"""


def measure(css: str, width: int) -> dict:
    page = PROBE_TEMPLATE.format(css=css, wide=wide_table(), narrow=NARROW_TABLE)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "probe.html"
        path.write_text(page, encoding="utf-8")
        proc = subprocess.run(
            [
                find_chromium(),
                "--headless=new",
                "--no-sandbox",
                "--allow-file-access-from-files",
                f"--window-size={width},900",
                "--virtual-time-budget=4000",
                "--dump-dom",
                path.as_uri(),
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
    match = re.search(r'<pre id="out">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        raise AssertionError(
            f"проба не отдала замеры:\n{proc.stdout[:800]}\n{proc.stderr[:800]}"
        )
    return json.loads(html_mod.unescape(match.group(1)))

ADMIN_PROBE = """<template id="wide-tpl">{wide}</template>
<script>
(function () {{
    // Журнал сам перерисовывает .log-md из data-raw, поэтому исходник
    // убираем — иначе таблица из пробы будет затёрта.
    document.querySelectorAll('.log-md').forEach(function (el) {{
        el.removeAttribute('data-raw');
    }});
    function run() {{
        var md = document.querySelector('.log-md');
        if (!md) {{ document.title = 'PROBE: нет .log-md'; return; }}
        md.innerHTML = document.getElementById('wide-tpl').innerHTML;
        var t = md.querySelector('table');
        var row = md.closest('.log-row');
        var card = md.closest('.card');
        function box(e) {{
            var r = e.getBoundingClientRect();
            return {{w: Math.round(r.width), left: Math.round(r.left), right: Math.round(r.right)}};
        }}
        var out = {{
            card: {{client: card.clientWidth, scroll: card.scrollWidth}},
            row: box(row),
            md: box(md),
            mdScroll: md.scrollWidth,
            table: box(t),
            tableScroll: t.scrollWidth,
            doc: document.documentElement.scrollWidth
        }};
        var pre = document.createElement('pre');
        pre.id = 'out';
        pre.textContent = JSON.stringify(out);
        document.body.appendChild(pre);
    }}
    if (document.readyState === 'loading') {{
        document.addEventListener('DOMContentLoaded', run);
    }} else {{
        run();
    }}
}})();
</script>
"""


def measure_admin(width: int) -> dict:
    """Замер на настоящей странице журнала: разметка и стили из шаблонов."""
    page = admin_page()
    script = ADMIN_PROBE.format(wide=wide_table())
    head, sep, tail = page.rpartition("</body>")
    if not sep:
        raise AssertionError("в admin_history.html нет </body>")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "admin.html"
        path.write_text(head + script + sep + tail, encoding="utf-8")
        proc = subprocess.run(
            [
                find_chromium(),
                "--headless=new",
                "--no-sandbox",
                "--allow-file-access-from-files",
                f"--window-size={width},900",
                "--virtual-time-budget=4000",
                "--dump-dom",
                path.as_uri(),
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
    match = re.search(r'<pre id="out">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        raise AssertionError(
            f"проба журнала не отдала замеры:\n{proc.stdout[:800]}\n{proc.stderr[:800]}"
        )
    return json.loads(html_mod.unescape(match.group(1)))




class WideTableRulesTests(unittest.TestCase):
    """Правила есть во всех трёх шаблонах, где показываются ответы модели."""

    def assert_scroll_rule(self, css: str, selector: str):
        rule = re.search(re.escape(selector) + r" \{(.*?)\}", css, re.S)
        self.assertIsNotNone(rule, f"нет правила {selector}")
        body = rule.group(1)
        for decl in ("display: block", "width: max-content", "max-width: 100%",
                     "overflow-x: auto"):
            self.assertIn(decl, body, f"{selector}: нет «{decl}»")

    def test_chat_table_scrolls_inside(self):
        self.assert_scroll_rule(chat_css(), ".msg table")

    def test_chat_bubble_widens_for_table(self):
        # Без :has сообщение с таблицей остаётся в 75% и показывает
        # девять столбцов из пятнадцати.
        self.assertIn(".msg:has(table)", chat_css())

    def test_embed_table_scrolls_inside(self):
        css = embed_css()
        self.assert_scroll_rule(css, ".msg table")
        self.assertIn(".msg:has(table)", css)

    def test_admin_log_table_scrolls_inside(self):
        # В журнале админки тот же рендер: таблица обязана прокручиваться
        # внутри записи, а не растягивать страницу.
        self.assert_scroll_rule(admin_css(), ".log-md table")

    def test_admin_record_shrinks_to_card(self):
        # .log-pair — грид, у элементов min-width:auto: без minmax(0, 1fr)
        # строка растягивалась по таблице и прокручивался весь список.
        css = admin_css()
        self.assertIn("grid-template-columns: minmax(0, 1fr)", css)
        self.assertIn(".log-pair > .log-think { min-width: 0; }", css)


@unittest.skipUnless(find_chromium(), "нет headless-браузера для поведенческого теста")
class WideTableLayoutTests(unittest.TestCase):
    """Замер в браузере: переписка не переполняется, таблица прокручивается."""

    WIDTH = 1200

    @classmethod
    def setUpClass(cls):
        cls.chat = measure(chat_css(), cls.WIDTH)
        cls.embed = measure(embed_css(), cls.WIDTH)

    def assert_no_page_overflow(self, m):
        # Главный симптом дефекта: горизонтальная прокрутка у всей переписки.
        self.assertLessEqual(
            m["msgs"]["scroll"], m["msgs"]["client"] + 1,
            "переписка переполнена по ширине — таблица вылезла за пузырь",
        )
        self.assertLessEqual(
            m["docScroll"], self.WIDTH + 1,
            "страница шире окна — таблица растянула документ",
        )

    def test_chat_no_horizontal_overflow(self):
        self.assert_no_page_overflow(self.chat)

    def test_chat_table_stays_inside_bubble(self):
        m = self.chat
        self.assertLessEqual(
            m["wideTable"]["right"], m["wideMsg"]["right"] + 1,
            "правый край таблицы вышел за фон сообщения",
        )
        self.assertGreaterEqual(m["wideTable"]["left"], m["wideMsg"]["left"] - 1)

    def test_chat_wide_table_scrolls_inside(self):
        m = self.chat
        self.assertGreater(
            m["wideTableScroll"], m["wideTable"]["w"],
            "таблица не прокручивается — колонки смяты вместо прокрутки",
        )

    def test_chat_table_message_gets_full_width(self):
        m = self.chat
        self.assertGreater(
            m["wideMsg"]["w"], m["plainMsg"]["w"],
            "сообщение с таблицей не получило всю ширину пузыря",
        )

    def test_chat_narrow_table_is_not_stretched(self):
        # width:max-content обязателен: без него глобальное table{width:100%}
        # растянуло бы таблицу из двух колонок на всю ширину пузыря.
        m = self.chat
        self.assertLess(
            m["narrowTable"]["w"], m["msgs"]["client"] * 0.9,
            "узкая таблица растянута на всю ширину",
        )

    def test_embed_no_horizontal_overflow(self):
        self.assert_no_page_overflow(self.embed)

    def test_embed_table_stays_inside_bubble(self):
        m = self.embed
        self.assertLessEqual(m["wideTable"]["right"], m["wideMsg"]["right"] + 1)
        self.assertGreater(m["wideTableScroll"], m["wideTable"]["w"])


@unittest.skipUnless(find_chromium(), "нет headless-браузера для поведенческого теста")
class AdminTableLayoutTests(unittest.TestCase):
    """Замер настоящей страницы журнала: таблица целиком доступна админу."""

    WIDTH = 1400

    @classmethod
    def setUpClass(cls):
        cls.m = measure_admin(cls.WIDTH)

    def test_no_horizontal_overflow(self):
        # Было: прокручивался весь список (.card 3431 при 1321), а вместе с
        # ним уезжали заголовок записи и остальной текст.
        m = self.m
        self.assertLessEqual(
            m["card"]["scroll"], m["card"]["client"] + 1,
            "список записей прокручивается по горизонтали",
        )
        self.assertLessEqual(m["doc"], self.WIDTH + 1, "страница шире окна")

    def test_record_fits_card(self):
        m = self.m
        self.assertLessEqual(
            m["md"]["w"], m["card"]["client"] + 1,
            "запись с таблицей шире карточки — грид не даёт ей сжаться",
        )

    def test_table_stays_inside_record(self):
        m = self.m
        self.assertLessEqual(
            m["table"]["right"], m["md"]["right"] + 1,
            "правый край таблицы вышел за облако ответа",
        )
        self.assertGreaterEqual(m["table"]["left"], m["md"]["left"] - 1)

    def test_wide_table_is_scrollable(self):
        # Весь контент доступен: колонки не смяты, таблица прокручивается.
        m = self.m
        self.assertGreater(
            m["tableScroll"], m["table"]["w"],
            "таблица не прокручивается — часть колонок недоступна админу",
        )



if __name__ == "__main__":
    unittest.main()

