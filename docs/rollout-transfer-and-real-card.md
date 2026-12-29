# Rollout 经验迁移与实卡证据

这份记录把 DeepSeek V4.1 Flash A3 的优化 rollout 转成了可供 PyPTO Optimizer Bot 使用的策略卡。策略卡保存的是优化假设、适用条件、测量结果、正确性边界和回退条件。源码修改仍然必须绑定到当前任务声明的文件、锚点和参数。

## 输入和溯源

- 原始 rollout 文件是 `C:\Users\A\Downloads\rollout-2026-11-27T10-15-44-01a20767-fa42-74a0-b51f-f7d3b4183196_01a21ac9-84be-7b23-9c76-057fae762833.jsonl`。
- 文件 SHA256 是 `F7C48CB774DD4502D6655CD463CFB4258D797E718D9702BCC89FD329735B94A4`。
- 解析结果包含 54,589 条 JSONL 记录、825 条消息和 6,203 次工具调用。解析后的消息和调用记录保存在 `output/rollout-2026-11-27-extracted.messages.txt` 和 `output/rollout-2026-11-27-extracted.calls.txt`。
- rollout 经验卡保存在 `output/heuristic-learning/rollout-2026-11-27-optimization-memory.json`。它包含 8 条规则，其中 6 条是已验证规则，1 条是候选规则，1 条是被阻断规则。

## 已迁移的实卡经验

rollout 记录的是 Ascend 910 A3 的 227 节点和 9 号卡上的真实测量。可迁移的部分已经进入策略库。

| 规则 | rollout 证据 | 策略状态 | 可运行的 recipe |
| --- | --- | --- | --- |
| 1K TopK 短叶 | 1K TopK 从 114.6 us 降到 87.0 us，4K 和 8K 保持正确但没有收益 | verified_rule，形状受限 | `bounded_topk_leaf`，需要专用适配器 |
| 四 query 共享 key tile | 4K C1A 约降 1.72%，1M Q128 从 109.76 ms 降到 89.94 ms | verified_rule | `shared_key_tile`，需要专用适配器 |
| 可见长度裁剪 | 1M 预留空间但可见 1K 时从 66.8629 ms 降到 0.2116 ms | verified_rule | `bounded_visible_width`，当前已实现 |
| 32K 分段流水 | 记录了分段、重叠和 TopK 合并的验证条件 | verified_rule | `banded_topk_pipeline`，需要专用适配器 |
| packed request 分组 | B16 和 B32 空历史 C1A 分别从 4.347 ms 降到 1.248 ms、5.219 ms 降到 1.523 ms | verified_rule | `packed_request_grouping`，需要专用适配器 |
| 有序 K16 Cube 投影 | 投影从 3.229 ms 降到 0.501 ms，B1 8K C1A 从 10.492 ms 降到 7.138 ms | verified_rule | `ordered_k16_projection`，需要专用适配器 |
| 选择性 fusion query decode | 9 组精度通过，但 ABBA 全部变慢，1.30x 目标没有达到 | blocked | 不允许自动选择 |
| history length schedule | 只覆盖部分历史长度形状，尚未证明普适收益 | candidate_rule | `history_length_schedule`，需要额外实卡验证 |

另外，rollout 记录了一个重要的失败链。BF16 head-weight 累加顺序造成基线与 golden 不一致，改成有序 FP32 后精度恢复，但投影开销上升。之后 K16 Cube 版本才同时恢复精度并降低投影成本。这个先正确性、再性能的顺序已经保留在 Bot 的门禁中。

## 策略包的变化

`optimizer_bot._rule_card` 现在保留每条规则的 `recipe` 和 `portable_transform`。`train_policy` 将它们放进非神经策略表。任务可以声明 `recipe_space`，由策略表按照 `recipe_id` 和可选 `strategy_id` 展开成候选。策略不会猜测任意 PyPTO API，也不会自行猜测源码文件。

原来的显式 `mutations` 入口继续可用。`recipe_space` 适合表示一组允许尝试的结构化变换，具体锚点、重写次数、参数和文件仍由任务合同提供。

## 回放结果

新任务 `tasks/indexer-dynamic-score-width-recipe-space.json` 删除了显式 `mutations`，只声明了 `bounded_visible_width` 的 recipe space。Bot 从合并后的 27 张策略卡中自动匹配 `rollout:prefill:indexer:visible-length-pruning`，生成 `dynamic-score-width` 候选。

回放目录是 `output/heuristic-learning/indexer-dynamic-score-width-recipe-space-run-4`。

- 编译通过。
- 动态宽度、predecode scratch 边界、fallback score 边界和因果 TopK 正确性全部通过。
- 独立 replay 的三步全部通过。
- 当前 host gate 的确定性工作量代理从 2048 降到 1024，下降 50%。
- 回放结果标记为 `artifact_only`，只生成并选择 patch，不直接修改 source root。

## 证据边界

这次回放证明了“从 rollout 经验卡到候选生成、代码物化、验证和独立 replay”的链路已经可运行。50% 是确定性 panel-work proxy 的结果，gate 明确写着 `NPU timing pending`，因此不能把它表述成新的 NPU 实测加速。

本轮尝试连接 `1.95.79.227` 做新的 live NPU job 时连接超时，所以本轮没有新增实卡测量。真实卡数据来自 rollout 和已归档的实卡报告，包括 `output/ds41-indexer-fusion-1129/report.md`、`output/ds41-indexer-lengths-1130/report.md` 和 `output/ds41-indexer-8k-matrix`。这些报告中的失败候选也一并保留，避免策略库只记住成功案例。

当前只有 `bounded_visible_width` 有内置 codegen 适配器。其余规则已经作为带证据的策略卡进入库，但在专用适配器和新的 shape 级实卡验证完成前，不会被自动物化或自动晋级。
