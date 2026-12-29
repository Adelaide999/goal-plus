# Indexer 动态因果宽度优化

这个候选针对 DeepSeek V4.1 Flash A3 的 C2A Indexer。原实现把 score 输出的 page-table capacity 作为 score panel 上限。一个 batch 里只有部分 history 可见时，score 和 FP4 key predecode 仍会遍历未使用的尾部 panel。

候选在 `decode_indexer.py` 中计算本批请求的最长可见 history，把它向上取整到 128 key 的 page 边界，作为 `score_width` 传给以下路径：

- `_index_scores` 的 panel 循环、有效列宽和长度裁剪
- FP4 key predecode scratch 的分配和 panel 数
- 非 predecode fallback score 路径

输出 tensor 的完整容量和下游 ABI 保持不变。TopK 只消费最长可见 history，因此尾部没有被 score 写入的数据不会被读取。

## 已执行的 HL 轨迹

合同文件是 `tasks/indexer-dynamic-score-width.json`。它把历史 memory、单文件修改范围、编译、host correctness、代理 benchmark 和独立 replay 固定在同一个合同里。

在 32K capacity、可见长度 `[4096, 8192, 16384, 12345]` 的 fixture 上，`pypto-tune` 选择了 `dynamic-score-width`：

- baseline score panel work units：2048
- candidate score panel work units：1024
- host 代理下降：50%
- AST、Python 编译和因果 TopK reference：通过
- 独立 replay：通过

这是 panel 工作量代理，不是 NPU latency。完整轨迹和策略 artifact 在工作区的 `.indexer-hl-run-20261228/trajectory.json` 和 `.indexer-hl-run-20261228/strategy.json`。

## 真机验收

拿到 PyPTO、Torch、CANN 和设备环境后，把合同里的 correctness 和 benchmark steps 替换成任务的官方入口。建议保留以下门禁顺序：

1. `validate_prefill_indexer` 的全部 canonical cases，覆盖短历史、page tail、mixed bucket、ties 和长 history。
2. baseline 与 candidate 使用相同 fixture、warmup、rounds 和设备。
3. 运行 full-model logits comparison，确认 Decode 输出和 greedy token 一致。
4. 在 8K、32K、128K 和 TP4 配置下重复测量，再决定是否 promotion。

当前 Windows 环境没有 `torch`、`pypto` 和 NPU，因此本轮没有声称真机正确性或延迟收益。实际 worktree 已应用候选 patch，保留为未提交修改，便于在目标环境直接编译和复验。
