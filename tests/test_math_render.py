"""Формулы в ответах модели: marked + KaTeX.

Модель отвечает LaTeX-подобным текстом — «$I_x$» (настоящая формула) и
«см$^4$» (просто степень в долларах). marked про «$» ничего не знает,
поэтому формулы выводились как есть. Здесь зафиксировано то, что легко
сломать при следующей правке:

* KaTeX лежит локально: стенд работает без интернета (nginx переписывает
  внешние URL на заглушки), поэтому CDN не годится;
* основной чат и embed-виджет подключают один модуль
  ``static/js/markdown-math.js`` и не зовут ``marked.parse`` напрямую —
  иначе правка разъедется;
* модуль не строит ссылок из ``\\href`` и не падает на битой формуле;
* «$» в ценах («1000$ и 2000$») и в коде формулой не считается.
"""

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHAT = ROOT / "templates" / "chat.html"
EMBED = ROOT / "templates" / "embed_chat.html"
KATEX_DIR = ROOT / "static" / "vendor" / "npm" / "katex"
MODULE = ROOT / "static" / "js" / "markdown-math.js"


def find_chromium():
    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        path = shutil.which(name)
        if path:
            return path
    return None


class KaTeXAssetsTests(unittest.TestCase):
    """Бандл KaTeX должен ехать вместе с приложением."""

    def test_bundle_present(self):
        self.assertTrue((KATEX_DIR / "katex.min.js").is_file(), "нет katex.min.js")
        self.assertTrue((KATEX_DIR / "katex.min.css").is_file(), "нет katex.min.css")

    def test_fonts_shipped(self):
        fonts = sorted((KATEX_DIR / "fonts").glob("*.woff2"))
        # В KaTeX 0.16.x ровно 20 штук; меньше — значит часть шрифтов не попала
        # в образ и формулы поедут «квадратиками».
        self.assertEqual(len(fonts), 20, f"ожидалось 20 шрифтов, найдено {len(fonts)}")

    def test_css_references_woff2_locally(self):
        css = (KATEX_DIR / "katex.min.css").read_text(encoding="utf-8")
        self.assertIn("url(fonts/", css)
        self.assertIn(".woff2", css)
        # Ни одного внешнего адреса — иначе на стенде без интернета шрифты
        # превратятся в заглушки nginx.
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)


class TemplateWiringTests(unittest.TestCase):
    """Оба шаблона подключают один модуль и не зовут marked.parse напрямую."""

    def setUp(self):
        self.chat = CHAT.read_text(encoding="utf-8")
        self.embed = EMBED.read_text(encoding="utf-8")

    def _assert_wired(self, html, label):
        self.assertIn("/static/vendor/npm/katex/katex.min.css", html, label)
        self.assertIn("/static/vendor/npm/katex/katex.min.js", html, label)
        self.assertIn("/static/js/markdown-math.js", html, label)

    def test_chat_wired(self):
        self._assert_wired(self.chat, "chat.html")

    def test_embed_wired(self):
        self._assert_wired(self.embed, "embed_chat.html")

    def test_no_direct_marked_parse(self):
        for html, label in ((self.chat, "chat.html"), (self.embed, "embed_chat.html")):
            self.assertNotIn("marked.parse(", html, f"{label}: остался прямой вызов marked.parse")

    def test_module_loaded_after_marked_and_katex(self):
        for html, label in ((self.chat, "chat.html"), (self.embed, "embed_chat.html")):
            marked_at = html.index("/static/vendor/npm/marked/marked.min.js")
            katex_at = html.index("/static/vendor/npm/katex/katex.min.js")
            module_at = html.index("/static/js/markdown-math.js")
            self.assertLess(marked_at, module_at, f"{label}: модуль раньше marked")
            self.assertLess(katex_at, module_at, f"{label}: модуль раньше KaTeX")

    def test_math_css_present(self):
        for html, label in ((self.chat, "chat.html"), (self.embed, "embed_chat.html")):
            self.assertIn(".math-block", html, label)
            self.assertIn(".katex", html, label)


class ModuleSourceTests(unittest.TestCase):
    """Свойства модуля, которые не проверить в отрыве от браузера."""

    def setUp(self):
        self.src = MODULE.read_text(encoding="utf-8")

    def test_entry_point_exposed(self):
        self.assertIn("global.mdToHtml = mdToHtml", self.src)

    def test_no_regex_lookbehind(self):
        # Lookbehind не понимает Safari < 16.4, а модуль грузится в embed-виджете
        # на чужих сайтах — синтаксическая ошибка убила бы весь рендер.
        self.assertNotIn("(?<!", self.src)
        self.assertNotIn("(?<=", self.src)

    def test_katex_hardened(self):
        self.assertIn("trust: false", self.src)
        self.assertIn("throwOnError: false", self.src)
        self.assertIn("strict: 'ignore'", self.src)

    def test_fallback_without_katex(self):
        # Без KaTeX модуль обязан отдать хоть какой-то текст, а не упасть.
        self.assertIn("math-raw", self.src)


