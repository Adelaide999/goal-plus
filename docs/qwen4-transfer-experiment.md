# Qwen4 QSA 跨模型迁移实验与交付差距

## 结论先行

当前 DeepSeek Indexer 的验证使用的是现有 Indexer 源码和历史上已经验证过的优化策略。它验证的是经验卡能否被策略层匹配、候选能否被物化、源码能否通过门禁，以及结果能否在独立 workspace 中复现。它没有证明 Bot 已经从零发现了一个此前没有出现过的算子算法。

本轮新增了一个 Qwen4-35B-A3B 的 QSA 实验。QSA 是 Qwen4 代码中的真实算子，候选是历史 Qwen4 实卡记录中已经出现过的“按 8 个 query head 合并输出门控”。Bot 从 Qwen4 策略卡中选出该候选，在一份干净的 QSA 源码副本上生成修改，随后完成编译、静态正确性、性能代理和独立 replay。

## 本轮具体验证

| 项目 | 结果 |
| --- | --- |
| 算子 | Qwen4-35B-A3B QSA 分页注意力中的输出门控 |
| 基线 | 逐 head 执行输出门控 |
| 候选 | 将 8 个 query head 的门控数据合并处理，保留 BF16 舍入、输出布局和原始路径 |
| 源码修改 | 仅修改 `serving/model.py`，使用任务声明的 source replacement |
| 编译 | `serving/model.py` 和 `serving/synchronous.py` 通过 `py_compile` |
| 正确性门禁 | QSA builder、分页注意力、分组参数、8-head 数据加载、分组写回检查通过 |
| 代理性能 | `output_gate_dispatch_tasks` 从 20480 降到 2560，下降 87.5% |
| 独立 replay | 编译、正确性、代理性能三步再次通过 |
| 真实 NPU 计时 | 本轮没有新增，仍标记为 `NPU timing pending` |

任务合同现在支持可选的 `live_npu` 阶段。它会在本地门禁通过后分别执行基线和候选的真实设备命令，并要求结果包含 `executed_on_npu: true` 和硬件型号回执。本轮先用独立 227 A/B 脚本验证这条能力，Qwen4 Bot 的原始任务合同仍保留 `artifact_only`，真卡结果单独归档。

## 227 真卡 A/B

随后在 `1.95.79.227` 的 Ascend A3 设备 4、5 上，用同一组四个 QSA probe fixture 顺序测了 baseline 和 candidate。baseline 任务为 `task_20261229_102556_367885917890`，candidate 任务为 `task_20261229_102908_376113418227`。

| 项目 | baseline | candidate |
| --- | ---: | ---: |
| QSA fixture 中位耗时 | 4.0259 ms | 3.4316 ms |
| 最大输出绝对误差 | 0.0078125 | 0.0078125 |
| 最大 KV cache 误差 | 0.00048828125 | 0.00048828125 |
| 设备 | 4、5 | 4、5 |

candidate 的独立 QSA probe 相对 baseline 下降约 14.76%。这是真实设备上的 QSA 独立收益，仍然不代表 Qwen4 整模收益。第一次 candidate 真卡编译发现了分组分支的 shape 不一致，修正为先生成 `[heads, width]` 的 `grouped`，再 reshape 成 `[1, q_channels]` 后才通过编译和数值校验。baseline 和 candidate 还共同应用了当前 PyPTO/CANN 版本需要的 dtype 兼容调整，这部分不计入候选收益。

设备回执保存在 [baseline-live.json](../../output/heuristic-learning/qwen4-qsa-live-227/baseline-live.json)、[candidate-live.json](../../output/heuristic-learning/qwen4-qsa-live-227/candidate-live.json) 和 [summary.json](../../output/heuristic-learning/qwen4-qsa-live-227/summary.json)。

这里的 87.5% 是门控派发次数的确定性代理值。它表示候选在结构上把每行 8 次 head 级派发压缩为 1 次分组派发，不等于 QSA 延迟下降 87.5%，更不等于整模延迟下降 87.5%。

## Qwen4 候选是否是新的

这个候选不是 Bot 自己从空白源码中发明的新算法。它来自 Qwen4 已有的真实实验记录，记录中三档 QSA 独立测量为：

| 输入 token | 逐 head QSA | 合并输出门控 | QSA 降幅 |
| ---: | ---: | ---: | ---: |
| 128 | 27.490 ms | 24.556 ms | 10.7% |
| 512 | 88.054 ms | 77.092 ms | 12.4% |
| 1,920 | 519.395 ms | 466.692 ms | 10.1% |

这些数据来自 Qwen4 的历史 227 实卡报告，并且在混合批次、前缀、槽位复用和 2,048 token 边界上做过逐位 logits 校验。整模收益并不稳定。叠加其他 query 分组后，128 token 整模 prefill 下降约 5.5%，512 token 上升约 4.4%，1,920 token 基本持平。因此当前实验应理解为“把已知 Qwen4 候选交给 Bot 重新生成并复验”，不是“Bot 独立发现了新 Qwen4 算子”。

## 当前系统的实际价值

现在已经具备一条可运行的经验迁移链路：

