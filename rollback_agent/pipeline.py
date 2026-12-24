"""固定流水线：地图→计划→基线→检索→编辑(护栏)→回归→收尾。
任何结局都留完整产物（summary/report/patch/ledger/budget）。"""
import hashlib
import json
import os
import re
import shutil
import time

from .budget import BudgetExhausted, BudgetGovernor
from .editor import Editor, EditRejected, blocks_to_patch
from .export_sync import plan_export_sync
from .executor import TestRunner
from .ledger import EvidenceLedger, digest
from .model import (AGENT_TOOLS, ToolCallRejected, content_text,
                    extract_patch_from_reply, parse_tool_calls,
                    patch_from_edit_args)
from .planner import (format_contract_call, format_contract_import,
                      format_contract_value, make_plan)
from .repomapper import RepoMapper
from .gates import (assess_risk, budget_headroom, classify_failure,
                    collect_symbol_index, evaluate_regression,
                    functional_failure_feedback, probe_functional,
                    select_candidate, should_expand, static_check)
from .repair import (FingerprintTracker, failure_fingerprint,
                     fingerprint_of_candidate, mask_observation, strategy_for)
from .retriever import Retriever

MAX_REPAIR_ROUNDS = 3  # 上限；实际修复轮由预算策略 strategy_for 下调
MAX_TOOL_TURNS = 2     # 探索轮上限：上下文已含锚点，第 3 turn 强制 edit（优化组 12-23）
MAX_READ_FILES = 2     # 单次 _ask_patch 内 read_file 总量上限，超限短拒催 edit
MAX_EDIT_RETRIES = 2   # edit 被拒后带真实原文片段反馈的候选内重试（off 模式同样生效）
MAX_ASK_TURNS = 4      # 单次 _ask_patch 调用上限：2 探索 + 2 强制 edit 纠错
MAX_EDIT_ONLY_TURNS = 3  # 修复轮只 edit：最多 3 次调用，不探索
MAX_CALLS_FIRST_CANDIDATE = 8   # 首候选模型调用总上限（real1 曾 22 次/两候选）
MAX_CALLS_REPAIR_CANDIDATE = 6  # 修复候选只 edit，调用上限更紧


def _needs_multifile(contract, pinned_paths=None):
    """多文件催促只认硬证据，避免单文件任务被催去改无关文件。

    硬证据：任务要求 __all__/.pyi 同步、显式钉住多个 .py 落点，
    或顶层包导入与钉住的定义文件不在同一模块（定义+导出两处）。
    attr 方法契约（croniter.match、Dict.freeze）、导入模块即钉住
    文件（boltons.strutils）都是单文件落点，不催多文件。
    """
    if contract.get("requires_all") or contract.get("requires_pyi"):
        return True
    py_files = [p for p in (pinned_paths or []) if p.endswith(".py")]
    if len(py_files) > 1:
        return True
    pinned_mods = {p[:-3].replace("/", ".").removeprefix("src.")
                   for p in py_files}
    for imp in contract.get("imports") or []:
        if imp.get("attr"):
            continue  # 属性链/类方法：改定义处即可，不另催导出文件
        module = imp.get("module") or ""
        if py_files and module not in pinned_mods:
            return True
    return False


def _is_doc_path(path):
    """文档文件（README/CHANGELOG/*.md/*.rst 等）：窗口价值低。

    real5 第二窗口给了 README 挤掉源码窗口，模型看不见
    __init__/__setitem__ 只能猜 SEARCH 锚点。有源码命中时
    文档窗口与 tests 窗口同规则跳过。"""
    base = (path or "").replace("\\", "/").rsplit("/", 1)[-1].lower()
    return (base.startswith(("readme", "changelog", "license",
                             "contributing", "authors", "history"))
            or base.endswith((".md", ".rst", ".txt")))


def format_repair_patch_feedback(patch_text, limit=4000):
    """修复反馈带上一候选补丁原文（截断）+ 回滚明示。

    候选评估后已回滚到原始仓，不带补丁时模型易发增量 edit
    （SEARCH 是自己上一版代码，原始仓不存在→edit_rejected）
    或整段重写丢掉已对部分。明写已回滚、须提交对原始仓
    完整独立的补丁，已对部分保留、只改失败项。"""
    patch = (patch_text or "").strip()
    if not patch:
        return ""
    truncated = len(patch) > limit
    shown = patch[:limit]
    return ("\n上一候选补丁已回滚，当前仓库是原始状态；下面是上一候选"
            "补丁原文" + ("（截断）" if truncated else "")
            + "，保留其中已对部分、只改失败项，提交的补丁须对原始仓"
            "完整独立，不要发只对上一版成立的增量 edit：\n"
            f"```\n{shown}\n```")


def _defined_files(defined_in, name):
    files = (defined_in or {}).get(name) or []
    if isinstance(files, str):
        files = [files]
    return [str(f).replace("\\", "/") for f in files if f]


def _definition_targets(contract, py_files, defined_in=None):
    """逐符号算定义本体落点：(清单行, 可信定义文件列表)。

    209 版 real2/real5 功能门同报「契约符号未在非测试文件定义」：
    real2 清单只说落点文件、没说须在模块顶层新增 def 本体；
    real5 无钉住路径，清单只剩「以仓库地图锚点为准」，模型不知道
    freeze/unfreeze 须是 class Dict 的直接方法、更不知道 Dict
    定义在 addict/addict.py（__init__ 只是转发）。功能门只认
    非测试 .py 的顶层 def/class 直接方法/顶层赋值，嵌套 def、
    类外 ``Dict.freeze = ...``、只改 __all__/import/文档/测试
    都不算定义——清单必须把这条判定口径逐符号写死。
    defined_in 是基线符号索引（collect_symbol_index 的 defined）：
    有则区分新增/原地修改，并用类定义文件定位方法落点；
    无则用中性措辞（确保落位），不假装知道新旧。
    """
    contract = contract or {}
    signatures = {}
    for sig in contract.get("signatures") or []:
        m = re.match(r"([A-Za-z_]\w*)\s*\((.*)\)\s*$", sig or "")
        if m and len(sig) > len(signatures.get(m.group(1), "")):
            signatures[m.group(1)] = sig
    targets = []
    seen = set()
    for imp in contract.get("imports") or []:
        name = imp.get("name")
        attr = imp.get("attr")
        if not name or (name, attr) in seen:
            continue
        seen.add((name, attr))
        targets.append({"name": name, "attr": attr,
                        "module": imp.get("module") or ""})
    if not targets:
        for name in signatures:
            targets.append({"name": name, "attr": None, "module": ""})
    lines = []
    definition_files = []
    for target in targets[:6]:
        name, attr, module = target["name"], target["attr"], target["module"]
        owner = attr.rsplit(".", 1)[0] if attr and "." in attr else None
        existing = _defined_files(defined_in, name)
        owner_files = _defined_files(defined_in, owner) if owner else []
        # 落点文件优先级：既有定义/类定义文件 > 与导入模块同名的
        # 钉住文件 > 唯一钉住文件。__init__ 转发处不抢类方法落点。
        module_path = module.replace(".", "/")
        pinned_match = [p for p in py_files
                        if p in (module_path + ".py",
                                 "src/" + module_path + ".py")
                        or p.endswith("/" + module_path + ".py")]
        file = None
        for cand in (existing + owner_files + pinned_match
                     + (py_files if len(py_files) == 1 else [])):
            if cand:
                file = cand
                break
        known = defined_in is not None
        is_existing = bool(existing)
        sig = signatures.get(name) or f"{name}()"
        params = sig[sig.index("(") + 1:-1] if "(" in sig else ""
        if owner:
            where = (f"{file} 的 class {owner} 类体内" if file
                     else f"class {owner} 定义所在文件的类体内"
                          f"（不是包 __init__ 转发处）")
            if is_existing:
                lines.append(
                    f"- 定义本体（修改既有）：{where}原地修改既有直接方法 "
                    f"def {name}(...)，保留原有 self/cls 与参数、"
                    f"只按契约增改；不要另加模块级 def {name}")
            else:
                method_params = params
                if not re.match(r"\s*(self|cls)\b", method_params):
                    method_params = ("self, " + method_params
                                     if method_params else "self")
                verb = "新增" if known else "确保落位（没有就新增）"
                lines.append(
                    f"- 定义本体（{verb}）：在 {where} 写直接方法 "
                    f"def {name}({method_params}):（类内一层缩进）；"
                    f"不要写成模块级 def {name}、不要在类外 "
                    f"{attr} = ... 赋值、不要只改 __init__/__all__/测试")
        else:
            # 钉住文件是包 __init__ 且符号尚不存在时，定义本体应落
            # 包内子模块顶层，__init__ 只做导出；把模型催去 __init__
            # 里加名字正是「符号未定义」的常见形态。
            if (file and file.endswith("/__init__.py") and not is_existing
                    and module and "." not in module):
                lines.append(
                    f"- 定义本体（{'新增' if known else '确保落位'}）："
                    f"在 {module} 包内非测试子模块的模块顶层"
                    f"（0 缩进、不要嵌进其他函数/if）写 def {sig}:；"
                    f"{file} 只负责导出同步，只在 __init__ 加 "
                    f"__all__/import/文档不算定义")
                file = None  # __init__ 不是可信定义文件
            else:
                where = (f"{file} 的模块顶层" if file
                         else f"模块 {module} 对应文件的模块顶层"
                              if module else "定义所在文件的模块顶层")
                if is_existing:
                    lines.append(
                        f"- 定义本体（修改既有）：{where}原地修改既有 "
                        f"def {name}(...)，保留原有参数、只按契约增改；"
                        f"不要在别处另加同名嵌套 def")
                else:
                    verb = "新增" if known else "确保落位（没有就新增）"
                    lines.append(
                        f"- 定义本体（{verb}）：在 {where}"
                        f"（0 缩进、不要嵌进其他函数/if）写 def {sig}:；"
                        f"只加 __all__/import/文档或在测试文件定义"
                        f"不算落地")
        if file and file not in definition_files:
            definition_files.append(file)
    return lines, definition_files


