# Heuristic Learning 扩展

Goal Plus 负责创建候选、运行 verifier、保存 evidence 和执行 promotion。这个扩展读取已完成项目的 `project.json`、`evidence/*.json` 和 `benchmark.json`，把选中的候选、前置条件、测量结果、编译失败和无收益轮次整理成版本化 JSON 规则库。

## 生成规则库

```bash
python3 playground heuristic-learn \
  --project /path/to/.gp/projects/<project-id> \
  --output /path/to/heuristic-memory.json
```

`--project` 可以重复传入多个项目。扩展优先选择目录中更新时间最新的 `benchmark.json`，并保留来源路径和最终 commit。单次实验只能生成 `candidate_rule`。只有在新的 shape 或任务上独立验证后，维护者才应把规则提升为 `verified_rule`。

## 检索规则

```bash
python3 playground heuristic-suggest \
  --memory /path/to/heuristic-memory.json \
  --query /path/to/task-identity.json
```

查询 JSON 可以包含 `model`、`phase`、`batch_size`、`input_tokens` 和 `topology` 等任务身份字段。检索结果按匹配字段数排序。未测量的选中引用不会进入检索结果。

规则库负责保存可检索的候选方向和动作合同。它不修改任务合同、验收门槛或 promotion 决定。

需要执行 PyPTO 候选搜索时，使用 [PyPTO 算子生成与调优模块](pypto-heuristic-learning.md) 的 `pypto-tune`。该入口在隔离 workspace 中运行任务自己的编译、正确性、性能和独立 replay 命令，输出轨迹与可迁移策略。默认只生成 artifact，不修改 source workspace。

需要把多组经验封装成可迁移的算子生成和模型优化 Bot 时，使用 [PyPTO 优化 Bot 套件](optimizer-bot.md) 的 `optimizer-bot build/run`。Bot 把策略经验、动作合同和执行政策组织成策略库，再交给外部 coding model 生成候选。
