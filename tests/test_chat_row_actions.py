"""Кнопки «переименовать/удалить» в строке списка чатов.

Раньше они висели поверх строки в правом верхнем углу и появлялись только
по наведению: на длинном названии перекрывали текст, а обнаружить их можно
было, лишь случайно проведя мышью. На тач-устройстве не появлялись вовсе —
наведения там нет.

Теперь это постоянная полоса справа от текста: «переименовать» сверху,
«удалить» снизу, между ними разделитель, от текста полосу отделяет
вертикальная линия. Полоса занимает своё место в сетке, поэтому при
наведении вёрстка не сдвигается и текст не перекрывается.

Тесты держат: разметку (обе кнопки, aria-label), стили (сетка, границы,
приглушённые иконки), поведение в режиме выделения и замеры в браузере.
"""

import html as html_mod
import json
import re
import shutil
import subprocess
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from templating import templates

ROOT = Path(__file__).resolve().parent.parent
CHAT = ROOT / "templates" / "chat.html"

LONG_TITLE = "Очень длинное название чата, которое занимает несколько строк"


def find_chromium():
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    return None


def render_chat() -> str:
    chats = [
        SimpleNamespace(id="c1", title="Тест3",
                        created_at=datetime(2026, 11, 27, 16, 49)),
        SimpleNamespace(id="c2", title=LONG_TITLE,
                        created_at=datetime(2026, 12, 3, 11, 4)),
    ]
    ctx = {
        "flow_id": "flow-1",
        "chat": SimpleNamespace(id="c2"),
        "files_allowed": [".pdf"],
        "files_detailed_hint": "",
        "files_accept": ".pdf",
        "files_hint": "",
        "chats": chats,
        "name": "Агент",
        "user": {"username": "admin"},
        "messages": [],
        "supports_files": False,
        "show_thinking": False,
    }
    page = templates.TemplateResponse("chat.html", ctx).body.decode()
    # В file:// абсолютные /static/... не находятся — иначе иконки не отрисуются.
    static = str(ROOT / "static")
    for attr in ("url('/static/", 'src="/static/', 'href="/static/'):
        page = page.replace(attr, attr.replace("/static/", static + "/"))
    return page


def rules(css: str) -> list[tuple[str, str]]:
    """Все пары (селектор, тело) из CSS-блока шаблона."""
    # Комментарии перед правилом иначе попадают в «селектор» и точное
    # сравнение перестаёт находить правило.
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    out = []
    for match in re.finditer(r"([^{}]+)\{([^{}]*)\}", css, re.S):
        selector = " ".join(match.group(1).split())
        out.append((selector, match.group(2)))
    return out


def rule(css: str, selector: str) -> str:
    """Тело CSS-правила по точному селектору.

    Сравнение точное: иначе ``.chat-item .actions`` нашлось бы внутри
    ``.sidebar.select-mode .chat-item .actions`` и тест читал бы чужое
    правило — с ``display: none`` вместо боевых стилей.
    """
    target = " ".join(selector.split())
    for sel, body in rules(css):
        if target in [" ".join(part.split()) for part in sel.split(",")]:
            return body
    return ""


