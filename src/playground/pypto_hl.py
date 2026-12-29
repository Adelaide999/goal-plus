"""Run an automated PyPTO operator search from a versioned tuning contract.

The module deliberately keeps candidate generation and evaluation as explicit
interfaces. A generator can be a deterministic template, an external coding
agent, or a model service. The evaluator always runs the task's own compile,
correctness, and benchmark commands in isolated copies of the source tree.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import difflib
import hashlib
import json
import os
from pathlib import Path
import shutil
import statistics
import subprocess
from typing import Any

from .pypto_codegen import PyPTOCodegenFailure, materialize_recipe


SCHEMA_VERSION = 1


class PyPTOHLFailure(RuntimeError):
    """Raised when a tuning contract cannot be executed safely."""


@dataclass(frozen=True)
class StepResult:
    name: str
    command: Any
    exit_code: int
    duration_ms: int
    result: dict[str, Any] | None
    stdout_path: str
    stderr_path: str


def _read_json(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PyPTOHLFailure(f"无法读取 JSON 文件 {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise PyPTOHLFailure(f"JSON 文件必须是对象: {path}")
    return value


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _resolve_path(base: Path, value: str | Path, *, must_exist: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = base / path
    path = path.resolve()
    if must_exist and not path.exists():
        raise PyPTOHLFailure(f"路径不存在: {path}")
    return path


def _relative_path(root: Path, value: str | Path) -> Path:
    path = _resolve_path(root, value)
    try:
        relative = path.relative_to(root.resolve())
    except ValueError as exc:
        raise PyPTOHLFailure(f"路径必须位于 source_root 内: {value}") from exc
    if str(relative) in {"", "."}:
        raise PyPTOHLFailure("不允许把 source_root 本身作为修改文件")
    return relative


def _command_value(command: Any) -> str | list[str]:
    if isinstance(command, str) and command.strip():
        return command
    if isinstance(command, list) and command and all(isinstance(item, str) and item for item in command):
        return command
    raise PyPTOHLFailure("command 必须是非空字符串或字符串数组")


def _metric_value(value: Any, path: str | None) -> float | None:
    current = value
    if path:
        for part in path.split("."):
            if not isinstance(current, dict) or part not in current:
                return None
            current = current[part]
    if isinstance(current, bool) or not isinstance(current, (int, float)):
        return None
    return float(current)


def _set_metric_value(value: dict[str, Any], path: str | None, metric: float) -> None:
    """Set a dotted metric path in an aggregated result object."""

    if not path:
        return
    parts = path.split(".")
    current = value
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child
    current[parts[-1]] = metric


def _sha256_files(root: Path, files: list[str]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for value in files:
        relative = _relative_path(root, value)
        path = root / relative
        if not path.is_file():
            raise PyPTOHLFailure(f"源文件不存在: {relative}")
        hashes[str(relative).replace("\\", "/")] = hashlib.sha256(path.read_bytes()).hexdigest()
    return hashes


def _snapshot_id(root: Path, files: list[str]) -> str:
    """Return a stable identity for the source files used by this search."""

    payload = json.dumps(_sha256_files(root, files), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _git_revision(root: Path) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    value = completed.stdout.strip()
    return value or None


def _copy_workspace(source_root: Path, destination: Path) -> None:
    ignored = shutil.ignore_patterns(".git", ".tmp", ".runtime", "__pycache__", "*.pyc")
    shutil.copytree(source_root, destination, ignore=ignored)


def _read_step_result(workspace: Path, step: dict[str, Any]) -> dict[str, Any] | None:
    result_file = step.get("result_file")
    if not result_file:
        return None
    path = _resolve_path(workspace, result_file)
    if not path.is_file():
        raise PyPTOHLFailure(f"步骤声明的 result_file 不存在: {path}")
    result = _read_json(path)
    return result


def _run_steps(
    workspace: Path,
    steps: list[dict[str, Any]],
    output_dir: Path,
    environment: dict[str, str],
) -> list[StepResult]:
    results: list[StepResult] = []
    for index, raw_step in enumerate(steps):
        if not isinstance(raw_step, dict):
            raise PyPTOHLFailure(f"steps[{index}] 必须是对象")
        name = raw_step.get("name")
        if not isinstance(name, str) or not name:
            raise PyPTOHLFailure(f"steps[{index}] 缺少 name")
        command = _command_value(raw_step.get("command"))
        timeout = raw_step.get("timeout_seconds", 1800)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise PyPTOHLFailure(f"步骤 {name} 的 timeout_seconds 无效")
        step_dir = output_dir / f"{index:02d}-{name}"
        step_dir.mkdir(parents=True, exist_ok=True)
        stdout_path = step_dir / "stdout.log"
        stderr_path = step_dir / "stderr.log"
        started = datetime.now(timezone.utc)
        child_environment = os.environ.copy()
        child_environment.update(environment)
        child_environment.update({str(key): str(value) for key, value in (raw_step.get("env") or {}).items()})
        try:
            completed = subprocess.run(
                command,
                cwd=workspace,
                env=child_environment,
                capture_output=True,
                text=True,
                timeout=float(timeout),
                shell=isinstance(command, str),
                check=False,
            )
            exit_code = completed.returncode
            stdout = completed.stdout
            stderr = completed.stderr
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            stdout = exc.stdout or ""
            stderr = (exc.stderr or "") + f"\nTimed out after {timeout} seconds\n"
        stdout_path.write_text(stdout, encoding="utf-8", errors="replace")
        stderr_path.write_text(stderr, encoding="utf-8", errors="replace")
        duration_ms = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
        result = _read_step_result(workspace, raw_step) if exit_code == 0 else None
        results.append(StepResult(
            name=name,
            command=command,
            exit_code=exit_code,
            duration_ms=duration_ms,
            result=result,
            stdout_path=str(stdout_path),
            stderr_path=str(stderr_path),
        ))
        if exit_code != 0:
            break
    return results


def _validate_measurement(value: Any) -> dict[str, Any]:
    if value is None:
        return {"warmup": 0, "rounds": 1, "statistic": "median"}
    if not isinstance(value, dict):
        raise PyPTOHLFailure("measurement 必须是对象")
    warmup = value.get("warmup", 0)
    rounds = value.get("rounds", 1)
    if isinstance(warmup, bool) or not isinstance(warmup, int) or warmup < 0:
        raise PyPTOHLFailure("measurement.warmup 必须是非负整数")
    if isinstance(rounds, bool) or not isinstance(rounds, int) or rounds < 1:
        raise PyPTOHLFailure("measurement.rounds 必须是正整数")
    statistic = value.get("statistic", "median")
    if statistic != "median":
        raise PyPTOHLFailure("measurement.statistic 当前只支持 median")
    return {"warmup": warmup, "rounds": rounds, "statistic": statistic}


def _aggregate_step_results(
    runs: list[list[StepResult]],
    metric_path: str | None,
) -> list[StepResult]:
    if not runs:
        return []
    by_name: dict[str, list[StepResult]] = {}
    order: list[str] = []
    for run in runs:
        for step in run:
            if step.name not in by_name:
                order.append(step.name)
                by_name[step.name] = []
            by_name[step.name].append(step)
    aggregated: list[StepResult] = []
    for name in order:
        samples = by_name[name]
        last = samples[-1]
        result = dict(last.result) if isinstance(last.result, dict) else last.result
        numeric = [
            value for step in samples
            for value in [_metric_value(step.result, metric_path)]
            if value is not None
        ]
        if isinstance(result, dict) and numeric:
            median = float(statistics.median(numeric))
            variance = float(statistics.pvariance(numeric)) if len(numeric) > 1 else 0.0
            spread = ((max(numeric) - min(numeric)) / abs(median)) if median else (0.0 if max(numeric) == min(numeric) else float("inf"))
            _set_metric_value(result, metric_path, median)
            result["measurement_statistics"] = {
                "statistic": "median",
                "samples": numeric,
                "sample_count": len(numeric),
                "median": median,
                "variance": variance,
                "min": float(min(numeric)),
                "max": float(max(numeric)),
                "relative_spread": spread,
            }
        aggregated.append(StepResult(
            name=last.name,
            command=last.command,
            exit_code=last.exit_code,
            duration_ms=sum(step.duration_ms for step in samples),
            result=result,
            stdout_path=last.stdout_path,
            stderr_path=last.stderr_path,
        ))
    return aggregated


def _run_steps_stable(
    workspace: Path,
    steps: list[dict[str, Any]],
    output_dir: Path,
    environment: dict[str, str],
    measurement: dict[str, Any] | None,
    metric_path: str | None,
) -> list[StepResult]:
    config = _validate_measurement(measurement)
    if config["warmup"] == 0 and config["rounds"] == 1:
        return _run_steps(workspace, steps, output_dir, environment)
    measured: list[list[StepResult]] = []
    total = config["warmup"] + config["rounds"]
    for index in range(total):
        run_dir = output_dir / (f"warmup-{index:02d}" if index < config["warmup"] else f"run-{index - config['warmup']:02d}")
        run_results = _run_steps(workspace, steps, run_dir, environment)
        if any(step.exit_code != 0 for step in run_results):
            return run_results
        if index >= config["warmup"]:
            measured.append(run_results)
    return _aggregate_step_results(measured, metric_path)


def _apply_action(candidate_root: Path, action: dict[str, Any], patch_base: Path, allowed_files: list[str]) -> list[str]:
    allowed_paths = {str(_relative_path(candidate_root, value)).replace("\\", "/") for value in allowed_files}

    def ensure_allowed(relative: Path) -> None:
        normalized = str(relative).replace("\\", "/")
        if allowed_paths and normalized not in allowed_paths:
            raise PyPTOHLFailure(f"候选修改超出 allowed_files: {normalized}")

    action_type = action.get("type")
    if action_type == "recipe":
        try:
            return materialize_recipe(candidate_root, action, allowed_files)
        except PyPTOCodegenFailure as exc:
            raise PyPTOHLFailure(str(exc)) from exc
    if action_type == "source_edit":
        patch = action.get("patch")
        file = action.get("file")
        if not isinstance(patch, str) or not isinstance(file, str):
            raise PyPTOHLFailure("source_edit 需要可执行的 patch 和 file")
        return _apply_action(
            candidate_root,
            {"type": "patch_file", "patch": patch, "allowed_files": [file]},
            patch_base,
            allowed_files,
        )
    if action_type == "source_replace":
        relative = _relative_path(candidate_root, action.get("file", ""))
        ensure_allowed(relative)
        path = candidate_root / relative
        text = path.read_text(encoding="utf-8")
        replacements = action.get("replacements")
        if not isinstance(replacements, list) or not replacements:
            raise PyPTOHLFailure("source_replace 需要非空 replacements")
        for replacement in replacements:
            if not isinstance(replacement, dict):
                raise PyPTOHLFailure("replacement 必须是对象")
            old = replacement.get("old")
            new = replacement.get("new")
            if not isinstance(old, str) or not isinstance(new, str) or not old:
                raise PyPTOHLFailure("replacement 需要非空 old 和字符串 new")
            count = text.count(old)
            expected = replacement.get("count", 1)
            if count != expected:
                raise PyPTOHLFailure(f"{relative} 中 old 出现 {count} 次，期望 {expected}")
            text = text.replace(old, new)
        path.write_text(text, encoding="utf-8")
        return [str(relative).replace("\\", "/")]
    if action_type == "patch_file":
        patch_file = _resolve_path(patch_base, action.get("patch", ""), must_exist=True)
        patch_paths = set()
        for line in patch_file.read_text(encoding="utf-8").splitlines():
            if not (line.startswith("--- a/") or line.startswith("+++ b/")):
                continue
            value = line[6:]
            if value == "/dev/null":
                continue
            value = value.split("\t", 1)[0]
            relative = Path(value)
            if relative.is_absolute() or ".." in relative.parts:
                raise PyPTOHLFailure(f"patch 包含非法路径: {value}")
            patch_paths.add(str(relative).replace("\\", "/"))
        if not patch_paths:
            raise PyPTOHLFailure("patch_file 没有声明可修改的文件")
        for value in sorted(patch_paths):
            ensure_allowed(Path(value))
        command = ["git", "apply", "--check", "--whitespace=nowarn", str(patch_file)]
        checked = subprocess.run(command, cwd=candidate_root, capture_output=True, text=True, check=False)
        if checked.returncode != 0:
            raise PyPTOHLFailure(f"patch 检查失败: {checked.stderr.strip() or checked.stdout.strip()}")
        applied = subprocess.run(
            ["git", "apply", "--whitespace=nowarn", str(patch_file)],
            cwd=candidate_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if applied.returncode != 0:
            raise PyPTOHLFailure(f"patch 应用失败: {applied.stderr.strip() or applied.stdout.strip()}")
        declared = action.get("allowed_files")
        if declared is not None and not isinstance(declared, list):
            raise PyPTOHLFailure("patch_file 的 allowed_files 必须是数组")
        if declared:
            declared_paths = {
                str(_relative_path(candidate_root, item)).replace("\\", "/")
                for item in declared
            }
            if declared_paths != patch_paths:
                raise PyPTOHLFailure("patch_file 的 allowed_files 与 patch 实际文件不一致")
        return sorted(patch_paths)
    raise PyPTOHLFailure(f"不支持的 action.type: {action_type}")


def _diff_files(before: Path, after: Path, files: list[str]) -> str:
    chunks: list[str] = []
    for value in files:
        relative = _relative_path(before, value)
        old_path = before / relative
        new_path = after / relative
        old_lines = old_path.read_text(encoding="utf-8").splitlines(keepends=True) if old_path.exists() else []
        new_lines = new_path.read_text(encoding="utf-8").splitlines(keepends=True) if new_path.exists() else []
        chunks.extend(difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=f"a/{relative}",
            tofile=f"b/{relative}",
        ))
    return "".join(chunks)


def _step_status(step: StepResult) -> str:
    if step.exit_code != 0:
        return "failed"
    if step.result is None:
        return "passed"
    passed = step.result.get("passed")
    if passed is None and isinstance(step.result.get("correctness"), dict):
        passed = step.result["correctness"].get("passed")
    if passed is False:
        return "failed"
    return "passed"


def _measurement_statistics(step: StepResult | None) -> dict[str, Any] | None:
    if step is None or not isinstance(step.result, dict):
        return None
    value = step.result.get("measurement_statistics")
    return value if isinstance(value, dict) else None


def _evaluate_gate(
    baseline_steps: list[StepResult],
    candidate_steps: list[StepResult],
    metric: dict[str, Any],
    *,
    enforce_performance: bool = True,
) -> dict[str, Any]:
    baseline_by_name = {step.name: step for step in baseline_steps}
    candidate_by_name = {step.name: step for step in candidate_steps}
    failures = [step.name for step in candidate_steps if _step_status(step) == "failed"]
    correctness_names = metric.get("correctness_steps") or [
        step.name for step in candidate_steps if "correct" in step.name.lower() or "golden" in step.name.lower()
    ]
    for name in correctness_names:
        step = candidate_by_name.get(name)
        if step is None or _step_status(step) != "passed":
            failures.append(name)
    metric_step_name = metric.get("step", "benchmark")
    baseline_step = baseline_by_name.get(metric_step_name)
    candidate_step = candidate_by_name.get(metric_step_name)
    metric_path = metric.get("path")
    baseline_value = _metric_value(baseline_step.result if baseline_step else None, metric_path)
    candidate_value = _metric_value(candidate_step.result if candidate_step else None, metric_path)
    if baseline_value is None or candidate_value is None:
        failures.append(f"metric:{metric_step_name}.{metric_path or ''}".rstrip("."))
    direction = metric.get("direction", "lower")
    if direction not in {"lower", "higher"}:
        raise PyPTOHLFailure("metric.direction 必须是 lower 或 higher")
    gain_pct = None
    if baseline_value and candidate_value is not None:
        gain_pct = (baseline_value - candidate_value) / baseline_value * 100 if direction == "lower" else (candidate_value - baseline_value) / baseline_value * 100
        if enforce_performance:
            minimum = float(metric.get("min_gain_pct", 0))
            if gain_pct < minimum:
                failures.append(f"performance:{gain_pct:.4f}%<{minimum:.4f}%")
    baseline_statistics = _measurement_statistics(baseline_step)
    candidate_statistics = _measurement_statistics(candidate_step)
    max_spread = metric.get("max_relative_spread")
    if max_spread is not None:
        try:
            max_spread = float(max_spread)
        except (TypeError, ValueError) as exc:
            raise PyPTOHLFailure("metric.max_relative_spread 必须是数字") from exc
        if max_spread < 0:
            raise PyPTOHLFailure("metric.max_relative_spread 不能小于 0")
        for label, statistics_value in (("baseline", baseline_statistics), ("candidate", candidate_statistics)):
            spread = statistics_value.get("relative_spread") if statistics_value else None
            if spread is None:
                failures.append(f"stability:{label}:missing_statistics")
            elif spread > max_spread:
                failures.append(f"stability:{label}:{spread:.6f}>{max_spread:.6f}")
    worst_regression_pct = None
    if baseline_statistics and candidate_statistics:
        baseline_samples = baseline_statistics.get("samples")
        candidate_samples = candidate_statistics.get("samples")
        if isinstance(baseline_samples, list) and isinstance(candidate_samples, list) and baseline_samples and candidate_samples:
            paired = zip(baseline_samples, candidate_samples)
            regressions = []
            for baseline_sample, candidate_sample in paired:
                if not isinstance(baseline_sample, (int, float)) or not isinstance(candidate_sample, (int, float)) or baseline_sample == 0:
                    continue
                regression = ((candidate_sample - baseline_sample) / abs(baseline_sample) * 100) if direction == "lower" else ((baseline_sample - candidate_sample) / abs(baseline_sample) * 100)
                regressions.append(float(regression))
            if regressions:
                worst_regression_pct = round(max(regressions), 4)
    return {
        "passed": not failures,
        "failures": list(dict.fromkeys(failures)),
        "baseline_value": baseline_value,
        "candidate_value": candidate_value,
        "gain_pct": round(gain_pct, 4) if gain_pct is not None else None,
        "metric_step": metric_step_name,
        "metric_path": metric_path,
        "direction": direction,
        "baseline_statistics": baseline_statistics,
        "candidate_statistics": candidate_statistics,
        "worst_regression_pct": worst_regression_pct,
    }


def _serialize_steps(steps: list[StepResult]) -> list[dict[str, Any]]:
    return [{
        "name": step.name,
        "command": step.command,
        "exit_code": step.exit_code,
        "duration_ms": step.duration_ms,
        "result": step.result,
        "stdout_path": step.stdout_path,
        "stderr_path": step.stderr_path,
    } for step in steps]


def _validate_live_npu_config(value: Any) -> dict[str, Any] | None:
    """Validate the opt-in real-device validation contract."""

    if value is None:
        return None
    if not isinstance(value, dict):
        raise PyPTOHLFailure("live_npu 必须是对象")
    if value.get("enabled", True) is False:
        return None
    baseline = value.get("baseline")
    candidate = value.get("candidate")
    if not isinstance(baseline, dict) or not isinstance(candidate, dict):
        raise PyPTOHLFailure("live_npu 必须同时声明 baseline 和 candidate")
    baseline_steps = baseline.get("steps")
    candidate_steps = candidate.get("steps")
    if not isinstance(baseline_steps, list) or not baseline_steps:
        raise PyPTOHLFailure("live_npu.baseline.steps 不能为空")
    if not isinstance(candidate_steps, list) or not candidate_steps:
        raise PyPTOHLFailure("live_npu.candidate.steps 不能为空")
    metric = value.get("metric")
    if not isinstance(metric, dict) or not metric.get("path"):
        raise PyPTOHLFailure("live_npu.metric.path 是必填项")
    hardware = value.get("hardware", "ascend-npu")
    if not isinstance(hardware, str) or not hardware.strip():
        raise PyPTOHLFailure("live_npu.hardware 必须是非空字符串")
    environment = value.get("environment") or {}
    if not isinstance(environment, dict) or not all(isinstance(key, str) for key in environment):
        raise PyPTOHLFailure("live_npu.environment 必须是字符串键对象")
    receipt_steps = value.get("receipt_steps") or []
    if not isinstance(receipt_steps, list) or not all(isinstance(item, str) and item for item in receipt_steps):
        raise PyPTOHLFailure("live_npu.receipt_steps 必须是字符串数组")
    return {
        "enabled": True,
        "required": bool(value.get("required", True)),
        "hardware": hardware,
        "baseline_steps": baseline_steps,
        "candidate_steps": candidate_steps,
        "metric": metric,
        "measurement": _validate_measurement(value.get("measurement")),
        "environment": {str(key): str(item) for key, item in environment.items()},
        "receipt_steps": receipt_steps,
    }


def _live_environment(
    base_environment: dict[str, str],
    live_config: dict[str, Any],
    *,
    role: str,
    candidate: str,
    workspace: Path,
    run_dir: Path,
    iteration: int,
) -> dict[str, str]:
    environment = {**base_environment, **live_config["environment"]}
    environment.update({
        "PYPTO_HL_LIVE": "1",
        "PYPTO_HL_LIVE_ROLE": role,
        "PYPTO_HL_LIVE_CANDIDATE": candidate,
        "PYPTO_HL_LIVE_DEVICE_KIND": live_config["hardware"],
        "PYPTO_HL_LIVE_SOURCE_ROOT": str(workspace),
        "PYPTO_HL_LIVE_RUN_DIR": str(run_dir),
        "PYPTO_HL_ITERATION": str(iteration),
    })
    return environment


def _device_receipt_failures(steps: list[StepResult], live_config: dict[str, Any]) -> list[str]:
    """Require an auditable device receipt so a host proxy cannot be called live evidence."""

    names = set(live_config["receipt_steps"]) or {step.name for step in steps}
    failures: list[str] = []
    for step in steps:
        if step.name not in names:
            continue
        result = step.result
        if not isinstance(result, dict):
            failures.append(f"{step.name}:missing_result")
            continue
        if result.get("executed_on_npu") is not True:
            failures.append(f"{step.name}:executed_on_npu")
        if result.get("hardware") != live_config["hardware"]:
            failures.append(f"{step.name}:hardware")
    return failures


def _apply_device_receipt_gate(
    gate: dict[str, Any],
    steps: list[StepResult],
    live_config: dict[str, Any],
) -> dict[str, Any]:
    failures = _device_receipt_failures(steps, live_config)
    if failures:
        gate = dict(gate)
        gate["passed"] = False
        gate["failures"] = list(dict.fromkeys([*gate.get("failures", []), *failures]))
    return gate


def _load_generated_candidates(
    generator: dict[str, Any],
    parent_root: Path,
    iteration_dir: Path,
    iteration: int,
    environment: dict[str, str],
    *,
    memory_path: Path | None = None,
    feedback_path: Path | None = None,
    parent_manifest_path: Path | None = None,
) -> list[dict[str, Any]]:
    command = _command_value(generator.get("command"))
    output_file = generator.get("output_file", "generated-candidates.json")
    output_path = _resolve_path(iteration_dir, output_file)
    child_environment = {
        **environment,
        "PYPTO_HL_PARENT_DIR": str(parent_root),
        "PYPTO_HL_CANDIDATE_OUTPUT": str(output_path),
        "PYPTO_HL_ITERATION": str(iteration),
        "PYPTO_HL_MEMORY_PATH": str(memory_path) if memory_path else "",
        "PYPTO_HL_FEEDBACK_PATH": str(feedback_path) if feedback_path else "",
        "PYPTO_HL_PARENT_MANIFEST": str(parent_manifest_path) if parent_manifest_path else "",
    }
    completed = subprocess.run(
        command,
        cwd=parent_root,
        env={**os.environ, **child_environment},
        capture_output=True,
        text=True,
        timeout=float(generator.get("timeout_seconds", 1800)),
        shell=isinstance(command, str),
        check=False,
    )
    (iteration_dir / "generator.stdout.log").write_text(completed.stdout, encoding="utf-8", errors="replace")
    (iteration_dir / "generator.stderr.log").write_text(completed.stderr, encoding="utf-8", errors="replace")
    if completed.returncode != 0:
        raise PyPTOHLFailure(f"候选生成器失败，退出码 {completed.returncode}")
    if output_path.is_file():
        value = json.loads(output_path.read_text(encoding="utf-8"))
    else:
        try:
            value = json.loads(completed.stdout)
        except json.JSONDecodeError as exc:
            raise PyPTOHLFailure("候选生成器没有输出 JSON，也没有生成 output_file") from exc
    candidates = value.get("candidates") if isinstance(value, dict) else value
    if not isinstance(candidates, list) or not all(isinstance(item, dict) for item in candidates):
        raise PyPTOHLFailure("候选生成结果必须是对象数组或包含 candidates 数组的对象")
    return candidates


def _candidate_name(candidate: dict[str, Any], index: int) -> str:
    name = candidate.get("name", f"candidate-{index + 1:02d}")
    if not isinstance(name, str) or not name or Path(name).name != name:
        raise PyPTOHLFailure(f"候选 name 必须是单个安全文件名: {name}")
    return name


def _validate_admission(value: Any, *, has_replay: bool, has_live_npu: bool, has_heldout: bool) -> dict[str, Any]:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise PyPTOHLFailure("admission 必须是对象")

    def names(key: str) -> list[str]:
        result = value.get(key, [])
        if not isinstance(result, list) or not all(isinstance(item, str) and item for item in result):
            raise PyPTOHLFailure(f"admission.{key} 必须是字符串数组")
        return result

    if value.get("require_independent_replay", False) and not has_replay:
        raise PyPTOHLFailure("admission.require_independent_replay 需要 replay_steps")
    if value.get("require_heldout", False) and not has_heldout:
        raise PyPTOHLFailure("admission.require_heldout 需要 heldout_tasks")

    return {
        "require_compile": bool(value.get("require_compile", False)),
        "compile_steps": names("compile_steps"),
        "require_correctness": bool(value.get("require_correctness", False)),
        "correctness_steps": names("correctness_steps"),
        "require_independent_replay": bool(value.get("require_independent_replay", has_replay)),
        "require_live_npu": bool(value.get("require_live_npu", has_live_npu)),
        "require_heldout": bool(value.get("require_heldout", has_heldout)),
        "require_changed_files": bool(value.get("require_changed_files", True)),
    }


def _admission_gate(
    candidate_steps: list[StepResult],
    base_gate: dict[str, Any],
    changed_files: list[str],
    admission: dict[str, Any],
    *,
    live_record: dict[str, Any] | None = None,
    replay_gate: dict[str, Any] | None = None,
    heldout_records: list[dict[str, Any]] | None = None,
    include_replay: bool = True,
) -> dict[str, Any]:
    names = {step.name for step in candidate_steps}
    compile_steps = admission["compile_steps"] or sorted(name for name in names if "compile" in name.lower())
    correctness_steps = admission["correctness_steps"] or sorted(
        name for name in names if "correct" in name.lower() or "golden" in name.lower()
    )

    def steps_pass(required: bool, required_names: list[str], label: str) -> tuple[bool, list[str]]:
        if not required:
            return True, []
        if not required_names:
            return False, [f"{label}:missing_step"]
        failures = [name for name in required_names if name not in names]
        failures.extend(step.name for step in candidate_steps if step.name in required_names and _step_status(step) != "passed")
        return not failures, failures

    compile_passed, compile_failures = steps_pass(admission["require_compile"], compile_steps, "compile")
    correctness_passed, correctness_failures = steps_pass(admission["require_correctness"], correctness_steps, "correctness")
    live_passed = True
    live_failures: list[str] = []
    if admission["require_live_npu"]:
        live_gate = live_record.get("gate") if isinstance(live_record, dict) else None
        live_passed = isinstance(live_gate, dict) and live_gate.get("passed") is True
        if not live_passed:
            live_failures = list(live_gate.get("failures", ["live_npu:missing_gate"])) if isinstance(live_gate, dict) else ["live_npu:missing_gate"]
    replay_passed = True
    replay_failures: list[str] = []
    if admission["require_independent_replay"] and include_replay:
        replay_passed = isinstance(replay_gate, dict) and replay_gate.get("passed") is True
        if not replay_passed:
            replay_failures = list(replay_gate.get("failures", ["independent_replay:missing_gate"])) if isinstance(replay_gate, dict) else ["independent_replay:missing_gate"]
    heldout_passed = True
    heldout_failures: list[str] = []
    if admission["require_heldout"]:
        heldout_records = heldout_records or []
        heldout_passed = bool(heldout_records) and all(item.get("gate", {}).get("passed") is True for item in heldout_records)
        if not heldout_passed:
            heldout_failures = [
                f"heldout:{item.get('name', 'unknown')}"
                for item in heldout_records
                if not item.get("gate", {}).get("passed")
            ] or ["heldout:missing_task"]
    changed_passed = bool(changed_files) if admission["require_changed_files"] else True
    failures = [
        *compile_failures,
        *correctness_failures,
        *live_failures,
        *replay_failures,
        *heldout_failures,
        *([] if changed_passed else ["source:unchanged"]),
        *([] if base_gate.get("passed") else [f"performance:{item}" for item in base_gate.get("failures", [])]),
    ]
    return {
        "passed": not failures,
        "failures": list(dict.fromkeys(failures)),
        "source_compile": compile_passed,
        "numeric_correctness": correctness_passed,
        "performance": bool(base_gate.get("passed")),
        "live_npu": live_passed,
        "independent_replay": replay_passed,
        "heldout": heldout_passed,
        "changed_files": changed_passed,
        "required": {
            "compile": admission["require_compile"],
            "correctness": admission["require_correctness"],
            "live_npu": admission["require_live_npu"],
            "independent_replay": admission["require_independent_replay"],
            "heldout": admission["require_heldout"],
        },
    }


def _load_heldout_specs(spec: dict[str, Any], spec_base: Path) -> list[dict[str, Any]]:
    raw_tasks = spec.get("heldout_tasks", [])
    if not isinstance(raw_tasks, list):
        raise PyPTOHLFailure("heldout_tasks 必须是数组")
    tasks: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_tasks):
        if isinstance(raw, str):
            path = _resolve_path(spec_base, raw, must_exist=True)
            task = _read_json(path)
            task["_path"] = str(path)
        elif isinstance(raw, dict):
            if isinstance(raw.get("task"), str):
                path = _resolve_path(spec_base, raw["task"], must_exist=True)
                task = _read_json(path)
                task.update({key: value for key, value in raw.items() if key != "task"})
                task["_path"] = str(path)
            else:
                task = dict(raw)
        else:
            raise PyPTOHLFailure(f"heldout_tasks[{index}] 必须是路径或对象")
        task.setdefault("name", f"heldout-{index + 1:02d}")
        if not isinstance(task.get("name"), str) or not task["name"] or Path(task["name"]).name != task["name"]:
            raise PyPTOHLFailure(f"heldout_tasks[{index}] name 无效")
        tasks.append(task)
    return tasks


def _run_heldout_suite(
    tasks: list[dict[str, Any]],
    candidate: dict[str, Any],
    output_dir: Path,
    spec_base: Path,
    default_measurement: dict[str, Any],
) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for task in tasks:
        name = task["name"]
        try:
            source_root = _resolve_path(spec_base, task.get("source_root", ""), must_exist=True)
            allowed_files = task.get("allowed_files") or []
            if not isinstance(allowed_files, list) or not allowed_files:
                raise PyPTOHLFailure("held-out allowed_files 不能为空")
            baseline_spec = task.get("baseline", {})
            candidate_steps_spec = task.get("candidate_steps", baseline_spec.get("steps", []))
            metric = task.get("metric")
            if not isinstance(metric, dict) or not metric.get("path"):
                raise PyPTOHLFailure("held-out metric.path 是必填项")
            task_dir = output_dir / name
            baseline_root = task_dir / "baseline"
            candidate_root = task_dir / "candidate"
            _copy_workspace(source_root, baseline_root)
            _copy_workspace(source_root, candidate_root)
            measurement = _validate_measurement(task.get("measurement", default_measurement))
            baseline_steps = _run_steps_stable(
                baseline_root, baseline_spec.get("steps", []), task_dir / "baseline-steps",
                {"PYPTO_HL_ROLE": "heldout-baseline", "PYPTO_HL_HELDOUT": name}, measurement, metric.get("path"),
            )
            baseline_gate = _evaluate_gate(baseline_steps, baseline_steps, metric, enforce_performance=False)
            if not baseline_gate["passed"]:
                records.append({"name": name, "gate": {"passed": False, "failures": ["baseline"]}, "baseline_gate": baseline_gate})
                continue
            action = candidate.get("action") or {}
            changed_files = _apply_action(candidate_root, action, spec_base, allowed_files)
            candidate_steps = _run_steps_stable(
                candidate_root, candidate_steps_spec, task_dir / "candidate-steps",
                {"PYPTO_HL_ROLE": "heldout-candidate", "PYPTO_HL_HELDOUT": name}, measurement, metric.get("path"),
            )
            gate = _evaluate_gate(baseline_steps, candidate_steps, metric)
            records.append({
                "name": name,
                "changed_files": changed_files,
                "baseline_gate": baseline_gate,
                "gate": gate,
                "steps": _serialize_steps(candidate_steps),
            })
        except (PyPTOHLFailure, OSError, ValueError) as exc:
            records.append({"name": name, "gate": {"passed": False, "failures": [f"error:{exc}"]}})
    return records


def _failure_cards(candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    cards = []
    for candidate in candidates:
        gate = candidate.get("gate") if isinstance(candidate.get("gate"), dict) else {}
        hard_gate = candidate.get("hard_gate") if isinstance(candidate.get("hard_gate"), dict) else {}
        if gate.get("passed") and hard_gate.get("passed", True):
            continue
        failures = list(dict.fromkeys([
            *gate.get("failures", []),
            *hard_gate.get("failures", []),
            *[
                f"heldout:{item.get('name', 'unknown')}:{failure}"
                for item in candidate.get("heldout", []) or []
                for failure in item.get("gate", {}).get("failures", [])
            ],
        ]))
        cards.append({
            "id": f"failure:{candidate.get('name', 'unknown')}",
            "kind": "failure_card",
            "status": "blocked",
            "candidate": candidate.get("name"),
            "strategy_id": candidate.get("strategy_id"),
            "hypothesis": candidate.get("hypothesis"),
            "failure_modes": failures,
            "gate": gate,
            "hard_gate": hard_gate,
            "action": candidate.get("action"),
            "lesson": "该候选在当前任务至少一个硬门禁失败，后续只可作为带条件的负面经验，不能直接晋级。",
        })
    return cards


def run_search(spec: dict[str, Any], output: Path, *, spec_base: Path | None = None) -> dict[str, Any]:
    """Run one or more isolated PyPTO tuning iterations."""

    spec_base = (spec_base or Path.cwd()).resolve()
    source_root = _resolve_path(spec_base, spec.get("source_root", ""), must_exist=True)
    if not source_root.is_dir():
        raise PyPTOHLFailure("source_root 必须是目录")
    output = output.resolve()
    if output == source_root or source_root in output.parents:
        raise PyPTOHLFailure("output 不能位于 source_root 内")
    expected_revision = spec.get("source_revision")
    if expected_revision:
        actual_revision = _git_revision(source_root)
        if actual_revision != expected_revision:
            raise PyPTOHLFailure(f"source_revision 不匹配，期望 {expected_revision}，实际 {actual_revision}")
    output.mkdir(parents=True, exist_ok=True)
    memory_path = None
    if spec.get("memory"):
        memory_path = _resolve_path(spec_base, spec["memory"], must_exist=True)
        if not memory_path.is_file():
            raise PyPTOHLFailure("memory 必须指向 JSON 文件")
    allowed_files = spec.get("allowed_files") or []
    if not isinstance(allowed_files, list) or not all(isinstance(item, str) for item in allowed_files):
        raise PyPTOHLFailure("allowed_files 必须是字符串数组")
    if not allowed_files:
        raise PyPTOHLFailure("allowed_files 不能为空，自动调优必须固定修改范围")
    _sha256_files(source_root, allowed_files)
    baseline_steps_spec = spec.get("baseline", {}).get("steps", [])
    if not isinstance(baseline_steps_spec, list) or not baseline_steps_spec:
        raise PyPTOHLFailure("baseline.steps 不能为空")
    metric = spec.get("metric")
    if not isinstance(metric, dict) or not metric.get("path"):
        raise PyPTOHLFailure("metric.path 是必填项")
    measurement = _validate_measurement(spec.get("measurement"))
    live_npu = _validate_live_npu_config(spec.get("live_npu"))
    heldout_tasks = _load_heldout_specs(spec, spec_base)
    admission = _validate_admission(
        spec.get("admission"),
        has_replay=bool(spec.get("replay_steps")),
        has_live_npu=bool(live_npu and live_npu.get("required")),
        has_heldout=bool(heldout_tasks),
    )
    iterations = int(spec.get("iterations", 1))
    if iterations < 1:
        raise PyPTOHLFailure("iterations 必须大于 0")
    base_environment = {str(key): str(value) for key, value in (spec.get("environment") or {}).items()}
    initial_hashes = _sha256_files(source_root, allowed_files)
    parent_root = source_root
    initial_parent_id = _snapshot_id(source_root, allowed_files)
    rounds: list[dict[str, Any]] = []
    selected_overall: str | None = None
    selected_source: Path | None = None
    previous_feedback_path: Path | None = None
    for iteration in range(1, iterations + 1):
        iteration_dir = output / f"iteration-{iteration:02d}"
        iteration_dir.mkdir(parents=True, exist_ok=True)
        parent_id = _snapshot_id(parent_root, allowed_files)
        parent_manifest = {
            "schema_version": SCHEMA_VERSION,
            "kind": "pypto-hl-parent-snapshot",
            "iteration": iteration - 1,
            "parent_id": parent_id,
            "source_root": str(parent_root),
            "source_revision": _git_revision(parent_root),
            "allowed_files": allowed_files,
            "source_hashes": _sha256_files(parent_root, allowed_files),
        }
        parent_manifest_path = iteration_dir / "parent.json"
        _write_json(parent_manifest_path, parent_manifest)
        baseline_root = iteration_dir / "baseline"
        _copy_workspace(parent_root, baseline_root)
        baseline_steps = _run_steps_stable(
            baseline_root,
            baseline_steps_spec,
            iteration_dir / "baseline-steps",
            {**base_environment, "PYPTO_HL_ROLE": "baseline", "PYPTO_HL_ITERATION": str(iteration)},
            measurement,
            metric.get("path"),
        )
        baseline_gate = _evaluate_gate(baseline_steps, baseline_steps, metric, enforce_performance=False)
        if not baseline_gate["passed"]:
            raise PyPTOHLFailure(f"baseline 第 {iteration} 轮未通过: {baseline_gate['failures']}")
        if iteration == 1 and spec.get("candidates"):
            candidates = spec["candidates"]
        elif spec.get("generator"):
            candidates = _load_generated_candidates(
                spec["generator"],
                parent_root,
                iteration_dir,
                iteration,
                base_environment,
                memory_path=memory_path,
                feedback_path=previous_feedback_path,
                parent_manifest_path=parent_manifest_path,
            )
        else:
            raise PyPTOHLFailure("第 {0} 轮没有 candidates，也没有 generator".format(iteration))
        if not isinstance(candidates, list) or not all(isinstance(item, dict) for item in candidates):
            raise PyPTOHLFailure("candidates 必须是对象数组")
        candidate_records: list[dict[str, Any]] = []
        accepted: list[tuple[float, str, Path, dict[str, Any]]] = []
        replay_steps_spec = spec.get("replay_steps")
        live_baseline_steps: list[StepResult] | None = None
        live_baseline_gate: dict[str, Any] | None = None
        live_baseline_root: Path | None = None
        live_failure = False
        names_seen: set[str] = set()
        for index, candidate in enumerate(candidates):
            name = _candidate_name(candidate, index)
            if name in names_seen:
                raise PyPTOHLFailure(f"候选名称重复: {name}")
            names_seen.add(name)
            candidate_root = iteration_dir / "candidates" / name
            _copy_workspace(parent_root, candidate_root)
            action = candidate.get("action") or {}
            if not isinstance(action, dict):
                raise PyPTOHLFailure(f"候选 {name} 的 action 必须是对象")
            changed_files = _apply_action(candidate_root, action, spec_base, allowed_files)
            candidate_steps = _run_steps_stable(
                candidate_root,
                spec.get("candidate_steps", baseline_steps_spec),
                iteration_dir / "candidate-steps" / name,
                {**base_environment, "PYPTO_HL_ROLE": "candidate", "PYPTO_HL_CANDIDATE": name, "PYPTO_HL_ITERATION": str(iteration)},
                measurement,
                metric.get("path"),
            )
            gate = _evaluate_gate(baseline_steps, candidate_steps, metric)
            diff = _diff_files(baseline_root, candidate_root, changed_files or allowed_files)
            patch_path = iteration_dir / "candidates" / f"{name}.patch"
            patch_path.write_text(diff, encoding="utf-8")
            record = {
                "name": name,
                "action": action,
                "changed_files": changed_files,
                "steps": _serialize_steps(candidate_steps),
                "gate": gate,
                "patch": str(patch_path),
                "source_hashes_before": initial_hashes if iteration == 1 else _sha256_files(parent_root, allowed_files),
                "source_hashes_after": _sha256_files(candidate_root, allowed_files),
            }
            heldout_records = _run_heldout_suite(
                heldout_tasks,
                candidate,
                iteration_dir / "heldout" / name,
                spec_base,
                measurement,
            ) if gate["passed"] and heldout_tasks else []
            record["heldout"] = heldout_records
            if gate["passed"] and live_npu:
                live_root = iteration_dir / "live-npu"
                if live_baseline_steps is None:
                    live_baseline_root = live_root / "baseline-source"
                    _copy_workspace(baseline_root, live_baseline_root)
                    live_baseline_steps = _run_steps_stable(
                        live_baseline_root,
                        live_npu["baseline_steps"],
                        live_root / "baseline-steps",
                        _live_environment(
                            base_environment,
                            live_npu,
                            role="baseline",
                            candidate=name,
                            workspace=live_baseline_root,
                            run_dir=live_root,
                            iteration=iteration,
                        ),
                        live_npu["measurement"],
                        live_npu["metric"].get("path"),
                    )
                    live_baseline_gate = _evaluate_gate(
                        live_baseline_steps,
                        live_baseline_steps,
                        live_npu["metric"],
                        enforce_performance=False,
                    )
                    live_baseline_gate = _apply_device_receipt_gate(
                        live_baseline_gate,
                        live_baseline_steps,
                        live_npu,
                    )
                live_record: dict[str, Any] = {
                    "hardware": live_npu["hardware"],
                    "required": live_npu["required"],
                    "baseline_gate": live_baseline_gate,
                }
                if live_baseline_gate and live_baseline_gate["passed"]:
                    live_candidate_root = live_root / "candidate-source" / name
                    _copy_workspace(candidate_root, live_candidate_root)
                    live_candidate_steps = _run_steps_stable(
                        live_candidate_root,
                        live_npu["candidate_steps"],
                        live_root / "candidate-steps" / name,
                        _live_environment(
                            base_environment,
                            live_npu,
                            role="candidate",
                            candidate=name,
                            workspace=live_candidate_root,
                            run_dir=live_root,
                            iteration=iteration,
                        ),
                        live_npu["measurement"],
                        live_npu["metric"].get("path"),
                    )
                    live_gate = _evaluate_gate(
                        live_baseline_steps,
                        live_candidate_steps,
                        live_npu["metric"],
                    )
                    live_gate = _apply_device_receipt_gate(
                        live_gate,
                        live_candidate_steps,
                        live_npu,
                    )
                    live_record.update({
                        "candidate_steps": _serialize_steps(live_candidate_steps),
                        "gate": live_gate,
                    })
                else:
                    live_gate = {"passed": False, "failures": ["baseline"]}
                    live_record["gate"] = live_gate
                record["live_npu"] = live_record
                if not live_gate["passed"] and live_npu["required"]:
                    live_failure = True
            record["hard_gate"] = _admission_gate(
                candidate_steps,
                gate,
                changed_files,
                admission,
                live_record=record.get("live_npu"),
                heldout_records=heldout_records,
                include_replay=False,
            )
            candidate_records.append(record)
            if record["hard_gate"]["passed"]:
                ranking_gate = record["live_npu"]["gate"] if live_npu and live_npu["required"] else gate
                ranking_metric = live_npu["metric"] if live_npu and live_npu["required"] else metric
                value = ranking_gate["candidate_value"]
                score = -value if ranking_metric.get("direction", "lower") == "lower" else value
                accepted.append((score, name, candidate_root, record))
        selected = None
        selected_record = None
        replay_records: list[dict[str, Any]] = []
        next_parent_root: Path | None = None
        if accepted:
            for _, candidate_name, candidate_root, candidate_record in sorted(
                accepted,
                key=lambda item: (-item[0], item[1]),
            ):
                if replay_steps_spec:
                    replay_root = iteration_dir / "replay" / candidate_name
                    _copy_workspace(candidate_root, replay_root)
                    replay_steps = _run_steps_stable(
                        replay_root,
                        replay_steps_spec,
                        iteration_dir / "replay-steps" / candidate_name,
                        {**base_environment, "PYPTO_HL_ROLE": "independent_replay", "PYPTO_HL_CANDIDATE": candidate_name, "PYPTO_HL_ITERATION": str(iteration)},
                        measurement,
                        metric.get("path"),
                    )
                    replay_gate = _evaluate_gate(baseline_steps, replay_steps, metric)
                    replay_record = {
                        "candidate": candidate_name,
                        "steps": _serialize_steps(replay_steps),
                        "gate": replay_gate,
                    }
                    replay_records.append(replay_record)
                    candidate_record["independent_replay"] = replay_record
                    candidate_record["hard_gate"] = _admission_gate(
                        candidate_record.get("steps", []) and [
                            StepResult(
                                name=item["name"],
                                command=item["command"],
                                exit_code=item["exit_code"],
                                duration_ms=item["duration_ms"],
                                result=item.get("result"),
                                stdout_path=item["stdout_path"],
                                stderr_path=item["stderr_path"],
                            ) for item in candidate_record["steps"]
                        ] or [],
                        candidate_record["gate"],
                        candidate_record.get("changed_files", []),
                        admission,
                        live_record=candidate_record.get("live_npu"),
                        replay_gate=replay_gate,
                        heldout_records=candidate_record.get("heldout", []),
                    )
                    if not replay_gate["passed"]:
                        continue
                    if not candidate_record["hard_gate"]["passed"]:
                        continue
                selected = candidate_name
                selected_record = candidate_record
                selected_copy = iteration_dir / "selected"
                shutil.copytree(candidate_root, selected_copy, ignore=shutil.ignore_patterns(".git", ".tmp", ".runtime", "__pycache__", "*.pyc"))
                next_parent_root = selected_copy
                selected_source = selected_copy
                selected_overall = selected
                break
        feedback = {
            "schema_version": SCHEMA_VERSION,
            "kind": "pypto-hl-round-feedback",
            "iteration": iteration,
            "parent_id": parent_id,
            "baseline": baseline_gate,
            "candidates": candidate_records,
            "replays": replay_records,
            "selected": selected,
            "failure_cards": _failure_cards(candidate_records),
        }
        feedback_path = iteration_dir / "feedback.json"
        _write_json(feedback_path, feedback)
        rounds.append({
            "iteration": iteration,
            "parent_id": parent_id,
            "parent_root": str(parent_root),
            "parent_manifest": str(parent_manifest_path),
            "baseline_root": str(baseline_root),
            "baseline_steps": _serialize_steps(baseline_steps),
            "baseline_gate": baseline_gate,
            "candidates": candidate_records,
            "selected": selected,
            "selected_patch": selected_record["patch"] if selected else None,
            "independent_replay": replay_records,
            "failure_cards": feedback["failure_cards"],
            "feedback": str(feedback_path),
            "selected_source": str(next_parent_root) if next_parent_root else None,
            "status": "selected" if selected else (
                "replay_failed" if replay_steps_spec and accepted else
                "live_npu_failed" if live_npu and live_failure else
                "no_confirmed_gain"
            ),
            "live_npu": {
                "enabled": True,
                "hardware": live_npu["hardware"],
                "baseline_gate": live_baseline_gate,
                "baseline_steps": _serialize_steps(live_baseline_steps) if live_baseline_steps is not None else [],
            } if live_npu else None,
        })
        previous_feedback_path = feedback_path
        if next_parent_root is None:
            break
        parent_root = next_parent_root
    summary = {
        "schema_version": SCHEMA_VERSION,
        "kind": "pypto-heuristic-learning-run",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "strategy": spec.get("strategy", {}),
        "source_root": str(source_root),
        "initial_parent_id": initial_parent_id,
        "allowed_files": allowed_files,
        "metric": metric,
        "measurement": measurement,
        "admission": admission,
        "heldout_tasks": [task.get("name") for task in heldout_tasks],
        "memory": str(memory_path) if memory_path else None,
        "iterations_requested": iterations,
        "iterations_completed": len(rounds),
        "selected": selected_overall,
        "promotion_mode": spec.get("promotion_mode", "artifact_only"),
        "live_npu": {
            "enabled": True,
            "hardware": live_npu["hardware"],
            "required": live_npu["required"],
            "metric": live_npu["metric"],
        } if live_npu else None,
        "rounds": rounds,
        "selected_source": str(selected_source) if selected_source else None,
        "note": "候选在隔离 workspace 中执行。artifact_only 只产出选择结果和 patch，不修改 source_root。",
    }
    selected_action = None
    selected_evidence = []
    failure_cards = []
    for round_record in rounds:
        failure_cards.extend(round_record.get("failure_cards", []))
        if round_record.get("selected"):
            selected_evidence.append({
                "iteration": round_record["iteration"],
                "candidate": round_record["selected"],
                "patch": round_record.get("selected_patch"),
            })
            for candidate_record in round_record.get("candidates", []):
                if candidate_record.get("name") == round_record["selected"]:
                    selected_action = candidate_record.get("action")
                    break
    strategy = spec.get("strategy") if isinstance(spec.get("strategy"), dict) else {}
    strategy_payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": "pypto-heuristic-strategy",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "strategy_id": strategy.get("id", "unnamed-strategy"),
        "intent": strategy.get("intent"),
        "preconditions": strategy.get("preconditions", {}),
        "portable_transform": strategy.get("portable_transform", strategy.get("intent")),
        "action_template": selected_action,
        "validation_contract": {
            "baseline_steps": baseline_steps_spec,
            "candidate_steps": spec.get("candidate_steps", baseline_steps_spec),
            "replay_steps": spec.get("replay_steps", []),
            "live_npu": live_npu,
            "metric": metric,
            "measurement": measurement,
            "admission": admission,
            "heldout_tasks": [task.get("name") for task in heldout_tasks],
        },
        "adapter": strategy.get("adapter", {}),
        "evidence": selected_evidence,
        "failure_cards": failure_cards,
        "source_specific": {
            "source_root": str(source_root),
            "source_revision": expected_revision,
            "allowed_files": allowed_files,
        },
    }
    summary["failure_cards"] = failure_cards
    _write_json(output / "strategy.json", strategy_payload)
    summary["strategy_artifact"] = str(output / "strategy.json")
    _write_json(output / "trajectory.json", summary)
    return summary


def load_and_run(spec_path: Path, output: Path) -> dict[str, Any]:
    spec_path = spec_path.resolve()
    return run_search(_read_json(spec_path), output, spec_base=spec_path.parent)
