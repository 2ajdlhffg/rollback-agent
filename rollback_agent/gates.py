"""双门与触发式候选选优（2026-12-23 GPT6.3 采纳修订）。

- 功能门：任务验收证据（契约符号存在 + 改动模块可导入），证明新功能落地；
- 回归门：既有测试无新增失败，只证明没破坏旧行为，不能替代功能门；
- N=3 不默认：高风险 / 首候选测试信号不足 / 预算充足三条件评估后才扩，
  每次扩与不扩都记录依据字段，供评审对账。
"""
import ast
import hashlib
import json
import os
import re
import subprocess
import sys

from .planner import (format_contract_call, format_contract_import,
                      format_contract_value)

FAILURE_CLASSES = (
    "model_format", "edit_rejected", "functional_gate", "regression_gate",
    "static_check", "budget_exhausted", "environment", "no_candidate",
    "duplicate_candidate", "unknown",
)


def assess_risk(task_text, contract, hits):
    """任务风险启发式：跨文件/多契约/检索分散 => 高风险。"""
    idents = contract.get("identifiers") or []
    files = {h.get("file") for h in (hits or [])}
    reasons = []
    if len(idents) >= 5:
        reasons.append(f"契约标识符{len(idents)}个")
    if len(files) >= 5:
        reasons.append(f"检索命中{len(files)}个文件")
    if len(task_text or "") > 1200:
        reasons.append("任务说明较长")
    return {"level": "high" if reasons else "normal", "reasons": reasons}


def budget_headroom(budget):
    """剩余预算比例（token/调用/时间三者取最小）。"""
    fracs = []
    if budget.max_tokens:
        fracs.append(1 - budget.total_tokens / budget.max_tokens)
    if budget.max_calls:
        fracs.append(1 - budget.model_calls / budget.max_calls)
    if budget.timeout:
        fracs.append(1 - budget.elapsed / budget.timeout)
    return round(max(0.0, min(fracs)) if fracs else 0.0, 3)


REPAIR_EXPAND_MIN_HEADROOM = 0.05


def _short(value, limit=160):
    # 契约内部标记（datetime/tuple/inf）先还原再截断，
    # 失败反馈与清单渲染一致，不把 __call__ 字典喂回模型。
    text = format_contract_value(value)
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _call_text(item):
    return format_contract_call(item)


def contract_failure_items(first):
    """从候选记录提取可直接喂回模型修复的契约失败项。

    收 contract_checks 中逐条真跑失败的具体项（导入/示例/异常/
    额外探针/__all__·pyi 同步/查表嫌疑），以及 checks 里的
    符号未定义/无新增变更证据——real2/real5 同报「契约符号未在
    非测试文件定义」，旧反馈只有导入/示例失败，模型不知道缺的
    是定义本体及其位置（模块顶层 def / 目标类直接方法），修复轮
    容易继续只改导出或嵌套定义。功能门只有笼统 reason、没有
    具体失败项时返回空——这类失败不享受低门槛修复扩候选，
    仍按资源门槛决定，避免无方向地烧预算。
    """
    if not first:
        return []
    gate = first.get("functional_gate") or {}
    checks = gate.get("contract_checks") or {}
    items = []
    import_by_name = {}
    for x in checks.get("imports") or []:
        if x.get("name"):
            import_by_name.setdefault(x["name"], x)
    for c in gate.get("checks") or []:
        ident = c.get("identifier")
        if not ident:
            continue
        imp = import_by_name.get(ident) or {}
        attr = imp.get("attr")
        if not c.get("defined"):
            if attr and "." in attr:
                owner = attr.rsplit(".", 1)[0]
                items.append(
                    f"定义缺失：{attr} 未在非测试 .py 定义；须在 "
                    f"class {owner} 类体内新增直接方法 def {ident}(self, ...):，"
                    f"模块级 def {ident}、类外 {attr} = ... 赋值、"
                    f"只改 __init__/__all__/测试都不算定义")
            else:
                module = imp.get("module")
                where = f"模块 {module} 对应文件的" if module else ""
                items.append(
                    f"定义缺失：{ident} 未在非测试 .py 定义；须在"
                    f"{where}模块顶层（0 缩进）新增 def {ident}(...): 本体，"
                    f"嵌套 def、只加 __all__/import/文档或在测试文件"
                    f"定义都不算落地")
        elif not c.get("evidence"):
            files = "、".join(c.get("defined_in") or []) or "定义文件"
            items.append(
                f"定义无新增/变更证据：{ident} 在 {files} 本候选未改"
                f"定义本体（或只改注释/格式）；须原地修改该 def 本体，"
                f"不要在别处另加同名嵌套 def")
    for x in checks.get("imports") or []:
        if not x.get("ok"):
            items.append(
                f"导入失败：{format_contract_import(x)}"
                + (f"（{x['detail']}）" if x.get("detail") else ""))
    for key, label in (("examples", "任务示例失败"),
                       ("extra_probes", "额外探针失败")):
        for x in checks.get(key) or []:
            if not x.get("ok"):
                expected = x.get("expected_type") or x.get("expected")
                got = x.get("got", x.get("detail", "未返回"))
                # got 在探针里已是 repr 字符串，不再二次 repr
                got_text = got if isinstance(got, str) else _short(got)
                items.append(
                    f"{label}：{_call_text(x)} 期望={_short(expected)}"
                    f" 实际={got_text}")
    for x in checks.get("error_cases") or []:
        if not x.get("ok"):
            items.append(
                f"异常契约失败：{_call_text(x)} 应抛 {x.get('raises')}"
                f" 实际={x.get('detail', '未抛异常')}")
    for x in checks.get("sync") or []:
        missing = []
        if x.get("in_all") is False:
            missing.append("__all__")
        if x.get("in_pyi") is False:
            missing.append(".pyi")
        if missing:
            items.append(
                f"同步失败：{x.get('identifier')} 在 {x.get('file')} "
                f"未同步到 {'/'.join(missing)}")
    suspects = checks.get("lookup_suspects") or []
    if suspects and not checks.get("extra_probes"):
        items.append(f"查表嫌疑且无额外探针：{_short(suspects)}，"
                     "须改成真实泛化实现")
    return items


