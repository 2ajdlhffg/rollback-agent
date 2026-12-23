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


def should_expand(risk, first, headroom, already=1, cap=3, threshold=0.35):
    """触发式扩候选判定。first=首候选记录（None 表示尚无可用候选）。

    扩条件（任一触发且预算充足 headroom>=threshold、未达 cap）：
    threshold 由资源权重决定（repair.expand_threshold，默认权重0.3→0.35）。
    高风险任务 / 首候选双门未全过（测试信号不足以定案）/ 无可用候选。
    首候选双门全过且非高风险 => 不扩，省 token。
    """
    triggers = []
    if first is None:
        triggers.append("no_usable_candidate")
    else:
        if not (first["functional_gate"]["passed"] and first["regression_gate"]["passed"]):
            triggers.append("test_signal_insufficient")
    if risk.get("level") == "high":
        triggers.append("high_risk_task")
    decision = {
        "expand": False, "triggers": triggers, "risk": risk,
        "budget_headroom": headroom, "already": already, "cap": cap,
        "threshold": threshold,
        "reason": "",
    }
    if already >= cap:
        decision["reason"] = "已达候选上限"
    elif not triggers:
        decision["reason"] = "首候选双门全过且非高风险，不扩候选省资源"
    elif headroom < threshold:
        decision["reason"] = f"有触发{triggers}但预算余量{headroom}<门槛{threshold}，不扩"
    else:
        decision["expand"] = True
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
            "symbol_hashes": symbol_hashes}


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


def probe_functional(repo, identifiers, changed_files, signatures=None,
                     baseline_index=None, timeout=60):
    """功能门证据（QC P0-2 + 验收残留堵假过）：

    - 主契约符号须在非测试/非 examples 文件定义；
    - 每个主契约都须有新增/变更证据（all_evidence，非 any）：
      new，或定义 AST 哈希确有变化的 modified（注释触碰不算）；
    - 定义模块可导入且符号可达（模块属性或类方法）；
    - 签名关键字参数以末个定义为准（重复定义并集不算）；
    - 模块级函数冒烟双输入调用：同平凡输出判桩，签名 TypeError 判失败。
    无主契约 => sufficient=False。
    """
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
                        continue  # 注释/格式触碰，AST 未变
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
    all_evidence = all(c["evidence"] for c in checks)
    all_defined = all(c["defined"] for c in checks)
    smoke_ok = all(c["smoke_call"]["verdict"] != "fail" for c in checks)
    passed = bool(all_defined and all_evidence and import_ok and smoke_ok
                  and all(c["reachable_via"] for c in checks)
                  and all(c["signature_ok"] for c in checks))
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
    else:
        reason = "契约签名关键字参数与末个定义不一致"
    return {"passed": passed,
            "sufficient": bool(all_defined and all_evidence),
            "checks": checks,
            "import_smoke": {"modules": sorted(mods), "ok": import_ok,
                             "detail": import_detail},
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
