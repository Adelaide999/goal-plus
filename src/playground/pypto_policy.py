"""A deterministic, non-neural policy for PyPTO operator search.

The policy ranks task-declared transformations using strategy cards distilled
from earlier experiments. A mutation may be a structured recipe. The recipe
generator then materializes source code for the current parent before the
normal compile/correctness/benchmark gates run.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any


SCHEMA_VERSION = 1


class PyPTOPolicyFailure(RuntimeError):
    """Raised when a policy artifact or task mutation is invalid."""


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise PyPTOPolicyFailure(f"无法读取 JSON: {path}: {exc}") from exc


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _flatten(value: Any, prefix: str = "") -> dict[str, Any]:
    if not isinstance(value, dict):
        return {prefix: value} if prefix else {}
    result: dict[str, Any] = {}
    for key, child in value.items():
        name = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(child, dict):
            result.update(_flatten(child, name))
        else:
            result[name] = child
    return result


def _task_features(task: dict[str, Any]) -> dict[str, Any]:
    values = {}
    for key, value in task.items():
        if key in {"baseline", "candidate_steps", "replay_steps", "mutations", "recipe_space", "generator", "environment"}:
            continue
        if isinstance(value, dict):
            values.update(_flatten(value, key))
        elif isinstance(value, (str, int, float, bool)):
            values[key] = value
    return values


def _same_value(expected: Any, actual: Any) -> bool:
    if isinstance(expected, dict) and isinstance(actual, dict):
        return all(key in actual and _same_value(value, actual[key]) for key, value in expected.items())
    return expected == actual


def _match_card(card: dict[str, Any], task_features: dict[str, Any]) -> tuple[float, list[str], list[str]]:
    source_specific = card.get("source_specific")
    if not isinstance(source_specific, dict):
        return 0.0, [], []
    match_fields = source_specific.get("match") if isinstance(source_specific.get("match"), dict) else source_specific
    matched = []
    mismatched = []
    weights = {"model": 1.0, "hardware": 1.0, "phase": 3.0, "target": 4.0, "scope": 4.0,
               "dtype": 2.0, "shape": 2.0, "topology": 2.0}
    score = 0.0
    for key, expected in match_fields.items():
        actual = task_features.get(key)
        if actual is None:
            continue
        short_key = key.split(".")[-1]
        if _same_value(expected, actual):
            matched.append(key)
            score += weights.get(short_key, 1.0)
        else:
            mismatched.append(key)
            score -= weights.get(short_key, 1.0)
    return score, matched, mismatched


def _card_prior(card: dict[str, Any]) -> dict[str, float]:
    observations = card.get("observations") if isinstance(card.get("observations"), list) else []
    success = sum(1 for item in observations if isinstance(item, dict) and item.get("passed") is True)
    failure = sum(1 for item in observations if isinstance(item, dict) and item.get("passed") is False)
    if card.get("status") == "blocked":
        failure += 2
    total = success + failure
    mean = (success + 1.0) / (total + 2.0)
    return {"success": float(success), "failure": float(failure), "prior": round(mean, 6)}


def train_policy(library: dict[str, Any]) -> dict[str, Any]:
    cards = library.get("cards") if isinstance(library.get("cards"), list) else []
    strategies = []
    for card in cards:
        if not isinstance(card, dict) or not card.get("id"):
            continue
        prior = _card_prior(card)
        strategies.append({
            "id": card["id"],
            "kind": card.get("kind"),
            "status": card.get("status"),
            "scope": card.get("scope"),
            "source_specific": card.get("source_specific", {}),
            "portable_lesson": card.get("portable_lesson", ""),
            "recipe": card.get("recipe", {}),
            "portable_transform": card.get("portable_transform", ""),
            "prior": prior,
            "transferable_constraints": card.get("transferable_constraints", {}),
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "pypto-non-nn-policy",
        "policy_type": "weighted_strategy_table",
        "source_kind": library.get("kind"),
        "feature_weights": {
            "phase": 3.0,
            "target": 4.0,
            "scope": 4.0,
            "shape": 2.0,
            "dtype": 2.0,
            "hardware": 1.0,
            "topology": 2.0,
        },
        "strategies": strategies,
        "selection": {
            "requires_task_declared_transformation": True,
            "recipe_space_may_declare_transformations": True,
            "requires_correctness_gate": True,
            "requires_performance_gate": True,
            "unknown_fields_are_not_guessed": True,
        },
    }


def _feedback_adjustments(feedback: dict[str, Any] | None) -> dict[str, float]:
    adjustments: dict[str, float] = {}
    if not isinstance(feedback, dict):
        return adjustments
    for candidate in feedback.get("candidates", []) or []:
        if not isinstance(candidate, dict):
            continue
        strategy_id = candidate.get("strategy_id") or candidate.get("name")
        if not isinstance(strategy_id, str):
            continue
        gate = candidate.get("gate") if isinstance(candidate.get("gate"), dict) else {}
        adjustments[strategy_id] = adjustments.get(strategy_id, 0.0) + (2.0 if gate.get("passed") else -1.0)
    return adjustments


def _recipe_space_mutations(policy: dict[str, Any], task: dict[str, Any]) -> list[dict[str, Any]]:
    """Expand a task's explicit recipe space using learned recipe adapters.

    The task still declares the concrete recipe parameters and target file. The
    policy only maps that declared recipe_id to a learned strategy card. This
    keeps the non-neural policy from inventing PyPTO APIs or source locations.
    """
    recipe_space = task.get("recipe_space")
    if not isinstance(recipe_space, list):
        return []
    strategies = [item for item in policy.get("strategies", []) if isinstance(item, dict)]
    by_id = {item.get("id"): item for item in strategies}

    def card_recipe_id(card: dict[str, Any]) -> Any:
        recipe = card.get("recipe")
        return recipe.get("recipe_id") if isinstance(recipe, dict) else None

    expanded: list[dict[str, Any]] = []
    for index, entry in enumerate(recipe_space):
        if not isinstance(entry, dict):
            raise PyPTOPolicyFailure(f"recipe_space[{index}] 必须是对象")
        recipe_id = entry.get("recipe_id")
        file_name = entry.get("file")
        parameters = entry.get("parameters", {})
        if not isinstance(recipe_id, str) or not recipe_id:
            raise PyPTOPolicyFailure(f"recipe_space[{index}] 缺少 recipe_id")
        file_path = Path(file_name) if isinstance(file_name, str) else None
        if (not isinstance(file_name, str) or not file_name or file_path.is_absolute()
                or ".." in file_path.parts):
            raise PyPTOPolicyFailure(f"recipe_space[{index}] file 必须是允许的相对文件名")
        if not isinstance(parameters, dict):
            raise PyPTOPolicyFailure(f"recipe_space[{index}] parameters 必须是对象")
        requested = entry.get("strategy_id")
        matches = []
        if isinstance(requested, str):
            card = by_id.get(requested)
            if card and card_recipe_id(card) == recipe_id:
                matches = [card]
        else:
            matches = [
                card for card in strategies
                if card_recipe_id(card) == recipe_id
            ]
        variants = entry.get("variants")
        if variants is None and isinstance(parameters.get("group_sizes"), list):
            variants = {"parameter": "group_size", "values": parameters["group_sizes"]}
        if variants is not None:
            if not isinstance(variants, dict) or not isinstance(variants.get("values"), list) or not variants["values"]:
                raise PyPTOPolicyFailure(f"recipe_space[{index}] variants 必须包含非空 values 数组")
            variant_parameter = variants.get("parameter", "group_size")
            if not isinstance(variant_parameter, str) or not variant_parameter:
                raise PyPTOPolicyFailure(f"recipe_space[{index}] variants.parameter 无效")
            variant_values = variants["values"]
        else:
            variant_parameter = None
            variant_values = [None]
        for card in matches:
            for variant in variant_values:
                variant_parameters = dict(parameters)
                variant_parameters.pop("group_sizes", None)
                suffix = ""
                if variant is not None:
                    if isinstance(variant, bool) or not isinstance(variant, (int, float)) or int(variant) != variant or int(variant) <= 0:
                        raise PyPTOPolicyFailure(f"recipe_space[{index}] variant 必须是正整数: {variant}")
                    variant_parameters[variant_parameter] = int(variant)
                    suffix = f"-g{int(variant)}"
                base_name = entry.get("name") or f"{recipe_id}-{index + 1:02d}"
                name = f"{base_name}{suffix}"
                if not isinstance(name, str) or not name or Path(name).name != name:
                    raise PyPTOPolicyFailure(f"recipe_space[{index}] name 无效: {name}")
                expanded.append({
                    "name": name,
                    "strategy_id": card.get("id"),
                    "priority": entry.get("priority", 0.0),
                    "reject_on_mismatch": entry.get("reject_on_mismatch", False),
                    "hypothesis": entry.get("hypothesis") or card.get("portable_lesson", ""),
                    "variant": variant,
                    "action": {
                        "type": "recipe",
                        "recipe_id": recipe_id,
                        "file": file_name,
                        "parameters": variant_parameters,
                    },
                })
    return expanded


def rank_mutations(
    policy: dict[str, Any],
    task: dict[str, Any],
    feedback: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    strategies = [item for item in policy.get("strategies", []) if isinstance(item, dict)]
    task_features = _task_features(task)
    adjustments = _feedback_adjustments(feedback)
    by_id = {item.get("id"): item for item in strategies}
    mutations = task.get("mutations")
    if mutations is None:
        mutations = _recipe_space_mutations(policy, task)
    if not isinstance(mutations, list):
        raise PyPTOPolicyFailure("任务需要 mutations 或 recipe_space，策略不会猜测任意 PyPTO API")
    ranked = []
    expanded_mutations: list[dict[str, Any]] = []
    for index, mutation in enumerate(mutations):
        if not isinstance(mutation, dict):
            raise PyPTOPolicyFailure(f"mutations[{index}] 必须是对象")
        action = mutation.get("action")
        parameters = action.get("parameters") if isinstance(action, dict) else None
        variants = mutation.get("variants")
        if variants is None and isinstance(parameters, dict) and isinstance(parameters.get("group_sizes"), list):
            variants = {"parameter": "group_size", "values": parameters["group_sizes"]}
        if variants is None:
            expanded_mutations.append(mutation)
            continue
        if not isinstance(variants, dict) or not isinstance(variants.get("values"), list) or not variants["values"]:
            raise PyPTOPolicyFailure(f"mutations[{index}] variants 必须包含非空 values 数组")
        parameter_name = variants.get("parameter", "group_size")
        for value in variants["values"]:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or int(value) != value or int(value) <= 0:
                raise PyPTOPolicyFailure(f"mutations[{index}] variant 必须是正整数: {value}")
            copy = dict(mutation)
            copy["name"] = f"{mutation.get('name', f'mutation-{index + 1:02d}')}-g{int(value)}"
            copy_action = dict(action)
            copy_parameters = dict(parameters or {})
            copy_parameters.pop("group_sizes", None)
            copy_parameters[parameter_name] = int(value)
            copy_action["parameters"] = copy_parameters
            copy["action"] = copy_action
            copy["variant"] = int(value)
            expanded_mutations.append(copy)
    mutations = expanded_mutations
    for index, mutation in enumerate(mutations):
        if not isinstance(mutation, dict):
            raise PyPTOPolicyFailure(f"mutations[{index}] 必须是对象")
        action = mutation.get("action")
        if not isinstance(action, dict):
            raise PyPTOPolicyFailure(f"mutations[{index}] 缺少 action")
        name = mutation.get("name", f"mutation-{index + 1:02d}")
        if not isinstance(name, str) or not name or Path(name).name != name:
            raise PyPTOPolicyFailure(f"mutation name 无效: {name}")
        strategy_id = mutation.get("strategy_id")
        card = by_id.get(strategy_id) if isinstance(strategy_id, str) else None
        if card and card.get("status") == "blocked" and not mutation.get("allow_blocked", False):
            continue
        card_score, matched, mismatched = _match_card(card or {}, task_features)
        prior = (card or {}).get("prior", {}).get("prior", 0.5) if card else 0.5
        score = float(mutation.get("priority", 0.0)) + prior * 2.0 + card_score
        score += adjustments.get(strategy_id or name, 0.0)
        if mismatched and mutation.get("reject_on_mismatch", False):
            continue
        ranked.append({
            "name": name,
            "strategy_id": strategy_id,
            "hypothesis": mutation.get("hypothesis") or (card or {}).get("portable_lesson", ""),
            "action": action,
            "policy_score": round(score, 6),
            "matched_fields": matched,
            "mismatched_fields": mismatched,
        })
    ranked.sort(key=lambda item: (-item["policy_score"], item["name"]))
    return ranked


def generate_candidates(policy_path: Path, task_path: Path, feedback_path: Path | None, output_path: Path) -> list[dict[str, Any]]:
    policy = _read_json(policy_path)
    task = _read_json(task_path)
    feedback = _read_json(feedback_path) if feedback_path and feedback_path.is_file() else None
    candidates = rank_mutations(policy, task, feedback)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps({"candidates": candidates}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return candidates


def generate_from_env() -> int:
    policy = os.environ.get("PYPTO_HL_POLICY_PATH")
    task = os.environ.get("PYPTO_HL_TASK_PATH")
    output = os.environ.get("PYPTO_HL_CANDIDATE_OUTPUT")
    feedback = os.environ.get("PYPTO_HL_FEEDBACK_PATH") or None
    if not policy or not task or not output:
        raise PyPTOPolicyFailure("PYPTO_HL_POLICY_PATH、PYPTO_HL_TASK_PATH 和 PYPTO_HL_CANDIDATE_OUTPUT 是必需的")
    generate_candidates(Path(policy), Path(task), Path(feedback) if feedback else None, Path(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(generate_from_env())
