"""Правка значения входа кубика Langflow из командной строки.

Зачем отдельный скрипт: ``sync_flows.py`` заливает **код** и сверяет
только лимиты (``max_child_tokens`` и подобные). Настройки конкретного
документа — имя коллекции, ``doc_title``, ``top_k`` — он намеренно не
трогает. Но и руками в браузере их править плохо: правка не попадает в
git, и после пересоздания кубика настройка теряется.

Так и вышло с ГОСТ-флоу: ингест писал в коллекцию ``TESTSssss``, а чат
читал из ``Testtttttt``. Ни одной из них в Qdrant не было, поэтому флоу
не мог работать вообще — ни одной ошибки при этом никто не видел.

    python langflow_components/tools/set_flow_input.py \\
        --flow a47e0c35-da06-4f45-b4e5-2fa37526b428 \\
        --component QdrantHybridIngest \\
        --input collection_name --value ГОСТ --apply

Без ``--apply`` только показывает, что изменилось бы.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from sync_flows import api  # noqa: E402


def node_matches(node: dict, component: str, node_id: str | None) -> bool:
    if node_id and node.get("id") == node_id:
        return True
    if node_id:
        return False
    data = node.get("data") or {}
    return data.get("type") == component or (data.get("node") or {}).get(
        "display_name"
    ) == component


def coerce(value: str, current):
    """Приводит значение из командной строки к типу текущего значения.

    ``--value 10`` иначе записывает в ``IntInput`` строку ``"10"``: Langflow
    сохраняет её как есть, и компонент падает уже во время работы flow —
    ``'10'`` вместо ``10`` ломает сравнения и ``int()``. Из скрипта эта
    ошибка не видна, поэтому тип восстанавливаем здесь.
    """
    if isinstance(current, bool):
        return value.strip().lower() in {"1", "true", "да", "yes", "on"}
    if isinstance(current, int):
        return int(value)
    if isinstance(current, float):
        return float(value)
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--flow", required=True, help="flow_id")
    parser.add_argument("--component", default="",
                        help="тип кубика, например QdrantHybridIngest")
    parser.add_argument("--node-id", default=None, help="id кубика (точнее типа)")
    parser.add_argument("--input", required=True, help="имя входа в кубике")
    parser.add_argument("--value", required=True, help="новое значение")
    parser.add_argument("--apply", action="store_true", help="записать")
    parser.add_argument("--backup-dir", default="/tmp/langflow_backup")
    args = parser.parse_args()

    if not args.component and not args.node_id:
        raise SystemExit("нужен --component или --node-id")

    flow = api("GET", f"/flows/{args.flow}")
    data = flow.get("data") or {}
    nodes = data.get("nodes") or []

    matched = []
    for node in nodes:
        if not node_matches(node, args.component, args.node_id):
            continue
        template = (node.get("data") or {}).get("node", {}).get("template") or {}
        entry = template.get(args.input)
        if not isinstance(entry, dict) or "value" not in entry:
            print(f"  {node.get('id')}: входа {args.input!r} нет")
            continue
        matched.append((node.get("id"), entry))

    if not matched:
        raise SystemExit(
            f"во flow {args.flow} не найден кубик с входом {args.input!r}"
        )

    changed = False
    for node_id, entry in matched:
        have = entry["value"]
        wanted = coerce(args.value, have)
        if have == wanted:
            print(f"  {node_id}: {args.input} уже {wanted!r}")
            continue
        print(f"  {node_id}: {args.input} {have!r} -> {wanted!r}")
        if args.apply:
            entry["value"] = wanted
            changed = True

    if not (args.apply and changed):
        if not args.apply:
            print("\nэто был просмотр; для записи добавьте --apply")
        return 0

    backup = Path(args.backup_dir)
    backup.mkdir(parents=True, exist_ok=True)
    (backup / f"{args.flow}.json").write_text(
        json.dumps(flow, ensure_ascii=False, indent=1), encoding="utf-8"
    )

    payload = {key: flow[key] for key in (
        "name", "description", "data", "is_component", "endpoint_name",
        "webhook", "tags", "locked", "mcp_enabled", "action_name",
        "action_description",
    ) if key in flow}
    api("PATCH", f"/flows/{args.flow}", payload)
    print(f"  записано, копия: {backup / (args.flow + '.json')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