def functional_failure_feedback(first, limit=12):
    """功能门失败反馈：具体契约失败项在前，笼统 reason 只作补充。"""
    gate = (first or {}).get("functional_gate") or {}
    items = contract_failure_items(first)
    lines = []
    if items:
        lines.append("上一候选功能门未过，contract_checks 具体失败项"
                     "（逐项修掉，不要只换写法）：")
        lines += [f"- {item}" for item in items[:limit]]
        if len(items) > limit:
            lines.append(f"- …另有 {len(items) - limit} 项同类失败，"
                         "按同一契约一并修")
    elif gate.get("reason"):
        lines.append(f"上一候选功能门未过：{gate['reason']}")
    return "\n".join(lines)


def should_expand(risk, first, headroom, already=1, cap=3, threshold=0.35):
    """触发式扩候选判定。first=首候选记录（None 表示尚无可用候选）。

    两类扩候选、两种门槛：
    - 投机扩（高风险/回归信号不足/无候选）：headroom>=threshold
      （资源权重决定，默认 0.35），省资源优先；
    - 修复扩（功能门已判失败且 contract_checks 有具体失败项）：
      这是已确认的错误而非投机，低门槛
      REPAIR_EXPAND_MIN_HEADROOM 放行一轮带具体 reason 的修复，
      否则首候选烧掉大半预算后 triggered 与 off 无区别（real1
      53792/60000、余量 0.103 被 0.35 门槛拦死的教训）。
      无具体失败项的功能门失败不享受低门槛。
    首候选双门全过且非高风险 => 不扩，省 token。
    回归证据不足（sufficient=False，如测试运行器缺失/收集崩溃）
    => 不扩：这是环境问题，换候选补丁修不好，只会白烧 token
    （real4 pytest 缺失扩到 3 候选 43155 token 仍被回归门拦）。
    先修运行器拿到真跑证据，再谈扩候选。
    """
    triggers = []
    contract_failures = []
    repair_expand = False
    regression_insufficient = False
    if first is None:
        triggers.append("no_usable_candidate")
    else:
        func_ok = first["functional_gate"]["passed"]
        reg_ok = first["regression_gate"]["passed"]
        regression_insufficient = \
            first["regression_gate"].get("sufficient") is False
        if not func_ok:
            contract_failures = contract_failure_items(first)
            if contract_failures:
                triggers.append("functional_gate_failed")
                repair_expand = True
            else:
                triggers.append("test_signal_insufficient")
        elif not reg_ok:
            triggers.append("test_signal_insufficient")
    if risk.get("level") == "high":
        triggers.append("high_risk_task")
    effective = (min(threshold, REPAIR_EXPAND_MIN_HEADROOM)
                 if repair_expand else threshold)
    decision = {
        "expand": False, "triggers": triggers, "risk": risk,
        "budget_headroom": headroom, "already": already, "cap": cap,
        "threshold": threshold, "effective_threshold": effective,
        "repair_expand": repair_expand,
        "contract_failures": contract_failures,
        "reason": "",
    }
    if regression_insufficient:
        # 证据不足不扩候选：触发保留在案，但 expand 强制 False，
        # 修复扩低门槛也不例外——没有回归证据，选优无从对账。
        if "regression_evidence_insufficient" not in triggers:
            triggers.append("regression_evidence_insufficient")
        decision["triggers"] = triggers
        decision["reason"] = (
            "回归证据不足（sufficient=False，测试未真跑/收集崩溃），"
            "换候选修不好环境问题，不扩候选省 token；"
            "先修测试运行器拿到真跑证据")
    elif already >= cap:
        decision["reason"] = "已达候选上限"
    elif not triggers:
        decision["reason"] = "首候选双门全过且非高风险，不扩候选省资源"
    elif headroom < effective:
        decision["reason"] = (f"有触发{triggers}但预算余量{headroom}"
                              f"<门槛{effective}，不扩")
    else:
        decision["expand"] = True
        if repair_expand and headroom < threshold:
            decision["reason"] = (
                f"功能门失败且有{len(contract_failures)}项具体契约失败，"
                f"修复扩候选（余量{headroom}低于投机门槛{threshold}，"
                f"按修复门槛{effective}放行）")
        else:
            decision["reason"] = f"触发{triggers}且预算余量{headroom}充足，扩候选"
    return decision


_TEST_DIRS = {"tests", "test", "testing"}


def _is_test_path(rel):
    parts = rel.replace(os.sep, "/").split("/")
    base = parts[-1]
    return (any(part in _TEST_DIRS for part in parts[:-1])
            or base.startswith("test_") or base.endswith("_test.py")
            or base == "conftest.py")


_NON_PACKAGE_DIRS = {"examples", "example", "docs", "doc"}


def _is_non_package_path(rel):
    """examples/docs/tests_helper 里的定义不算功能落地（QC 残留通道）。"""
    parts = rel.replace(os.sep, "/").split("/")
    return (any(p in _NON_PACKAGE_DIRS for p in parts[:-1])
            or parts[-1].endswith("_helper.py")
            and parts[-1].startswith("test"))


