"""Build and run a transferable PyPTO optimizer bot package.

The package separates portable optimization experience from model-specific
patches.  It does not train an LLM.  It gives an external coding model a
versioned strategy library, task contract, parent source snapshot and prior
feedback, then delegates code execution to the existing HL evaluator.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import sys
from pathlib import Path
from typing import Any

from .pypto_hl import run_search
from .pypto_policy import train_policy


SCHEMA_VERSION = 1


class OptimizerBotFailure(RuntimeError):
    """Raised when a bot package or task contract is incomplete."""


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OptimizerBotFailure(f"无法读取 JSON 文件: {path}: {exc}") from exc


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def _resolve(value: str | Path, base: Path, *, must_exist: bool = False) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = base / path
    path = path.resolve()
    if must_exist and not path.exists():
        raise OptimizerBotFailure(f"路径不存在: {path}")
    return path


def _source_specific(preconditions: dict[str, Any]) -> dict[str, Any]:
    source_fields = {"model", "hardware", "topology", "target", "scope", "phase"}
    return {key: value for key, value in preconditions.items() if key in source_fields}


def _portable_lesson(rule: dict[str, Any]) -> str:
    lesson = rule.get("lesson") or rule.get("hypothesis") or ""
    if not isinstance(lesson, str):
        lesson = str(lesson)
    limits = rule.get("limits") or {}
    blocked = limits.get("compile_rejected", []) if isinstance(limits, dict) else []
    suffix = ""
    if blocked:
        suffix = " 编译失败候选需要先检查接口、shape 和 dtype 合同。"
    return lesson + suffix


def _rule_card(rule: dict[str, Any], source: str) -> dict[str, Any]:
    preconditions = rule.get("preconditions") if isinstance(rule.get("preconditions"), dict) else {}
    observations = rule.get("observations") if isinstance(rule.get("observations"), list) else []
    summary = rule.get("summary") if isinstance(rule.get("summary"), dict) else {}
    return {
        "id": rule.get("id"),
        "kind": "optimization_strategy",
        "status": rule.get("status", "candidate_rule"),
        "scope": rule.get("scope"),
        "candidate_name": rule.get("candidate"),
        "portable_lesson": _portable_lesson(rule),
        "portable_transform": rule.get("portable_transform", ""),
        "recipe": rule.get("recipe", {}),
        "source_specific": _source_specific(preconditions),
        "transferable_constraints": {
            "requires_shape_recheck": True,
            "requires_correctness_gate": True,
            "requires_performance_replay": True,
            "compile_rejected_count": summary.get("compile_rejected_count", 0),
        },
        "observations": observations,
        "evidence": rule.get("evidence", {}),
        "source_memory": source,
    }


def _guidance_cards(payload: dict[str, Any], source: str) -> list[dict[str, Any]]:
    records = payload.get("records") if isinstance(payload.get("records"), list) else []
    cards = []
    for record in records:
        if not isinstance(record, dict) or not record.get("normalized_policy"):
            continue
        cards.append({
            "id": record.get("id"),
            "kind": "execution_policy",
            "portable_lesson": record.get("normalized_policy"),
            "category": record.get("category"),
            "transferability": record.get("transferability"),
            "source_memory": source,
        })
    return cards


def _contract_cards(payload: dict[str, Any], source: str) -> list[dict[str, Any]]:
    contracts = payload.get("contracts") if isinstance(payload.get("contracts"), list) else []
    cards = []
    for contract in contracts:
        if not isinstance(contract, dict) or not contract.get("rule_id"):
            continue
        cards.append({
            "id": f"action:{contract['rule_id']}",
            "kind": "executable_strategy",
            "status": contract.get("status"),
            "scope": contract.get("scope"),
            "portable_lesson": "动作合同必须重新绑定当前模型的文件、函数和参数，并通过全部验证门禁。",
            "source_specific": {
                "match": contract.get("match", {}),
                "action": contract.get("action", {}),
                "parameters": contract.get("parameters", {}),
            },
            "verification": contract.get("verification", {}),
            "rollback": contract.get("rollback", {}),
            "known_blocker": contract.get("known_blocker", {}),
            "source_memory": source,
        })
    return cards


def _failure_cards(payload: dict[str, Any], source: str) -> list[dict[str, Any]]:
    records = payload.get("failure_cards") if isinstance(payload.get("failure_cards"), list) else []
    cards = []
    for record in records:
        if not isinstance(record, dict) or not record.get("id"):
            continue
        failures = record.get("failure_modes") if isinstance(record.get("failure_modes"), list) else []
        cards.append({
            "id": record["id"],
            "kind": "failure_card",
            "status": "blocked",
            "scope": record.get("scope"),
            "candidate_name": record.get("candidate"),
            "portable_lesson": record.get("lesson") or "该候选至少一个硬门禁失败，不能直接复用。",
            "failure_modes": failures,
            "action": record.get("action"),
            "transferable_constraints": {
                "never_promote_without_all_gates": True,
                "requires_retest_after_source_change": True,
            },
            "source_memory": source,
        })
    return cards


def _cards_from_memory(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    payload = _read_json(path)
    if not isinstance(payload, dict):
        raise OptimizerBotFailure(f"经验文件必须是 JSON 对象: {path}")
    cards: list[dict[str, Any]] = []
    rules = payload.get("rules") if isinstance(payload.get("rules"), list) else []
    for rule in rules:
        if isinstance(rule, dict) and rule.get("id"):
            cards.append(_rule_card(rule, str(path)))
    cards.extend(_contract_cards(payload, str(path)))
    cards.extend(_failure_cards(payload, str(path)))
    cards.extend(_guidance_cards(payload.get("human_guidance", {}), str(path)))
    if isinstance(payload.get("records"), list):
        cards.extend(_guidance_cards(payload, str(path)))
    return cards, {
        "path": str(path),
        "kind": payload.get("kind"),
        "rule_count": len(rules),
        "card_count": len(cards),
    }


def _derive_portable_cards(cards: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Distill a model-independent grouping strategy from DeepSeek cards.

    The derived card contains no target-model names or source edits. A source
    adapter must still prove the repeated-index pattern before materializing it.
    """

    recipe_ids = {
        card.get("recipe", {}).get("recipe_id")
        for card in cards
        if isinstance(card.get("recipe"), dict)
    }
    grouping_sources = sorted({
        str(card.get("id"))
        for card in cards
        if card.get("recipe", {}).get("recipe_id") in {"shared_key_tile", "packed_request_grouping"}
    })
    if not grouping_sources or not (recipe_ids & {"shared_key_tile", "packed_request_grouping"}):
        return cards
    derived_id = "derived:portable:independent-head-grouping"
    if any(card.get("id") == derived_id for card in cards):
        return cards
    cards.append({
        "id": derived_id,
        "kind": "optimization_strategy",
        "status": "candidate_rule",
        "scope": "portable_repeated_head_work",
        "candidate_name": "group_independent_head_work",
        "portable_lesson": "当多个 head 执行相同的逐元素工作且输入输出布局一致时，尝试把独立 head 工作合并到一个 tile 中，同时保留行顺序和回退路径。",
        "portable_transform": "group independent head-wise elementwise work over a tile while preserving dtype, rounding and output layout",
        "recipe": {
            "recipe_id": "group_independent_head_work",
            "parameters": {
                "parameter": "group_independent_heads",
            },
        },
        "source_specific": {},
        "transferable_constraints": {
            "requires_shape_recheck": True,
            "requires_correctness_gate": True,
            "requires_performance_replay": True,
            "requires_structural_adapter": True,
        },
        "evidence": {
            "derived_from": grouping_sources,
            "derivation": "shared repeated work and restore output order",
        },
    })
    return cards


