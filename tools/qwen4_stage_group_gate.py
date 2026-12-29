"""Materialize the verified Qwen4 QSA output-gate grouping candidate."""

from __future__ import annotations

import argparse
from pathlib import Path


def replace_once(source: str, old: str, new: str) -> str:
    if source.count(old) != 1:
        raise ValueError(f"expected one occurrence of {old!r}, got {source.count(old)}")
    return source.replace(old, new, 1)


def stage(root: Path) -> list[str]:
    model_path = root / "serving" / "model.py"
    sync_path = root / "serving" / "synchronous.py"
    model = model_path.read_text(encoding="utf-8")
    signature = "                    physical_pages=4096, quantized=False, page_writes=False):"
    model = replace_once(
        model,
        signature,
        "                    physical_pages=4096, quantized=False, page_writes=False,\n"
        "                    group_output_gate=False):",
    )
    first = model.index("        for task in pl.spmd(rows * heads, name_hint=\"qsa_output_gate\")")
    last = model.index("        out = o_proj", first)
    original = model[first:last]
    grouped = """        if group_output_gate:
            packed = pl.reshape(projection, [rows * (2 * heads + 2), width])
            for row in pl.spmd(rows, name_hint=\"qsa_group_output_gate\"):
                if row < live:
                    data = pl.cast(pl.load(context, [row * heads, 0], [heads, width]), target_type=pl.FP32)
                    packed_query_gate = pl.load(packed, [row * (2 * heads + 2), 0], [2 * heads, width])
                    gate_rows = pl.slice(pl.reshape(packed_query_gate, [heads, 2 * width]), [heads, width], [0, width])
                    gate = pl.cast(gate_rows, target_type=pl.FP32)
                    den = pl.add(pl.exp(pl.minimum(pl.neg(gate), 80.0)), 1.0)
                    recip = pl.recip(den)
                    sigmoid = pl.mul(recip, pl.add(pl.neg(pl.mul(den, recip)), 2.0))
                    rounded = pl.cast(pl.cast(sigmoid, target_type=pl.BF16, mode=\"rint\"), target_type=pl.FP32)
                    result = pl.cast(pl.mul(data, rounded), target_type=pl.BF16, mode=\"rint\")
                else:
                    result = pl.full([1, q_channels], value=0.0, dtype=pl.BF16)
                gated = pl.store(result, [row, 0], gated)
        else:
""" + "".join("    " + line for line in original.splitlines(keepends=True))
    model = model[:first] + grouped + model[last:]
    model_path.write_text(model, encoding="utf-8")

    sync = sync_path.read_text(encoding="utf-8")
    old = "                                               quantized=True), *qsa_args)"
    new = "                                               quantized=True, group_output_gate=True), *qsa_args)"
    sync = replace_once(sync, old, new)
    sync_path.write_text(sync, encoding="utf-8")
    return ["serving/model.py", "serving/synchronous.py"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    print("\n".join(stage(args.root.resolve())))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
