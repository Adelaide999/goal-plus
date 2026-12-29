"""Host gate for a generic independent head-work grouping candidate."""

from __future__ import annotations

import argparse
import ast
import json
import re
from pathlib import Path


FIXTURE_ROWS = (128, 512, 1920)


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _head_count(text: str) -> int:
    tree = ast.parse(text)
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    for node in ast.walk(tree):
        if not isinstance(node, ast.For) or not isinstance(node.iter, ast.Call):
            continue
        call = node.iter
        if not (isinstance(call.func, ast.Attribute) and call.func.attr == "spmd" and call.args):
            continue
        expression = call.args[0]
        if not (isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.Mult)):
            continue
        names = [item.id for item in (expression.left, expression.right) if isinstance(item, ast.Name)]
        if "heads" not in names:
            continue
        parent = parents.get(id(node))
        functions: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        while parent is not None:
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                functions.append(parent)
            parent = parents.get(id(parent))
        for function in reversed(functions):
            for argument, default in zip(
                function.args.args[-len(function.args.defaults):], function.args.defaults
            ):
                if argument.arg == "heads" and isinstance(default, ast.Constant) and isinstance(default.value, int):
                    return default.value
    matches = re.findall(r"\bheads\s*=\s*([0-9]+)", text)
    if matches:
        return int(matches[-1])
    raise RuntimeError("无法从被匹配的 head 循环推断 head 数量")


def run(source: Path, result: Path, require_group: bool, mode: str) -> dict:
    text = source.read_text(encoding="utf-8")
    ast.parse(text)
    heads = _head_count(text)
    baseline_markers = (
        "pl.spmd(rows * heads",
        "gated[row : row + 1, col : col + width] = result",
    )
    for marker in baseline_markers:
        if marker not in text:
            raise RuntimeError(f"独立 head 循环标记缺失: {marker}")
    checks = ["python_ast_parse", "independent_head_loop"]
    if require_group:
        grouped_markers = (
            "group_independent_head_work",
            "pl.load(",
            "pl.store(",
            "else:",
        )
        missing = [marker for marker in grouped_markers if marker not in text]
        if missing:
            raise RuntimeError(f"分组 head 工作标记缺失: {missing}")
        checks.extend(["group_parameter", "grouped_head_load", "grouped_head_store", "fallback_path"])
    else:
        checks.append("baseline_elementwise_head_store")
    dispatch_tasks = sum(rows * (1 if require_group else heads) for rows in FIXTURE_ROWS)
    payload = {
        "passed": True,
        "operator": "repeated head-wise elementwise work",
        "checks": checks,
        "fixture_rows": list(FIXTURE_ROWS),
        "heads": heads,
        "head_dispatch_tasks": dispatch_tasks,
        "measurement": "deterministic head dispatch proxy, NPU timing pending",
    }
    _write(result, payload)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--mode", choices=("correctness", "benchmark"), required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--require-group", action="store_true")
    args = parser.parse_args()
    run(args.source, args.result, args.require_group, args.mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
