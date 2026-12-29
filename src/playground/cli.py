"""Task workspace, repository reuse and versioned result commands."""

import argparse
import json
import os
from pathlib import Path
import shlex
import sys

from .workspace import BuildError, build, _finalize_workspace_git
from .pypto_hl import PyPTOHLFailure
from .optimizer_bot import OptimizerBotFailure


def asset_root():
    """Resolve source assets independently of the caller's working directory."""
    return Path(__file__).resolve().parents[2]


def parser():
    cli = argparse.ArgumentParser(prog="playground", description="Infra Playground：版本化 Modules、可选安装、固化发布与 HTML")
    cli.add_argument("--root", type=Path, default=Path(os.environ.get("PLAYGROUND_ROOT", asset_root())),
                     help="任务目录所在的 Playground 根目录；不影响输出位置")
    commands = cli.add_subparsers(dest="command", required=True)
    command = commands.add_parser("build", help="按具体任务构建独立 Workspace")
    command.add_argument("--name", help="Workspace 名称，默认使用任务名")
    command.add_argument("--output-dir", type=Path,
                         help="workspace 的父目录，默认当前目录下的 .workspace/")
    command.add_argument("--task", help="tasks/ 下的具体任务目录名；目标、Modules 和 Harness 都由任务确定")
    command.add_argument("--task-dir", type=Path, help="仅含本轮使用资料的本地目录")
    command.add_argument("--workspace-yaml", type=Path,
                         help="显式模块清单；若与 --task / --task-dir 已有 workspace.yaml 配合，则作为外部扩展叠加并校验基线约束")
    command.add_argument("--setup", action="store_true", help="构建后执行清单中明确声明的安装脚本并核验版本")
    cache = command.add_mutually_exclusive_group()
    cache.add_argument("--repo-cache", type=Path, help="本地仓缓存目录，默认 Playground 根目录的 repos/；缺少 commit 才补取")
    cache.add_argument("--no-repo-cache", action="store_true", help="直接从声明来源构建，不使用缓存")
    command = commands.add_parser("cache", help="将已有干净 Git 仓导入本地缓存，不移动原仓")
    command.add_argument("--source", required=True, help="任务清单中的原始仓地址")
    command.add_argument("--from-repo", type=Path, required=True, help="已有完整 checkout 或 bare 仓")
    command.add_argument("--repo-cache", type=Path, required=True)
    for action in ("setup", "check"):
        command = commands.add_parser(action, help="安装模块" if action == "setup" else "重新核对实际安装版本")
        command.add_argument("--workspace", type=Path, required=True)
        command.add_argument("--module", help="只处理指定 Module")
    for action in ("freeze", "publish"):
        command = commands.add_parser(action, help="固化当前 Workspace" if action == "freeze" else "发布模块并核验可重建性")
        command.add_argument("--workspace", type=Path, required=True)
        command.add_argument("--catalog", type=Path, default=asset_root(), help="保存 snapshots 的 Playground Git 仓")
        command.add_argument("--name", required=True)
        message = command.add_mutually_exclusive_group()
        message.add_argument("--message", help="方案说明（不是自动验证结论）")
        message.add_argument("--message-file", type=Path)
        command.add_argument("--author")
        command.add_argument("--engine", help="例如 vLLM/SGLang；独立算子可不填")
        command.add_argument("--backend", help="例如 A2/A3/A5；按实际环境填写")
        command.add_argument("--group", help="贡献者所属小组")
        command.add_argument("--result-file", type=Path, help="Task 结果 JSON：title/plan/validation/notes 等")
        command.add_argument("--task", help="任务 ID，用于报告分组与筛选")
        command.add_argument("--metrics-file", type=Path, help="自定义性能指标 JSON，随快照保存")
        if action == "publish":
            command.add_argument("--targets", type=Path, required=True, help="Module id -> source/branch 的 JSON")
            command.add_argument("--remote", help="可选 Playground Git remote")
            command.add_argument("--branch", help="Playground 推送分支；不强推")
    command = commands.add_parser("restore", help="从 JSON 配方重建新的 Workspace")
    command.add_argument("--snapshot", type=Path, required=True, help="snapshot.json 文件或其目录")
    command.add_argument("--output-dir", type=Path)
    command.add_argument("--name")
    command.add_argument("--setup", action="store_true")
    cache = command.add_mutually_exclusive_group()
    cache.add_argument("--repo-cache", type=Path, help="本地仓缓存目录，默认 Playground 根目录的 repos/")
    cache.add_argument("--no-repo-cache", action="store_true")
    command = commands.add_parser("export-result", help="按 Task 合同检查并正式收录成果")
    source = command.add_mutually_exclusive_group(required=True)
    source.add_argument("--workspace", type=Path, help="准备正式提交的 Workspace")
    source.add_argument("--snapshot", type=Path, help="收录已有且已提交的快照；不重跑设备")
    command.add_argument("--catalog", type=Path, default=asset_root())
    command.add_argument("--result-file", type=Path, help="默认 Workspace/.agents/result.json")
    command.add_argument("--display-file", type=Path, help="为已收录快照补充缺失的小组或空 engine 的展示名称")
    command.add_argument("--name", help="新冻结成果名；不覆盖已有成果")
    command.add_argument("--task", help="期望的 Task ID，仅用于核对，不覆盖 Workspace 身份")
    command.add_argument("--check", action="store_true", help="只检查，不提交、不写文件")
    command = commands.add_parser("report", help="生成包含所有模块版本和效果说明的静态 HTML")
    command.add_argument("--catalog", type=Path, default=asset_root())
    command.add_argument("--output", type=Path)
    command.add_argument("--theme", choices=["paper", "workbench", "terminal"], default="paper", help="兼容旧参数；当前统一使用纸白榜单优先布局")
    command = commands.add_parser("heuristic-learn", help="从已完成 Goal Plus 项目提炼候选 heuristic 规则")
    command.add_argument("--project", action="append", type=Path, required=True,
                         help="项目目录或 benchmark.json，可重复传入")
    command.add_argument("--output", type=Path, required=True, help="规则库 JSON 输出路径")
    command = commands.add_parser("heuristic-suggest", help="根据任务身份检索 heuristic 规则")
    command.add_argument("--memory", type=Path, required=True, help="heuristic-learn 生成的规则库")
    command.add_argument("--query", type=Path, required=True, help="任务身份 JSON，例如 model/phase/topology")
    command.add_argument("--limit", type=int, default=5)
    command = commands.add_parser("heuristic-plan", help="将任务身份匹配到动作合同，不直接应用补丁")
    command.add_argument("--memory", type=Path, required=True, help="heuristic 规则库")
    command.add_argument("--contracts", type=Path, required=True, help="动作合同 JSON")
    command.add_argument("--query", type=Path, required=True, help="任务身份 JSON")
    command.add_argument("--limit", type=int, default=5)
    command = commands.add_parser("pypto-tune", help="在隔离 workspace 中生成、验证并选择 PyPTO 算子候选")
    command.add_argument("--spec", type=Path, required=True, help="PyPTO 调优合同 JSON")
    command.add_argument("--output", type=Path, required=True, help="轨迹、日志和 patch 输出目录")
    command = commands.add_parser("optimizer-bot", help="构建或运行可迁移的 PyPTO 算子优化 Bot")
    bot_commands = command.add_subparsers(dest="bot_command", required=True)
    build_bot = bot_commands.add_parser("build", help="从 DeepSeek/Goal 经验构建 Bot 套件")
    build_bot.add_argument("--memory", action="append", type=Path, required=True, help="经验 JSON，可重复传入")
    build_bot.add_argument("--output", type=Path, required=True, help="Bot 套件输出目录")
    build_bot.add_argument("--name", default="pypto-optimizer-bot")
    build_bot.add_argument("--generator-command", nargs="+", help="候选生成器命令，例如 python generate.py")
    run_bot = bot_commands.add_parser("run", help="用 Bot 对新算子或新模型任务生成并筛选候选")
    run_bot.add_argument("--bot", type=Path, required=True, help="bot.json 或 Bot 套件目录")
    run_bot.add_argument("--task", type=Path, required=True, help="PyPTO 任务合同 JSON")
    run_bot.add_argument("--output", type=Path, required=True, help="Bot 运行输出目录")
    return cli