PROBE = """<pre id="out"></pre>
<style>
    /* Под --virtual-time-budget переходы не проигрываются: computed opacity
       замирает на стартовом значении, и появление полосы не увидеть.
       Для замера анимация не нужна — она и так проверена глазами. */
    * { transition: none !important; animation: none !important; }
</style>
<script>
window.__errs = [];
window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });
document.addEventListener('DOMContentLoaded', function () {
    setTimeout(function () {
        var out = {};
        var row = document.querySelector('.chat-item[data-id="c2"]');
        var acts = row.querySelector('.actions');
        var btns = [].slice.call(acts.querySelectorAll('button'));
        var title = row.querySelector('.title');

        var tr = title.getBoundingClientRect();
        var ar = acts.getBoundingClientRect();
        out.titleRight = Math.round(tr.right);
        out.actionsLeft = Math.round(ar.left);
        out.overlap = out.titleRight > out.actionsLeft;
        out.actionsWidth = Math.round(ar.width);
        out.buttonHeights = btns.map(function (b) { return Math.round(b.getBoundingClientRect().height); });
        out.buttonWidths = btns.map(function (b) { return Math.round(b.getBoundingClientRect().width); });
        out.stacked = out.buttonHeights[0] > 0 && out.buttonWidths[0] < out.actionsWidth;

        // Полоса прозрачна, пока на строке нет курсора, но место занимает.
        // Неактивную строку берём отдельно: у активной может быть свой вид.
        var idleRow = document.querySelector('.chat-item[data-id="c1"]');
        var idleActs = idleRow.querySelector('.actions');
        out.visibleWithoutHover = getComputedStyle(acts).display !== 'none';
        out.idleOpacity = getComputedStyle(idleActs).opacity;
        out.idlePointerEvents = getComputedStyle(idleActs).pointerEvents;
        out.idleWidth = Math.round(idleActs.getBoundingClientRect().width);
        out.iconsPainted = btns.map(function (b) {
            var i = b.querySelector('.ico');
            var cs = getComputedStyle(i);
            return i.getBoundingClientRect().width > 0 && cs.maskImage !== 'none';
        });
        out.separators = {
            fromText: getComputedStyle(acts).borderLeftWidth,
            between: getComputedStyle(btns[1]).borderTopWidth
        };

        // :hover в headless не воспроизвести, но полоса раскрывается и по
        // :focus-within — этот путь и проверяем: Tab доводит до кнопки.
        var idleBtn = idleActs.querySelector('button');
        idleBtn.focus();
        setTimeout(function () {
            out.focusedOpacity = getComputedStyle(idleActs).opacity;
            out.focusedPointerEvents = getComputedStyle(idleActs).pointerEvents;
            out.widthWhileHidden = Math.round(idleActs.getBoundingClientRect().width);
            idleBtn.blur();

            setTimeout(function () {
                out.opacityAfterBlur = getComputedStyle(idleActs).opacity;

                // Клик по «переименовать» открывает редактор, а не уводит из чата.
                btns[0].click();
                setTimeout(function () {
                    out.editing = row.classList.contains('editing');
                    out.actionsHiddenWhileEditing =
                        getComputedStyle(acts).display === 'none';
                    out.titleInputFocused =
                        Boolean(row.querySelector('.title-input'));
                    out.errs = window.__errs;
                    document.getElementById('out').textContent = JSON.stringify(out);
                }, 300);
            }, 200);
        }, 250);
    }, 800);
});
</script>
"""


def probe_state(mouse: bool = True) -> dict:
    """Состояние строки в браузере.

    ``mouse=True`` — эмулируем устройство с мышью: headless Chromium сам
    представляется тач-устройством (``hover: none``), и правило-страховка
    для тача показывало бы полосу всегда, то есть проверять было бы нечего.
    ``mouse=False`` — наоборот, смотрим поведение на тач-экране.
    """
    page = render_chat()
    head, sep, tail = page.rpartition("</body>")
    assert sep, "в chat.html нет </body>"
    args = [
        find_chromium(),
        "--headless=new",
        "--no-sandbox",
        "--allow-file-access-from-files",
        "--window-size=1200,760",
        "--virtual-time-budget=5000",
    ]
    if mouse:
        # primaryPointerType=4 — мышь, primaryHoverType=2 — устройство умеет
        # наведение (см. Blink: PointerType/HoverType).
        args.append(
            "--blink-settings="
            "primaryPointerType=4,availablePointerTypes=4,"
            "primaryHoverType=2,availableHoverTypes=2"
        )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "chat.html"
        path.write_text(head + PROBE + sep + tail, encoding="utf-8")
        proc = subprocess.run(
            args + ["--dump-dom", path.as_uri()],
            capture_output=True,
            text=True,
            timeout=120,
        )
    match = re.search(r'<pre id="out">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        raise AssertionError(
            f"проба строки списка не отдала состояние:\n{proc.stdout[:800]}\n{proc.stderr[:800]}"
        )
    return json.loads(html_mod.unescape(match.group(1)))