1. 从 rollout 和历史实卡实验提取带状态的策略卡，保留适用条件、正确性边界、收益、失败原因和回退条件。
2. 策略表根据目标模型和任务范围筛选候选。
3. recipe 或 source replacement 将候选物化成源码 patch。
4. 编译和正确性门禁先拦截错误候选。
5. 代理性能门禁对候选排序。
6. 独立 replay 在隔离 workspace 中重复执行，生成可审查的 patch、日志和结果。

这已经能把“人工总结过的优化经验”变成另一个模型任务可以消费的工程资产。DeepSeek Indexer 和 Qwen4 QSA 都走通了同一套选择、生成、验证、回放接口，说明目前的策略层具备初步跨模型迁移能力。

## 和最终目标的距离

如果最终目标是“给一个新的算子或模型，Bot 自己提出全新的 PyPTO 代码，自动上 227 真卡验证，选出整模更快的版本，并且之后不需要人工介入”，目前还没有达到。

主要差距有五项：

- **候选发现仍依赖人工定义的 recipe 或变换。** Bot 目前能从策略库选择已知变换，也能按任务合同展开参数。它还不能可靠地扫描任意 PyPTO 源码，自主提出没有现成 recipe 的新算法。
- **源码适配器数量有限。** 本轮 Qwen4 候选用了专门的 source replacement 和 QSA 静态门禁。换一个算子，仍需要补充锚点、参数模板和验证器。
- **本地性能指标还是代理。** Indexer 的 50% panel-work proxy 和 Qwen4 的 87.5% dispatch proxy 都没有替代设备计时。要交付，必须在目标 227 卡上做配对 A/B、重复测量和回退判断。
- **算子收益不等于整模收益。** Qwen4 历史数据已经显示 QSA 独立收益会被其他层的主机派发、MoE、GDN、TP 和服务开销抵消。当前 Qwen4 PyPTO 的整模端到端验收仍未达到 vLLM Ascend 的 1.0 倍门槛，部分回放中 decode 仍明显更慢。
- **生产化闭环还缺少持续反馈。** 还需要把真卡结果、失败候选、形状覆盖、版本回归和整模评分持续写回策略库，形成跨任务的淘汰和复用机制。

按两种交付定义估计当前进度：

| 交付定义 | 当前完成度判断 |
| --- | --- |
| 经验可复用、候选可生成、能自动编译和回放的研究原型 | 约 70% |
| 新算子自动发现、真卡确认、整模达标、无人值守交付 | 低于 50%，更接近 30%–40% |

这个判断把“已有 Qwen4 历史候选重新跑通”计入迁移能力，把“本轮没有新增 NPU 计时”和“候选不是从零发现”保留为未完成项。

## 交付前必须补的验证

1. 把 Qwen4 候选 patch 放到 227 同卡做至少三档输入、固定 token 历史、ABBA 或 BAAB 交替的真卡 A/B。
2. 先确认 QSA logits、KV cache、混合批次、前缀复制和槽位复用逐位一致，再看 QSA 独立延迟。
3. 将候选接入整模服务，测 TTFT、TPOT、p50、p95、输出匹配和吞吐，确认 QSA 收益没有被其他层抵消。
4. 记录候选在不同输入长度和批次下的收益，必要时做形状条件化的策略，而不是全局启用。
5. 再选择一个没有现成历史 recipe 的 Qwen4 算子，测试 Bot 能否提出新的变换。这个实验才是从“经验迁移”走向“新代码发现”的关键一步。

## DeepSeek-only 适配复测

随后建立了一个独立 workspace，只加载 DeepSeek 历史 memory 和 rollout memory，移除了 Qwen4 资料卡。任务文件也移除了 Qwen4 的具体 `source_replace`，只保留通用的 `group_independent_head_work` recipe。

适配器从源码结构中识别重复的 `rows * heads` 工作循环，生成分组路径并保留原始循环作为回退。策略库中的通用卡由 `shared_key_tile` 和 `packed_request_grouping` 两条 DeepSeek 经验抽象得到。

这次生成的候选通过编译、结构门禁和独立 replay，head 派发代理从 20480 降到 2560。这个结果说明通用适配器已经能把 DeepSeek 的抽象经验落到 Qwen4 源码。验证仍是 host 结构检查和确定性代理，尚未包含 227 真卡计时和 logits 对照。详细记录在 `output/heuristic-learning/qwen4-deepseek-only-adapter-workspace/deepseek-only-adapter-report.md`。

## 可复核文件

- Qwen4 Bot 运行轨迹：`output/heuristic-learning/qwen4-qsa-group-gate-run/trajectory.json`
- Qwen4 任务合同：`infra-goal-plus-20261124/tasks/qwen4-qsa-group-gate.json`
- Qwen4 静态门禁：`infra-goal-plus-20261124/tools/qwen4_qsa_gate.py`
- Qwen4 经验卡：`output/heuristic-learning/qwen4-qsa-memory.json`
- Qwen4 历史实卡报告：`qwen4-35b-a3b-model-generation/evidence/rerun-20261209-2300/qsa-goal-20261210/qsa-goal-report.md`
- DeepSeek Indexer 迁移报告：`infra-goal-plus-20261124/docs/rollout-transfer-and-real-card.md`