def main(argv=None):
    cli = parser()
    args = cli.parse_args(argv)
    try:
        from .modules import install_modules, parse_json, pending_custom_installs
        from .snapshots import freeze, publish, restore
        from .report import generate_report
        if args.command == "heuristic-learn":
            from .heuristic_learning import distill, write_memory
            result = write_memory(distill(args.project), args.output)
            print(result)
            return 0
        if args.command == "heuristic-suggest":
            from .heuristic_learning import retrieve
            memory = parse_json(args.memory.read_text(encoding="utf-8"))
            query = parse_json(args.query.read_text(encoding="utf-8"))
            print(json.dumps(retrieve(memory, query, limit=args.limit), ensure_ascii=False, indent=2))
            return 0
        if args.command == "pypto-tune":
            from .pypto_hl import load_and_run
            print(json.dumps(load_and_run(args.spec, args.output), ensure_ascii=False, indent=2))
            return 0
        if args.command == "optimizer-bot":
            from .optimizer_bot import build_bot, run_bot
            if args.bot_command == "build":
                generator = None
                if args.generator_command:
                    generator = {"command": args.generator_command}
                result = build_bot(args.memory, args.output, name=args.name, generator=generator)
            else:
                result = run_bot(args.bot, args.task, args.output)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "heuristic-plan":
            from .heuristic_learning import load_action_contracts, plan_actions
            memory = parse_json(args.memory.read_text(encoding="utf-8"))
            query = parse_json(args.query.read_text(encoding="utf-8"))
            contracts = load_action_contracts(args.contracts)
            print(json.dumps(plan_actions(memory, contracts, query, limit=args.limit), ensure_ascii=False, indent=2))
            return 0
        if args.command == "export-result":
            from .submissions import export_result
            print(json.dumps(export_result(args.catalog, workspace=args.workspace, snapshot=args.snapshot,
                result_file=args.result_file, display_file=args.display_file, name=args.name, task=args.task, check=args.check), ensure_ascii=False, indent=2))
            return 0
        if args.command == "cache":
            from .repo_cache import seed_cache
            print(json.dumps(seed_cache(args.repo_cache, args.source, args.from_repo), ensure_ascii=False, indent=2))
            return 0
        if args.command in {"setup", "check"}:
            print(json.dumps(install_modules(args.workspace, check=args.command == "check", only=args.module), ensure_ascii=False, indent=2))
            return 0
        if args.command in {"freeze", "publish"}:
            message = args.message_file.read_text() if args.message_file else args.message
            metrics = parse_json(args.metrics_file.read_text()) if args.metrics_file else None
            report_fields = dict(engine=args.engine, backend=args.backend, group=args.group,
                                 task_result=parse_json(args.result_file.read_text()) if args.result_file else None)
            if args.command == "freeze":
                result = freeze(args.workspace, args.catalog, args.name, message, author=args.author,
                                task=args.task, metrics=metrics, **report_fields)
            else:
                result = publish(args.workspace, args.catalog, args.name, parse_json(args.targets.read_text()),
                                 message=message, author=args.author, remote=args.remote, branch=args.branch,
                                 task=args.task, metrics=metrics, **report_fields)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0
        if args.command == "restore":
            cache = None if args.no_repo_cache else (args.repo_cache or args.root / "repos")
            result = restore(args.snapshot, output_dir=args.output_dir, name=args.name, repo_cache=cache)
            if args.setup:
                install_modules(result)
                _finalize_workspace_git(result)
            print(result)
            return 0
        if args.command == "report":
            print(generate_report(args.catalog, args.output or args.catalog / "report.html", theme=args.theme))
            return 0
        result = build(args.root, args.name or (args.task or "task").replace(".", "-"), args.task_dir, args.workspace_yaml, task=args.task,
                       output_dir=args.output_dir, repo_cache=args.repo_cache, use_repo_cache=not args.no_repo_cache)
        if args.setup:
            install_modules(result)
            _finalize_workspace_git(result)
    except (BuildError, PyPTOHLFailure, OptimizerBotFailure, OSError, ValueError) as exc:
        print("playground: " + str(exc), file=sys.stderr)
        return 2
    print(result)
    if args.task:
        print("任务: " + args.task)
    if args.task_dir:
        print("任务资料: " + str(args.task_dir))
    if args.workspace_yaml:
        print("外部/显式清单: " + str(args.workspace_yaml))
    receipt = json.loads((result / ".agents/build.json").read_text(encoding="utf-8"))
    if receipt["workspace_mode"] == "repository-backed":
        print("workspace 已通过模块拓扑检查；按任务 README 启动所选 Harness。")
    else:
        print("workspace 为合法 parent-only；未声明任何 child submodule。")
    if not args.setup:
        pending = pending_custom_installs(result)
        if pending:
            print(f"待装配自定义模块（需显式执行 setup）: {', '.join(pending)}")
    print(f"cd {shlex.quote(str(result))}  # 按任务 README 的入口运行所选 Harness。")
    return 0