PROBE_TEMPLATE = """<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<link rel="stylesheet" href="file://{katex_css}">
<script src="file://{marked_js}"></script>
<script src="file://{katex_js}"></script>
<script src="file://{module_js}"></script>
</head><body><div id="box"></div>
<script>
var cases = {cases};
var box = document.getElementById('box');
cases.forEach(function (c) {{
    var s = document.createElement('section');
    s.setAttribute('data-case', c.name);
    s.innerHTML = mdToHtml(c.raw);
    box.appendChild(s);
}});
document.body.innerHTML = box.innerHTML;
</script></body></html>
"""


@unittest.skipUnless(find_chromium(), "нет headless-браузера для поведенческого теста")
class MathRenderingTests(unittest.TestCase):
    """Реальный прогон marked+KaTeX в браузере."""

    CASES = [
        {
            "name": "user",
            "raw": "\n".join([
                "Да, в документации это указано.",
                "",
                "*   **Момент инерции ($I_x$):** 1840 см$^4$",
                "*   **Момент сопротивления ($W_x$):** 184 см$^3$",
                "",
                "Проверка условий прочности: $$\\\\sigma = \\\\frac{M}{W_x} \\\\le R_y$$",
            ]),
        },
        {"name": "prices", "raw": "от 5$ до 10$ и 1000$ и 2000$"},
        {"name": "code", "raw": "```js\nconst a = $1 + $2;\n```\n\nи `код $x^2$`"},
        {"name": "inject", "raw": "$<img src=x onerror=alert(1)>$"},
        {"name": "unclosed", "raw": "тут $I_x и всё"},
    ]

    @classmethod
    def setUpClass(cls):
        cls.rendered = cls._render()

    @classmethod
    def _render(cls):
        html = PROBE_TEMPLATE.format(
            katex_css=(KATEX_DIR / "katex.min.css").as_posix(),
            marked_js=(ROOT / "static/vendor/npm/marked/marked.min.js").as_posix(),
            katex_js=(KATEX_DIR / "katex.min.js").as_posix(),
            module_js=MODULE.as_posix(),
            cases=json.dumps(cls.CASES, ensure_ascii=False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            page = Path(tmp) / "probe.html"
            page.write_text(html, encoding="utf-8")
            proc = subprocess.run(
                [
                    find_chromium(),
                    "--headless=new",
                    "--no-sandbox",
                    "--allow-file-access-from-files",
                    "--virtual-time-budget=8000",
                    "--dump-dom",
                    page.as_uri(),
                ],
                capture_output=True,
                text=True,
                timeout=90,
            )
        return proc.stdout

    def case_html(self, name):
        match = re.search(
            r'<section data-case="%s">(.*?)</section>' % re.escape(name),
            self.rendered,
            re.S,
        )
        self.assertIsNotNone(match, f"не нашёл результат для случая {name}")
        return match.group(1)

    def test_inline_formula_becomes_katex(self):
        self.assertIn('class="katex"', self.case_html("user"))

    def test_single_degree_becomes_sup(self):
        html = self.case_html("user")
        self.assertIn("<sup>4</sup>", html)
        self.assertIn("<sup>3</sup>", html)

    def test_display_formula_block(self):
        self.assertIn('class="math-block"', self.case_html("user"))

    def test_prices_stay_text(self):
        html = self.case_html("prices")
        self.assertIn("1000$ и 2000$", html)
        self.assertNotIn("katex", html)

    def test_code_block_untouched(self):
        html = self.case_html("code")
        self.assertNotIn('class="katex"', html)
        self.assertIn("$1 + $2", html)
        self.assertIn("код $x^2$", html)

    def test_no_html_injection_from_math(self):
        # Формула с HTML внутри должна остаться текстом, а не тегом.
        html = self.case_html("inject")
        self.assertNotIn("<img", html)

    def test_unclosed_dollar_stays_text(self):
        html = self.case_html("unclosed")
        self.assertNotIn('class="katex"', html)
        self.assertIn("$I_x", html)


if __name__ == "__main__":
    unittest.main()
