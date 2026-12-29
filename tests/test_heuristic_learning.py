import json
from pathlib import Path
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from playground.heuristic_learning import distill, load_action_contracts, plan_actions, retrieve, write_memory


class HeuristicLearningTests(unittest.TestCase):
    def _project(self):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        (root / "evidence").mkdir()
        (root / "project.json").write_text(json.dumps({
            "project_id": "toy-attention",
            "title": "Toy attention",
            "final_commit": "a" * 40,
        }), encoding="utf-8")
        (root / "benchmark.json").write_text(json.dumps({
            "project": "toy-attention",
            "configuration": {
                "model": "DeepSeek",
                "phase": "decode",
                "batch_size": 1,
                "topology": {"tp": 4},
            },
            "selected": {"sparse": "tile320"},
            "scopes": {
                "sparse": {
                    "final_selected": "tile320",
                    "continuation": [
                        {"round": 1, "result": {
                            "status": "selected",
                            "selected": "tile320",
                            "reference": "base",
                            "compiled": ["tile320"],
                            "confirmations": [{
                                "variant": "tile320",
                                "baseline_us": 50,
                                "candidate_us": 40,
                                "passed": True,
                            }],
                        }},
                        {"round": 2, "result": {
                            "status": "no_confirmed_gain",
                            "reference": "tile320",
                            "compiled": ["tile321"],
                            "compile_rejected": ["tile322"],
                            "confirmations": [],
                        }},
                    ],
                },
            },
        }), encoding="utf-8")
        return temporary, root

    def test_distill_keeps_candidate_and_negative_evidence(self):
        temporary, root = self._project()
        self.addCleanup(temporary.cleanup)
        memory = distill([root])
        self.assertEqual(memory["source_count"], 1)
        self.assertEqual(memory["rules"][0]["candidate"], "tile320")
        self.assertEqual(memory["rules"][0]["status"], "candidate_rule")
        self.assertEqual(memory["rules"][0]["observations"][0]["gain_pct"], 20.0)
        self.assertEqual(memory["negative_evidence"][0]["compile_rejected"], ["tile322"])

    def test_retrieve_matches_nested_task_identity(self):
        temporary, root = self._project()
        self.addCleanup(temporary.cleanup)
        memory = distill([root])
        matches = retrieve(memory, {"model": "DeepSeek", "phase": "decode", "topology": {"tp": 4}})
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["score"], 3)

    def test_write_memory_creates_parent_and_json(self):
        temporary, root = self._project()
        self.addCleanup(temporary.cleanup)
        output = root / "nested" / "memory.json"
        write_memory(distill([root]), output)
        self.assertTrue(output.is_file())
        self.assertEqual(json.loads(output.read_text(encoding="utf-8"))["kind"], "goal-plus-heuristic-memory")

    def test_plan_actions_requires_a_contract_and_returns_match(self):
        temporary, root = self._project()
        self.addCleanup(temporary.cleanup)
        memory = distill([root])
        contracts = {
            "toy-attention:sparse:tile320": {
                "rule_id": "toy-attention:sparse:tile320",
                "status": "partial",
                "action": {"type": "source_edit", "file": "module.py"},
            }
        }
        query = {"model": "DeepSeek", "phase": "decode", "topology": {"tp": 4}}
        plans = plan_actions(memory, contracts, query)
        self.assertEqual(plans[0]["status"], "ready_for_review")
        self.assertEqual(plans[0]["action_contract"]["action"]["file"], "module.py")

    def test_load_action_contracts_indexes_rule_ids(self):
        temporary, root = self._project()
        self.addCleanup(temporary.cleanup)
        path = root / "contracts.json"
        path.write_text(json.dumps({"contracts": [{"rule_id": "r1", "status": "partial"}]}), encoding="utf-8")
        self.assertEqual(load_action_contracts(path)["r1"]["status"], "partial")


if __name__ == "__main__":
    unittest.main()
