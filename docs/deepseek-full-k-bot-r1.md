# DeepSeek Full-K Bot 训练与真卡复验

本轮选择 DeepSeek V4.1 Flash Decode Shared GEMM 的 `full_k_reuse` 作为基线策略。选择依据是它已经有两次独立 Decode 回放、动作只涉及两个明确的 `dot` 构建调用，并且适合先验证 Bot 的完整闭环。

## 闭环

1. 从 DeepSeek/Goal Plus 记忆中读取 `full_k_reuse` 规则和动作合同。
2. 构建 `deepseek-full-k-optimizer-bot-r1`，策略库包含 29 张卡，其中包含 DeepSeek 规则、rollout 经验和动作合同。
3. 给 Bot 一个干净的 DeepSeek `decode_moe.py`，任务只允许修改该文件的两个调用。
4. Bot 生成 `source_replace` patch，将 gate/up 和 down 的 `_decode_shared_make_dot` 都设置为 `full_k_reuse=True`。
5. 在本地隔离 workspace 做 Python 编译、源码合同检查、历史回执 replay 和独立 replay。
6. 把同一份 Bot 生成的 patch 放到 227 的隔离 workspace，在 Ascend 910 A3 device 4 上重新运行原始 `replay-core.sh`。
7. 将新的真卡结果写回 DeepSeek memory，作为下一轮策略先验。

## 227 真卡结果

| 项目 | 基线 | Full-K | 结果 |
| --- | ---: | ---: | --- |
| Decode effective_us 中位数 | 245.8 µs | 169.6 µs | 降幅 31.00% |
| Decode 输出 | 通过 | 通过 | 同一冻结输入，含非活动行 |
| 计时 | 5 warmup / 100 rounds | 5 warmup / 100 rounds | device 4 |

Prefill 仍然阻断。Shared Prefill 在 `prefill_moe.py:936` 暴露 SSA 作用域错误，原始 Prefill 模块还在 `prefill_moe.py:350` 出现 `source_fp32` 类型重赋值。由于基线没有通过，候选 Prefill 没有运行，也没有做整网 promotion。

## 产物

- Bot 包：`output/heuristic-learning/deepseek-full-k-bot-r1`
- Bot 任务合同：`output/heuristic-learning/deepseek-full-k-bot-task-r1.json`
- Bot 生成并送上 227 的 patch：`output/heuristic-learning/deepseek-full-k-bot-run-3/iteration-01/candidates/full-k-reuse.patch`
- 227 真卡回执：`output/heuristic-learning/deepseek-full-k-bot-live-227.json`
- 回写后的 DeepSeek memory：`output/heuristic-learning/deepseek-v41-hl-training/deepseek-v41-memory.bot-r1.json`
- 回写 memory 后的 Bot replay：`output/heuristic-learning/deepseek-full-k-bot-run-7`

本轮“训练”仍然是把实测结果、动作、限制和回放结果加入策略记忆，不是更新神经网络权重。Bot 的具体源码动作仍由任务合同中的适配器提供，策略库负责匹配、排序和保留证据。要让它在完全陌生的算子上自主发现动作，还需要加入源码扫描或 LLM 候选生成器，并继续通过真实编译、数值和设备性能门禁。