class RowActionsMarkupTests(unittest.TestCase):
    def setUp(self):
        self.html = render_chat()

    def row(self) -> str:
        """Разметка одной строки списка — от её начала до начала следующей."""
        start = self.html.find('<div class="chat-item ')
        self.assertGreater(start, 0)
        end = self.html.find('<div class="chat-item ', start + 1)
        return self.html[start:end if end > 0 else len(self.html)]

    def test_both_buttons_are_plain_type_button(self):
        # Вне формы, но type="button" страхует от будущих обёрток.
        row = self.row()
        self.assertEqual(row.count('type="button"'), 2)
        self.assertIn("btn-rename", row)
        self.assertIn("btn-delete", row)

    def test_buttons_are_not_inside_the_link(self):
        # Иначе клик по кнопке уводил бы в чат.
        start = self.html.find('<a class="link"')
        end = self.html.find("</a>", start)
        link = self.html[start:end]
        self.assertNotIn("btn-rename", link)
        self.assertNotIn("btn-delete", link)

    def test_buttons_have_accessible_names(self):
        row = self.row()
        self.assertIn('aria-label="Переименовать чат «Тест3»"', row)
        self.assertIn('aria-label="Удалить чат «Тест3»"', row)

    def test_stock_button_classes_are_gone(self):
        # `secondary`/`danger` из base.html заливали кнопки серым и красным.
        row = self.row()
        self.assertNotIn('class="secondary btn-rename"', row)
        self.assertNotIn('class="danger btn-delete"', row)


class RowActionsStyleTests(unittest.TestCase):
    def setUp(self):
        self.html = render_chat()

    def test_row_is_a_two_column_grid(self):
        body = rule(self.html, ".chat-item")
        self.assertIn("display: grid", body)
        self.assertIn("grid-template-columns: minmax(0, 1fr) auto", body)

    def test_strip_has_vertical_divider_from_text(self):
        body = rule(self.html, ".chat-item .actions")
        self.assertIn("border-left: 1px solid var(--border)", body)
        self.assertIn("width: 34px", body)

    def test_buttons_are_stacked_with_a_separator(self):
        self.assertIn("grid-template-rows: 1fr 1fr",
                      rule(self.html, ".chat-item .actions"))
        self.assertIn(
            ".chat-item .actions button + button { border-top: 1px solid var(--border); }",
            self.html,
        )

    def test_strip_is_hidden_until_hover(self):
        # Место занимает, но сама полоса прозрачна и не ловит клики.
        body = rule(self.html, ".chat-item .actions")
        self.assertIn("opacity: 0", body)
        self.assertIn("pointer-events: none", body)
        # Не `display: none`: иначе появление кнопок сдвигало бы текст.
        self.assertNotIn("display: none", body)
        self.assertNotIn("position: absolute", body)

    def test_hover_and_focus_reveal_the_strip(self):
        # :hover — как просил пользователь, :focus-within — чтобы кнопки
        # оставались доступны с клавиатуры.
        self.assertIn(".chat-item:hover .actions", self.html)
        body = rule(self.html, ".chat-item:focus-within .actions")
        self.assertIn("opacity: 1", body)
        self.assertIn("pointer-events: auto", body)

    def test_touch_devices_keep_the_strip_visible(self):
        # На тач-экране наведения не бывает — иначе чат не переименовать.
        match = re.search(
            r"@media\s*\(hover:\s*none\)\s*\{(.*?)\}\s*\}", self.html, re.S
        )
        self.assertIsNotNone(match, "нет правила для устройств без наведения")
        body = match.group(1)
        self.assertIn("opacity: 1", body)
        self.assertIn("pointer-events: auto", body)

    def test_buttons_themselves_are_not_faded(self):
        # Приглушённость ушла на полосу: отдельная прозрачность кнопок
        # поверх неё давала бы двойное затухание.
        btn = rule(self.html, ".chat-item .actions button")
        self.assertNotIn("opacity", btn)
        self.assertIn("background: transparent", btn)

    def test_hover_colors_use_theme_tokens(self):
        self.assertIn("color: var(--primary)",
                      rule(self.html, ".chat-item .actions .btn-rename:hover"))
        delete = rule(self.html, ".chat-item .actions .btn-delete:hover")
        self.assertIn("color: var(--danger-text)", delete)
        self.assertIn("background: var(--danger-soft)", delete)

    def test_button_focus_is_visible(self):
        # Иконки управляются с клавиатуры — нужен видимый фокус.
        body = rule(self.html, ".chat-item .actions button:focus-visible")
        self.assertIn("outline: 2px solid var(--primary)", body)

    def test_select_mode_still_hides_the_strip(self):
        self.assertIn(
            ".sidebar.select-mode .chat-item .actions { display: none; }",
            self.html,
        )

    def test_select_mode_indent_moved_to_the_link(self):
        # Отступ у самой строки ломал сетку: чекбокс оставался вне колонки.
        self.assertIn(".sidebar.select-mode .chat-item .link { padding-left: 34px; }",
                      self.html)
        self.assertNotIn(".sidebar.select-mode .chat-item { padding-left", self.html)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