def collect_symbol_index(repo):
    """非测试 .py 符号索引：{符号: [定义文件]} + 模块表 + 符号 AST 哈希。

    基线快照与候选后索引同口径，差分才有意义；测试文件里的定义
    不算功能落地（QC P0-2 实证通道）。symbol_hashes 供 modified
    证据比对：只加注释/改格式 AST 不变，不算行为改动。
    """
    defined = {}
    modules = {}
    symbol_hashes = {}
    file_ast_hashes = {}
    for root, dirs, names in os.walk(repo):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git")]
        for name in names:
            if not name.endswith(".py"):
                continue
            rel = os.path.relpath(os.path.join(root, name), repo)
            if _is_test_path(rel) or _is_non_package_path(rel):
                continue
            mod_rel = rel[:-3].replace(os.sep, "/")
            if mod_rel.endswith("/__init__"):
                mod_rel = mod_rel[: -len("/__init__")]
            modules.setdefault(mod_rel.rsplit("/", 1)[-1], []).append(rel)
            try:
                with open(os.path.join(root, name), encoding="utf-8",
                          errors="replace") as f:
                    tree = ast.parse(f.read())
            except (SyntaxError, OSError):
                continue
            file_ast_hashes[rel] = hashlib.sha256(
                ast.dump(tree).encode()).hexdigest()[:16]
            for node in tree.body:
                defs_here = []  # [(符号, 定义节点)]，哈希取最后定义（运行时生效者）
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef)):
                    defs_here.append((node.name, node))
                    # 类方法也算契约符号（如 croniter.match），记定义文件
                    for sub in getattr(node, "body", []):
                        if isinstance(sub, (ast.FunctionDef,
                                            ast.AsyncFunctionDef)):
                            defs_here.append((sub.name, sub))
                elif isinstance(node, ast.Assign):
                    defs_here += [(t.id, node) for t in node.targets
                                  if isinstance(t, ast.Name)]
                elif isinstance(node, ast.AnnAssign) and \
                        isinstance(node.target, ast.Name):
                    defs_here.append((node.target.id, node))
                for n, def_node in defs_here:
                    defined.setdefault(n, [])
                    if rel not in defined[n]:
                        defined[n].append(rel)
                    digest = hashlib.sha256(
                        ast.dump(def_node).encode()).hexdigest()[:16]
                    symbol_hashes.setdefault(n, {})[rel] = digest
    return {"defined": defined, "modules": modules,
            "symbol_hashes": symbol_hashes,
            "file_ast_hashes": file_ast_hashes}


_BUILTIN_SIG_NAMES = {"min", "max", "len", "print", "range", "datetime",
                      "ValueError", "TypeError", "KeyError", "Exception"}


def _primary_identifiers(identifiers, signatures):
    """主契约 = 签名函数名（任务真正要求落地的符号）；反引号提及的
    上下文符号（已有函数/外部库名）只记录不设门，否则契约噪声误杀。
    无签名时退回全部标识符。"""
    primaries = []
    for sig in signatures or []:
        m = re.match(r"([A-Za-z_]\w*)\s*\(", sig or "")
        if m and m.group(1) not in _BUILTIN_SIG_NAMES:
            primaries.append(m.group(1))
    primaries = list(dict.fromkeys(primaries))
    if primaries:
        return primaries
    return [i.split(".")[-1] for i in (identifiers or [])]


def _signature_keyword_params(signatures, name):
    """签名中带默认值的参数名 = 关键字契约（如 limit=20）；
    位置参数名与示例调用字面量不设门，避免误杀。"""
    params = set()
    for sig in signatures or []:
        m = re.match(rf"{re.escape(name)}\s*\((.*)\)\s*$", sig or "", re.S)
        if not m:
            continue
        for part in m.group(1).split(","):
            pm = re.match(r"\s*\*{0,2}([A-Za-z_]\w*)\s*=", part)
            if pm:
                params.add(pm.group(1))
    return sorted(params)


def _module_name_for(rel):
    mod = rel[:-3].replace(os.sep, "/").replace("/", ".")
    if mod.startswith("src."):
        mod = mod[len("src."):]
    if mod.endswith(".__init__"):
        mod = mod[: -len(".__init__")]
    return mod


_SMOKE_PAIRS = [
    ({"text", "s", "string", "name", "title", "content", "value_str"},
     ("hello world hello world", "hi")),
    ({"items", "values", "seq", "sequence", "elements", "lst"},
     (["a", "b", "c"], ["x"])),
    ({"n", "count", "retries", "num", "number", "size", "length", "k"},
     (3, 7)),
]
_SMOKE_FIXED = {"limit": 5, "max_len": 5, "width": 5}


def _smoke_plan(signatures, name):
    """契约签名 -> 冒烟双输入调用计划；参数无法自信构造返回 None（不设门）。

    只对模块级可调用对象执行：双输入输出同为平凡值（None/空/0/False）
    判桩实现；双输入都抛业务异常判证据不足不误杀（如 parse_duration
    对通用字符串抛 ValueError）；签名型 TypeError（多传/缺参）判失败，
    堵重复定义覆盖与 **kwargs 桩。
    """
    sig = None
    for cand in signatures or []:
        if re.match(rf"{re.escape(name)}\s*\(", cand or ""):
            sig = cand
            break
    if not sig:
        return None
    inner = sig[sig.index("(") + 1:sig.rindex(")")]
    params = []
    depth, buf = 0, ""
    for ch in inner:
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
        if ch == "," and depth == 0:
            params.append(buf)
            buf = ""
        else:
            buf += ch
    if buf.strip():
        params.append(buf)
    positional, keywords, vary = [], {}, None
    for raw in params:
        raw = raw.strip()
        if not raw or raw in ("*", "/"):
            continue
        if raw.startswith("*"):
            return None
        pname, eq, default = raw.partition("=")
        pname = pname.strip().split(":")[0].strip()
        if not re.fullmatch(r"[A-Za-z_]\w*", pname):
            return None
        pair = next((pr for names, pr in _SMOKE_PAIRS if pname in names),
                    None)
        if eq:  # 带默认值：关键字契约显式传入，堵末定义签名缩水
            if pname in _SMOKE_FIXED:
                keywords[pname] = _SMOKE_FIXED[pname]
            else:
                try:
                    keywords[pname] = ast.literal_eval(default.strip())
                except (ValueError, SyntaxError):
                    pass  # 默认值不可字面求值则不传，用函数自身默认
        elif pair is not None:
            positional.append(pair)
            if vary is None:
                vary = len(positional) - 1
        else:
            return None  # 必填参数类型未知，冒烟不设门
    if vary is None:
        return None
    calls = []
    for idx in (0, 1):
        args = [pair[idx] if i == vary else pair[0]
                for i, pair in enumerate(positional)]
        calls.append({"args": args, "kwargs": keywords})
    return calls



