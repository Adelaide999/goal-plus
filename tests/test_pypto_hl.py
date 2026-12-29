import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from playground.pypto_hl import PyPTOHLFailure, run_search
from playground.pypto_codegen import materialize_recipe


class PyPTOHeuristicLearningTests(unittest.TestCase):
    def _workspace(self):
        temporary = tempfile.TemporaryDirectory()
        root = Path(temporary.name)
        (root / "kernel_impl.py").write_text("VALUE = 10\n", encoding="utf-8")
        return temporary, root

    def _spec(self, root, output):
        py = sys.executable
        result_command = [
            py,
            "-c",
            "import json, pathlib; p=pathlib.Path('evidence/benchmark.json'); p.parent.mkdir(exist_ok=True); json.dump({'passed': True, 'median_us': float(pathlib.Path('kernel_impl.py').read_text().split('=')[1])}, p.open('w'))",
        ]
        return {
            "schema_version": 1,
            "kind": "pypto-operator-tuning",
            "source_root": str(root),
            "allowed_files": ["kernel_impl.py"],
            "strategy": {"id": "toy_replace", "intent": "exercise the tuning loop"},
            "baseline": {"steps": [{"name": "benchmark", "command": result_command, "result_file": "evidence/benchmark.json"}]},
            "candidate_steps": [{"name": "benchmark", "command": result_command, "result_file": "evidence/benchmark.json"}],
            "metric": {"step": "benchmark", "path": "median_us", "direction": "lower", "min_gain_pct": 0},
            "candidates": [
                {"name": "slower", "action": {"type": "source_replace", "file": "kernel_impl.py", "replacements": [{"old": "VALUE = 10", "new": "VALUE = 12"}]}},
                {"name": "faster", "action": {"type": "source_replace", "file": "kernel_impl.py", "replacements": [{"old": "VALUE = 10", "new": "VALUE = 5"}]}},
            ],
            "promotion_mode": "artifact_only",
        }

    def test_search_selects_fast_candidate_and_preserves_source(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        summary = run_search(self._spec(root, output), output)
        self.assertEqual(summary["selected"], "faster")
        self.assertEqual(root.joinpath("kernel_impl.py").read_text(encoding="utf-8"), "VALUE = 10\n")
        trajectory = json.loads((output / "trajectory.json").read_text(encoding="utf-8"))
        self.assertEqual(trajectory["rounds"][0]["status"], "selected")
        strategy = json.loads((output / "strategy.json").read_text(encoding="utf-8"))
        self.assertEqual(strategy["kind"], "pypto-heuristic-strategy")
        self.assertEqual(strategy["strategy_id"], "toy_replace")
        self.assertEqual(strategy["action_template"]["type"], "source_replace")
        candidates = {item["name"]: item for item in trajectory["rounds"][0]["candidates"]}
        self.assertFalse(candidates["slower"]["gate"]["passed"])
        self.assertTrue(candidates["faster"]["gate"]["passed"])
        self.assertTrue(Path(candidates["faster"]["patch"]).is_file())
        self.assertEqual(trajectory["failure_cards"][0]["candidate"], "slower")

    def test_failed_baseline_stops_before_candidate_generation(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        spec = self._spec(root, root.parent / f"run-{root.name}")
        spec["baseline"]["steps"][0]["command"] = [sys.executable, "-c", "raise SystemExit(3)"]
        with self.assertRaises(PyPTOHLFailure):
            run_search(spec, root.parent / f"run-{root.name}")

    def test_generator_can_supply_candidates_for_later_iteration(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        generator = [
            sys.executable,
            "-c",
            "import json, os; json.dump({'candidates':[{'name':'generated','action':{'type':'source_replace','file':'kernel_impl.py','replacements':[{'old':'VALUE = 5','new':'VALUE = 2'}]}}]}, open(os.environ['PYPTO_HL_CANDIDATE_OUTPUT'],'w'))",
        ]
        spec = self._spec(root, output)
        spec["candidates"] = [{"name": "first", "action": {"type": "source_replace", "file": "kernel_impl.py", "replacements": [{"old": "VALUE = 10", "new": "VALUE = 5"}]}}]
        spec["iterations"] = 2
        spec["generator"] = {"command": generator, "output_file": "generated.json"}
        summary = run_search(spec, output)
        self.assertEqual(summary["iterations_completed"], 2)
        self.assertEqual(summary["rounds"][1]["selected"], "generated")
        self.assertNotEqual(summary["rounds"][1]["parent_id"], summary["initial_parent_id"])
        self.assertTrue(Path(summary["rounds"][0]["selected_source"]).is_dir())
        self.assertTrue(Path(summary["rounds"][0]["feedback"]).is_file())
        self.assertTrue(Path(summary["rounds"][1]["parent_manifest"]).is_file())

    def test_round_without_selection_stops_and_does_not_reuse_previous_selected_root(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        generator = [
            sys.executable,
            "-c",
            "import json, os; json.dump({'candidates':[{'name':'bad','action':{'type':'source_replace','file':'kernel_impl.py','replacements':[{'old':'VALUE = 5','new':'VALUE = 50'}]}}]}, open(os.environ['PYPTO_HL_CANDIDATE_OUTPUT'],'w'))",
        ]
        spec = self._spec(root, output)
        spec["candidates"] = [{"name": "first", "action": {"type": "source_replace", "file": "kernel_impl.py", "replacements": [{"old": "VALUE = 10", "new": "VALUE = 5"}]}}]
        spec["iterations"] = 3
        spec["generator"] = {"command": generator, "output_file": "generated.json"}
        summary = run_search(spec, output)
        self.assertEqual(summary["iterations_completed"], 2)
        self.assertEqual(summary["rounds"][1]["status"], "no_confirmed_gain")
        self.assertEqual(summary["rounds"][1]["selected"], None)

    def test_generator_receives_parent_feedback_and_memory(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        memory = root.parent / "memory.json"
        memory.write_text('{"kind":"goal-plus-heuristic-memory"}\n', encoding="utf-8")
        generator = [
            sys.executable,
            "-c",
            "import json, os, pathlib; assert pathlib.Path(os.environ['PYPTO_HL_PARENT_MANIFEST']).is_file(); assert pathlib.Path(os.environ['PYPTO_HL_MEMORY_PATH']).is_file(); assert os.environ['PYPTO_HL_FEEDBACK_PATH'] == ''; json.dump({'candidates':[{'name':'first','action':{'type':'source_replace','file':'kernel_impl.py','replacements':[{'old':'VALUE = 10','new':'VALUE = 5'}]}}]}, open(os.environ['PYPTO_HL_CANDIDATE_OUTPUT'],'w'))",
        ]
        spec = self._spec(root, output)
        spec.pop("candidates")
        spec["generator"] = {"command": generator, "output_file": "generated.json"}
        spec["memory"] = str(memory)
        summary = run_search(spec, output)
        self.assertEqual(summary["selected"], "first")
        self.assertEqual(summary["memory"], str(memory.resolve()))

    def test_failed_independent_replay_blocks_selection(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        spec = self._spec(root, output)
        spec["candidates"] = [spec["candidates"][1]]
        replay_command = [
            sys.executable,
            "-c",
            "import json, pathlib; p=pathlib.Path('evidence/benchmark.json'); p.parent.mkdir(exist_ok=True); json.dump({'passed': False, 'median_us': 5}, p.open('w'))",
        ]
        spec["replay_steps"] = [{"name": "benchmark", "command": replay_command, "result_file": "evidence/benchmark.json"}]
        summary = run_search(spec, output)
        self.assertIsNone(summary["selected"])
        self.assertEqual(summary["rounds"][0]["status"], "replay_failed")

    def test_live_npu_contract_runs_paired_baseline_and_candidate(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        spec = self._spec(root, output)
        live_command = [
            sys.executable,
            "-c",
            (
                "import json, os, pathlib; "
                "p=pathlib.Path('evidence/live.json'); p.parent.mkdir(exist_ok=True); "
                "value=100 if os.environ['PYPTO_HL_LIVE_ROLE']=='baseline' else 90; "
                "json.dump({'passed': True, 'latency_ms': value, 'executed_on_npu': True, 'hardware': 'test-ascend-npu'}, p.open('w'))"
            ),
        ]
        spec["live_npu"] = {
            "hardware": "test-ascend-npu",
            "baseline": {"steps": [{"name": "benchmark", "command": live_command, "result_file": "evidence/live.json"}]},
            "candidate": {"steps": [{"name": "benchmark", "command": live_command, "result_file": "evidence/live.json"}]},
            "metric": {"step": "benchmark", "path": "latency_ms", "direction": "lower", "min_gain_pct": 1},
        }
        summary = run_search(spec, output)
        self.assertEqual(summary["selected"], "faster")
        round_record = summary["rounds"][0]
        self.assertEqual(round_record["live_npu"]["hardware"], "test-ascend-npu")
        candidate = next(item for item in round_record["candidates"] if item["name"] == "faster")
        self.assertTrue(candidate["live_npu"]["gate"]["passed"])
        self.assertEqual(candidate["live_npu"]["gate"]["gain_pct"], 10.0)
        self.assertTrue((output / "iteration-01" / "live-npu" / "baseline-steps" / "00-benchmark" / "stdout.log").is_file())

    def test_live_npu_requires_device_receipt(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        spec = self._spec(root, output)
        live_command = [
            sys.executable,
            "-c",
            "import json, pathlib; p=pathlib.Path('evidence/live.json'); p.parent.mkdir(exist_ok=True); json.dump({'passed': True, 'latency_ms': 1}, p.open('w'))",
        ]
        spec["live_npu"] = {
            "hardware": "ascend-npu",
            "baseline": {"steps": [{"name": "benchmark", "command": live_command, "result_file": "evidence/live.json"}]},
            "candidate": {"steps": [{"name": "benchmark", "command": live_command, "result_file": "evidence/live.json"}]},
            "metric": {"step": "benchmark", "path": "latency_ms", "direction": "lower", "min_gain_pct": 0},
        }
        summary = run_search(spec, output)
        self.assertIsNone(summary["selected"])
        self.assertEqual(summary["rounds"][0]["status"], "live_npu_failed")
        candidate = next(item for item in summary["rounds"][0]["candidates"] if item["name"] == "faster")
        self.assertIn("benchmark:executed_on_npu", candidate["live_npu"]["baseline_gate"]["failures"])

    def test_no_passing_candidate_records_no_confirmed_gain(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        spec = self._spec(root, output)
        spec["candidates"] = [spec["candidates"][0]]
        summary = run_search(spec, output)
        self.assertIsNone(summary["selected"])
        self.assertEqual(summary["rounds"][0]["status"], "no_confirmed_gain")

    def test_baseline_does_not_fail_its_own_min_gain_requirement(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        spec = self._spec(root, output)
        spec["metric"]["min_gain_pct"] = 10
        summary = run_search(spec, output)
        self.assertEqual(summary["selected"], "faster")
        self.assertTrue(summary["rounds"][0]["baseline_gate"]["passed"])

    def test_patch_file_action_applies_to_a_git_operator_tree(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        (root / ".gitignore").write_text("evidence/\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base"], cwd=root, check=True)
        patch = root.parent / f"full-k-{root.name}.patch"
        patch.write_text(
            "diff --git a/kernel_impl.py b/kernel_impl.py\n"
            "index 5d1c3e0..8e0e2c0 100644\n"
            "--- a/kernel_impl.py\n"
            "+++ b/kernel_impl.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 10\n"
            "+VALUE = 5\n",
            encoding="utf-8",
        )
        output = root.parent / f"run-{root.name}"
        spec = self._spec(root, output)
        spec["candidates"] = [{"name": "patched", "action": {"type": "patch_file", "patch": str(patch), "allowed_files": ["kernel_impl.py"]}}]
        summary = run_search(spec, output)
        self.assertEqual(summary["selected"], "patched")

    def test_source_edit_action_uses_its_executable_patch(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        (root / ".gitignore").write_text("evidence/\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base"], cwd=root, check=True)
        patch = root.parent / f"source-edit-{root.name}.patch"
        patch.write_text(
            "diff --git a/kernel_impl.py b/kernel_impl.py\n"
            "index 5d1c3e0..8e0e2c0 100644\n"
            "--- a/kernel_impl.py\n"
            "+++ b/kernel_impl.py\n"
            "@@ -1 +1 @@\n"
            "-VALUE = 10\n"
            "+VALUE = 5\n",
            encoding="utf-8",
        )
        spec = self._spec(root, root.parent / f"run-{root.name}")
        spec["candidates"] = [{"name": "source-edit", "action": {"type": "source_edit", "file": "kernel_impl.py", "patch": str(patch)}}]
        summary = run_search(spec, root.parent / f"run-{root.name}")
        self.assertEqual(summary["selected"], "source-edit")

    def test_recipe_action_generates_source_from_parameters(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        (root / "kernel_impl.py").write_text("VALUE = 10\nVALUE_RESULT = VALUE\n", encoding="utf-8")
        output = root.parent / f"run-{root.name}"
        py = sys.executable
        command = [
            py,
            "-c",
            "import json, pathlib; namespace={}; exec(pathlib.Path('kernel_impl.py').read_text(), namespace); value=float(namespace['VALUE_RESULT']); p=pathlib.Path('evidence/benchmark.json'); p.parent.mkdir(exist_ok=True); json.dump({'passed': True, 'median_us': value}, p.open('w'))",
        ]
        spec = {
            "schema_version": 1,
            "kind": "pypto-operator-tuning",
            "source_root": str(root),
            "allowed_files": ["kernel_impl.py"],
            "strategy": {"id": "recipe_insert", "intent": "generate a parameterized source block"},
            "baseline": {"steps": [{"name": "benchmark", "command": command, "result_file": "evidence/benchmark.json"}]},
            "candidate_steps": [{"name": "benchmark", "command": command, "result_file": "evidence/benchmark.json"}],
            "metric": {"step": "benchmark", "path": "median_us", "direction": "lower", "min_gain_pct": 0},
            "candidates": [{
                "name": "generated",
                "action": {
                    "type": "recipe",
                    "recipe_id": "insert_python_block",
                    "file": "kernel_impl.py",
                    "parameters": {
                        "anchor": "VALUE_RESULT = VALUE",
                        "operations": [{"op": "assign", "name": "VALUE_RESULT", "expr": "5"}],
                    },
                },
            }],
        }
        summary = run_search(spec, output)
        self.assertEqual(summary["selected"], "generated")
        candidate = json.loads((output / "trajectory.json").read_text(encoding="utf-8"))["rounds"][0]["candidates"][0]
        self.assertEqual(candidate["action"]["type"], "recipe")
        self.assertIn("VALUE_RESULT = 5", (output / "iteration-01" / "selected" / "kernel_impl.py").read_text(encoding="utf-8"))

    def test_measurement_records_median_variance_and_samples(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        spec = self._spec(root, output)
        spec["measurement"] = {"warmup": 1, "rounds": 5, "statistic": "median"}
        spec["metric"]["max_relative_spread"] = 0
        summary = run_search(spec, output)
        self.assertEqual(summary["selected"], "faster")
        candidate = next(item for item in summary["rounds"][0]["candidates"] if item["name"] == "faster")
        stats = candidate["steps"][0]["result"]["measurement_statistics"]
        self.assertEqual(stats["sample_count"], 5)
        self.assertEqual(stats["median"], 5.0)
        self.assertEqual(stats["variance"], 0.0)
        self.assertEqual(candidate["gate"]["worst_regression_pct"], -50.0)

    def test_hard_admission_gate_and_heldout_task_set(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "source"
        heldout = root / "heldout"
        source.mkdir()
        heldout.mkdir()
        for directory in (source, heldout):
            (directory / "kernel_impl.py").write_text("VALUE = 10\n", encoding="utf-8")
        py = sys.executable
        compile_command = [py, "-m", "py_compile", "kernel_impl.py"]
        result_command = [
            py, "-c",
            "import json, pathlib; p=pathlib.Path('evidence/result.json'); p.parent.mkdir(exist_ok=True); v=float(pathlib.Path('kernel_impl.py').read_text().split('=')[1]); json.dump({'passed': True, 'median_us': v}, p.open('w'))",
        ]
        checks = [
            {"name": "compile", "command": compile_command},
            {"name": "correctness", "command": result_command, "result_file": "evidence/result.json"},
            {"name": "benchmark", "command": result_command, "result_file": "evidence/result.json"},
        ]
        output = root / "run"
        spec = {
            "schema_version": 1,
            "kind": "pypto-operator-tuning",
            "source_root": str(source),
            "allowed_files": ["kernel_impl.py"],
            "baseline": {"steps": checks},
            "candidate_steps": checks,
            "replay_steps": checks,
            "metric": {"step": "benchmark", "path": "median_us", "direction": "lower", "min_gain_pct": 0, "correctness_steps": ["correctness"]},
            "admission": {"require_compile": True, "require_correctness": True, "require_independent_replay": True, "require_heldout": True},
            "heldout_tasks": [{
                "name": "heldout-shape-1",
                "source_root": str(heldout),
                "allowed_files": ["kernel_impl.py"],
                "baseline": {"steps": checks},
                "candidate_steps": checks,
                "metric": {"step": "benchmark", "path": "median_us", "direction": "lower", "min_gain_pct": 0, "correctness_steps": ["correctness"]},
            }],
            "candidates": [{
                "name": "candidate",
                "action": {"type": "source_replace", "file": "kernel_impl.py", "replacements": [{"old": "VALUE = 10", "new": "VALUE = 5"}]},
            }],
        }
        summary = run_search(spec, output)
        self.assertEqual(summary["selected"], "candidate")
        round_record = summary["rounds"][0]
        candidate = round_record["candidates"][0]
        self.assertTrue(candidate["hard_gate"]["passed"])
        self.assertTrue(candidate["hard_gate"]["source_compile"])
        self.assertTrue(candidate["hard_gate"]["numeric_correctness"])
        self.assertTrue(candidate["hard_gate"]["heldout"])
        self.assertEqual(candidate["heldout"][0]["name"], "heldout-shape-1")

    def test_group_recipe_emits_requested_size_and_row_threshold(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "model.py"
        source.write_text(
            "def build(rank_count, heads=8, width=4):\n"
            "    def inner(rows, live, projection, context, gated):\n"
            "        for task in pl.spmd(rows * heads, name_hint=\"head_work\"):\n"
            "            row = task // heads\n"
            "            head = task % heads\n"
            "            col = head * width\n"
            "            if row < live:\n"
            "                data = pl.cast(context[task : task + 1, :], target_type=pl.FP32)\n"
            "                start = 2 * col + width\n"
            "                gate = pl.cast(projection[row : row + 1, start : start + width], target_type=pl.FP32)\n"
            "                den = pl.add(pl.exp(pl.minimum(pl.neg(gate), 80.0)), 1.0)\n"
            "                recip = pl.recip(den)\n"
            "                sigmoid = pl.mul(recip, pl.add(pl.neg(pl.mul(den, recip)), 2.0))\n"
            "                rounded = sigmoid\n"
            "                result = pl.cast(pl.mul(data, rounded), target_type=pl.BF16, mode=\"rint\")\n"
            "            else:\n"
            "                result = pl.full([1, width], value=0.0, dtype=pl.BF16)\n"
            "            gated[row : row + 1, col : col + width] = result\n"
            "    return inner\n",
            encoding="utf-8",
        )
        materialize_recipe(root, {"type": "recipe", "recipe_id": "group_independent_head_work", "file": "model.py", "parameters": {"group_size": 2, "rows_threshold": 1024}}, ["model.py"])
        generated = source.read_text(encoding="utf-8")
        self.assertIn("rows > 1024", generated)
        self.assertIn("[2, width]", generated)
        self.assertIn("rows * (heads // 2)", generated)

    def test_patch_file_cannot_modify_a_file_outside_allowed_files(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        (root / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
        (root / ".gitignore").write_text("evidence/\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "."], cwd=root, check=True)
        subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "base"], cwd=root, check=True)
        patch = root.parent / f"outside-{root.name}.patch"
        patch.write_text(
            "diff --git a/other.py b/other.py\n"
            "index 8a4c6e5..f8f6c31 100644\n"
            "--- a/other.py\n"
            "+++ b/other.py\n"
            "@@ -1 +1 @@\n"
            "-OTHER = 1\n"
            "+OTHER = 2\n",
            encoding="utf-8",
        )
        spec = self._spec(root, root.parent / f"run-{root.name}")
        spec["candidates"] = [{"name": "bad-patch", "action": {"type": "patch_file", "patch": str(patch)}}]
        with self.assertRaises(PyPTOHLFailure):
            run_search(spec, root.parent / f"run-{root.name}")

    def test_action_cannot_modify_outside_allowed_files(self):
        temporary, root = self._workspace()
        self.addCleanup(temporary.cleanup)
        output = root.parent / f"run-{root.name}"
        spec = self._spec(root, output)
        spec["candidates"] = [{"name": "bad", "action": {"type": "source_replace", "file": "other.py", "replacements": [{"old": "VALUE = 10", "new": "VALUE = 5"}]}}]
        with self.assertRaises(PyPTOHLFailure):
            run_search(spec, output)

    def test_group_independent_head_recipe_discovers_and_materializes_loop(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "model.py"
        source.write_text(
            "def build(rank_count, heads=8, width=4):\n"
            "    def inner(rows, live, projection, context, gated):\n"
            "        for task in pl.spmd(rows * heads, name_hint=\"head_work\"):\n"
            "            row = task // heads\n"
            "            head = task % heads\n"
            "            col = head * width\n"
            "            if row < live:\n"
            "                data = pl.cast(context[task : task + 1, :], target_type=pl.FP32)\n"
            "                start = 2 * col + width\n"
            "                gate = pl.cast(projection[row : row + 1, start : start + width], target_type=pl.FP32)\n"
            "                den = pl.add(pl.exp(pl.minimum(pl.neg(gate), 80.0)), 1.0)\n"
            "                recip = pl.recip(den)\n"
            "                sigmoid = pl.mul(recip, pl.add(pl.neg(pl.mul(den, recip)), 2.0))\n"
            "                rounded = pl.cast(pl.cast(sigmoid, target_type=pl.BF16, mode=\"rint\"), target_type=pl.FP32)\n"
            "                result = pl.cast(pl.mul(data, rounded), target_type=pl.BF16, mode=\"rint\")\n"
            "            else:\n"
            "                result = pl.full([1, width], value=0.0, dtype=pl.BF16)\n"
            "            gated[row : row + 1, col : col + width] = result\n"
            "    return inner\n",
            encoding="utf-8",
        )
        materialize_recipe(
            root,
            {"type": "recipe", "recipe_id": "group_independent_head_work", "file": "model.py", "parameters": {}},
            ["model.py"],
        )
        generated = source.read_text(encoding="utf-8")
        compile(generated, str(source), "exec")
        self.assertIn("group_independent_head_work", generated)
        self.assertIn("group_independent_heads=True", generated)
        self.assertIn("else:\n            for task in pl.spmd(rows * heads", generated)

    def test_group_recipe_preserves_target_dtype_contract(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "model.py"
        source.write_text(
            "def build(rank_count, heads=8, width=4):\n"
            "    def inner(rows, live, projection, context, gated):\n"
            "        for task in pl.spmd(rows * heads, name_hint=\"head_work\"):\n"
            "            row = task // heads\n"
            "            head = task % heads\n"
            "            col = head * width\n"
            "            if row < live:\n"
            "                data = pl.cast(context[task : task + 1, :], target_type=pl.FP16)\n"
            "                start = 2 * col + width\n"
            "                gate = pl.cast(projection[row : row + 1, start : start + width], target_type=pl.FP16)\n"
            "                den = pl.add(pl.exp(pl.minimum(pl.neg(gate), 80.0)), 1.0)\n"
            "                recip = pl.recip(den)\n"
            "                sigmoid = pl.mul(recip, pl.add(pl.neg(pl.mul(den, recip)), 2.0))\n"
            "                rounded = sigmoid\n"
            "                result = pl.cast(pl.mul(data, rounded), target_type=pl.BF16, mode=\"rint\")\n"
            "            else:\n"
            "                result = pl.full([1, width], value=0.0, dtype=pl.BF16)\n"
            "            gated[row : row + 1, col : col + width] = result\n"
            "    return inner\n",
            encoding="utf-8",
        )
        materialize_recipe(
            root,
            {"type": "recipe", "recipe_id": "group_independent_head_work", "file": "model.py", "parameters": {}},
            ["model.py"],
        )
        generated = source.read_text(encoding="utf-8")
        self.assertIn("target_type=pl.FP16", generated)
        self.assertIn("rounded = sigmoid", generated)
        self.assertIn("pl.tile.full([heads, width]", generated)
