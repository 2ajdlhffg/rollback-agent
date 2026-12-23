"""统一 CLI：agent run --repo --task --out
退出码：0完成 / 2参数错 / 3预算耗尽收尾 / 4未完成正常收尾 / 5环境错。
除参数错外任何结局留完整产物。"""
import argparse
import json
import os
import sys

from .budget import BudgetGovernor
from .model import MockModel, OpenAICompatibleModel
from .pipeline import Pipeline, ablation_config

EXIT = {"completed": 0, "budget_exhausted": 3, "incomplete": 4, "env_error": 5}


def build_parser():
    p = argparse.ArgumentParser(prog="agent", description="回滚派仓库级自主功能开发智能体")
    sub = p.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="在仓库上自主完成一个功能开发任务")
    run.add_argument("--repo", required=True, help="仓库路径")
    run.add_argument("--task", help="任务说明文件路径")
    run.add_argument("--task-text", help="任务说明文本（与 --task 二选一）")
    run.add_argument("--out", required=True, help="输出目录")
    run.add_argument("--model", choices=["mock", "openai"], default=None,
                     help="mock=自测管道（必须显式指定）；openai=OpenAI兼容端点（InfiniLM）。"
                          "未指定时有端点配置走openai，无端点配置报错退出码5，不默认mock")
    run.add_argument("--model-endpoint", default=None)
    run.add_argument("--model-name", default=None)
    run.add_argument("--max-tokens", type=int, default=None)
    run.add_argument("--max-calls", type=int, default=None)
    run.add_argument("--timeout", type=int, default=None, help="秒")
    run.add_argument("--resource-weight", type=float, default=None,
                     help="资源开销在评分中的权重0-1（默认0.3，env AGENT_RESOURCE_WEIGHT）；"
                          "权重公布后调档：高则收紧探索，低则放开")
    run.add_argument("--candidates", choices=["triggered", "off"],
                     default="triggered",
                     help="triggered=触发式扩候选(默认); off=单次生成强基线(消融B)")
    run.add_argument("--fingerprint-stop", choices=["on", "off"], default="on",
                     help="on=失败指纹止损(默认); off=关止损(消融C，指纹照记"
                          "would_stop但不真停，其余机制不变)")
    run.add_argument("--gates", choices=["on", "off"], default="on",
                     help="on=功能门+回归门双门(默认); off=关双门(消融D，"
                          "仅评测用：双门照跑观测不决策，首个已应用候选直交，"
                          "completed不表示验收通过)")
    return p


def _env_float(name, default):
    try:
        return float(os.environ[name]) if os.environ.get(name) else default
    except ValueError:
        return default


def _env_int(name, default):
    try:
        return int(os.environ[name]) if os.environ.get(name) else default
    except ValueError:
        return default


def _write_env_summary(out, ablation, msg):
    try:
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, "summary.json"), "w",
                  encoding="utf-8") as f:
            json.dump({"status": "env_error", "failure_class": "environment",
                       "ablation": ablation, "notes": [msg]},
                      f, ensure_ascii=False)
    except OSError:
        pass  # 写盘也失败：退出码仍收敛 5，不抛 traceback 落约定表外


def main(argv=None):
    args = build_parser().parse_args(argv)
    if args.command != "run":
        return 2

    # 参数校验（快速失败，不消耗模型调用）
    errors = []
    if not os.path.isdir(args.repo):
        errors.append(f"--repo 不存在或不是目录: {args.repo}")
    if bool(args.task) == bool(args.task_text):
        errors.append("--task 与 --task-text 必须二选一")
    if args.task and not os.path.isfile(args.task):
        errors.append(f"--task 文件不存在: {args.task}")
    if args.resource_weight is not None and not 0.0 <= args.resource_weight <= 1.0:
        errors.append(f"--resource-weight 须在0-1之间: {args.resource_weight}")
    if os.path.exists(args.out) and not os.path.isdir(args.out):
        errors.append(f"--out 已存在且不是目录: {args.out}")
    elif os.path.isdir(args.out) and os.listdir(args.out):
        errors.append(f"--out 已存在且非空，不覆盖旧产物: {args.out}")
    for flag, val in (("--max-tokens", args.max_tokens),
                      ("--max-calls", args.max_calls),
                      ("--timeout", args.timeout)):
        if val is not None and val < 0:  # 0 合法=立即预算耗尽(退出码3)
            errors.append(f"{flag} 不得为负数: {val}")
    if errors:
        for e in errors:
            print(f"参数错误: {e}", file=sys.stderr)
        return 2

    ablation = ablation_config(args.candidates,
                               fingerprint_stop=args.fingerprint_stop == "on",
                               gates_enabled=args.gates == "on")
    if args.task_text:
        task_text = args.task_text
    else:
        try:
            with open(args.task, encoding="utf-8") as f:
                task_text = f.read()
        except (OSError, UnicodeDecodeError) as e:
            print(f"参数错误: --task 读取失败（须 UTF-8 文本）: {e}",
                  file=sys.stderr)
            return 2
    budget = BudgetGovernor(
        max_tokens=args.max_tokens if args.max_tokens is not None else _env_int("AGENT_MAX_TOKENS", 200_000),
        max_calls=args.max_calls if args.max_calls is not None else _env_int("AGENT_MAX_CALLS", 60),
        timeout=args.timeout if args.timeout is not None else _env_int("AGENT_TIMEOUT", 1800),
        resource_weight=(args.resource_weight if args.resource_weight is not None
                         else _env_float("AGENT_RESOURCE_WEIGHT", 0.3)))
    if budget.max_tokens < 0 or budget.max_calls < 0 or budget.timeout < 0:
        print("参数错误: 预算上限（--max-tokens/--max-calls/--timeout "
              "或对应 env）不得为负数", file=sys.stderr)
        return 2

    # P0-4：无端点配置不默认 mock，避免忘配端点时假装 completed。
    model_kind = args.model or ("openai" if (args.model_endpoint
                                              or os.environ.get("AGENT_MODEL_ENDPOINT"))
                                else None)
    if model_kind is None:
        msg = ("未配置模型：请显式 --model mock（自测管道）或配置 "
               "--model-endpoint/AGENT_MODEL_ENDPOINT（真实端点）")
        print(f"环境错误: {msg}", file=sys.stderr)
        _write_env_summary(args.out, ablation, msg)
        return 5
    try:
        model = MockModel() if model_kind == "mock" else OpenAICompatibleModel(
            endpoint=args.model_endpoint, name=args.model_name)
    except ValueError as e:
        print(f"环境错误: {e}", file=sys.stderr)
        _write_env_summary(args.out, ablation, str(e))
        return 5

    try:
        summary = Pipeline(args.repo, task_text, args.out, model, budget,
                           candidate_mode=args.candidates,
                           fingerprint_stop=args.fingerprint_stop == "on",
                           gates_enabled=args.gates == "on").run()
    except Exception as e:  # P0-6：CLI 层最后兜底，退出码不落约定表外
        print(f"环境错误: 未预期异常 {type(e).__name__}: {e}", file=sys.stderr)
        _write_env_summary(args.out, ablation, f"{type(e).__name__}: {e}")
        return 5
    print(json.dumps({"status": summary["status"],
                      "ablation": summary.get("ablation", ablation)["config"],
                      "out": os.path.abspath(args.out),
                      "files_changed": summary["changes"]["files_changed"],
                      "new_failures": summary["tests"]["new_failures"]},
                     ensure_ascii=False))
    return EXIT.get(summary["status"], 4)


if __name__ == "__main__":
    sys.exit(main())
