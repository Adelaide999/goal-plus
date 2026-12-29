# PyPTO 优化 Bot 套件

`optimizer-bot` 把 DeepSeek 等历史实验封装成可迁移的算子生成和模型优化 Bot。它保存两种信息。

- `strategy-library.json` 保存可以迁移的优化假设、适用边界、失败经验和验证要求。
- `system-prompt.md` 约束候选生成器先读取 parent、任务合同和反馈，再输出可审查的代码修改。
- `policy.json` 保存普通 Python 可读取的加权策略表，根据任务条件匹配历史经验并统计成功、失败先验。

DeepSeek 的函数名、shape、硬件、路径和 patch 只作为 `source_specific` 参考。新模型必须重新绑定这些字段并独立验证，历史收益不直接作为新任务的结论。

## 构建 Bot

```bash
python playground optimizer-bot build \
  --memory /path/to/deepseek-v41-memory.enriched.json \
  --memory /path/to/human-guidance-summary.json \
  --output /path/to/pypto-optimizer-bot \
  --name deepseek-transfer-bot \
  --generator-command python /path/to/generate_candidates.py
```

`generate_candidates.py` 是候选生成器适配器。它可以调用 DeepSeek、其他 LLM、Codex 或确定性搜索器。Bot 套件不固定模型供应商，也不把模型权重放进套件。

## 运行 Bot

任务合同仍然需要明确 `source_root`、`allowed_files`、`baseline`、`candidate_steps` 和 `metric`。对于新算子生成，`source_root` 可以是包含接口模板和 TODO 的工作区，`allowed_files` 可以包含允许新增的实现文件。

```bash
python playground optimizer-bot run \
  --bot /path/to/pypto-optimizer-bot \
  --task /path/to/new-operator-task.json \
  --output /path/to/bot-run
```

生成器每轮可以从这些环境变量读取上下文。

- `PYPTO_HL_BOT_PROMPT`，Bot 的系统提示。
- `PYPTO_HL_BOT_LIBRARY`，可迁移策略库。
- `PYPTO_HL_PARENT_MANIFEST`，当前源代码 parent 的哈希和版本。
- `PYPTO_HL_FEEDBACK_PATH`，上一轮编译、正确性和性能反馈。
- `PYPTO_HL_CANDIDATE_OUTPUT`，候选 JSON 的输出位置。

没有提供外部 generator 时，Bot 使用 `policy.json` 里的非 NN policy。任务可以提供显式 `mutations`，也可以提供 `recipe_space`。前者直接声明候选动作，后者声明允许尝试的 recipe、目标文件和参数，policy 再用历史策略卡把 `recipe_id` 展开成候选。两种入口都会由内置 recipe generator 生成源码，或执行任务提供的固定变换。

```json
{
  "phase": "decode",
  "target": "shared_gemm",
  "mutations": [
    {
      "name": "reuse-k",
      "strategy_id": "deepseek-history-shared-gemm:shared_expert_full_k_reuse:full_k_reuse",
      "hypothesis": "复用共享 GEMM 的 K 维度",
      "action": {
        "type": "patch_file",
        "patch": "/path/to/reuse-k.patch",
        "allowed_files": ["models/example/operator.py"]
      }
    }
  ]
}
```

`recipe_space` 的最小形式如下。它把“允许尝试的变换”写进任务合同，避免把历史中的文件名和 patch 直接当成新模型的答案。

```json
{
  "recipe_space": [
    {
      "name": "learned-visible-width",
      "strategy_id": "rollout:prefill:indexer:visible-length-pruning",
      "recipe_id": "bounded_visible_width",
      "file": "models/example/operator.py",
      "parameters": {
        "anchor": "width = pl.tensor.dim(output, 1)",
        "threshold": 16384,
        "rounding": 128,
        "minimum": 128,
        "rewrites": []
      }
    }
  ]
}
```

也可以只给一个结构化 recipe，让 Bot 在当前 parent 上生成代码。下面的例子没有携带 patch，生成器根据参数写入源码块。

```json
{
  "name": "dynamic-visible-width",
  "strategy_id": "indexer-dynamic-score-width",
  "action": {
    "type": "recipe",
    "recipe_id": "bounded_visible_width",
    "file": "models/example/operator.py",
    "parameters": {
      "anchor": "width = pl.tensor.dim(output, 1)",
      "width_var": "width",
      "lengths_var": "lengths",
      "token_count_var": "num_tokens",
      "guard_var": "skip_short",
      "derived_var": "score_width",
      "threshold": 16384,
      "rounding": 128,
      "minimum": 128,
      "rewrites": []
    }
  }
}
```

`mutations` 或 `recipe_space` 把“尝试哪种变换”交给 policy。`recipe` 把“如何从当前源码生成这次变换”交给 codegen。两者都不绕过编译、正确性、性能和 replay 门禁。未知的 PyPTO API 仍然需要新的 recipe 实现或外部 generator。

对于重复的 head 工作，可以在一个 recipe 条目中声明版本集合。policy 会展开成多个独立候选，避免只保留一次“全 head 合并”。

```json
{
  "recipe_space": [{
    "name": "qsa-group",
    "recipe_id": "group_independent_head_work",
    "strategy_id": "portable:independent-head-grouping",
    "file": "serving/model.py",
    "variants": {"parameter": "group_size", "values": [2, 4, 8]},
    "parameters": {"rows_threshold": 1024}
  }]
}
```

输出的候选名会带有 `-g2`、`-g4`、`-g8` 后缀。`rows_threshold` 和 head 可整除条件由 codegen 写入源代码，阈值以下回退到原始实现。

Bot 输出的候选必须经过编译、数值正确性、性能和独立 replay。选中的完整源代码放在每轮的 `selected/`，最终运行时直接使用这份代码，不需要 LLM。

可以用 `admission` 明确要求这些条件都是晋级硬门禁。策略分数只用于排序尝试顺序，不作为最终验收依据。重复测量可用 `measurement` 固定 warmup、轮数和中位数统计，并用 `metric.max_relative_spread` 拒绝不稳定样本。`heldout_tasks` 会在主任务之后运行留出集合，失败结果写入 `failure_cards`，并在下一次构建 Bot 时作为默认阻断的负面经验。

如果要把候选送上真实 Ascend 卡，任务合同可以增加 `live_npu`。它会在本地门禁通过后，分别对 baseline 和 candidate 执行合同里的设备命令，并比较设备返回的结果。每个指定的 `receipt_steps` 结果必须带有 `executed_on_npu: true` 和匹配的 `hardware`，否则只会记录为失败，不会把 host proxy 当成真卡收益。设备命令需要自己等待 `task-submit` 的终态，并把性能 JSON 写到 `result_file`。

```json
{
  "live_npu": {
    "hardware": "ascend-npu",
    "receipt_steps": ["benchmark"],
    "baseline": {"steps": [{"name": "benchmark", "command": "...", "result_file": "evidence/live.json"}]},
    "candidate": {"steps": [{"name": "benchmark", "command": "...", "result_file": "evidence/live.json"}]},
    "metric": {"step": "benchmark", "path": "latency_ms", "direction": "lower", "min_gain_pct": 1}
  }
}
```

## 能力边界

这个套件已经实现了 Bot 包格式、经验迁移、非 NN policy、候选生成器接口、源代码 parent 继承和评测选择流程。目标模型必须提供可执行的编译、golden/correctness 和 benchmark 入口。对于没有现成 mutation 的全新算法，仍然需要先编写对应的 PyPTO 变换原语，policy 不会凭空猜测 API。