def _assembly_rule_lines(contract):
    """列举组装类签名（delimiter+conjunction）的组装公式清单行。

    real2 多轮 functional_gate：示例散列在清单里，弱模型抓不住
    组装规则——两元素误加分隔符、delimiter/conjunction 不 strip
    多出空格、oxford 开关组装反、分隔符后漏单空格。把任务散文
    里的规则压成可直接照抄的公式逐行写死；只认签名参数名
    （delimiter/conjunction[/oxford]），不绑具体函数名，其他
    同类列举函数同样适用。公式与任务示例逐条等价：
    ';'→'apple; banana; and cherry'、'|'/'plus'→
    'apple| banana| plus cherry'（分隔符后恒一空格）。
    """
    for sig in (contract or {}).get("signatures") or []:
        m = re.match(r"([A-Za-z_]\w*)\s*\((.*)\)\s*$", sig or "")
        if not m:
            continue
        params = m.group(2)
        if not (re.search(r"\bdelimiter\b", params)
                and re.search(r"\bconjunction\b", params)):
            continue
        has_oxford = bool(re.search(r"\boxford\b", params))
        lines = [
            "- 组装规则（照公式实现，不要凭示例猜）：先规范化参数 "
            "d = delimiter.strip()、c = conjunction.strip()"
            "（两者首尾空白忽略，如 delimiter=' , '、conjunction=' or ' "
            "与默认等效）；元素本身原样拼接、不 strip、不改大小写，"
            "空/空白/unicode 元素也原样保留；items 先 list(items) "
            "接受 list/tuple 等序列",
            "- 组装规则（元素数分支）：0 个返回 ''；1 个返回该元素本身；"
            "2 个用 f'{a} {c} {b}'（两元素不用分隔符 d，哪怕传了 "
            + ("delimiter/oxford" if has_oxford else "delimiter")
            + " 也不加）",
            "- 组装规则（3 个及以上）：head = (d + ' ' if d else '')"
            ".join(items[:-1])，即元素间是「分隔符+一空格」"
            "（delimiter=';' 得 '; '、'|' 得 '| '，不要漏空格也不要双空格）",
        ]
        if has_oxford:
            lines.append(
                "- 组装规则（最后一项）：oxford=True 返回 "
                "head + (d + ' ' if d else '') + c + ' ' + items[-1]"
                "（连接词前带分隔符：'apple, banana, and cherry'）；"
                "oxford=False 返回 head + ' ' + c + ' ' + items[-1]"
                "（连接词前不带分隔符：'apple, banana and cherry'）；"
                "不要把两个分支写反")
        else:
            lines.append(
                "- 组装规则（最后一项）：返回 head + ' ' + c + ' ' "
                "+ items[-1]（连接词两侧各一空格）")
        return lines
    return []


def contract_checklist(contract, pinned_paths=None, max_examples=12,
                       defined_in=None):
    """契约示例清单 + 编辑清单，进每一轮 prompt。

    real1 triggered 候选2 仍 functional_gate：反馈只有失败项，
    模型不知道要一次补齐定义/__all__/.pyi/顶层导出多文件，
    且示例/异常契约散在任务散文里弱模型抓不住。清单逐项列明；
    多文件要求只在有硬证据时催（见 _needs_multifile），单文件
    任务明确最小改动，不许为凑多文件改无关文件。
    渲染走 planner 统一 helper：attr 导入合法化、datetime 等
    内部标记还原成 Python 表达式、场景 stmt 不渲染成空。
    """
    contract = contract or {}
    py_files = [p for p in (pinned_paths or []) if p.endswith(".py")]
    definition_lines, definition_files = _definition_targets(
        contract, py_files, defined_in)
    lines = ["# 契约清单（逐项满足，缺一功能门即失败）"]
    for sig in (contract.get("signatures") or [])[:6]:
        lines.append(f"- 签名：{sig}")
    for imp in contract.get("imports") or []:
        lines.append(f"- 导入须成立：{format_contract_import(imp)}")
    # 定义本体位置紧跟导入：符号未定义是 real2/real5 共同失败，
    # 位置口径必须在示例之前被模型看到，修复轮瘦身清单同样保留。
    lines += definition_lines
    # 组装公式同理放示例之前：瘦身清单只留前 4 条示例时，
    # or/空/单元素示例会被丢掉，公式行是修复轮唯一的规则依据。
    lines += _assembly_rule_lines(contract)
    for ex in (contract.get("examples") or [])[:max_examples]:
        exp = ex.get("expected_type") or format_contract_value(
            ex.get("expected"))
        lines.append(f"- 示例断言：{format_contract_call(ex)} == {exp}")
    for ec in (contract.get("error_cases") or [])[:6]:
        lines.append(
            f"- 异常契约：{format_contract_call(ec)} 须抛 {ec.get('raises')}")
    # 未见输入探针中带确定期望的也列明（如 match_range 精度），
    # 否则模型只看到 match 示例、漏改同理的 match_range。
    # strip_equiv 同列：门禁会真跑空白等效探针，清单不写模型
    # 不知道 delimiter=' ; ' 也须与 ';' 等效（real2 组装规则）。
    probes = [p for p in contract.get("extra_probes") or []
              if "expected" in p
              and (str(p.get("kind") or "").startswith("unseen_")
                   or p.get("kind") == "strip_equiv")]
    for probe in probes[:6]:
        lines.append(
            f"- 额外探针：{format_contract_call(probe)} == "
            f"{format_contract_value(probe.get('expected'))}")
    total_ex = len(contract.get("examples") or [])
    if total_ex > max_examples:
        lines.append(f"- 其余 {total_ex - max_examples} 条示例见任务说明，同样须满足")
    lines.append("- 实现须真实泛化：禁止查表示例输入、禁止浮点近似冒充精确整数")
    if _needs_multifile(contract, pinned_paths):
        lines.append("# 多文件编辑清单（一次提交全覆盖，不要只改一个文件）")
        for p in py_files[:3]:
            lines.append(f"- 落点候选：{p}（定义本体按上面逐项位置落位；"
                         f"该文件如有 __all__ 一并注册）")
            if contract.get("requires_pyi"):
                lines.append(f"- 类型存根同步：{p[:-3]}.pyi 加同名声明")
        if contract.get("requires_all"):
            lines.append("- __all__ 同步：定义文件与包 __init__ 导出处都含新符号")
        if contract.get("requires_pyi") and not py_files:
            lines.append("- .pyi 同步：与定义文件同名的 .pyi 加同名声明")
        if contract.get("imports"):
            lines.append("- 顶层导出：包 __init__.py 须能导入新符号（或经 __all__ 星号导出）")
        lines.append("- 提交方式：一个 edit 调用用 edits 数组逐文件给 "
                     "{path,search,replace}，或同轮发多个 edit 调用；"
                     "系统会合并同轮全部 edit，不要分多轮逐个文件改")
    else:
        lines.append("# 编辑清单（最小改动，不要为凑多文件改无关文件）")
        # 可信定义文件优先于钉住文件：real5 无钉住路径时靠类定义
        # 文件 addict/addict.py 落点，不再只剩「以地图锚点为准」。
        edit_files = definition_files or py_files
        for p in edit_files[:3]:
            lines.append(f"- 定义落点：{p}，只改这一处即可满足契约")
        if not edit_files:
            lines.append("- 落点以仓库地图锚点为准，优先只改定义所在文件")
        lines.append("- 提交方式：单文件一个 edit 调用填满 "
                     "{path,search,replace} 即可；确需多文件时才用 "
                     "edits 数组或同轮多个 edit 调用")
    return "\n".join(lines)