@unittest.skipUnless(find_chromium(), "нет headless-браузера")
class RowActionsBehaviourTests(unittest.TestCase):
    """Устройство с мышью: полоса скрыта, пока курсор не на строке."""

    @classmethod
    def setUpClass(cls):
        cls.state = probe_state(mouse=True)

    def test_title_does_not_run_under_the_strip(self):
        self.assertFalse(self.state["overlap"], "кнопки лежат поверх названия")
        self.assertLess(self.state["titleRight"], self.state["actionsLeft"])

    def test_strip_is_invisible_without_hover(self):
        # Место под полосу занято, но сама она не видна и не ловит клики.
        self.assertTrue(self.state["visibleWithoutHover"])
        self.assertEqual(self.state["idleOpacity"], "0")
        self.assertEqual(self.state["idlePointerEvents"], "none")

    def test_strip_keeps_its_width_while_hidden(self):
        # Ширина занята всегда — иначе кнопки при появлении сдвигали бы текст.
        self.assertGreaterEqual(self.state["idleWidth"], 30)
        self.assertEqual(self.state["idleWidth"], self.state["actionsWidth"])

    def test_focus_reveals_the_strip(self):
        # Тот же путь, что и :hover, — строка показывает кнопки, когда в
        # них попал фокус (Tab с клавиатуры).
        self.assertEqual(self.state["focusedOpacity"], "1")
        self.assertEqual(self.state["focusedPointerEvents"], "auto")

    def test_strip_hides_again_after_blur(self):
        self.assertEqual(self.state["opacityAfterBlur"], "0")

    def test_buttons_are_stacked_not_in_a_row(self):
        self.assertTrue(self.state["stacked"], self.state["buttonHeights"])
        self.assertEqual(len(self.state["buttonHeights"]), 2)

    def test_buttons_are_big_enough_to_hit(self):
        for height in self.state["buttonHeights"]:
            self.assertGreaterEqual(height, 30)
        for width in self.state["buttonWidths"]:
            self.assertGreaterEqual(width, 28)

    def test_icons_are_rendered(self):
        self.assertEqual(self.state["iconsPainted"], [True, True])

    def test_divider_and_separator_are_present(self):
        self.assertEqual(self.state["separators"]["fromText"], "1px")
        self.assertEqual(self.state["separators"]["between"], "1px")

    def test_click_on_rename_opens_the_editor(self):
        self.assertTrue(self.state["editing"], "редактор не открылся")
        self.assertTrue(self.state["titleInputFocused"])
        self.assertTrue(self.state["actionsHiddenWhileEditing"])

    def test_no_js_errors(self):
        self.assertEqual(self.state["errs"], [])


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
@unittest.skipUnless(find_chromium(), "нет headless-браузера")
class TouchDeviceBehaviourTests(unittest.TestCase):
    """Тач-экран: наведения не бывает, поэтому полоса видна всегда."""

    @classmethod
    def setUpClass(cls):
        cls.state = probe_state(mouse=False)

    def test_strip_is_visible_without_hover(self):
        self.assertEqual(self.state["idleOpacity"], "1")
        self.assertEqual(self.state["idlePointerEvents"], "auto")

    def test_buttons_are_still_usable(self):
        for height in self.state["buttonHeights"]:
            self.assertGreaterEqual(height, 30)
        self.assertTrue(self.state["editing"])


if __name__ == "__main__":
    unittest.main()