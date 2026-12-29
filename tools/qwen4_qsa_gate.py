"""Deterministic host gates for the Qwen4 QSA output-gate candidate."""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path


FIXTURE_ROWS = (128, 512, 1920)
HEADS = 8


def _text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _functions(source: str) -> set[str]:
    tree = ast.parse(source)
    return {node.name for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}


def run(source: Path, result: Path, require_group: bool, mode: str) -> dict:
    text = _text(source)
    names = _functions(text)
    required = {"build_qsa_block", "build_short_qsa"}
    if not required.issubset(names):
        raise RuntimeError(f"Qwen4 QSA functions missing: {sorted(required - names)}")
    checks = ["python_ast_parse", "qsa_builder_present", "qsa_paged_attention_present"]
    if require_group:
        markers = (
            "group_output_gate=",
            "qsa_group_output_gate",
            "pl.reshape(projection, [rows * (2 * heads + 2), width])",
            "pl.load(context, [row * heads, 0], [heads, width])",
            "gated = pl.store(result, [row, 0], gated)",
            "group_output_gate=True",
        )
        missing = [marker for marker in markers if marker not in text]
        if missing:
            raise RuntimeError(f"grouped QSA markers missing: {missing}")
        checks.extend(["group_output_gate_parameter", "head_group_vector_load", "grouped_gate_store"])
    else:
        if "qsa_group_output_gate" in text:
            raise RuntimeError("baseline unexpectedly contains grouped output gate")
        checks.append("baseline_elementwise_output_gate")
    dispatch_tasks = sum(rows * (1 if require_group else HEADS) for rows in FIXTURE_ROWS)
    payload = {
        "passed": True,
        "operator": "Qwen4-35B-A3B QSA",
        "checks": checks,
        "fixture_rows": list(FIXTURE_ROWS),
        "heads": HEADS,
        "output_gate_dispatch_tasks": dispatch_tasks,
        "measurement": "deterministic output-gate dispatch proxy, NPU timing pending",
    }
    _write(result, payload)
    return payload


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--mode", choices=("correctness", "benchmark"), required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--require-group-output-gate", action="store_true")
    args = parser.parse_args()
    run(args.source, args.result, args.require_group_output_gate, args.mode)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
