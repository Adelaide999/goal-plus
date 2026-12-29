import json
from pathlib import Path
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from playground.optimizer_bot import OptimizerBotFailure, build_bot, run_bot
from playground.pypto_policy import rank_mutations, train_policy


class OptimizerBotTests(unittest.TestCase):
    def test_non_nn_policy_learns_priors_and_ranks_task_mutations(self):
        library = {
            "kind": "pypto-transferable-strategy-library",
            "cards": [{
                "id": "shared-gemm",
                "kind": "optimization_strategy",
                "status": "candidate_rule",
                "source_specific": {"phase": "decode", "target": "shared_gemm"},
                "portable_lesson": "复用共享 K",
                "observations": [{"passed": True}, {"passed": True}, {"passed": False}],
            }],
        }
        policy = train_policy(library)
        self.assertEqual(policy["kind"], "pypto-non-nn-policy")
        self.assertEqual(policy["strategies"][0]["prior"]["success"], 2.0)
        candidates = rank_mutations(policy, {
            "phase": "decode",
            "target": "shared_gemm",
            "mutations": [
                {"name": "reuse-k", "strategy_id": "shared-gemm", "action": {"type": "source_replace"}},
                {"name": "fallback", "priority": -2, "action": {"type": "source_replace"}},
            ],
        })
        self.assertEqual(candidates[0]["name"], "reuse-k")
        self.assertIn("phase", candidates[0]["matched_fields"])

    def test_non_nn_policy_skips_blocked_strategy_by_default(self):
        policy = train_policy({"kind": "library", "cards": [{
            "id": "blocked-rule",
            "kind": "executable_strategy",
            "status": "blocked",
            "source_specific": {"phase": "decode"},
        }]})
        candidates = rank_mutations(policy, {
            "phase": "decode",
            "mutations": [{"name": "blocked", "strategy_id": "blocked-rule", "action": {"type": "source_replace"}}],
        })
        self.assertEqual(candidates, [])

    def test_non_nn_policy_expands_declared_recipe_space_from_learned_card(self):
        policy = train_policy({"kind": "library", "cards": [{
            "id": "rollout:visible-width",
            "kind": "optimization_strategy",
            "status": "verified_rule",
            "recipe": {"recipe_id": "bounded_visible_width"},
            "portable_lesson": "按可见历史裁剪工作宽度",
            "observations": [{"passed": True}],
        }]})
        candidates = rank_mutations(policy, {
            "phase": "prefill",
            "target": "indexer",
            "recipe_space": [{
                "name": "learned-visible-width",
                "recipe_id": "bounded_visible_width",
                "file": "decode_indexer.py",
                "parameters": {"anchor": "WIDTH = 2048", "rewrites": [{"old": "WIDTH = 2048", "new": "WIDTH = 1024"}]},
            }],
        })
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["strategy_id"], "rollout:visible-width")
        self.assertEqual(candidates[0]["action"]["type"], "recipe")
        self.assertEqual(candidates[0]["action"]["recipe_id"], "bounded_visible_width")

    def test_non_nn_policy_expands_grouping_variants(self):
        policy = train_policy({"kind": "library", "cards": [{
            "id": "portable-grouping",
            "kind": "optimization_strategy",
            "status": "candidate_rule",
            "recipe": {"recipe_id": "group_independent_head_work"},
            "portable_lesson": "按 group size 分组",
        }]})
        candidates = rank_mutations(policy, {
            "recipe_space": [{
                "name": "qsa-group",
                "strategy_id": "portable-grouping",
                "recipe_id": "group_independent_head_work",
                "file": "model.py",
                "variants": {"parameter": "group_size", "values": [2, 4, 8]},
                "parameters": {"rows_threshold": 1024},
            }],
        })
        self.assertEqual([item["name"] for item in candidates], ["qsa-group-g2", "qsa-group-g4", "qsa-group-g8"])
        self.assertEqual(candidates[0]["action"]["parameters"]["rows_threshold"], 1024)
        self.assertEqual(candidates[0]["action"]["parameters"]["group_size"], 2)

    def test_build_bot_ingests_failure_cards_as_blocked_experience(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        memory = root / "trajectory.json"
        memory.write_text(json.dumps({
            "kind": "pypto-hl-round-feedback",
            "failure_cards": [{
                "id": "failure:qsa-g2",
                "candidate": "qsa-g2",
                "failure_modes": ["correctness:mismatch"],
                "lesson": "保留回退路径后再重试",
                "action": {"type": "recipe"},
            }],
        }, ensure_ascii=False), encoding="utf-8")
        result = build_bot([memory], root / "bot")
        self.assertEqual(result["cards"], 1)
        library = json.loads((root / "bot" / "strategy-library.json").read_text(encoding="utf-8"))
        self.assertEqual(library["cards"][0]["kind"], "failure_card")
        self.assertEqual(library["cards"][0]["status"], "blocked")

    def test_build_bot_separates_portable_cards_from_source_specific_fields(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        memory = root / "memory.json"
        memory.write_text(json.dumps({
            "kind": "goal-plus-heuristic-memory",
            "rules": [{
                "id": "deepseek:shared_gemm:full_k",
                "status": "candidate_rule",
                "scope": "shared_gemm",
                "candidate": "full_k",
                "preconditions": {
                    "model": "DeepSeek V4.1 Flash",
                    "hardware": "Ascend 910 A3",
                    "phase": "decode",
                    "shape": "m1",
                },
                "hypothesis": "复用相同 K 维度，减少重复准备",
                "summary": {"compile_rejected_count": 1},
                "limits": {"compile_rejected": ["bad_candidate"]},
            }],
            "human_guidance": {"records": [{
                "id": "guidance-stage",
                "normalized_policy": "先完成单卡验证，再推进多卡",
                "category": "stage_order",
                "transferability": "stage gate",
            }]},
        }, ensure_ascii=False), encoding="utf-8")
        result = build_bot([memory], root / "bot", name="deepseek-transfer-bot")
        self.assertEqual(result["cards"], 2)
        library = json.loads((root / "bot" / "strategy-library.json").read_text(encoding="utf-8"))
        card = next(item for item in library["cards"] if item["id"] == "deepseek:shared_gemm:full_k")
        self.assertEqual(card["source_specific"]["model"], "DeepSeek V4.1 Flash")
        self.assertTrue(card["transferable_constraints"]["requires_shape_recheck"])
        self.assertIn("编译失败", card["portable_lesson"])

    def test_build_bot_preserves_recipe_adapter_for_policy(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        memory = root / "memory.json"
        memory.write_text(json.dumps({
            "kind": "rollout-memory",
            "rules": [{
                "id": "rollout:visible-width",
                "status": "verified_rule",
                "scope": "prefill_indexer",
                "candidate": "visible-width",
                "preconditions": {"phase": "prefill", "target": "indexer"},
                "hypothesis": "按可见历史裁剪工作宽度",
                "portable_transform": "bound work width by visible history",
                "recipe": {"recipe_id": "bounded_visible_width", "parameters": {"width": 1024}},
                "observations": [{"passed": True}],
            }],
        }, ensure_ascii=False), encoding="utf-8")
        build_bot([memory], root / "bot")
        library = json.loads((root / "bot" / "strategy-library.json").read_text(encoding="utf-8"))
        card = library["cards"][0]
        self.assertEqual(card["recipe"]["recipe_id"], "bounded_visible_width")
        policy = json.loads((root / "bot" / "policy.json").read_text(encoding="utf-8"))
        self.assertEqual(policy["strategies"][0]["recipe"]["recipe_id"], "bounded_visible_width")
        package = json.loads((root / "bot" / "bot.json").read_text(encoding="utf-8"))
        self.assertEqual(package["capabilities"], ["operator_synthesis", "operator_optimization", "cross_model_transfer", "non_nn_policy", "live_npu_validation"])

    def test_build_bot_derives_portable_grouping_card_from_deepseek_recipes(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        memory = root / "memory.json"
        memory.write_text(json.dumps({
            "kind": "rollout-memory",
            "rules": [
                {"id": "shared", "recipe": {"recipe_id": "shared_key_tile"}},
                {"id": "packed", "recipe": {"recipe_id": "packed_request_grouping"}},
            ],
        }), encoding="utf-8")
        result = build_bot([memory], root / "bot")
        self.assertEqual(result["cards"], 3)
        library = json.loads((root / "bot" / "strategy-library.json").read_text(encoding="utf-8"))
        card = next(item for item in library["cards"] if item["id"] == "derived:portable:independent-head-grouping")
        self.assertEqual(card["recipe"]["recipe_id"], "group_independent_head_work")
        self.assertEqual(card["source_specific"], {})

    def test_build_bot_keeps_executable_contract_as_source_specific_adapter(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        memory = root / "contracts.json"
        memory.write_text(json.dumps({
            "kind": "heuristic-action-contracts",
            "contracts": [{
                "rule_id": "rule-1",
                "status": "blocked",
                "scope": "shared_gemm",
                "match": {"model": "DeepSeek"},
                "action": {"file": "models/op.py", "function": "make_op"},
                "verification": {"decode": {"required": ["correctness"]}},
                "rollback": {"command_template": "git apply --reverse --check patch"},
            }],
        }), encoding="utf-8")
        build_bot([memory], root / "bot")
        library = json.loads((root / "bot" / "strategy-library.json").read_text(encoding="utf-8"))
        card = library["cards"][0]
        self.assertEqual(card["kind"], "executable_strategy")
        self.assertEqual(card["source_specific"]["action"]["function"], "make_op")
        self.assertEqual(card["status"], "blocked")

    def test_run_bot_uses_package_generator_and_hl_parent_loop(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "source"
        source.mkdir()
        (source / "kernel.py").write_text("VALUE = 10\n", encoding="utf-8")
        memory = root / "memory.json"
        memory.write_text('{"kind":"goal-plus-heuristic-memory","rules":[]}', encoding="utf-8")
        generator = [
            sys.executable,
            "-c",
            "import json, os; json.dump({'candidates':[{'name':'bot-candidate','action':{'type':'source_replace','file':'kernel.py','replacements':[{'old':'VALUE = 10','new':'VALUE = 4'}]}}]}, open(os.environ['PYPTO_HL_CANDIDATE_OUTPUT'],'w'))",
        ]
        build_bot([memory], root / "bot", generator={"command": generator})
        command = [
            sys.executable,
            "-c",
            "import json, pathlib; p=pathlib.Path('evidence/benchmark.json'); p.parent.mkdir(exist_ok=True); json.dump({'passed': True, 'median_us': float(pathlib.Path('kernel.py').read_text().split('=')[1])}, p.open('w'))",
        ]
        task = root / "task.json"
        task.write_text(json.dumps({
            "schema_version": 1,
            "kind": "pypto-operator-tuning",
            "source_root": str(source),
            "allowed_files": ["kernel.py"],
            "baseline": {"steps": [{"name": "benchmark", "command": command, "result_file": "evidence/benchmark.json"}]},
            "candidate_steps": [{"name": "benchmark", "command": command, "result_file": "evidence/benchmark.json"}],
            "metric": {"step": "benchmark", "path": "median_us", "direction": "lower", "min_gain_pct": 0},
        }), encoding="utf-8")
        result = run_bot(root / "bot", task, root / "run")
        self.assertEqual(result["selected"], "bot-candidate")
        self.assertEqual(result["bot_capabilities"][0], "operator_synthesis")
        self.assertTrue((root / "run" / "bot-run.json").is_file())

    def test_run_bot_uses_non_nn_policy_without_external_generator(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "source"
        source.mkdir()
        (source / "kernel.py").write_text("VALUE = 10\n", encoding="utf-8")
        memory = root / "memory.json"
        memory.write_text(json.dumps({
            "kind": "goal-plus-heuristic-memory",
            "rules": [{
                "id": "shared-gemm",
                "status": "candidate_rule",
                "scope": "shared_gemm",
                "candidate": "reuse-k",
                "preconditions": {"phase": "decode", "target": "shared_gemm"},
                "observations": [{"passed": True}],
                "hypothesis": "复用 K",
            }],
        }), encoding="utf-8")
        build_bot([memory], root / "bot")
        command = [
            sys.executable,
            "-c",
            "import json, pathlib; p=pathlib.Path('evidence/benchmark.json'); p.parent.mkdir(exist_ok=True); json.dump({'passed': True, 'median_us': float(pathlib.Path('kernel.py').read_text().split('=')[1])}, p.open('w'))",
        ]
        task = root / "task.json"
        task.write_text(json.dumps({
            "schema_version": 1,
            "kind": "pypto-operator-tuning",
            "source_root": str(source),
            "allowed_files": ["kernel.py"],
            "phase": "decode",
            "target": "shared_gemm",
            "baseline": {"steps": [{"name": "benchmark", "command": command, "result_file": "evidence/benchmark.json"}]},
            "candidate_steps": [{"name": "benchmark", "command": command, "result_file": "evidence/benchmark.json"}],
            "metric": {"step": "benchmark", "path": "median_us", "direction": "lower", "min_gain_pct": 0},
            "mutations": [{
                "name": "reuse-k",
                "strategy_id": "shared-gemm",
                "action": {"type": "source_replace", "file": "kernel.py", "replacements": [{"old": "VALUE = 10", "new": "VALUE = 4"}]},
            }],
        }), encoding="utf-8")
        result = run_bot(root / "bot", task, root / "run")
        self.assertEqual(result["selected"], "reuse-k")
        self.assertEqual(result["default_generator"], "pypto-non-nn-policy")

    def test_run_bot_requires_a_generator(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        memory = root / "memory.json"
        memory.write_text('{"kind":"goal-plus-heuristic-memory","rules":[]}', encoding="utf-8")
        build_bot([memory], root / "bot")
        with self.assertRaises(OptimizerBotFailure):
            run_bot(root / "bot", root / "missing-task.json", root / "run")
