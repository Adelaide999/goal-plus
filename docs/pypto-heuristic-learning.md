# PyPTO 算子生成与调优模块

`pypto-tune` 把 HL 经验接入一个可执行的 PyPTO 搜索循环。它把已知可运行的源代码作为第 0 轮 parent，在隔离 workspace 中生成候选，按任务自己的命令完成编译、正确性和性能验收，选择通过门禁且性能最好的候选，并把该候选的完整源代码快照作为下一轮 parent。规则记忆只作为候选生成器的辅助输入。

## 调优合同

合同至少包含以下字段。

```json
{
  "schema_version": 1,
  "kind": "pypto-operator-tuning",
  "source_root": "/path/to/pypto-lib",
  "source_revision": "<full commit SHA>",
  "allowed_files": ["models/example/operator.py"],
  "memory": "/path/to/heuristic-memory.json",
  "iterations": 3,
  "strategy": {"id": "full_k_reuse", "intent": "reuse the shared GEMM K dimension"},
  "baseline": {"steps": []},
  "candidate_steps": [],
  "metric": {"step": "benchmark", "path": "effective_us_median", "direction": "lower", "min_gain_pct": 0},
  "candidates": [],
  "promotion_mode": "artifact_only"
}
```

`baseline.steps` 和 `candidate_steps` 使用任务官方入口。编译、golden、设备 benchmark 和结果 JSON 都由任务自己定义，模块不会修改 reference、golden、输入或计时口径。

可选的 `replay_steps` 会在独立的候选副本中再次执行。候选只有在第一次门禁和独立 replay 都通过后，才会成为下一轮 parent。

## 候选晋级门禁

需要把某些步骤变成硬门禁时，在合同中声明 `admission`。策略分数只用于安排尝试顺序，不参与最终晋级。

```json
{
  "admission": {
    "require_compile": true,
    "compile_steps": ["compile"],
    "require_correctness": true,
    "correctness_steps": ["correctness"],
    "require_independent_replay": true,
    "require_live_npu": true,
    "require_heldout": true
  }
}
```

声明 `live_npu` 且 `required` 为 true 时，设备回执会自动成为硬门禁。声明 `replay_steps` 或 `heldout_tasks` 后，默认也会要求它们通过。每轮 `feedback.json` 和 `strategy.json` 都会写出 `hard_gate`，它列出编译、数值正确性、性能、真卡、独立回放和留出任务的状态。

## 稳定测量

`measurement` 把同一基线和候选放在相同的 warmup、重复次数和统计口径下。结果 JSON 中 metric 对应的数值会按中位数聚合，并记录样本、方差、最大值、最小值、相对离散度和成对测量的最差回归。

```json
{
  "measurement": {"warmup": 2, "rounds": 7, "statistic": "median"},
  "metric": {
    "step": "benchmark",
    "path": "latency_ms",
    "direction": "lower",
    "min_gain_pct": 1,
    "max_relative_spread": 0.15
  }
}
```

`max_relative_spread` 同时约束 baseline 和 candidate。超过阈值的结果会被拒绝，不会被单次最好成绩掩盖。

## 分组版本

`group_independent_head_work` recipe 支持 `group_size` 和 `rows_threshold`。策略可以一次展开 2、4、8 head 三个候选，只在 rows 超过阈值且 head 数能整除 group size 时进入分组路径，其他情况保留原始循环作为回退。

```json
{
  "recipe_space": [{
    "name": "qsa-group",
    "strategy_id": "portable:independent-head-grouping",
    "recipe_id": "group_independent_head_work",
    "file": "serving/model.py",
    "variants": {"parameter": "group_size", "values": [2, 4, 8]},
    "parameters": {"rows_threshold": 1024}
  }]
}
```

这会生成 `qsa-group-g2`、`qsa-group-g4` 和 `qsa-group-g8` 三个独立候选，每个候选都有自己的 patch、门禁记录和回放结果。

## 留出任务集和失败卡

`heldout_tasks` 是与搜索任务分开的 shape、batch 或序列长度集合。候选会在主任务门禁通过后复制到每个留出任务上重新执行，任何一个必需留出任务失败都会阻止晋级。

```json
{
  "heldout_tasks": [
    "/path/to/heldout-8k.json",
    {"task": "/path/to/heldout-32k.json", "name": "long-context"}
  ]
}
```

失败候选会写成 `failure_cards`，包含失败门禁、动作、候选假设和可迁移的失败教训。后续构建 Bot 时，这些卡会进入策略库并保持 `blocked` 状态，policy 默认不会再次晋级它们。

## 真卡验证

任务可以显式声明 `live_npu`，在本地编译和 correctness 门禁通过后，把基线和候选分别复制到独立目录，执行任务提供的真实设备命令。命令可以直接调用本机 NPU，也可以调用会等待终态的 `task-submit --device auto`。每条 live step 必须把结果 JSON 写回 `result_file`，并且包含 `executed_on_npu: true` 和与合同一致的 `hardware`。这样 host proxy、静态计数或未等待完成的 task ID 不会被当成真卡证据。