def _all_names_ast(src):
    """__all__ AST 解析：赋值/元组/拼接/+=/append/extend，注释字符串不算。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return set()
    names = set()

    def consts(node):
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return {x.value for x in node.elts
                    if isinstance(x, ast.Constant)
                    and isinstance(x.value, str)}
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return consts(node.left) | consts(node.right)
        return set()

    for node in tree.body:
        if isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "__all__"
                for t in node.targets):
            names = consts(node.value)  # 后赋值覆盖先前（运行时语义）
        elif isinstance(node, ast.AnnAssign) and isinstance(
                node.target, ast.Name) and node.target.id == "__all__" \
                and node.value is not None:
            names = consts(node.value)
        elif isinstance(node, ast.AugAssign) and isinstance(
                node.target, ast.Name) and node.target.id == "__all__":
            names |= consts(node.value)
        elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            fn = node.value.func
            if isinstance(fn, ast.Attribute) and isinstance(
                    fn.value, ast.Name) and fn.value.id == "__all__":
                if fn.attr == "append" and node.value.args and isinstance(
                        node.value.args[0], ast.Constant):
                    names.add(node.value.args[0].value)
                elif fn.attr == "extend" and node.value.args:
                    names |= consts(node.value.args[0])
    return {n for n in names if isinstance(n, str)}


def _pyi_names_ast(src):
    """pyi AST 解析：函数/类/方法/变量声明名+限定名，注释提及不算。"""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return set()
    names = set()

    def walk(body, prefix=""):
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                names.add(node.name)
                names.add(prefix + node.name)
                walk(getattr(node, "body", []), prefix + node.name + ".")
            elif isinstance(node, ast.AnnAssign) and isinstance(
                    node.target, ast.Name):
                names.add(node.target.id)
            elif isinstance(node, ast.Assign):
                names.update(t.id for t in node.targets
                          if isinstance(t, ast.Name))
    walk(tree.body)
    return names


def _lookup_suspects(repo, checks, examples):
    """查表嫌疑扫描：dict 字面量键/等值比较链命中 >=2 个示例输入。

    命中不直接判死（合法映射表也可能），但必须有额外未见探针
    真跑通过才放行，见 probe_functional extras_ok。
    """
    wanted = {}
    for e in examples or []:
        args = e.get("args") or []
        if len(args) == 1 and isinstance(args[0], (int, str)):
            wanted.setdefault(e["name"], set()).add(args[0])
    suspects = []
    if not wanted:
        return suspects
    for c in checks:
        keys = wanted.get(c["identifier"]) or set()
        if len(keys) < 2:
            continue
        for rel in c["defined_in"]:
            try:
                tree = ast.parse(open(os.path.join(repo, rel),
                                      encoding="utf-8",
                                      errors="replace").read())
            except (SyntaxError, OSError):
                continue
            dict_keys, cmp_keys = set(), set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Dict):
                    dict_keys |= {k.value for k in node.keys
                                  if isinstance(k, ast.Constant)}
                elif isinstance(node, ast.Compare) and any(
                        isinstance(op, ast.Eq) for op in node.ops):
                    cmp_keys |= {x.value for x in
                                 [node.left] + node.comparators
                                 if isinstance(x, ast.Constant)}
            hit = keys & (dict_keys | cmp_keys)
            if len(hit) >= 2:
                suspects.append({"identifier": c["identifier"],
                                 "file": rel,
                                 "matched_example_args": sorted(
                                     hit, key=repr)})
    return suspects


def probe_functional(repo, identifiers, changed_files, signatures=None,
                     baseline_index=None, timeout=60, contract=None):
    """功能门证据（QC P0-2 + 验收残留堵假过）：

    - 主契约符号须在非测试/非 examples 文件定义；
    - 每个主契约都须有新增/变更证据（all_evidence，非 any）：
      new，或定义 AST 哈希确有变化的 modified（注释触碰不算）；
    - 定义模块可导入且符号可达（模块属性或类方法）；
    - 签名关键字参数以末个定义为准（重复定义并集不算）；
    - 模块级函数冒烟双输入调用：同平凡输出判桩，签名 TypeError 判失败。
    无主契约 => sufficient=False。
    """
    repo = os.path.abspath(repo)  # 子进程 cwd=repo，相对路径会失效（src 布局）
    primaries = _primary_identifiers(identifiers, signatures)
    if not primaries:
        return {"passed": False, "sufficient": False, "checks": [],
                "reason": "任务未提取到契约标识符，功能证据不足"}
    changed = {c.replace(os.sep, "/") for c in (changed_files or [])}
    changed_non_test = {c for c in changed if not _is_test_path(c)}
    index = collect_symbol_index(repo)
    base = baseline_index or {"defined": {}, "modules": {}}
    base_hashes = base.get("symbol_hashes")
    checks = []
    for ident in primaries:
        files = index["defined"].get(ident, [])
        module_files = index["modules"].get(ident, [])
        in_baseline = ident in base["defined"] or ident in base["modules"]
        evidence_files = files or module_files
        if not in_baseline and evidence_files:
            evidence = "new"
        else:
            evidence = None
            for f in evidence_files:
                if f.replace(os.sep, "/") not in changed_non_test:
                    continue
                if files and base_hashes is not None:
                    before = (base_hashes.get(ident) or {}).get(f)
                    now = (index["symbol_hashes"].get(ident) or {}).get(f)
                    if before is not None and before == now:
                        # 符号本身未变但文件 AST 变了（如 real4 改类型
                        # 映射表、parse 函数体不动）仍算行为改动证据；
                        # 注释/格式触碰文件 AST 也不变，继续拦截。
                        fb = (base.get("file_ast_hashes") or {}).get(f)
                        fn_ = (index.get("file_ast_hashes") or {}).get(f)
                        if fb is None or fb == fn_:
                            continue
                evidence = "modified"
                break
        checks.append({
            "identifier": ident,
            "defined": bool(evidence_files),
            "defined_in": evidence_files,
            "in_baseline": in_baseline,
            "evidence": evidence,
            "keyword_params": _signature_keyword_params(signatures, ident),
        })
    # 导入可达性 + 冒烟调用：改动模块 + 主契约定义模块
    mods = {_module_name_for(c) for c in changed_non_test if c.endswith(".py")}
    for c in checks:
        for f in c["defined_in"]:
            mods.add(_module_name_for(f))
    mods.discard("")
    plans = {c["identifier"]: _smoke_plan(signatures, c["identifier"])
             for c in checks}
    defined_mods = {c["identifier"]: sorted(
        {_module_name_for(f) for f in c["defined_in"]}) for c in checks}
    import_ok, import_detail, reachable, smoke = True, "", {}, {}
    if mods:
        probe = (
            "import importlib, json, sys\n"
            f"sys.path.insert(0, {os.path.join(repo, 'src')!r})\n"
            f"mods = {sorted(mods)!r}\n"
            f"idents = {primaries!r}\n"
            f"plans = {plans!r}\n"
            f"defined_mods = {defined_mods!r}\n"
            "out = {}; smoke = {}; loaded = {}\n"
            "for m in mods:\n"
            "    try:\n"
            "        loaded[m] = importlib.import_module(m)\n"
            "    except Exception as e:\n"
            "        out[m] = 'import_error: ' + repr(e)\n"
            "for m, mod in loaded.items():\n"
            "    for i in idents:\n"
            "        if i == m.rsplit('.', 1)[-1] or hasattr(mod, i) or any(hasattr(v, i) for v in vars(mod).values() if isinstance(v, type)):\n"
            "            out[i] = m\n"
            "for i, plan in plans.items():\n"
            "    if not plan:\n"
            "        smoke[i] = {'verdict': 'inconclusive', 'detail': 'no_plan'}\n"
            "        continue\n"
            "    fn = None\n"
            "    for m in defined_mods.get(i, []):\n"
            "        cand = getattr(loaded.get(m), i, None)\n"
            "        if callable(cand):\n"
            "            fn = cand; break\n"
            "    if fn is None:\n"
            "        smoke[i] = {'verdict': 'inconclusive', 'detail': 'not_module_callable'}\n"
            "        continue\n"
            "    results = []\n"
            "    for call in plan:\n"
            "        try:\n"
            "            results.append(('ok', repr(fn(*call['args'], **call['kwargs']))[:200]))\n"
            "        except TypeError as e:\n"
            "            msg = str(e)\n"
            "            kind = 'signature_error' if any(k in msg for k in ('unexpected keyword', 'missing', 'positional argument', 'got multiple')) else 'error'\n"
            "            results.append((kind, type(e).__name__ + ': ' + msg[:200]))\n"
            "        except Exception as e:\n"
            "            results.append(('error', type(e).__name__ + ': ' + str(e)[:200]))\n"
            "    kinds = [r[0] for r in results]\n"
            "    if 'signature_error' in kinds:\n"
            "        verdict = 'fail'\n"
            "    elif kinds == ['ok', 'ok'] and results[0][1] == results[1][1] and results[0][1] in ('None', \"''\", '[]', '{}', '0', 'False', '0.0'):\n"
            "        verdict = 'fail'\n"
            "    elif 'ok' in kinds:\n"
            "        verdict = 'ok'\n"
            "    else:\n"
            "        verdict = 'inconclusive'\n"
            "    smoke[i] = {'verdict': verdict, 'detail': results}\n"
            "print(json.dumps({'reachable': out, 'smoke': smoke}))\n")
        try:
            proc = subprocess.run([sys.executable, "-c", probe], cwd=repo,
                                  capture_output=True, text=True,
                                  timeout=max(1, timeout),
                                  stdin=subprocess.DEVNULL)
            import_detail = (proc.stderr or "").strip()[-500:]
            if proc.returncode == 0 and proc.stdout.strip():
                payload = json.loads(proc.stdout.strip().splitlines()[-1])
                reachable = payload.get("reachable") or {}
                smoke = payload.get("smoke") or {}
                import_ok = not any(str(v).startswith("import_error")
                                    for v in reachable.values())
            else:
                import_ok = False
        except (subprocess.TimeoutExpired, ValueError):
            import_ok, import_detail = False, "import smoke timeout/parse error"
    # 签名关键字参数核查：以每文件末个定义为准（运行时生效者）
    for c in checks:
        c["reachable_via"] = reachable.get(c["identifier"])
        c["smoke_call"] = smoke.get(c["identifier"],
                                    {"verdict": "inconclusive",
                                     "detail": "not_probed"})
        c["signature_ok"] = True
        if c["keyword_params"] and c["defined_in"]:
            file_ok = []
            for rel in c["defined_in"]:
                try:
                    with open(os.path.join(repo, rel), encoding="utf-8",
                              errors="replace") as f:
                        tree = ast.parse(f.read())
                except (SyntaxError, OSError):
                    continue
                last = None
                for node in ast.walk(tree):
                    if isinstance(node, (ast.FunctionDef,
                                         ast.AsyncFunctionDef)) and \
                            node.name == c["identifier"]:
                        last = node
                if last is None:
                    continue
                a = last.args
                found = {x.arg for x in a.posonlyargs + a.args + a.kwonlyargs}
                file_ok.append(a.kwarg is not None
                               or set(c["keyword_params"]) <= found)
            c["signature_ok"] = any(file_ok) if file_ok else True
    # 契约细则核查：顶层导入/示例断言/异常契约/__all__+pyi 同步。
    # real1 教训：recipes.py 定义+冒烟非平凡曾假过双门，hidden 才发现
    # 未导出或实现错；任务明写的契约必须在功能门内逐条真跑。
    contract = contract or {}
    extras = {"imports": [], "examples": [], "error_cases": [],
              "extra_probes": [], "sync": [], "lookup_suspects": [],
              "extraction_empty": contract.get("empty_fields") or [],
              "coverage": contract.get("coverage") or
              ("empty" if not (contract.get("imports") or
                               contract.get("examples") or
                               contract.get("error_cases")) else "partial")}
    import_contracts = [c for c in contract.get("imports") or []
                        if c.get("name") in primaries]
    examples = [e for e in contract.get("examples") or []
                if e.get("name") in primaries]
    error_cases = [e for e in contract.get("error_cases") or []
                   if e.get("name") in primaries]
    extra_probes = [e for e in contract.get("extra_probes") or []
                    if e.get("name") in primaries]
    extras["lookup_suspects"] = _lookup_suspects(repo, checks, examples)
    if import_contracts or examples or error_cases or extra_probes:
        probe2 = (
            "import builtins, datetime as _dt, importlib, json, sys\n"
            f"sys.path.insert(0, {os.path.join(repo, 'src')!r})\n"
            "sys.path.insert(0, '.')\n"
            f"imports = {import_contracts!r}\n"
            f"examples = {examples!r}\n"
            f"errors = {error_cases!r}\n"
            f"probes = {extra_probes!r}\n"
            f"defined_mods = {defined_mods!r}\n"
            "fns = {}; classes = {}\n"
            "out = {'imports': [], 'examples': [], 'error_cases': [], 'extra_probes': []}\n"
            "def dec(v):\n"
            "    if isinstance(v, dict):\n"
            "        if '__call__' in v:\n"
            "            cls = getattr(_dt, v['__call__'])\n"
            "            return cls(*[dec(x) for x in v.get('args') or []], **{k: dec(x) for k, x in (v.get('kwargs') or {}).items()})\n"
            "        if '__tuple__' in v: return tuple(dec(x) for x in v['__tuple__'])\n"
            "        if '__float__' in v: return float(v['__float__'])\n"
            "        return {k: dec(x) for k, x in v.items()}\n"
            "    if isinstance(v, list): return [dec(x) for x in v]\n"
            "    return v\n"
            "for c in imports:\n"
            "    try:\n"
            "        obj = importlib.import_module(c['module'])\n"
            "        attr = c.get('attr') or c['name']\n"
            "        parts = attr.split('.')\n"
            "        for part in parts:\n"
            "            obj = getattr(obj, part)\n"
            "        ok = callable(obj)\n"
            "        if ok:\n"
            "            fns[(c['name'], attr)] = obj; fns.setdefault((c['name'], None), obj)\n"
            "            if len(parts) > 1:\n"
            "                owner = importlib.import_module(c['module'])\n"
            "                for part in parts[:-1]: owner = getattr(owner, part)\n"
            "                if isinstance(owner, type): classes[parts[-2]] = owner\n"
            "        out['imports'].append({**c, 'ok': ok})\n"
            "    except Exception as e:\n"
            "        try:\n"
            "            owner = importlib.import_module(c['module'])\n"
            "            for part in (c.get('attr') or c['name']).split('.')[:-1]: owner = getattr(owner, part)\n"
            "            if isinstance(owner, type): classes[owner.__name__] = owner\n"
            "        except Exception:\n"
            "            pass\n"
            "        out['imports'].append({**c, 'ok': False, 'detail': repr(e)[:200]})\n"
            "def resolve(item):\n"
            "    key = (item['name'], item.get('attr'))\n"
            "    if key in fns: return fns[key]\n"
            "    if (item['name'], None) in fns: return fns[(item['name'], None)]\n"
            "    for m in defined_mods.get(item['name'], []):\n"
            "        try:\n"
            "            mod = importlib.import_module(m)\n"
            "        except Exception:\n"
            "            continue\n"
            "        fn = getattr(mod, item['name'], None)\n"
            "        if callable(fn): return fn\n"
            "        for v in vars(mod).values():\n"
            "            if isinstance(v, type):\n"
            "                classes.setdefault(v.__name__, v)\n"
            "                if callable(getattr(v, item['name'], None)):\n"
            "                    return getattr(v, item['name'])\n"
            "    return None\n"
            "def run_item(item):\n"
            "    sc = item.get('scenario')\n"
            "    if sc:\n"
            "        resolve(item)\n"
            "        ns = dict(classes)\n"
            "        for (n, a), fn in fns.items(): ns.setdefault(n, fn)\n"
            "        for line in sc.get('setup') or []: exec(line, ns)\n"
            "        if sc.get('stmt'):\n"
            "            exec(sc['stmt'], ns); return None\n"
            "        return eval(sc['expr'], ns)\n"
            "    fn = resolve(item)\n"
            "    if fn is None: raise LookupError('unresolved:' + item['name'])\n"
            "    return fn(*[dec(x) for x in item.get('args') or []], **{k: dec(v) for k, v in (item.get('kwargs') or {}).items()})\n"
            "def judge(item, got):\n"
            "    if item.get('result_fixed'):\n"
            "        got = list(getattr(got, 'fixed', got) or [])\n"
            "    if item.get('expected_type'):\n"
            "        return item['expected_type'] in [c.__name__ for c in type(got).__mro__]\n"
            "    if 'check' in item:\n"
            "        chk = item['check']\n"
            "        if chk.get('type') == 'int' and not (isinstance(got, int) and not isinstance(got, bool)): return False\n"
            "        if chk.get('not_trivial') and got in (None, '', [], {}, 0, False): return False\n"
            "        if 'gt' in chk and not (isinstance(got, (int, float)) and got > chk['gt']): return False\n"
            "        if 'contains' in chk and chk['contains'] not in str(got): return False\n"
            "        if 'not_in_expected' in chk and got in chk['not_in_expected']: return False\n"
            "        return True\n"
            "    exp = dec(item.get('expected'))\n"
            "    if isinstance(got, tuple): got = list(got)\n"
            "    return got == exp\n"
            "for key, items in (('examples', examples), ('extra_probes', probes)):\n"
            "    for e in items:\n"
            "        try:\n"
            "            got = run_item(e)\n"
            "            out[key].append({**e, 'got': repr(got)[:120], 'ok': bool(judge(e, got))})\n"
            "        except Exception as ex:\n"
            "            out[key].append({**e, 'ok': False, 'detail': repr(ex)[:200]})\n"
            "for e in errors:\n"
            "    try:\n"
            "        run_item(e)\n"
            "        out['error_cases'].append({**e, 'ok': False, 'detail': 'no_raise'})\n"
            "    except Exception as ex:\n"
            "        exp_name = e['raises']\n"
            "        exp_cls = getattr(builtins, exp_name, None)\n"
            "        if exp_cls is None and '.' in exp_name:\n"
            "            try:\n"
            "                mod = importlib.import_module(exp_name.rsplit('.', 1)[0])\n"
            "                exp_cls = getattr(mod, exp_name.rsplit('.', 1)[-1], None)\n"
            "            except Exception:\n"
            "                exp_cls = None\n"
            "        ok = bool(exp_cls) and issubclass(type(ex), exp_cls)\n"
            "        out['error_cases'].append({**e, 'ok': ok, 'detail': type(ex).__name__})\n"
            "print(json.dumps(out, default=str))\n")
        try:
            proc = subprocess.run([sys.executable, "-c", probe2], cwd=repo,
                                  capture_output=True, text=True,
                                  timeout=max(1, timeout),
                                  stdin=subprocess.DEVNULL)
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            for k in ("imports", "examples", "error_cases",
                      "extra_probes"):
                extras[k] = payload.get(k) or []
        except Exception as e:
            extras["imports"] = [{**c, "ok": False,
                                  "detail": f"probe_error:{e}"}
                                 for c in import_contracts]
            extras["examples"] = [{**e, "ok": False} for e in examples]
            extras["error_cases"] = [{**e, "ok": False}
                                     for e in error_cases]
            extras["extra_probes"] = [{**e, "ok": False}
                                      for e in extra_probes]
    if contract.get("requires_all") or contract.get("requires_pyi"):
        for c in checks:
            for rel in c["defined_in"]:
                item = {"identifier": c["identifier"], "file": rel}
                try:
                    src = open(os.path.join(repo, rel),
                               encoding="utf-8", errors="replace").read()
                except OSError:
                    src = ""
                if contract.get("requires_all"):
                    item["in_all"] = c["identifier"] in _all_names_ast(src)
                    item["all_source"] = "ast"
                if contract.get("requires_pyi"):
                    names = set()
                    for pyi in (rel[:-3] + ".pyi",
                                os.path.join(os.path.dirname(rel),
                                             "__init__.pyi")):
                        try:
                            names |= _pyi_names_ast(open(
                                os.path.join(repo, pyi), encoding="utf-8",
                                errors="replace").read())
                        except OSError:
                            pass
                    item["in_pyi"] = c["identifier"] in names or any(
                        n.endswith("." + c["identifier"]) for n in names)
                    item["pyi_source"] = "ast"
                extras["sync"].append(item)
    extras_ok = (
        all(x.get("ok") for x in extras["imports"])
        and all(x.get("ok") for x in extras["examples"])
        and all(x.get("ok") for x in extras["error_cases"])
        and all(x.get("ok") for x in extras["extra_probes"])
        and not (extras["lookup_suspects"] and not extra_probes)
        and all(x.get("in_all", True) and x.get("in_pyi", True)
                for x in extras["sync"]))
    all_evidence = all(c["evidence"] for c in checks)
    all_defined = all(c["defined"] for c in checks)
    smoke_ok = all(c["smoke_call"]["verdict"] != "fail" for c in checks)
    passed = bool(all_defined and all_evidence and import_ok and smoke_ok
                  and all(c["reachable_via"] for c in checks)
                  and all(c["signature_ok"] for c in checks) and extras_ok)
    if passed:
        reason = ""
    elif not all_defined:
        missing = [c["identifier"] for c in checks if not c["defined"]]
        reason = f"契约符号未在非测试文件定义：{missing}"
    elif not all_evidence:
        lacking = [c["identifier"] for c in checks if not c["evidence"]]
        reason = (f"契约符号缺新增/AST变更证据：{lacking}"
                  "（空补丁/注释触碰/只做一半不假过）")
    elif not import_ok:
        reason = f"改动/定义模块导入失败：{import_detail}"
    elif not all(c["reachable_via"] for c in checks):
        reason = "契约符号导入后不可达（未导出或定义在不可导入处）"
    elif not smoke_ok:
        bad = [c["identifier"] for c in checks
               if c["smoke_call"]["verdict"] == "fail"]
        reason = f"冒烟调用判桩/签名不符：{bad}（双输入同平凡输出或签名TypeError）"
    elif not extras_ok:
        bad = []
        if not all(x.get("ok") for x in extras["imports"]):
            bad.append(f"顶层导入契约未满足{extras['imports']}")
        if not all(x.get("ok") for x in extras["examples"]):
            bad.append(f"任务示例断言失败{extras['examples']}")
        if not all(x.get("ok") for x in extras["error_cases"]):
            bad.append(f"异常契约失败{extras['error_cases']}")
        if not all(x.get("ok") for x in extras["extra_probes"]):
            bad.append(f"额外探针失败（查表/未见输入）{extras['extra_probes']}")
        if extras["lookup_suspects"] and not extra_probes:
            bad.append(f"查表嫌疑且无额外探针{extras['lookup_suspects']}")
        if not all(x.get("in_all", True) and x.get("in_pyi", True)
                   for x in extras["sync"]):
            bad.append(f"__all__/pyi未同步{extras['sync']}")
        reason = "；".join(bad)
    else:
        reason = "契约签名关键字参数与末个定义不一致"
    return {"passed": passed,
            "sufficient": bool(all_defined and all_evidence),
            "checks": checks,
            "import_smoke": {"modules": sorted(mods), "ok": import_ok,
                             "detail": import_detail},
            "contract_checks": extras,
            "reason": reason}


def static_check(repo, changed_files):
    """改动 .py 逐个编译检查，返回 {ok, errors}。"""
    errors = []
    for rel in changed_files or []:
        if rel.endswith(".py"):
            path = os.path.join(repo, rel)
            try:
                compile(open(path, encoding="utf-8").read(), rel, "exec")
            except (SyntaxError, OSError) as e:
                errors.append(f"{rel}: {e}")
    return {"ok": not errors, "errors": errors}


def candidate_score(rec):
    """选优排序键：双门 > 功能门 > 回归门 > 静态 > 改动小。"""
    return (
        1 if (rec["functional_gate"]["passed"] and rec["regression_gate"]["passed"]) else 0,
        1 if rec["functional_gate"]["passed"] else 0,
        1 if rec["regression_gate"]["passed"] else 0,
        1 if rec["static_check"]["ok"] else 0,
        -len(rec["files_changed"]),
        -rec["diff_lines"],
    )


def select_candidate(records, use_gates=True):
    """选优。use_gates=False 为消融 D：双门不参与决策，
    首个已应用候选直交（双门结果仅观测记录，见 pipeline）。"""
    usable = [r for r in records if r.get("applied")]
    if not usable:
        return None, "无可用候选"
    if not use_gates:
        best = usable[0]
        return best, (f"消融D（双门关）：首个已应用候选#{best['index']}直交，"
                      "不按双门/静态/改动选优；双门仅观测记录供事后对账")
    best = max(usable, key=candidate_score)
    reason = (f"选候选#{best['index']}：功能门={best['functional_gate']['passed']} "
              f"回归门={best['regression_gate']['passed']} "
              f"静态={best['static_check']['ok']} 改动文件{len(best['files_changed'])}个 "
              f"diff{best['diff_lines']}行；共比较{len(usable)}个候选")
    return best, reason


def classify_failure(status, records, notes=""):
    if status == "completed":
        return None
    if status == "budget_exhausted":
        return "budget_exhausted"
    if status == "env_error":
        return "environment"
    usable = [r for r in records if r.get("applied")]
    if not usable:
        return "no_candidate"
    best = max(usable, key=candidate_score)
    if not best["static_check"]["ok"]:
        return "static_check"
    if not best["functional_gate"]["passed"]:
        return "functional_gate"
    if not best["regression_gate"]["passed"]:
        return "regression_gate"
    return "unknown"


def _test_evidence_consistent(result):
    """单次测试运行证据自洽：真跑了、有测试数>0、退出码与失败集一致。

    空转假过三通道全堵：无入口 ran=False、收集崩溃 exit!=0 却解析不出
    失败、0 测试 exit=0。历史失败（exit!=0 且失败集非空）是自洽的。
    """
    if not result or not result.get("ran"):
        return False, "测试未运行（无入口或未执行）"
    count = result.get("test_count")
    if count is None:
        return False, "解析不出实际运行测试数（可能收集崩溃）"
    if count == 0:
        return False, "实际运行测试数为 0（空转）"
    exit_code = result.get("exit_code")
    failures = result.get("failures") or []
    if exit_code == 0 and failures:
        return False, "退出码 0 却解析出失败集，证据不一致"
    if exit_code != 0 and not failures:
        return False, f"退出码 {exit_code} 却解析不出失败集（可能崩溃/超时）"
    return True, ""


def evaluate_regression(baseline, after, changed_files=None):
    """回归门：证据自洽 + 无新增失败 + 测试数不缩水 + 未改测试才过。

    任一侧证据不足 => passed=False, sufficient=False，
    不许用「没解析到失败」冒充「无新增失败」。测试数缩水
    （删测试/改成琐碎断言，100->1）与候选改动测试文件均拦截：
    验收标准不许被被测对象改写。
    """
    base_ok, base_why = _test_evidence_consistent(baseline)
    after_ok, after_why = _test_evidence_consistent(after)
    baseline_failures = sorted((baseline or {}).get("failures") or [])
    after_failures = sorted((after or {}).get("failures") or [])
    new_failures = sorted(set(after_failures) - set(baseline_failures))
    base_count = (baseline or {}).get("test_count")
    after_count = (after or {}).get("test_count")
    shrunk = (base_count is not None and after_count is not None
              and after_count < base_count)
    test_files_changed = sorted(
        c for c in (changed_files or []) if _is_test_path(c))
    sufficient = base_ok and after_ok
    passed = (sufficient and not new_failures and not shrunk
              and not test_files_changed)
    if not base_ok:
        reason = f"基线测试证据不足：{base_why}"
    elif not after_ok:
        reason = f"修改后测试证据不足：{after_why}"
    elif test_files_changed:
        reason = f"候选改动了测试文件（验收标准不许改写）：{test_files_changed}"
    elif shrunk:
        reason = (f"测试数缩水 {base_count}->{after_count}"
                  "（疑似删测试/弱化断言），回归门拦截")
    elif new_failures:
        reason = f"新增失败 {new_failures}"
    else:
        reason = ""
    return {"passed": passed, "sufficient": sufficient,
            "new_failures": new_failures,
            "test_count_shrunk": bool(shrunk),
            "test_files_changed": test_files_changed,
            "baseline_failures": baseline_failures,
            "after_failures": after_failures,
            "baseline_exit_code": (baseline or {}).get("exit_code"),
            "after_exit_code": (after or {}).get("exit_code"),
            "baseline_test_count": (baseline or {}).get("test_count"),
            "after_test_count": (after or {}).get("test_count"),
            "reason": reason}
