"""Правило про картинки в промпте ГОСТ-флоу.

Модель выбрасывала markdown-ссылку на схему, хотя она есть в контексте:
на вопрос «покажи схему сечения» она пересказывала чертёж словами. Правило
живёт в БД Langflow, поэтому его легко потерять при импорте флоу — скрипт
должен быть идемпотентным и не зависеть от порядка запуска.
"""

import importlib.util
import unittest
from pathlib import Path

TOOL = (
    Path(__file__).resolve().parent.parent
    / "langflow_components"
    / "tools"
    / "fix_prompt_images.py"
)


def load_tool():
    spec = importlib.util.spec_from_file_location("fix_prompt_images", TOOL)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # noqa: S102
    return module


@unittest.skipUnless(TOOL.is_file(), "инструмент недоступен")
class PromptImagesTests(unittest.TestCase):
    def setUp(self):
        self.tool = load_tool()
        self.prompt = (
            "Ты — помощник по нормативной документации.\n"
            "Общие правила:\n"
            "Не придумывай.\n"
            "Вопрос пользователя: {question}\n"
            "Твой ответ:"
        )

    def test_rule_is_added_before_question(self):
        out = self.tool.add_rule(self.prompt)
        self.assertIn(self.tool.MARKER, out)
        self.assertLess(out.index(self.tool.MARKER), out.index("Вопрос пользователя"))

    def test_rule_survives_second_run(self):
        once = self.tool.add_rule(self.prompt)
        twice = self.tool.add_rule(once)
        self.assertEqual(once, twice)
        self.assertEqual(once.count(self.tool.MARKER), 1)

    def test_rule_demands_verbatim_link(self):
        out = self.tool.add_rule(self.prompt)
        self.assertIn("/media/", out)
        self.assertIn("дословно", out)

    def test_prompt_without_anchor_is_untouched(self):
        # Узел без подстановки вопроса — не наш; правило не должно
        # появиться в случайном месте промпта.
        self.assertEqual(self.tool.add_rule("просто текст"), "просто текст")

    def test_find_prompt_locates_node(self):
        flow = {"data": {"nodes": [
            {"id": "a", "data": {"node": {"template": {"template": {"value": "без"}}}}},
            {"id": "b", "data": {"node": {"template": {"template": {"value": self.prompt}}}}},
        ]}}
        node, field = self.tool.find_prompt(flow)
        self.assertEqual(node["id"], "b")
        self.assertIsNotNone(field)


if __name__ == "__main__":
    unittest.main()