```json
{
  "live_npu": {
    "hardware": "ascend-npu",
    "receipt_steps": ["benchmark"],
    "baseline": {
      "steps": [
        {
          "name": "benchmark",
          "command": "task-submit --device auto --max-time 1800 --env PYPTO_SOURCE_ROOT=\"$PYPTO_HL_LIVE_SOURCE_ROOT\" 'python run_qsa_ab.py --role baseline --result evidence/live.json'",
          "result_file": "evidence/live.json"
        }
      ]
    },
    "candidate": {
      "steps": [
        {
          "name": "benchmark",
          "command": "task-submit --device auto --max-time 1800 --env PYPTO_SOURCE_ROOT=\"$PYPTO_HL_LIVE_SOURCE_ROOT\" 'python run_qsa_ab.py --role candidate --result evidence/live.json'",
          "result_file": "evidence/live.json"
        }
      ]
    },
    "metric": {
      "step": "benchmark",
      "path": "latency_ms",
      "direction": "lower",
      "min_gain_pct": 1
    }
  }
}
```

`run_qsa_ab.py` 需要等待设备任务完成，并将 `passed`、性能值、`executed_on_npu`、`hardware` 和可追溯的 task ID 写入结果。真卡步骤失败时，候选不会被选中，轨迹会记录 `live_npu_failed`、任务日志和设备回执。真卡验证不会自动把代码写回原始 source workspace。

候选可以使用 `source_replace`、`source_edit`、固定 patch 或结构化 `recipe`。`source_edit` 是现有动作合同的兼容格式，必须同时提供可执行的 patch，文字版 `edits` 只作为审查说明。`recipe` 由内置 codegen 根据当前 parent 和参数生成源码，因此任务不需要携带预先生成的 patch。

```json
{
  "name": "full_k_reuse",
  "action": {
    "type": "patch_file",
    "patch": "docs/patches/1114-decode-shared-full-k.patch",
    "allowed_files": ["models/deepseek_v4_1_flash_a3/decode_moe.py"]
  }
}
```

需要 coding agent 或模型生成候选时，合同可以提供 `generator`。生成器在 `PYPTO_HL_PARENT_DIR` 中读取当前 parent，在 `PYPTO_HL_CANDIDATE_OUTPUT` 写入候选数组。它还可以读取以下上下文。

- `PYPTO_HL_PARENT_MANIFEST` 指向本轮 parent 的源代码哈希和来源版本。
- `PYPTO_HL_FEEDBACK_PATH` 指向上一轮的结构化反馈，第一轮为空字符串。
- `PYPTO_HL_MEMORY_PATH` 指向可选的历史 heuristic 记忆。
- `PYPTO_HL_ITERATION` 表示当前轮次。

候选生成器可以替换为 Codex、其他模型或确定性搜索程序，评测和 promotion 逻辑保持一致。生成器输出的候选需要通过 `source_replace`、`patch_file` 或 `recipe` 明确描述代码修改，因此每个候选都能保存为可审查的源代码快照。

内置 recipe 也会先生成当前候选的源码快照，再由同一套门禁评测。当前提供 `insert_python_block`、`bounded_visible_width` 和 `group_independent_head_work` 三个确定性 recipe，后续可以把更多历史 patch 提炼成参数化 recipe。

## 执行

```bash
python3 playground pypto-tune \
  --spec /path/to/pypto-tuning.json \
  --output /path/to/hl-run
```

仓库里有一条具体的 Indexer 合同示例，见
[`tasks/indexer-dynamic-score-width.json`](../tasks/indexer-dynamic-score-width.json)
和对应的 [优化说明](indexer-dynamic-score-width.md)。
同一案例的 recipe 版本见
[`tasks/indexer-dynamic-score-width-recipe.json`](../tasks/indexer-dynamic-score-width-recipe.json)。它不携带固定 patch，而是声明 `bounded_visible_width` 的参数和源码重写位置。

输出目录包含 `trajectory.json`、`strategy.json`、每轮的 `parent.json` 和 `feedback.json`、每个候选的 stdout/stderr、结果 JSON、完整的 `selected/` 源代码快照和 patch。`trajectory.json` 记录 `parent_id`、候选来源哈希、评测门禁、独立 replay 和 selected source，因此可以追溯每轮代码继承关系。`feedback.json` 是下一轮生成器可以读取的结构化反馈。

默认 `artifact_only`，source workspace 保持不变。只有任务合同、来源版本、正确性、性能和回滚条件都明确后，才应由上层流程决定是否应用选中的 patch。没有选出候选的轮次会立即停止，后续轮次不会复用上一轮的 selected 路径。

## 迁移到其他模型

迁移包应将策略意图、适用条件、代码变换、参数推导、正确性约束、性能指标和失败边界放在一起。模型路径、函数名、shape、拓扑和命令属于 adapter，需要在目标模型上重新绑定和复验。历史收益只能用于候选排序，不能直接作为目标模型的性能结论。
