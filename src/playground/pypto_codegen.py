"""Deterministic recipe-to-source code generation for PyPTO search.

Recipes describe a transformation in terms of an anchor and parameters. The
generator materializes source code in the current parent workspace, so a task
does not have to carry a precomputed patch. The resulting source still goes
through the normal HL gates.
"""

from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path
from typing import Any


class PyPTOCodegenFailure(RuntimeError):
    """Raised when a recipe cannot be safely materialized."""


_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _identifier(value: Any, field: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise PyPTOCodegenFailure(f"recipe {field} 必须是 Python 标识符")
    return value


def _integer(value: Any, field: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise PyPTOCodegenFailure(f"recipe {field} 必须是 >= {minimum} 的整数")
    return value


def _relative_file(candidate_root: Path, file: Any, allowed_files: list[str]) -> tuple[Path, str]:
    if not isinstance(file, str) or not file:
        raise PyPTOCodegenFailure("recipe 需要 file")
    path = (candidate_root / file).resolve()
    try:
        relative = path.relative_to(candidate_root.resolve())
    except ValueError as exc:
        raise PyPTOCodegenFailure(f"recipe 文件必须位于 source_root 内: {file}") from exc
    normalized = relative.as_posix()
    allowed = {Path(item).as_posix() for item in allowed_files}
    if allowed and normalized not in allowed:
        raise PyPTOCodegenFailure(f"recipe 修改超出 allowed_files: {normalized}")
    if not path.is_file():
        raise PyPTOCodegenFailure(f"recipe 文件不存在: {normalized}")
    return path, normalized


def _indent_for_anchor(text: str, anchor: str) -> str:
    line = anchor.splitlines()[0]
    return line[: len(line) - len(line.lstrip())]


def _anchor_insert(text: str, anchor: str, block: str) -> str:
    if not isinstance(anchor, str) or not anchor:
        raise PyPTOCodegenFailure("recipe 需要非空 anchor")
    count = text.count(anchor)
    if count != 1:
        raise PyPTOCodegenFailure(f"recipe anchor 出现 {count} 次，期望 1 次")
    position = text.index(anchor) + len(anchor)
    prefix = text[:position]
    suffix = text[position:]
    if not prefix.endswith("\n"):
        prefix += "\n"
    return prefix + block.rstrip("\n") + "\n" + suffix.lstrip("\n")


def _bounded_visible_width(parameters: dict[str, Any], source: str) -> tuple[str, list[dict[str, Any]]]:
    """Generate a causal-width setup from variable bindings and thresholds."""

    width = _identifier(parameters.get("width_var", "width"), "width_var")
    lengths = _identifier(parameters.get("lengths_var", "lengths"), "lengths_var")
    token_count = _identifier(parameters.get("token_count_var", "num_tokens"), "token_count_var")
    guard = _identifier(parameters.get("guard_var", "skip_short"), "guard_var")
    derived = _identifier(parameters.get("derived_var", "score_width"), "derived_var")
    threshold = _integer(parameters.get("threshold", 16384), "threshold")
    rounding = _integer(parameters.get("rounding", 128), "rounding")
    minimum = _integer(parameters.get("minimum", rounding), "minimum")
    anchor = parameters.get("anchor")
    if not isinstance(anchor, str) or source.count(anchor) != 1:
        raise PyPTOCodegenFailure("bounded_visible_width 的 anchor 必须在源码中唯一出现")
    indent = _indent_for_anchor(source, anchor)
    inner = indent + "    "
    block = "\n".join([
        f"{indent}{derived} = {width}",
        f"{indent}if {guard} and {width} > {threshold}:",
        f"{inner}longest = pl.cast(0, pl.INDEX)",
        f"{inner}for row in pl.range({token_count}):",
        f"{inner}    longest = pl.max(longest, pl.cast(pl.read({lengths}, [row]), pl.INDEX))",
        f"{inner}rounded_longest = ((longest + {rounding - 1}) // {rounding}) * {rounding}",
        f"{inner}{derived} = pl.max({minimum}, pl.min({width}, rounded_longest))",
    ])
    rewrites: list[dict[str, Any]] = []
    raw_rewrites = parameters.get("rewrites", [])
    if not isinstance(raw_rewrites, list):
        raise PyPTOCodegenFailure("bounded_visible_width rewrites 必须是数组")
    for index, item in enumerate(raw_rewrites):
        if not isinstance(item, dict):
            raise PyPTOCodegenFailure(f"rewrites[{index}] 必须是对象")
        old = item.get("old")
        new = item.get("new")
        count = item.get("count", 1)
        if not isinstance(old, str) or not old or not isinstance(new, str):
            raise PyPTOCodegenFailure(f"rewrites[{index}] 需要 old 和 new")
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise PyPTOCodegenFailure(f"rewrites[{index}].count 必须是正整数")
        rewrites.append({
            "old": old,
            "new": new,
            "count": count,
            "scope_start": item.get("scope_start"),
            "scope_end": item.get("scope_end"),
        })
    return _anchor_insert(source, anchor, block), rewrites


def _insert_python_block(parameters: dict[str, Any], source: str) -> tuple[str, list[tuple[str, str, int]]]:
    anchor = parameters.get("anchor")
    if not isinstance(anchor, str) or source.count(anchor) != 1:
        raise PyPTOCodegenFailure("insert_python_block 的 anchor 必须在源码中唯一出现")
    operations = parameters.get("operations")
    if not isinstance(operations, list) or not operations:
        raise PyPTOCodegenFailure("insert_python_block 需要非空 operations")
    indent = _indent_for_anchor(source, anchor)
    lines = []
    for index, operation in enumerate(operations):
        if not isinstance(operation, dict) or operation.get("op") != "assign":
            raise PyPTOCodegenFailure(f"operations[{index}] 只支持 assign")
        name = _identifier(operation.get("name"), f"operations[{index}].name")
        expression = operation.get("expr")
        if not isinstance(expression, str) or not expression.strip():
            raise PyPTOCodegenFailure(f"operations[{index}].expr 必须是非空表达式")
        lines.append(f"{indent}{name} = {expression}")
    return _anchor_insert(source, anchor, "\n".join(lines)), []


def _line_offsets(source: str) -> list[int]:
    offsets = [0]
    for match in re.finditer("\\n", source):
        offsets.append(match.end())
    return offsets


def _node_offsets(source: str, node: ast.AST) -> tuple[int, int]:
    if not hasattr(node, "lineno") or not hasattr(node, "end_lineno"):
        raise PyPTOCodegenFailure("源码节点缺少位置范围")
    offsets = _line_offsets(source)
    start = offsets[node.lineno - 1] + node.col_offset
    end = offsets[node.end_lineno - 1] + node.end_col_offset
    return start, end


def _find_headwise_loop(source: str) -> dict[str, Any]:
    """Find a repeated head-local elementwise loop without model-specific names.

    The matcher deliberately requires the full data, gate and output indexing
    pattern. It therefore cannot turn an arbitrary loop into a guessed rewrite.
    """

    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise PyPTOCodegenFailure(f"源码无法解析: {exc}") from exc
    parents: dict[int, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[id(child)] = parent
    for node in ast.walk(tree):
        if not isinstance(node, ast.For) or not isinstance(node.target, ast.Name):
            continue
        iterator = node.iter
        if not (isinstance(iterator, ast.Call) and isinstance(iterator.func, ast.Attribute)
                and iterator.func.attr == "spmd" and iterator.args):
            continue
        loop_text = ast.get_source_segment(source, node) or ""
        match = re.search(
            rf"for\s+{re.escape(node.target.id)}\s+in\s+pl\.spmd\(\s*"
            rf"(?P<rows>[A-Za-z_]\w*)\s*\*\s*(?P<heads>[A-Za-z_]\w*)",
            loop_text,
        )
        if not match:
            continue
        rows = match.group("rows")
        heads = match.group("heads")
        task = node.target.id
        row_match = re.search(rf"(?P<row>[A-Za-z_]\w*)\s*=\s*{task}\s*//\s*{heads}\b", loop_text)
        head_match = re.search(rf"(?P<head>[A-Za-z_]\w*)\s*=\s*{task}\s*%\s*{heads}\b", loop_text)
        if not row_match or not head_match:
            continue
        row = row_match.group("row")
        head = head_match.group("head")
        col_match = re.search(rf"(?P<col>[A-Za-z_]\w*)\s*=\s*{head}\s*\*\s*(?P<width>[A-Za-z_]\w*)\b", loop_text)
        if not col_match:
            continue
        col = col_match.group("col")
        width = col_match.group("width")
        data_match = re.search(
            rf"pl\.cast\(\s*(?P<context>[A-Za-z_]\w*)\[\s*{task}\s*:\s*{task}\s*\+\s*1\s*,\s*:\s*\]",
            loop_text,
        )
        gate_match = re.search(
            rf"pl\.cast\(\s*(?P<projection>[A-Za-z_]\w*)\[\s*{row}\s*:\s*{row}\s*\+\s*1\s*,\s*start\s*:\s*start\s*\+\s*{width}\s*\]",
            loop_text,
        )
        output_match = re.search(
            rf"(?P<output>[A-Za-z_]\w*)\[\s*{row}\s*:\s*{row}\s*\+\s*1\s*,\s*{col}\s*:\s*{col}\s*\+\s*{width}\s*\]\s*=\s*result",
            loop_text,
        )
        live_match = re.search(rf"if\s+{row}\s*<\s*(?P<live>[A-Za-z_]\w*)\b", loop_text)
        rounded_match = re.search(r"(?m)^\s*rounded\s*=\s*(?P<expr>[^\n]+)", loop_text)
        gate_type_match = re.search(
            rf"pl\.cast\(\s*{re.escape(gate_match.group('projection')) if gate_match else ''}"
            rf"\[\s*{re.escape(row)}\s*:\s*{re.escape(row)}\s*\+\s*1\s*,\s*start\s*:\s*start\s*\+\s*{re.escape(width)}\s*\]\s*,\s*"
            rf"target_type\s*=\s*pl\.(?P<dtype>[A-Za-z0-9_]+)",
            loop_text,
        ) if gate_match else None
        data_type_match = re.search(
            rf"pl\.cast\(\s*{re.escape(data_match.group('context')) if data_match else ''}"
            rf"\[\s*{re.escape(task)}\s*:\s*{re.escape(task)}\s*\+\s*1\s*,\s*:\s*\]\s*,\s*"
            rf"target_type\s*=\s*pl\.(?P<dtype>[A-Za-z0-9_]+)",
            loop_text,
        ) if data_match else None
        if not data_match or not gate_match or not output_match or not live_match or not rounded_match or not gate_type_match or not data_type_match:
            continue
        if "start = 2 *" not in loop_text or "pl.sigmoid" in loop_text:
            continue
        ancestors: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
        parent = parents.get(id(node))
        while parent is not None:
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)):
                ancestors.append(parent)
            parent = parents.get(id(parent))
        if not ancestors:
            continue
        outer = ancestors[-1]
        return {
            "loop": node,
            "function": outer,
            "rows": rows,
            "heads": heads,
            "width": width,
            "task": task,
            "row": row,
            "head": head,
            "col": col,
            "context": data_match.group("context"),
            "projection": gate_match.group("projection"),
            "output": output_match.group("output"),
            "live": live_match.group("live"),
            "rounded_expr": rounded_match.group("expr").strip(),
            "gate_dtype": gate_type_match.group("dtype"),
            "data_dtype": data_type_match.group("dtype"),
        }
    raise PyPTOCodegenFailure("没有找到可安全分组的独立 head 工作循环")


def _add_function_parameter(source: str, function: ast.FunctionDef | ast.AsyncFunctionDef, parameter: str) -> str:
    start, body_start = _node_offsets(source, function)
    body_node = function.body[0] if function.body else function
    body_offset, _ = _node_offsets(source, body_node)
    header = source[start:body_offset]
    if re.search(rf"\b{re.escape(parameter)}\s*=", header):
        return source
    marker = header.rfind("):")
    if marker < 0:
        raise PyPTOCodegenFailure("无法在函数签名中添加分组参数")
    absolute_marker = start + marker
    line_start = source.rfind("\n", start, absolute_marker) + 1
    indent = source[line_start:absolute_marker]
    indent = indent[: len(indent) - len(indent.lstrip())]
    insertion = ",\n" + indent + parameter
    return source[:absolute_marker] + insertion + source[absolute_marker:]


def _group_independent_head_work(parameters: dict[str, Any], source: str) -> tuple[str, list[dict[str, Any]]]:
    """Generate a guarded tile-level path from a structural head-loop match."""

    parameter = parameters.get("parameter", "group_independent_heads")
    parameter = _identifier(parameter, "parameter")
    group_size = parameters.get("group_size", parameters.get("heads_per_group", None))
    if group_size is not None:
        group_size = _integer(group_size, "group_size")
        if group_size <= 0:
            raise PyPTOCodegenFailure("group_size 必须大于 0")
    rows_threshold = parameters.get("rows_threshold", None)
    if rows_threshold is not None:
        rows_threshold = _integer(rows_threshold, "rows_threshold")
        if rows_threshold < 0:
            raise PyPTOCodegenFailure("rows_threshold 不能小于 0")
    match = _find_headwise_loop(source)
    source = _add_function_parameter(source, match["function"], f"{parameter}=True")
    match = _find_headwise_loop(source)
    loop_start, loop_end = _node_offsets(source, match["loop"])
    loop_text = source[loop_start:loop_end].rstrip("\n")
    line_start = source.rfind("\n", 0, loop_start) + 1
    base_indent = source[line_start:loop_start]
    if base_indent.strip():
        raise PyPTOCodegenFailure("独立 head 循环的缩进无法识别")
    original_loop = source[line_start:loop_end].rstrip("\n")
    rows = match["rows"]
    heads = match["heads"]
    width = match["width"]
    row = match["row"]
    context = match["context"]
    projection = match["projection"]
    output = match["output"]
    live = match["live"]
    group_size = group_size or heads
    group_guard = f"{parameter} and {rows} > {rows_threshold} and {heads} % {group_size} == 0" if rows_threshold is not None else f"{parameter} and {heads} % {group_size} == 0"
    group_count = f"({heads} // {group_size})"
    grouped = "\n".join([
        f"{base_indent}if {group_guard}:",
        f"{base_indent}    packed = pl.reshape({projection}, [{rows} * (2 * {heads} + 2), {width}])",
        f"{base_indent}    for group_task in pl.spmd({rows} * {group_count}, name_hint=\"group_independent_head_work\"):",
        f"{base_indent}        {row} = group_task // {group_count}",
        f"{base_indent}        group = group_task % {group_count}",
        f"{base_indent}        head_offset = group * {group_size}",
        f"{base_indent}        if {row} < {live}:",
        f"{base_indent}            data = pl.cast(pl.load({context}, [{row} * {heads} + head_offset, 0], [{group_size}, {width}]), target_type=pl.{match['data_dtype']})",
        f"{base_indent}            packed_query_gate = pl.load(packed, [{row} * (2 * {heads} + 2) + head_offset, 0], [2 * {group_size}, {width}])",
        f"{base_indent}            gate_rows = pl.slice(pl.reshape(packed_query_gate, [{group_size}, 2 * {width}]), [{group_size}, {width}], [0, {width}])",
        f"{base_indent}            gate = pl.cast(gate_rows, target_type=pl.{match['gate_dtype']})",
        f"{base_indent}            den = pl.add(pl.exp(pl.minimum(pl.neg(gate), 80.0)), 1.0)",
        f"{base_indent}            recip = pl.recip(den)",
        f"{base_indent}            sigmoid = pl.mul(recip, pl.add(pl.neg(pl.mul(den, recip)), 2.0))",
        f"{base_indent}            rounded = {match['rounded_expr']}",
        f"{base_indent}            grouped = pl.cast(pl.mul(data, rounded), target_type=pl.BF16, mode=\"rint\")",
        f"{base_indent}        else:",
        f"{base_indent}            grouped = pl.tile.full([{group_size}, {width}], value=0.0, dtype=pl.BF16)",
        f"{base_indent}        result = pl.reshape(grouped, [1, {group_size} * {width}])",
        f"{base_indent}        {output} = pl.store(result, [{row}, head_offset * {width}], {output})",
        f"{base_indent}else:",
        textwrap.indent(original_loop, "    "),
    ])
    generated = source[:line_start] + grouped + source[loop_end:]
    return generated, []


def materialize_recipe(candidate_root: Path, action: dict[str, Any], allowed_files: list[str]) -> list[str]:
    """Apply a structured recipe and return the modified relative files."""

    recipe_id = action.get("recipe_id")
    parameters = action.get("parameters")
    if not isinstance(recipe_id, str) or not recipe_id:
        raise PyPTOCodegenFailure("recipe action 需要 recipe_id")
    if not isinstance(parameters, dict):
        raise PyPTOCodegenFailure("recipe action 需要 parameters 对象")
    path, relative = _relative_file(candidate_root, action.get("file"), allowed_files)
    source = path.read_text(encoding="utf-8")
    if recipe_id == "bounded_visible_width":
        generated, rewrites = _bounded_visible_width(parameters, source)
    elif recipe_id == "insert_python_block":
        generated, rewrites = _insert_python_block(parameters, source)
    elif recipe_id == "group_independent_head_work":
        generated, rewrites = _group_independent_head_work(parameters, source)
    else:
        raise PyPTOCodegenFailure(f"不支持的 recipe_id: {recipe_id}")
    for rewrite in rewrites:
        old = rewrite["old"]
        new = rewrite["new"]
        expected = rewrite["count"]
        scope_start = rewrite.get("scope_start")
        scope_end = rewrite.get("scope_end")
        if scope_start is None and scope_end is None:
            start, end = 0, len(generated)
        else:
            if not isinstance(scope_start, str) or not isinstance(scope_end, str):
                raise PyPTOCodegenFailure("recipe rewrite 的 scope_start 和 scope_end 必须同时提供")
            start = generated.find(scope_start)
            end_marker = generated.find(scope_end, start + len(scope_start)) if start >= 0 else -1
            if start < 0 or end_marker < 0:
                raise PyPTOCodegenFailure("recipe rewrite 的 scope 在源码中不存在或不完整")
            end = end_marker
        segment = generated[start:end]
        count = segment.count(old)
        if count != expected:
            raise PyPTOCodegenFailure(f"recipe rewrite 出现 {count} 次，期望 {expected}: {old}")
        generated = generated[:start] + segment.replace(old, new) + generated[end:]
    if generated == source:
        raise PyPTOCodegenFailure("recipe 没有生成源码变化")
    path.write_text(generated, encoding="utf-8")
    return [relative]
