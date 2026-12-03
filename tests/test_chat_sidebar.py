"""Сворачивание списка чатов: интерфейс не должен исчезать целиком.

Реальный дефект: правило

    .chat-layout.hide-sidebar { grid-template-columns: 0 1fr; }
    .chat-layout.hide-sidebar .sidebar { display: none; }

``display: none`` убирает сайдбар из сетки, поэтому ``.chat-main`` становится
первым элементом и попадает в колонку шириной 0. Страница пустеет, а кнопка
возврата живёт внутри этой же нулевой области — выйти нечем, и состояние
ещё и запоминается в localStorage.

Тест держит две вещи: колонка при скрытом сайдбаре остаётся одна, и в
скрипте есть страховка, которая возвращает сайдбар, если область чата
всё-таки оказалась нулевой.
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


def render_chat(chats=None, show_thinking=False) -> str:
    ctx = {
        "flow_id": "flow-1",
        "chat": SimpleNamespace(id="chat-1"),
        "files_allowed": [".pdf"],
        "files_detailed_hint": "",
        "files_accept": ".pdf",
        "files_hint": "",
        # Один чат по умолчанию: без него нечего выделять, и тесты на
        # чекбоксы проверяли бы пустую разметку.
        "chats": chats if chats is not None else [
            SimpleNamespace(id="chat-1", title="Первый", created_at=None),
            SimpleNamespace(id="chat-2", title="Второй", created_at=None),
        ],
        "name": "Агент",
        "user": {"username": "admin"},
        "messages": [],
        "supports_files": False,
        "show_thinking": show_thinking,
    }
    return templates.TemplateResponse("chat.html", ctx).body.decode()


def collapse_rule(css: str) -> str:
    """Возвращает тело правила ``.chat-layout.hide-sidebar``."""
    match = re.search(
        r"\.chat-layout\.hide-sidebar\s*\{([^}]*)\}", css, re.S
    )
    return match.group(1) if match else ""


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class SidebarCollapseTests(unittest.TestCase):
    def setUp(self):
        self.html = render_chat()
        self.rule = collapse_rule(self.html)

    def test_rule_exists(self):
        self.assertTrue(self.rule, "нет правила .chat-layout.hide-sidebar")

    def test_hidden_sidebar_leaves_single_column(self):
        # Одна колонка: единственный оставшийся элемент занимает всю ширину.
        self.assertIn("grid-template-columns: 1fr", self.rule)

    def test_zero_width_column_is_not_used(self):
        # Именно `0 1fr` в паре с display:none и схлопывало интерфейс.
        self.assertNotIn("0 1fr", self.rule)
        self.assertNotRegex(self.rule, r"grid-template-columns:\s*0\b")

    def test_sidebar_is_hidden(self):
        self.assertIn("display: none", self.html)
        self.assertRegex(
            self.html,
            r"\.chat-layout\.hide-sidebar\s+\.sidebar\s*\{[^}]*display:\s*none",
        )

    def test_gap_collapses_with_sidebar(self):
        self.assertIn("gap: 0", self.rule)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class SidebarRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.html = render_chat()

    def test_restore_control_lives_in_main_area(self):
        # Возврат списка обязан быть доступен при свёрнутой панели — значит
        # кнопка не внутри .sidebar, иначе её просто нет на странице.
        main = self.html.split('<section class="chat-main">', 1)
        self.assertEqual(len(main), 2, "нет .chat-main")
        self.assertIn('id="sidebarShowBtn"', main[1].split("</section>", 1)[0])

    def test_collapse_control_lives_in_sidebar(self):
        # Сворачивает панель кнопка в её же шапке: пока панель раскрыта,
        # капсула в шапке чата скрыта.
        side = self.html.split('<aside class="sidebar"', 1)[1].split("</aside>", 1)[0]
        self.assertIn('id="sidebarToggle"', side)
        self.assertIn('id="searchBtn"', side)

    def test_layout_guard_exists(self):
        self.assertIn("function ensureLayoutUsable()", self.html)

    def test_guard_checks_real_width(self):
        guard = self.html.split("function ensureLayoutUsable()", 1)[1]
        guard = guard.split("\n}", 1)[0]
        self.assertIn("getBoundingClientRect().width", guard)
        self.assertIn("applySidebarState(false)", guard)

    def test_guard_resets_saved_state(self):
        guard = self.html.split("function ensureLayoutUsable()", 1)[1]
        guard = guard.split("\n}", 1)[0]
        # Иначе при следующей загрузке сломается снова.
        self.assertIn("localStorage.removeItem(SIDEBAR_KEY)", guard)

    def test_guard_runs_on_load_and_on_toggle(self):
        body = self.html.split("applySidebarState(sidebarHidden);", 1)[1]
        self.assertIn("ensureLayoutUsable();", body.split("if (sidebarToggle)", 1)[0])
        # Переключение живёт в одной функции, её и зовут обе кнопки.
        toggle = self.html.split("function toggleSidebar()", 1)[1]
        toggle = toggle.split("\n}", 1)[0]
        self.assertIn("applySidebarState(sidebarHidden)", toggle)
        self.assertIn("ensureLayoutUsable();", toggle)

    def test_both_toggle_buttons_share_one_handler(self):
        for btn in ("sidebarToggle", "sidebarShowBtn"):
            line = self.html.split(f"{btn}.addEventListener", 1)[1].split("\n", 1)[0]
            self.assertIn("toggleSidebar()", line, btn)

    def test_state_is_persisted_between_pages(self):
        self.assertIn("localStorage.setItem(SIDEBAR_KEY", self.html)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class NavPillTests(unittest.TestCase):
    """В капсуле шапки — возврат списка и «Новый чат», как в DeepSeek."""

    def setUp(self):
        self.html = render_chat()
        header = self.html.split('<div class="chat-header">', 1)
        self.assertEqual(len(header), 2, "нет .chat-header")
        start = header[1].find('class="nav-pill"')
        self.assertTrue(start > 0, "нет капсулы в шапке чата")
        # Тело группы: до закрытия блока с формой нового чата.
        self.pill = header[1][start:header[1].find("</div>", header[1].find(
            'id="newChatForm"', start))]

    def test_group_contains_show_and_new_chat(self):
        self.assertIn('id="sidebarShowBtn"', self.pill)
        self.assertIn('id="newChatBtn"', self.pill)

    def test_duplicates_are_moved_out(self):
        # «Свернуть» и «поиск» переехали в шапку панели: в капсуле они
        # дублировали бы кнопки, которые и так на виду.
        self.assertNotIn('id="sidebarToggle"', self.pill)
        self.assertNotIn('id="searchBtn"', self.pill)

    def test_buttons_are_icon_only(self):
        # Текст в кнопке разрывает «таблетку» — остаются только иконки.
        for icon in ("ico-panel", "ico-message-plus"):
            self.assertIn(icon, self.pill)
        self.assertNotIn("> Поиск<", self.pill)

    def test_new_chat_button_is_a_submit_form(self):
        self.assertIn('id="newChatForm"', self.pill)
        self.assertIn('method="post"', self.pill)
        self.assertIn('action="/chat/flow-1/new"', self.pill)
        self.assertIn('type="submit"', self.pill)

    def test_group_has_separator(self):
        self.assertIn('class="pill-sep"', self.pill)

    def test_pill_is_styled_as_capsule(self):
        # Именно правило `.nav-pill {` в шапке, а не `.sidebar-header .nav-pill`.
        match = re.search(r"(?m)^    \.nav-pill \{.*?\n    \}", self.html, re.S)
        self.assertIsNotNone(match, "нет правила .nav-pill")
        self.assertIn("border-radius: 999px", match.group(0))

    def test_icons_are_registered(self):
        base = (ROOT / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertIn("ico-panel", base)
        self.assertIn("ico-message-plus", base)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class SidebarActionsTests(unittest.TestCase):
    """Кнопки управления списком — одной капсулой в шапке панели."""

    IDS = ("sidebarToggle", "searchBtn", "selectModeBtn")

    def setUp(self):
        self.html = render_chat()
        side = self.html.split('<aside class="sidebar"', 1)[1].split("</aside>", 1)[0]
        self.header = side.split('<div class="sidebar-header">', 1)[1]
        parts = self.header.split('<div class="nav-pill"', 1)
        self.assertEqual(len(parts), 2, "нет капсулы .nav-pill в шапке панели")
        # До закрытия капсулы: внутри неё только кнопки группы.
        self.group = parts[1].split("</div>", 1)[0]

    def test_group_holds_three_buttons(self):
        for btn_id in self.IDS:
            self.assertIn(f'id="{btn_id}"', self.group, btn_id)

    def test_order_collapse_search_select(self):
        # «Выделить» осталась крайней справа — к ней привыкли; свернуть
        # панель логично первым, рядом с заголовком списка.
        ids = [self.group.find(f'id="{i}"') for i in self.IDS]
        self.assertEqual(ids, sorted(ids), "кнопки стоят не в том порядке")

    def test_ids_are_unique(self):
        # Кнопки переехали, а не размножились: дубль id ломает обработчики.
        for btn_id in self.IDS:
            self.assertEqual(self.html.count(f'id="{btn_id}"'), 1, btn_id)

    def test_group_buttons_are_transparent_pill_items(self):
        # Внутри капсулы кнопки прозрачные, как `.nav-pill .pill-btn`:
        # иначе три отдельные рамки развалили бы «таблетку» на три кружка.
        for btn_id in self.IDS:
            pos = self.group.find(f'id="{btn_id}"')
            tag = self.group[self.group.rfind("<button", 0, pos):]
            tag = tag[:tag.find(">") + 1]
            self.assertIn('class="pill-btn"', tag, btn_id)
            self.assertNotIn("ghost-btn", tag, btn_id)

    def test_separators_between_buttons(self):
        # Разделители стоят между соседними кнопками и только между ними:
        # по краям капсулы они висели бы на границе рамки.
        positions = [self.group.find(f'id="{i}"') for i in self.IDS]
        seps = [m.start() for m in re.finditer(r'class="pill-sep"', self.group)]
        self.assertEqual(len(seps), len(self.IDS) - 1, "ожидались два разделителя")
        for sep in seps:
            between = sum(1 for pos in positions if pos < sep)
            self.assertIn(between, (1, 2), "разделитель стоит на краю капсулы")
        self.assertLess(seps[0], positions[1])
        self.assertLess(positions[1], seps[1])
        self.assertLess(seps[1], positions[2])


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class HeaderPillVisibilityTests(unittest.TestCase):
    """Капсула шапки чата видна только при свёрнутом списке."""

    def setUp(self):
        self.html = render_chat()

    def rule(self, selector: str) -> str:
        match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", self.html, re.S)
        self.assertIsNotNone(match, f"нет правила {selector}")
        return match.group(1)

    def test_pill_hidden_while_sidebar_open(self):
        rule = self.rule(".chat-layout:not(.hide-sidebar) .chat-header .nav-pill")
        self.assertIn("display: none", rule)

    def test_select_mode_does_not_bring_pill_back(self):
        # «Новый чат» поверх выбора чатов для удаления только мешает:
        # режим выделения капсулу не показывает.
        self.assertNotIn("select-mode ~ .chat-main .nav-pill", self.html)

    def test_restore_button_is_not_a_special_case(self):
        # Класс .pill-show больше не нужен: капсула целиком скрыта, пока
        # список раскрыт, поэтому отдельных правил для кнопки нет.
        self.assertNotIn("pill-show", self.html)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class NewChatFlowTests(unittest.TestCase):
    """Кнопка создаёт чат и сразу переходит в него."""

    def setUp(self):
        self.html = render_chat()
        self.body = self.html.split("async function createChatAndGo", 1)[1]
        self.body = self.body.split("\n}", 1)[0]

    def test_both_buttons_share_one_handler(self):
        # Кнопок две — в панели и в капсуле шапки. Обработчик вешается на
        # класс, иначе одна из них останется без перехода.
        self.assertIn("querySelectorAll('form.new-chat-form')", self.html)
        self.assertIn("addEventListener('submit'", self.html)

    def test_both_forms_carry_the_class(self):
        self.assertEqual(self.html.count('class="new-chat-form'), 1)
        self.assertIn("pill-form new-chat-form", self.html)
        self.assertIn("sidebar-new-chat", self.html)

    def test_creates_via_post(self):
        self.assertIn("method: 'POST'", self.body)
        self.assertIn("form.action", self.body)

    def test_navigates_to_created_chat(self):
        self.assertIn("window.location.assign", self.body)
        self.assertIn("response.url", self.body)

    def test_falls_back_to_plain_submit(self):
        # Без JS и при сбое fetch кнопка обязана работать.
        self.assertIn("form.submit()", self.body)

    def test_button_is_disabled_while_creating(self):
        self.assertIn("button.disabled = true", self.body)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class SidebarNewChatTests(unittest.TestCase):
    """Кнопка в панели — «таблетка» на всю ширину, как в DeepSeek."""

    def setUp(self):
        self.html = render_chat()
        anchor = self.html.find('class="new-chat-form sidebar-new-chat"')
        self.assertTrue(anchor > 0, "нет кнопки нового чата в панели")
        # Режем от начала тега <form>, иначе method/action остаются за кадром.
        start = self.html.rfind("<form", 0, anchor)
        self.form = self.html[start:self.html.find("</form>", anchor)]

    def test_button_has_icon_and_text(self):
        self.assertIn("ico-message-plus", self.form)
        self.assertIn("Новый чат", self.form)

    def test_button_is_a_submit_in_post_form(self):
        self.assertIn('method="post"', self.form)
        self.assertIn('action="/chat/flow-1/new"', self.form)
        self.assertIn('type="submit"', self.form)

    def test_button_spans_the_panel(self):
        css = self.html.split(".new-chat-btn {", 1)[1].split("}", 1)[0]
        self.assertIn("width: 100%", css)
        self.assertIn("border-radius: 999px", css)

    def test_button_is_not_primary_blue(self):
        # Базовый `button` заливает синим; в панели нужна спокойная рамка.
        css = self.html.split(".new-chat-btn {", 1)[1].split("}", 1)[0]
        self.assertIn("background: var(--surface)", css)
        self.assertNotIn("var(--primary)", css)

    def test_button_sits_outside_header(self):
        # В одну строку с «Мои чаты» кнопка не влезает и ломает выравнивание.
        header = self.html.split('class="sidebar-header"', 1)[1]
        header = header.split("</div>", 1)[0]
        self.assertNotIn("new-chat-form", header)

    def test_panel_button_hides_with_sidebar(self):
        # Кнопка живёт внутри панели, значит скрывается вместе с ней —
        # это и просили: кнопка «на скрываемой боковой панели».
        sidebar = self.html.split('<aside class="sidebar" id="sidebar">', 1)[1]
        sidebar = sidebar.split("</aside>", 1)[0]
        self.assertIn("sidebar-new-chat", sidebar)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class BulkSelectTests(unittest.TestCase):
    """Режим выделения нескольких чатов с массовым удалением."""

    def setUp(self):
        self.html = render_chat()

    def test_toggle_button_exists_in_panel(self):
        self.assertIn('id="selectModeBtn"', self.html)
        self.assertIn("ico-select", self.html)

    def test_every_chat_has_a_checkbox(self):
        self.assertEqual(self.html.count('class="pick"'), 2)  # два чата в фикстуре
        self.assertIn('type="checkbox"', self.html)
        self.assertIn('value="chat-1"', self.html)
        self.assertIn('value="chat-2"', self.html)

    def test_delete_bar_has_delete_and_cancel(self):
        self.assertIn('id="bulkDeleteBtn"', self.html)
        self.assertIn('id="cancelSelectBtn"', self.html)
        self.assertIn("Удалить", self.html)
        self.assertIn("Отмена", self.html)

    def test_delete_is_disabled_until_selection(self):
        start = self.html.find('id="bulkDeleteBtn"')
        tag = self.html[start:self.html.find(">", start)]
        self.assertIn("disabled", tag)

    def test_checkboxes_hidden_outside_select_mode(self):
        css = self.html.split(".chat-item .pick {", 1)[1].split("}", 1)[0]
        self.assertIn("display: none", css)
        self.assertIn(".sidebar.select-mode .chat-item .pick", self.html)

    def test_row_actions_hidden_in_select_mode(self):
        # Иначе «переименовать/удалить» перекрывают чекбокс.
        self.assertIn(
            ".sidebar.select-mode .chat-item .actions { display: none; }",
            self.html,
        )

    def test_click_in_select_mode_does_not_navigate(self):
        body = self.html.split("// Клик по строке в режиме выделения", 1)[1]
        body = body.split("});", 1)[0]
        self.assertIn("preventDefault", body)
        self.assertIn("select-mode", body)

    def test_click_on_checkbox_is_not_toggled_twice(self):
        # Двойное переключение делает выбор «неотзывчивым».
        body = self.html.split("// Клик по строке в режиме выделения", 1)[1]
        body = body.split("});", 1)[0]
        self.assertIn("closest('.pick')", body)

    def test_exiting_mode_clears_selection(self):
        body = self.html.split("function setSelectMode", 1)[1]
        body = body.split("\n}", 1)[0]
        self.assertIn("input.checked = false", body)
        self.assertIn("remove('picked')", body)

    def _handler(self) -> str:
        """Тело обработчика массового удаления.

        Резать по `});` нельзя: внутри есть `fetch(...)`, и первая же такая
        скобка обрывает текст раньше проверяемых строк.
        """
        body = self.html.split("bulkDeleteBtn.addEventListener", 1)[1]
        return body.split("/* ---------- Инлайн-редактирование", 1)[0]

    def test_bulk_delete_posts_ids(self):
        body = self._handler()
        self.assertIn("delete-selected", body)
        self.assertIn("chat_ids", body)
        self.assertIn("method: 'POST'", body)

    def test_removes_rows_after_delete(self):
        self.assertIn("item.remove()", self._handler())

    def test_navigates_away_if_open_chat_deleted(self):
        body = self._handler()
        self.assertIn("ids.includes(chatId)", body)
        self.assertIn("window.location.href", body)

    def test_no_placeholder_text_in_counter(self):
        # «Ничего не выбрано» занимало строку и отодвигало кнопки.
        self.assertNotIn("Ничего не выбрано", self.html)
        start = self.html.find('id="selectCount"')
        tag = self.html[start:self.html.find("</span>", start)]
        self.assertNotIn("Выбрано", tag)

    def test_empty_counter_takes_no_space(self):
        self.assertIn(".select-bar .select-count:empty { display: none; }", self.html)

    def test_counter_shows_count_when_selected(self):
        body = self.html.split("function refreshSelectBar", 1)[1]
        body = body.split("\n}", 1)[0]
        self.assertIn("Выбрано: ${ids.length}", body)

    def test_delete_is_confirmed(self):
        self.assertIn("confirm(", self._handler())


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class GhostButtonTests(unittest.TestCase):
    """Одиночные кнопки-иконки — в одном стиле с «таблеткой».

    Референс — ``.nav-pill .pill-btn``: без заливки, приглушённый цвет,
    скругление 999px, подсветка фоном при наведении. Раньше у кнопок стоял
    класс ``secondary``, и базовое правило из base.html
    (``button.secondary { background: var(--text-muted) }``) заливало их
    серым. Состояние «включено» показывает ``aria-pressed``, а не opacity:
    полупрозрачная кнопка читается как «недоступна».

    Кнопки управления списком (.sidebar-header .nav-pill) сюда не входят:
    они стоят внутри общей капсулы и прозрачные — их проверяет
    ``SidebarActionsTests``.
    """

    def setUp(self):
        self.html = render_chat()

    def block(self) -> str:
        # Именно `.ghost-btn {` в начале селектора: `.ghost-btn:hover`
        # содержит ту же подстроку и шёл в разметке раньше.
        match = re.search(r"(?m)^    \.ghost-btn \{.*?\n    \}", self.html, re.S)
        self.assertIsNotNone(match, "нет правила .ghost-btn")
        return match.group(0)

    def button_tag(self, btn_id: str) -> str:
        pos = self.html.find(f'id="{btn_id}"')
        self.assertGreater(pos, 0, f"нет кнопки {btn_id}")
        tag = self.html[self.html.rfind("<button", 0, pos):]
        return tag[:tag.find(">") + 1]

    def test_outlined_buttons_share_the_class(self):
        # Только одиночные кнопки: «Мышление» в шапке чата.
        for btn_id in ("deepthinkBtn",):
            self.assertIn('class="ghost-btn"', self.button_tag(btn_id), btn_id)

    def test_secondary_fill_is_gone(self):
        # Заливка `button.secondary` перебивала «таблетку» серым фоном.
        for btn_id in ("deepthinkBtn",):
            self.assertNotIn("secondary", self.button_tag(btn_id), btn_id)

    def test_buttons_are_outlined(self):
        # Прозрачную иконку без рамки не отличить от подписи: каждая кнопка
        # должна выглядеть как самостоятельная капсула, как «Новый чат».
        css = self.block()
        self.assertIn("border: 1px solid var(--border)", css)
        self.assertIn("background: var(--surface)", css)
        self.assertIn("border-radius: 999px", css)
        self.assertNotIn("background: transparent", css)

    def test_outline_matches_new_chat_button(self):
        # Один и тот же набор значений, что у кнопки «Новый чат».
        new_chat = re.search(
            r"(?m)^    \.new-chat-btn \{.*?\n    \}", self.html, re.S
        ).group(0)
        for decl in ("border: 1px solid var(--border)",
                     "border-radius: 999px",
                     "background: var(--surface)"):
            self.assertIn(decl, new_chat, f"нет «{decl}» у .new-chat-btn")
            self.assertIn(decl, self.block(), f"нет «{decl}» у .ghost-btn")

    def test_hover_darkens_the_outline(self):
        hover = self.html.split(".ghost-btn:hover", 1)[1].split("}", 1)[0]
        self.assertIn("background: var(--surface-3)", hover)
        self.assertIn("border-color: var(--border-strong)", hover)

    def test_focus_is_visible(self):
        self.assertIn(".ghost-btn:focus-visible", self.html)

    def test_state_uses_aria_pressed(self):
        css = self.html.split('.ghost-btn[aria-pressed="true"]', 1)[1]
        body = css.split("}", 1)[0]
        self.assertIn("background: var(--primary-soft)", body)
        self.assertIn("color: var(--primary-text)", body)

    def test_thinking_button_renders_state_on_load(self):
        # show_thinking=True в контексте — кнопка сразу в нажатом виде,
        # без мигания после applyThinkingVisibility().
        html = render_chat(show_thinking=True)
        pos = html.find('id="deepthinkBtn"')
        tag = html[html.rfind("<button", 0, pos):]
        self.assertIn('aria-pressed="true"', tag[:tag.find(">") + 1])

    def test_thinking_button_is_off_by_default(self):
        self.assertIn('aria-pressed="false"', self.button_tag("deepthinkBtn"))

    def test_thinking_state_comes_from_template(self):
        base = CHAT.read_text(encoding="utf-8")
        start = base.find('id="deepthinkBtn"')
        tag = base[start - 200:start + 300]
        self.assertIn("show_thinking else 'false'", tag)

    def test_opacity_hack_is_gone(self):
        self.assertNotIn("deepthinkBtn.style.opacity", self.html)

    def test_state_is_toggled_in_js(self):
        body = self.html.split("function applyThinkingVisibility", 1)[1]
        body = body.split("\n}", 1)[0]
        self.assertIn("aria-pressed", body)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class SendButtonTests(unittest.TestCase):
    """Основная кнопка отправки — круглая со стрелкой, без текста."""

    def setUp(self):
        self.html = render_chat()
        start = self.html.find('id="sendBtn"')
        self.assertTrue(start > 0, "нет кнопки отправки")
        self.button = self.html[self.html.rfind("<button", 0, start):start + 200]

    def test_button_is_icon_only(self):
        self.assertIn("ico-arrow-up", self.button)
        self.assertNotIn(">Отправить<", self.button)

    def test_button_keeps_accessible_name(self):
        # Иконка без подписи не читается скринридером.
        self.assertIn('aria-label="Отправить"', self.button)
        self.assertIn('title="Отправить"', self.button)

    def test_button_is_round(self):
        css = self.html.split(".input-row .send-btn {", 1)[1].split("}", 1)[0]
        self.assertIn("border-radius: 50%", css)
        self.assertIn("width: 42px", css)
        self.assertIn("height: 42px", css)

    def test_idle_state_is_styled(self):
        self.assertIn(".input-row .send-btn.is-idle", self.html)

    def test_icon_is_registered(self):
        base = (ROOT / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertIn("ico-arrow-up", base)

    def test_idle_state_uses_dom_not_later_variable(self):
        # `selectedFiles` объявлена ниже через `let`: обращение к ней отсюда
        # даёт ReferenceError (TDZ), и вся инициализация ниже не выполняется.
        body = self.html.split("function refreshSendBtn", 1)[1]
        body = body.split("\n}", 1)[0]
        self.assertNotIn("selectedFiles", body)
        self.assertIn(".file-chip", body)

    def test_idle_state_refreshed_after_send(self):
        body = self.html.split("async function submitChatMessage", 1)[1]
        body = body.split("async function", 1)[0]
        self.assertIn("refreshSendBtn()", body)

    def test_button_keeps_its_height(self):
        # Раньше autosize() выставлял кнопке высоту textarea: на длинном
        # тексте круг 42×42 вытягивался в овал. Кнопку по низу держит
        # align-items: flex-end, высоту трогать не нужно.
        body = self.html.split("function autosize", 1)[1]
        body = body.split("\n}", 1)[0]
        code = re.sub(r"//[^\n]*", "", body)  # в комментарии строка упомянута
        self.assertNotIn("sendBtn.style.height", code)
        self.assertIn("style.height = newH + 'px'", code)  # сама textarea растёт


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class RegenerateButtonTests(unittest.TestCase):
    """Кнопка в редакторе вопроса называется «Отправить»."""

    def setUp(self):
        self.html = render_chat()

    def test_old_long_label_is_gone(self):
        self.assertNotIn("Сохранить и сгенерировать заново", self.html)

    def test_new_label_is_send(self):
        self.assertIn("save.textContent = 'Отправить'", self.html)

    def test_regenerate_request_is_unchanged(self):
        # Переименование не должно менять поведение: тот же эндпоинт.
        self.assertIn("regenerate-stream", self.html)

    def test_no_journal_hint_in_editor(self):
        # Пояснение про журнал убрано: в редакторе остаются только
        # поле ввода и две кнопки.
        self.assertNotIn("Правка попадает в журнал", self.html)
        self.assertNotIn(".msg-editor .hint", self.html)

    def test_editor_still_has_textarea_and_buttons(self):
        body = self.html.split("function openMessageEditor", 1)[1]
        body = body.split("const close =", 1)[0]
        self.assertIn("document.createElement('textarea')", body)
        self.assertIn("save.textContent = 'Отправить'", body)
        self.assertIn("cancel.textContent = 'Отмена'", body)


PANEL_PROBE = """<pre id="out"></pre>
<script>
window.__errs = [];
window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });
(function () {
    function display(sel) {
        var el = document.querySelector(sel);
        if (!el) return 'missing';
        // Внутри flex-контейнера inline-flex blockify-ится в flex, поэтому
        // сравниваем не с конкретным значением, а с «не none».
        return getComputedStyle(el).display === 'none' ? 'none' : 'visible';
    }
    function run() {
        var layout = document.querySelector('.chat-layout');
        var showBtn = document.getElementById('sidebarShowBtn');
        var newChat = document.getElementById('newChatBtn');
        var out = {};
        // Список раскрыт: капсула в шапке не нужна.
        out.open = display('.chat-header .nav-pill');
        out.newChatWhenOpen = newChat ? newChat.offsetWidth : -1;
        // Список свёрнут: капсула — единственный способ его вернуть.
        layout.classList.add('hide-sidebar');
        out.collapsed = display('.chat-header .nav-pill');
        out.restoreVisibleWhenCollapsed = showBtn ? showBtn.offsetWidth : -1;
        layout.classList.remove('hide-sidebar');
        // Режим выделения капсулу НЕ показывает: «Новый чат» посреди
        // выбора чатов для удаления только мешает.
        document.getElementById('selectModeBtn').click();
        out.select = display('.chat-header .nav-pill');
        out.newChatInSelect = newChat ? newChat.offsetWidth : -1;
        document.getElementById('selectModeBtn').click();
        out.afterSelect = display('.chat-header .nav-pill');
        // Кнопки управления списком — одной капсулой в шапке панели.
        var pill = document.querySelector('.sidebar-header .nav-pill');
        out.actions = pill ? pill.querySelectorAll('button').length : -1;
        out.separators = pill ? pill.querySelectorAll('.pill-sep').length : -1;
        out.errs = window.__errs;
        document.getElementById('out').textContent = JSON.stringify(out);
    }
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', run);
    } else {
        run();
    }
})();
</script>
"""


def find_chromium():
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    return None


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
@unittest.skipUnless(find_chromium(), "нет headless-браузера")
class HeaderPillBehaviourTests(unittest.TestCase):
    """Реальный браузер: капсула скрывается и возвращается как задумано."""

    @classmethod
    def setUpClass(cls):
        page = render_chat()
        head, sep, tail = page.rpartition("</body>")
        assert sep, "в chat.html нет </body>"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "chat.html"
            path.write_text(head + PANEL_PROBE + sep + tail, encoding="utf-8")
            proc = subprocess.run(
                [
                    find_chromium(),
                    "--headless=new",
                    "--no-sandbox",
                    "--allow-file-access-from-files",
                    "--window-size=1280,900",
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
                f"проба не отдала состояние панели:\n"
                f"{proc.stdout[:800]}\n{proc.stderr[:800]}"
            )
        cls.state = json.loads(html_mod.unescape(match.group(1)))

    def test_pill_hidden_while_sidebar_open(self):
        self.assertEqual(self.state["open"], "none")

    def test_new_chat_hidden_while_sidebar_open(self):
        # В панели есть своя кнопка «Новый чат» на всю ширину.
        self.assertEqual(self.state["newChatWhenOpen"], 0)

    def test_pill_shown_when_sidebar_collapsed(self):
        self.assertEqual(self.state["collapsed"], "visible")

    def test_select_mode_keeps_pill_hidden(self):
        # Главная правка: нажатие #selectModeBtn не показывает «Новый чат».
        self.assertEqual(self.state["select"], "none")
        self.assertEqual(self.state["newChatInSelect"], 0)
        self.assertEqual(self.state["afterSelect"], "none")

    def test_restore_button_only_when_collapsed(self):
        self.assertGreater(self.state["restoreVisibleWhenCollapsed"], 0)

    def test_sidebar_actions_are_one_capsule_with_separators(self):
        self.assertEqual(self.state["actions"], 3)
        self.assertEqual(self.state["separators"], 2)

    def test_no_js_errors(self):
        self.assertEqual(self.state["errs"], [])


HEADER_PROBE = """<pre id="out"></pre>
<script>
window.__errs = [];
window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });
document.addEventListener('DOMContentLoaded', function () {
    setTimeout(function () {
        var q = new URLSearchParams(location.search);
        if (q.get('collapse')) document.getElementById('sidebarToggle').click();

        var main = document.querySelector('.chat-main');
        var h2 = document.querySelector('.chat-header h2');
        var toolbar = document.querySelector('.chat-header .toolbar');
        var left = document.querySelector('.chat-header .header-left');
        function box(el) {
            var r = el.getBoundingClientRect();
            return {left: Math.round(r.left), right: Math.round(r.right),
                    w: Math.round(r.width), mid: Math.round((r.left + r.right) / 2)};
        }
        var out = {
            main: box(main),
            h2: box(h2),
            toolbar: box(toolbar),
            left: box(left),
            doc: document.documentElement.clientWidth + '/' + document.documentElement.scrollWidth,
            errs: window.__errs
        };
        document.getElementById('out').textContent = JSON.stringify(out);
    }, 1000);
});
</script>
"""


def layout_state(collapsed: bool) -> dict:
    """Позиции шапки на широком экране — там расхождение и было заметно."""
    page = render_chat()
    head, sep, tail = page.rpartition("</body>")
    assert sep, "в chat.html нет </body>"
    query = "?collapse=1" if collapsed else ""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "chat.html"
        path.write_text(head + HEADER_PROBE + sep + tail, encoding="utf-8")
        proc = subprocess.run(
            [
                find_chromium(),
                "--headless=new",
                "--no-sandbox",
                "--allow-file-access-from-files",
                "--window-size=1920,1050",
                "--virtual-time-budget=4000",
                "--dump-dom",
                path.as_uri() + query,
            ],
            capture_output=True,
            text=True,
            timeout=90,
        )
    match = re.search(r'<pre id="out">(.*?)</pre>', proc.stdout, re.S)
    if not match:
        raise AssertionError(
            f"проба шапки не отдала замеры:\n{proc.stdout[:800]}\n{proc.stderr[:800]}"
        )
    return json.loads(html_mod.unescape(match.group(1)))


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
@unittest.skipUnless(find_chromium(), "нет headless-браузера")
class HeaderCenteredTests(unittest.TestCase):
    """Название чата — по центру панели, кнопки по краям.

    Раньше заголовок прижимался к кнопкам у левого края, а «Мышление» —
    к правому: на 1920px между ними полторы тысячи пикселей, и шапка
    читалась как две несвязанные детали.
    """

    @classmethod
    def setUpClass(cls):
        cls.open_ = layout_state(collapsed=False)
        cls.collapsed = layout_state(collapsed=True)

    def assert_centered(self, state):
        # Середина названия совпадает с серединой панели чата.
        self.assertLessEqual(
            abs(state["h2"]["mid"] - state["main"]["mid"]), 2,
            "название не по центру панели",
        )

    def test_title_is_centered(self):
        self.assert_centered(self.open_)

    def test_title_stays_centered_with_sidebar_collapsed(self):
        # Капсула возврата слева не должна сдвигать название.
        self.assert_centered(self.collapsed)

    def test_controls_stay_at_edges(self):
        # Центр занимает только название: кнопки не заезжают под него.
        for state in (self.open_, self.collapsed):
            self.assertLessEqual(state["left"]["right"], state["h2"]["left"])
            self.assertGreaterEqual(state["toolbar"]["left"], state["h2"]["right"])
            self.assertLessEqual(state["toolbar"]["right"], state["main"]["right"])

    def test_no_horizontal_overflow(self):
        for state in (self.open_, self.collapsed):
            client, scroll = state["doc"].split("/")
            self.assertEqual(client, scroll, "шапка растянула страницу")

    def test_no_js_errors(self):
        self.assertEqual(self.open_["errs"], [])
        self.assertEqual(self.collapsed["errs"], [])


NEW_CHAT_PROBE = """<pre id="out"></pre>
<script>
window.__errs = [];
window.addEventListener('error', function (e) { window.__errs.push(String(e.message)); });
document.addEventListener('DOMContentLoaded', function () {
    setTimeout(function () {
        var layout = document.querySelector('.chat-layout');
        var out = {errs: window.__errs};

        // Сворачиваем список — так его видит человек, нажимающий «Новый чат»
        // в капсуле шапки (при раскрытом списке кнопки там нет).
        document.getElementById('sidebarToggle').click();
        out.collapsedBefore = layout.classList.contains('hide-sidebar');
        out.pillBefore = getComputedStyle(
            document.querySelector('.chat-header .nav-pill')).display !== 'none';

        // На сервер не уходим: в file:// его нет. fetch висит, submit
        // подменён — проверяем только то, что успело случиться до перехода.
        window.fetch = function () { return new Promise(function () {}); };
        HTMLFormElement.prototype.submit = function () {};
        document.getElementById('newChatForm')
            .dispatchEvent(new Event('submit', {bubbles: true, cancelable: true}));

        out.collapsedAfter = layout.classList.contains('hide-sidebar');
        out.sidebarVisible = document.getElementById('sidebar').offsetWidth > 0;
        out.mainWidth = Math.round(document.querySelector('.chat-main').getBoundingClientRect().width);
        try {
            out.stored = localStorage.getItem('chat.sidebar.hidden');
        } catch (e) {
            out.stored = 'n/a';
        }
        out.errs = window.__errs;
        document.getElementById('out').textContent = JSON.stringify(out);
    }, 800);
});
</script>
"""


def new_chat_state() -> dict:
    page = render_chat()
    head, sep, tail = page.rpartition("</body>")
    assert sep, "в chat.html нет </body>"
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "chat.html"
        path.write_text(head + NEW_CHAT_PROBE + sep + tail, encoding="utf-8")
        proc = subprocess.run(
            [
                find_chromium(),
                "--headless=new",
                "--no-sandbox",
                "--allow-file-access-from-files",
                "--window-size=1400,900",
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
            f"проба нового чата не отдала состояние:\n{proc.stdout[:800]}\n{proc.stderr[:800]}"
        )
    return json.loads(html_mod.unescape(match.group(1)))


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class NewChatRevealsSidebarRulesTests(unittest.TestCase):
    """Создание чата обязано показать список — иначе нового чата не видно."""

    def setUp(self):
        self.html = render_chat()

    def handler(self) -> str:
        start = self.html.find("document.querySelectorAll('form.new-chat-form')")
        self.assertGreater(start, 0, "нет обработчика форм нового чата")
        return self.html[start:self.html.find("\n});", start)]

    def test_both_new_chat_forms_go_through_one_handler(self):
        # Кнопок две: в панели и в капсуле шапки.
        self.assertIn("form.new-chat-form", self.html)
        self.assertIn("revealSidebar();", self.handler())

    def test_reveal_runs_before_redirect(self):
        # Панель возвращается до запроса: если fetch не сработает и форма
        # уйдёт обычным submit'ом, список всё равно будет раскрыт.
        handler = self.handler()
        self.assertLess(
            handler.find("revealSidebar()"),
            handler.find("createChatAndGo("),
            "панель показывается уже после создания чата",
        )

    def test_state_survives_redirect(self):
        body = self.html.split("function revealSidebar()", 1)[1].split("\n}", 1)[0]
        self.assertIn("localStorage.setItem(SIDEBAR_KEY, '0')", body)
        self.assertIn("applySidebarState(false)", body)

    def test_reveal_checks_layout(self):
        # Та же страховка, что и у переключателя: панель не должна оставить
        # основной области нулевую ширину.
        body = self.html.split("function revealSidebar()", 1)[1].split("\n}", 1)[0]
        self.assertIn("ensureLayoutUsable();", body)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
@unittest.skipUnless(find_chromium(), "нет headless-браузера")
class NewChatRevealsSidebarBehaviourTests(unittest.TestCase):
    """Реальный браузер: свернули список, создали чат — список на месте."""

    @classmethod
    def setUpClass(cls):
        cls.state = new_chat_state()

    def test_form_was_opened_from_collapsed_sidebar(self):
        # Иначе проверка ниже ничего не доказывает.
        self.assertTrue(self.state["collapsedBefore"])
        self.assertTrue(self.state["pillBefore"], "кнопки не было в шапке")

    def test_sidebar_is_visible_after_create(self):
        self.assertFalse(self.state["collapsedAfter"])
        self.assertTrue(self.state["sidebarVisible"], "список остался скрытым")
        self.assertGreater(self.state["mainWidth"], 0)

    def test_choice_is_saved_for_the_new_page(self):
        self.assertEqual(self.state["stored"], "0")

    def test_no_js_errors(self):
        self.assertEqual(self.state["errs"], [])


if __name__ == "__main__":
    unittest.main()