def _prompt() -> str:
    return """你是一个 PyPTO 算子生成与优化 Bot。

你的输入包括当前 parent 源代码、任务合同、上一轮 feedback 和策略库。你需要提出可编译的候选代码修改。候选可以是已有算子优化，也可以是新算子实现。先检查目标函数、shape、dtype、拓扑、设备 API 和官方验证入口，再选择策略。

输出必须是 JSON，格式为 {\"candidates\": [...]}。每个候选包含 name、hypothesis 和 action。action 可以使用结构化 recipe、source_replace 或 patch_file。recipe 只提供 recipe_id、当前源码中的 anchor 和参数，由内置 codegen 生成源码。source_edit 只能在同时提供可执行 patch 时使用。修改必须落在 allowed_files 内。

每个候选都要尽量保持旧接口，说明适用 shape 和回退路径。不要把历史收益当成新任务的保证。候选会经过编译、数值正确性、性能和独立 replay，任何一个门禁失败都不能晋级。

如果任务声明了 live_npu，真卡命令必须等待设备终态并写出带硬件回执的结果 JSON。只有真实设备门禁通过，候选才能进入选择结果。

历史策略用于提出假设和排序。模型、硬件、函数名和参数属于 source-specific 条件，需要在当前任务上重新绑定。最终部署的代码不依赖 LLM，LLM 只参与搜索阶段。
"""