def _args_dict(call):
    raw = ((call or {}).get("function") or {}).get("arguments")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "")
        return parsed if isinstance(parsed, dict) else {}
    except (json.JSONDecodeError, TypeError):
        return {}


def _iso():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime())


# 消融协议四配置（docs/技术报告骨架.md §5）：开关组合与配置名严格一一对应，
# 组合不在表内记 custom，防把随手组合误报成协议配置。默认全开 = A 完整系统。
_ABLATION_TABLE = {
    ("triggered", True, True): ("A", "完整系统：触发式扩候选+指纹止损+双门"),
    ("off", True, True): ("B", "单次强基线：--candidates off，其余同 A"),
    ("triggered", False, True): ("C", "无指纹止损：--fingerprint-stop off，其余同 A"),
    ("triggered", True, False): ("D", "无双门：--gates off，首个已应用候选直交，其余同 A"),
}


def ablation_config(candidate_mode="triggered", fingerprint_stop=True,
                    gates_enabled=True):
    """本次运行的消融配置（入 summary/report/ledger，评审可对账复现）。"""
    key = (candidate_mode, bool(fingerprint_stop), bool(gates_enabled))
    config, description = _ABLATION_TABLE.get(
        key, ("custom", "非协议组合（开关随手搭配），不得当 A/B/C/D 引用"))
    return {
        "config": config,
        "description": description,
        "candidate_mode": candidate_mode,
        "fingerprint_stop": bool(fingerprint_stop),
        "gates": bool(gates_enabled),
        # D 时双门仍真跑记录、但不参与扩候选/选优/完成判定，
        # 这样事后能对账「双门本会拦下什么」，又不污染消融决策。
        "gates_observational_only": not gates_enabled,
    }


