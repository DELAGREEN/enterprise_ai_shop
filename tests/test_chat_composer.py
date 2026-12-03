"""Кнопка отправки не должна растягиваться вместе с полем ввода.

Реальный дефект: в ``autosize()`` стояло

    if (sendBtn) sendBtn.style.height = newH + 'px';

Высота textarea считается от ``scrollHeight``, поэтому на длинном тексте
она уходит к ``MAX_H`` (220px), и круглая кнопка 42×42 превращалась в овал
42×220. Прижатие кнопки к низу поля обеспечивает ``align-items: flex-end``
у ``.input-row``, так что подставлять высоту не нужно.

Тест держит две вещи: строки с подменой высоты нет в скрипте, и настоящий
браузер подтверждает, что кнопка остаётся кругом 42×42 на длинном тексте
и стоит по низу выросшей textarea.
"""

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

LONG_TEXT = "\\n".join(
    f"строка {i} довольно длинный текст, который переносится по словам"
    for i in range(40)
)

PROBE_TEMPLATE = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<style>{css}</style></head><body>
<section class="chat-main" style="display:flex;flex-direction:column;height:600px;width:900px">
<div class="messages" style="flex:1"></div>
{form}
</section>
<pre id="out"></pre>
<script>
{script}
const input = document.getElementById('msgInput');
const sendBtn = document.getElementById('sendBtn');
input.value = {text};
autosize();
function box(el) {{
    if (!el) return null;
    var r = el.getBoundingClientRect();
    return {{w: Math.round(r.width), h: Math.round(r.height),
            top: Math.round(r.top), bottom: Math.round(r.bottom)}};
}}
document.getElementById('out').textContent = JSON.stringify({{
    btn: box(sendBtn),
    input: box(input),
    attach: box(document.getElementById('attachBtn')),
    maxH: typeof MAX_H === 'number' ? MAX_H : null
}});
</script></body></html>
"""


def find_chromium():
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    return None


def render_chat() -> str:
    ctx = {
        "flow_id": "flow-1",
        "chat": SimpleNamespace(id="chat-1"),
        "files_allowed": [".pdf"],
        "files_detailed_hint": "",
        "files_accept": ".pdf",
        "files_hint": "",
        "chats": [],
        "name": "Агент",
        "user": {"username": "admin"},
        "messages": [],
        "supports_files": True,  # с файлами в строке есть ещё кнопка скрепки
        "show_thinking": False,
    }
    return templates.TemplateResponse("chat.html", ctx).body.decode()


def render_embed() -> str:
    ctx = {
        "flow_id": "flow-1",
        "chat_id": "chat-1",
        "agent_name": "Агент",
        "messages": [],
        "full_url": "/embed/sso/flow-1/chat-1",
        "embed_user": "ivanov",
        "show_thinking": False,
    }
    return templates.TemplateResponse("embed_chat.html", ctx).body.decode()


def css_of(html: str) -> str:
    return "\n".join(re.findall(r"<style>(.*?)</style>", html, re.S))


def form_of(html: str) -> str:
    match = re.search(r'<form class="input-row".*?</form>', html, re.S)
    assert match, "в шаблоне нет form.input-row"
    return match.group(0)


def strip_comments(code: str) -> str:
    """Убирает ``//``-комментарии: в них код упоминается как пример."""
    return re.sub(r"//[^\n]*", "", code)


def autosize_source(html: str) -> str:
    """Вырезает из страницы настоящие ``MAX_H`` и ``function autosize``."""
    const = re.search(r"const MAX_H = \d+;", html)
    func = re.search(r"function autosize\(\) \{.*?\n\}", html, re.S)
    assert const and func, "в скрипте чата нет MAX_H / autosize"
    return const.group(0) + "\n" + func.group(0)


def measure(html: str) -> dict:
    page = PROBE_TEMPLATE.format(
        css=css_of(html),
        form=form_of(html),
        script=autosize_source(html),
        text=json.dumps(LONG_TEXT),
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "probe.html"
        path.write_text(page, encoding="utf-8")
        proc = subprocess.run(
            [
                find_chromium(),
                "--headless=new",
                "--no-sandbox",
                "--allow-file-access-from-files",
                "--window-size=1000,800",
                "--virtual-time-budget=3000",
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
    return json.loads(match.group(1))


class ComposerRulesTests(unittest.TestCase):
    """Правила строки ввода: кнопка фиксированного размера, прижата к низу."""

    def setUp(self):
        self.html = render_chat()
        self.css = css_of(self.html)

    def rule(self, selector: str) -> str:
        match = re.search(re.escape(selector) + r"\s*\{([^}]*)\}", self.css, re.S)
        self.assertIsNotNone(match, f"нет правила {selector}")
        return match.group(1)

    def test_button_height_is_not_set_from_js(self):
        # Именно эта строка растягивала круг в овал на длинном тексте.
        code = strip_comments(autosize_source(self.html))
        self.assertNotIn("sendBtn.style.height", code)

    def test_send_button_is_fixed_square(self):
        body = self.rule(".input-row .send-btn")
        self.assertIn("width: 42px", body)
        self.assertIn("height: 42px", body)
        self.assertIn("flex: none", body)
        self.assertIn("border-radius: 50%", body)

    def test_input_row_aligns_items_to_bottom(self):
        # align-items: flex-end и держит кнопку по низу выросшей textarea —
        # поэтому подставлять высоту из JS не нужно.
        self.assertIn("align-items: flex-end", self.rule(".input-row"))

    def test_textarea_grows_on_its_own(self):
        body = autosize_source(self.html)
        self.assertIn("input.style.height = newH + 'px'", body)
        self.assertIn("MAX_H", body)

    def test_embed_button_is_fixed_height(self):
        css = css_of(render_embed())
        body = re.search(r"\.input-row button \{\{?([^}]*)\}", css)
        self.assertIsNotNone(body)
        self.assertIn("height: 36px", body.group(1))
        self.assertIn("align-items: flex-end", css)


@unittest.skipUnless(find_chromium(), "нет headless-браузера для поведенческого теста")
class ComposerLayoutTests(unittest.TestCase):
    """Замер в браузере: длинный текст растит поле, но не кнопку."""

    @classmethod
    def setUpClass(cls):
        cls.m = measure(render_chat())

    def test_textarea_reached_max_height(self):
        # Иначе замер ниже ничего не проверяет: поле не выросло.
        self.assertIsNotNone(self.m["maxH"])
        self.assertLessEqual(self.m["input"]["h"], self.m["maxH"] + 1)
        self.assertGreater(self.m["input"]["h"], 100)

    def test_send_button_stays_square(self):
        btn = self.m["btn"]
        self.assertEqual(btn["w"], 42, "кнопка изменила ширину")
        self.assertEqual(btn["h"], 42, "кнопка вытянулась по высоте")

    def test_send_button_sits_on_the_bottom(self):
        btn, field = self.m["btn"], self.m["input"]
        self.assertLessEqual(
            abs(btn["bottom"] - field["bottom"]), 1,
            "кнопка не прижата к низу поля ввода",
        )
        self.assertGreater(
            btn["top"], field["top"] + 10,
            "кнопка стоит у первой строки, а не у низа поля",
        )

    def test_attach_button_keeps_height(self):
        attach = self.m["attach"]
        self.assertIsNotNone(attach, "в строке нет кнопки скрепки")
        self.assertEqual(attach["h"], 42, "кнопка скрепки вытянулась")


if __name__ == "__main__":
    unittest.main()