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

import re
import unittest
from pathlib import Path
from types import SimpleNamespace

from templating import templates

ROOT = Path(__file__).resolve().parent.parent
CHAT = ROOT / "templates" / "chat.html"


def render_chat() -> str:
    ctx = {
        "flow_id": "flow-1",
        "chat": SimpleNamespace(id="chat-1"),
        "files_allowed": [".pdf"],
        "files_detailed_hint": "",
        "files_accept": ".pdf",
        "files_hint": "",
        "chats": [],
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

    def test_toggle_lives_in_main_area(self):
        # Кнопка обязана быть доступной при скрытом сайдбаре — значит она
        # не внутри .sidebar.
        main = self.html.split('<section class="chat-main">', 1)
        self.assertEqual(len(main), 2, "нет .chat-main")
        self.assertIn('id="sidebarToggle"', main[1].split("</section>", 1)[0])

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
        click = self.html.split("sidebarToggle.addEventListener", 1)[1]
        self.assertIn("ensureLayoutUsable();", click.split("});", 1)[0])

    def test_state_is_persisted_between_pages(self):
        self.assertIn("localStorage.setItem(SIDEBAR_KEY", self.html)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class NavPillTests(unittest.TestCase):
    """Три кнопки управления собраны в одну капсулу, как в DeepSeek."""

    def setUp(self):
        self.html = render_chat()
        start = self.html.find('class="nav-pill"')
        self.assertTrue(start > 0, "нет группы .nav-pill")
        # Тело группы: до закрытия .header-left.
        self.pill = self.html[start:self.html.find("</div>", self.html.find(
            'id="newChatForm"', start))]

    def test_group_contains_three_buttons(self):
        self.assertIn('id="sidebarToggle"', self.pill)
        self.assertIn('id="searchBtn"', self.pill)
        self.assertIn('id="newChatBtn"', self.pill)

    def test_buttons_are_icon_only(self):
        # Текст в кнопке разрывает «таблетку» — остаются только иконки.
        for icon in ("ico-panel", "ico-search", "ico-message-plus"):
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
        self.assertIn(".nav-pill {", self.html)
        css = self.html.split(".nav-pill {", 1)[1].split("}", 1)[0]
        self.assertIn("border-radius: 999px", css)

    def test_icons_are_registered(self):
        base = (ROOT / "templates" / "base.html").read_text(encoding="utf-8")
        self.assertIn("ico-panel", base)
        self.assertIn("ico-message-plus", base)


@unittest.skipUnless(CHAT.is_file(), "шаблон недоступен")
class NewChatFlowTests(unittest.TestCase):
    """Кнопка создаёт чат и сразу переходит в него."""

    def setUp(self):
        self.html = render_chat()

    def test_form_submit_is_intercepted(self):
        self.assertIn("newChatForm.addEventListener('submit'", self.html)
        self.assertIn("createChatAndGo", self.html)

    def test_creates_via_post(self):
        body = self.html.split("async function createChatAndGo", 1)[1]
        body = body.split("\n}", 1)[0]
        self.assertIn("method: 'POST'", body)
        self.assertIn("newChatForm.action", body)

    def test_navigates_to_created_chat(self):
        body = self.html.split("async function createChatAndGo", 1)[1]
        body = body.split("\n}", 1)[0]
        self.assertIn("window.location.assign", body)
        self.assertIn("response.url", body)

    def test_falls_back_to_plain_submit(self):
        # Без JS и при сбое fetch кнопка обязана работать.
        body = self.html.split("async function createChatAndGo", 1)[1]
        body = body.split("\n}", 1)[0]
        self.assertIn("newChatForm.submit()", body)

    def test_button_is_disabled_while_creating(self):
        body = self.html.split("async function createChatAndGo", 1)[1]
        body = body.split("\n}", 1)[0]
        self.assertIn("newChatBtn.disabled = true", body)


if __name__ == "__main__":
    unittest.main()
