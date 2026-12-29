"""Small acceptance gate for the DeepSeek Shared GEMM Full-K task.

The benchmark mode deliberately reads the archived 227 receipt.  It is used
for policy and Bot pipeline replay.  A live device run must use a separate
command and must not be described as a new measurement from this gate.
"""

from __future__ import annotations

import argparse
import ast
import json
from pathlib import Path


def write_result(path: Path, result: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def source_text(source: Path) -> str:
    if not source.is_file():
        raise SystemExit(f"source file does not exist: {source}")
    return source.read_text(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--mode", choices=("compile", "correctness", "benchmark"), required=True)
    parser.add_argument("--result", type=Path, required=True)
    parser.add_argument("--require-full-k", action="store_true")
    parser.add_argument("--archive", type=Path)
    args = parser.parse_args()

    text = source_text(args.source)
    if args.mode == "compile":
        compile(text, str(args.source), "exec")
        write_result(args.result, {"passed": True, "source": str(args.source), "mode": args.mode})
        return 0

    if args.mode == "correctness":
        ast.parse(text, filename=str(args.source))
        function, = [node for node in ast.walk(ast.parse(text))
                     if isinstance(node, ast.FunctionDef)
                     and node.name == "make_decode_shared_moe_w8a8_inline"]
        calls = ast.get_source_segment(text, function) or ""
        full_k_count = calls.count("full_k_reuse=True")
        expected = 2 if args.require_full_k else 0
        passed = full_k_count == expected
        write_result(args.result, {
            "passed": passed,
            "operator": "DeepSeek V4.1 Flash Shared GEMM",
            "checks": ["python_ast_parse", "shared_gemm_function", "full_k_call_count"],
            "full_k_call_count": full_k_count,
            "expected_full_k_call_count": expected,
            "fixture": {"active": 1, "capacity": 16, "hidden": 5120, "intermediate": 2304, "dtype": "BF16"},
            "measurement": "source contract correctness, not a device timing",
        })
        return 0 if passed else 1

    if args.archive is None:
        raise SystemExit("benchmark mode requires --archive")
    archived = json.loads(args.archive.read_text(encoding="utf-8"))
    key = "candidate" if args.require_full_k else "baseline"
    measurement = archived.get(key)
    if not isinstance(measurement, dict) and args.require_full_k:
        measurement = archived.get("candidate_result")
    if not isinstance(measurement, dict):
        raise SystemExit(f"archive missing {key} measurement")
    value = measurement["effective_us_median"]
    write_result(args.result, {
        "passed": True,
        "effective_us": value,
        "effective_us_median": value,
        "metric_source": "archived_227_receipt",
        "archive": str(args.archive),
        "candidate": "full_k_reuse" if args.require_full_k else "baseline",
        "measurement": "archived 227 A3 receipt for Bot pipeline replay",
    })
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