class Pipeline:
    def __init__(self, repo, task_text, out, model, budget=None,
                 candidate_mode="triggered", max_candidates=3,
                 fingerprint_stop=True, gates_enabled=True):
        if candidate_mode not in ("triggered", "off"):
            raise ValueError(f"candidate_mode 须 triggered/off: {candidate_mode}")
        self.candidate_mode = candidate_mode  # triggered|off(单次生成强基线=B)
        # 消融开关（默认全开=A，行为与定版一致）：
        # fingerprint_stop=False 即 C：指纹照记、本应止损记 would_stop，但不真停；
        # gates_enabled=False 即 D：双门照跑观测，但不决定扩候选/选优/完成。
        self.fingerprint_stop = bool(fingerprint_stop)
        self.gates_enabled = bool(gates_enabled)
        self.ablation = ablation_config(candidate_mode, fingerprint_stop,
                                        gates_enabled)
        self.max_candidates = max(1, max_candidates)
        self.candidates = []
        self.expand_decisions = []
        self.repair = {"fingerprints": [], "stop_decisions": [],
                       "would_stop_decisions": [],
                       "policy_history": [], "masked_observations": []}
        self._tracker = FingerprintTracker()
        self.gates = None
        self.failure_class = None
        self.repo = os.path.abspath(repo)
        self.task_text = task_text
        self.out = os.path.abspath(out)
        self.model = model
        self.budget = budget or BudgetGovernor()
        self.work_repo = os.path.join(self.out, "repo")
        self.ledger = None
        self.status = "incomplete"
        self.baseline_failures = []
        self.baseline_result = None
        self.after_failures = []
        self.files_changed = []
        self.notes = []
        # 原生 tool_calls 档：模型声明 supports_tools 才发 tools；
        # 服务端拒绝（parser none/schema 502）后全程降级 JSON 档，不硬重试。
        self._tools_enabled = bool(getattr(model, "supports_tools", False))
        self._tools_disabled_reason = None
        self._read_cache = {}  # (path,start,end)->结果，防重复读死循环
        self._ask_seq = 0      # 地图只首轮全量，后续 _ask_patch 用瘦身上下文

    # ---------- 产物 ----------
    def _write_artifacts(self, editor=None):
        os.makedirs(os.path.join(self.out, "logs"), exist_ok=True)
        patch = editor.combined_diff() if editor else ""
        with open(os.path.join(self.out, "changes.patch"), "w", encoding="utf-8") as f:
            f.write(patch)
        summary = {
            "task_id": hashlib.sha256(self.task_text.encode()).hexdigest()[:12],
            "status": self.status,
            "finished_at": _iso(),
            "wall_seconds": round(self.budget.elapsed, 3),
            "model": {"name": getattr(self.model, "name", "unknown"),
                      "tool_call_mode": getattr(self.model, "mode", "unknown"),
                      "mock": getattr(self.model, "name", "") == "mock"},
            "budget": self.budget.snapshot(),
            "tests": {"baseline_failures": self.baseline_failures,
                      "after_failures": self.after_failures,
                      "new_failures": sorted(set(self.after_failures)
                                              - set(self.baseline_failures))},
            "changes": {"files_changed": self.files_changed,
                        "patch_file": "changes.patch"},
            "interventions": 0,
            "ablation": self.ablation,
            "candidate_mode": self.candidate_mode,
            "candidates": self.candidates,
            "expand_decisions": self.expand_decisions,
            "gates": self.gates,
            "failure_class": self.failure_class,
            "repair": self.repair,
            "notes": self.notes,
        }
        with open(os.path.join(self.out, "summary.json"), "w", encoding="utf-8") as f:
            json.dump(summary, f, ensure_ascii=False, indent=2)
        with open(os.path.join(self.out, "budget.json"), "w", encoding="utf-8") as f:
            json.dump(self.budget.snapshot(), f, ensure_ascii=False, indent=2)
        report = [
            "# Agent 运行报告（回滚派）", "",
            f"- 状态：{self.status}",
            f"- 消融配置：{self.ablation['config']}（{self.ablation['description']}）",
            f"- 模型：{summary['model']['name']}（{summary['model']['tool_call_mode']}）",
            f"- 改动文件：{', '.join(self.files_changed) or '无'}",
            f"- 基线失败：{self.baseline_failures or '无'}",
            f"- 修改后失败：{self.after_failures or '无'}",
            f"- 新增失败：{summary['tests']['new_failures'] or '无'}",
            f"- 模型调用：{self.budget.model_calls} 次，"
            f"Token 入/出 {self.budget.prompt_tokens}/{self.budget.completion_tokens}"
            f"{'（估算）' if self.budget.tokens_estimated else ''}",
            "", "## 任务说明", "", self.task_text.strip(), "",
            "## 备注", "", "\n".join(f"- {n}" for n in self.notes) or "- 无", "",
            "## 变更 diff", "", "```diff", patch or "（无变更）", "```", "",
        ]
        with open(os.path.join(self.out, "report.md"), "w", encoding="utf-8") as f:
            f.write("\n".join(report))
        return summary

    def _log_test(self, name, result):
        path = os.path.join(self.out, "logs", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(result.get("output", ""))

    # ---------- RepairLoop：指纹止损 / 遮蔽 / 策略 ----------
    def _policy(self, cap):
        pol = strategy_for(budget_headroom(self.budget),
                           self.budget.resource_weight, cap=cap)
        if not self.repair["policy_history"] or \
                self.repair["policy_history"][-1]["tier"] != pol["tier"]:
            self.repair["policy_history"].append(pol)
            self.ledger.emit("budget", {"policy": pol})
        return pol

    def _record_fingerprint(self, fp, where):
        decision = self._tracker.record(fp, where)
        if fp is not None:
            # 消融 C：指纹照常登记计数，本应止损时记 would_stop 供对账
            # 「止损本会省下多少后续调用」，但有效 stop=False 继续跑；
            # 预算上限/重复补丁/轮次上限等其余机制不受影响（隔离变量）。
            decision["would_stop"] = bool(decision["stop"])
            decision["fingerprint_stop_enabled"] = self.fingerprint_stop
            if decision["stop"] and not self.fingerprint_stop:
                decision["stop"] = False
                decision["reason"] += ("；消融C指纹止损已关，不真停，"
                                       "继续修复/扩候选（would_stop 在案）")
                self.repair["would_stop_decisions"].append(decision)
            self.repair["fingerprints"].append(decision)
            self.ledger.emit("error", {"class": "failure_fingerprint",
                                       **decision})
            if decision["stop"]:
                self.repair["stop_decisions"].append(decision)
                self.notes.append(decision["reason"])
        return decision

    def _masked(self, text, limit, where):
        out, stats = mask_observation(text, limit)
        if stats["masked"]:
            self.repair["masked_observations"].append({"where": where, **stats})
            self.ledger.emit("tool", {"observation_masked": where, **stats})
        return out


    # ---------- 原生 tool_calls 档：执行 / ID 配对回传 / 降级 ----------
    def _execute_read_file(self, args):
        rel = str(args.get("path") or "")
        path = os.path.normpath(os.path.join(self.work_repo, rel))
        if path != self.work_repo and \
                not path.startswith(self.work_repo + os.sep):
            return f"错误：路径逃逸仓库范围: {rel}"
        # 符号链接逃逸：normpath 前缀查不出仓内 symlink 指向仓外
        real, repo_real = os.path.realpath(path), os.path.realpath(self.work_repo)
        if real != repo_real and not real.startswith(repo_real + os.sep):
            return f"错误：路径经符号链接逃逸仓库范围: {rel}"
        path = real
        if os.path.isdir(path):
            return "目录内容：\n" + "\n".join(sorted(os.listdir(path))[:100])
        if not os.path.isfile(path):
            return f"错误：文件不存在: {rel}"
        with open(path, encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
        try:
            start = max(1, int(args.get("start_line") or 1))
            end = int(args.get("end_line") or min(len(lines), start + 119))
        except (TypeError, ValueError):
            start, end = 1, min(len(lines), 120)
        end = min(len(lines), max(start, end), start + 119)
        key = (rel, start, end)
        if key in self._read_cache:
            return (f"[重复读已拦截 {rel} L{start}-{end}] 内容与上次相同，"
                    "不要再读文件，立即调用 edit 提交补丁。")
        body = "\n".join(f"{i}: {lines[i-1]}" for i in range(start, end + 1))
        # 整文件回传曾单次塞 20k 字符进历史、后续每轮重复计费；
        # 封顶 3000 字符（real4 降本，原 4000），分段读看其余。
        if len(body) > 3000:
            body = body[:3000] + "\n…（截断，用 start_line/end_line 分段读）"
        result = f"[{rel} L{start}-{end}/共{len(lines)}行]\n{body}"
        self._read_cache[(rel, start, end)] = result
        return result

    def _system_prompt(self):
        if self._tools_enabled:
            return ("你是仓库级功能开发智能体。上下文已含相关代码，优先直接 edit；"
                    "确需看文件时最多 read_file 两次，之后必须 edit；"
                    "最终必须调用 edit 工具并填满三个字段："
                    "path=文件相对路径，search=文件中逐字存在且唯一的原文片段，"
                    "replace=替换后的完整新片段。示例 edit(path=\"pkg/mod.py\", "
                    "search=\"def old():\\n    return 1\", "
                    "replace=\"def old():\\n    return 2\")。"
                    "新建文件 search 传空字符串。最小diff，复用仓库风格。"
                    "契约清单标明多文件时一次提交全部：edits 数组逐文件"
                    "给齐定义/__all__/.pyi/顶层导出，或同轮多个 edit 调用；"
                    "清单标明最小改动时只改落点文件，不要为凑多文件"
                    "改无关文件。不要只用文本回答，不要传空参数。")
        if self._tools_disabled_reason:
            return ("你是仓库级功能开发智能体。只输出一个 JSON 对象："
                    "{\"path\": \"pkg/mod.py\", \"search\": \"原文片段\", "
                    "\"replace\": \"新片段\"}，search 须逐字存在且唯一。"
                    "最小diff，复用仓库风格，新符号须在导出处注册。")
        return ("你是仓库级功能开发智能体。只输出 SEARCH/REPLACE 补丁块，"
                "格式：<<<<<<< SEARCH <相对路径>\n原文\n=======\n新文\n>>>>>>> REPLACE，"
                "或 JSON {\"path\":...,\"search\":...,\"replace\":...}。"
                "最小diff，复用仓库风格，新符号须在导出处注册。")

    @staticmethod
    def _anchor_line(mapper, rel, keywords):
        """钉住文件窗口中心：首个关键词命中的符号行号，无则文件头。"""
        kws = [k.lower() for k in (keywords or ()) if k]
        for sym in mapper.symbols.get(rel, []):
            if any(k in sym.lower() for k in kws) and "# L" in sym:
                try:
                    return int(sym.rsplit("# L", 1)[1])
                except ValueError:
                    pass
        for sym in mapper.symbols.get(rel, []):
            if "# L" in sym:
                try:
                    return int(sym.rsplit("# L", 1)[1])
                except ValueError:
                    pass
        return 1

    @staticmethod
    def _compact_history(messages, keep=2):
        """多轮历史压缩：保留最近 2 条 tool 结果全文，更旧的折叠占位。

        read_file 结果留在历史里每轮重复计 prompt token，是 1.2 万
        prompt 的主因；但只留 1 条会把刚读的锚点文件也折掉，模型
        失去落点上下文反复重读。留 2 条平衡锚点与 token（优化组）。
        """
        tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        if len(tool_idx) <= keep:
            return messages
        out = []
        for i, m in enumerate(messages):
            if i in tool_idx[:-keep] and len(str(m.get("content") or "")) > 200:
                head = str(m.get("content") or "").splitlines()[0][:120]
                m = {**m, "content": f"[旧 tool 结果已折叠省 token: {head}；"
                                     "已读过，不要重复读同一文件]"}
            out.append(m)
        return out

    @staticmethod
    def _strip_map(content):
        """地图只首轮：后续 turn 从首条 user 消息剥掉仓库地图块，
        保留任务说明、锚点窗口与反馈尾部，避免每轮重复计费。"""
        marker = "# 仓库地图"
        if marker not in content:
            return content
        head, tail = content.split(marker, 1)
        win = tail.find("\n\n--- ")
        kept = tail[win:] if win >= 0 else "\n" + tail[-600:]
        return head + "（仓库地图已在首轮给出，本轮省略省 token）" + kept

    def _context_for_ask(self, full, slim):
        """首个 _ask_patch 给全量地图+窗口，后续只给锚点窗口瘦身版。"""
        self._ask_seq += 1
        return full if self._ask_seq == 1 else slim

    def _ask_patch(self, user_content, cand_no, round_no,
                   edit_only=False, max_calls=None):
        """一轮模型往返：原生 tool 多轮 / 截断重试 / 502 降级 JSON。

        返回 (patch_text|None, mode|None)。纯文本无补丁立即返回 None，
        交外层修复轮+指纹逻辑（保持既有语义）；tool 纠错与截断在轮内重试。
        edit_only=True（修复候选/修复轮/edit 重试）：从第 1 turn 只发
        edit 工具、禁止探索，上下文与反馈已足够，再读文件只烧 token
        （real1 triggered 两候选 22 次调用 82315 token 的教训）。
        max_calls 为本次 _ask_patch 模型调用硬上限，超限返回 None 收尾。
        BudgetExhausted/ConnectionError 上抛收尾。
        """
        if edit_only:
            user_content = ("【修复轮：只许 edit，禁止 read_file/探索】"
                            "依据下方契约清单与失败反馈提交修复 edit；"
                            "清单标明多文件时一次覆盖全部文件，标明最小"
                            "改动时只改落点文件。\n" + user_content)
        messages = [{"role": "system", "content": self._system_prompt()},
                    {"role": "user", "content": user_content}]
        reads_used = 0
        turn_cap = MAX_EDIT_ONLY_TURNS if edit_only else MAX_ASK_TURNS
        if max_calls is not None:
            turn_cap = min(turn_cap, max(0, max_calls))
        for turn in range(1, turn_cap + 1):
            if turn > 1:
                messages[1] = {**messages[1],
                               "content": self._strip_map(messages[1]["content"])}
            messages = self._compact_history(messages)
            started = time.monotonic()
            forced_edit = self._tools_enabled and (edit_only or turn > MAX_TOOL_TURNS)
            if forced_edit:
                messages.append({"role": "user", "content":
                                 "探索轮次已用完：禁止再 read_file，"
                                 "现在立即调用 edit 并填满 path/search/replace 三个字段"
                                 "（search=逐字原文片段，replace=完整新片段），"
                                 "不许传空参数。"})
            try:
                if self._tools_enabled:
                    tools = ([t for t in AGENT_TOOLS
                              if t["function"]["name"] == "edit"]
                             if forced_edit else AGENT_TOOLS)
                    reply = self.model.complete(messages, self.budget,
                                                tools=tools)
                else:
                    reply = self.model.complete(messages, self.budget)
            except ToolCallRejected as e:
                # parser 未设/schema 502/格式校验：降级第二档 JSON 指令，
                # 历史（含 tool 消息）整段丢弃重开，避免服务端再拒。
                self._tools_enabled = False
                self._tools_disabled_reason = f"{e.code}: {e}"
                if hasattr(self.model, "mode"):
                    self.model.mode = "json"
                self.notes.append(
                    f"原生 tool_calls 被服务端拒绝（{e.code}），降级 JSON 指令档")
                self.ledger.emit("error", {
                    "class": "tools_rejected_downgrade_json",
                    "candidate": cand_no, "round": round_no,
                    "code": e.code, "status": e.status,
                    "action": "retry_without_tools_json_mode"})
                messages = [{"role": "system",
                             "content": self._system_prompt()},
                            {"role": "user", "content": user_content}]
                continue
            if reply.get("sanitize_notes"):
                self.ledger.emit("tool", {
                    "sanitize_notes": reply["sanitize_notes"],
                    "candidate": cand_no, "round": round_no})
            patch_text, mode = extract_patch_from_reply(reply)
            self.ledger.emit("model_call", {
                "candidate": cand_no, "round": round_no, "turn": turn,
                "tool_call_mode": mode,
                "tools_sent": self._tools_enabled,
                "finish_reason": reply.get("finish_reason"),
                "truncated": bool(reply.get("truncated")),
                "seconds": round(time.monotonic() - started, 3),
                "reply_digest": digest(content_text(reply.get("content"))),
                "reply_preview": content_text(reply.get("content"))[:500],
                "tool_names": [(c.get("function") or {}).get("name")
                               for c in (reply.get("tool_calls") or [])],
                "tool_arg_keys": [sorted(a) if isinstance(a, dict) else type(a).__name__
                                  for c in (reply.get("tool_calls") or [])
                                  for a in [_args_dict(c)]]})
            if reply.get("truncated"):
                # 残片绝不执行（哪怕半个补丁能解析）；反馈缩短后重试。
                self.ledger.emit("error", {
                    "class": "budget_truncation", "candidate": cand_no,
                    "round": round_no, "turn": turn,
                    "action": "discard_partial_and_retry"})
                if turn >= turn_cap:
                    return None, None
                messages.append({"role": "user", "content":
                                 "上一轮输出被截断（finish_reason=length），"
                                 "残缺内容已丢弃。请减少思考、直接提交完整补丁，"
                                 "补丁尽量小。"})
                continue
            calls = reply.get("tool_calls") or []
            if calls and self._tools_enabled:
                parsed, errors = parse_tool_calls(calls)
                edit_patches = [patch_from_edit_args(c["arguments"])
                                for c in parsed if c["name"] == "edit"]
                edit_patches = [p for p in edit_patches if p]
                if edit_patches and not errors:
                    return chr(10).join(edit_patches), "native"  # 同轮多 edit 全合并（多文件）
                # 非终结/纠错往返：assistant 原样回传 + 每 call 一条 tool
                # 结果，ID 严格配对（服务端生成前校验，缺一即拒）。
                # assistant 长思考进历史每轮重复计费，截到 300 字；
                # tool_calls 原样保留保 ID 配对与参数。
                _ac = reply.get("content") or ""
                assistant_msg = {"role": "assistant",
                                 "content": _ac[:300],
                                 "tool_calls": calls}
                # 缺 id / 重复 id 的 call 无法严格配对，不能进历史
                # （进历史会在下一轮发送前自检打成 env_error）；
                # 整批改用户反馈纠错重试。
                call_ids = [c.get("id") for c in calls]
                dup_ids = sorted({i for i in call_ids
                                  if i and call_ids.count(i) > 1})
                if any(e["id"] is None for e in errors) or dup_ids:
                    messages.append({"role": "user", "content":
                                     "上一轮 tool call 缺 id 或 id 重复"
                                     f"（{dup_ids}）已整批丢弃，"
                                     "请重新调用 edit 提交补丁，"
                                     "每个 tool call 用唯一 id。"})
                    if turn >= turn_cap:
                        return None, None
                    continue
                messages.append(assistant_msg)
                by_id = {c["id"]: c for c in parsed}
                err_by_id = {e["id"]: e for e in errors}
                for call in calls:
                    cid = call.get("id")
                    if cid in err_by_id:
                        result = "错误：" + err_by_id[cid]["error"] + \
                            "。请修正后重新调用可用工具（read_file/edit）。"
                        ok = False
                    elif by_id[cid]["name"] == "read_file":
                        if reads_used >= MAX_READ_FILES:
                            result = (f"[读文件上限 {MAX_READ_FILES} 次已用完] "
                                      "不要再读，立即调用 edit 提交补丁。")
                            ok = False
                        else:
                            result = self._execute_read_file(
                                by_id[cid]["arguments"])
                            ok = not result.startswith("错误：")
                            if ok and "重复读已拦截" not in result:
                                reads_used += 1
                    elif by_id[cid]["name"] == "edit":
                        result = ("错误：edit 参数为空或缺字段。必须填满 "
                                  "path/search/replace：path=文件相对路径，"
                                  "search=逐字存在的原文片段，"
                                  "replace=完整新片段。示例 edit(path=\"a.py\", "
                                  "search=\"x=1\", replace=\"x=2\")，请重新调用。")
                        ok = False
                    else:
                        result = "错误：不支持的工具。"
                        ok = False
                    messages.append({"role": "tool", "tool_call_id": cid,
                                     "content": result})
                    self.ledger.emit("tool", {
                        "candidate": cand_no, "round": round_no,
                        "tool": (call.get("function") or {}).get("name"),
                        "tool_call_id": cid, "ok": ok})
                if turn >= turn_cap:
                    return None, None
                continue
            if patch_text:
                return patch_text, mode
            if forced_edit and turn < turn_cap:
                # 强制轮只回文本/空 edit 不立即判死：给示例纠错重试
                messages.append({"role": "user", "content":
                                 "上一轮没有提交有效修改。立即调用 edit 并填满 "
                                 "path/search/replace（示例 edit(path=\"a.py\", "
                                 "search=\"x=1\", replace=\"x=2\")），不要只回文本。"})
                continue
            return None, None  # 纯文本无补丁：外层修复轮处理
        return None, None

    # ---------- 主流程 ----------
    def run(self):
        editor = None
        try:
            os.makedirs(self.out, exist_ok=True)
            self.ledger = EvidenceLedger(
                os.path.join(self.out, "ledger.jsonl"))
            # 工作副本：不污染原仓库，产出 repo/ 与 patch 并存
            if os.path.exists(self.work_repo):
                shutil.rmtree(self.work_repo)
            shutil.copytree(self.repo, self.work_repo,
                            ignore=shutil.ignore_patterns(".git", "__pycache__"))

            baseline_index = collect_symbol_index(self.work_repo)
            mapper = RepoMapper(self.work_repo).scan()
            plan = make_plan(self.task_text)
            pinned = mapper.resolve_pinned(plan.get("pinned_paths"),
                                           plan.get("module_hints"))
            repo_map = mapper.render_map(keywords=plan["keywords"],
                                         pinned_paths=plan.get("pinned_paths"),
                                         module_hints=plan.get("module_hints"))
            self.ledger.emit("plan", {"contract": plan["contract"],
                                      "steps": [s["step"] for s in plan["steps"]],
                                      "repo_files": len(mapper.files),
                                      "pinned_paths": pinned,
                                      "ablation": self.ablation,
                                      "map_digest": digest(repo_map)})

            runner = TestRunner(self.work_repo, mapper.test_entry(),
                                env_extra=mapper.test_env())
            baseline = runner.run_tests(
                timeout=min(600, self.budget.remaining_seconds()))
            self.baseline_result = baseline
            self.baseline_failures = baseline["failures"]
            self._log_test("tests-baseline.txt", baseline)
            self.ledger.emit("test", {"stage": "baseline", "ran": baseline["ran"],
                                      "runner": baseline.get("runner"),
                                      "exit_code": baseline["exit_code"],
                                      "test_count": baseline.get("test_count"),
                                      "failures": self.baseline_failures})

            retriever = Retriever(self.work_repo, mapper)
            found = retriever.search(plan["keywords"], pinned=pinned)
            self.ledger.emit("retrieve", {"keywords": plan["keywords"],
                                          "pinned_paths": pinned,
                                          "hits": found["hits"][:20],
                                          "truncated": found["truncated"]})
            windows = ""
            # 钉住锚点文件先给窗口（相关符号行附近），再补检索命中，
            # 总窗口仍封顶 3 个控 prompt。
            seen_files = []
            anchor_hits = [{"file": rel,
                            "line": self._anchor_line(mapper, rel,
                                                      plan["keywords"])}
                           for rel in pinned]
            # 窗口封顶 2 个（real4 降本，原 3）：测试/README 文档
            # 窗口对落点帮助小却整段重发（real5 第二窗口 README
            # 挤掉源码），有源码命中时跳过 tests/ 与文档窗口。
            _hits = anchor_hits + found["hits"]
            _has_src = any(h["file"].endswith(".py")
                           and not h["file"].startswith("tests/")
                           and "/tests/" not in h["file"] for h in _hits)
            window_parts = []
            for hit in _hits:
                if _has_src and (hit["file"].startswith("tests/")
                                 or "/tests/" in hit["file"]
                                 or _is_doc_path(hit["file"])):
                    continue
                if hit["file"] not in seen_files and len(seen_files) < 2:
                    seen_files.append(hit["file"])
                    win = retriever.read_window(hit["file"], hit["line"])
                    window_parts.append(
                        f"\n\n--- {win['file']} L{win['start']}-{win['end']} ---\n{win['text']}")
            windows = "".join(window_parts)
            checklist = contract_checklist(
                plan["contract"], pinned,
                defined_in=baseline_index.get("defined"))
            context = repo_map + windows + "\n\n" + checklist
            # 修复轮瘦身：只留首个锚点窗口 + 短清单（示例前 4 条，
            # 其余在任务说明里），反馈已带具体失败项，不整段重发。
            slim_context = ("（仓库地图已在首轮给出，本轮省略）"
                            + (window_parts[0] if window_parts else "")
                            + "\n\n" + contract_checklist(
                                plan["contract"], pinned, max_examples=4,
                                defined_in=baseline_index.get("defined")))

            editor = Editor(self.work_repo)
            risk = assess_risk(self.task_text, plan["contract"], found["hits"])
            cap = 1 if self.candidate_mode == "off" else self.max_candidates
            feedback = ""
            seen_digests = set()
            self._patch_texts = {}
            for cand_no in range(1, cap + 1):
                patch_text = None
                policy = self._policy(cap)
                # 调用上限：首候选 8、修复候选 6（real1 两候选 22 次教训）；
                # 修复候选只 1 个修复轮且只 edit，不再探索重烧一遍。
                cand_call_cap = (MAX_CALLS_FIRST_CANDIDATE if cand_no == 1
                                 else MAX_CALLS_REPAIR_CANDIDATE)
                cand_calls_start = self.budget.model_calls
                repair_rounds = 1 if cand_no > 1 else MAX_REPAIR_ROUNDS
                for round_no in range(1, repair_rounds + 1):
                    remaining = cand_call_cap - (
                        self.budget.model_calls - cand_calls_start)
                    if remaining <= 0:
                        self.notes.append(
                            f"候选#{cand_no}模型调用达上限{cand_call_cap}，收尾")
                        break
                    patch_text, mode = self._ask_patch(
                        f"任务说明：\n{self.task_text}\n\n{self._context_for_ask(context, slim_context)}\n{feedback}",
                        cand_no, round_no,
                        edit_only=(cand_no > 1 or round_no > 1),
                        max_calls=remaining)
                    if mode and hasattr(self.model, "mode"):
                        self.model.mode = mode  # summary 记实际档位，不记声明档位
                    if patch_text:
                        break
                    self.ledger.emit("error", {"class": "model_format",
                                               "candidate": cand_no,
                                               "round": round_no,
                                               "action": "retry_with_feedback"})
                    fp_decision = self._record_fingerprint(
                        failure_fingerprint("model_format"),
                        f"candidate{cand_no}/round{round_no}")
                    if fp_decision["stop"]:
                        break  # 同格式失败重复：停修，不再烧修复轮
                    feedback = ("\n上一轮未提交有效修改：请调用 edit 并填满 "
                                "path/search/replace 三个字段，不要传空参数、不要只用文本回答。"
                                if self._tools_enabled else
                                "\n上一轮未输出可解析补丁，请输出 JSON "
                                "{\"path\":...,\"search\":...,\"replace\":...}。")
                if not patch_text:
                    break
                pdigest = digest(patch_text)
                if pdigest in seen_digests:
                    self.ledger.emit("error", {"class": "duplicate_candidate",
                                               "candidate": cand_no,
                                               "action": "stop_expanding"})
                    self.notes.append(f"候选#{cand_no}与已有候选重复，停止扩候选")
                    break
                seen_digests.add(pdigest)
                self._patch_texts[pdigest] = patch_text
                checkpoint = len(editor.checkpoints)
                rec = {"index": cand_no, "patch_digest": pdigest,
                       "applied": False, "files_changed": [], "diff_lines": 0}
                try:
                    done = editor.apply_patch(patch_text)
                    rec["applied"] = True
                    rec["files_changed"] = [r["path"] for r in done]
                    rec["diff_lines"] = sum(r["diff"].count("\n") for r in done)
                    for r in done:
                        self.ledger.emit("edit", {"candidate": cand_no,
                                                  "path": r["path"],
                                                  "match_mode": r.get("match_mode"),
                                                  "diff_digest": digest(r["diff"]),
                                                  "rolled_back": False})
                except EditRejected as e:
                    # 候选内重试：反馈带文件真实原文片段，模型逐字复制
                    # 作新 search 再 edit；off 单次基线同样重试（不扩候选，
                    # 只修同一次生成的落点，消融口径不变）。
                    recovered = False
                    edit_rejects = 1
                    for edit_retry in range(1, MAX_EDIT_RETRIES + 1):
                        self.ledger.emit("error", {
                            "class": "edit_rejected", "candidate": cand_no,
                            "reason": e.reason, "edit_retry": edit_retry,
                            "action": "feedback_with_snippet_and_retry"})
                        policy = self._policy(cap)
                        feedback = "\n" + self._masked(
                            e.feedback(), policy["observation_limit_chars"],
                            f"edit_rejected/candidate{cand_no}")
                        remaining = cand_call_cap - (
                            self.budget.model_calls - cand_calls_start)
                        if remaining <= 0:
                            break
                        patch_text, mode = self._ask_patch(
                            f"任务说明：\n{self.task_text}\n\n{self._context_for_ask(context, slim_context)}\n{feedback}",
                            cand_no, edit_retry, edit_only=True,
                            max_calls=remaining)
                        if not patch_text or digest(patch_text) in seen_digests:
                            break
                        seen_digests.add(digest(patch_text))
                        self._patch_texts[digest(patch_text)] = patch_text
                        rec["patch_digest"] = digest(patch_text)
                        try:
                            done = editor.apply_patch(patch_text)
                        except EditRejected as e2:
                            e = e2
                            edit_rejects += 1
                            continue
                        rec["applied"] = True
                        rec["files_changed"] = [r["path"] for r in done]
                        rec["diff_lines"] = sum(r["diff"].count("\n")
                                                for r in done)
                        rec["edit_retries"] = edit_retry
                        for r in done:
                            self.ledger.emit("edit", {
                                "candidate": cand_no, "path": r["path"],
                                "match_mode": r.get("match_mode"),
                                "diff_digest": digest(r["diff"]),
                                "rolled_back": False})
                        recovered = True
                        break
                    if recovered:
                        pass  # 落到下方双门评估
                    else:
                        self.ledger.emit("error", {"class": "edit_rejected",
                                                 "candidate": cand_no,
                                                 "reason": e.reason,
                                                 "action": "rollback_and_retry"})
                        policy = self._policy(cap)
                        feedback = "\n" + self._masked(
                          e.feedback(), policy["observation_limit_chars"],
                          f"edit_rejected/candidate{cand_no}")
                        rec["reject_reason"] = e.reason
                        rec["functional_gate"] = {"passed": False, "sufficient": False}
                        rec["regression_gate"] = {"passed": False, "new_failures": []}
                        rec["static_check"] = {"ok": False, "errors": [e.reason]}
                        self.candidates.append(rec)
                        fp_decision = self._record_fingerprint(
                            failure_fingerprint("edit_rejected", detail=e.reason,
                                                missing=[e.path] if e.path else []),
                            f"candidate{cand_no}")
                        rec["fingerprint"] = fp_decision["fingerprint"]
                        if fp_decision["stop"] or edit_rejects >= 2:
                            break  # 同拒绝重复/重试耗尽：停扩，不重复烧调用
                        if cand_no >= cap or not policy["allow_expand"]:
                            if cand_no < cap:
                                self.notes.append(
                                    f"预算策略{policy['tier']}档：{policy['reason']}")
                            break
                        continue
                # 确定性导出同步（零模型调用）：定义已落地但
                # __all__/.pyi/顶层导出缺失时自动补登记，再进双门。
                # real1 函数已对只差导出，不该再烧一轮模型修复。
                # 同步补丁并入候选补丁文本，胜者重应用时一并生效；
                # 候选回滚走同一 editor 检查点，证据与产物一致。
                sync_plan = plan_export_sync(
                    self.work_repo, plan["contract"],
                    changed_files=rec["files_changed"],
                    baseline_index=baseline_index)
                rec["export_sync"] = {
                    "actions": sync_plan["actions"],
                    "skipped": sync_plan["skipped"]}
                if sync_plan["blocks"]:
                    sync_patch = blocks_to_patch(sync_plan["blocks"])
                    try:
                        sync_done = editor.apply_patch(sync_patch)
                    except EditRejected as e:
                        rec["export_sync"]["error"] = e.reason
                        self.ledger.emit("error", {
                            "class": "export_sync_rejected",
                            "candidate": cand_no, "reason": e.reason,
                            "action": "gates_judge_unsynced_candidate"})
                    else:
                        self._patch_texts[rec["patch_digest"]] += \
                            "\n" + sync_patch
                        for r in sync_done:
                            if r["path"] not in rec["files_changed"]:
                                rec["files_changed"].append(r["path"])
                            rec["diff_lines"] += r["diff"].count("\n")
                        diff_by_file = {r["path"]: digest(r["diff"])
                                        for r in sync_done}
                        for action in sync_plan["actions"]:
                            self.ledger.emit("edit", {
                                "candidate": cand_no,
                                "action": "deterministic_export_sync",
                                **action,
                                "diff_digest": diff_by_file.get(
                                    action["file"]),
                                "rolled_back": False})
                        self.notes.append(
                            f"候选#{cand_no}确定性导出同步补齐"
                            f"{len(sync_plan['actions'])}项："
                            + "；".join(
                                f"{a['identifier']}->{a['kind']}"
                                f"({a['file']})"
                                for a in sync_plan["actions"]))
                # 双门评估：功能门（验收证据）+ 回归门（既有测试无新增失败）。
                # 消融 D 时照跑但仅观测：不决定扩候选/选优/完成，事后对账拦截价值。
                rec["gates_observational_only"] = not self.gates_enabled
                rec["static_check"] = static_check(self.work_repo,
                                                   rec["files_changed"])
                rec["functional_gate"] = probe_functional(
                    self.work_repo, plan["contract"]["identifiers"],
                    rec["files_changed"],
                    signatures=plan["contract"].get("signatures"),
                    contract=plan["contract"],
                    baseline_index=baseline_index,
                    timeout=min(60, self.budget.remaining_seconds()))
                after = runner.run_tests(
                    timeout=min(600, self.budget.remaining_seconds()))
                rec["test_runner"] = after.get("runner")
                rec["regression_gate"] = evaluate_regression(
                    baseline, after, changed_files=rec["files_changed"])
                new_failures = rec["regression_gate"]["new_failures"]
                rec["budget"] = self.budget.snapshot()
                self.candidates.append(rec)
                self.ledger.emit("test", {
                    "stage": "candidate_gates", "candidate": cand_no,
                    "gates_observational_only": not self.gates_enabled,
                    "functional_passed": rec["functional_gate"]["passed"],
                    "regression_passed": rec["regression_gate"]["passed"],
                    "regression_sufficient":
                        rec["regression_gate"].get("sufficient"),
                    "runner": after.get("runner"),
                    "new_failures": new_failures})
                # 回滚候选，选优后统一应用胜者（证据与产物一致）
                editor.rollback_to(checkpoint)
                self.ledger.emit("edit", {"candidate": cand_no,
                                          "rolled_back": True,
                                          "action": "candidate_evaluated"})
                fp_decision = self._record_fingerprint(
                    fingerprint_of_candidate(rec), f"candidate{cand_no}")
                if fp_decision.get("fingerprint"):
                    rec["fingerprint"] = fp_decision["fingerprint"]
                if not self.gates_enabled:
                    # 消融 D：首个已应用候选直交，不扩候选、不等更好候选。
                    # 被编辑护栏拒绝的尝试不算直交对象（护栏是独立机制），
                    # 仍可重试；一旦有候选成功应用即在此收尾交付。
                    decision = {
                        "expand": False, "triggers": [],
                        "gates_enabled": False,
                        "already": cand_no, "cap": cap,
                        "reason": ("消融D双门已关：首个已应用候选直交，"
                                   "不按双门信号扩候选")}
                    self.expand_decisions.append(decision)
                    self.ledger.emit("budget", {"expand_decision": decision})
                    break
                if cand_no >= cap:
                    break
                policy = self._policy(cap)
                decision = should_expand(
                    risk, rec, budget_headroom(self.budget),
                    already=cand_no,
                    cap=min(cap, policy["candidate_cap"]) if cand_no > 1 else cap,
                    threshold=policy["expand_threshold"])
                decision["policy_tier"] = policy["tier"]
                if fp_decision["stop"]:
                    decision["expand"] = False
                    decision["reason"] = fp_decision["reason"] + "（指纹止损优先于扩候选触发）"
                elif not policy["allow_expand"] and decision["expand"] \
                        and not decision.get("repair_expand"):
                    # tight/critical 策略只否决投机扩；功能门失败带
                    # 具体 contract_checks 失败项的修复扩已由
                    # should_expand 低门槛判定，不在此二次否决，
                    # 否则 triggered 在预算吃紧时退化成 off。
                    decision["expand"] = False
                    decision["reason"] = policy["reason"]
                elif not policy["allow_expand"] and decision["expand"]:
                    decision["policy_override"] = (
                        f"策略{policy['tier']}档本不扩，功能门修复扩优先")
                self.expand_decisions.append(decision)
                self.ledger.emit("budget", {"expand_decision": decision})
                if not decision["expand"]:
                    break
                evidence = self._masked(
                    after.get("output", ""), policy["observation_limit_chars"],
                    f"candidate{cand_no}_tests")
                contract_feedback = functional_failure_feedback(rec)
                feedback = (
                    f"\n上一候选双门：功能={rec['functional_gate']['passed']}"
                    f" 回归={rec['regression_gate']['passed']}"
                    f" 新增失败={new_failures}，"
                    f"改动文件={rec['files_changed']}。"
                    + (f"\n{contract_feedback}" if contract_feedback else "")
                    + format_repair_patch_feedback(
                        self._patch_texts.get(rec["patch_digest"], ""))
                    + f"\n测试证据（遮蔽后保留失败行）：\n{evidence}\n"
                    "请针对上述具体失败项给出修复补丁（失败项涉及多文件时"
                    "定义、顶层导出、__all__/.pyi 同步一并补齐；单文件"
                    "失败只改落点文件），"
                    "不要重复同一失败模式，不要破坏既有行为。")
            best, select_reason = select_candidate(
                self.candidates, use_gates=self.gates_enabled)
            self.notes.append(select_reason)
            if best is not None:
                # 重新应用胜者补丁（按 digest 找回原文需保存：见 patch_texts）
                editor.apply_patch(self._patch_texts[best["patch_digest"]])
                self.files_changed = best["files_changed"]
                # P0-3：重应用后真跑一次测试，tests-after.txt 落真实输出，
                # 并与候选评估结果比对入账；不一致则证据链断裂，降级。
                final = runner.run_tests(
                    timeout=min(600, self.budget.remaining_seconds()))
                self._log_test("tests-after.txt", final)
                final_gate = evaluate_regression(
                    baseline, final, changed_files=best["files_changed"])
                consistent = (
                    final_gate["after_failures"]
                    == best["regression_gate"]["after_failures"]
                    and final_gate["after_exit_code"]
                    == best["regression_gate"].get("after_exit_code")
                    and final_gate["after_test_count"]
                    == best["regression_gate"].get("after_test_count"))
                self.after_failures = final_gate["after_failures"]
                self.gates = {"functional": best["functional_gate"],
                              "regression": best["regression_gate"],
                              "static": best["static_check"],
                              "observational_only": not self.gates_enabled,
                              "selected_candidate": best["index"],
                              "selection_reason": select_reason,
                              "final_recheck": {
                                  "consistent_with_candidate": consistent,
                                  "regression": final_gate}}
                self.ledger.emit("test", {
                    "stage": "final_recheck", "ran": final["ran"],
                    "exit_code": final["exit_code"],
                    "test_count": final.get("test_count"),
                    "failures": self.after_failures,
                    "consistent_with_candidate": consistent})
                if not consistent:
                    self.notes.append(
                        "胜者重应用后复核与候选评估不一致，证据链断裂"
                        + ("，降级 incomplete" if self.gates_enabled
                           else "（消融D双门关，仅记录不降级）"))
                over = self.budget.over_limit()
                if over:
                    # 完成前预算复检：事后超支（usage 报大数/慢滴超时）
                    # 不许 completed，降级 budget_exhausted 交部分成果。
                    # 消融 D 也不例外（预算是独立机制，非双门变量）。
                    self.status = "budget_exhausted"
                    self.notes.append(
                        "完成前预算复检超限，降级 budget_exhausted："
                        + "；".join(over))
                    self.ledger.emit("budget", {
                        "over_limit": over, **self.budget.snapshot()})
                elif not self.gates_enabled:
                    # 消融 D：完成判定也不走双门——首候选直交即 completed，
                    # 这正是要量测的假过通道；summary/report 已标注配置 D
                    # 与 gates.observational_only，不得当 A 的 completed 引用。
                    # 观测到的门失败如实记 notes，证明双门本会拦截什么。
                    self.status = "completed"
                    self.notes.append(
                        "消融D：首候选未经双门判定直交，completed 仅表示"
                        "已交付，不表示功能/回归验收通过")
                    if not best["functional_gate"]["passed"]:
                        self.notes.append(
                            "双门观测（未拦截）功能门未过："
                            + best["functional_gate"].get("reason", ""))
                    if not best["regression_gate"]["passed"] \
                            or not final_gate["passed"]:
                        self.notes.append(
                            "双门观测（未拦截）回归门未过："
                            + (best["regression_gate"].get("reason", "")
                               or final_gate.get("reason", "")))
                elif (best["functional_gate"]["passed"]
                        and best["regression_gate"]["passed"]
                        and final_gate["passed"] and consistent):
                    self.status = "completed"
                else:
                    self.status = "incomplete"
                    if not best["functional_gate"]["passed"]:
                        self.notes.append("功能门未过："
                                          + best["functional_gate"].get("reason", ""))
                    if not best["regression_gate"]["passed"]:
                        self.notes.append(
                            "回归门未过：" + best["regression_gate"].get("reason", ""))
                    elif not final_gate["passed"]:
                        self.notes.append(
                            "最终复核回归门未过：" + final_gate.get("reason", ""))
            else:
                self.status = "incomplete"
                self.notes.append("无可用候选补丁")
                self._log_test("tests-after.txt", {
                    "output": "无可用候选补丁，未应用任何变更，"
                              "修改后测试未运行（基线见 tests-baseline.txt）\n"})
            if self.status == "incomplete" and self.budget.over_limit():
                self.status = "budget_exhausted"
                self.notes.append(
                    "完成前预算复检超限，降级 budget_exhausted："
                    + "；".join(self.budget.over_limit()))
            self.failure_class = classify_failure(self.status, self.candidates)
            self.ledger.emit("budget", self.budget.snapshot())
        except BudgetExhausted as e:
            self.status = "budget_exhausted"
            self.failure_class = "budget_exhausted"
            self.notes.append(str(e))
            if self.ledger:
                self.ledger.emit("budget", {**self.budget.snapshot(), "decision": "收尾交部分成果"})
        except ConnectionError as e:
            self.status = "env_error"
            self.failure_class = "environment"
            self.notes.append(str(e))
            if self.ledger:
                self.ledger.emit("error", {"class": "environment", "reason": str(e)})
        except Exception as e:  # P0-6：未知异常兜底，退出码收敛约定表
            self.status = "env_error"
            self.failure_class = "environment"
            self.notes.append(f"未预期异常 {type(e).__name__}: {e}")
            try:
                if self.ledger:
                    self.ledger.emit("error", {"class": "unexpected",
                                               "exception": type(e).__name__,
                                               "reason": str(e)[:2000]})
            except Exception:
                pass
        finally:
            try:
                summary = self._write_artifacts(editor)
            except Exception as e:
                # 产物写失败也要留最小 summary，CLI 据此退出码 5
                summary = {"status": "env_error",
                           "failure_class": "environment",
                           "ablation": self.ablation,
                           "notes": self.notes + [f"产物写入失败 {type(e).__name__}: {e}"],
                           "changes": {"files_changed": self.files_changed},
                           "tests": {"new_failures": []}}
                try:
                    os.makedirs(self.out, exist_ok=True)
                    with open(os.path.join(self.out, "summary.json"), "w",
                              encoding="utf-8") as f:
                        json.dump(summary, f, ensure_ascii=False, indent=2)
                except Exception:
                    pass
            if self.ledger:
                self.ledger.close()
        return summary
