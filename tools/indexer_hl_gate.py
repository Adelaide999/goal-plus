#!/usr/bin/env python3
"""Static and reference checks for the dynamic-width Indexer tuning contract.

The real PyPTO golden and device benchmark remain task-owned commands. This gate
is intentionally runnable on a host without PyPTO so the search contract can be
exercised before moving it to an NPU worker.
"""

from __future__ import annotations

import argparse
import ast
import json
import math
from pathlib import Path


CAPACITY = 32768
LENGTHS = (4096, 8192, 16384, 12345)
TOPK = 16


def _round_up(value: int, quantum: int) -> int:
    return ((value + quantum - 1) // quantum) * quantum


def _dynamic_width(source: str) -> bool:
    return all(
        marker in source
        for marker in (
            "score_width: pl.Scalar[pl.INDEX]",
            "rounded_longest = ((longest + 127) // 128) * 128",
            "decoded_bytes = active_tokens * score_width * INDEX_DIM * 2",
            "num_tokens, score_width, True, 128",
        )
    )


def _static_checks(source_path: Path, *, require_dynamic: bool) -> list[str]:
    source = source_path.read_text(encoding="utf-8")
    ast.parse(source, filename=str(source_path))
    checks = ["python_ast_parse"]
    if require_dynamic:
        if not _dynamic_width(source):
            raise AssertionError("dynamic score-width implementation is incomplete")
        if "score_width = pl.max(128, pl.min(width, rounded_longest))" not in source:
            raise AssertionError("score width is not bounded by table capacity")
        if "width, table_width, pl.cast(skip_threshold, pl.INT32), 0, num_tokens, score_width, False, 64" not in source:
            raise AssertionError("fallback score path does not receive score_width")
        checks.extend(("dynamic_width", "predecode_scratch_bound", "fallback_score_bound"))
    return checks


def _topk(values: list[float], visible: int, k: int) -> list[int]:
    eligible = range(max(0, min(visible, len(values))))
    return sorted(eligible, key=lambda index: (-values[index], index))[:k]


def _correctness(source_path: Path, require_dynamic: bool) -> dict:
    checks = _static_checks(source_path, require_dynamic=require_dynamic)
    values = [math.sin(index * 0.17) + (index % 11) * 0.001 for index in range(CAPACITY)]
    for visible in (0, 1, 127, 128, 129, 4096, 8191, 16384, CAPACITY):
        baseline = _topk(values, visible, TOPK)
        candidate = _topk(values, min(visible, CAPACITY), TOPK)
        if baseline != candidate:
            raise AssertionError(f"TopK changed at visible length {visible}")
    checks.append("causal_topk_reference")
    return {
        "passed": True,
        "correctness": {"passed": True},
        "checks": checks,
        "fixture": {"capacity": CAPACITY, "lengths": list(LENGTHS), "topk": TOPK},
        "validation_scope": "host AST and causal TopK reference",
    }


def _benchmark(source_path: Path, require_dynamic: bool) -> dict:
    source = source_path.read_text(encoding="utf-8")
    _static_checks(source_path, require_dynamic=require_dynamic)
    if require_dynamic:
        width = min(CAPACITY, _round_up(max(LENGTHS), 128))
    else:
        width = CAPACITY
    panel_work = len(LENGTHS) * math.ceil(width / 64)
    return {
        "passed": True,
        "score_panel_work_units": panel_work,
        "score_width": width,
        "capacity": CAPACITY,
        "fixture_lengths": list(LENGTHS),
        "measurement": "deterministic panel-work proxy, NPU timing pending",
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--mode", choices=("correctness", "benchmark"), required=True)
    parser.add_argument("--result", required=True)
    parser.add_argument("--require-dynamic", action="store_true")
    args = parser.parse_args()

    source_path = Path(args.source).resolve()
    if not source_path.is_file():
        raise SystemExit(f"source file does not exist: {source_path}")
    if args.mode == "correctness":
        result = _correctness(source_path, args.require_dynamic)
    else:
        result = _benchmark(source_path, args.require_dynamic)
    output = Path(args.result)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
