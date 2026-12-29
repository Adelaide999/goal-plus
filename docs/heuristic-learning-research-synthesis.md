# Heuristic Learning 研究阅读与 PyPTO 新思路

## 核心判断

《Beating Neural Nets with Code》里的 Heuristic Learning（HL）有三个组成部分。

1. 运行时策略本身是代码。策略在运行时只接收公开输入和历史状态，不调用大模型。
2. 训练阶段直接修改策略代码。反馈可以是游戏回报、分类准确率、编译结果或性能评测。
3. 每一轮保留可执行程序，进行独立评测，再把胜出的程序作为下一轮的起点。

文章中的 ImageNet 实验让多个独立会话从同一个 seed 开始，先在开发集比较，再把胜者交给下一轮。围棋实验则让程序使用自弈记录积累经验，每一轮只接收外部对手的汇总胜率，然后自己修改代码并选择是否保留。最终推理时关闭写代码的模型，只运行选中的程序。

这说明当前 PyPTO Bot 还没有完整复现 HL。当前 Bot 已经完成了历史经验提取、策略匹配、recipe 物化、门禁评测和 patch 选择，属于 **经验迁移模式**。它可以把已知优化重新绑定到当前源码，但还不能在没有给定 recipe 结构和参数的情况下自主提出全新的 PyPTO 变换。

## 相关研究给出的机制

### FunSearch 和 AlphaEvolve

FunSearch 把大模型放在程序搜索的变异位置，用自动评测器给候选打分，并通过异步搜索扩大探索规模。AlphaEvolve 把这个框架扩展到多文件代码、多个评测指标和程序数据库。候选程序、父程序、结果和评测反馈共同构成下一轮的上下文。

对 PyPTO 的启示是，策略库需要从“规则列表”扩展为“源代码快照档案”。每个档案节点至少保存 parent、source hash、patch、假设、shape 覆盖、正确性结果、每个指标的测量值和失败原因。下一轮从档案中选择父节点，而不是只从一张加权策略表中选择 recipe。

### ShinkaEvolve

ShinkaEvolve 针对程序进化中的样本效率提出了三种机制。它平衡探索和利用进行 parent sampling，用代码新颖性拒绝重复候选，并用 bandit 选择更适合当前任务的模型或变异器。

对 PyPTO 的启示是保留两类选择信号。

- **收益信号** 记录某个变换在不同 batch、历史长度、dtype 和拓扑下的成功率。
- **新颖性信号** 对 patch 做 AST、调用图或规范化 diff 指纹，拒绝只是改变量名或重复历史 patch 的候选。

这可以解决当前“一个 recipe 反复生成相同 patch”的问题，也能避免某条规则因为一次历史收益高而长期占据候选位置。

### EvoX

EvoX 把搜索策略本身也作为可进化对象。它会根据进展情况改变 parent 选择、探索比例和变异方式，而不是在整个任务中固定一套搜索参数。

对 PyPTO 的启示是增加一层 `search_state`。它可以记录每个策略在不同 shape bucket 上的尝试次数、通过率、收益分布、最近停滞轮数和编译失败率。当某个策略连续没有带来改进时，系统自动增加新颖性搜索和跨策略组合。当性能有稳定改进时，系统增加相近参数的局部搜索。

### AutoML-Zero

AutoML-Zero 从非常小的数学和程序原语开始进化完整算法，重点是减少人工预设的高层模板。它说明“从零搜索”需要一个可执行、类型安全、粒度足够小的原语空间，否则搜索空间无法控制。

对 PyPTO 的启示是建立一个受约束的算子变换 DSL，而不是直接允许任意 Python 文本改写。第一批原语可以包括 tile 大小、panel 宽度、layout、分组方式、缓存复用、异步 copy、fallback 分支和累加精度。每个原语声明输入 shape、dtype、资源上界和正确性不变量。Bot 在这个 DSL 上组合变换，最后再由 codegen 生成 PyPTO 源码。

### PIE 和 LLM Compiler

PIE 通过真实程序的连续提交构造性能改进数据，并使用确定性模拟器减少真实硬件噪声。它比较了检索、性能条件生成和 self-play，并发现单纯的生成模型在没有性能数据时优化能力有限。PIE 还特别记录了真实硬件可能产生随机的“假加速”。LLM Compiler 则把优化前后的指令数、优化后的代码和编译行为作为辅助学习目标，结果优于只学习 pass list 的模型。

对 PyPTO 的启示是把每次实验保存成完整的性能样本，而不是只存一个 gain 数字。

- baseline 和 candidate 的原始样本、warmup、重复次数和中位数
- 编译器输出、资源估计、UB 使用量、寄存器和 workspace
- correctness fixture 和失败类别
- 优化前后的代码摘要和 patch 指纹
- shape 级别的收益，而不是一个总平均值

