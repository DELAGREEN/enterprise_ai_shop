"""Добавляет в промпт ГОСТ-флоу правило про картинки из документов.

Зачем. Парсер дописывает в чанк markdown ``![подпись](/media/<sha>)``, но
модель считает это служебной разметкой и выбрасывает: на вопрос «покажи схему
сечения» она пересказывала чертёж словами, а ссылку не приводила. Проверено
на живом флоу: до правила ``/media`` в ответе отсутствовал, после — картинка
на месте.

Правило хранится в БД Langflow (узел Prompt Template), а не в репозитории,
поэтому его легко потерять: при пересоздании узла, импорте флоу из бэкапа или
откате. Этот скрипт восстанавливает его одной командой.

Использование::

    python langflow_components/tools/fix_prompt_images.py --flow <id>
    python langflow_components/tools/fix_prompt_images.py --flow <id> --apply
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DEFAULT_URL = os.getenv("LANGFLOW_URL", "http://localhost:7860/api/v1")

# Якорь, по которому находим нужный узел: у Prompt Template это единственное
# место с подстановкой вопроса.
ANCHOR = "Вопрос пользователя: {question}"

RULE = (
    "Изображения:\n"
    "Если во фрагменте контекста есть markdown-картинка вида ![подпись](/media/...), "
    "это схема или чертёж из документа. Вставь её в ответ дословно, отдельной строкой, "
    "сохранив ссылку целиком. Не пересказывай её словами и не выбрасывай: "
    "пользователь должен увидеть саму схему.\n"
)

# По чему понимаем, что правило уже стоит.
MARKER = "markdown-картинка"


def _request(url: str, key: str, method: str = "GET", payload: dict | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json", "x-api-key": key},
        method=method,
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        body = response.read()
    return json.loads(body) if body else {}


def find_prompt(flow: dict):
    """Возвращает (узел, поле) промпта или (None, None)."""
    for node in flow.get("data", {}).get("nodes", []):
        template = (node.get("data", {}).get("node") or {}).get("template") or {}
        field = template.get("template")
        if isinstance(field, dict) and ANCHOR in str(field.get("value") or ""):
            return node, field
    return None, None


def add_rule(value: str) -> str:
    """Дописывает правило перед вопросом. Идемпотентно."""
    if MARKER in value:
        return value
    return value.replace(ANCHOR, RULE + "\n" + ANCHOR)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flow", required=True, help="id флоу Langflow")
    parser.add_argument("--url", default=DEFAULT_URL, help="базовый URL API")
    parser.add_argument("--apply", action="store_true", help="записать изменения")
    args = parser.parse_args()

    key = os.getenv("LANGFLOW_API_KEY", "")
    if not key:
        print("не задан LANGFLOW_API_KEY", file=sys.stderr)
        return 2

    flow = _request(f"{args.url}/flows/{args.flow}", key)
    node, field = find_prompt(flow)
    if field is None:
        print(f"во флоу {args.flow} нет узла с подстановкой вопроса", file=sys.stderr)
        return 1

    before = str(field.get("value") or "")
    after = add_rule(before)
    if after == before:
        print(f"{node['id']}: правило уже есть, ничего не меняю")
        return 0

    print(f"{node['id']}: добавляю правило ({len(before)} -> {len(after)} символов)")
    if not args.apply:
        print("это был просмотр; для записи добавьте --apply")
        return 0

    payload = {
        "data": flow["data"],
        "name": flow.get("name"),
        "description": flow.get("description"),
        "endpoint_name": flow.get("endpoint_name"),
    }
    _request(f"{args.url}/flows/{args.flow}", key, method="PATCH", payload=payload)
    print("записано")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
