"""Distill Goal Plus experiment records into reusable heuristic rules.

This module keeps the experiment engine and the learned memory separate.  It
only consumes completed project/evidence JSON files.  It never changes a task
contract, promotes a candidate, or treats a single measurement as a verified
general rule.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import unquote, urlparse


SCHEMA_VERSION = 1


def _read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _number(value):
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _uri_path(value):
    if not isinstance(value, str) or not value.startswith("file://"):
        return None
    parsed = urlparse(value)
    path = unquote(parsed.path)
    if path.startswith("/") and len(path) > 2 and path[2] == ":":
        path = path[1:]
    return Path(path)


def _project_dir(path: Path) -> Path:
    path = path.resolve()
    if path.is_file():
        return path.parent
    return path


def _project_metadata(directory: Path):
    path = directory / "project.json"
    return _read_json(path) if path.is_file() else {}


def discover_benchmarks(project: Path) -> list[Path]:
    """Find benchmark JSON files and return them in filesystem order.

    Evidence files often point to a benchmark outside the project directory,
    so both local discovery and recorded file URIs are used.
    """

    directory = _project_dir(project)
    paths = {path.resolve() for path in directory.rglob("benchmark.json")}
    evidence_dir = directory / "evidence"
    if evidence_dir.is_dir():
        for evidence in evidence_dir.glob("*.json"):
            try:
                data = _read_json(evidence)
            except (OSError, json.JSONDecodeError):
                continue
            for artifact in data.get("artifacts", []):
                path = _uri_path(artifact.get("path")) if isinstance(artifact, dict) else None
                if path and path.name == "benchmark.json" and path.is_file():
                    paths.add(path.resolve())
    return sorted(paths, key=lambda path: (path.stat().st_mtime_ns, str(path)))


def _baseline_p50(rows):
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        value = _number(row.get("p50_us"))
        if value is not None and value > 0:
            return value
    return None


def _safe_config(config):
    """Keep task identity fields and omit large or unstable values."""

    if not isinstance(config, dict):
        return {}
    allowed = (
        "model", "batch_size", "input_tokens", "output_tokens", "phase",
        "device_count_per_replay", "warmup", "rounds", "workers",
        "reasoning_effort", "evidence_mode", "topology", "hardware",
        "scope", "target", "operator", "task",
    )
    return {key: config[key] for key in allowed if key in config}


def _extract_benchmark(path: Path, metadata: dict):
    benchmark = _read_json(path)
    configuration = _safe_config(benchmark.get("configuration", {}))
    project_id = benchmark.get("project") or metadata.get("project_id") or path.parent.name
    rules = []
    negatives = []
    failure_cards = []

    selected_map = benchmark.get("selected", {})
    if not isinstance(selected_map, dict):
        selected_map = {}

    for scope_name, scope in (benchmark.get("scopes", {}) or {}).items():
        if not isinstance(scope, dict):
            continue
        selected = scope.get("final_selected") or selected_map.get(scope_name)
        observations = []
        candidates = set()
        compile_rejected = set()
        no_gain_rounds = []
        selected_replay_rounds = []

        for continuation in scope.get("continuation", []) or []:
            if not isinstance(continuation, dict):
                continue
            round_number = continuation.get("round")
            result = continuation.get("result", continuation)
            if not isinstance(result, dict):
                continue
            status = result.get("status")
            for failure in result.get("failure_cards", []) or []:
                if isinstance(failure, dict) and failure.get("id"):
                    failure_cards.append(failure)
            if status == "no_confirmed_gain":
                no_gain_rounds.append(round_number)
            rejected = result.get("compile_rejected", []) or []
            compile_rejected.update(item for item in rejected if isinstance(item, str))
            candidates.update(item for item in result.get("compiled", []) or [] if isinstance(item, str))
            reference = result.get("reference")
            if selected and reference == selected:
                selected_replay_rounds.append(round_number)

            for confirmation in result.get("confirmations", []) or []:
                if not isinstance(confirmation, dict):
                    continue
                candidate = confirmation.get("variant")
                baseline = _number(confirmation.get("baseline_us"))
                candidate_us = _number(confirmation.get("candidate_us"))
                gain = _number(confirmation.get("gain_pct"))
                if gain is None and baseline and candidate_us is not None:
                    gain = 100.0 * (baseline - candidate_us) / baseline
                if not isinstance(candidate, str):
                    continue
                candidates.add(candidate)
                observations.append({
                    "round": round_number,
                    "candidate": candidate,
                    "baseline_us": baseline,
                    "candidate_us": candidate_us,
                    "gain_pct": round(gain, 4) if gain is not None else None,
                    "passed": confirmation.get("passed") is True,
                    "round_status": status,
                    "accepted_in_round": result.get("selected") == candidate,
                })

            baseline_rows = result.get("baseline_screen", [])
            baseline = _baseline_p50(baseline_rows)
            for candidate, row in (result.get("screen", {}) or {}).items():
                if candidate in {"base", reference} or not isinstance(row, dict):
                    continue
                candidate_us = _number(row.get("p50_us"))
                if baseline is None or candidate_us is None or candidate_us <= 0:
                    continue
                candidates.add(candidate)
                gain = 100.0 * (baseline - candidate_us) / baseline
                observations.append({
                    "round": round_number,
                    "candidate": candidate,
                    "baseline_us": baseline,
                    "candidate_us": candidate_us,
                    "gain_pct": round(gain, 4),
                    "passed": False,
                    "round_status": status,
                    "accepted_in_round": result.get("selected") == candidate,
                    "source": "screen",
                })

        if no_gain_rounds or compile_rejected:
            negatives.append({
                "scope": scope_name,
                "no_confirmed_gain_rounds": no_gain_rounds,
                "compile_rejected": sorted(compile_rejected),
                "selected_replay_rounds": selected_replay_rounds,
            })

        if not selected:
            continue
        selected_observations = [item for item in observations if item["candidate"] == selected]
        accepted_rounds = {
            item["round"] for item in selected_observations if item["accepted_in_round"]
        }
        gains = [item["gain_pct"] for item in selected_observations if item["gain_pct"] is not None]
        max_gain = max(gains) if gains else None
        replay_after_selection = [
            item for item in observations
            if item["round"] in selected_replay_rounds and item["candidate"] == selected
        ]
        if not selected_observations:
            status = "unmeasured_rule"
        else:
            status = "verified_rule" if len(accepted_rounds) >= 2 and not replay_after_selection else "candidate_rule"
        rules.append({
            "id": f"{project_id}:{scope_name}:{selected}",
            "status": status,
            "scope": scope_name,
            "candidate": selected,
            "preconditions": configuration,
            "hypothesis": f"在 {scope_name} 范围内优先评估 {selected}",
            "observations": selected_observations,
            "summary": {
                "accepted_rounds": len(accepted_rounds),
                "measured_rounds": len(selected_observations),
                "best_gain_pct": max_gain,
                "replay_after_selection": len(replay_after_selection),
                "compile_rejected_count": len(compile_rejected),
            },
            "limits": {
                "no_confirmed_gain_rounds": no_gain_rounds,
                "selected_replay_rounds": selected_replay_rounds,
                "compile_rejected": sorted(compile_rejected),
            },
            "evidence": {
                "benchmark": str(path),
                "project_id": metadata.get("project_id", project_id),
                "final_commit": metadata.get("final_commit") or benchmark.get("final_commit"),
            },
        })

    return {
        "project_id": metadata.get("project_id", project_id),
        "title": metadata.get("title", project_id),
        "benchmark": str(path),
        "rules": rules,
        "negatives": negatives,
        "failure_cards": failure_cards,
        "scope_count": len(benchmark.get("scopes", {}) or {}),
    }


def distill(projects: list[Path]) -> dict:
    """Build a versioned heuristic memory from completed Goal Plus projects."""

    project_records = []
    all_rules = []
    all_negatives = []
    all_failure_cards = []
    benchmark_count = 0
    for project in projects:
        source_path = project.resolve()
        direct_benchmark = source_path if source_path.is_file() and source_path.name == "benchmark.json" else None
        directory = _project_dir(source_path)
        metadata = _project_metadata(directory)
        benchmarks = [direct_benchmark] if direct_benchmark else discover_benchmarks(directory)
        if not benchmarks and source_path.is_file() and source_path.suffix == ".json":
            benchmarks = [source_path]
        if not benchmarks:
            continue
        selected = benchmarks[-1]
        record = _extract_benchmark(selected, metadata)
        project_records.append(record)
        all_rules.extend(record["rules"])
        all_negatives.extend(record["negatives"])
        all_failure_cards.extend(record.get("failure_cards", []))
        benchmark_count += 1

    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "goal-plus-heuristic-memory",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_count": len(project_records),
        "benchmark_count": benchmark_count,
        "rules": all_rules,
        "negative_evidence": all_negatives,
        "failure_cards": all_failure_cards,
        "sources": project_records,
        "training_note": "候选规则来自已完成实验，仍需在新的 shape 或任务上独立验证后才能提升为 verified_rule。",
    }


def _value_matches(expected, actual):
    if isinstance(expected, dict) and isinstance(actual, dict):
        return all(key in actual and _value_matches(value, actual[key]) for key, value in expected.items())
    return expected == actual


def retrieve(memory: dict, query: dict, limit: int = 5) -> list[dict]:
    """Return rules whose preconditions match the supplied task identity."""

    matches = []
    discriminators = {"target", "scope", "operator", "task"}
    for rule in memory.get("rules", []):
        if rule.get("status") not in {"candidate_rule", "verified_rule"}:
            continue
        preconditions = rule.get("preconditions", {})
        if any(
            key in query and (key not in preconditions or not _value_matches(query[key], preconditions[key]))
            for key in discriminators
        ):
            continue
        matched = [key for key, value in query.items() if key in preconditions and _value_matches(value, preconditions[key])]
        if not matched:
            continue
        matches.append({
            "score": len(matched),
            "matched_fields": matched,
            "rule": rule,
        })
    matches.sort(key=lambda item: (-item["score"], item["rule"].get("status") != "verified_rule", item["rule"].get("id", "")))
    return matches[:limit]


def load_action_contracts(path: Path) -> dict[str, dict]:
    """Load executable action contracts indexed by rule id.

    Contracts describe a proposed edit and its verification gates.  They do
    not apply a patch or bypass a failed gate.
    """

    payload = _read_json(path)
    records = payload.get("contracts", []) if isinstance(payload, dict) else []
    return {
        record["rule_id"]: record
        for record in records
        if isinstance(record, dict) and isinstance(record.get("rule_id"), str)
    }


def plan_actions(memory: dict, contracts: dict[str, dict], query: dict, limit: int = 5) -> list[dict]:
    """Match rules to action contracts without applying code changes."""

    plans = []
    for match in retrieve(memory, query, limit=limit):
        rule = match["rule"]
        rule_id = rule.get("id")
        contract = contracts.get(rule_id)
        if contract is None:
            status = "missing_action_contract"
        elif contract.get("status") in {"blocked", "disabled"}:
            status = "blocked"
        else:
            status = "ready_for_review"
        plans.append({
            "status": status,
            "score": match["score"],
            "matched_fields": match["matched_fields"],
            "rule_id": rule_id,
            "candidate": rule.get("candidate"),
            "rule_status": rule.get("status"),
            "action_contract": contract,
        })
    return plans


def write_memory(memory: dict, output: Path):
    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = output.with_name(output.name + ".tmp")
    temporary.write_text(json.dumps(memory, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(output)
    return output