这些字段既可以支持检索，也可以在未来训练一个候选排序器。当前 host proxy 可以作为廉价预筛，NPU 测量仍然需要作为最终晋级信号。

### A²DEPT 和 CliffSearch

A²DEPT 用树结构程序进化和层次化操作搜索完整算法，并通过程序维护循环修复不可执行候选。CliffSearch 把每个候选保存为结构化对象，区分探索变异和纠错变异，并把正确性、新颖性和性能一起作为胜出条件。

对 PyPTO 的启示是给每个候选增加可审查的结构化字段。

```json
{
  "hypothesis": "按最长可见历史裁剪 score panel",
  "expected_effect": {"panel_work": "decrease", "workspace": "decrease"},
  "invariants": ["causal mask unchanged", "output ABI unchanged"],
  "exploration_or_correction": "correction",
  "novelty_fingerprint": "...",
  "patch": "...",
  "evidence": {"correctness": "...", "performance": "..."}
}
```

探索候选负责提出新的结构或组合，纠错候选只处理编译错误、精度错误和边界失败。这样可以避免把“修复一个已知错误”和“发现一个新算法”混在同一条收益曲线里。

## 对现有 PyPTO Bot 的具体改造

### 第一层是可迁移经验

保留现在的策略卡、recipe 和 source-specific adapter。它们适合从 DeepSeek rollout 迁移已知经验，也适合作为搜索的种子。

### 第二层是程序档案

把当前 `trajectory.json` 扩展成持久化 archive。每个节点保存完整源码快照和 parent 关系。选择器保留多个 Pareto 前沿，而不是只保留一个最快候选。性能、正确性、shape 覆盖、编译时间和资源使用可以分别成为维度。

### 第三层是双通道搜索

- 纠错通道读取编译、golden 和 replay 失败，生成针对性修复。
- 探索通道从 typed PyPTO DSL 或 LLM 提出新变换、参数组合和两个已验证策略的组合。

### 第四层是形状策略缓存

最终部署的产物可以是一个按 `(batch, visible_length, dtype, topology)` 索引的 dispatch table。昂贵的搜索在离线完成，运行时直接使用已验证的策略和回退路径。这对应文章中“把昂贵的思考结果写进代码，之后运行时直接执行”的做法。

## 最值得先做的实验

先把当前 Indexer 案例从“固定一个 recipe”改成一个小型开放搜索。

1. 保留 `bounded_visible_width` 作为已知种子。
2. 让 threshold 搜索 `{8192, 16384, 32768}`，rounding 搜索 `{64, 128, 256}`。
3. 加入 `bounded_topk_leaf` 的参数候选和一个 packed-request grouping 候选，但暂时只允许已有 codegen 适配器生成源码。
4. 对每个候选先跑 host AST、golden 和 proxy，再把通过者送到同一张 A3 卡做 paired baseline/candidate 测量。
5. 用 8K、16K、32K、128K 和 1M 的 held-out shape 做选择，防止只优化一个 fixture。
6. 保存所有候选的源码、patch、失败原因和 novelty fingerprint，下一轮从多个 parent 采样。

这个实验可以回答三个问题。Bot 能否自动选择参数，能否从两个已知策略组合出新候选，以及收益能否在未参与选择的 shape 上复现。

## 需要保持的证据边界

当前 `bounded_visible_width` 回放已经证明了经验卡、recipe、代码物化和独立 replay 的链路。它还没有证明 Bot 自己发现了新的优化，也没有提供新的 NPU 实测加速。要把结果升级为 HL 意义上的“新发现”，候选必须满足三个条件。

1. 具体结构或参数组合没有出现在历史 memory 和 task recipe 中。
2. 通过严格正确性、独立 replay 和 held-out shape 测试。
3. 在真实 NPU 的 paired 测量中稳定优于 baseline，并记录重复测量和方差。

## 参考资料

- [Beating Neural Nets with Code](https://trinkle23897.github.io/beating-neural-nets/)
- [Beating Neural Nets with Code repository](https://github.com/Trinkle23897/beating-neural-nets)
- [Mathematical discoveries from program search with large language models](https://www.nature.com/articles/s41586-023-06924-6)
- [AlphaEvolve](https://arxiv.org/abs/2506.13131)
- [ShinkaEvolve](https://arxiv.org/abs/2509.19349)
- [EvoX](https://arxiv.org/abs/2602.23413)
- [AutoML-Zero](https://proceedings.mlr.press/v119/real20a.html)
- [PIE](https://openreview.net/pdf?id=HQBuUDwILv)
- [Large Language Models for Compiler Optimization](https://arxiv.org/abs/2309.07062)
- [Meta LLM Compiler](https://arxiv.org/abs/2407.02524)
- [A²DEPT](https://proceedings.mlr.press/v306/chen26hb.html)
- [CliffSearch](https://arxiv.org/abs/2604.01210)