def build_bot(
    memory_paths: list[Path],
    output: Path,
    *,
    name: str = "pypto-optimizer-bot",
    generator: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not memory_paths:
        raise OptimizerBotFailure("至少需要一个经验文件")
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    all_cards: list[dict[str, Any]] = []
    sources = []
    for value in memory_paths:
        path = value.resolve()
        if not path.is_file():
            raise OptimizerBotFailure(f"经验文件不存在: {path}")
        cards, source = _cards_from_memory(path)
        all_cards.extend(cards)
        sources.append(source)
    all_cards = _derive_portable_cards(all_cards)
    seen: set[str] = set()
    unique_cards = []
    for card in all_cards:
        card_id = str(card.get("id") or f"card-{len(unique_cards) + 1}")
        if card_id in seen:
            continue
        seen.add(card_id)
        card["id"] = card_id
        unique_cards.append(card)
    library_path = output / "strategy-library.json"
    library_payload = {
        "schema_version": SCHEMA_VERSION,
        "kind": "pypto-transferable-strategy-library",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "cards": unique_cards,
        "sources": sources,
        "policy": {
            "historical_results_are_priors": True,
            "source_specific_patches_require_adapter": True,
            "new_task_requires_independent_validation": True,
        },
    }
    _write_json(library_path, library_payload)
    policy_path = output / "policy.json"
    _write_json(policy_path, train_policy(library_payload))
    prompt_path = output / "system-prompt.md"
    prompt_path.write_text(_prompt(), encoding="utf-8")
    package = {
        "schema_version": SCHEMA_VERSION,
        "kind": "pypto-optimizer-bot",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "name": name,
        "capabilities": ["operator_synthesis", "operator_optimization", "cross_model_transfer", "non_nn_policy", "live_npu_validation"],
        "memory": str(library_path),
        "policy": str(policy_path),
        "prompt": str(prompt_path),
        "generator": generator,
        "default_generator": "pypto-non-nn-policy",
        "runtime_policy": {
            "llm_required_during_search": False,
            "external_llm_generator_optional": True,
            "llm_required_at_runtime": False,
            "hard_gate_required_for_promotion": True,
            "agent_score_is_screening_only": True,
            "must_compile_before_selection": True,
            "must_run_correctness_before_selection": True,
            "must_run_independent_replay_before_promotion": True,
        },
    }
    _write_json(output / "bot.json", package)
    return {
        "kind": package["kind"],
        "name": name,
        "output": str(output),
        "cards": len(unique_cards),
        "sources": sources,
        "bot": str(output / "bot.json"),
        "library": str(library_path),
        "policy": str(policy_path),
        "prompt": str(prompt_path),
    }


def _load_package(path: Path) -> tuple[dict[str, Any], Path]:
    path = path.resolve()
    package_path = path / "bot.json" if path.is_dir() else path
    package = _read_json(package_path)
    if package.get("kind") != "pypto-optimizer-bot":
        raise OptimizerBotFailure("不是 pypto-optimizer-bot 包")
    return package, package_path.parent


def run_bot(bot_path: Path, task_path: Path, output: Path) -> dict[str, Any]:
    package, package_root = _load_package(bot_path)
    task_path = task_path.resolve()
    task = _read_json(task_path)
    required = ("source_root", "allowed_files", "baseline", "candidate_steps", "metric")
    missing = [key for key in required if key not in task]
    if missing:
        raise OptimizerBotFailure("任务合同缺少: " + ", ".join(missing))
    library = _resolve(package["memory"], package_root, must_exist=True)
    prompt = _resolve(package["prompt"], package_root, must_exist=True)
    generator = task.get("generator") or package.get("generator")
    if not isinstance(generator, dict) or not generator.get("command"):
        policy_path = _resolve(package["policy"], package_root, must_exist=True)
        source_root = Path(__file__).resolve().parents[1]
        bootstrap = (
            "import sys; "
            f"sys.path.insert(0, {str(source_root)!r}); "
            "from playground.pypto_policy import generate_from_env; "
            "raise SystemExit(generate_from_env())"
        )
        generator = {"command": [sys.executable, "-c", bootstrap]}
    else:
        policy_path = _resolve(package["policy"], package_root, must_exist=True)
    spec = dict(task)
    spec["memory"] = str(library)
    spec["generator"] = generator
    environment = dict(spec.get("environment") or {})
    environment.update({
        "PYPTO_HL_BOT_PACKAGE": str(package_root),
        "PYPTO_HL_BOT_PROMPT": str(prompt),
        "PYPTO_HL_BOT_LIBRARY": str(library),
        "PYPTO_HL_POLICY_PATH": str(policy_path),
        "PYPTO_HL_TASK_PATH": str(task_path),
    })
    spec["environment"] = environment
    result = run_search(spec, output, spec_base=task_path.parent)
    result["bot"] = str((bot_path if bot_path.is_dir() else bot_path.parent).resolve())
    result["bot_capabilities"] = package.get("capabilities", [])
    result["default_generator"] = package.get("default_generator") if not task.get("generator") and not package.get("generator") else "external-generator"
    _write_json(output.resolve() / "bot-run.json", result)
    return result
